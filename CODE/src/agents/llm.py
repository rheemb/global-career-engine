from __future__ import annotations

import contextvars
import functools
import importlib.util
import json
import logging
import os
import re
from typing import Any

from pydantic import BaseModel, ValidationError


logger = logging.getLogger("agents.llm")

# provider -> (api key env, model env, default model, langchain module)
PROVIDERS: dict[str, tuple[str, str, str, str]] = {
    "openai": ("OPENAI_API_KEY", "OPENAI_MODEL", "gpt-4o-mini", "langchain_openai"),
    "anthropic": ("ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "claude-sonnet-4-20250514", "langchain_anthropic"),
    "deepseek": ("DEEPSEEK_API_KEY", "DEEPSEEK_MODEL", "deepseek-chat", "langchain_deepseek"),
}


# ---------------------------------------------------------------------------
# Centralized response normalization and structured-output enforcement
# ---------------------------------------------------------------------------
#
# Phase 4: every caller that invokes a model must pass the raw response through
# this single boundary. LangChain chat models return ``AIMessage`` objects whose
# ``content`` may be a string or a list of content blocks, while injected fake
# models usually return plain strings. Normalizing here means malformed or
# schema-invalid output becomes an explicit typed failure instead of an
# accidental ``str(AIMessage(...))`` repr, a silent fallback, or a crash.


# Last-call token usage, per execution context (ContextVar, not a global, so
# concurrent worker threads never cross-read each other's usage).
_LAST_USAGE: contextvars.ContextVar[dict[str, int]] = contextvars.ContextVar("gce_llm_last_usage", default={})


def last_token_usage() -> dict[str, int]:
    """Token usage of the most recent model call in this execution context.

    Empty dict when unavailable (injected fakes, providers without usage
    reporting, or a call that never completed). Consumed by the observability
    sink right after each tracked call.
    """
    return dict(_LAST_USAGE.get() or {})


def _usage_from_response(response: Any) -> dict[str, int]:
    """Best-effort {input_tokens, output_tokens, total_tokens} from a response."""
    usage: dict[str, int] = {}
    try:
        meta = getattr(response, "usage_metadata", None)
        if isinstance(meta, dict):
            usage = {
                "input_tokens": int(meta.get("input_tokens") or 0),
                "output_tokens": int(meta.get("output_tokens") or 0),
                "total_tokens": int(meta.get("total_tokens") or 0),
            }
    except Exception:  # noqa: BLE001 - usage must never break a call
        usage = {}
    return usage


class LLMOutputError(RuntimeError):
    """Base typed failure for a model response that cannot be used safely."""

    category = "MODEL"

    def __init__(
        self,
        message: str,
        *,
        stage: str = "",
        raw: str = "",
        diagnostics: list[Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        # Structured parser errors can contain the rejected private input.
        # Keep typed failure/count metadata, never model response text.
        self.raw = "[REDACTED]" if raw else ""
        self.diagnostics = [{"error_count": len(diagnostics or [])}] if diagnostics else []


class LLMEmptyResponseError(LLMOutputError):
    """The model returned no usable text content."""


class LLMMalformedJSONError(LLMOutputError):
    """The model returned text that is not valid JSON."""


class LLMSchemaError(LLMOutputError):
    """The model returned JSON that does not satisfy the requested schema."""

    def __init__(self, message: str, *, schema: str = "", **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.schema = schema


_FENCE_RE = re.compile(r"^\s*```(?:json|JSON)?[ \t]*\r?\n?(.*?)\r?\n?\s*```\s*$", re.DOTALL)


def _content_block_to_text(block: Any) -> str:
    if isinstance(block, str):
        return block
    if isinstance(block, dict):
        if "text" in block:
            return str(block["text"])
        if block.get("type") == "text" and "content" in block:
            return str(block["content"])
        return ""
    text = getattr(block, "text", None)
    if isinstance(text, str):
        return text
    return ""


def normalize_ai_content(response: Any) -> str:
    """Return plain text for an LLM response across provider representations.

    Handles plain strings, ``AIMessage``-like objects (``.content`` as str or
    list of blocks), content-block lists, and dicts with ``content``/``text``.
    Never returns an object repr for a well-formed message.
    """
    if response is None:
        return ""
    if isinstance(response, str):
        return response
    if isinstance(response, (list, tuple)):
        return "".join(_content_block_to_text(block) for block in response)
    if isinstance(response, dict):
        for key in ("content", "text"):
            if key in response:
                return normalize_ai_content(response[key])
        return ""
    content = getattr(response, "content", None)
    if content is not None:
        return normalize_ai_content(content)
    text = getattr(response, "text", None)
    if isinstance(text, str):
        return text
    return str(response)


def _strip_code_fences(text: str) -> str:
    match = _FENCE_RE.match(text.strip())
    return match.group(1).strip() if match else text.strip()


def _candidate_json_spans(text: str) -> list[str]:
    spans = [text]
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end > start:
            spans.append(text[start : end + 1])
    return spans


def parse_json_content(response: Any, *, stage: str = "") -> Any:
    """Normalize an LLM response and parse it as JSON.

    Raises a typed :class:`LLMOutputError` subclass rather than returning a
    partially parsed value or raising a bare ``JSONDecodeError``.
    """
    text = _strip_code_fences(_untrusted_model_text(response, stage=stage))
    if not text:
        raise LLMEmptyResponseError("model returned an empty response", stage=stage, raw="")
    last_error: Exception | None = None
    for candidate in _candidate_json_spans(text):
        try:
            return json.loads(candidate)
        except json.JSONDecodeError as exc:  # pragma: no cover - message varies
            last_error = exc
    raise LLMMalformedJSONError(
        "model returned malformed JSON",
        stage=stage,
        raw=text,
        diagnostics=[str(last_error)] if last_error else [],
    )


def parse_structured(response: Any, schema: type[BaseModel] | None = None, *, stage: str = "") -> Any:
    """Parse a JSON response into a Pydantic model, or a typed failure.

    When ``schema`` is ``None`` the parsed JSON value is returned unchanged.
    """
    data = parse_json_content(response, stage=stage)
    if schema is None:
        return data
    try:
        return schema.model_validate(data)
    except ValidationError as exc:
        raise LLMSchemaError(
            f"model output does not satisfy {getattr(schema, '__name__', 'schema')}",
            schema=getattr(schema, "__name__", ""),
            stage=stage,
            raw=normalize_ai_content(response),
            diagnostics=exc.errors(),
        ) from None


def invoke_model(model: Any, prompt: Any) -> Any:
    """Invoke an injected model or callable uniformly."""
    from src.agents.answer_privacy import sanitize

    prompt = sanitize(prompt)
    try:
        return model.invoke(prompt) if hasattr(model, "invoke") else model(prompt)
    except Exception:
        # Providers may echo rejected input in their exception/traceback.
        raise LLMOutputError("model invocation failed; private detail withheld") from None


def _untrusted_model_text(response: Any, *, stage: str = "") -> str:
    from src.etl.content_boundary import SourceRole, as_data, label_untrusted

    try:
        return as_data(label_untrusted(SourceRole.MODEL_OUTPUT, normalize_ai_content(response)))
    except (TypeError, ValueError):
        raise LLMOutputError("model output exceeds its bounded data contract", stage=stage) from None


def invoke_text(model: Any, prompt: Any) -> str:
    """Invoke a model and return normalized plain-text content."""
    return _untrusted_model_text(invoke_model(model, prompt))


def invoke_structured(model: Any, prompt: Any, schema: type[BaseModel], *, stage: str = "") -> Any:
    """Invoke a model and enforce a typed structured-output contract."""
    from src.agents.answer_privacy import sanitize

    contract = schema.model_json_schema()
    if sanitize(contract) != contract:
        raise LLMSchemaError("private data in model output contract", stage=stage)
    response = invoke_model(model, prompt)
    _LAST_USAGE.set(_usage_from_response(response))
    return parse_structured(response, schema, stage=stage)


def _in_test_process() -> bool:
    import sys

    return "unittest" in sys.modules or "pytest" in sys.modules


def _load_dotenv() -> None:
    if os.environ.get("GCE_SKIP_DOTENV") == "1" or _in_test_process():
        return
    try:
        from dotenv import load_dotenv

        import src.paths as paths
        env_path = paths.PROJECT_ROOT / ".env"
        if env_path.exists():
            load_dotenv(env_path, override=False)
    except Exception:
        pass


_load_dotenv()


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _provider_env(name: str) -> str:
    """Read the provider setting mapped by the private Next runtime loader."""
    return _env(f"GCE_{name}") or _env(name)


def _active_provider() -> str:
    provider = _env("GCE_LLM_PROVIDER").lower()
    if provider in PROVIDERS:
        return provider
    for name, (key_env, *_rest) in PROVIDERS.items():
        if _provider_env(key_env):
            return name
    return ""


def _package_available(provider: str) -> tuple[bool, str]:
    module = PROVIDERS[provider][3]
    if importlib.util.find_spec(module) is None:
        return False, f"{module} not installed (run: pip install -r requirements.txt = editable install of pyproject.toml)"
    return True, ""


def llm_enabled() -> bool:
    """True when an LLM provider key is configured AND its package is installed."""
    provider = _active_provider()
    if not provider:
        return False
    has_key = bool(_provider_env(PROVIDERS[provider][0]))
    package_ok, _ = _package_available(provider)
    return has_key and package_ok


@functools.lru_cache(maxsize=1)
def build_llm() -> Any | None:
    """Build a LangChain chat model from environment, or None (deterministic).

    Returns None when no provider/key is configured, or when the provider's
    LangChain package is not installed.
    """
    provider = _active_provider()
    if not provider:
        logger.info("LLM disabled: no provider key set; using deterministic fallback")
        return None

    key_env, model_env, default_model, _module = PROVIDERS[provider]
    api_key = _provider_env(key_env)
    if not api_key:
        logger.info("LLM disabled: %s not set; using deterministic fallback", key_env)
        return None

    package_ok, package_error = _package_available(provider)
    if not package_ok:
        logger.warning("LLM disabled: %s", package_error)
        return None

    model = _provider_env(model_env) or default_model
    # A model call without a timeout can hang the worker loop forever (a
    # stuck leased command silently blocks every later command). Bound each
    # call and let the retry policy treat the timeout as transient.
    try:
        timeout_seconds = float(os.environ.get("GCE_LLM_TIMEOUT_SECONDS", "120").strip() or "120")
    except ValueError:
        timeout_seconds = 120.0
    timeout_seconds = max(10.0, min(timeout_seconds, 600.0))
    try:
        if provider == "openai":
            from langchain_openai import ChatOpenAI

            built = ChatOpenAI(model=model, api_key=api_key, temperature=0, timeout=timeout_seconds, max_retries=2)
        elif provider == "anthropic":
            from langchain_anthropic import ChatAnthropic

            built = ChatAnthropic(model=model, api_key=api_key, temperature=0, timeout=timeout_seconds, max_retries=2)
        else:
            from langchain_deepseek import ChatDeepSeek

            built = ChatDeepSeek(model=model, api_key=api_key, temperature=0, timeout=timeout_seconds, max_retries=2)
    except ImportError as exc:
        logger.warning("LLM disabled: provider import failed: %s", exc)
        return None

    logger.info("LLM enabled: %s/%s", provider, model)
    return built


def llm_status() -> dict[str, Any]:
    """Describe the active LLM configuration (never leaks the secret value)."""
    provider = _active_provider()
    if not provider:
        return {
            "enabled": False,
            "configured": False,
            "provider": None,
            "model": None,
            "reason": "no provider key set (DEEPSEEK_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY)",
            "deterministic_fallback": True,
        }

    key_env, model_env, default_model, _module = PROVIDERS[provider]
    has_key = bool(_provider_env(key_env))
    package_ok, package_error = _package_available(provider)
    enabled = has_key and package_ok
    reason = ""
    if not has_key:
        reason = f"{key_env} not set"
    elif not package_ok:
        reason = package_error
    model = _provider_env(model_env) or default_model
    return {
        "enabled": enabled,
        "configured": has_key,
        "provider": provider,
        "model": model,
        "reason": reason,
        "deterministic_fallback": not enabled,
    }


def build_jev_client():
    """Build a JEV client: TypeSafe (typed LLM decisions) when configured, else conservative."""
    if _env("TYPESAFE_API_KEY"):
        from src.agents.jev import TypeSafeJEVClient

        return TypeSafeJEVClient()
    from src.agents.jev import ConservativeJEVClient

    return ConservativeJEVClient()


def build_url_importer():
    """Deterministic URL importer (no model); the shared graph orchestrates it."""
    from src.etl.url_import import UrlImporter

    return UrlImporter()


def build_jd_analysis_agent():
    from src.agents.jd_analysis import JDAnalysisAgent

    return JDAnalysisAgent(model=build_llm())


def build_candidate_matcher():
    from src.agents.candidate_matching import CandidateMatcher
    from src.agents.evidence.adjacency import load_adjacency

    # W2: the model-assisted matcher also carries the adjacency graph (the
    # deterministic fallback inside it scores peer-industry coverage).
    return CandidateMatcher(model=build_llm(), adjacency=load_adjacency())


def build_policy_engine():
    from src.workflow.policy import PolicyEngine

    return PolicyEngine()

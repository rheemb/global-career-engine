"""C3 observability — every LLM invocation is recorded, never silent (W1, gap G4).

The owner's complaint was \"black box\": deterministic fallbacks happened without
a trace. This module is the anti-blackbox contract from
docs/freebuff/sugg_arch/02-architecture-blueprint.md §C3:

- every model invocation produces one :class:`AgentInvocation`;
- every invocation is written as one JSON line to ``logs/llm/invocations.jsonl``
  (rotation at 10 MB → ``.1``) and summarized as a terminal one-liner;
- ``GCE_LLM_PROMPT_LOGGING`` controls depth: ``metadata`` (default) keeps shapes only; explicit ``full`` keeps only
  privacy-projected prompt and response text;
  ``off`` keeps the file silent (the terminal line always prints);
- API keys are never logged — payloads are key-material-blocked defensively.

The UI Pipeline view and drawer Activity read the *store's* invocation
summaries (W8); the JSONL is the deep-debug source.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from contextvars import ContextVar
from typing import Callable as _Callable

from pydantic import BaseModel, Field

from src.agents import llm as llm_mod
from src.agents.answer_privacy import sanitize, diagnostic_text

logger = logging.getLogger("agents.observability")

#: Serializes JSONL appends (and the size-based rotation check) across threads.
_JSONL_WRITE_LOCK = threading.Lock()

#: W8 (G19): active per-workflow invocation sink, bound around command
#: execution by the worker/UI server. ContextVar (not a global) so concurrent
#: workers never cross-write summaries. Empty when unbound — agents then log
#: to the JSONL/terminal only, exactly as before.
_ACTIVE_SINK: ContextVar[_Callable[[AgentInvocation], None] | None] = ContextVar("gce_invocation_sink", default=None)


def bind_invocation_sink(sink: _Callable[[AgentInvocation], None]) -> object:
    """Bind a per-workflow sink for the current execution context.

    Returns a token; call :func:`reset_invocation_sink` with it (or use
    :func:`invocation_sink_scope`). Never raises.
    """
    try:
        return _ACTIVE_SINK.set(sink)
    except Exception:  # noqa: BLE001 - observability must never raise into callers
        return None


def reset_invocation_sink(token: object) -> None:
    try:
        if token is not None:
            _ACTIVE_SINK.reset(token)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001
        pass


def current_workflow_id() -> str:
    """The workflow bound in this execution context, or ``''``."""
    try:
        return str(getattr(_ACTIVE_SINK.get(), "workflow_id", "") or "")
    except Exception:  # noqa: BLE001
        return ""


class _WorkflowSink:
    """Route invocations to a store event row for one workflow.

   Kept minimal by design: the payload mirrors :class:`AgentInvocation`
    metadata (no prompt text — the JSONL stays the deep-debug source, doc 03
    §agent-system-spec). Idempotent per invocation via the store's
    deterministic event ids.
    """

    def __init__(self, store: Any, workflow_id: str) -> None:
        self.store = store
        self.workflow_id = str(workflow_id or "")

    def __call__(self, invocation: AgentInvocation) -> None:
        if not self.workflow_id:
            return
        try:
            self.store.record_workflow_events(
                self.workflow_id,
                [
                    {
                        "event_type": "LLM_INVOCATION",
                        "stage": str(invocation.stage or ""),
                        "agent": str(invocation.agent or ""),
                        "mode": str(invocation.mode or ""),
                        "provider": str(invocation.provider or ""),
                        "model": str(invocation.model or ""),
                        "parsed_ok": bool(invocation.parsed_ok),
                        "duration_ms": int(invocation.duration_ms or 0),
                        "error": "invocation failed; private error detail withheld" if invocation.error else "",
                        "invocation_id": str(invocation.invocation_id or ""),
                    }
                ],
            )
        except Exception:  # noqa: BLE001 - sink must never break a run
            pass


def workflow_sink(store: Any, workflow_id: str) -> _Callable[[AgentInvocation], None]:
    """A sink that persists one ``LLM_INVOCATION`` event row per invocation."""
    return _WorkflowSink(store, workflow_id)


def invocation_sink_scope(store: Any, workflow_id: str) -> Any:
    """Context manager binding a workflow sink for the wrapped block."""

    class _Scope:
        def __enter__(self) -> "_Scope":
            self.token = bind_invocation_sink(workflow_sink(store, workflow_id))
            return self

        def __exit__(self, *exc: object) -> None:
            reset_invocation_sink(getattr(self, "token", None))

    return _Scope()

INVOCATIONS_ENV = "GCE_LLM_PROMPT_LOGGING"
#: Logging depths: full (prompts+responses), metadata (shapes only), off.
LOG_LEVELS = ("full", "metadata", "off")
#: File rotation threshold; a log line is far below this, so rotation is 1:1.
_ROTATE_BYTES = 10 * 1024 * 1024

# Defensive key-material blocker: any value assigned to a key whose name looks
# secret is replaced; secret-shaped values are caught anywhere. Keys are
# *never* logged (README non-negotiable 6).
# Anchored at the key's end (with a _ boundary) so benign numeric counters
# like "input_tokens" / "total_tokens" pass through unredacted while real
# secret names (api_key, auth_token, secret, password, authorization) still
# match. The secret-VALUE regex below is the second safety net.
_SECRET_KEY_RE = re.compile(r"(^|_)(api[_-]?key|token|secret|password|authorization)$", re.IGNORECASE)
_SECRET_VALUE_RE = re.compile(r"(sk-[A-Za-z0-9]{16,}|Bearer\s+\S{16,})")

PromptLoggingMode = Literal["full", "metadata", "off"]


def logging_mode() -> PromptLoggingMode:
    """Active prompt-logging depth: full | metadata | off."""
    raw = os.environ.get(INVOCATIONS_ENV, "metadata").strip().lower()
    return raw if raw in LOG_LEVELS else "metadata"  # type: ignore[return-value]


def _scrub(value: Any) -> Any:
    """Recursively drop secret-looking values from a JSON-ish structure."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            key_s = str(key)
            if _SECRET_KEY_RE.search(key_s):
                cleaned[key_s] = "[REDACTED]"
            else:
                cleaned[key_s] = _scrub(item)
        return cleaned
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    if isinstance(value, str):
        return "[REDACTED]" if _SECRET_VALUE_RE.search(value) else value
    return value


def _logs_dir() -> Path:
    """JSONL directory: ``GCE_LLM_LOG_DIR`` override, else ``<project>/logs/llm``."""
    override = os.environ.get("GCE_LLM_LOG_DIR", "").strip()
    if override:
        return Path(override)
    from src.paths import PROJECT_ROOT

    from src.paths import LOG_ROOT
    return LOG_ROOT / "llm"


def invocations_path() -> Path:
    """Deep-debug JSONL sink (``logs/llm/invocations.jsonl``)."""
    return _logs_dir() / "invocations.jsonl"


def _rotated_path() -> Path:
    return _logs_dir() / "invocations.jsonl.1"


class AgentInvocation(BaseModel):
    """C3 envelope — one row per model/chain invocation."""

    invocation_id: str
    stage: str
    agent: str
    mode: Literal["model", "deterministic", "repaired"]
    provider: str = ""
    model: str = ""
    prompt: str = ""
    raw_response: str = ""
    parsed_ok: bool = True
    duration_ms: int = 0
    error: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    logged_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


def _llm_describe() -> tuple[str, str]:
    """Active (provider, model) without touching key material."""
    try:
        status = llm_mod.llm_status()
        return str(status.get("provider") or ""), str(status.get("model") or "")
    except Exception:  # noqa: BLE001 - observability must never raise into callers
        return "", ""


def observe(invocation: AgentInvocation) -> None:
    """The single sink: JSONL append + terminal one-liner.

    Logging depth is enforced *here* so every caller gets the same contract:
    ``off`` writes no file, ``metadata`` stores shapes/lengths instead of prompt
    and response text; explicit ``full`` stores privacy-projected career text
    only. Unscoped payloads and error bodies remain withheld.
    The terminal line always prints. Never raises into the caller — an
    observability failure must not break a workflow run.
    """
    try:
        # Mutate the diagnostic envelope only, never the actual human/model result.
        for field in ("prompt", "raw_response"):
            value = getattr(invocation, field)
            setattr(invocation, field, diagnostic_text(value) if logging_mode() == "full" else _shape_of(value))
        if invocation.error:
            invocation.error = "invocation failed; private error detail withheld"
        row = invocation.model_dump()
        mode = logging_mode()
        if mode != "off":
            if mode == "metadata":
                row["prompt"] = f"str[{len(row.get('prompt') or '')}]"
                row["raw_response"] = f"str[{len(row.get('raw_response') or '')}]"
            line = json.dumps(_scrub(row), ensure_ascii=False)
            path = invocations_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            # One writer at a time: concurrent worker threads (or a worker plus
            # the UI server) append to the same JSONL; interleaved writes would
            # otherwise split lines mid-record.
            with _JSONL_WRITE_LOCK:
                if path.exists() and path.stat().st_size + len(line) + 1 > _ROTATE_BYTES:
                    _rotated_path().unlink(missing_ok=True)
                    path.replace(_rotated_path())
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
        # The terminal line always prints — the owner's "at least on terminal" rule.
        print(
            f"[llm] stage={invocation.stage} agent={invocation.agent} "
            f"mode={invocation.mode} parse={'ok' if invocation.parsed_ok else 'failed'} "
            f"{invocation.duration_ms}ms"
            + (f" FAILED: {invocation.error[:200]}" if not invocation.parsed_ok else "")
        )
    except Exception as exc:  # noqa: BLE001 - sink must never break the caller
        logger.warning("observability sink failed (%s)", type(exc).__name__)


def _shape_of(payload: Any) -> str:
    """Compact shape description for ``metadata`` logging depth."""
    if isinstance(payload, str):
        return f"str[{len(payload)}]"
    if isinstance(payload, dict):
        return "{" + ", ".join(f"{key}: {_shape_of(item)}" for key, item in list(payload.items())[:12]) + "}"
    if isinstance(payload, (list, tuple)):
        return f"list[{len(payload)}]<{_shape_of(payload[0]) if payload else ''}>"
    return type(payload).__name__


def _render_inputs(inputs: Any) -> str:
    """Prompt-preserving text rendering of chain inputs for the JSONL."""
    if isinstance(inputs, dict):
        return "\n".join(f"{key}: {value}" for key, value in inputs.items())
    return str(inputs)


def run_chain(
    chain: Callable[[Any], Any],
    inputs: Any,
    *,
    stage: str,
    agent: str,
    fallback: Callable[[Any], Any] | None = None,
) -> tuple[Any, AgentInvocation]:
    """Invoke an LCEL chain (or model callable) with full C3 tracking.

    On failure with a ``fallback`` provided, the deterministic result is
    returned and the invocation records ``mode=\"deterministic\"`` — the
    fallback is a *logged strategy*, never a silent path.
    """
    provider, model = _llm_describe()
    started = time.monotonic()
    prompt_text = _render_inputs(inputs) if logging_mode() == "full" else _shape_of(inputs)
    try:
        safe_inputs = sanitize(inputs)
        out = chain.invoke(safe_inputs) if hasattr(chain, "invoke") else chain(safe_inputs)
        duration_ms = int((time.monotonic() - started) * 1000)
        invocation = AgentInvocation(
            invocation_id=f"inv-{int(time.time() * 1000):x}",
            stage=stage,
            agent=agent,
            mode="model",
            provider=provider,
            model=model,
            prompt=prompt_text,
            raw_response=(llm_mod.normalize_ai_content(out) if logging_mode() == "full" else _shape_of(out)),
            parsed_ok=True,
            duration_ms=duration_ms,
        )
        observe(invocation)
        _notify_sink(invocation)
        return out, invocation
    except Exception as exc:  # noqa: BLE001 - tracked, then handled by fallback policy
        duration_ms = int((time.monotonic() - started) * 1000)
        if fallback is not None:
            try:
                out = fallback(inputs)
                invocation = AgentInvocation(
                    invocation_id=f"inv-{int(time.time() * 1000):x}",
                    stage=stage,
                    agent=agent,
                    mode="deterministic",
                    provider=provider,
                    model=model,
                    prompt=prompt_text,
                    raw_response="",
                    parsed_ok=False,
                    duration_ms=duration_ms,
                    error=str(exc)[:500],
                )
                observe(invocation)
                _notify_sink(invocation)
                return out, invocation
            except Exception as fallback_exc:  # noqa: BLE001 - report the original failure
                invocation = AgentInvocation(
                    invocation_id=f"inv-{int(time.time() * 1000):x}",
                    stage=stage,
                    agent=agent,
                    mode="deterministic",
                    provider=provider,
                    model=model,
                    prompt=prompt_text,
                    parsed_ok=False,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    error=f"model: {str(exc)[:200]} | fallback: {str(fallback_exc)[:200]}",
                )
                observe(invocation)
                raise llm_mod.LLMOutputError("model and fallback failed; private detail withheld", stage=stage) from None
        invocation = AgentInvocation(
            invocation_id=f"inv-{int(time.time() * 1000):x}",
            stage=stage,
            agent=agent,
            mode="model",
            provider=provider,
            model=model,
            prompt=prompt_text,
            parsed_ok=False,
            duration_ms=duration_ms,
            error=str(exc)[:500],
        )
        observe(invocation)
        _notify_sink(invocation)
        if isinstance(exc, llm_mod.LLMOutputError):
            raise
        raise llm_mod.LLMOutputError("model invocation failed; private detail withheld", stage=stage) from None


def _notify_sink(invocation: AgentInvocation) -> None:
    """Forward an invocation to the bound per-workflow sink (if any)."""
    try:
        sink = _ACTIVE_SINK.get()
        if sink is not None:
            sink(invocation)
    except Exception:  # noqa: BLE001 - sink must never break the caller
        pass


def invoke_structured_tracked(
    model: Any,
    prompt: Any,
    schema: type[BaseModel],
    *,
    stage: str,
    agent: str,
) -> Any:
    """``llm.invoke_structured`` with a C3 invocation record.

    Failure semantics are unchanged (typed :class:`agents.llm.LLMOutputError`
    propagates); the invocation is recorded before the error travels.
    """
    provider, model_name = _llm_describe()
    prompt_text = llm_mod.normalize_ai_content(prompt) if logging_mode() == "full" else _shape_of(prompt)
    started = time.monotonic()
    try:
        out = llm_mod.invoke_structured(model, prompt, schema, stage=stage)
        usage = llm_mod.last_token_usage()
        invocation = AgentInvocation(
            invocation_id=f"inv-{int(time.time() * 1000):x}",
            stage=stage,
            agent=agent,
            mode="model",
            provider=provider,
            model=model_name,
            prompt=prompt_text,
            raw_response="",
            parsed_ok=True,
            duration_ms=int((time.monotonic() - started) * 1000),
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            total_tokens=int(usage.get("total_tokens") or 0),
        )
        observe(invocation)
        _notify_sink(invocation)
        return out
    except Exception as exc:  # noqa: BLE001 - record then re-raise unchanged
        invocation = AgentInvocation(
            invocation_id=f"inv-{int(time.time() * 1000):x}",
            stage=stage,
            agent=agent,
            mode="model",
            provider=provider,
            model=model_name,
            prompt=prompt_text,
            parsed_ok=False,
            duration_ms=int((time.monotonic() - started) * 1000),
            error=f"{type(exc).__name__}: {str(exc)[:400]}",
        )
        observe(invocation)
        _notify_sink(invocation)
        if isinstance(exc, llm_mod.LLMOutputError):
            raise
        raise llm_mod.LLMOutputError("model invocation failed; private detail withheld", stage=stage) from None


__all__ = [
    "INVOCATIONS_ENV",
    "LOG_LEVELS",
    "AgentInvocation",
    "invocations_path",
    "invoke_structured_tracked",
    "logging_mode",
    "observe",
    "run_chain",
    "bind_invocation_sink",
    "reset_invocation_sink",
    "current_workflow_id",
    "workflow_sink",
    "invocation_sink_scope",
]

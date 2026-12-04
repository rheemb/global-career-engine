"""W1 L6 observability tests + payload-shape checks (gaps G4, C3 contract).

Verifies the anti-blackbox contract: one invocation ⇒ one JSONL line with all
C3 fields; ``off`` mode ⇒ terminal line only (file untouched); no API key
material anywhere in the log; rotation at threshold; the analyzer's
deterministic fallback is recorded (mode-badge data source); and the
capabilities payload exposes ``llm_mode`` (doc 06 L3 payload-shape rule).
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from pydantic import BaseModel

from agents import observability as obs
from agents.observability import AgentInvocation, invocations_path, logging_mode, observe, run_chain


@contextmanager
def _temp_sink():
    """Redirect the JSONL sink into a fresh temp dir; yield a line reader."""
    with tempfile.TemporaryDirectory() as tmp:
        env_patcher = patch.dict(os.environ, {"GCE_LLM_LOG_DIR": tmp})
        env_patcher.start()
        try:
            yield lambda: [
                json.loads(line)
                for line in (invocations_path().read_text(encoding="utf-8").splitlines() if invocations_path().exists() else [])
                if line.strip()
            ]
        finally:
            env_patcher.stop()


class _TempRoot(unittest.TestCase):
    """Redirect the JSONL sink into a temp dir for the duration of a test."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        env_patcher = patch.dict(os.environ, {"GCE_LLM_LOG_DIR": self._tmp.name})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def _read_lines(self) -> list[dict]:
        path = invocations_path()
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class InvocationRecordingTests(_TempRoot):
    def test_one_invocation_writes_one_c3_line(self) -> None:
        observe(
            AgentInvocation(
                invocation_id="inv-1",
                stage="jd_analysis",
                agent="jd_analyzer",
                mode="model",
                provider="openai",
                model="gpt-4o-mini",
                prompt="analyze this",
                raw_response="{\"ok\": true}",
                parsed_ok=True,
                duration_ms=123,
            )
        )
        lines = self._read_lines()
        self.assertEqual(len(lines), 1)
        row = lines[0]
        for field in (
            "invocation_id",
            "stage",
            "agent",
            "mode",
            "provider",
            "model",
            "prompt",
            "raw_response",
            "parsed_ok",
            "duration_ms",
            "error",
            "logged_at",
        ):
            self.assertIn(field, row)

    def test_off_mode_writes_no_file_but_terminal_line_still_prints(self) -> None:
        with patch.dict(os.environ, {"GCE_LLM_PROMPT_LOGGING": "off"}):
            self.assertEqual(logging_mode(), "off")
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                observe(
                    AgentInvocation(
                        invocation_id="inv-2", stage="s", agent="a", mode="model", parsed_ok=True, duration_ms=5
                    )
                )
            self.assertFalse(invocations_path().exists())
            terminal = buffer.getvalue()
            self.assertIn("[llm]", terminal)
            self.assertIn("stage=s", terminal)
            self.assertIn("mode=model", terminal)

    def test_no_key_material_in_log(self) -> None:
        with patch.dict(os.environ, {"GCE_LLM_PROMPT_LOGGING": "full"}):
            observe(
                AgentInvocation(
                    invocation_id="inv-3",
                    stage="s",
                    agent="a",
                    mode="model",
                    prompt="OPENAI_API_KEY=sk-abc123defghijklmnop and sk-realkey12345678901234",
                    raw_response="Authorization: Bearer abcdefghijklmnopqrst",
                    parsed_ok=True,
                )
            )
        text = invocations_path().read_text(encoding="utf-8")
        self.assertNotIn("sk-abc123defghijklmnop", text)
        self.assertNotIn("sk-realkey12345678901234", text)
        self.assertNotIn("abcdefghijklmnopqrst", text)
        self.assertIn("[REDACTED]", text)

    def test_rotation_moves_file_to_dot1(self) -> None:
        path = invocations_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x" * (obs._ROTATE_BYTES - 10), encoding="utf-8")  # noqa: SLF001
        observe(AgentInvocation(invocation_id="inv-4", stage="s", agent="a", mode="model", parsed_ok=True))
        self.assertTrue(Path(str(path) + ".1").exists())
        self.assertEqual(len(self._read_lines()), 1)

    def test_run_chain_success_records_model_invocation(self) -> None:
        class _Chain:
            def invoke(self, _inputs):
                return {"ok": 1}

        out, invocation = run_chain(_Chain(), {"q": "x"}, stage="test_stage", agent="test_agent")
        self.assertEqual(out, {"ok": 1})
        self.assertEqual(invocation.mode, "model")
        self.assertTrue(invocation.parsed_ok)
        self.assertEqual(self._read_lines()[-1]["stage"], "test_stage")

    def test_invoke_structured_tracked_captures_token_usage(self) -> None:
        from agents import llm as llm_mod
        from agents.observability import invoke_structured_tracked

        class _UsageMessage:
            def __init__(self, content: str) -> None:
                self.content = content
                self.usage_metadata = {"input_tokens": 1500, "output_tokens": 420, "total_tokens": 1920}

        class _Model:
            def invoke(self, _prompt):
                return _UsageMessage('{"summary": "s", "rewritten_bullets": []}')

        class _Draft(BaseModel):
            summary: str = ""

        with _temp_sink() as sink:
            parsed = invoke_structured_tracked(_Model(), "prompt text", _Draft, stage="resume_tailoring", agent="resume_tailor")
            rows = sink()

        self.assertEqual(parsed.summary, "s")
        self.assertTrue(rows)
        row = rows[-1]
        self.assertEqual(row["stage"], "resume_tailoring")
        self.assertEqual(row["input_tokens"], 1500)
        self.assertEqual(row["output_tokens"], 420)
        self.assertEqual(row["total_tokens"], 1920)
        # The per-context last-usage helper agrees with the captured row.
        self.assertEqual(llm_mod.last_token_usage()["total_tokens"], 1920)

    def test_invoke_structured_tracked_without_usage_reports_zeroes(self) -> None:
        from agents.observability import invoke_structured_tracked

        class _PlainMessage:
            def __init__(self, content: str) -> None:
                self.content = content

        class _Model:
            def invoke(self, _prompt):
                return _PlainMessage('{"summary": "s"}')

        class _Draft(BaseModel):
            summary: str = ""

        with _temp_sink() as sink:
            invoke_structured_tracked(_Model(), "p", _Draft, stage="s2", agent="a2")
            row = sink()[-1]

        self.assertEqual(row["input_tokens"], 0)
        self.assertEqual(row["output_tokens"], 0)
        self.assertEqual(row["total_tokens"], 0)

    def test_run_chain_fallback_is_a_logged_deterministic_strategy(self) -> None:
        class _Chain:
            def invoke(self, _inputs):
                raise RuntimeError("model exploded")

        out, invocation = run_chain(
            _Chain(), {"q": "x"}, stage="test_stage", agent="test_agent", fallback=lambda _inputs: "det-result"
        )
        self.assertEqual(out, "det-result")
        self.assertEqual(invocation.mode, "deterministic")
        self.assertFalse(invocation.parsed_ok)
        self.assertEqual(invocation.error, "invocation failed; private error detail withheld")
        self.assertNotIn("model exploded", invocation.error)
        row = self._read_lines()[-1]
        self.assertEqual(row["mode"], "deterministic")

    def test_run_chain_failure_without_fallback_raises_after_recording(self) -> None:
        class _Chain:
            def invoke(self, _inputs):
                raise RuntimeError("no fallback here")

        with self.assertRaises(RuntimeError):
            run_chain(_Chain(), {"q": "x"}, stage="s", agent="a")
        self.assertFalse(self._read_lines()[-1]["parsed_ok"])

    def test_metadata_mode_logs_shapes_not_prompts(self) -> None:
        with patch.dict(os.environ, {"GCE_LLM_PROMPT_LOGGING": "metadata"}):
            observe(
                AgentInvocation(
                    invocation_id="inv-5",
                    stage="s",
                    agent="a",
                    mode="model",
                    prompt="secret prompt text that must not be stored",
                    parsed_ok=True,
                )
            )
        row = self._read_lines()[-1]
        self.assertNotIn("secret prompt text", row["prompt"])


class CapabilitiesPayloadShapeTests(unittest.TestCase):
    def test_capabilities_exposes_llm_mode(self) -> None:
        from workflow.ui_data import capabilities_payload

        payload = capabilities_payload()
        self.assertTrue(payload["ok"])
        self.assertIn(payload["llm_mode"], {"model", "deterministic"})
        # Contract: the badge never has to infer the mode from other fields.
        self.assertEqual(payload["llm_mode"], "model" if payload["llm"]["enabled"] else "deterministic")


class AnalyzerFallbackRecordingTests(unittest.TestCase):
    """The analyzer's deterministic path is a *recorded* strategy (G4)."""

    def test_deterministic_fallback_emits_invocation_with_mode(self) -> None:
        from src.etl.jd_extraction import (
            JDExtractionContent,
            JDExtractionMethod,
            JDExtractionResult,
            JDExtractionSource,
            JDExtractionStatus,
        )
        from agents.jd_analysis import JDAnalysisAgent

        extraction = JDExtractionResult(
            status=JDExtractionStatus.SUCCESS,
            source=JDExtractionSource(original_url="https://example.com/job"),
            content=JDExtractionContent(
                title="Data Engineer",
                company="Acme",
                plain_text="Requirements: 3+ years of Python and SQL experience. Preferred: Airflow.",
            ),
            method=JDExtractionMethod.JSON_LD,
        )

        with _temp_sink() as sink:
            analysis = JDAnalysisAgent(model=None).analyze(extraction, "rev-1")
            rows = sink()

        self.assertEqual(analysis.mode, "deterministic")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["stage"], "jd_analysis")
        self.assertEqual(rows[0]["agent"], "jd_analyzer")
        self.assertEqual(rows[0]["mode"], "deterministic")

    def test_model_path_records_model_invocation(self) -> None:
        from src.etl.jd_extraction import (
            JDExtractionContent,
            JDExtractionMethod,
            JDExtractionResult,
            JDExtractionSource,
            JDExtractionStatus,
        )
        from agents.jd_analysis import JDAnalysisAgent

        extraction = JDExtractionResult(
            status=JDExtractionStatus.SUCCESS,
            source=JDExtractionSource(original_url="https://example.com/job"),
            content=JDExtractionContent(
                title="Data Engineer",
                company="Acme",
                plain_text="Requirements: Python and SQL required.",
            ),
            method=JDExtractionMethod.JSON_LD,
        )

        class _FakeModel:
            def invoke(self, _prompt):
                return (
                    '{"summary": "s", "requirements": [{"text": "Python and SQL", "kind": "REQUIRED",'
                    ' "source_span": "Python and SQL required.", "skills": ["python"], "tools": []}],'
                    ' "skills": ["python"], "tools": []}'
                )

        with _temp_sink() as sink:
            analysis = JDAnalysisAgent(model=_FakeModel()).analyze(extraction, "rev-1")
            rows = sink()

        self.assertEqual(analysis.mode, "model")
        self.assertTrue(any(row["mode"] == "model" for row in rows))


if __name__ == "__main__":
    unittest.main()

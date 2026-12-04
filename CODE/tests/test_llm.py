"""Phase 4 tests for the LLM boundary and agent factories.

Port of layoff-pilot/tests/test_llm.py with the provider env var and the factory
set retargeted to the new namespace. Hermetic: no network, no live provider.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from agents import llm


class LLMTests(unittest.TestCase):
    def test_build_llm_returns_none_without_key(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            llm.build_llm.cache_clear()
            self.assertFalse(llm.llm_enabled())
            self.assertIsNone(llm.build_llm())

    def test_llm_status_reports_disabled(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            llm.build_llm.cache_clear()
            status = llm.llm_status()
            self.assertFalse(status["enabled"])
            self.assertTrue(status["deterministic_fallback"])

    def test_llm_status_detects_openai(self) -> None:
        with patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}, clear=True):
            llm.build_llm.cache_clear()
            status = llm.llm_status()
            self.assertTrue(status["enabled"])
            self.assertEqual(status["provider"], "openai")

    def test_llm_status_detects_deepseek(self) -> None:
        with patch.dict("os.environ", {"GCE_LLM_PROVIDER": "deepseek", "DEEPSEEK_API_KEY": "sk-test"}, clear=True):
            llm.build_llm.cache_clear()
            status = llm.llm_status()
            self.assertTrue(status["enabled"])
            self.assertEqual(status["provider"], "deepseek")
            self.assertEqual(status["model"], "deepseek-chat")

    def test_factories_build_agents_without_llm(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            llm.build_llm.cache_clear()
            self.assertIsNotNone(llm.build_jd_analysis_agent())
            self.assertIsNotNone(llm.build_candidate_matcher())
            self.assertIsNotNone(llm.build_policy_engine())
            self.assertIsNotNone(llm.build_url_importer())
            self.assertIsNotNone(llm.build_jev_client())

    def test_next_runtime_settings_reach_deepseek_constructor(self) -> None:
        from pathlib import Path

        from src.runtime import configure_environment

        home = str(Path.home())
        settings = {"HOME": home, "USERPROFILE": home,
                    "GCE_NEXT_LLM_PROVIDER": "deepseek", "GCE_NEXT_DEEPSEEK_API_KEY": "fixture-key",
                    "GCE_NEXT_DEEPSEEK_MODEL": "fixture-model", "DEEPSEEK_API_KEY": "legacy-key"}
        self.addCleanup(llm.build_llm.cache_clear)
        with patch.dict("os.environ", settings, clear=True), patch("langchain_deepseek.ChatDeepSeek") as constructor:
            configure_environment()
            llm.build_llm.cache_clear()
            self.assertTrue(llm.llm_enabled())
            self.assertEqual(llm.llm_status()["model"], "fixture-model")
            self.assertIs(llm.build_llm(), constructor.return_value)
            self.assertEqual(constructor.call_args.kwargs["api_key"], "fixture-key")
            self.assertEqual(constructor.call_args.kwargs["model"], "fixture-model")


if __name__ == "__main__":
    unittest.main()

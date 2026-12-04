"""Discovery configuration settings — module + UI API routes.

Hermetic: temporary settings file via the existing ``settings file path``
patching approach (ui_data reads PROJECT_ROOT/data/settings.json), fake env,
no network. Covers plan doc 04 §1.2: file-visible config, env override
precedence, validation errors, secret-presence booleans, and the UI hook in
the Settings view.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import src.workflow.discovery_settings as disc
import src.workflow.ui_data as ui_data


class _SettingsFileCase(unittest.TestCase):
    """Point ui_data's settings path at a temp file for the duration."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.settings_path = Path(self.tmp.name) / "settings.json"
        patcher = mock.patch.object(ui_data, "_settings_path", return_value=self.settings_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._clean_env)

    def _clean_env(self) -> None:
        for key in ("GCE_DISCOVERY_MODE", "GCE_DISCOVERY_PROVIDERS", "GCE_SERPAPI_KEY", "GCE_BRAVE_API_KEY"):
            import os

            os.environ.pop(key, None)

    def _write(self, block: dict) -> None:
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        self.settings_path.write_text(json.dumps(block), encoding="utf-8")

    def _read(self) -> dict:
        return json.loads(self.settings_path.read_text(encoding="utf-8"))


class DiscoverySettingsModuleTests(_SettingsFileCase):
    def test_defaults_when_no_file_and_no_env(self) -> None:
        cfg = disc.load_discovery_settings()
        self.assertEqual(cfg["mode"], "free")
        self.assertEqual(cfg["providers"], {"jobspy": True, "brave": True, "serpapi": False, "greenhouse": False, "lever": False, "ashby": False})
        self.assertEqual(cfg["budgets"], {"brave_monthly": 900, "serpapi_monthly": 200, "greenhouse_monthly": 200, "lever_monthly": 200, "ashby_monthly": 200})

    def test_file_block_is_merged_and_other_keys_survive_save(self) -> None:
        self._write({"agent_paused": False, "ats_mode": True, "discovery": {"mode": "paid"}})
        cfg = disc.load_discovery_settings()
        self.assertEqual(cfg["mode"], "paid")
        self.assertEqual(cfg["providers"]["brave"], True)
        disc.save_discovery_settings({"providers": {"serpapi": True}})
        on_disk = self._read()
        # existing owner keys are preserved; discovery block merged, not replaced
        self.assertFalse(on_disk["agent_paused"])
        self.assertTrue(on_disk["ats_mode"])
        self.assertEqual(on_disk["discovery"]["mode"], "paid")
        self.assertTrue(on_disk["discovery"]["providers"]["serpapi"])

    def test_env_overrides_win_over_file(self) -> None:
        import os

        self._write({"discovery": {"mode": "paid"}})
        os.environ["GCE_DISCOVERY_MODE"] = "hybrid"
        cfg = disc.load_discovery_settings()
        self.assertEqual(cfg["mode"], "hybrid")
        os.environ["GCE_DISCOVERY_PROVIDERS"] = "jobspy"
        cfg = disc.load_discovery_settings()
        self.assertEqual(cfg["providers"], {"jobspy": True, "brave": False, "serpapi": False, "greenhouse": False, "lever": False, "ashby": False})

    def test_invalid_env_value_is_ignored_not_fatal(self) -> None:
        import os

        os.environ["GCE_DISCOVERY_MODE"] = "turbo"
        cfg = disc.load_discovery_settings()
        self.assertEqual(cfg["mode"], "free")

    def test_save_rejects_bad_values_and_writes_nothing(self) -> None:
        for bad in (
            {"mode": "everything"},
            {"providers": "yes"},
            {"budgets": {"brave_monthly": 10_000}},
            {"budgets": {"brave_monthly": "many"}},
            {"schedule": "whenever"},
            {"batch_import_cap": 0},
            {"score_threshold": 101},
        ):
            with self.assertRaises(ValueError):
                disc.save_discovery_settings(bad)
        self.assertFalse(self.settings_path.exists())

    def test_env_overrides_are_never_baked_into_file(self) -> None:
        import os

        os.environ["GCE_DISCOVERY_MODE"] = "paid"
        disc.save_discovery_settings({"mode": "free"})
        self.assertEqual(self._read()["discovery"]["mode"], "free")

    def test_payload_reports_provenance_and_key_presence_without_values(self) -> None:
        import os

        os.environ["GCE_SERPAPI_KEY"] = "super-secret-value"
        payload = disc.settings_payload()
        self.assertTrue(payload["ok"])
        self.assertIn("discovery", payload)
        self.assertEqual(payload["settings_file"], "data/settings.json")
        self.assertTrue(payload["serpapi_key_set"])
        self.assertFalse(payload["brave_key_set"])
        flat = json.dumps(payload)
        self.assertNotIn("super-secret-value", flat)
        self.assertNotIn("GCE_SERPAPI_KEY=", flat)

    def test_usage_line_renders_budget_progress(self) -> None:
        self._write({"discovery": {"usage": {"brave": {"month": disc.current_usage_month(), "count": 41}}}})
        payload = disc.settings_payload()
        self.assertIn("brave 41/900", payload["usage_line"])
        self.assertIn("serpapi 0/200", payload["usage_line"])


class DiscoverySettingsApiTests(unittest.TestCase):
    """The two /api/discovery/settings routes through the real dispatcher."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.settings_path = Path(self.tmp.name) / "settings.json"
        file_patcher = mock.patch.object(ui_data, "_settings_path", return_value=self.settings_path)
        file_patcher.start()
        self.addCleanup(file_patcher.stop)
        env_patcher = mock.patch.dict("os.environ", {}, clear=False)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        for key in ("GCE_DISCOVERY_MODE", "GCE_DISCOVERY_PROVIDERS", "GCE_SERPAPI_KEY", "GCE_BRAVE_API_KEY"):
            import os

            os.environ.pop(key, None)

    def test_get_returns_effective_settings(self) -> None:
        import src.workflow.ui_server as ui

        status, ctype, body = ui.route_get("/api/discovery/settings")
        self.assertEqual(status, 200)
        self.assertIn("application/json", ctype)
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["discovery"]["mode"], "free")
        self.assertIn("usage_line", payload)

    def test_post_saves_valid_payload_and_reflects_in_get(self) -> None:
        import src.workflow.ui_server as ui

        status, _, body = ui.route_post(
            "/api/discovery/settings",
            {"mode": "hybrid", "providers": {"serpapi": True}, "budgets": {"serpapi_monthly": 150}},
        )
        self.assertEqual(status, 200)
        saved = json.loads(body)
        self.assertEqual(saved["discovery"]["mode"], "hybrid")
        self.assertTrue(saved["discovery"]["providers"]["serpapi"])
        on_disk = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["discovery"]["budgets"]["serpapi_monthly"], 150)
        status2, _, body2 = ui.route_get("/api/discovery/settings")
        self.assertEqual(status2, 200)
        self.assertEqual(json.loads(body2)["discovery"]["mode"], "hybrid")

    def test_post_invalid_value_is_400(self) -> None:
        import src.workflow.ui_server as ui

        status, _, body = ui.route_post("/api/discovery/settings", {"mode": "turbo"})
        self.assertEqual(status, 400)
        self.assertIn("mode must be", json.loads(body)["error"])
        self.assertFalse(self.settings_path.exists())

    def test_settings_view_html_has_discovery_mount_point(self) -> None:
        html = (Path(__file__).resolve().parents[2] / "UI" / "index.html").read_text(encoding="utf-8")
        self.assertIn("view-settings", html)  # Settings view hosts the discovery config panel


if __name__ == "__main__":
    unittest.main()

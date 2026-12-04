"""Phase 15 tests: the destination is self-contained.

Scans the destination source for runtime imports of either source repository and
loads the core modules with only the destination on the path.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
_IMPORT_RE = re.compile(r"^\s*(?:from|import)\s+(layoff_pilot|career_voyage)\b", re.MULTILINE)


def _python_files() -> list[Path]:
    return [p for p in SRC.rglob("*.py") if "__pycache__" not in p.parts]


class RepoIsolationTests(unittest.TestCase):
    def test_no_source_repo_runtime_imports(self) -> None:
        offenders: list[str] = []
        for path in _python_files():
            text = path.read_text(encoding="utf-8", errors="ignore")
            if _IMPORT_RE.search(text):
                offenders.append(str(path.relative_to(SRC)))
        self.assertEqual(offenders, [], f"source-repo imports found: {offenders}")

    def test_no_sys_path_injection_into_source_repos(self) -> None:
        offenders: list[str] = []
        for path in _python_files():
            text = path.read_text(encoding="utf-8", errors="ignore")
            for line in text.splitlines():
                if "sys.path" in line and ("layoff_pilot" in line or "career_voyage" in line):
                    offenders.append(f"{path.name}: {line.strip()}")
        self.assertEqual(offenders, [])

    def test_core_modules_load_destination_only(self) -> None:
        import importlib

        for module in (
            "workflow.service",
            "workflow.ui_server",
            "workflow.recovery",
            "workflow.doctor",
            "etl.pipeline",
            "db.workflow_store",
        ):
            importlib.import_module(module)

    def test_vendored_jobspy_is_local(self) -> None:
        import etl.vendor.jobspy  # noqa: F401  (local package, not a source-repo path)

        vendor_file = Path(etl.vendor.jobspy.__file__).resolve()
        # Assert actual ownership, not a folder-name substring. A clean export
        # or differently named clone must still use its own vendored package.
        self.assertEqual(vendor_file, (SRC / "etl" / "vendor" / "jobspy" / "__init__.py").resolve())


if __name__ == "__main__":
    unittest.main()

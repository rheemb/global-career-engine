"""Phase 10 tests for the Base Resume Matrix registry.

Hermetic: temporary files and registry roots only. No network, no parser.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ingestion.contracts import DomainId, canonical_country_code, template_region_for
from ingestion.registry import BaseResumeRegistry, document_digest


class RegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.registry = BaseResumeRegistry(self.root / "base_resumes")
        self.resume = self.root / "resume.txt"
        self.resume.write_text("Alex Doe\n- Built Python pipelines", encoding="utf-8")

    def test_register_then_pin_exact_version(self) -> None:
        version = self.registry.register(self.resume, country_code="DE", domain_id=DomainId.DATA_ENGINEERING, filename="resume.txt")
        self.assertEqual(version.profile_id, "DE_DataEng_v1")
        self.assertEqual(version.version, 1)
        self.assertEqual(version.document_digest, document_digest(self.resume))

        resolved = self.registry.resolve("DE", DomainId.DATA_ENGINEERING)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.version, 1)
        self.assertEqual(self.registry.resolve("DE", DomainId.DATA_ENGINEERING, version=1).profile_id, "DE_DataEng_v1")

    def test_register_is_idempotent_for_same_digest(self) -> None:
        first = self.registry.register(self.resume, country_code="DE", domain_id=DomainId.DATA_ENGINEERING, filename="resume.txt")
        second = self.registry.register(self.resume, country_code="DE", domain_id=DomainId.DATA_ENGINEERING, filename="resume.txt")
        self.assertEqual(first.version, second.version)
        self.assertEqual(len(self.registry.list_versions()), 1)

    def test_changed_content_creates_new_version(self) -> None:
        self.registry.register(self.resume, country_code="DE", domain_id=DomainId.DATA_ENGINEERING, filename="resume.txt")
        self.resume.write_text("Alex Doe\n- Built Python and SQL pipelines", encoding="utf-8")
        second = self.registry.register(self.resume, country_code="DE", domain_id=DomainId.DATA_ENGINEERING, filename="resume.txt")
        self.assertEqual(second.version, 2)
        self.assertEqual(second.profile_id, "DE_DataEng_v2")
        # Latest resolution returns v2; v1 is still pinnable.
        self.assertEqual(self.registry.resolve("DE", DomainId.DATA_ENGINEERING).version, 2)
        self.assertEqual(self.registry.resolve("DE", DomainId.DATA_ENGINEERING, version=1).version, 1)

    def test_uk_canonicalizes_to_gb(self) -> None:
        version = self.registry.register(self.resume, country_code="uk", domain_id=DomainId.ANALYTICS, filename="resume.txt")
        self.assertEqual(version.key.country_code, "GB")
        self.assertEqual(version.profile_id, "GB_Analyst_v1")
        self.assertEqual(canonical_country_code("UK"), "GB")
        self.assertIsNone(template_region_for("GB"))

    def test_missing_base_returns_none(self) -> None:
        self.assertIsNone(self.registry.resolve("DE", DomainId.DATA_ENGINEERING))
        self.assertEqual(self.registry.list_versions(country_code="DE"), [])


if __name__ == "__main__":
    unittest.main()

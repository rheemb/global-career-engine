"""W23g — owner identity never reaches the answer vault (live GE form-walk).

Rehearsal B on GE Aerospace reached the 21-field contact step and stopped
honestly on `no approved answer for first_name / last_name`, even though
``config/my_profile.yaml`` carries ``identity.name`` ("Morgan Example") and
the resolver knows how to split ``profile.full_name``. Two breaks in the
chain, both proven live (vault row count: 0 before seeding; and the seed
command cannot emit name rows because the name is never passed):

1. ``seed_vault_from_profile`` builds ``identity_data`` with
   email/phones/links/locations only — no ``name``;
2. ``vault_seed_rows``'s own docstring promises
   ``name`` → first/last name derivation, but no such block exists.

Red-first contracts asserted here:
- a seed row set built from ``identity.name`` contains ``first_name`` and
  ``last_name`` (whitespace split: first token / last token), alongside
  ``city`` derived from ``identity.locations`` (existing behavior, guarded);
- the seed command passes ``identity.name`` through to the row builder
  (captured rows carry the split name), with country seeds stubbed so the
  test never touches the network.
"""

from __future__ import annotations

import unittest
from unittest import mock

from src.agents.answer_vault import seed_vault_from_profile, vault_seed_rows


class IdentityNameSeedTest(unittest.TestCase):
    def test_identity_name_seeds_first_and_last_name_rows(self) -> None:
        rows = vault_seed_rows(
            profile_id="p1",
            country_code="US",
            identity={"name": "Ada Lovelace", "locations": ["London, UK"]},
        )
        by_key = {r.canonical_key: r.answer for r in rows}

        # RED pre-fix: no name block exists — first_name/last_name absent
        # while the docstring promises them.
        self.assertEqual(by_key.get("first_name"), "Ada")
        self.assertEqual(by_key.get("last_name"), "Lovelace")
        # Existing derivation stays intact (locations → city).
        self.assertEqual(by_key.get("city"), "London, UK")

    def test_multi_token_name_takes_last_token_as_last_name(self) -> None:
        rows = vault_seed_rows(profile_id="p1", country_code="US",
                               identity={"name": "Jean Claude Van Damme"})
        by_key = {r.canonical_key: r.answer for r in rows}
        self.assertEqual(by_key.get("first_name"), "Jean")
        self.assertEqual(by_key.get("last_name"), "Damme")

    def test_seed_command_passes_identity_name_through(self) -> None:
        class _Identity:
            name = "Morgan Example"
            locations: list = []
            links: dict = {}

        class _Template:
            identity = _Identity()
            answers_seed = {"current_work_authorization": "US citizen"}

        captured: list = []

        def _capture(store, rows):
            captured.extend(rows)
            return len(rows)

        from src.agents.evidence import profile_template as pt_mod
        from src.agents.country import advisor as adv_mod

        with mock.patch.object(pt_mod, "load_profile_template", return_value=_Template()), \
             mock.patch.object(adv_mod, "CountryAdvisor") as _advisor, \
             mock.patch("src.agents.answer_vault.save_vault_answers", side_effect=_capture):
            _advisor.return_value.answer_seeds_for.return_value = {}
            result = seed_vault_from_profile(object(), country_code="US")

        by_key = {r.canonical_key: r.answer for r in captured}
        # RED pre-fix: identity_data omits the name → no name rows captured.
        self.assertEqual(by_key.get("first_name"), "Morgan")
        self.assertEqual(by_key.get("last_name"), "Example")
        self.assertIn("first_name", result.get("keys", []))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

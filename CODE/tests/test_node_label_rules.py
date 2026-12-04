"""Behavioral tests for the Node label rules that decide the generic walk's clicks.

The rules live in src/document-processor/label-rules.mjs and are exercised through
the real Node runtime, so the signup guard is tested, not only syntax-checked.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
MODULE_DIR = ROOT / "browser"


@unittest.skipUnless(NODE, "node is not installed")
class NodeLabelRulesTests(unittest.TestCase):
    def test_workday_home_locale_alias_keeps_origin_site_and_home_ownership(self):
        home='https://acme.wd5.myworkdayjobs.com/External/userHome'
        pairs=[(home,'https://acme.wd5.myworkdayjobs.com/en-US/External/userHome',True),
               (home,'https://acme.wd5.myworkdayjobs.com/de-DE/External/userHome/',True),
               (home,'https://ACME.wd5.myworkdayjobs.com:443/External/userHome',True),
               (home,'https://acme.wd5.myworkdayjobs.com:/External/userHome',False),
               (home,'https://other.wd5.myworkdayjobs.com/en-US/External/userHome',False),
               (home,'https://acme.wd5.myworkdayjobs.com/en-US/Other/userHome',False),
               (home,'https://acme.wd5.myworkdayjobs.com/en-US/External/login',False),
               (home,'http://acme.wd5.myworkdayjobs.com/External/userHome',False),
               (home,'https://acme.wd5.myworkdayjobs.com/en-US/External%2fOther/userHome',False)]
        script="import { sameWorkdayApplicationsHome } from './workday-urls.mjs'; console.log(JSON.stringify(JSON.parse(process.env.PAIRS).map(([a,b])=>sameWorkdayApplicationsHome(a,b))));"
        result=subprocess.run([NODE,'--input-type=module','-e',script],cwd=MODULE_DIR,
            env={**os.environ,'PAIRS':json.dumps(pairs)},capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout),[p[2] for p in pairs])

    def test_workday_owner_scope_rejects_displaced_foreign_references(self):
        target = 'https://synthetic.wd1.myworkdayjobs.com/en-US/Test/job/Test_JR123/apply'
        cases = [(target, target, 'main', True, True),
                 (target, target, 'foreign-frame', True, False),
                 (target, target, 'main', False, False),
                 (target, target.replace('JR123', 'JR124'), 'main', True, False)]
        script = (
            "import { matchesWorkdayOwnerApplication } from './workday-urls.mjs';"
            "const cases = JSON.parse(process.argv[1]);"
            "console.log(JSON.stringify(cases.map(row => matchesWorkdayOwnerApplication(...row.slice(0, 4)))));"
        )
        result = subprocess.run([NODE, '--input-type=module', '-e', script, json.dumps(cases)],
                                cwd=MODULE_DIR, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [row[4] for row in cases])

    def _classify(self, labels: list[str]) -> dict[str, dict]:
        script = (
            "import { isSubmitLabel, isContinueLabel } from './label-rules.mjs';"
            "const labels = JSON.parse(process.env.LABELS_JSON);"
            "console.log(JSON.stringify(labels.map((label) => ({"
            "label, submit: isSubmitLabel(label), cont: isContinueLabel(label)}))));"
        )
        env = {**os.environ, "LABELS_JSON": json.dumps(labels)}
        proc = subprocess.run(
            [NODE, "--input-type=module", "-e", script],
            cwd=MODULE_DIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return {row["label"]: row for row in json.loads(proc.stdout)}

    def test_signup_labels_are_never_continue_controls(self) -> None:
        rows = self._classify(
            ["Create account", "Create an account", "Register and continue",
             "Continue to create account", "Sign up", "New user"]
        )
        for label, row in rows.items():
            self.assertFalse(row["cont"], label)

    def test_sign_in_labels_are_never_continue_controls(self) -> None:
        # A sign-in control that also says "continue" must not be a continue control:
        # the generic walk would otherwise submit credentials a second time.
        rows = self._classify(
            ["Sign In", "Sign in", "Sign In to continue", "Log in and continue",
             "Login to continue", "Sign in & continue"]
        )
        for label, row in rows.items():
            self.assertFalse(row["cont"], label)

    def test_plain_continue_labels_still_continue(self) -> None:
        rows = self._classify(["Continue", "Next", "Save and continue", "Review application"])
        for label, row in rows.items():
            self.assertTrue(row["cont"], label)
            self.assertFalse(row["submit"], label)

    def test_submit_labels_are_never_continue_controls(self) -> None:
        rows = self._classify(["Submit application", "Save and submit"])
        for label, row in rows.items():
            self.assertTrue(row["submit"], label)
            self.assertFalse(row["cont"], label)

    def test_apply_for_this_job_is_an_entry_not_a_submit(self) -> None:
        rows = self._classify(["Apply for this job"])
        self.assertFalse(rows["Apply for this job"]["submit"])


if __name__ == "__main__":
    unittest.main()

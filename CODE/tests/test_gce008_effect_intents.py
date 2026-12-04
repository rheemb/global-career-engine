"""Synthetic pre-dispatch journal and revision authority controls."""

from test_s5_authority import approved_plan, final_request

import subprocess
import json
from pathlib import Path
import pytest

from src.workflow.application_executor import ApplicationExecutor, SubprocessBrowserRunner
from src.workflow.domain import CandidateProfile


def _executor(tmp_path, monkeypatch, browser):
    store, workflow, service, _, plan = approved_plan(tmp_path, monkeypatch)
    approval_id = final_request(store, service, plan)
    assert service.resolve(approval_id, "APPROVE").status == "resolved"
    executor = ApplicationExecutor(
        store=store, approval_service=service, browser=browser,
        profile=CandidateProfile(profile_id=workflow.selected_profile_id),
        dry_run=False, live_enabled=True,
    )
    return store, plan, approval_id, executor


def test_submit_intent_is_durable_before_browser_dispatch(tmp_path, monkeypatch):
    class Browser:
        calls = 0

        def run(self, payload, *, submit):
            self.calls += 1
            assert submit
            with store._read() as conn:
                intent = conn.execute("SELECT * FROM application_effect_intents WHERE plan_id=?",
                                      (plan.plan_id,)).fetchone()
                marker = conn.execute("SELECT status FROM application_submissions WHERE plan_id=?",
                                      (plan.plan_id,)).fetchone()
            assert intent is not None and intent["effect"] == "submit"
            assert intent["plan_version"] == plan.plan_version
            assert intent["plan_digest"] == plan.plan_digest
            assert intent["approval_id"] == approval_id
            assert intent["approval_revision"] == plan.plan_version
            assert intent["grant_id"]
            assert marker["status"] == "reconciling"
            return {"status": "uncertain", "effects": ["submit"]}

    browser = Browser()
    store, plan, approval_id, executor = _executor(tmp_path, monkeypatch, browser)
    assert executor.execute(plan, submit=True, approval_id=approval_id).status == "RECONCILING"
    assert not executor.execute(plan, submit=True, approval_id=approval_id).browser_called
    assert browser.calls == 1


def test_revoked_grant_between_recheck_and_intent_blocks_dispatch(tmp_path, monkeypatch):
    class Browser:
        calls = 0

        def run(self, payload, *, submit):
            self.calls += 1
            return {"status": "confirmed", "confirmation_ref": "synthetic", "effects": ["submit"]}

    browser = Browser()
    store, plan, approval_id, executor = _executor(tmp_path, monkeypatch, browser)
    original = executor._claim_submit_intent

    def revoke_before_claim(plan, decision):
        with store.transaction() as conn:
            conn.execute("UPDATE execution_grants SET revoked_at='2026-11-18T00:00:00Z' WHERE grant_id=?",
                         (decision.grant_id,))
        return original(plan, decision)

    monkeypatch.setattr(executor, "_claim_submit_intent", revoke_before_claim)
    result = executor.execute(plan, submit=True, approval_id=approval_id)
    assert result.status == "BLOCKED" and not result.browser_called and browser.calls == 0
    with store._read() as conn:
        assert conn.execute("SELECT count(*) FROM application_effect_intents").fetchone()[0] == 0


def test_stale_approval_revision_at_intent_blocks_dispatch(tmp_path, monkeypatch):
    class Browser:
        calls = 0

        def run(self, payload, *, submit):
            self.calls += 1
            return {"status": "confirmed", "confirmation_ref": "synthetic", "effects": ["submit"]}

    browser = Browser()
    store, plan, approval_id, executor = _executor(tmp_path, monkeypatch, browser)
    original = executor._claim_submit_intent

    def revise_before_claim(plan, decision):
        with store.transaction() as conn:
            conn.execute("UPDATE approvals SET request_revision=request_revision+1 WHERE approval_id=?",
                         (approval_id,))
        return original(plan, decision)

    monkeypatch.setattr(executor, "_claim_submit_intent", revise_before_claim)
    result = executor.execute(plan, submit=True, approval_id=approval_id)
    assert result.status == "BLOCKED" and not result.browser_called and browser.calls == 0
    with store._read() as conn:
        assert conn.execute("SELECT count(*) FROM application_effect_intents").fetchone()[0] == 0


def test_missing_intent_store_fails_closed(tmp_path, monkeypatch):
    class Browser:
        calls = 0

        def run(self, payload, *, submit):
            self.calls += 1
            return {"status": "confirmed", "confirmation_ref": "synthetic", "effects": ["submit"]}

    browser = Browser()
    store, plan, approval_id, executor = _executor(tmp_path, monkeypatch, browser)
    with store.transaction() as conn:
        conn.execute("DROP TABLE application_effect_intents")
    result = executor.execute(plan, submit=True, approval_id=approval_id)
    assert result.status == "BLOCKED" and not result.browser_called and browser.calls == 0


def test_subprocess_timeout_after_dispatch_stays_uncertain(tmp_path, monkeypatch):
    script = tmp_path / "synthetic-executor.mjs"
    script.write_text("// synthetic fixture only", encoding="utf-8")
    calls = []

    def timeout(command, **kwargs):
        calls.append(command)
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    store, plan, approval_id, executor = _executor(
        tmp_path, monkeypatch, SubprocessBrowserRunner(script_path=script, allow_live=True),
    )
    first = executor.execute(plan, submit=True, approval_id=approval_id)
    second = executor.execute(plan, submit=True, approval_id=approval_id)
    assert first.status == "RECONCILING" and second.status == "RECONCILING"
    assert len(calls) == 1 and not second.browser_called
    with store._read() as conn:
        assert conn.execute("SELECT status FROM application_effect_intents WHERE plan_id=?",
                            (plan.plan_id,)).fetchone()[0] == "prepared"


def test_marker_exists_if_process_fails_after_intent_commit(tmp_path, monkeypatch):
    class Browser:
        calls = 0

        def run(self, payload, *, submit):
            self.calls += 1
            return {"status": "confirmed", "confirmation_ref": "synthetic", "effects": ["submit"]}

    browser = Browser()
    store, plan, approval_id, executor = _executor(tmp_path, monkeypatch, browser)

    def crash(*args, **kwargs):
        raise RuntimeError("synthetic crash after committed intent")

    monkeypatch.setattr(executor, "_runner", crash)
    try:
        executor.execute(plan, submit=True, approval_id=approval_id)
    except RuntimeError as exc:
        assert "synthetic crash" in str(exc)
    else:
        assert False, "injected crash did not occur"
    with store._read() as conn:
        assert conn.execute("SELECT status FROM application_effect_intents WHERE plan_id=?",
                            (plan.plan_id,)).fetchone()[0] == "prepared"
        assert conn.execute("SELECT status FROM application_submissions WHERE plan_id=?",
                            (plan.plan_id,)).fetchone()[0] == "reconciling"
    assert browser.calls == 0


def test_terminal_reconciliation_before_browser_admission_is_preserved(tmp_path, monkeypatch):
    class Browser:
        calls = 0

        def run(self, payload, *, submit):
            self.calls += 1
            return {"status": "confirmed", "confirmation_ref": "synthetic", "effects": ["submit"]}

    browser = Browser()
    store, plan, approval_id, executor = _executor(tmp_path, monkeypatch, browser)
    original_runner = executor._runner

    def reconcile_before_admission():
        with store.transaction() as conn:
            conn.execute("UPDATE application_submissions SET status='confirmed', receipt_id='human-confirmed' "
                         "WHERE plan_id=?", (plan.plan_id,))
        return original_runner()

    monkeypatch.setattr(executor, "_runner", reconcile_before_admission)
    result = executor.execute(plan, submit=True, approval_id=approval_id)
    assert result.status == "BLOCKED" and browser.calls == 0
    with store._read() as conn:
        row = conn.execute("SELECT status,receipt_id FROM application_submissions WHERE plan_id=?",
                           (plan.plan_id,)).fetchone()
        assert tuple(row) == ("confirmed", "human-confirmed")


def test_plan_supersession_before_browser_admission_blocks_dispatch(tmp_path, monkeypatch):
    class Browser:
        calls = 0

        def run(self, payload, *, submit):
            self.calls += 1
            return {"status": "confirmed", "confirmation_ref": "synthetic", "effects": ["submit"]}

    browser = Browser()
    store, plan, approval_id, executor = _executor(tmp_path, monkeypatch, browser)
    original_runner = executor._runner

    def supersede_before_admission():
        with store.transaction() as conn:
            conn.execute("UPDATE application_plans SET superseded_by='synthetic-new-plan' WHERE plan_id=?",
                         (plan.plan_id,))
        return original_runner()

    monkeypatch.setattr(executor, "_runner", supersede_before_admission)
    result = executor.execute(plan, submit=True, approval_id=approval_id)
    assert result.status == "BLOCKED" and browser.calls == 0
    with store._read() as conn:
        assert conn.execute("SELECT status FROM application_submissions WHERE plan_id=?",
                            (plan.plan_id,)).fetchone()[0] == "reconciling"


def test_proved_no_submit_releases_matching_intent_and_marker(tmp_path, monkeypatch):
    class Browser:
        calls = 0

        def run(self, payload, *, submit):
            self.calls += 1
            if self.calls == 1:
                return {"status": "needs_input", "effects": [], "question": "synthetic review"}
            return {"status": "uncertain", "effects": ["submit"]}

    browser = Browser()
    store, plan, approval_id, executor = _executor(tmp_path, monkeypatch, browser)
    first = executor.execute(plan, submit=True, approval_id=approval_id)
    assert first.status == "NEEDS_INPUT"
    with store._read() as conn:
        assert conn.execute("SELECT status FROM application_effect_intents WHERE plan_id=?",
                            (plan.plan_id,)).fetchone()[0] == "released_no_effect"
        assert conn.execute("SELECT status FROM application_submissions WHERE plan_id=?",
                            (plan.plan_id,)).fetchone()[0] == "not_submitted"
    # The new question still requires fresh review; releasing the no-effect
    # intent does not grant permission to skip that gate.
    second = executor.execute(plan, submit=True, approval_id=approval_id)
    assert second.status == "BLOCKED" and browser.calls == 1


def test_click_guard_rejects_revision_changed_during_browser_walk(tmp_path, monkeypatch):
    class Browser:
        calls = 0

        def run(self, payload, *, submit):
            self.calls += 1
            authority = payload["_submit_authority"]
            with store.transaction() as conn:
                conn.execute("UPDATE approvals SET request_revision=request_revision+1 WHERE approval_id=?",
                             (authority["approval_id"],))
            module = (Path(__file__).resolve().parents[1] / "browser" / "submit-authority.mjs").as_uri()
            code = (f"import {{withSubmitAuthority}} from {json.dumps(module)}; "
                    f"console.log(JSON.stringify(await withSubmitAuthority({json.dumps(authority)}, async () => {{ throw Error('clicked'); }})));" )
            result = subprocess.run(["node", "--input-type=module", "-e", code],
                                    text=True, capture_output=True, timeout=10)
            assert result.returncode == 0 and json.loads(result.stdout)["allowed"] is False, result.stderr
            return {"status": "blocked", "effects": [], "reason": "submit authority changed before final click"}

    browser = Browser()
    store, plan, approval_id, executor = _executor(tmp_path, monkeypatch, browser)
    outcome = executor.execute(plan, submit=True, approval_id=approval_id)
    assert outcome.status == "BLOCKED" and browser.calls == 1
    with store._read() as conn:
        assert conn.execute("SELECT status FROM application_submissions WHERE plan_id=?",
                            (plan.plan_id,)).fetchone()[0] == "not_submitted"


def test_click_guard_holds_revision_write_until_click_acknowledgement(tmp_path, monkeypatch):
    import threading

    class Browser:
        def run(self, payload, *, submit):
            authority = payload["_submit_authority"]
            module = (Path(__file__).resolve().parents[1] / "browser" / "submit-authority.mjs").as_uri()
            code = (f"import {{withSubmitAuthority}} from {json.dumps(module)}; "
                    f"const result=await withSubmitAuthority({json.dumps(authority)}, async()=>{{ "
                    "console.log('CLICKING'); await new Promise(resolve=>process.stdin.once('data',resolve)); }); "
                    "console.log(JSON.stringify(result));")
            child = subprocess.Popen(["node", "--input-type=module", "-e", code],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)
            try:
                assert child.stdout.readline().strip() == "CLICKING"
                started = threading.Event()
                finished = threading.Event()

                def revise():
                    started.set()
                    with store.transaction() as conn:
                        conn.execute("UPDATE approvals SET request_revision=request_revision+1 WHERE approval_id=?",
                                     (authority["approval_id"],))
                    finished.set()

                thread = threading.Thread(target=revise)
                thread.start()
                assert started.wait(2) and not finished.wait(0.1)
                child.stdin.write("CLICKED\n")
                child.stdin.flush()
                assert json.loads(child.stdout.readline())["allowed"] is True
                assert child.wait(timeout=10) == 0
                thread.join(timeout=10)
                assert finished.is_set()
            finally:
                if child.poll() is None:
                    child.kill()
            return {"status": "uncertain", "effects": ["submit"]}

    store, plan, approval_id, executor = _executor(tmp_path, monkeypatch, Browser())
    assert executor.execute(plan, submit=True, approval_id=approval_id).status == "RECONCILING"


def test_dead_node_cannot_complete_click_callback(tmp_path, monkeypatch):
    class Browser:
        def run(self, payload, *, submit):
            authority = payload["_submit_authority"]
            module = (Path(__file__).resolve().parents[1] / "browser" / "submit-authority.mjs").as_uri()
            code = (f"import {{withSubmitAuthority}} from {json.dumps(module)}; "
                    f"await withSubmitAuthority({json.dumps(authority)}, async()=>{{ "
                    "console.log('BEFORE_CLICK'); await new Promise(resolve=>process.stdin.once('data',resolve)); "
                    "console.log('CLICKED'); });")
            child = subprocess.Popen(["node", "--input-type=module", "-e", code],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)
            assert child.stdout.readline().strip() == "BEFORE_CLICK"
            child.kill()
            child.wait(timeout=10)
            assert "CLICKED" not in child.stdout.read()
            with store.transaction() as conn:
                conn.execute("UPDATE approvals SET request_revision=request_revision+1 WHERE approval_id=?",
                             (authority["approval_id"],))
            return {"status": "blocked", "effects": [], "reason": "Node died before final click"}

    store, plan, approval_id, executor = _executor(tmp_path, monkeypatch, Browser())
    outcome = executor.execute(plan, submit=True, approval_id=approval_id)
    assert outcome.status == "BLOCKED"


@pytest.mark.parametrize("terminal,reported", [("confirmed", "VERIFIED"), ("failed", "FAILED"), ("skipped", "BLOCKED")])
def test_post_click_terminal_reconciliation_cannot_be_overwritten(tmp_path, monkeypatch, terminal, reported):
    class Browser:
        def run(self, payload, *, submit):
            with store.transaction() as conn:
                conn.execute("UPDATE application_submissions SET status=?, receipt_id='human-reconciled' "
                             "WHERE plan_id=?", (terminal, plan.plan_id))
            return {"status": "uncertain", "effects": ["submit"]}

    store, plan, approval_id, executor = _executor(tmp_path, monkeypatch, Browser())
    outcome = executor.execute(plan, submit=True, approval_id=approval_id)
    assert outcome.status == reported and outcome.receipt_id == "human-reconciled"
    with store._read() as conn:
        row = conn.execute("SELECT status,receipt_id FROM application_submissions WHERE plan_id=?",
                           (plan.plan_id,)).fetchone()
        assert tuple(row) == (terminal, "human-reconciled")

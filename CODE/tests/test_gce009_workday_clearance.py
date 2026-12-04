"""GCE-009 synthetic controls for account-bound Workday draft clearance.

No browser, credential, employer, provider or network access is used. All page
evidence is constructed locally; every decision is fail-closed.
"""
import pytest

from src.agents.ats_flow.workday import DraftClearance, account_bound_draft_clearance


TARGET = "https://acme.myworkdayjobs.com/en-US/ACME_Careers/job/Data-Engineer_R-102283"
OTHER_TENANT = "https://other.myworkdayjobs.com/en-US/Other_Careers/job/Data-Engineer_R-102283"


def snapshot(account="applicant@acme.invalid", *, verified=True, row_id="row-1", status="Not Submitted"):
    return {
        "authenticated": True,
        "ready": True,
        "complete": True,
        "account_verified": verified,
        "account_identity": account,
        "target_row_id": row_id,
        "rows": [{"requisition_id": "R-102283", "status": status}],
    }


def entry(*, url=TARGET, row_id="row-1", verified=True, stale=False):
    return {
        "entry_verified": verified,
        "draft_entry_url": url,
        "draft_row_id": row_id,
        "tab_stale": stale,
    }


def test_matching_account_and_row_clear_the_owned_draft():
    result = account_bound_draft_clearance(
        TARGET, expected_account="applicant@acme.invalid",
        snapshot=snapshot(), entry=entry(),
    )
    assert isinstance(result, DraftClearance)
    assert result.cleared and result.resume_url == TARGET
    assert "fresh account- and row-bound" in result.reason


@pytest.mark.parametrize("observed", ["other@acme.invalid", "", None])
def test_wrong_or_missing_account_never_clears(observed):
    result = account_bound_draft_clearance(
        TARGET, expected_account="applicant@acme.invalid",
        snapshot=snapshot(account=observed), entry=entry(),
    )
    assert not result.cleared
    assert "account" in result.reason


def test_account_must_be_freshly_verified_not_only_claimed():
    result = account_bound_draft_clearance(
        TARGET, expected_account="applicant@acme.invalid",
        snapshot=snapshot(verified=False), entry=entry(),
    )
    assert not result.cleared
    assert "freshly verified" in result.reason


def test_expected_account_is_required():
    result = account_bound_draft_clearance(
        TARGET, expected_account="  ", snapshot=snapshot(), entry=entry(),
    )
    assert not result.cleared
    assert "expected account identity is required" in result.reason


def test_changed_draft_row_after_restart_blocks_even_on_same_url():
    # The URL is unchanged, but the row observed in the new process differs
    # from the row remembered by the Continue evidence.
    result = account_bound_draft_clearance(
        TARGET, expected_account="applicant@acme.invalid",
        snapshot=snapshot(row_id="row-2"), entry=entry(row_id="row-1"),
    )
    assert not result.cleared
    assert "different row" in result.reason


def test_saved_row_revision_blocks_changed_observation():
    result = account_bound_draft_clearance(
        TARGET, expected_account="applicant@acme.invalid",
        snapshot=snapshot(row_id="row-2"), entry=entry(row_id="row-2"),
        expected_row_id="row-1",
    )
    assert not result.cleared
    assert "changed since" in result.reason


def test_stale_tab_after_restart_blocks():
    result = account_bound_draft_clearance(
        TARGET, expected_account="applicant@acme.invalid",
        snapshot=snapshot(), entry=entry(stale=True),
    )
    assert not result.cleared
    assert "stale tab" in result.reason


def test_missing_draft_row_identity_blocks():
    evidence = entry(row_id="")
    result = account_bound_draft_clearance(
        TARGET, expected_account="applicant@acme.invalid",
        snapshot=snapshot(), entry=evidence,
    )
    assert not result.cleared
    assert "row identity" in result.reason


@pytest.mark.parametrize("stale", [None, "unknown"])
def test_unknown_or_missing_tab_freshness_blocks(stale):
    evidence = entry()
    evidence["tab_stale"] = stale
    result = account_bound_draft_clearance(
        TARGET, expected_account="applicant@acme.invalid",
        snapshot=snapshot(), entry=evidence,
    )
    assert not result.cleared
    assert "fresh tab identity" in result.reason


def test_submitted_row_is_not_a_draft():
    result = account_bound_draft_clearance(
        TARGET, expected_account="applicant@acme.invalid",
        snapshot=snapshot(status="Submitted"), entry=entry(),
    )
    assert not result.cleared
    assert "already submitted or closed" in result.reason


def test_cross_tenant_continue_never_clears():
    result = account_bound_draft_clearance(
        TARGET, expected_account="applicant@acme.invalid",
        snapshot=snapshot(), entry=entry(url=OTHER_TENANT),
    )
    assert not result.cleared
    assert "exact requisition/site" in result.reason


@pytest.mark.parametrize("observed,remembered", [
    ("JR-0110544", "JR110544"),
    ("JR110544", "JR-0110544"),
    ("R-0003473", "R3473"),
    ("JR-0000000007", "JR7"),
])
def test_raw_and_normalized_requisition_row_ids_align(observed, remembered):
    """The Node contract normalizes prefixes/zero padding; the seam must match."""
    result = account_bound_draft_clearance(
        TARGET, expected_account="applicant@acme.invalid",
        snapshot=snapshot(row_id=observed), entry=entry(row_id=remembered),
    )
    assert result.cleared and result.resume_url == TARGET


@pytest.mark.parametrize("observed,remembered", [
    ("JR-0110544", "R-0110544"),
    ("JR-0110544", "110544"),
    ("R-0003473", "R-0003474"),
    ("row-1", "JR110544"),
])
def test_alignment_never_under_blocks_distinct_rows(observed, remembered):
    result = account_bound_draft_clearance(
        TARGET, expected_account="applicant@acme.invalid",
        snapshot=snapshot(row_id=observed), entry=entry(row_id=remembered),
    )
    assert not result.cleared
    assert "different row" in result.reason


def test_saved_row_id_alignment_never_under_blocks():
    result = account_bound_draft_clearance(
        TARGET, expected_account="applicant@acme.invalid",
        snapshot=snapshot(row_id="JR-0110544"), entry=entry(row_id="JR-0110544"),
        expected_row_id="R-0110544",
    )
    assert not result.cleared
    assert "changed since" in result.reason


def test_unverified_continue_never_clears():
    result = account_bound_draft_clearance(
        TARGET, expected_account="applicant@acme.invalid",
        snapshot=snapshot(), entry=entry(verified=False),
    )
    assert not result.cleared
    assert "exact requisition/site" in result.reason


def test_decision_is_pure_and_read_only():
    observed, proof = snapshot(), entry()
    before = (dict(observed), dict(proof))
    result = account_bound_draft_clearance(
        TARGET, expected_account="applicant@acme.invalid",
        snapshot=observed, entry=proof,
    )
    assert result.cleared
    assert (observed, proof) == before

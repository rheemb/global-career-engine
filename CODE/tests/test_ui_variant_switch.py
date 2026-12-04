"""GCE_UI_VARIANT current|reviewed switch (S2).

Unset or ``current`` must serve the unchanged page; ``reviewed`` must add the
complete reviewed presentation stylesheet only. Both variants keep the same API routes.
"""

from __future__ import annotations

import pytest

from src.workflow import ui_server


def _index(monkeypatch, variant: str | None) -> str:
    if variant is None:
        monkeypatch.delenv("GCE_UI_VARIANT", raising=False)
    else:
        monkeypatch.setenv("GCE_UI_VARIANT", variant)
    status, content_type, body = ui_server.route_get("/")
    assert status == 200
    assert content_type.startswith("text/html")
    return body.decode("utf-8")


def test_unset_variant_serves_current_page_without_reviewed_css(monkeypatch):
    html = _index(monkeypatch, None)
    assert "reviewed.css" not in html
    assert "/static/styles/components.css" in html


def test_explicit_current_matches_unset(monkeypatch):
    assert _index(monkeypatch, "current") == _index(monkeypatch, None)


def test_reviewed_adds_only_the_reviewed_stylesheet(monkeypatch):
    current = _index(monkeypatch, None)
    reviewed = _index(monkeypatch, "reviewed")
    assert '/static/styles/reviewed.css' in reviewed
    # The only difference is the one added stylesheet link.
    assert reviewed.replace('<link rel="stylesheet" href="/static/styles/reviewed.css?v=s2-20261025"></head>', "</head>") == current


def test_reviewed_css_asset_is_served(monkeypatch):
    monkeypatch.setenv("GCE_UI_VARIANT", "reviewed")
    status, content_type, body = ui_server.route_get("/static/styles/reviewed.css", "v=s2-20261025")
    assert status == 200
    assert content_type.startswith("text/css")
    assert b"data-tip" in body


@pytest.mark.parametrize("variant", [None, "reviewed"])
def test_api_routes_are_identical_across_variants(monkeypatch, variant):
    """The variant only changes presentation; the API surface is unchanged."""
    if variant is None:
        monkeypatch.delenv("GCE_UI_VARIANT", raising=False)
    else:
        monkeypatch.setenv("GCE_UI_VARIANT", variant)
    status, _, body = ui_server.route_get("/api/health")
    assert status == 200
    assert b'"product"' in body


@pytest.mark.parametrize("variant", [None, "reviewed"])
def test_settings_autopilot_button_row_wraps_in_both_variants(monkeypatch, variant):
    """The 390px overflow fix lives in app.js, which both variants share."""
    if variant is None:
        monkeypatch.delenv("GCE_UI_VARIANT", raising=False)
    else:
        monkeypatch.setenv("GCE_UI_VARIANT", variant)
    status, content_type, body = ui_server.route_get("/static/app.js")
    assert status == 200
    assert b'class="ap-actions"' in body
    assert b"flex-wrap:wrap" in body

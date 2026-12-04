"""Shared pytest fixtures.

Artifact isolation: ``src.workflow.artifacts.ARTIFACT_ROOT`` defaults to the
repo's real ``data/artifacts`` directory. Every writer (PDF/HTML render, JD
markdown) resolves that module attribute at call time, so patching it here
keeps test stubs out of the operator's files. Before this fixture existed, a
full-suite run left ``wf-pdf.pdf`` / ``wf-review.review.pdf`` stubs in the real
directory, which operators then mistook for broken generated resumes.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolated_artifact_root(tmp_path, monkeypatch):
    """Point the artifact root at a per-test temporary directory."""
    import src.workflow.artifacts as artifacts

    root = tmp_path / "artifacts"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(artifacts, "ARTIFACT_ROOT", root)
    yield root


@pytest.fixture
def idle_preparation_manager(tmp_path):
    """Stop only the empty manager owned by a profile-only test."""
    import os
    from pathlib import Path
    from src.workflow import session_runtime

    owned = []

    def register(preparation):
        manager = preparation.session_manager
        database = str(preparation.store.db_path)
        assert Path(database).resolve().is_relative_to(tmp_path.resolve())
        key = (os.getpid(), database)
        with session_runtime._MANAGER_LOCK:
            assert session_runtime._MANAGERS.get(key) is manager
        owned.append((key, manager))

    yield register

    for key, manager in owned:
        with manager._guard:
            assert not (manager.handles or manager.running or manager._control_threads)
            manager._stop.set()
        manager._thread.join(timeout=5)
        assert not manager._thread.is_alive()
        with session_runtime._MANAGER_LOCK:
            assert session_runtime._MANAGERS.get(key) is manager
            session_runtime._MANAGERS.pop(key)

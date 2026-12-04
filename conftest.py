"""Unify the project's two import spaces for the test suite.

Application code uses the explicit ``src.`` prefix (so
``python -m src.workflow.worker`` works from the project root), while the tests
and ``pyproject.toml`` use the top-level package names (``workflow``, ``etl``,
...). Without unification, ``workflow.domain`` and ``src.workflow.domain`` become
two distinct module objects, and pydantic rejects an instance built from one
against a field typed with the other.

This module imports the ``src.*`` packages eagerly and registers every submodule
under both names in ``sys.modules`` *before* any test is collected, so both
import styles resolve to the exact same objects. It is test-infrastructure only
and changes no application behavior.
"""

from __future__ import annotations

import importlib
import pkgutil
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
_SRC = _ROOT / "CODE" / "src"

for _path in (str(_ROOT / "CODE"), str(_SRC), str(_ROOT / "CODE/tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

_PACKAGES = ("paths", "workflow", "etl", "ingestion", "db", "agents", "notifications", "ui")


def _import_quietly(name: str):
    try:
        return importlib.import_module(name)
    except Exception:  # noqa: BLE001 - optional deps must not break collection
        return None


for _package in _PACKAGES:
    _module = _import_quietly(f"src.{_package}")
    if _module is None:
        continue
    sys.modules.setdefault(_package, _module)
    _path = getattr(_module, "__path__", None)
    if _path is None:
        continue
    for _info in pkgutil.walk_packages(_path, prefix=f"src.{_package}.", onerror=lambda _name: None):
        _submodule = _import_quietly(_info.name)
        if _submodule is not None:
            sys.modules.setdefault(_info.name[len("src.") :], _submodule)

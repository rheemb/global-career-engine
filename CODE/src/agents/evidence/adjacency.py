"""industry_adjacency.yaml — the liberal-matching graph (W2, gap G6).

Implements 03-agent-system-spec §3.5: industry families declare their peers and
a weight; matching treats a *peer* industry as transferable context, never as
proof. The scoring hook is deliberately data-driven — adding a family (e.g.
``energy``) is a YAML edit, zero pipeline code.

Deterministic scoring hook (used by the matcher and later by the checker):

- direct coverage counts at full strength (weight 1.0);
- a peer-industry hit yields **PARTIAL** + ``adjacency_used`` — never STRONG;
- coverage math: ``direct 1.0 × peer_weight`` (a 0.7-weight peer contributes
  0.7 of the term's coverage).

Unknown families degrade to an empty peer set with weight 1.0 (a family that
declares no adjacency simply never yields adjacency paths).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from src.paths import CONFIG_DIR

ADJACENCY_VERSION = "adjacency/v1"
ADJACENCY_FILENAME = "industry_adjacency.yaml"

DEFAULT_PEER_WEIGHT = 0.7


class AdjacencyError(RuntimeError):
    """Raised when ``industry_adjacency.yaml`` is malformed."""


class AdjacencyFamily(BaseModel):
    """One family's peers + weight, plus optional per-industry vocab hints."""

    model_config = ConfigDict(extra="forbid")

    peers: list[str] = Field(default_factory=list)
    weight: float = DEFAULT_PEER_WEIGHT
    #: Optional per-industry vocabulary (03 §3.5 ``terms``) — demoted to hints
    #: per audit finding #7; they boost recall but never upgrade a status.
    terms: list[str] = Field(default_factory=list)


class AdjacencyGraph(BaseModel):
    """The loaded adjacency graph (families keyed by lowercase industry name)."""

    model_config = ConfigDict(extra="forbid")

    version: int = 1
    families: dict[str, AdjacencyFamily] = Field(default_factory=dict)

    def peers(self, industry: str) -> list[str]:
        return list(self.families.get(_key(industry), AdjacencyFamily()).peers)

    def weight(self, industry: str) -> float:
        return self.families.get(_key(industry), AdjacencyFamily()).weight

    def hint_terms(self, industry: str) -> list[str]:
        return list(self.families.get(_key(industry), AdjacencyFamily()).terms)


def _key(value: str) -> str:
    return str(value or "").strip().lower().replace(" ", "_")


def _norm_term(value: Any) -> str:
    """Normalize a vocab *term* (spaces preserved — terms are phrases)."""
    return str(value or "").strip().lower()


def _norm_list(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return [_key(value) for value in values if _key(value)]


def _norm_term_list(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return [_norm_term(value) for value in values if _norm_term(value)]


def parse_adjacency(data: Any) -> AdjacencyGraph:
    """Parse raw YAML data into an :class:`AdjacencyGraph` (deterministic)."""
    if not isinstance(data, dict):
        raise AdjacencyError("industry_adjacency.yaml must be a mapping at the top level")
    version = data.get("version", 1)
    try:
        version_int = int(version)
    except (TypeError, ValueError) as exc:
        raise AdjacencyError(f"version must be an integer, got {version!r}") from exc

    families_raw = data.get("families", {}) or {}
    if not isinstance(families_raw, dict):
        raise AdjacencyError("families must be a mapping of industry -> config")
    terms_raw = data.get("terms", {}) or {}
    if not isinstance(terms_raw, dict):
        raise AdjacencyError("terms must be a mapping of industry -> vocab list")

    families: dict[str, AdjacencyFamily] = {}
    for name, raw in families_raw.items():
        key = _key(str(name))
        if not key:
            continue
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise AdjacencyError(f"families[{name}] must be a mapping")
        peers = _norm_list(raw.get("peers", []))
        if key in peers:
            raise AdjacencyError(f"families[{name}] cannot list itself as a peer")
        weight_raw = raw.get("weight", DEFAULT_PEER_WEIGHT)
        try:
            weight = float(weight_raw)
        except (TypeError, ValueError) as exc:
            raise AdjacencyError(f"families[{name}].weight must be a number, got {weight_raw!r}") from exc
        if not 0 < weight <= 1:
            raise AdjacencyError(f"families[{name}].weight must be in (0, 1], got {weight}")
        families[key] = AdjacencyFamily(peers=peers, weight=weight, terms=_norm_term_list(terms_raw.get(key, [])))

    # Vocab-only industries (terms without a families entry) still resolve.
    for name, values in terms_raw.items():
        key = _key(str(name))
        if key and key not in families:
            families[key] = AdjacencyFamily(peers=[], weight=1.0, terms=_norm_term_list(values))

    return AdjacencyGraph(version=version_int, families=families)


def load_adjacency(path: str | Path | None = None) -> AdjacencyGraph:
    """Load ``industry_adjacency.yaml`` (missing file → empty graph)."""
    file_path = Path(path) if path else adjacency_file_path()
    if not file_path.exists():
        return AdjacencyGraph(version=1)
    try:
        data = yaml.safe_load(file_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise AdjacencyError(f"invalid YAML in {file_path.name}: {exc}") from exc
    return parse_adjacency(data)


def adjacency_file_path(config_dir: str | Path | None = None) -> Path:
    """Filesystem path of ``industry_adjacency.yaml`` (``config/`` by default)."""
    base = Path(config_dir) if config_dir else CONFIG_DIR
    return base / ADJACENCY_FILENAME


def adjacency_path(source: str, target: str) -> str:
    """Render the path label for a peer hit, e.g. ``healthcare→pharma``."""
    return f"{_key(source)}→{_key(target)}"


__all__ = [
    "ADJACENCY_FILENAME",
    "ADJACENCY_VERSION",
    "AdjacencyError",
    "AdjacencyFamily",
    "AdjacencyGraph",
    "adjacency_file_path",
    "adjacency_path",
    "load_adjacency",
    "parse_adjacency",
]

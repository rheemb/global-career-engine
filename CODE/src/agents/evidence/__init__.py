"""W2 evidence layer (gaps G6/G7) — modules, no rewrites.

- :mod:`profile_template` — ``config/my_profile.yaml`` loader (03 §3.4):
  owner-authored ground truth, pydantic-validated, unknown keys rejected.
- :mod:`adjacency` — ``config/industry_adjacency.yaml`` loader (03 §5.5) plus
  the deterministic adjacency scoring hook: a peer hit yields PARTIAL +
  ``adjacency_used``, never STRONG; coverage is scaled by the family weight.
- :mod:`builder` — the C2 :class:`~agents.evidence.builder.ExperienceFact` /
  :class:`~agents.evidence.builder.EvidenceSet` models and the precedence
  builder: template → resume → vocab hints (audit finding #7 — vocab-derived
  evidence is demoted to hints, never claims).
"""

from src.agents.evidence.adjacency import (
    AdjacencyGraph,
    adjacency_path,
    load_adjacency,
)
from src.agents.evidence.builder import (
    ExperienceFact,
    EvidenceSet,
    build_evidence_set,
    fact_from_candidate_evidence,
    fact_from_profile_template,
    hint_terms_for,
)
from src.agents.evidence.profile_template import (
    ProfileError,
    ProfileTemplate,
    load_profile_template,
    profile_path,
)

__all__ = [
    "AdjacencyGraph",
    "adjacency_path",
    "load_adjacency",
    "ExperienceFact",
    "EvidenceSet",
    "build_evidence_set",
    "fact_from_candidate_evidence",
    "fact_from_profile_template",
    "hint_terms_for",
    "ProfileError",
    "ProfileTemplate",
    "load_profile_template",
    "profile_path",
]

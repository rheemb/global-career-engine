"""Bounded analytical agents and the LLM boundary (Phase 4).

- :mod:`agents.jd_analysis` — JD Analyst: cited requirements from validated JD text.
- :mod:`agents.candidate_matching` — Matcher: requirements ↔ immutable evidence.
- :mod:`agents.jev` — recommendation node (never an authorizer).
- :mod:`agents.llm` — the single structured-output boundary for injected models.
- :mod:`agents.agent_prompts` — centralized, bounded prompts.

Policy (the only authorizer) lives in :mod:`workflow.policy`. No import-time I/O
and no live model/provider call on import.
"""

__all__: list[str] = []

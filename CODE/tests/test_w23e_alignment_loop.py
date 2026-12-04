"""W23e — regression: the ALIGN re-tailor loop must honor `max_alignment_loops`.

Defect (found live 2026-10-02, W23d Q5): `_node_evaluate_alignment` bounds
re-tailoring with `attempts_by_stage.get(STAGE_ALIGN, 0) < max_alignment_loops`,
but **STAGE_ALIGN was never incremented anywhere** — so any job whose
aggregate alignment stays below the floor re-tailored forever (byte-identical
prompt storm, model credit burned) until the executor's silent guard cutoff.

These tests drive the *full graph* with an always-below-floor alignment node
(the missing coverage) and assert the loop is bounded and lands on the
designed outcome: badge → approval gate.

Hermetic: fakes for tailor/claims/alignment nodes, no LLM, no store, no
network (`use_langgraph=False`, same construction as GraphLoopTests).
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from src.workflow.domain import ExecutionMode, InitiatorSource, TargetCountry, WorkflowInitiator, WorkflowState
from src.workflow.graph import STAGE_ALIGN, STAGE_TAILOR, WorkflowGraph, WorkflowNodes
from src.workflow.policy import PolicyEngine


def _workflow() -> WorkflowState:
    return WorkflowState(
        workflow_id="wf-w23e-align-loop",
        execution_mode=ExecutionMode.UI,
        target_country=TargetCountry.US,
        initiator=WorkflowInitiator(source=InitiatorSource.UI),
    )


def _nodes(counter: dict, align_score: float) -> WorkflowNodes:
    """Fake resume nodes: tailor counts calls; alignment always returns `align_score`."""

    def _tailor(state: dict) -> dict:
        counter["tailor"] = counter.get("tailor", 0) + 1
        return state

    def _claims(state: dict) -> dict:
        # No claim report at all → never blocks approval (flags ride along).
        return state

    def _align(state: dict) -> dict:
        counter["align"] = counter.get("align", 0) + 1
        return {**state, "alignment_report": SimpleNamespace(aggregate_score=align_score)}

    return WorkflowNodes(
        extract_jd=lambda state: state,
        analyze_jd=lambda state: state,
        match_candidate=lambda state: state,
        tailor_resume=_tailor,
        validate_claims=_claims,
        evaluate_alignment=_align,
    )


def _run_tailor_loop(graph: WorkflowGraph) -> dict:
    """Enter the graph at TAILOR (the defect's unit boundary): the fake early
    nodes (extract/analyze/match) have nothing to do with the loop under test
    and EXTRACT_JD honestly stops a from-scratch run without a real JD."""
    return graph.run(
        {"workflow": _workflow(), "resume_entry": STAGE_TAILOR, "node_trace": []}
    )


def _graph(counter: dict, align_score: float, **kwargs) -> WorkflowGraph:
    return WorkflowGraph(
        nodes=_nodes(counter, align_score),
        policy=PolicyEngine(),
        use_langgraph=False,
        **kwargs,
    )


class BelowFloorLoopTests(unittest.TestCase):
    def test_retailor_loop_is_bounded_by_max_alignment_loops(self) -> None:
        """Always-below-floor alignment: exactly 1 initial tailor + 2 loops, then stop."""
        counter: dict = {}
        graph = _graph(counter, align_score=40.0, min_jd_alignment=0.6, max_alignment_loops=2)
        result = _run_tailor_loop(graph)
        self.assertEqual(
            counter.get("tailor"),
            3,
            f"tailor ran {counter.get('tailor')} times; expected 1 + max_alignment_loops(2) = 3 "
            "(an unbounded count is the W23d identical-prompt storm)",
        )
        # The run must land somewhere real, not fall out of the executor guard.
        route = (result or {}).get("route", "")
        self.assertNotIn(route, {"", "ALIGN", "TAILOR_RESUME"}, f"run ended mid-loop (route={route!r})")

    def test_alignment_counter_advances_on_each_retailor(self) -> None:
        counter: dict = {}
        graph = _graph(counter, align_score=40.0, min_jd_alignment=0.6, max_alignment_loops=2)
        result = _run_tailor_loop(graph)
        workflow = (result or {}).get("workflow")
        self.assertIsNotNone(workflow)
        assert workflow is not None
        self.assertEqual(workflow.attempts_by_stage.get(STAGE_ALIGN, 0), 2)

    def test_floor_met_on_first_pass_tailors_once(self) -> None:
        counter: dict = {}
        graph = _graph(counter, align_score=75.0, min_jd_alignment=0.6, max_alignment_loops=2)
        _run_tailor_loop(graph)
        self.assertEqual(counter.get("tailor"), 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

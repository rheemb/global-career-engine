"""Local visualization of the actual shared workflow graph (Phase 5).

Renders the real stage topology from :mod:`workflow.graph` (``NODE_ORDER`` plus
the documented special/back edges) as deterministic metadata, Graphviz DOT, and
a self-contained inline SVG. Everything is generated locally: no CDN, no Mermaid
loader, no network, no JavaScript runtime.

The metadata/edges describe the *declared* topology. The graph's runtime routing
is state-driven (each node computes ``state["route"]``); ``SPECIAL_EDGES`` records
the non-linear transitions the graph actually performs (claim-repair loop,
approval regenerate/reject, and the approve→authorize/send targets).
"""

from __future__ import annotations

import json
from typing import Any

from src.workflow.domain import DEFAULT_GRAPH_VERSION
from src.workflow.graph import END_NODE, NODE_ORDER

STAGE_LABELS: dict[str, str] = {
    "LOAD": "Load",
    "EXTRACT_JD": "Extract JD",
    "VALIDATE_JD": "Validate JD",
    "ANALYZE_JD": "Analyze JD",
    "MATCH_CANDIDATE": "Match Candidate",
    "JEV_DECISION": "Jev Decision",
    "POLICY_DECISION": "Policy Decision",
    "TAILOR_RESUME": "Tailor Resume",
    "VALIDATE_CLAIMS": "Validate Claims",
    "EVALUATE_ALIGNMENT": "Evaluate Alignment",
    "APPROVAL_GATE": "Approval Gate",
    "AUTHORIZE_APPLICATION": "Authorize Application",
    "APPLY_APPLICATION": "Apply Application",
    "VERIFY_APPLICATION": "Verify Application",
    "RECONCILE_APPLICATION": "Reconcile Application",
    "CONTACT_RESEARCH": "Contact Research",
    "DRAFT_OUTREACH": "Draft Outreach",
    "OUTREACH_GATE": "Outreach Gate",
    "SEND_OUTREACH": "Send Outreach",
    "TRACK": "Track",
    "END": "End",
}

# Non-linear transitions performed by the graph's routing (see workflow/graph.py).
SPECIAL_EDGES: tuple[tuple[str, str, str], ...] = (
    ("VALIDATE_CLAIMS", "TAILOR_RESUME", "repair"),
    ("APPROVAL_GATE", "TAILOR_RESUME", "regenerate"),
    ("APPROVAL_GATE", "AUTHORIZE_APPLICATION", "approve"),
    ("OUTREACH_GATE", "SEND_OUTREACH", "approve"),
)


def _label(stage: str) -> str:
    return STAGE_LABELS.get(stage, stage)


def graph_metadata() -> dict[str, Any]:
    """Return deterministic topology metadata for the real graph."""
    nodes = [
        {"id": stage, "index": index, "label": _label(stage)}
        for index, stage in enumerate(NODE_ORDER)
    ]
    forward_edges = [
        {"from": NODE_ORDER[i], "to": NODE_ORDER[i + 1], "kind": "forward"}
        for i in range(len(NODE_ORDER) - 1)
    ]
    special_edges = [
        {"from": src, "to": dst, "kind": kind} for src, dst, kind in SPECIAL_EDGES
    ]
    return {
        "graph_version": DEFAULT_GRAPH_VERSION,
        "entry": NODE_ORDER[0],
        "end": END_NODE,
        "nodes": nodes,
        "forward_edges": forward_edges,
        "special_edges": special_edges,
    }


def to_dot(metadata: dict[str, Any] | None = None) -> str:
    """Render the topology as Graphviz DOT (deterministic ordering)."""
    meta = metadata or graph_metadata()
    lines = ["digraph workflow {", "  rankdir=TB;"]
    for node in meta["nodes"]:
        lines.append(f'  "{node["id"]}" [label="{node["label"]}"];')
    lines.append(f'  "{meta["end"]}" [label="End", shape=doublecircle];')
    for edge in meta["forward_edges"]:
        lines.append(f'  "{edge["from"]}" -> "{edge["to"]}";')
    for edge in meta["special_edges"]:
        lines.append(f'  "{edge["from"]}" -> "{edge["to"]}" [style=dashed, label="{edge["kind"]}"];')
    lines.append("}")
    return "\n".join(lines)


def to_svg(metadata: dict[str, Any] | None = None, *, column_height: int = 34, width: int = 360) -> str:
    """Render a self-contained inline SVG of the topology (no external assets)."""
    meta = metadata or graph_metadata()
    stages = [node["id"] for node in meta["nodes"]]
    node_y = {stage: 20 + index * column_height for index, stage in enumerate(stages)}
    end_y = 20 + len(stages) * column_height
    height = end_y + 30
    x_center = width // 2

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img" aria-label="Workflow graph">',
        '<style>'
        ".wf-node{fill:#fff;stroke:#e5e7eb;stroke-width:1}"
        ".wf-label{font:11px ui-monospace,Consolas,monospace;fill:#111827}"
        ".wf-edge{stroke:#9aa5b1;stroke-width:1;fill:none;marker-end:url(#arrow)}"
        ".wf-back{stroke:#9aa5b1;stroke-width:1;stroke-dasharray:4 3;fill:none;marker-end:url(#arrow)}"
        "</style>",
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" '
        'markerWidth="6" markerHeight="6" orient="auto-start-reverse">'
        '<path d="M0,0 L10,5 L0,10 z" fill="#9aa5b1"/></marker></defs>',
    ]
    # forward edges first so nodes draw on top
    for edge in meta["forward_edges"]:
        y1 = node_y[edge["from"]] + 12
        y2 = node_y[edge["to"]] - 2
        parts.append(f'<path class="wf-edge" d="M{x_center},{y1} L{x_center},{y2}"/>')
    for edge in meta["special_edges"]:
        if edge["from"] in node_y and edge["to"] in node_y:
            y1 = node_y[edge["from"]] + 12
            y2 = node_y[edge["to"]] + 12
            offset = 40 if edge["kind"] == "repair" else 60
            parts.append(
                f'<path class="wf-back" d="M{x_center + 30},{y1} '
                f'C{x_center + offset},{y1} {x_center + offset},{y2} {x_center + 30},{y2}"/>'
            )
    for node in meta["nodes"]:
        y = node_y[node["id"]]
        parts.append(f'<rect class="wf-node" x="40" y="{y}" width="{width - 80}" height="24" rx="3"/>')
        parts.append(
            f'<text class="wf-label" x="{x_center}" y="{y + 16}" text-anchor="middle">'
            f'{node["label"]} · {node["id"]}</text>'
        )
    parts.append(f'<circle cx="{x_center}" cy="{end_y + 12}" r="8" class="wf-node"/>')
    parts.append(
        f'<text class="wf-label" x="{x_center}" y="{end_y + 16}" text-anchor="middle">END</text>'
    )
    parts.append("</svg>")
    return "".join(parts)


def to_html(metadata: dict[str, Any] | None = None) -> str:
    """Self-contained HTML embedding the inline SVG (no scripts, no CDN)."""
    return (
        "<!doctype html><meta charset=\"utf-8\">"
        "<title>Workflow graph</title>"
        "<body style=\"margin:0;background:#fff\">"
        + to_svg(metadata)
        + "</body>"
    )


def metadata_json(metadata: dict[str, Any] | None = None) -> str:
    return json.dumps(metadata or graph_metadata(), indent=2, sort_keys=True)


__all__ = [
    "STAGE_LABELS",
    "SPECIAL_EDGES",
    "graph_metadata",
    "to_dot",
    "to_svg",
    "to_html",
    "metadata_json",
]

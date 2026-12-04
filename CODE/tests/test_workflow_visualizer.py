"""Phase 5 tests for the local workflow visualizer.

Verifies the visualization is generated from the actual graph topology and is
fully self-contained (no CDN, no scripts, no network). Hermetic.
"""

from __future__ import annotations

import json
import unittest

from workflow.graph import END_NODE, NODE_ORDER
from workflow.visualizer import (
    SPECIAL_EDGES,
    graph_metadata,
    metadata_json,
    to_dot,
    to_html,
    to_svg,
)


class MetadataTests(unittest.TestCase):
    def test_nodes_match_node_order(self) -> None:
        meta = graph_metadata()
        self.assertEqual([node["id"] for node in meta["nodes"]], list(NODE_ORDER))
        self.assertEqual(meta["entry"], NODE_ORDER[0])
        self.assertEqual(meta["end"], END_NODE)

    def test_forward_edges_are_consecutive(self) -> None:
        meta = graph_metadata()
        expected = [
            (NODE_ORDER[i], NODE_ORDER[i + 1]) for i in range(len(NODE_ORDER) - 1)
        ]
        actual = [(edge["from"], edge["to"]) for edge in meta["forward_edges"]]
        self.assertEqual(actual, expected)

    def test_special_edges_reference_real_stages(self) -> None:
        for src, dst, kind in SPECIAL_EDGES:
            self.assertIn(src, NODE_ORDER)
            self.assertIn(dst, NODE_ORDER)
            self.assertTrue(kind)

    def test_metadata_is_deterministic(self) -> None:
        self.assertEqual(metadata_json(), metadata_json())
        self.assertEqual(json.loads(metadata_json()), graph_metadata())


class DotTests(unittest.TestCase):
    def test_dot_contains_every_stage_and_end(self) -> None:
        dot = to_dot()
        self.assertTrue(dot.startswith("digraph workflow {"))
        self.assertTrue(dot.rstrip().endswith("}"))
        for stage in NODE_ORDER:
            self.assertIn(f'"{stage}"', dot)
        self.assertIn(f'"{END_NODE}"', dot)

    def test_dot_marks_back_edges_dashed(self) -> None:
        dot = to_dot()
        self.assertIn("style=dashed", dot)
        self.assertIn('"VALIDATE_CLAIMS" -> "TAILOR_RESUME"', dot)


class SvgTests(unittest.TestCase):
    def test_svg_is_self_contained(self) -> None:
        svg = to_svg()
        self.assertTrue(svg.startswith("<svg"))
        self.assertTrue(svg.endswith("</svg>"))
        self.assertNotIn("<script", svg)
        self.assertNotIn("cdn", svg.lower())
        # Only the SVG namespace may be an http URL (no external asset loads).
        self.assertEqual(svg.count("http"), 1)

    def test_svg_contains_every_stage_label(self) -> None:
        svg = to_svg()
        for stage in NODE_ORDER:
            self.assertIn(stage, svg)

    def test_svg_is_deterministic(self) -> None:
        self.assertEqual(to_svg(), to_svg())

    def test_html_embeds_svg_without_scripts(self) -> None:
        html = to_html()
        self.assertIn("<svg", html)
        self.assertNotIn("<script", html)
        self.assertNotIn("cdn", html.lower())


if __name__ == "__main__":
    unittest.main()

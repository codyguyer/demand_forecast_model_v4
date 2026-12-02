"""Static-analysis assertion: every caller of scripts.sql.load_forecast_only_to_sql
passes --target-table prod explicitly.

Protects against re-introducing the 'auto' regression in pipeline scripts. The
loader now requires --target-table at parse time, but a missing flag in a caller
list literal would only blow up at run time. This test parses each caller's AST
and proves the flag is present in the same list literal where the loader module
is referenced.
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
LOADER_TOKENS = (
    "scripts.sql.load_forecast_only_to_sql",
    "load_forecast_only_to_sql",
)
CALLER_FILES = [
    REPO_ROOT / "scripts" / "run_full_pipeline_sql.py",
    REPO_ROOT / "scripts" / "_phase23_finish.py",
    REPO_ROOT / "scripts" / "phase5_handoff_benchmark.py",
]


def _list_literal_strings(node: ast.AST) -> list[str]:
    """Return the string literals appearing as elements of an ast.List node."""
    strings: list[str] = []
    if not isinstance(node, ast.List):
        return strings
    for elt in node.elts:
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
            strings.append(elt.value)
    return strings


def _list_references_loader(strings: list[str]) -> bool:
    return any(
        any(token in s for token in LOADER_TOKENS) for s in strings
    )


def _find_loader_invocation_lists(tree: ast.AST) -> list[ast.List]:
    """Walk the AST and collect every ast.List literal that mentions the loader module."""
    matches: list[ast.List] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.List):
            strings = _list_literal_strings(node)
            if _list_references_loader(strings):
                matches.append(node)
    return matches


def _target_value_is_explicit(list_node: ast.List) -> bool:
    """The element after '--target-table' is the literal 'prod', or the run's own
    args.forecast_target_table (prod or test, validated by argparse choices)."""
    for i, elt in enumerate(list_node.elts[:-1]):
        if isinstance(elt, ast.Constant) and elt.value == "--target-table":
            nxt = list_node.elts[i + 1]
            if isinstance(nxt, ast.Constant):
                return nxt.value == "prod"
            return isinstance(nxt, ast.Attribute) and nxt.attr == "forecast_target_table"
    return False


class TestLoaderCallersPassTargetTable(unittest.TestCase):
    def test_every_loader_invocation_passes_target_table_prod(self) -> None:
        total_invocations = 0
        for caller_path in CALLER_FILES:
            self.assertTrue(
                caller_path.exists(),
                f"Expected caller file does not exist: {caller_path}",
            )
            tree = ast.parse(caller_path.read_text(encoding="utf-8"), filename=str(caller_path))
            loader_lists = _find_loader_invocation_lists(tree)
            self.assertGreaterEqual(
                len(loader_lists),
                1,
                f"No loader invocation list found in {caller_path}; test is misconfigured.",
            )
            for list_node in loader_lists:
                total_invocations += 1
                strings = _list_literal_strings(list_node)
                self.assertIn(
                    "--target-table",
                    strings,
                    f"Loader invocation in {caller_path} (line {list_node.lineno}) is missing '--target-table'.",
                )
                self.assertTrue(
                    _target_value_is_explicit(list_node),
                    f"Loader invocation in {caller_path} (line {list_node.lineno}) does not pass an explicit "
                    "target after --target-table ('prod', or the run's args.forecast_target_table).",
                )
        # Sanity: we expect to have inspected exactly 4 invocation sites
        # (1 in run_full_pipeline_sql.py, 1 in _phase23_finish.py, 2 in phase5_handoff_benchmark.py).
        self.assertEqual(
            total_invocations,
            4,
            f"Expected 4 total loader invocation sites, found {total_invocations}.",
        )


if __name__ == "__main__":
    unittest.main()

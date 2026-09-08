"""Boundary checks for the read-only source inventory."""

import json
import tempfile
import unittest
from pathlib import Path

from scripts.agents.inventory import acquisition_roots, inspect


class InventoryBoundaryTests(unittest.TestCase):
    def test_empty_acquisition_directory_has_no_roots(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertEqual(acquisition_roots(root), [])
            self.assertEqual(
                inspect(root, "empty", 6, 10)["disposition"],
                "missing_source_metadata",
            )

    def test_missing_arco_root_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            self.assertEqual(
                inspect(Path(temporary) / "missing", "arco", 6, 10)["disposition"],
                "missing_source_root",
            )

    def test_malformed_metadata_does_not_stop_source_discovery(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "agent.py").write_text("def run(): pass\n")
            for value in ["{broken", "[]", json.dumps({"repo": {"url": "nested"}})]:
                with self.subTest(value=value):
                    (root / ".source.json").write_text(value)
                    result = inspect(root, "source", 6, 10)
                    self.assertIn("metadata_error", result)
                    self.assertEqual(result["candidate_paths"], ["agent.py"])

    def test_source_file_bound_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "agent.py").write_text("def run(): pass\n")
            (root / "other.py").write_text("value = 1\n")
            result = inspect(root, "source", 6, 1)
            self.assertTrue(result["scan_truncated"])
            self.assertEqual(result["source_files_scanned"], 1)


if __name__ == "__main__":
    unittest.main()

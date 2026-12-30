"""Coverage gate must not accept absent collector records as zero evidence."""
import json
from pathlib import Path
import unittest

import coverage


class CoverageSchemaTests(unittest.TestCase):
    def setUp(self):
        self.complete = json.loads(
            (Path(__file__).resolve().parents[2]/"results/litmus.json").read_text()
        )["coverage"]

    def test_real_full_report_still_passes(self):
        report = coverage.analyse(self.complete)
        self.assertTrue(report["pass"])
        self.assertEqual(report["missing_bins"], [])
        self.assertEqual(sum(g["total"] for g in report["groups"].values()), 159)

    def test_empty_report_cannot_pass(self):
        report = coverage.analyse({})
        self.assertFalse(report["pass"])
        self.assertEqual(len(report["missing_bins"]), 159)
        self.assertTrue(report["required_missing"])

    def test_missing_required_optional_and_illegal_bins(self):
        # Dropping even optional or unreachable counters hides collector data.
        for key in ("A 0", "F 0", "G 2", "B 0 0", "G 4"):
            with self.subTest(key=key):
                cov = self.complete.copy()
                del cov[key]
                rep = coverage.analyse(cov)
                self.assertFalse(rep["pass"])
                self.assertEqual(rep["missing_bins"], [(key.split()[0],)+tuple(map(int,key.split()[1:]))])
                self.assertEqual(sum(g["total"] for g in rep["groups"].values()),159)

    def test_reject_unknown_duplicate_or_negative_bins(self):
        for bad in ({"G 5": 1}, {"A 0 1": 1}, {"Z 0": 1}, {"A 0": -1}, {"A 0": 1, " A 0": 2}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                coverage.analyse(bad)

    def test_illegal_hit_still_fails(self):
        cov = self.complete.copy()
        cov["B 0 0"] = 1
        rep = coverage.analyse(cov)
        self.assertFalse(rep["pass"])
        self.assertIn((("B",0,0),1),rep["illegal_hit"])


if __name__ == "__main__":
    unittest.main()

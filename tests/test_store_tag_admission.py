import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "model"))
from litmus import LitmusTest, ST, LD, assemble, full_catalog
from sc_oracle import sc_axiom_check, build_events


class StoreTagTests(unittest.TestCase):
    def test_reserve_explicit_values_before_automatic_assignment(self):
        a, b, c = ST(0), ST(2, 1), ST(0)
        test = LitmusTest("mixed", [[a, b], [c, LD(0, 0)]], [0, 2])
        self.assertEqual(b.val, 1)
        self.assertEqual({a.val, b.val, c.val}, {1, 2, 3})
        trace = [(1, 0, "ST", 0, a.val),
                 (2, 0, "ST", 2, b.val),
                 (3, 1, "ST", 0, c.val),
                 (4, 1, "LD", 0, c.val)]
        self.assertTrue(sc_axiom_check(build_events(trace))[0])
        self.assertEqual(int(assemble(test.threads[0]).splitlines()[1], 16) & 0x3fff, 1)

    def test_invalid_tags_rejected_without_touching_auto_ops(self):
        for vals in ((1, 1), (0, 2), (-1, 2), (16384, 2)):
            with self.subTest(vals=vals):
                auto = ST(2)
                with self.assertRaises(ValueError):
                    LitmusTest("invalid", [[auto, ST(0, vals[0]), ST(4, vals[1])]], [0, 2, 4])
                self.assertIsNone(auto.val)

    def test_reused_store_occurrence_rejected(self):
        op = ST(0)
        with self.assertRaises(ValueError):
            LitmusTest("reuse", [[op, op]], [0])
        self.assertIsNone(op.val)

    def test_valid_catalog_tags_and_original_assignment(self):
        for test in full_catalog():
            tags = [op.val for th in test.threads for op in th if op.kind == "ST"]
            self.assertEqual(tags, list(range(1, len(tags) + 1)))
            for th in test.threads:
                self.assertEqual(len(assemble(th).splitlines()), 64)


if __name__ == "__main__":
    unittest.main()

"""Check simulator result-block consistency using actual native output."""
import re
import tempfile
import unittest

import litmus
import run_litmus
import simrun


class ResultSummaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test = litmus.full_catalog()[0]
        cls.oracle = run_litmus._oracle_for(cls.test, 1000000)
        cls.img, log = simrun.build(name="summary-test")
        if cls.img is None:
            raise RuntimeError(log)
        with tempfile.TemporaryDirectory() as d:
            progs = litmus.write_programs(cls.test, d)
            cls.clean = run_litmus.simulate(cls.test, cls.img, 1, 0, 0, progs)

    def judge_raw(self, raw):
        res = simrun.parse(raw)
        res["rc"] = 0
        return run_litmus.judge(self.test, res, self.oracle)[0]

    def test_native_log_passes(self):
        self.assertEqual(self.judge_raw(self.clean["raw"]), [])

    def test_pass_cannot_hide_nonzero_error_count(self):
        raw = re.sub(r"(?m)^ERRORS 0$", "ERRORS 1", self.clean["raw"])
        self.assertNotEqual(raw, self.clean["raw"])
        self.assertTrue(self.judge_raw(raw))

    def test_missing_required_summary_field_rejected(self):
        for key in ("ERRORS", "CYCLES", "TXNS", "CHECKS"):
            with self.subTest(key=key):
                raw = re.sub(rf"(?m)^{key} .*$\n?", "", self.clean["raw"])
                self.assertTrue(self.judge_raw(raw))

    def test_duplicate_summary_field_rejected(self):
        for line in ("ERRORS 0", "STATUS PASS", "CYCLES 1", "TXNS 0", "CHECKS 0"):
            with self.subTest(line=line):
                raw = self.clean["raw"] + line + "\n"
                self.assertTrue(self.judge_raw(raw))

    def test_malformed_numeric_summary_rejected_without_exception(self):
        for line in ("ERRORS nope", "TXNS -1", "CYCLES 2 junk"):
            with self.subTest(line=line):
                key = line.split()[0]
                raw = re.sub(rf"(?m)^{key} .*$", line, self.clean["raw"])
                self.assertTrue(self.judge_raw(raw))


if __name__ == "__main__":
    unittest.main()

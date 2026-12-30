import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "model"))
import litmus
import run_litmus
import simrun
import sc_oracle


class TraceAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.test = litmus.LitmusTest("trace", [[litmus.ST(0), litmus.ST(2)], [litmus.LD(4,0)]], [0,2,4])
        self.oracle = sc_oracle.sc_outcomes(self.test)[:3]
        self.trace = ["TRACE 1 0 ST 0x000 0x1", "TRACE 2 0 ST 0x002 0x2", "TRACE 3 1 LD 0x004 0x0"]
        self.summary = ["RESULT 1 r0 0x0", "FINALMEM 0x000 0x1", "FINALMEM 0x002 0x2",
                        "FINALMEM 0x004 0x0", "OPS 2 1 0 0", "ERRORS 0", "STATUS PASS"]

    def judge(self, trace):
        result = simrun.parse("\n".join(trace + self.summary))
        result["rc"] = 0
        return run_litmus.judge(self.test, result, self.oracle)[0]

    def test_complete_trace_passes(self):
        self.assertEqual(self.judge(self.trace), [])

    def test_missing_or_invalid_trace_cannot_pass(self):
        bad = [
            [],
            self.trace[1:],
            self.trace + [self.trace[2]],
            [self.trace[1], self.trace[0], self.trace[2]],
            [self.trace[0].replace("0x000", "0x008"), *self.trace[1:]],
            [self.trace[0].replace("0x1", "0x9"), *self.trace[1:]],
            [*self.trace[:2], self.trace[2].replace("3 1", "3 3")],
            [*self.trace[:2], self.trace[2].replace("LD", "ST")],
        ]
        for trace in bad:
            with self.subTest(trace=trace):
                self.assertTrue(any(tag == "SC_AX:TRACE" for tag, _ in self.judge(trace)))

    def test_fence_only_thread_has_no_memory_trace(self):
        test = litmus.LitmusTest("fence", [[litmus.Op("FENCE")]], [])
        result = simrun.parse("OPS 0 0 0 0\nERRORS 0\nSTATUS PASS\n")
        result["rc"] = 0
        self.assertEqual(run_litmus.judge(test, result, sc_oracle.sc_outcomes(test)[:3])[0], [])


if __name__ == "__main__":
    unittest.main()

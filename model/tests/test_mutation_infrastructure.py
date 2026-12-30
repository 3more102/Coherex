"""Transport failures are not DUT mutation kills."""
import unittest
from unittest.mock import patch

import mutate


def report(checks):
    return {"built":True,"checks_failed":checks,"tests_total":2,"tests_pass":1 if checks else 2,
            "runs":2,"seconds":0.1,"pass":not checks}


class MutationInfrastructureTests(unittest.TestCase):
    def test_infrastructure_only_not_killed(self):
        rec=mutate.summarise("ARB_FIXED_PRIO",report({"INFRA":2}))
        self.assertFalse(rec["killed"])
        self.assertEqual(rec["infra_failures"],2)
        self.assertEqual(rec["checks"],{})

    def test_mixed_kill_retains_real_evidence(self):
        rec=mutate.summarise("ARB_FIXED_PRIO",report({"INFRA":1,"INV:FAIR":1}))
        self.assertTrue(rec["killed"])
        self.assertEqual(rec["infra_failures"],1)
        self.assertEqual(rec["checks"],{"INV:FAIR":1})
        self.assertEqual(rec["classes"],["liveness"])

    def test_real_kills_remain_qualified(self):
        rec=mutate.summarise("ARB_FIXED_PRIO",report({"INV:FAIR":1}))
        self.assertTrue(rec["killed"])
        self.assertEqual(rec["infra_failures"],0)
        self.assertEqual(rec["grade"],"liveness")

    def test_partial_campaign_is_not_pass(self):
        for checks,kills in (({"INFRA":2},0),({"INFRA":1,"INV:FAIR":1},1),({"INV:FAIR":1},1)):
            with self.subTest(checks=checks):
                with patch.object(mutate.run_litmus,"regress",return_value=report({})), \
                     patch.object(mutate,"run_mutant",return_value=report(checks)):
                    actual=mutate.qualify([object(),object()],configs=[(1,0,0)],
                        bugs=["ARB_FIXED_PRIO"],verbose=False)
                self.assertEqual(actual["killed"],kills)
                self.assertEqual(actual["infra_failures"],checks.get("INFRA",0))
                self.assertEqual(actual["pass"],"INFRA" not in checks)


if __name__=="__main__":
    unittest.main()

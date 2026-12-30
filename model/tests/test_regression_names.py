"""Prevent litmus test-name collisions in images and report dictionaries."""
import unittest

import litmus
import run_litmus
import simrun


def program(name, value):
    return litmus.LitmusTest(name, [[litmus.ST(0, value), litmus.LD(0, 0)]], [0])


class RegressionNameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.image, log = simrun.build(name="names-test")
        if cls.image is None:
            raise RuntimeError(log)

    def regress(self, tests):
        return run_litmus.regress(tests, image=self.image,
                                  configs=run_litmus.DEFAULT_CONFIGS[:1],
                                  jobs=1, verbose=False)

    def test_duplicate_name_rejected(self):
        with self.assertRaisesRegex(ValueError, "duplicate test name"):
            self.regress([program("duplicate", 1), program("duplicate", 2)])

    def test_sanitized_image_path_collision_rejected(self):
        with self.assertRaisesRegex(ValueError, "program directory"):
            self.regress([program("group/test", 1), program("group_test", 2)])

    def test_independent_native_programs_pass(self):
        report = self.regress([program("group/one", 1), program("group/two", 2)])
        self.assertTrue(report["pass"])
        self.assertEqual(report["tests_pass"], 2)
        self.assertEqual(report["runs"], 2)
        self.assertEqual(set(report["tests"]), {"group/one", "group/two"})


if __name__ == "__main__":
    unittest.main()

"""Check that invalid instruction fields never wrap into another program."""
import subprocess
import sys
import unittest
from pathlib import Path

import litmus


class AssemblerBoundsTests(unittest.TestCase):
    def test_field_limits(self):
        for args in ((-1, 0, 0, 0), (16, 0, 0, 0), (1, -1, 0, 0),
                     (1, 16, 0, 0), (1, 0, -1, 0), (1, 0, 1024, 0),
                     (2, 0, 0, -1), (2, 0, 0, 16384)):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    litmus.encode(*args)

    def test_load_register_does_not_wrap(self):
        for reg in (-1, 16, 32):
            with self.subTest(reg=reg):
                with self.assertRaises(ValueError):
                    litmus.assemble([litmus.LD(0, reg)])

    def test_valid_word_and_image(self):
        self.assertEqual(litmus.encode(15, 15, 1023, 16383), 0xffffffff)
        image = litmus.assemble([litmus.LD(1023, 15), litmus.ST(0, 16383)])
        self.assertEqual(image.splitlines()[:3], ["1fffc000", "20003fff", "f0000000"])
        self.assertEqual(len(image.splitlines()), litmus.PROG_WORDS)

    def test_optimization_does_not_remove_bounds(self):
        code = """
import litmus
for args in [(1, 0, 1024, 0), (2, 0, 0, 16384), (1,16,0,0)]:
    try: litmus.encode(*args)
    except ValueError: continue
    raise SystemExit(1)
try:
    litmus.assemble([litmus.LD(0, 0)] * litmus.PROG_WORDS)
except ValueError:
    raise SystemExit(0)
raise SystemExit(2)
"""
        p = subprocess.run([sys.executable, "-O", "-c", code], cwd=Path(litmus.__file__).parent)
        self.assertEqual(p.returncode, 0)


if __name__ == "__main__":
    unittest.main()

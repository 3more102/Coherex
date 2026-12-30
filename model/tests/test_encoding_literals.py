"""Regression for RTL encoding parser's literal and storage widths."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
import shutil

ROOT = Path(__file__).resolve().parents[2]


class EncodingLiteralTests(unittest.TestCase):
    def run_check(self, old, new):
        # Execute the actual CI entry point against a modified header.
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            shutil.copytree(ROOT / "model", d / "model")
            (d / "rtl").mkdir()
            text = (ROOT / "rtl/coherex_defs.vh").read_text()
            self.assertEqual(text.count(old), 1)
            (d / "rtl/coherex_defs.vh").write_text(text.replace(old, new))
            return subprocess.run(
                [sys.executable, str(d / "model/check_encodings.py")],
                text=True, capture_output=True, check=False,
            )

    def test_sized_literal_cannot_hide_truncation(self):
        for old, new in (
            ("3'd2", "1'd2"),
            ("3'd4", "2'd4"),
            ("4'd15", "3'd15"),
        ):
            # Match whole macro to avoid other identical values.
            name = {"1'd2": "ST_E", "2'd4": "CMD_PUTM", "3'd15": "OP_HALT"}[new]
            line = next(l for l in (ROOT / "rtl/coherex_defs.vh").read_text().splitlines()
                        if l.startswith("`define " + name + " "))
            with self.subTest(name=name):
                self.assertNotEqual(self.run_check(line, line.replace(old, new)).returncode, 0)

    def test_expression_prefix_is_not_a_literal(self):
        p = self.run_check("`define ST_E    3'd2", "`define ST_E    3'd2 + 1")
        self.assertNotEqual(p.returncode, 0)

    def test_alternative_literal_spellings(self):
        for value in ("3'H2", "3'b0_10", "3'o2", "2"):
            with self.subTest(value=value):
                p = self.run_check("`define ST_E    3'd2", "`define ST_E    " + value)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_storage_width_must_hold_all_encodings(self):
        for macro, old, new in (("ST_W", 3, 2), ("CMD_W", 3, 2), ("PH_W", 2, 1)):
            line = next(l for l in (ROOT / "rtl/coherex_defs.vh").read_text().splitlines()
                        if l.startswith("`define " + macro + " "))
            with self.subTest(macro=macro):
                p = self.run_check(line, line.replace(str(old), str(new)))
                self.assertNotEqual(p.returncode, 0)


if __name__ == "__main__":
    unittest.main()

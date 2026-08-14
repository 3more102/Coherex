#!/usr/bin/env python3
"""
Coherex - encoding cross-check between the RTL and the Python model.

Every layer of this project depends on one assumption that nothing else tests:
that `ST_MI` means 7 in `rtl/coherex_defs.vh` AND 7 in `model/mesi_spec.py`.

If those two drift apart, nothing crashes. The model checker keeps proving a
protocol correct, the litmus regression keeps passing, and the coverage report
keeps naming bins - only every state name in every report is now wrong, and the
invariants are being checked against the wrong states. That failure is silent,
which makes it worse than a crash, so it gets its own check.

This is also why the RTL defines are parsed rather than duplicated here: a
hand-maintained copy of the encodings in a third file would be one more thing
that can drift.

    python check_encodings.py          # exit 0 if the two agree
"""

from __future__ import annotations

import os
import re
import sys

import litmus
import mesi_spec as S

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFS = os.path.join(ROOT, "rtl", "coherex_defs.vh")

# `define NAME  3'd5     /  `define NAME 4  /  `define NAME 4'd15
_RE_DEF = re.compile(
    r"^\s*`define\s+(\w+)\s+(?:\d+\s*'\s*[dbh])?([0-9a-fA-F]+)\b")


def parse_defs(path=DEFS):
    """Pull the integer `defines out of the Verilog header."""
    out = {}
    with open(path) as fh:
        for ln in fh:
            m = _RE_DEF.match(ln)
            if not m:
                continue
            name, val = m.group(1), m.group(2)
            base = 16 if "'h" in ln.split("//")[0] else 2 if "'b" in ln.split("//")[0] else 10
            try:
                out[name] = int(val, base)
            except ValueError:
                pass
    return out


def expected():
    """What the Python side believes, keyed by the Verilog macro name."""
    exp = {}
    for code, name in S.STATE_NAME.items():
        exp[f"ST_{name}"] = code
    for code, name in S.CMD_NAME.items():
        exp[f"CMD_{'NONE' if name == '-' else name}"] = code

    # Phases and opcodes have no table in mesi_spec (they are RTL/TB concepts),
    # so they are stated here - but the opcodes are taken from litmus.py, which
    # is what actually assembles the program images.
    exp.update({"PH_IDLE": 0, "PH_REQ": 1, "PH_SNP": 2, "PH_DAT": 3})
    exp.update({
        "OP_NOP": litmus.OP_NOP, "OP_LD": litmus.OP_LD, "OP_ST": litmus.OP_ST,
        "OP_FENCE": litmus.OP_FENCE, "OP_HALT": litmus.OP_HALT,
    })
    return exp


def check_geometry(defs, problems):
    """The address decode has to agree too, or the maps address other lines."""
    addr_w, wpl, sets = defs.get("ADDR_W"), defs.get("WPL"), defs.get("SETS")
    idx_w, tag_w = defs.get("IDX_W"), defs.get("TAG_W")

    if None in (addr_w, wpl, sets, idx_w, tag_w):
        problems.append("geometry: a required `define is missing from the header")
        return

    off_w = wpl.bit_length() - 1
    if (1 << off_w) != wpl:
        problems.append(f"geometry: WPL={wpl} is not a power of two")
    if (1 << idx_w) != sets:
        problems.append(f"geometry: SETS={sets} does not match IDX_W={idx_w}")
    if off_w + idx_w + tag_w != addr_w:
        problems.append(
            f"geometry: OFF_W({off_w}) + IDX_W({idx_w}) + TAG_W({tag_w}) "
            f"!= ADDR_W({addr_w})")

    # litmus.line_idx / line_tag reimplement this decode to build the address
    # maps; if they disagree, the "set" map silently stops colliding and the
    # conflict-miss tests quietly become ordinary ones.
    if litmus.line_idx(0x10) != (0x10 >> off_w) & (sets - 1):
        problems.append("geometry: litmus.line_idx does not match the RTL decode")
    if litmus.line_tag(0x10) != (0x10 >> (off_w + idx_w)):
        problems.append("geometry: litmus.line_tag does not match the RTL decode")

    ncore = defs.get("NCORE")
    if ncore and (ncore & (ncore - 1)):
        problems.append(f"geometry: NCORE={ncore} is not a power of two "
                        f"(the bus arbiter's mask assumes it is)")


def main():
    print("== Coherex: RTL / model encoding cross-check ==")
    print(f"  {DEFS}")

    defs = parse_defs()
    exp = expected()
    problems = []

    for name, want in sorted(exp.items()):
        got = defs.get(name)
        if got is None:
            problems.append(f"{name}: missing from the Verilog header")
        elif got != want:
            problems.append(f"{name}: RTL says {got}, model says {want}")

    check_geometry(defs, problems)

    print(f"  {len(exp)} encodings checked, "
          f"geometry ADDR_W={defs.get('ADDR_W')} SETS={defs.get('SETS')} "
          f"WPL={defs.get('WPL')} NCORE={defs.get('NCORE')}")

    if problems:
        print(f"\n  {len(problems)} MISMATCH(ES):")
        for p in problems:
            print(f"    {p}")
        print("\n  Encoding check : FAIL")
        return 1

    print("\n  Encoding check : PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

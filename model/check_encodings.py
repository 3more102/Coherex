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

# Match complete unsigned integer literals, not the prefix of an expression.
# A sized literal that overflows its declared width would be truncated by
# Verilog, and must not be admitted as the untruncated Python integer.
_RE_DEF = re.compile(
    r"^\s*`define\s+(\w+)\s+"
    r"(?:(\d[\d_]*)\s*'\s*([bBoOdDhH])\s*)?([0-9a-fA-F_]+)\s*$"
)
_RADIX = {"b": 2, "o": 8, "d": 10, "h": 16}


def parse_defs(path=DEFS):
    """Pull non-truncated unsigned integer defines out of the Verilog header."""
    out = {}
    with open(path) as fh:
        for ln in fh:
            m = _RE_DEF.fullmatch(ln.split("//", 1)[0].strip())
            if not m:
                continue
            name, width, radix, digits = m.groups()
            try:
                value = int(digits.replace("_", ""), _RADIX[radix.lower()] if radix else 10)
                if width is not None:
                    bits = int(width.replace("_", ""))
                    if bits <= 0 or value.bit_length() > bits:
                        continue
                out[name] = value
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
    off_w_rtl = defs.get("OFF_W")

    if None in (addr_w, wpl, sets, idx_w, tag_w, off_w_rtl):
        problems.append("geometry: a required `define is missing from the header")
        return

    # OFF_W is a `define in its own right (rtl/coherex_defs.vh), read by
    # A_OFF/A_IDX/A_TAG for the actual address decode - it is not merely
    # documentation of WPL. Deriving off_w from WPL and never reading OFF_W
    # back would let the two drift silently: an edit to OFF_W alone changes
    # every address decode in the RTL while this check keeps passing.
    off_w = wpl.bit_length() - 1
    if (1 << off_w) != wpl:
        problems.append(f"geometry: WPL={wpl} is not a power of two")
    if off_w_rtl != off_w:
        problems.append(
            f"geometry: OFF_W={off_w_rtl} does not match WPL={wpl} "
            f"(expected OFF_W={off_w})")
    if (1 << idx_w) != sets:
        problems.append(f"geometry: SETS={sets} does not match IDX_W={idx_w}")
    if off_w + idx_w + tag_w != addr_w:
        problems.append(
            f"geometry: OFF_W({off_w}) + IDX_W({idx_w}) + TAG_W({tag_w}) "
            f"!= ADDR_W({addr_w})")

    # DATA_W/LINE_W and SRC_W/NCORE are two more pairs the header states
    # twice (once as the base width, once as something derived from it);
    # cross-check them the same way as WPL/OFF_W rather than trusting the
    # comment that says what the relationship is supposed to be.
    data_w, line_w = defs.get("DATA_W"), defs.get("LINE_W")
    if data_w is not None and line_w is not None and line_w != wpl * data_w:
        problems.append(
            f"geometry: LINE_W={line_w} != WPL({wpl}) * DATA_W({data_w})")

    ncore = defs.get("NCORE")
    src_w = defs.get("SRC_W")
    if ncore and (ncore & (ncore - 1)):
        problems.append(f"geometry: NCORE={ncore} is not a power of two "
                        f"(the bus arbiter's mask assumes it is)")
    if ncore and src_w is not None and (1 << src_w) < ncore:
        problems.append(
            f"geometry: SRC_W={src_w} cannot address NCORE={ncore} sources")

    # litmus.line_idx / line_tag reimplement this decode to build the address
    # maps; if they disagree, the "set" map silently stops colliding and the
    # conflict-miss tests quietly become ordinary ones.
    if litmus.line_idx(0x10) != (0x10 >> off_w) & (sets - 1):
        problems.append("geometry: litmus.line_idx does not match the RTL decode")
    if litmus.line_tag(0x10) != (0x10 >> (off_w + idx_w)):
        problems.append("geometry: litmus.line_tag does not match the RTL decode")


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

    # The loop above only walks `exp` - what Python expects to find - so an
    # RTL-only encoding (a typo'd state, a leftover bug-variant define, a new
    # macro nobody wired into mesi_spec.py yet) has nothing asking for it and
    # passes silently. This direction catches that: any ST_*/CMD_*/PH_*/OP_*
    # macro parsed out of the header that `exp` never mentions.
    prefixes = ("ST_", "CMD_", "PH_", "OP_")
    width_macros = {"ST_W", "CMD_W", "PH_W"}    # field widths, not enum values
    for name in sorted(defs):
        if name.startswith(prefixes) and name not in exp and name not in width_macros:
            problems.append(f"{name}: defined in RTL (={defs[name]}) but the "
                            f"model never expects it - dead or unwired encoding")

    # Declared signal widths must also hold every expected state/command/phase.
    # Otherwise valid literal encodings are truncated when stored in the RTL.
    for prefix, width_name in (("ST_", "ST_W"), ("CMD_", "CMD_W"), ("PH_", "PH_W")):
        width = defs.get(width_name)
        needed = max(v.bit_length() for k, v in exp.items() if k.startswith(prefix))
        if width is None or width < needed:
            problems.append(f"{width_name}: {width!r} cannot represent all {prefix} encodings "
                            f"(requires at least {needed} bits)")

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

#!/usr/bin/env python3
"""
Coherex - the functional coverage model.

tb/cov_collector.v emits bins as bare integers ("COV C 6 2 41").  This module
is the only place that turns those integers into names, and it does it from the
tables in mesi_spec.py, so a state can never be renamed in one half of the
project and not the other.

The report is deliberately opinionated about which holes matter:

  ILLEGAL   A bin that the protocol says is unreachable.  A non-zero count is
            a FAILURE, not a coverage gap - it means the DUT reached a state
            the specification forbids and no other checker noticed.  This is
            the reason coverage lives next to mesi_spec.py: the same table that
            defines the protocol decides which bins may legally be hit.

  REQUIRED  A bin the regression is expected to hit.  Group F is where the
            interesting ones are: those are the transient-window races that
            rules R1 and R2 exist for.  A regression that leaves F at zero has
            verified a cache, not a coherence protocol.

  OPTIONAL  Legal but not guaranteed by any particular test list (rare
            transitions, 4-way concurrency).  Reported, never fatal.

Coverage that only counts what happened is a progress bar.  Coverage that
knows what MUST happen and what MUST NOT is a check.
"""

from __future__ import annotations

import json
import os
import sys

import mesi_spec as S

# ---------------------------------------------------------------------------
# Group F event codes.  Mirrored from the localparams in tb/cov_collector.v.
# ---------------------------------------------------------------------------
F_NAME = [
    "R1_SM_INVAL",      # SM snooped by GETM/UPG  -> demote to IM, reissue GETM
    "R2_MI_GETS",       # MI snooped by GETS      -> supply, cancel PUTM
    "R2_MI_GETM",       # MI snooped by GETM/UPG  -> supply, cancel PUTM
    "IS_SNOOPED",
    "IM_SNOOPED",
    "EVICT_DIRTY",
    "EVICT_CLEAN",
    "SILENT_E_M",
    "GETS_RET_E",
    "GETS_RET_S",
    "UPG_ISSUED",
    "MULTI_PENDING",
]

#: The corner events the regression is required to reach.  R1/R2 are the whole
#: reason the transient states exist; MULTI_PENDING is what makes a snoop land
#: on a transient cache in the first place.  If these are zero the sweep never
#: opened a transient window and every green result below it is uninformative.
F_REQUIRED = {
    "R1_SM_INVAL", "R2_MI_GETS", "R2_MI_GETM",
    "IS_SNOOPED", "IM_SNOOPED",
    "EVICT_DIRTY", "EVICT_CLEAN", "SILENT_E_M",
    "GETS_RET_E", "GETS_RET_S", "UPG_ISSUED", "MULTI_PENDING",
}

#: Group D's "effective state" axis: index 4 is the conflict-miss bin, which is
#: a tag mismatch rather than a state.  See the D sampler in cov_collector.v.
D_NAME = [S.STATE_NAME[S.I], S.STATE_NAME[S.S], S.STATE_NAME[S.E],
          S.STATE_NAME[S.M], "CONFLICT"]


# ---------------------------------------------------------------------------
# Legality, decided by the protocol tables rather than by hand
# ---------------------------------------------------------------------------
def _legal_transition(a, b):
    """Is a -> b a transition the state machine can actually make?"""
    if a == b:
        return False                      # group B only records changes
    legal = {
        S.I:  {S.IS, S.IM},               # a miss allocates transient
        S.S:  {S.I, S.SM},                # invalidated, or upgrading
        S.E:  {S.I, S.S, S.M},            # invalidated, downgraded, silent E->M
        S.M:  {S.I, S.S, S.MI},           # invalidated, downgraded, evicting
        S.IS: {S.S, S.E},                 # fill returns shared or exclusive
        S.IM: {S.M},                      # fill returns ownership
        S.SM: {S.M, S.IM},                # upgrade lands, or R1 demotes it
        S.MI: {S.I},                      # writeback lands, or R2 cancels it
    }
    return b in legal.get(a, set())


def _legal_snoop(state, cmd):
    """Can a cache in `state` OBSERVE `cmd` on the bus for its own line?

    Group C samples every cache that has the line allocated while a command
    goes by, so a PUTM shows up here even though no cache responds to one.
    That is worth keeping rather than filtering out, because which states can
    coexist with a PUTM is itself an invariant: a PUTM comes from a cache in
    MI, which got there from M, and M excludes every other copy.  So the only
    caches that may see a PUTM for their line are ones that have allocated the
    frame but hold no data yet - IS and IM.  Any state in HAS_DATA appearing
    here means two caches held the line while one of them owned it dirty.
    """
    if cmd == S.NONE:
        return False
    if state == S.I:
        return False                      # I is invisible to snoops
    if cmd == S.PUTM:
        return state not in S.HAS_DATA    # only IS / IM may coexist with it
    if cmd == S.UPG:
        # The UPG requester already holds the line in S, so by SWMR/EXCL (both
        # proven at Layer 0) no other cache can be in E, M or MI while the
        # snoop passes: all three mean either exclusive ownership or a dirty
        # owner, neither of which can coexist with a second cache already
        # holding a readable S copy. _legal_bus's UPG case makes the same
        # argument from the bus's `supplied` flag ("supplied=1 on an UPG
        # would mean a sharer and an owner coexisted"); this is that argument
        # applied to the snooping cache's own state. Without this, a real
        # SWMR/EXCL violation landing in one of these three bins would show
        # up as ordinary coverage progress instead of tripping ILLEGAL BINS
        # HIT - the one thing this coverage model is supposed to catch.
        return state not in (S.E, S.M, S.MI)
    return True


def _legal_bus(cmd, shared, supplied):
    """Is this (cmd, shared, supplied) combination reachable on the bus?"""
    if cmd == S.NONE:
        return False
    if cmd == S.PUTM:
        # Nobody responds to a writeback: it can neither be shared nor supplied.
        return not shared and not supplied
    if cmd == S.UPG:
        # The requester holds the line in S, so no other cache can be in M or
        # MI, and only those states supply data.  supplied=1 on an UPG would
        # mean a sharer and an owner coexisted.
        return not supplied
    # GETS and GETM: all four combinations are legal.  In particular
    # GETM + shared=1 is normal, not a violation - `shared` is evaluated from
    # the PRE-transition state during PH_REQ, so sharers assert it in the same
    # transaction that goes on to invalidate them at PH_SNP.
    return True


def _legal_local(dst, is_write):
    return True                           # every state can see a load or store


# ---------------------------------------------------------------------------
# Bin naming
# ---------------------------------------------------------------------------
def bin_name(key):
    """key is the tuple ('C', 6, 2) parsed from a COV line."""
    g = key[0]
    n = S.STATE_NAME
    c = S.CMD_NAME
    if g == "A":
        return f"state {n[key[1]]}"
    if g == "B":
        return f"trans {n[key[1]]}->{n[key[2]]}"
    if g == "C":
        return f"snoop {n[key[1]]} x {c[key[2]]}"
    if g == "D":
        return f"local {D_NAME[key[1]]} x {'ST' if key[2] else 'LD'}"
    if g == "E":
        return (f"bus {c[key[1]]} shared={key[2]} "
                f"src={'cache' if key[3] else 'mem'}")
    if g == "F":
        return f"event {F_NAME[key[1]]}"
    if g == "G":
        return f"pending {key[1]}"
    return " ".join(map(str, key))


def bin_class(key):
    """One of 'illegal', 'required', 'optional'."""
    g = key[0]
    if g == "A":
        return "required" if key[1] in S.STABLE else "optional"
    if g == "B":
        return "optional" if _legal_transition(key[1], key[2]) else "illegal"
    if g == "C":
        return "optional" if _legal_snoop(key[1], key[2]) else "illegal"
    if g == "D":
        return "optional" if _legal_local(key[1], key[2]) else "illegal"
    if g == "E":
        return "optional" if _legal_bus(key[1], key[2], key[3]) else "illegal"
    if g == "F":
        return "required" if F_NAME[key[1]] in F_REQUIRED else "optional"
    if g == "G":
        # 0 and 1 pending are unavoidable; 2+ is what makes snoops race, and
        # anything above NCORE is impossible.
        return "required" if key[1] in (0, 1, 2) else "optional"
    return "optional"


GROUP_TITLE = {
    "A": "state occupancy",
    "B": "state transitions",
    "C": "snoop cross (snooped state x bus command)",
    "D": "local request cross (state x load/store)",
    "E": "bus transaction cross (command x shared x data source)",
    "F": "named corner events",
    "G": "request concurrency",
}


# Exact counter schema of cov_collector.v's dump, including zero-valued bins.
# The cluster has four cores (SPEC.md §1), so G spans 0..4.
EXPECTED_BINS = (
    {("A", a) for a in S.STATE_NAME}
    | {("B", a, b) for a in S.STATE_NAME for b in S.STATE_NAME}
    | {("C", a, b) for a in S.STATE_NAME for b in S.CMD_NAME}
    | {("D", a, b) for a in range(len(D_NAME)) for b in (0, 1)}
    | {("E", a, b, c) for a in S.CMD_NAME for b in (0, 1) for c in (0, 1)}
    | {("F", a) for a in range(len(F_NAME))}
    | {("G", a) for a in range(5)}
)

# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------
def parse_coverage(cov):
    """Accept either a run_litmus report dict or its 'coverage' sub-dict.

    Keys arrive as space-joined strings ("C 6 2") because that survives JSON.
    """
    if isinstance(cov, dict) and "coverage" in cov:
        cov = cov["coverage"]
    if not isinstance(cov, dict):
        raise ValueError("coverage must be a bin dictionary")
    out = {}
    for k, v in cov.items():
        try:
            parts = k.split() if isinstance(k, str) else list(k)
            key = (parts[0],) + tuple(int(x) for x in parts[1:])
        except (IndexError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid coverage bin {k!r}") from exc
        if key not in EXPECTED_BINS:
            raise ValueError(f"unknown coverage bin {k!r}")
        if key in out:
            raise ValueError(f"duplicate coverage bin {k!r}")
        if type(v) is not int or v < 0:
            raise ValueError(f"invalid coverage count for {k!r}: {v!r}")
        out[key] = v
    return out


def analyse(cov):
    """Return a per-group summary plus the two lists that actually matter."""
    cov = parse_coverage(cov)
    missing_bins = sorted(EXPECTED_BINS - cov.keys())
    # Account for every bin in the denominator, but retain a distinct
    # missing-record failure: absence is not evidence of a zero count.
    for key in missing_bins:
        cov[key] = 0
    groups = {}
    illegal_hit = []
    required_missing = []

    for key, count in sorted(cov.items()):
        g = key[0]
        cls = bin_class(key)
        rec = groups.setdefault(g, {"total": 0, "hit": 0, "legal": 0,
                                    "legal_hit": 0, "bins": []})
        rec["total"] += 1
        if count:
            rec["hit"] += 1
        if cls != "illegal":
            rec["legal"] += 1
            if count:
                rec["legal_hit"] += 1
        rec["bins"].append((key, count, cls))

        if cls == "illegal" and count:
            illegal_hit.append((key, count))
        if cls == "required" and not count:
            required_missing.append(key)

    for rec in groups.values():
        rec["pct"] = (100.0 * rec["legal_hit"] / rec["legal"]) if rec["legal"] else 100.0

    legal = sum(r["legal"] for r in groups.values())
    legal_hit = sum(r["legal_hit"] for r in groups.values())
    return {
        "groups": groups,
        "illegal_hit": illegal_hit,
        "required_missing": required_missing,
        "missing_bins": missing_bins,
        "legal_bins": legal,
        "legal_hit": legal_hit,
        "pct": (100.0 * legal_hit / legal) if legal else 0.0,
        # An illegal bin with a count is a functional failure, so it fails the
        # coverage report the same way a broken assertion fails a test.
        "pass": not illegal_hit and not required_missing and not missing_bins,
    }


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def print_report(rep, show_bins=False):
    print(f"  {'group':<5} {'title':<46} {'hit/legal':>10} {'%':>7}")
    print(f"  {'-'*5} {'-'*46} {'-'*10} {'-'*7}")
    for g in sorted(rep["groups"]):
        r = rep["groups"][g]
        print(f"  {g:<5} {GROUP_TITLE.get(g, ''):<46} "
              f"{r['legal_hit']:>4}/{r['legal']:<5} {r['pct']:>6.1f}%")
    print(f"\n  overall  {rep['legal_hit']}/{rep['legal_bins']} legal bins "
          f"covered   {rep['pct']:.1f}%")

    if show_bins:
        for g in sorted(rep["groups"]):
            print(f"\n  -- group {g}: {GROUP_TITLE.get(g, '')}")
            for key, count, cls in rep["groups"][g]["bins"]:
                if cls == "illegal" and not count:
                    continue            # unreachable and unhit: nothing to say
                mark = "!!" if (cls == "illegal" and count) else \
                       "??" if (cls == "required" and not count) else "  "
                print(f"   {mark} {bin_name(key):<44} {count:>8}")

    if rep["illegal_hit"]:
        print(f"\n  ILLEGAL BINS HIT ({len(rep['illegal_hit'])}) - the DUT "
              f"reached states the protocol forbids:")
        for key, count in rep["illegal_hit"]:
            print(f"    {bin_name(key):<44} {count}")

    if rep["missing_bins"]:
        print(f"\n  COVERAGE RECORDS MISSING ({len(rep['missing_bins'])}) - "
              "the collector report is incomplete:")
        for key in rep["missing_bins"]:
            print(f"    {bin_name(key)}")

    if rep["required_missing"]:
        print(f"\n  REQUIRED BINS NOT HIT ({len(rep['required_missing'])}) - "
              f"the regression never opened these windows:")
        for key in rep["required_missing"]:
            print(f"    {bin_name(key)}")

    print(f"\n  Coverage result : {'PASS' if rep['pass'] else 'FAIL'}")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    show = "--bins" in argv
    argv = [a for a in argv if a != "--bins"]
    src = argv[0] if argv else os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "results", "litmus.json")

    with open(src) as fh:
        data = json.load(fh)

    print("== Coherex: functional coverage ==")
    print(f"  source {src}")
    if isinstance(data, dict) and "runs" in data:
        print(f"  {data['runs']} runs, {data.get('cycles', 0)} cycles, "
              f"{data.get('txns', 0)} bus transactions")
    print()
    rep = analyse(data)
    print_report(rep, show_bins=show)

    out = os.path.join(os.path.dirname(os.path.abspath(src)), "coverage.json")
    with open(out, "w") as fh:
        json.dump({
            "pct": rep["pct"],
            "legal_bins": rep["legal_bins"],
            "legal_hit": rep["legal_hit"],
            "illegal_hit": [[bin_name(k), c] for k, c in rep["illegal_hit"]],
            "required_missing": [bin_name(k) for k in rep["required_missing"]],
            "missing_bins": [bin_name(k) for k in rep["missing_bins"]],
            "groups": {g: {"legal": r["legal"], "legal_hit": r["legal_hit"],
                           "pct": round(r["pct"], 1)}
                       for g, r in rep["groups"].items()},
            "pass": rep["pass"],
        }, fh, indent=2)
    print(f"  wrote {out}")
    return 0 if rep["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""
Coherex Layer 3 - mutation qualification of the RTL verification environment.

A green regression proves nothing on its own.  It says the environment did not
complain; it does not say the environment CAN complain.  This layer answers the
only question that makes the green meaningful: if the design were wrong, would
we have found out?

Each mutant is one realistic coherence defect from the catalog in
mesi_spec.py, compiled into the RTL through a `+define+` that is already
sitting in the source behind an `ifdef.  The mutant then faces the identical
regression the clean design passed - same tests, same seeds, same checkers -
by calling run_litmus.regress() rather than a reduced stand-in.  A mutant that
survives that is a hole in the verification, and the report names it.

What gets recorded is not just kill/survive but WHICH check killed it and how
early.  That distinction is the useful engineering output:

  * A bug caught only by DV1/DV2 (the golden-memory comparison) is caught by a
    white-box probe into cache arrays.  Real silicon has no such probe.
  * A bug caught by SC_OP or SC_AX is caught from the architectural interface
    alone, which is the check that would still exist on a real chip.
  * A bug caught by HANG is a deadlock, which no data comparison would ever
    have noticed.

So a bug killed ONLY by DV1 is a weaker result than one killed by SC_OP, and
the report separates them instead of averaging them into a single score.

Two mutants deserve a note:

  ARB_FIXED_PRIO  lives in the bus, not the cache, and is not in the Layer 0
      catalog at all - the model has no arbiter.  It is the check that Layer 3
      covers ground Layer 0 structurally cannot.  It is a fairness bug: the
      protocol stays correct, cores just starve, and it is caught by the bus
      checker's FAIR rule (a grant-count bound, tb/bus_protocol_checker.v),
      not by HANG.  HANG's own threshold is looser - it waits for the whole
      program to fail to retire - so FAIR always trips first and HANG has
      never actually killed a mutant in this project's recorded history.
      results/mutation.json records the real check: `"checks": {"INV:FAIR":
      12}`.

  E_SHARED_SILENT  is subtle enough that it can survive a small regression.
      If it survives here, that is a real finding about the test list, and it
      is reported as one rather than quietly dropped.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time

import litmus
import mesi_spec
import run_litmus
import simrun

#: Mutants that exist only in the RTL.  Layer 0 cannot model an arbiter, so
#: this bug has no counterpart in mesi_spec.BUGS and is listed separately.
RTL_ONLY = {
    "ARB_FIXED_PRIO":
        "Bus arbiter uses fixed priority instead of round-robin, so a "
        "high-numbered core can be starved indefinitely.",
}

#: Which layer of judgement a check belongs to.  Used to grade a kill.
CHECK_CLASS = {
    "INV": "white-box",     # cache-array probes: SWMR, EXCL, DV1, DV2, VAL
    "HANG": "liveness",
    "SC_OP": "black-box",   # architectural outcome vs the SC oracle
    "SC_AX": "black-box",   # acyclicity of the observed execution graph
}

#: Sub-tags of INV that are NOT cache-array probes.  STRV and FAIR are bus
#: liveness and fairness properties: they read request/grant signals, which are
#: observable at the pins, so grading them as white-box would understate what
#: they prove.
INV_LIVENESS = {"STRV", "FAIR"}


def check_class(check):
    head, _, tag = check.partition(":")
    if head == "INV" and tag in INV_LIVENESS:
        return "liveness"
    return CHECK_CLASS.get(head, "other")


def all_bugs():
    bugs = dict(mesi_spec.BUGS)
    bugs.update(RTL_ONLY)
    return bugs


# ---------------------------------------------------------------------------
def run_mutant(bug, tests, configs, jobs, cov=False):
    """Compile the RTL with `bug` injected and run the full regression."""
    rep = run_litmus.regress(
        tests, configs=configs, defines=(f"BUG_{bug}",), jobs=jobs,
        cov=cov, verbose=False, name=f"mut_{bug.lower()}")
    return rep


def summarise(bug, rep):
    """Turn a mutant's regression report into a kill record."""
    if not rep.get("built"):
        # A mutant that does not compile has NOT been qualified.  Reporting it
        # as "survived" would understate the score; reporting it as "killed"
        # would overstate it, since nothing was ever run.  It is its own
        # outcome and it fails the layer until it is fixed.
        return {"bug": bug, "killed": False, "build_failed": True,
                "grade": "BUILD FAILED", "checks": {}, "classes": [],
                "infra_failures": 0,
                "build_log": (rep.get("build_log", "") or "").strip()[-400:],
                "tests_failed": 0, "tests_total": 0, "runs": 0}

    checks = dict(rep["checks_failed"])
    # Transport/simulator-infrastructure errors never exercised the DUT.
    # They cannot qualify a mutant, even if every run failed that way.
    infra_failures = checks.pop("INFRA", 0)
    killed = bool(checks)
    classes = sorted({check_class(c) for c in checks})
    tests_failed = rep["tests_total"] - rep["tests_pass"]

    # The strongest evidence available, worst-case first: a bug that a
    # black-box check catches would also be caught on real silicon.
    if "black-box" in classes:
        grade = "black-box"
    elif "liveness" in classes:
        grade = "liveness"
    elif "white-box" in classes:
        grade = "white-box only"
    else:
        grade = "-"

    return {
        "bug": bug, "killed": killed, "build_failed": False,
        "infra_failures": infra_failures,
        "checks": checks, "classes": classes, "grade": grade,
        "tests_failed": tests_failed, "tests_total": rep["tests_total"],
        "runs": rep["runs"], "seconds": rep["seconds"],
    }


def qualify(tests, configs=None, jobs=8, bugs=None, verbose=True):
    t0 = time.time()
    configs = configs or run_litmus.DEFAULT_CONFIGS
    catalog = all_bugs()
    names = bugs or sorted(catalog)

    # The clean design must pass the very same regression first.  Without that
    # baseline a "kill" could just be an environment that fails on everything.
    if verbose:
        print("  baseline (clean RTL) ...", end=" ", flush=True)
    base = run_litmus.regress(tests, configs=configs, jobs=jobs, cov=False,
                              verbose=False)
    base_ok = base.get("pass", False)
    if verbose:
        print("PASS" if base_ok else "FAIL")
    if not base_ok:
        return {"baseline_pass": False, "baseline": base, "mutants": [],
                "pass": False}

    records = []
    for i, bug in enumerate(names, 1):
        if verbose:
            print(f"  [{i:>2}/{len(names)}] BUG_{bug:<20}", end=" ", flush=True)
        rec = summarise(bug, run_mutant(bug, tests, configs, jobs))
        rec["description"] = catalog[bug]
        rec["rtl_only"] = bug in RTL_ONLY
        records.append(rec)
        if verbose:
            outcome = ("INCOMPLETE" if rec["infra_failures"] else
                       "KILLED" if rec["killed"] else "SURVIVED")
            print(f"{outcome:<9} {rec.get('grade', '-')}")

    killed = [r for r in records if r["killed"]]
    broken = [r for r in records if r.get("build_failed")]
    infra_failures = sum(r["infra_failures"] for r in records)
    return {
        "build_failures": len(broken),
        "infra_failures": infra_failures,
        "baseline_pass": True,
        "tests": len(tests),
        "configs": len(configs),
        "runs_per_mutant": base["runs"],
        "mutants": records,
        "killed": len(killed),
        "total": len(records),
        "score": round(100.0 * len(killed) / len(records), 1) if records else 0.0,
        "seconds": round(time.time() - t0, 1),
        "pass": len(killed) == len(records) and not infra_failures,
    }


# ---------------------------------------------------------------------------
def print_report(rep):
    if not rep.get("baseline_pass"):
        print("  BASELINE FAILED - the clean design does not pass its own "
              "regression, so no kill below would mean anything.")
        run_litmus.print_report(rep["baseline"])
        return

    print(f"  {rep['tests']} tests x {rep['configs']} configs = "
          f"{rep['runs_per_mutant']} runs per mutant, "
          f"{rep['total']} mutants, {rep['seconds']}s\n")
    print(f"  {'mutant':<22} {'result':<9} {'caught by':<14} "
          f"{'tests':>7}  checks")
    print(f"  {'-'*22} {'-'*9} {'-'*14} {'-'*7}  {'-'*28}")

    for r in rep["mutants"]:
        chk = ", ".join(f"{k}({v})" for k, v in sorted(r["checks"].items()))
        tag = "BUG_" + r["bug"]
        outcome = "NOBUILD" if r.get("build_failed") else \
                  "INCOMPLETE" if r.get("infra_failures") else \
                  ("KILLED" if r["killed"] else "SURVIVED")
        print(f"  {tag:<22} {outcome:<9} "
              f"{r.get('grade', '-'):<14} "
              f"{r['tests_failed']:>3}/{r.get('tests_total', 0):<3}  "
              f"{chk[:60]}")

    broken = [r for r in rep["mutants"] if r.get("build_failed")]
    if broken:
        print(f"\n  {len(broken)} MUTANT(S) DID NOT COMPILE - these were never "
              f"qualified at all, and a build\n  failure must never be read as "
              f"a survival:")
        for r in broken:
            print(f"    BUG_{r['bug']}")
            print(f"      {r.get('build_log', '')}")

    if rep.get("infra_failures"):
        print(f"\n  {rep['infra_failures']} INFRASTRUCTURE-FAILED RUN(S) - "
              "qualification is incomplete, not DUT evidence:")
        for r in rep["mutants"]:
            if r.get("infra_failures"):
                print(f"    BUG_{r['bug']}: {r['infra_failures']} run(s); "
                      f"DUT kill evidence={'yes' if r['killed'] else 'no'}")

    survivors = [r for r in rep["mutants"]
                 if not r["killed"] and not r.get("build_failed")
                 and not r.get("infra_failures")]
    if survivors:
        print(f"\n  {len(survivors)} SURVIVOR(S) - each one is a hole in the "
              f"verification, not a property of the design:")
        for r in survivors:
            print(f"    BUG_{r['bug']}: {r['description']}")

    weak = [r for r in rep["mutants"]
            if r["killed"] and r.get("grade") == "white-box only"]
    if weak:
        print(f"\n  {len(weak)} mutant(s) caught ONLY by white-box checks "
              f"(cache-array probes). The architectural\n  checks missed them, "
              f"so on real silicon these would need the same internal probes:")
        for r in weak:
            print(f"    BUG_{r['bug']}")

    rtl_only = [r for r in rep["mutants"] if r.get("rtl_only")]
    if rtl_only:
        print(f"\n  {len(rtl_only)} mutant(s) have no Layer 0 counterpart "
              f"(the abstract model cannot express them):")
        for r in rtl_only:
            print(f"    BUG_{r['bug']} - {'killed' if r['killed'] else 'SURVIVED'}")

    print(f"\n  kill score {rep['killed']}/{rep['total']}  ({rep['score']}%)")
    print(f"  Layer 3 result : {'PASS' if rep['pass'] else 'FAIL'}")


# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="Coherex mutation qualification")
    ap.add_argument("-j", "--jobs", type=int, default=8)
    ap.add_argument("-c", "--configs", type=int, default=4,
                    help="how many stall configurations each mutant faces "
                         "(default 4, matching .github/workflows/mutation.yml "
                         "and the checked-in results/mutation.json - the "
                         "extra configurations in the full sweep buy nothing "
                         "here, see that workflow's comment; pass a higher "
                         "number, up to len(run_litmus.DEFAULT_CONFIGS), "
                         "for an exhaustive local run)")
    ap.add_argument("-r", "--random", type=int, default=0,
                    help="random tests to add to the mutant regression")
    ap.add_argument("--rseed", type=int, default=1)
    ap.add_argument("-b", "--bug", action="append", default=[],
                    help="only this mutant (repeatable)")
    ap.add_argument("--list", action="store_true", help="list the catalog")
    ap.add_argument("--json", default=None)
    args = ap.parse_args(argv)

    if args.list:
        for name, desc in sorted(all_bugs().items()):
            print(f"  BUG_{name:<20} {desc}")
        return 0

    tests = litmus.full_catalog()
    if args.random:
        rng = random.Random(args.rseed)
        tests += [litmus.random_test(rng, index=i) for i in range(args.random)]

    print("== Coherex Layer 3: mutation qualification ==")
    print(f"  backend {simrun.backend()}")
    rep = qualify(tests, configs=run_litmus.DEFAULT_CONFIGS[:max(1, args.configs)],
                  jobs=args.jobs, bugs=args.bug or None)
    print()
    print_report(rep)

    out = args.json or os.path.join(simrun.ROOT, "results", "mutation.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w") as fh:
        json.dump(rep, fh, indent=2)
    print(f"  wrote {out}")
    return 0 if rep.get("pass") else 1


if __name__ == "__main__":
    sys.exit(main())

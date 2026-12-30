#!/usr/bin/env python3
"""
Coherex Layer 2 - the litmus regression driver.

Every run of the DUT is judged four independent ways.  They are listed here in
the order they get harder to fool:

  INV     The Layer 1 checkers embedded in the testbench - VAL, SWMR, EXCL,
          DV1, DV2 and the bus protocol checker.  These are white-box: they
          watch cache state directly and fire the cycle a rule breaks.

  HANG    Every core reached its HALT and executed exactly as many memory ops
          as its program contains.  A protocol deadlock is a real coherence
          bug and produces no wrong value at all, so nothing else here would
          notice it.

  SC_OP   The architectural result is a member of the exhaustively enumerated
          set of Sequentially-Consistent outcomes.  Black-box: it needs only
          the final registers and memory, so a broken reference model cannot
          make it pass.

  SC_AX   The DUT's own commit trace, rebuilt as an execution graph, has no
          cycle in po u rf u co u fr.  See sc_oracle.py for why this is not
          redundant with SC_OP.

Each test is replayed across a sweep of (seed, maxd, skew) configurations.
maxd is the inter-op jitter: 0 runs the cores back-to-back and 15 spreads them
out.  skew staggers when each core starts at all, which matters more - see
DEFAULT_CONFIGS below.  The interesting transient windows (a cache in SM or MI
being snooped) only open at particular relative timings, so one config proves
nothing and the sweep is the point.  The report prints how many distinct
SC-legal outcomes the sweep actually produced, because a litmus test that only
ever yields one outcome is not being stressed no matter how green it looks.

One honest caveat, stated because it is easy to hide: the memory half of the
outcome comes from the testbench's FINALMEM dump, which is the golden model
maintained on core acks - not a direct read of the memory array.  That is
sound here because golden is derived purely from the DUT's own observed commit
order, and DV1/DV2 independently prove the physical caches and memory agree
with it.  The register half comes straight from the DUT's register files.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

import litmus
import sc_oracle
import simrun

#: (seed, maxd, skew) stall configurations.
#:
#: maxd is the inter-op stall and spans the whole range on purpose:
#: back-to-back cores race in the bus arbiter, spread-out cores race in the
#: snoop windows, and neither schedule finds the other's bugs.
#:
#: skew is the total start-stagger budget, and it matters more than maxd for
#: outcome diversity.  With skew=0 every core issues its first request in the
#: same cycle; the round-robin arbiter then locks them into strict alternation
#: and the run reproduces one interleaving however the stalls are seeded.  The
#: testbench spends the budget as a seeded permutation of release ranks, so a
#: large skew is what lets one core retire its whole program before another
#: starts - the outcomes at the ends of the SC-legal range.  A couple of
#: skew=0 configs stay in the sweep on purpose: simultaneous first requests
#: are themselves the arbitration corner worth hitting.
#:
#: The list is sized empirically, not by taste.  Six configs left MP, SB, LB
#: and 2+2W at two of their three legal outcomes; twelve reaches all three.
DEFAULT_CONFIGS = [
    (44257, 0, 0),
    (4660, 1, 6),
    (48879, 3, 14),
    (61453, 7, 24),
    (23130, 11, 40),
    (40503, 15, 0),
    (13579, 2, 32),
    (57005, 5, 48),
    (31415, 9, 64),
    (27182, 13, 20),
    (1618, 4, 56),
    (8675, 6, 36),
    # Coverage-directed.  The MI-snooped-by-GETM window (rule R2's second half)
    # needs core 0's dirty eviction to be decided in the one cycle between a
    # contender's GETM being granted and its snoop phase; the arbiter is fair,
    # so a GETM that is already waiting gets served BEFORE the eviction starts
    # and the window never opens.  A 60-seed sweep of the directed EVICTRACE
    # test hit it exactly once, here.  This config is pinned so the bin stays
    # covered; if a change to the cache or the arbiter moves the window, the
    # coverage report will call the bin out again rather than go quietly green.
    (2369, 5, 64),
]

TIMEOUT_CYCLES = 20000


# ---------------------------------------------------------------------------
# One simulation
# ---------------------------------------------------------------------------
def _prog_dir(test, root=None):
    safe = test.name.replace("/", "_")
    return os.path.join(root or os.path.join(simrun.ROOT, "sim", "work"), safe)


def simulate(test, image, seed, maxd, skew, progs, cov=True,
             timeout=TIMEOUT_CYCLES):
    """Run one (test, seed, maxd, skew) point.  Returns the parsed result."""
    pa = [f"+prog{i}={simrun.simpath(p)}" for i, p in enumerate(progs)]
    pa += [f"+seed={seed}", f"+maxd={maxd}", f"+skew={skew}",
           f"+timeout={timeout}"]
    if cov:
        pa.append("+cov")
    rc, out = simrun.run(image, pa)
    res = simrun.parse(out)
    res["rc"] = rc
    res["raw"] = out
    return res


# ---------------------------------------------------------------------------
# Judging one result
# ---------------------------------------------------------------------------
def judge(test, res, oracle):
    """Return (fails, outcome).

    fails is a list of (check, detail).  outcome is the DUT's projected
    architectural result, or None if it could not be projected.
    """
    fails = []

    # An infra failure (a dead WSL shell, a hung simulator) never reached the
    # DUT, so nothing about the checkers, HANG, or SC_OP below means anything
    # for this run - report it as its own thing and stop, rather than let it
    # also print a confusing "no OPS line" / "outcome incomplete" underneath.
    if "infra_error" in res:
        return [("INFRA", res["infra_error"])], None

    # ---- INV : the testbench's own checkers -------------------------------
    if res["rc"] != 0:
        fails.append(("INV", f"simulator exited {res['rc']}"))
    for ln in res["errlines"]:
        parts = ln.split()
        tag = parts[1] if len(parts) > 1 else "?"
        fails.append((f"INV:{tag}", ln))
    if res["status"] != "PASS" and not res["errlines"]:
        fails.append(("INV", f"STATUS {res['status']}, ERRORS {res['errors']}"))

    # ---- HANG : every core retired its whole program ----------------------
    want = [sum(1 for op in th if op.kind in ("LD", "ST")) for th in test.threads]
    want += [0] * (4 - len(want))
    got = res["ops"]
    if got is None:
        fails.append(("HANG", "no OPS line - the run produced no result block"))
    elif list(got) != want:
        fails.append(("HANG", f"ops retired {list(got)}, expected {want}"))

    # ---- SC_OP : membership in the exhaustive SC outcome set --------------
    outcome = None
    outs, tregs, addrs = oracle
    if outs is not None:
        try:
            outcome = sc_oracle.observed_outcome(res["regs"], res["mem"], tregs, addrs)
        except sc_oracle.IncompleteResult as e:
            fails.append(("SC_OP:INCOMPLETE", str(e)))
        else:
            if outcome not in outs:
                fails.append(("SC_OP",
                              "outcome not reachable under SC: "
                              + sc_oracle.fmt_outcome(outcome, tregs, addrs)))

    # ---- SC_AX : acyclicity of the observed execution graph ---------------
    # An acyclic graph of a missing or different program is no evidence
    # about this run. Match every memory commit to its per-core program
    # before checking the observed values. Loads may legally return
    # different results, but stores have fixed tags in the litmus program.
    expected = {
        t: [(op.kind, op.addr, op.val if op.kind == "ST" else None)
            for op in th if op.kind in ("LD", "ST")]
        for t, th in enumerate(test.threads)
    }
    actual = defaultdict(list)
    for _, core, kind, addr, val in res["trace"]:
        actual[core].append((kind, addr, val if kind == "ST" else None))
    mismatched = [
        core for core in sorted(set(expected) | set(actual))
        if actual.get(core, []) != expected.get(core, [])
    ]
    for core in mismatched:
        fails.append(("SC_AX:TRACE",
                      f"core{core} commits {actual.get(core, [])}, "
                      f"expected {expected.get(core, [])}"))
    if not mismatched:
        evs = sc_oracle.build_events(res["trace"])
        ok, errs, _ = sc_oracle.sc_axiom_check(evs)
        if not ok:
            for e in errs:
                fails.append((f"SC_AX:{e.split()[0]}", e))

    return fails, outcome


def _oracle_for(test, max_states):
    """Enumerate the SC outcome set once per test.  None if it explodes."""
    try:
        outs, tregs, addrs, _ = sc_oracle.sc_outcomes(test, max_states=max_states)
        return outs, tregs, addrs
    except RuntimeError:
        return None, sc_oracle.thread_regs(test), test.addrs


# ---------------------------------------------------------------------------
# Regression
# ---------------------------------------------------------------------------
def regress(tests, image=None, configs=DEFAULT_CONFIGS, defines=(), jobs=8,
            cov=True, max_states=4_000_000, verbose=True, name="coherex"):
    """Run every test across every config.  Returns a report dict.

    Importable rather than CLI-only because mutate.py reruns exactly this with
    a bug `+define+`d in, and the whole point of mutation qualification is that
    the mutant faces the identical regression.
    """
    t0 = time.time()

    if image is None:
        image, log = simrun.build(defines=defines, name=name, quiet=not verbose)
        if image is None:
            return {"built": False, "build_log": log, "tests": {},
                    "pass": False, "runs": 0}

    # Program images depend only on the test, so they are written once and
    # shared by every config.
    progs = {}
    for t in tests:
        progs[t.name] = litmus.write_programs(t, _prog_dir(t))

    jobs_list = [(t, s, d, k) for t in tests for (s, d, k) in configs]

    def work(job):
        t, s, d, k = job
        try:
            res = simulate(t, image, s, d, k, progs[t.name], cov=cov)
        except (subprocess.TimeoutExpired, RuntimeError) as e:
            # simrun._sh() raises these when a pooled WSL shell hangs or dies
            # outright. Previously this propagated out of ex.map() uncaught,
            # which crashed the whole sweep and discarded every result already
            # collected - one hung shell in a 172-run mutation campaign lost
            # the campaign, not just the one run. Recording it as an ordinary
            # (if maximally uninformative) result instead means an infra
            # failure shows up as an INFRA entry in the report, distinct from
            # a DUT failure, rather than taking the process down.
            res = {"trace": [], "regs": {}, "mem": {}, "cov": [], "errors": None,
                  "status": None, "cycles": None, "txns": None, "checks": None,
                  "ops": None, "errlines": [], "rc": -1,
                  "infra_error": f"{type(e).__name__}: {e}"}
        return job, res

    results = []
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
        for job, res in ex.map(work, jobs_list):
            results.append((job, res))

    oracles = {t.name: _oracle_for(t, max_states) for t in tests}

    per_test = {}
    for t in tests:
        outs = oracles[t.name][0]
        per_test[t.name] = {
            "runs": 0, "fails": [], "outcomes": set(),
            "sc_legal": (len(outs) if outs is not None else None),
            "note": t.note, "program": repr(t),
        }

    check_counts = Counter()
    covacc = defaultdict(int)
    total_cycles = total_txns = 0

    for (t, s, d, k), res in results:
        rec = per_test[t.name]
        rec["runs"] += 1
        total_cycles += res["cycles"] or 0
        total_txns += res["txns"] or 0
        for entry in res["cov"]:
            covacc[(entry[0],) + tuple(entry[1:-1])] += entry[-1]

        fails, outcome = judge(t, res, oracles[t.name])
        if outcome is not None:
            rec["outcomes"].add(outcome)
        for check, detail in fails:
            check_counts[check] += 1
            rec["fails"].append({"seed": s, "maxd": d, "skew": k,
                                 "check": check, "detail": detail})

    npass = sum(1 for r in per_test.values() if not r["fails"])
    report = {
        "built": True,
        "image": image,
        "defines": list(defines),
        "configs": [list(c) for c in configs],
        "runs": len(results),
        "tests": {k: {**v, "outcomes": len(v["outcomes"])}
                  for k, v in per_test.items()},
        "tests_pass": npass,
        "tests_total": len(tests),
        "checks_failed": dict(check_counts),
        "coverage": {" ".join(map(str, k)): v for k, v in sorted(covacc.items())},
        "cycles": total_cycles,
        "txns": total_txns,
        "seconds": round(time.time() - t0, 1),
        "pass": npass == len(tests) and len(tests) > 0,
    }
    return report


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def print_report(rep, show_all=False):
    if not rep.get("built"):
        print("BUILD FAILED")
        print(rep.get("build_log", ""))
        return

    print(f"  backend {simrun.backend()}   {rep['runs']} runs "
          f"({rep['tests_total']} tests x {len(rep['configs'])} configs)   "
          f"{rep['seconds']}s")
    if rep["defines"]:
        print(f"  defines {' '.join(rep['defines'])}")
    print()
    print(f"  {'test':<16} {'runs':>4} {'seen/SC':>9}  {'result':<6}  note")
    print(f"  {'-'*16} {'-'*4} {'-'*9}  {'-'*6}  {'-'*30}")

    for name, rec in rep["tests"].items():
        legal = rec["sc_legal"]
        span = f"{rec['outcomes']}/{legal}" if legal is not None else f"{rec['outcomes']}/-"
        ok = not rec["fails"]
        if ok and not show_all:
            head = ""
        else:
            head = rec["fails"][0]["check"] if rec["fails"] else ""
        print(f"  {name:<16} {rec['runs']:>4} {span:>9}  "
              f"{'PASS' if ok else 'FAIL':<6}  {head}")

    fails = [(n, f) for n, r in rep["tests"].items() for f in r["fails"]]
    if fails:
        print(f"\n  {len(fails)} failing run(s):")
        for name, f in fails[:40]:
            print(f"    {name:<16} seed={f['seed']:<6} maxd={f['maxd']:<3} "
                  f"skew={f['skew']:<3} {f['check']}")
            print(f"      {f['detail']}")
        if len(fails) > 40:
            print(f"    ... and {len(fails) - 40} more")
        print("\n  failures by check: " +
              ", ".join(f"{k}={v}" for k, v in sorted(rep["checks_failed"].items())))

    # A test whose sweep only ever produced one outcome is not being raced.
    flat = [n for n, r in rep["tests"].items()
            if r["sc_legal"] and r["sc_legal"] > 1 and r["outcomes"] == 1]
    if flat:
        print(f"\n  note: {len(flat)} test(s) produced a single outcome across the "
              f"whole sweep\n        (" + ", ".join(flat[:8]) +
              (", ..." if len(flat) > 8 else "") + ")")

    print(f"\n  {rep['tests_pass']}/{rep['tests_total']} tests pass   "
          f"{rep['cycles']} cycles   {rep['txns']} bus transactions")
    print(f"  Layer 2 result : {'PASS' if rep['pass'] else 'FAIL'}")


# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="Coherex litmus regression")
    ap.add_argument("-r", "--random", type=int, default=0,
                    help="number of random tests to add")
    ap.add_argument("--rseed", type=int, default=1,
                    help="seed for the random test generator")
    ap.add_argument("-k", "--filter", default=None,
                    help="only run tests whose name contains this")
    ap.add_argument("-j", "--jobs", type=int, default=8)
    ap.add_argument("-c", "--configs", type=int, default=len(DEFAULT_CONFIGS),
                    help="how many of the stall configurations to sweep")
    ap.add_argument("-D", "--define", action="append", default=[],
                    help="extra +define+ for the build (repeatable)")
    ap.add_argument("--json", default=None,
                    help="write the report here (default results/litmus.json)")
    ap.add_argument("--all", action="store_true", help="verbose per-test lines")
    args = ap.parse_args(argv)

    tests = litmus.full_catalog()
    if args.random:
        rng = random.Random(args.rseed)
        tests += [litmus.random_test(rng, index=i) for i in range(args.random)]
    if args.filter:
        tests = [t for t in tests if args.filter in t.name]
    if not tests:
        print("no tests matched")
        return 2

    print("== Coherex Layer 2: litmus regression ==")
    rep = regress(tests, configs=DEFAULT_CONFIGS[:max(1, args.configs)],
                  defines=tuple(args.define), jobs=args.jobs)
    print_report(rep, show_all=args.all)

    out = args.json or os.path.join(simrun.ROOT, "results", "litmus.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w") as fh:
        json.dump(rep, fh, indent=2)
    print(f"  wrote {out}")
    return 0 if rep["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())

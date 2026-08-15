#!/usr/bin/env python3
"""
Coherex Layer 0 - exhaustive explicit-state model checking of the MESI protocol.

This is the step a real coherence team does BEFORE writing RTL: take the
protocol state table, enumerate every reachable global state of an N-cache
system, and prove the coherence invariants hold in all of them.  (Industry does
this in Murphi / TLA+ / Coherence Verification tools; this is the same
algorithm, small enough to read in one sitting.)

What is proven
--------------
SWMR  Single-Writer / Multiple-Reader:
      at most one cache may own the line for writing, and while one does, no
      other cache may hold a readable copy.
EXCL  Exclusive-state integrity: if a cache is in E, no other cache holds a copy.
DV1   Data value (caches): every cache holding valid data holds the value of
      the most recent write.
DV2   Data value (memory): if no cache is in {M, MI}, memory holds the value of
      the most recent write.
NODL  No deadlock: every reachable state has at least one enabled transition.

What is NOT proven
-------------------
Progress/fairness (would a pending request ever actually win arbitration) is
out of scope: the bus is atomic here, one transaction per step with no
arbitration or contention modelled, so a state with a pending request always
has that transaction enabled next step, by construction. That makes any
"is every pending request servable" check trivially true regardless of the
RTL's real arbiter, so it is not worth writing one - the earlier version of
this file did, and it was a tautology (`pend[i] != NONE and not (pend[i] !=
NONE)`) that could never fire. `BUG_ARB_FIXED_PRIO` in Layer 3 is the actual
check for starvation, at the RTL/bus level this atomic abstraction cannot
represent.

Because the bus is atomic, one bus transaction is modelled as one atomic step.
The abstraction is single-address: coherence is a per-address property, and the
RTL keeps per-line state, so a one-address model is sound for these invariants.

Usage
-----
    python3 mesi_model_check.py                 # check the golden protocol
    python3 mesi_model_check.py --caches 2 3 4  # sweep cache counts
    python3 mesi_model_check.py --bugs          # also prove each catalog bug is caught
    python3 mesi_model_check.py --json out.json # machine-readable results
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import deque

import mesi_spec as P
from mesi_spec import (I, S, E, M, IS, IM, SM, MI,
                       NONE, GETS, GETM, UPG, PUTM,
                       STATE_NAME, CMD_NAME, STABLE)

#: Value domain for stored data.  Two distinct values are enough to expose any
#: stale-data defect while keeping the state space small; NODATA marks a line
#: whose contents are architecturally meaningless (I / IS / IM).
NODATA = -1
VALS = (0, 1)


# ---------------------------------------------------------------------------
# Global state:  (cs, cd, pend, mem, latest)
#   cs[i]   cache i coherence state
#   cd[i]   data held by cache i, or NODATA
#   pend[i] cache i outstanding bus command, or NONE
#   mem     value in main memory
#   latest  value written by the most recent globally-ordered store
# ---------------------------------------------------------------------------

def initial_state(n):
    return ((I,) * n, (NODATA,) * n, (NONE,) * n, 0, 0)


def _repl(t, i, v):
    lst = list(t)
    lst[i] = v
    return tuple(lst)


# ---------------------------------------------------------------------------
# Invariants
# ---------------------------------------------------------------------------
def check_invariants(st):
    """Return a list of violated invariant names (empty tuple if all hold)."""
    cs, cd, pend, mem, latest = st
    n = len(cs)
    bad = []

    writers = [i for i in range(n) if cs[i] in P.WRITER]
    readers = [i for i in range(n) if cs[i] in P.RETAINS_COPY]

    # SWMR --------------------------------------------------------------
    if len(writers) > 1:
        bad.append("SWMR")
    elif len(writers) == 1:
        w = writers[0]
        # While a writer owns the line no other cache may hold a readable copy.
        if any(j != w and cs[j] in P.RETAINS_COPY for j in range(n)):
            bad.append("SWMR")

    # EXCL --------------------------------------------------------------
    for i in range(n):
        if cs[i] == E:
            if any(j != i and cs[j] in (S, E, M, SM, MI) for j in range(n)):
                bad.append("EXCL")
                break

    # DV1 ---------------------------------------------------------------
    for i in range(n):
        if cs[i] in P.HAS_DATA and cd[i] != latest:
            bad.append("DV1")
            break

    # DV2 ---------------------------------------------------------------
    if not writers and mem != latest:
        bad.append("DV2")

    # A cache must never hold data in a no-data state, or vice versa.
    for i in range(n):
        if (cs[i] in P.HAS_DATA) != (cd[i] != NODATA):
            bad.append("DATA_PRESENCE")
            break

    return tuple(dict.fromkeys(bad))   # de-dup, preserve order


# ---------------------------------------------------------------------------
# Transition relation
# ---------------------------------------------------------------------------
def successors(st):
    """Yield (label, next_state) for every enabled transition."""
    cs, cd, pend, mem, latest = st
    n = len(cs)

    # ---- Core-initiated actions (only from stable states) --------------
    for i in range(n):
        if pend[i] != NONE or cs[i] not in STABLE:
            continue

        # LOAD: only a miss changes state; hits are covered by invariant DV1.
        r = P.core_load(cs[i])
        if r and r[1] != NONE:
            yield (f"C{i}.LOAD(miss)",
                   (_repl(cs, i, r[0]), cd, _repl(pend, i, r[1]), mem, latest))

        # STORE
        r = P.core_store(cs[i])
        if r:
            ns, cmd = r
            if cmd != NONE:
                yield (f"C{i}.STORE(miss)",
                       (_repl(cs, i, ns), cd, _repl(pend, i, cmd), mem, latest))
            else:
                # Silent E->M, or an M hit: the store commits immediately.
                for v in VALS:
                    yield (f"C{i}.STORE({v})",
                           (_repl(cs, i, ns), _repl(cd, i, v), pend, mem, v))

        # EVICT (models a conflict miss stealing the frame)
        r = P.core_evict(cs[i])
        if r and cs[i] != I:
            ns, cmd = r
            ncd = cd if ns in P.HAS_DATA else _repl(cd, i, NODATA)
            yield (f"C{i}.EVICT",
                   (_repl(cs, i, ns), ncd, _repl(pend, i, cmd), mem, latest))

    # ---- Bus transactions (atomic) -------------------------------------
    for i in range(n):
        if pend[i] == NONE:
            continue
        yield from _bus_txn(st, i)


def _bus_txn(st, req):
    """Apply cache `req`'s outstanding bus transaction atomically."""
    cs, cd, pend, mem, latest = st
    n = len(cs)
    cmd = pend[req]

    ncs, ncd, npend = list(cs), list(cd), list(pend)
    nmem, nlatest = mem, latest

    if cmd == PUTM:
        nmem = cd[req]
        ncs[req], ncd[req], npend[req] = I, NODATA, NONE
        yield (f"BUS.PUTM(C{req})", (tuple(ncs), tuple(ncd), tuple(npend), nmem, nlatest))
        return

    # Snoop phase -------------------------------------------------------
    shared = False
    supplied = None
    for j in range(n):
        if j == req:
            continue
        ns, sup, sh, cancel, repend = P.snoop(cs[j], cmd)
        shared |= sh
        if sup:
            supplied = cd[j]
        ncs[j] = ns
        if ns not in P.HAS_DATA:
            ncd[j] = NODATA
        if cancel:
            npend[j] = NONE
        elif repend is not None:
            # Rule R1: an invalidated SM must reissue its UPG as a GETM.
            npend[j] = repend

    # Data phase --------------------------------------------------------
    # Rule R3: a dirty supplier writes back to memory during a GETS, so
    # "no cache in {M,MI}" always implies memory is current.
    if cmd == GETS and supplied is not None:
        nmem = supplied

    line = P.select_line(supplied, mem)

    # Requester completion ----------------------------------------------
    fin = P.complete(cs[req], cmd, shared)
    ncs[req], npend[req] = fin, NONE

    if cmd == GETS:
        ncd[req] = line
        yield (f"BUS.GETS(C{req},shared={int(shared)})",
               (tuple(ncs), tuple(ncd), tuple(npend), nmem, nlatest))
    else:
        # GETM / UPG: the line is fetched (GETM) or already held (UPG) and the
        # pending store commits, becoming the new globally-latest value.
        for v in VALS:
            c2 = list(ncd)
            c2[req] = v
            yield (f"BUS.{CMD_NAME[cmd]}(C{req})->{v}",
                   (tuple(ncs), tuple(c2), tuple(npend), nmem, v))


# ---------------------------------------------------------------------------
# Breadth-first exhaustive exploration with counterexample reconstruction
# ---------------------------------------------------------------------------
def model_check(n, max_states=4_000_000):
    init = initial_state(n)
    parent = {init: None}
    q = deque([init])
    explored = 0
    violations = []          # (invariant, trace)

    while q:
        st = q.popleft()
        explored += 1
        if explored > max_states:
            raise RuntimeError(f"state explosion past {max_states} states")

        bad = check_invariants(st)
        if bad:
            violations.append((bad, _trace(parent, st)))
            if len(violations) >= 3:
                break
            continue                      # do not expand a broken state

        succs = list(successors(st))

        # NODL: every reachable state must have an enabled transition.
        if not succs:
            violations.append((("NODL",), _trace(parent, st)))
            break

        for label, nxt in succs:
            if nxt not in parent:
                parent[nxt] = (st, label)
                q.append(nxt)

    return {
        "caches": n,
        "states_reachable": len(parent),
        "states_explored": explored,
        "violations": violations,
        "ok": not violations,
    }


def _trace(parent, st):
    """Reconstruct the shortest path from the initial state to `st`."""
    path = []
    cur = st
    while parent[cur] is not None:
        prev, label = parent[cur]
        path.append((label, cur))
        cur = prev
    path.reverse()
    return [(label, fmt(s)) for label, s in path]


def fmt(st):
    cs, cd, pend, mem, latest = st
    parts = []
    for i in range(len(cs)):
        d = "-" if cd[i] == NODATA else str(cd[i])
        p = "" if pend[i] == NONE else f"/{CMD_NAME[pend[i]]}"
        parts.append(f"C{i}:{STATE_NAME[cs[i]]}({d}){p}")
    return f"[{' '.join(parts)}] mem={mem} latest={latest}"


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------
def run_golden(cache_counts, verbose=True):
    results = []
    for n in cache_counts:
        r = model_check(n)
        results.append(r)
        if verbose:
            status = "PASS" if r["ok"] else "FAIL"
            print(f"  [{status}] N={n}: {r['states_reachable']:>9,} reachable states")
            for inv, trace in r["violations"]:
                print(f"         violated: {','.join(inv)}")
                for label, s in trace[-6:]:
                    print(f"           {label:<28} {s}")
    return results


def run_bugs(n, verbose=True):
    """Prove the Layer 0 invariants reject every catalog bug."""
    rows = []
    for bug, desc in P.BUGS.items():
        restore = P.apply_bug(bug)
        try:
            r = model_check(n, max_states=400_000)
            caught = not r["ok"]
            invs = sorted({i for v, _ in r["violations"] for i in v})
            cex = r["violations"][0][1] if r["violations"] else []
        except RuntimeError as exc:
            caught, invs, cex = False, [f"state-explosion: {exc}"], []
        finally:
            restore()
        rows.append({"bug": bug, "desc": desc, "caught": caught,
                     "invariants": invs, "cex_len": len(cex),
                     "cex": [f"{l:<28} {s}" for l, s in cex[-8:]]})
        if verbose:
            mark = "KILL" if caught else "LIVE"
            print(f"  [{mark}] {bug:<20} {','.join(invs) if invs else '(undetected)'}")
    return rows


def main(argv=None):
    ap = argparse.ArgumentParser(description="Coherex Layer 0 protocol model checker")
    ap.add_argument("--caches", type=int, nargs="+", default=[2, 3],
                    help="cache counts to check (default: 2 3)")
    ap.add_argument("--bugs", action="store_true",
                    help="also inject each catalog bug and prove it is caught")
    ap.add_argument("--bug-caches", type=int, default=2,
                    help="cache count used for the bug sweep (default: 2)")
    ap.add_argument("--json", metavar="FILE", help="write machine-readable results")
    args = ap.parse_args(argv)

    print("=" * 72)
    print("Coherex Layer 0 : exhaustive MESI protocol model check")
    print("=" * 72)
    print("Golden protocol")
    golden = run_golden(args.caches)

    bugs = []
    if args.bugs:
        print(f"\nBug catalog (N={args.bug_caches}) - each must be KILLed by an invariant")
        bugs = run_bugs(args.bug_caches)

    ok = all(r["ok"] for r in golden) and all(b["caught"] for b in bugs)
    print("\n" + "-" * 72)
    if bugs:
        killed = sum(1 for b in bugs if b["caught"])
        print(f"Bug kill score : {killed}/{len(bugs)}")
    print(f"Layer 0 result : {'PASS' if ok else 'FAIL'}")

    if args.json:
        payload = {
            "golden": [{k: v for k, v in r.items() if k != "violations"} |
                       {"violations": [{"invariants": list(inv), "trace": tr}
                                       for inv, tr in r["violations"]]}
                       for r in golden],
            "bugs": bugs,
            "pass": ok,
        }
        with open(args.json, "w") as fh:
            json.dump(payload, fh, indent=2)
        print(f"wrote {args.json}")

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

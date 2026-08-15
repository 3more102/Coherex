#!/usr/bin/env python3
"""
Coherex Layer 2 - the Sequential Consistency oracle.

The cluster has in-order blocking cores and an atomic coherence bus, so its
architectural contract is Sequential Consistency: every result it produces must
be explainable by SOME interleaving of the threads' memory operations.  This
module decides that question two independent ways, because the two fail on
different bugs.

  1. OPERATIONAL (sc_outcomes)
     Exhaustively enumerate every interleaving of the program and collect the
     exact set of reachable final states (registers + memory).  The DUT's final
     state must be a member.  This is the strongest check available and needs
     nothing from the DUT but its architectural result, so it cannot be fooled
     by a broken reference model.  It is also the only check that can say a
     result is *impossible* rather than merely *odd* -- which is what a litmus
     test is for.

  2. AXIOMATIC (sc_axiom_check)
     Rebuild the execution graph from the DUT's own commit trace -- program
     order (po), reads-from (rf), coherence order (co) and from-read (fr) --
     and test acyclicity of po union rf union co union fr.  This is herd7's SC
     axiom.  It is not redundant with check 1: a stale load can easily produce
     a final state that some *other* interleaving also produces, and the
     operational check would let it pass.  The graph will not, because the
     stale load lands before its own writer in the commit order, and that shows
     up as a cycle.

     Concretely: co comes from commit-cycle order, so co and po both agree with
     the DUT's real total order by construction.  rf and fr do not -- they come
     from the *values* observed.  A cycle is therefore always a statement about
     data, never about scheduling.

Reads-from is recovered from loaded values, which works because litmus.py gives
every store a globally unique non-zero tag (0 == read the initial state).
"""

from __future__ import annotations

import sys
from collections import defaultdict


# ===========================================================================
# 1. Operational oracle - exhaustive interleaving enumeration
# ===========================================================================
def thread_regs(test):
    """Per thread, the register indices its loads write, in ascending order."""
    out = []
    for th in test.threads:
        rs = set()
        for op in th:
            if op.kind == "LD":
                rs.add(op.reg)
        out.append(tuple(sorted(rs)))
    return out


def sc_outcomes(test, max_states=4_000_000):
    """Return (outcomes, tregs, addrs, nstates).

    An outcome is (regs, mem):
      regs[t][i] is the final value of register tregs[t][i] on thread t
      mem[i]     is the final value of test.addrs[i]

    Both components are exactly what the RTL run reports, so membership is a
    direct comparison.  Registers are compared by *final* value rather than by
    the sequence of loads, because that is all a register file can tell you --
    a thread that loads the same register twice legitimately loses the first
    value in the DUT, and the model must lose it too.
    """
    addrs = test.addrs
    aidx = {a: i for i, a in enumerate(addrs)}
    threads = test.threads
    nt = len(threads)
    tregs = thread_regs(test)
    rpos = [{r: i for i, r in enumerate(tr)} for tr in tregs]
    lens = [len(th) for th in threads]

    memo = {}
    seen = [0]

    def rec(pcs, mem, regs):
        key = (pcs, mem, regs)
        hit = memo.get(key)
        if hit is not None:
            return hit

        seen[0] += 1
        if seen[0] > max_states:
            raise RuntimeError(
                f"SC oracle state explosion on {test.name} (> {max_states} states)")

        out = set()
        runnable = False

        for t in range(nt):
            pc = pcs[t]
            if pc >= lens[t]:
                continue
            runnable = True
            op = threads[t][pc]
            npcs = pcs[:t] + (pc + 1,) + pcs[t + 1:]

            if op.kind == "LD":
                v = mem[aidx[op.addr]]
                i = rpos[t][op.reg]
                nreg = regs[t][:i] + (v,) + regs[t][i + 1:]
                out |= rec(npcs, mem, regs[:t] + (nreg,) + regs[t + 1:])
            elif op.kind == "ST":
                i = aidx[op.addr]
                out |= rec(npcs, mem[:i] + (op.val,) + mem[i + 1:], regs)
            else:                                   # FENCE: a no-op under SC
                out |= rec(npcs, mem, regs)

        if not runnable:
            out.add((regs, mem))

        memo[key] = out
        return out

    init_pcs = tuple(0 for _ in range(nt))
    init_mem = tuple(0 for _ in addrs)
    init_regs = tuple(tuple(0 for _ in tr) for tr in tregs)

    return rec(init_pcs, init_mem, init_regs), tregs, addrs, seen[0]


def fmt_outcome(oc, tregs, addrs):
    regs, mem = oc
    parts = [f"{t}:r{r}={regs[t][i]}"
             for t, tr in enumerate(tregs) for i, r in enumerate(tr)]
    parts += [f"[0x{a:03x}]={mem[i]}" for i, a in enumerate(addrs)]
    return " ".join(parts)


class IncompleteResult(ValueError):
    """A RESULT or FINALMEM line the oracle needs was never dumped."""


def observed_outcome(dut_regs, dut_mem, tregs, addrs):
    """Project a DUT result onto the oracle's outcome shape.

    dut_regs: {(core, reg): value}   from RESULT lines
    dut_mem:  {addr: value}          from FINALMEM lines

    Raises IncompleteResult rather than defaulting a missing entry to 0: 0 is
    the architecturally common initial value, so a silently-defaulted missing
    dump would often land back inside the legal SC outcome set and pass a run
    that never actually produced a complete result. HANG already catches the
    case where nothing was dumped at all (no OPS line); this catches the
    narrower case where the op count is right but one specific register or
    address never got printed.
    """
    missing = [(t, r) for t, tr in enumerate(tregs) for r in tr
              if (t, r) not in dut_regs]
    missing += [a for a in addrs if a not in dut_mem]
    if missing:
        raise IncompleteResult(f"DUT never reported {missing!r}")

    regs = tuple(tuple(dut_regs[(t, r)] for r in tr)
                for t, tr in enumerate(tregs))
    mem = tuple(dut_mem[a] for a in addrs)
    return (regs, mem)


# ===========================================================================
# 2. Axiomatic oracle - execution graph acyclicity
# ===========================================================================
class Ev:
    __slots__ = ("eid", "core", "po", "kind", "addr", "val", "cycle")

    def __init__(self, eid, core, po, kind, addr, val, cycle):
        self.eid, self.core, self.po = eid, core, po
        self.kind, self.addr, self.val, self.cycle = kind, addr, val, cycle

    def __repr__(self):
        return (f"e{self.eid}(c{self.core}.{self.po} {self.kind} "
                f"0x{self.addr:03x}={self.val} @{self.cycle})")


def build_events(trace):
    """trace: iterable of (cycle, core, kind, addr, val), in commit order."""
    evs, nxt = [], defaultdict(int)
    for cyc, core, kind, addr, val in trace:
        evs.append(Ev(len(evs), core, nxt[core], kind, addr, val, cyc))
        nxt[core] += 1
    return evs


def sc_axiom_check(evs):
    """Return (ok, errors, cycle_text).

    ok is False if the graph has a cycle or reads-from could not be recovered.
    """
    errs = []
    stores = [e for e in evs if e.kind == "ST"]
    loads = [e for e in evs if e.kind == "LD"]

    by_val = defaultdict(list)
    for s in stores:
        by_val[(s.addr, s.val)].append(s)

    edges = defaultdict(set)
    label = {}

    def add(a, b, rel):
        if a == b:
            return
        edges[a].add(b)
        label.setdefault((a, b), rel)

    # ---- po : per core, the commit order IS the program order ------------
    percore = defaultdict(list)
    for e in evs:
        percore[e.core].append(e)
    for lst in percore.values():
        for a, b in zip(lst, lst[1:]):
            add(a.eid, b.eid, "po")

    # ---- co : per address, ordered by commit cycle ------------------------
    # Two stores to one address cannot commit in the same cycle: the second
    # writer needs ownership, and ownership only moves through a bus
    # transaction that downgrades the first writer a cycle earlier.  A tie
    # therefore means the bus let two owners write at once, which is a defect
    # in its own right, so it is reported rather than silently broken.
    coaddr = defaultdict(list)
    for s in stores:
        coaddr[s.addr].append(s)
    co_index = {}
    for a, lst in coaddr.items():
        lst.sort(key=lambda e: (e.cycle, e.core))
        for i, e in enumerate(lst):
            co_index[e.eid] = i
        for x, y in zip(lst, lst[1:]):
            if x.cycle == y.cycle:
                errs.append(f"CO   two stores to 0x{a:03x} committed together "
                            f"in cycle {x.cycle} (core{x.core}, core{y.core})")
            add(x.eid, y.eid, "co")

    # ---- rf / fr : recovered from the values actually loaded -------------
    for r in loads:
        if r.val == 0:
            src = None                      # read the initial state
        else:
            cands = by_val.get((r.addr, r.val), [])
            if not cands:
                errs.append(f"RF   core{r.core} loaded 0x{r.val:x} from "
                            f"0x{r.addr:03x}, a value no store ever wrote")
                continue
            if len(cands) > 1:
                errs.append(f"RF   value {r.val} at 0x{r.addr:03x} is not "
                            f"unique - reads-from is unrecoverable")
                continue
            src = cands[0]
            add(src.eid, r.eid, "rf")

        # fr goes to the co-successor of the source; co chains the rest.
        lst = coaddr.get(r.addr, [])
        pos = 0 if src is None else co_index[src.eid] + 1
        if pos < len(lst):
            add(r.eid, lst[pos].eid, "fr")

    # ---- acyclicity -------------------------------------------------------
    color, stack, found = {}, [], []

    def dfs(u):
        color[u] = 1
        stack.append(u)
        for v in sorted(edges[u]):
            cv = color.get(v, 0)
            if cv == 0:
                if dfs(v):
                    return True
            elif cv == 1:
                found.extend(stack[stack.index(v):] + [v])
                return True
        color[u] = 2
        stack.pop()
        return False

    sys.setrecursionlimit(max(10000, len(evs) * 8))
    for e in evs:
        if color.get(e.eid, 0) == 0 and dfs(e.eid):
            break

    cyc_text = ""
    if found:
        emap = {e.eid: e for e in evs}
        legs = [f"{emap[a]} -{label[(a, b)]}-> " for a, b in zip(found, found[1:])]
        cyc_text = "".join(legs) + str(emap[found[-1]])
        errs.append("SC   po u rf u co u fr is cyclic: " + cyc_text)

    return (not errs), errs, cyc_text


# ===========================================================================
def self_test():
    """Sanity-check the oracle itself against hand-known litmus answers."""
    from litmus import build_catalog

    expect = {
        # name  : (must be reachable, must NOT be reachable)
        #
        # Every entry used to carry only a `mustnot` list, so the self-test
        # could only catch an oracle that accepts too much (a soundness
        # bug). An oracle that silently drops legal interleavings - an
        # off-by-one in the recursion, a `rec` memo collision, a pruned
        # branch - would present as a smaller, still-mustnot-clean outcome
        # set and pass unnoticed. Each `must` entry below is the "nothing
        # subtle happened yet" or "everything happened in order" case for
        # that test: the interleaving that puts one thread's whole program
        # before the other's, which is legal under any correct SC
        # enumeration and is the cheapest possible completeness check.
        "MP":  ([{"1:r0": 2, "1:r1": 1}],           # saw flag AND the data
                [{"1:r0": 2, "1:r1": 0}]),           # saw flag, missed data
        "SB":  ([{"0:r0": 2, "1:r0": 1}],           # both loads see the other's store
                [{"0:r0": 0, "1:r0": 0}]),           # both loads miss
        "LB":  ([{"0:r0": 0, "1:r0": 0}],           # both loads miss (no cycle)
                [{"0:r0": 2, "1:r0": 1}]),           # the load-buffering cycle
        "CoWW": ([{"[0x000]": 2}],                  # second store wins
                 [{"[0x000]": 1}]),                  # first store wins
    }

    cat = {t.name.split("/")[0]: t for t in build_catalog("sep")}
    ok = True
    for name, (must, mustnot) in expect.items():
        t = cat[name]
        outs, tregs, addrs, n = sc_outcomes(t)
        strs = [fmt_outcome(o, tregs, addrs) for o in outs]

        def matches(pat):
            return [s for s in strs
                    if all(f"{k}={v}" in s.split() for k, v in pat.items())]

        for pat in must:
            if not matches(pat):
                print(f"  SELFTEST FAIL {name}: {pat} should be reachable")
                ok = False
        for pat in mustnot:
            hits = matches(pat)
            if hits:
                print(f"  SELFTEST FAIL {name}: {pat} reachable as {hits[0]}")
                ok = False
        print(f"  {name:<6} {len(outs):>3} SC outcomes  ({n} states)")

    # The axiom checker must reject the classic MP violation and accept a
    # legal run of the same program.
    bad = build_events([(10, 0, "ST", 0x000, 1), (12, 0, "ST", 0x002, 2),
                        (11, 1, "LD", 0x002, 2), (13, 1, "LD", 0x000, 0)])
    good = build_events([(10, 0, "ST", 0x000, 1), (12, 0, "ST", 0x002, 2),
                         (14, 1, "LD", 0x002, 2), (16, 1, "LD", 0x000, 1)])
    bok, berrs, _ = sc_axiom_check(bad)
    gok, gerrs, _ = sc_axiom_check(good)
    if bok:
        print("  SELFTEST FAIL: axiom check accepted an MP violation")
        ok = False
    if not gok:
        print(f"  SELFTEST FAIL: axiom check rejected a legal MP run: {gerrs}")
        ok = False
    print(f"  axiom  rejects MP violation: {not bok}   accepts legal MP: {gok}")
    if not bok:
        print(f"         cycle: {berrs[-1].split(': ', 1)[1]}")
    return ok


if __name__ == "__main__":
    from litmus import full_catalog

    print("== oracle self-test ==")
    good = self_test()

    print("\n== catalog outcome counts ==")
    total = 0
    for t in full_catalog():
        outs, tregs, addrs, n = sc_outcomes(t)
        total += n
        print(f"  {t.name:<16} {len(outs):>4} outcomes  {n:>6} states")
    print(f"\n{total} states explored across the catalog")
    sys.exit(0 if good else 1)

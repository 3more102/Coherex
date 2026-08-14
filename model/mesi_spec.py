#!/usr/bin/env python3
"""
Coherex - executable specification of the snoopy MESI coherence protocol.

This module is the SINGLE SOURCE OF TRUTH for the protocol.  Everything else in
the project is derived from or checked against it:

  * model/mesi_model_check.py  exhaustively model-checks this table (Layer 0)
  * rtl/mesi_l1_cache.v        implements this table in RTL     (Layer 1)
  * docs/SPEC.md               is generated from this table

Protocol summary
----------------
Stable states   : I, S, E, M
Transient states: IS (I->S pending), IM (I->M pending),
                  SM (S->M pending, i.e. an upgrade), MI (M->I pending writeback)

Bus is ATOMIC: a granted transaction runs request -> snoop -> data to completion
before the next one starts.  A cache may however *request* while another
transaction is in flight, so snoops can hit a cache that is already transient.
That window is where essentially every real coherence bug lives.

Key correctness rules encoded below
-----------------------------------
R1  A cache in SM that is snooped by GETM/UPG loses its S copy and MUST convert
    its pending UPG into a GETM (it no longer owns valid data).
R2  A cache in MI that is snooped MUST supply its dirty data and CANCEL the
    pending PUTM (otherwise the stale writeback later clobbers the new owner).
R3  Whenever M/MI supplies data for a GETS, memory is written back in the same
    transaction, so "no cache in {M,MI}" implies memory is up to date.
R4  `shared` is asserted only by caches that RETAIN a copy after the
    transaction ({S,E,M,SM}); MI does not, because it drops to I.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# State / command encodings.  These integer codes are mirrored bit-for-bit in
# rtl/coherex_defs.vh -- keep the two in sync.
# ---------------------------------------------------------------------------
I, S, E, M, IS, IM, SM, MI = range(8)

STATE_NAME = {I: "I", S: "S", E: "E", M: "M",
              IS: "IS", IM: "IM", SM: "SM", MI: "MI"}

NONE, GETS, GETM, UPG, PUTM = range(5)
CMD_NAME = {NONE: "-", GETS: "GETS", GETM: "GETM", UPG: "UPG", PUTM: "PUTM"}

STABLE = (I, S, E, M)
TRANSIENT = (IS, IM, SM, MI)

#: States that hold architecturally valid data for the line.
HAS_DATA = frozenset({S, E, M, SM, MI})

#: States that retain a copy of the line *after* a snoop that does not
#: invalidate them.  Used to compute the bus `shared` signal (rule R4).
RETAINS_COPY = frozenset({S, E, M, SM})

#: States that own dirty data and must supply it to a snooper.
OWNS_DIRTY = frozenset({M, MI})

#: States that must be treated as "a writer exists" for the SWMR invariant.
WRITER = frozenset({M, MI})


# ---------------------------------------------------------------------------
# Core-side (processor request) transitions.
# ---------------------------------------------------------------------------
def core_load(state):
    """Return (new_state, bus_cmd) for a load in `state`.

    bus_cmd is NONE when the load hits.  Transient states stall (returns None).
    """
    if state == I:
        return (IS, GETS)
    if state in (S, E, M):
        return (state, NONE)          # hit
    return None                        # stall in a transient state


def core_store(state):
    """Return (new_state, bus_cmd) for a store in `state`.

    E -> M is silent: no bus transaction, memory becomes stale.
    """
    if state == I:
        return (IM, GETM)
    if state == S:
        return (SM, UPG)
    if state == E:
        return (M, NONE)              # silent upgrade, we are the only copy
    if state == M:
        return (M, NONE)              # hit
    return None                        # stall


def core_evict(state):
    """Return (new_state, bus_cmd) for evicting the line in `state`.

    S/E are clean -> silent drop.  M is dirty -> PUTM writeback.
    """
    if state in (I,):
        return (I, NONE)
    if state in (S, E):
        return (I, NONE)              # silent, clean
    if state == M:
        return (MI, PUTM)
    return None                        # cannot evict while transient


# ---------------------------------------------------------------------------
# Snoop-side transitions.  `cmd` is the bus command issued by ANOTHER cache.
# ---------------------------------------------------------------------------
def snoop(state, cmd):
    """Return a SnoopResp for observing `cmd` from another cache.

    SnoopResp = (new_state, supplies_data, asserts_shared, cancels_pending,
                 repend)

    `cancels_pending` drops this cache's own outstanding bus request (rule R2).
    `repend` is None to leave the outstanding request alone, or a bus command
    that REPLACES it -- the mechanism behind rule R1, where a cache in SM that
    is invalidated must reissue its pending UPG as a GETM because it no longer
    owns the data the upgrade assumed it had.
    """
    if cmd == PUTM:
        # A writeback by another cache is invisible to snoopers.
        return (state, False, False, False, None)

    if cmd == GETS:
        if state == I:
            return (I, False, False, False, None)
        if state == S:
            return (S, False, True, False, None)
        if state == E:
            return (S, False, True, False, None)   # downgrade, memory is clean
        if state == M:
            return (S, True, True, False, None)    # supply + write back (R3)
        if state == SM:
            return (SM, False, True, False, None)  # still holds a valid S copy
        if state == MI:
            return (I, True, False, True, None)    # supply, write back, cancel
        if state in (IS, IM):
            return (state, False, False, False, None)  # no data yet

    if cmd in (GETM, UPG):
        if state == I:
            return (I, False, False, False, None)
        if state == S:
            return (I, False, True, False, None)
        if state == E:
            return (I, False, True, False, None)
        if state == M:
            return (I, True, True, False, None)    # supply to the new owner
        if state == SM:
            return (IM, False, True, False, GETM)  # RULE R1: UPG becomes GETM
        if state == MI:
            return (I, True, False, True, None)    # RULE R2: supply + cancel
        if state in (IS, IM):
            return (state, False, False, False, None)

    raise ValueError(f"bad snoop({STATE_NAME.get(state, state)}, {CMD_NAME.get(cmd, cmd)})")


# ---------------------------------------------------------------------------
# Requester-side completion of its own bus transaction.
# ---------------------------------------------------------------------------
def select_line(supplied, mem):
    """Choose the line data returned to the requester.

    A snoop-supplied line ALWAYS wins over memory: while an owner holds the
    line in M, memory is stale by construction.  This is a one-mux decision in
    RTL and a classic place to get it backwards, so it is modelled explicitly
    rather than folded into the state table.
    """
    return mem if supplied is None else supplied


def complete(state, cmd, shared):
    """Return the requester's state after its transaction completes.

    `shared` is the OR of the snoopers' shared signals (rule R4).
    """
    if cmd == GETS:
        assert state == IS
        return S if shared else E
    if cmd == GETM:
        assert state == IM
        return M
    if cmd == UPG:
        assert state == SM
        return M
    if cmd == PUTM:
        assert state == MI
        return I
    raise ValueError("bad completion")


# ---------------------------------------------------------------------------
# Bug catalog.  Each entry perturbs exactly one rule above.  The same catalog
# is injected into the RTL via `+define+BUG_<name>` so that Layer 0 and Layer 1
# are qualified against an identical set of realistic defects.
# ---------------------------------------------------------------------------
BUGS = {
    "SM_NO_DOWNGRADE":
        "SM stays SM when snooped by GETM/UPG (keeps a stale UPG -> upgrades "
        "to M without ever fetching the new data).",
    "S_NO_INV_ON_GETM":
        "A sharer in S does not invalidate on GETM (two readers survive a write).",
    "UPG_NO_INV":
        "UPG does not invalidate other sharers (only GETM does).",
    "M_TO_S_NO_WB":
        "M downgrades to S on GETS without writing back, leaving memory stale.",
    "MI_NO_CANCEL":
        "MI supplies data but does not cancel its PUTM; the stale writeback "
        "later clobbers the new owner's line.",
    "GETS_ALWAYS_E":
        "Requester ignores `shared` and always installs the line in E.",
    "NO_WB_ON_EVICT":
        "Dirty M line is dropped silently on eviction (lost write).",
    "MI_NO_SUPPLY":
        "MI does not supply data to a snooper; the requester takes stale "
        "memory data instead.",
    "E_SHARED_SILENT":
        "A cache in E does not assert `shared` on GETS, so two caches end up "
        "believing they are exclusive.",
    "SNOOP_STALE_SEL":
        "Requester prefers memory data over cache-supplied data even when an "
        "owner responded.",
}


def apply_bug(bug):
    """Monkey-patch this module's transition functions to model `bug`.

    Returns a restore() callable.  Used by the model checker to prove that the
    Layer 0 invariants actually reject each defect.
    """
    import sys
    mod = sys.modules[__name__]
    saved = {n: getattr(mod, n)
             for n in ("snoop", "complete", "core_evict", "select_line")}

    def restore():
        for n, f in saved.items():
            setattr(mod, n, f)

    orig_snoop = saved["snoop"]
    orig_complete = saved["complete"]
    orig_evict = saved["core_evict"]

    if bug == "SM_NO_DOWNGRADE":
        def snoop_b(state, cmd):
            if state == SM and cmd in (GETM, UPG):
                return (SM, False, True, False, None)
            return orig_snoop(state, cmd)
        mod.snoop = snoop_b

    elif bug == "S_NO_INV_ON_GETM":
        def snoop_b(state, cmd):
            if state == S and cmd in (GETM, UPG):
                return (S, False, True, False, None)
            return orig_snoop(state, cmd)
        mod.snoop = snoop_b

    elif bug == "UPG_NO_INV":
        def snoop_b(state, cmd):
            if cmd == UPG and state in (S, E):
                return (state, False, True, False, None)
            return orig_snoop(state, cmd)
        mod.snoop = snoop_b

    elif bug == "M_TO_S_NO_WB":
        def snoop_b(state, cmd):
            if state == M and cmd == GETS:
                # supplies_data cleared -> memory never gets written back
                return (S, False, True, False, None)
            return orig_snoop(state, cmd)
        mod.snoop = snoop_b

    elif bug == "MI_NO_CANCEL":
        def snoop_b(state, cmd):
            if state == MI and cmd in (GETS, GETM, UPG):
                st, sup, sh, _cancel, rp = orig_snoop(state, cmd)
                return (st, sup, sh, False, rp)
            return orig_snoop(state, cmd)
        mod.snoop = snoop_b

    elif bug == "GETS_ALWAYS_E":
        def complete_b(state, cmd, shared):
            if cmd == GETS:
                return E
            return orig_complete(state, cmd, shared)
        mod.complete = complete_b

    elif bug == "NO_WB_ON_EVICT":
        def evict_b(state):
            if state == M:
                return (I, NONE)
            return orig_evict(state)
        mod.core_evict = evict_b

    elif bug == "MI_NO_SUPPLY":
        def snoop_b(state, cmd):
            if state == MI:
                st, _sup, sh, c, rp = orig_snoop(state, cmd)
                return (st, False, sh, c, rp)
            return orig_snoop(state, cmd)
        mod.snoop = snoop_b

    elif bug == "E_SHARED_SILENT":
        def snoop_b(state, cmd):
            if state == E and cmd == GETS:
                return (S, False, False, False, None)
            return orig_snoop(state, cmd)
        mod.snoop = snoop_b

    elif bug == "SNOOP_STALE_SEL":
        # Datapath defect: the requester's data mux favours memory even when a
        # dirty owner responded, so a GETM/GETS that hits an M owner installs
        # the pre-write value.
        mod.select_line = lambda supplied, mem: mem

    else:
        restore()
        raise KeyError(f"unknown bug {bug!r}")

    return restore

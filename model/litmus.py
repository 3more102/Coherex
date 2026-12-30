#!/usr/bin/env python3
"""
Coherex Layer 2 - litmus test catalog, program assembler, and random generator.

A litmus test is a tiny multi-threaded program whose *set of possible outcomes*
distinguishes memory models.  Coherex's cluster has in-order blocking cores and
an atomic coherence bus, so it must implement Sequential Consistency: every
outcome it produces has to be explainable by SOME interleaving of the threads'
operations.  sc_oracle.py enumerates that set exactly; this module builds the
programs and turns them into $readmemh images.

Every store writes a globally unique non-zero value.  That is the standard
litmus trick: it makes reads-from recoverable straight from a loaded value
(0 == read the initial state), which is what the axiomatic checker needs.

Address maps exist because coherence bugs are granularity bugs:

  sep   distinct lines, distinct sets   - the textbook case
  line  two variables in ONE cache line - false sharing; a line-granular
        protocol has to keep word-level semantics correct
  set   distinct tags, ONE set          - forces conflict misses and dirty
        evictions to run concurrently with the test's own coherence traffic
"""

from __future__ import annotations

import random

# ---- Program encoding (mirrors rtl/coherex_defs.vh) -----------------------
OP_NOP, OP_LD, OP_ST, OP_FENCE, OP_HALT = 0, 1, 2, 3, 15

NREG = 8
PROG_WORDS = 64

#: Address maps.  Geometry: line = 2 words, 8 direct-mapped sets, so
#: index = addr[3:1] and tag = addr[9:4].
ADDR_MAPS = {
    "sep":  {"x": 0x000, "y": 0x002, "z": 0x004, "w": 0x006},
    "line": {"x": 0x000, "y": 0x001, "z": 0x008, "w": 0x009},
    "set":  {"x": 0x000, "y": 0x010, "z": 0x020, "w": 0x030},
}


def line_idx(addr):
    """Cache set index, decoded exactly as rtl/coherex_defs.vh does."""
    return (addr >> 1) & 0x7


def line_tag(addr):
    return (addr >> 4) & 0x3F


def conflicts(a, b):
    """Do a and b land in the same set with different tags (a conflict miss)?"""
    return line_idx(a) == line_idx(b) and line_tag(a) != line_tag(b)


class Op:
    __slots__ = ("kind", "addr", "reg", "val")

    def __init__(self, kind, addr=0, reg=0, val=0):
        self.kind = kind          # 'LD' | 'ST' | 'FENCE'
        self.addr = addr
        self.reg = reg
        self.val = val

    def __repr__(self):
        if self.kind == "LD":
            return f"r{self.reg}=LD[0x{self.addr:03x}]"
        if self.kind == "ST":
            return f"ST[0x{self.addr:03x}]={self.val}"
        return "FENCE"


def LD(addr, reg):
    return Op("LD", addr=addr, reg=reg)


def ST(addr, val=None):
    return Op("ST", addr=addr, val=val)


class LitmusTest:
    """A named multi-threaded program plus the addresses it touches."""

    def __init__(self, name, threads, addrs, forbidden=None, note=""):
        self.name = name
        self.threads = threads            # list[list[Op]]
        self.addrs = sorted(set(addrs))
        self.forbidden = forbidden or []  # human-readable SC-forbidden outcomes
        self.note = note
        self._assign_store_values()

    def _assign_store_values(self):
        """Give every store a globally unique non-zero tag."""
        stores = [op for th in self.threads for op in th if op.kind == "ST"]
        max_tag = (1 << 14) - 1
        if len(stores) > max_tag:
            raise ValueError("too many stores for unique non-zero tags")
        if len({id(op) for op in stores}) != len(stores):
            raise ValueError("each store occurrence must have its own Op")

        # Reserve every explicit tag first, including stores in later threads.
        # A conflicting tag would make reads-from reconstruction ambiguous.
        reserved = set()
        for op in stores:
            if op.val is None:
                continue
            if not isinstance(op.val, int) or not 1 <= op.val <= max_tag:
                raise ValueError(f"invalid non-zero store tag {op.val!r}")
            if op.val in reserved:
                raise ValueError(f"duplicate store tag {op.val}")
            reserved.add(op.val)

        available = (tag for tag in range(1, max_tag + 1) if tag not in reserved)
        for op in stores:
            if op.val is None:
                op.val = next(available)

    @property
    def nthreads(self):
        return len(self.threads)

    def __repr__(self):
        body = " | ".join(" ; ".join(map(str, th)) for th in self.threads)
        return f"<{self.name}: {body}>"


# ---------------------------------------------------------------------------
# Assembler
# ---------------------------------------------------------------------------
def encode(op_code, rd, addr, imm):
    assert 0 <= addr < (1 << 10), f"address 0x{addr:x} out of range"
    assert 0 <= imm < (1 << 14), f"store value {imm} out of range"
    return ((op_code & 0xF) << 28) | ((rd & 0xF) << 24) | ((addr & 0x3FF) << 14) | (imm & 0x3FFF)


def assemble(ops):
    """Turn one thread's op list into $readmemh lines (HALT-terminated)."""
    words = []
    for op in ops:
        if op.kind == "LD":
            words.append(encode(OP_LD, op.reg, op.addr, 0))
        elif op.kind == "ST":
            words.append(encode(OP_ST, 0, op.addr, op.val))
        elif op.kind == "FENCE":
            words.append(encode(OP_FENCE, 0, 0, 0))
        else:
            raise ValueError(op.kind)
    words.append(encode(OP_HALT, 0, 0, 0))
    assert len(words) <= PROG_WORDS, "program too long"
    # Pad the image out to the full program memory: $readmemh warns loudly
    # about a short file, and a regression that prints warnings on every run
    # trains you to stop reading them.
    words += [encode(OP_HALT, 0, 0, 0)] * (PROG_WORDS - len(words))
    return "\n".join(f"{w:08x}" for w in words) + "\n"


def write_programs(test, outdir, ncore=4):
    """Write core0..core{ncore-1} images; unused cores get a bare HALT."""
    import os
    os.makedirs(outdir, exist_ok=True)
    paths = []
    for i in range(ncore):
        ops = test.threads[i] if i < test.nthreads else []
        p = os.path.join(outdir, f"core{i}.hex")
        with open(p, "w") as fh:
            fh.write(assemble(ops))
        paths.append(p)
    return paths


# ---------------------------------------------------------------------------
# The classics.  Each is built for a chosen address map.
# ---------------------------------------------------------------------------
def build_catalog(mapname="sep"):
    A = ADDR_MAPS[mapname]
    x, y, z, w = A["x"], A["y"], A["z"], A["w"]
    T = []

    # ---- Per-location coherence (the CoXX family) -------------------------
    T.append(LitmusTest(
        "CoRR", [[ST(x)], [LD(x, 0), LD(x, 1)]], [x],
        forbidden=["a thread sees x change and then change back"],
        note="Coherence read-read: two loads of one location by one thread "
             "may not observe the writes out of order."))

    T.append(LitmusTest(
        "CoWW", [[ST(x), ST(x)], [LD(x, 0)]], [x],
        forbidden=["final x is the FIRST store's value"],
        note="Coherence write-write: writes to one location are seen in a "
             "single total order, so the last store must win."))

    T.append(LitmusTest(
        "CoWR", [[ST(x), LD(x, 0)], [ST(x)]], [x],
        note="Coherence write-read: a thread must read its own latest write "
             "unless another write intervened."))

    T.append(LitmusTest(
        "CoRW", [[LD(x, 0), ST(x)], [ST(x)]], [x],
        note="Coherence read-write."))

    # ---- Classic multi-location tests -------------------------------------
    T.append(LitmusTest(
        "MP", [[ST(x), ST(y)], [LD(y, 0), LD(x, 1)]], [x, y],
        forbidden=["r0=y_new and r1=0 (saw the flag, missed the data)"],
        note="Message passing: the canonical store-ordering test."))

    T.append(LitmusTest(
        "SB", [[ST(x), LD(y, 0)], [ST(y), LD(x, 0)]], [x, y],
        forbidden=["both loads return 0"],
        note="Store buffering: SC forbids both threads missing the other's "
             "store.  A design with a store buffer would allow it."))

    T.append(LitmusTest(
        "LB", [[LD(x, 0), ST(y)], [LD(y, 0), ST(x)]], [x, y],
        forbidden=["both loads return the other thread's store"],
        note="Load buffering: SC forbids the cycle."))

    T.append(LitmusTest(
        "IRIW", [[ST(x)], [ST(y)],
                 [LD(x, 0), LD(y, 1)], [LD(y, 0), LD(x, 1)]], [x, y],
        forbidden=["the two readers disagree on the order of the two stores"],
        note="Independent Reads of Independent Writes.  The test that "
             "separates real multi-copy-atomic coherence from a design where "
             "two readers can observe two unrelated stores in opposite orders."))

    T.append(LitmusTest(
        "WRC", [[ST(x)], [LD(x, 0), ST(y)], [LD(y, 0), LD(x, 1)]], [x, y],
        forbidden=["T2 sees y's store but not the x store that caused it"],
        note="Write-Read Causality: causality must be transitive."))

    T.append(LitmusTest(
        "2+2W", [[ST(x), ST(y)], [ST(y), ST(x)]], [x, y],
        note="Two writers, two locations: pins down the final coherence order."))

    T.append(LitmusTest(
        "R", [[ST(x), ST(y)], [ST(y), LD(x, 0)]], [x, y],
        note="Mixed write/read ordering."))

    T.append(LitmusTest(
        "S", [[ST(x), ST(y)], [LD(y, 0), ST(x)]], [x, y],
        note="Store-store vs load-store ordering."))

    # ---- Four-core stress: every core touches every variable ---------------
    T.append(LitmusTest(
        "QUAD", [[ST(x), LD(y, 0)], [ST(y), LD(z, 0)],
                 [ST(z), LD(w, 0)], [ST(w), LD(x, 0)]], [x, y, z, w],
        note="All four caches trade ownership of four lines in a ring - the "
             "shape that keeps the bus busy and forces transient snoops."))

    T.append(LitmusTest(
        "UPGRACE", [[LD(x, 0), ST(x)], [LD(x, 1), ST(x)],
                    [LD(x, 2), ST(x)], [LD(x, 3), ST(x)]], [x],
        note="Every core reads x into S and then upgrades.  This is the test "
             "that opens the SM window on all four caches at once, which is "
             "exactly what rule R1 exists for."))

    # ---- Directed: the MI window, rule R2's second half --------------------
    # Functional coverage is what asked for this test.  Everything above left
    # the R2_MI_GETM bin at zero: MI is only entered by evicting a DIRTY line,
    # and no other test evicts a dirty line while another core is trying to
    # take ownership of it.
    #
    # Core 0 alternates x and y, which collide under the "set" map: every y
    # store evicts a dirty x, parking core 0 in MI with a PUTM pending.  Core 1
    # - and only core 1 - contends for x, so one of its GETMs can be granted
    # while core 0 still sits in MI.  Core 0 must then supply the dirty line
    # AND cancel its writeback; letting the PUTM through would clobber the new
    # owner.
    #
    # Exactly one contender is deliberate and counter-intuitive.  MI is only
    # reachable if core 0 still HOLDS x dirty at the moment it evicts, and
    # every extra core storing to x just steals the line away first, so core
    # 0's later store finds an invalid frame and never evicts anything at all.
    # Putting all four cores on x covered R2_MI_GETS and left R2_MI_GETM at
    # zero.  Cores 2-3 are given unrelated traffic instead: their job is to
    # keep the bus busy so core 0's PUTM has to queue, which is the only way
    # core 1's GETM can be granted ahead of it.
    #
    # It is only added for maps where x and y actually conflict; in "sep" and
    # "line" the same program would just be another four-writer test.
    if conflicts(x, y):
        T.append(LitmusTest(
            "EVICTRACE",
            [[ST(x), ST(y), ST(x), ST(y), ST(x), ST(y)],
             [ST(x), ST(x), ST(x), ST(x), ST(x)],
             [ST(z), ST(z), ST(z), LD(x, 0)],
             [ST(w), ST(w), ST(w), LD(x, 1)]], [x, y, z, w],
            note="Dirty eviction racing a single contender: core 0 sits in MI "
                 "with a PUTM pending when core 1's GETM snoops it (rule R2). "
                 "Directed at the one coverage bin the catalog never reached."))

    for t in T:
        t.name = f"{t.name}/{mapname}"
    return T


def full_catalog():
    out = []
    for m in ADDR_MAPS:
        out.extend(build_catalog(m))
    return out


# ---------------------------------------------------------------------------
# Random generator
# ---------------------------------------------------------------------------
def random_test(rng, nthreads=None, ops_per_thread=None, mapname=None,
                naddr=None, index=0):
    """Generate a small random multi-threaded program.

    Sizes are kept small on purpose: the SC oracle is exhaustive, and an
    exhaustive oracle is only worth having if it can actually finish.
    """
    mapname = mapname or rng.choice(list(ADDR_MAPS))
    A = ADDR_MAPS[mapname]
    keys = ["x", "y", "z", "w"]
    naddr = naddr or rng.randint(1, 3)
    addrs = [A[k] for k in keys[:naddr]]

    nthreads = nthreads or rng.randint(2, 4)
    ops_per_thread = ops_per_thread or rng.randint(2, 3)

    threads = []
    for _t in range(nthreads):
        ops, reg = [], 0
        for _o in range(ops_per_thread):
            ad = rng.choice(addrs)
            if rng.random() < 0.5 and reg < NREG:
                ops.append(LD(ad, reg))
                reg += 1
            else:
                ops.append(ST(ad))
        threads.append(ops)

    return LitmusTest(f"RAND{index:04d}/{mapname}", threads, addrs,
                      note="randomly generated")


if __name__ == "__main__":
    for t in full_catalog():
        print(f"{t.name:<16} {t!r}")
    print(f"\n{len(full_catalog())} catalog tests "
          f"({len(build_catalog('sep'))} shapes x {len(ADDR_MAPS)} address maps)")

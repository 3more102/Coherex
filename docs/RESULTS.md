# Coherex — results

Everything here is reproduced by `make -C sim all`. Raw data lives in
`results/*.json`, written by the drivers themselves.

Environment: Icarus Verilog 12.0 under WSL2 (Ubuntu), driven from Windows by
`model/simrun.py`; Python 3.14. ModelSim ASE 10.5b was used only to compile the
SVA layer — see the caveat at the bottom.

---

## Encoding cross-check

22 encodings and the address geometry verified identical between
`rtl/coherex_defs.vh` and `model/mesi_spec.py` / `model/litmus.py`. **PASS**

This is checked first, and it is not a formality: if `ST_MI` meant 7 in one file
and 6 in the other, nothing would crash. Every layer below would keep passing
while checking the wrong states, and every state name in every report would be
wrong. The check was itself verified by feeding it a deliberately corrupted
header, which it rejected with three distinct findings.

## Layer 0 — exhaustive protocol model check

| Caches | Reachable states | Explored | Result |
|---|---|---|---|
| 2 | 110 | 110 | PASS |
| 3 | 520 | 520 | PASS |
| 4 | 2,330 | 2,330 | PASS |

Invariants checked at every state: SWMR, EXCL, DV1, DV2, NODL.

**Bug rejection: 10/10.** Each catalogued defect was patched into the model and
the model's own invariants had to reject it, with a concrete counterexample:

| Defect | Caught by | Counterexample length |
|---|---|---|
| `SM_NO_DOWNGRADE` | DV1, SWMR | 7 |
| `S_NO_INV_ON_GETM` | DV1, SWMR | 6 |
| `UPG_NO_INV` | DV1, SWMR | 6 |
| `MI_NO_CANCEL` | DV2 | 6 |
| `MI_NO_SUPPLY` | DV1, DV2 | 5 |
| `M_TO_S_NO_WB` | DV1, DV2 | 4 |
| `GETS_ALWAYS_E` | EXCL | 4 |
| `E_SHARED_SILENT` | EXCL | 4 |
| `SNOOP_STALE_SEL` | DV1 | 4 |
| `NO_WB_ON_EVICT` | DV2 | 3 |

A model checker whose invariants are too weak to fail proves nothing, which is
why this table exists alongside the PASS above.

## Layer 2 — litmus regression

**55/55 tests pass, 715 runs, 96,362 cycles, 3,411 bus transactions.**

43 catalog tests (14 shapes × 3 address maps, plus the directed `EVICTRACE`,
which only applies to the conflicting `set` map) and 12 randomly generated ones.
Each replayed across 13 `(seed, maxd, skew)` configurations and judged four
independent ways: `INV`, `HANG`, `SC_OP`, `SC_AX`.

Outcome diversity (`seen/SC` — distinct SC-legal outcomes produced, out of legal):

| Test | sep | line | set |
|---|---|---|---|
| CoRR / CoWW / CoWR / CoRW | 3/3 | 3/3 | 3/3 |
| MP / SB / LB / 2+2W / R / S | 3/3 | 3/3 | 3/3 |
| WRC | 6/7 | 6/7 | 6/7 |
| IRIW | 5/15 | 7/15 | 4/15 |
| QUAD | 7/15 | 7/15 | 5/15 |
| UPGRACE | 11/256 | 11/256 | 11/256 |
| EVICTRACE | — | — | 10/162 |

**No test produced a single outcome across its sweep.** Every two-thread shape
reaches all of its legal outcomes. The four-thread shapes do not, and that is a
property of the design rather than a gap in the test list: the SC-legal set
grows factorially with threads while the DUT's reachable schedules are bounded
by a 3-cycle atomic bus.

## Functional coverage

**81/82 legal bins, 98.8%. PASS**

| Group | What it crosses | Covered |
|---|---|---|
| A | state occupancy | 8/8 — 100% |
| B | state transitions | 16/16 — 100% |
| C | snooped state × bus command | 20/20 — 100% |
| D | local request state × load/store | 10/10 — 100% |
| E | bus command × shared × data source | 10/11 — 90.9% |
| F | named corner events | **12/12 — 100%** |
| G | request concurrency | 5/5 — 100% |

Group F is the one that matters — those are the transient-window races rules R1
and R2 exist for. A regression that leaves F at zero has verified a cache, not a
coherence protocol.

**No illegal bin was ever hit.** The coverage model marks protocol-unreachable
bins using the same tables the protocol is defined in, and treats a hit on one
as a failure rather than a gap. That turns coverage from a progress bar into a
checker. Group C used to carry three bins — a cache observed in E, M or MI
while a UPG for the same line passed on the bus — misclassified as merely
uncovered rather than illegal. All three mean a sharer and an owner coexisting,
which SWMR/EXCL (both proven at Layer 0) forbid; a real violation landing in
one of them would have shown up as ordinary coverage progress instead of
tripping this check. They are illegal bins now, and correctly show zero hits.

Two findings came out of the coverage model itself:

* Group E reserved a `supplied` axis that the sampler never drove, so 10 of 20
  bins were unreachable by construction. Fixed by exporting the bus's existing
  latched supply decision rather than by deleting the axis — the axis was right,
  the wiring was missing.
* `R2_MI_GETM` sat at zero across the whole catalog, which is what produced the
  directed `EVICTRACE` test and, when that was still not enough, the pinned
  13th sweep configuration.

## Layer 3 — mutation qualification

**11/11 mutants killed (100%).** Each faced the same regression the clean design
passed — 43 tests × 4 configurations = 172 runs per mutant — via the same
`regress()` entry point, with a clean baseline run first so a "kill" cannot just
be an environment that fails on everything.

| Mutant | Caught by | Tests failed | Checks that fired |
|---|---|---|---|
| `ARB_FIXED_PRIO` | liveness | 7/43 | `FAIR` |
| `E_SHARED_SILENT` | white-box only | 5/43 | `EXCL` |
| `GETS_ALWAYS_E` | white-box only | 36/43 | `DV1`, `EXCL`, `SWMR`, `UPG` |
| `MI_NO_CANCEL` | white-box only | 1/43 | `R2` |
| `MI_NO_SUPPLY` | white-box only | 1/43 | `DV1`, `DV2`, `VAL` |
| `M_TO_S_NO_WB` | **black-box** | 38/43 | `DV1`, `DV2`, `VAL`, `SC_AX`, `SC_OP` |
| `NO_WB_ON_EVICT` | **black-box** | 7/43 | `DV1`, `DV2`, `VAL`, `SC_AX`, `SC_OP` |
| `SM_NO_DOWNGRADE` | white-box only | 5/43 | `DV1`, `DV2`, `R1`, `SWMR`, `UPG` |
| `SNOOP_STALE_SEL` | **black-box** | 39/43 | `DV1`, `DV2`, `VAL`, `SC_AX`, `SC_OP` |
| `S_NO_INV_ON_GETM` | white-box only | 17/43 | `DV1`, `SWMR`, `UPG` |
| `UPG_NO_INV` | white-box only | 15/43 | `DV1`, `SWMR`, `UPG` |

Kills are graded rather than counted. **Only 3 of 11 are caught black-box** —
from the architectural interface alone, which is the check that would still
exist on real silicon. **7 are caught only by white-box probes** into cache
arrays, and the report names them instead of averaging them into the score. One
is a pure liveness kill.

`ARB_FIXED_PRIO` has no Layer 0 counterpart at all: the abstract model has no
arbiter and structurally cannot express it. That is the concrete case for
running Layer 3 against RTL rather than trusting the model check.

### Two survivors, and the checks they produced

The first qualification run scored 9/11. Neither survivor was fixed by tuning
stimulus until it happened to catch them — both survived because a property was
not being checked at all, and each produced a new checker.

**`ARB_FIXED_PRIO`** survived because there was no fairness check. The existing
`STRV` check counts *cycles*, and with finite test programs a starved core is
always served once the greedy core runs out of instructions, well inside any
cycle budget. Fixed priority is perfectly coherent and never deadlocks; it is
only unfair. The new `FAIR` check counts **grants**: round-robin bounds a
continuously-pending request at `NCORE-1` overtakes, and fixed priority blows
straight through that.

**`MI_NO_CANCEL`** survived even the full 13-configuration sweep, including the
one configuration that opens the MI window, because the environment checked rule
R2's *consequences* rather than the rule. An uncancelled writeback only corrupts
something if the stale `PUTM` lands **after** a correct writeback of the same
line; otherwise the new owner is still in `M`, memory is legitimately stale, and
every data comparison stays green. R1 and R2 are now checked directly, one cycle
after the snoop commits. The mutant now dies on a single run out of 172, from
one `R2` firing — which is exactly the point: the rule check does not need the
corruption to become observable.

The general lesson, and the reason Layer 3 exists: **a checker that verifies the
effects of a rule is at the mercy of whether those effects become visible. A
checker that verifies the rule is not.**

### A build failure is not a survival

The first run of this layer reported all 11 mutants as "SURVIVED" with 0/0 tests
— because `+define+` is only accepted by Icarus inside a command file and is
read as a source filename on the command line, so every mutant build failed
silently and the harness scored the empty result as a survival. `mutate.py` now
reports `NOBUILD` as its own outcome with the compiler log attached, and fails
the layer. A verification report that can quietly turn an infrastructure failure
into a result is worse than no report.

## The bug found in the DUT

Found by Layer 1's `DV1` invariant, then confirmed by `DV2` and `VAL`.

```
TRACE 22 core0 ST x=1
TRACE 30 core0 ST x=2      <- local hit in M
TRACE 32 core1 LD x = 1    <- reads the value core0 overwrote 2 cycles earlier
```

Core 1's `GETS` latched core 0's line during `PH_REQ` while core 0's store hit
that same line on the very edge the bus captured it. The bus carried away the
pre-store value, the array kept the post-store value, and the `M`→`S` demotion
one cycle later left two caches in `S` holding **different data** — with rule R3
having already written the stale copy back to memory.

The guard existed and covered `PH_SNP`, the cycle the snoop *commits*. Responses
are sampled a cycle earlier. The fix freezes the line for the whole snoop
window, from the cycle its response is sampled to the cycle the transition
lands.

Layer 0 could not have found this: in an atomic model there is no "same edge".
It was also unreachable until the stimulus bugs below were fixed — with the
arbiter locked into strict alternation, the two events could never coincide.

## Stimulus bugs that were hiding the above

Neither was visible to any pass/fail check. Both were caught by the `seen/SC`
diversity column.

1. **Single global start.** All four cores were released by one signal, so every
   core issued its first request on the same cycle, the round-robin pointer
   resolved that tie identically in every run, and the arbiter then forced
   strict alternation forever. 42 tests passed; every one was exercising exactly
   one interleaving.
2. **A hash that threw away the seed.** The per-core start stagger and the
   arbiter pointer seeding both derived their value by shifting the seed *right*
   — but every seed in the sweep is 16-bit, so they read bits that are always
   zero. Core 1 led in every single run, and `rr_ptr` was seeded to 0 every
   time. MP sat at 1 of 3 outcomes across the entire sweep.

The fixes are an avalanche mix on the seed, a seeded permutation of release
ranks with even spacing, and a wider sweep sized empirically: six configurations
left MP, SB, LB and 2+2W at two of three outcomes; twelve reached all three.

## Caveat: the SVA layer is not evaluated

`tb/sva/coherex_sva.sv` compiles and elaborates clean under ModelSim ASE 10.5b
(`sim/modelsim.do`), but ASE reports *"System Verilog assertions are supported
only in Questasim"* and never evaluates the properties.

**No result on this page comes from the SVA layer.** It is a formal-ready
restatement of the rules whose syntax and port connectivity are verified;
running it on Questa, VCS or Xcelium is what would make it a checker. The
procedural checkers in `tb/` carry all of the verification reported here.

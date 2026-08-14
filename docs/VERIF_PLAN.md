# Coherex — verification plan

## The argument

A coherence protocol has two kinds of bug. The first is a **specification** bug:
the state table itself is wrong, and no amount of simulation will find it
because every implementation of that table is equally broken. The second is an
**implementation** bug: the table is right and the RTL does not follow it.

Simulation is the wrong tool for the first kind and the only tool for the
second, so this project does both, in that order, and never uses one to argue
about the other.

| | Question | Method | Exhaustive? |
|---|---|---|---|
| **Layer 0** | Is the protocol correct? | BFS over the whole reachable state space, in Python, with no RTL | Yes, for the modelled configuration |
| **Layer 1** | Does the RTL follow it? | Invariant checkers watching cache state every cycle | No |
| **Layer 2** | Does the cluster implement SC? | Litmus tests vs an exhaustive SC oracle + axiomatic graph check | Exhaustive per test |
| **Layer 3** | Would any of this notice a bug? | Mutation qualification against a catalog of real defects | Yes, for the catalog |

Layer 3 is the one that makes the others mean anything. Layers 0–2 going green
proves the environment did not complain. Only Layer 3 shows it *can*.

---

## Layer 0 — exhaustive protocol model check

`model/mesi_spec.py` + `model/mesi_model_check.py`.

The protocol is written once, as data, in `mesi_spec.py`. A breadth-first search
enumerates every reachable combination of per-cache states, pending commands and
line values for N caches on one line, checking SWMR, EXCL, DV1, DV2 and NODL at
every state. This runs before any RTL exists, which is the order a coherence
team actually works in: finding a state-table bug in simulation is finding it
three months late.

The same module can monkey-patch itself into each catalogued defect
(`apply_bug`), so Layer 0 also proves that its own invariants reject each one —
a model checker whose invariants are too weak to fail is as useless as a
regression that cannot fail.

**Limitation, stated plainly:** the model is atomic. It has no bus arbiter, no
phases and no notion of two events landing on the same clock edge. Every bug in
the "Found by" table below that Layer 1 caught and Layer 0 did not is a bug in
that blind spot.

## Layer 1 — RTL and invariant checkers

`rtl/` + `tb/coherence_checker.v` + `tb/bus_protocol_checker.v`.

The checkers are white-box: they read every cache's state, tag and data arrays
directly, every cycle, and compare against a golden model maintained on core
acknowledgements. They fire on the cycle a rule breaks rather than at the end of
the test, which is the difference between a debuggable failure and a wrong final
value.

`tb/cov_collector.v` samples seven functional coverage groups. Group F is the
one that matters: it counts the transient-window races. **A regression that
leaves group F at zero has verified a cache, not a coherence protocol**, and
`model/coverage.py` fails the run if any required F bin is empty.

Coverage also fails the run if an *illegal* bin is hit — a bin the protocol says
is unreachable. That makes the coverage model a checker rather than a progress
bar, and it uses the same `mesi_spec.py` tables the protocol is defined in, so
legality cannot drift away from the specification.

## Layer 2 — litmus tests and the SC oracle

`model/litmus.py`, `model/sc_oracle.py`, `model/run_litmus.py`.

14 classic litmus shapes (MP, SB, LB, IRIW, WRC, the CoXX family, 2+2W, R, S,
QUAD, UPGRACE) plus a directed EVICTRACE, each replayed under three address
maps:

* `sep` — distinct lines, distinct sets: the textbook case
* `line` — two variables in one cache line: false sharing, so a line-granular
  protocol has to keep word-level semantics correct
* `set` — distinct tags, one set: forces dirty evictions to run concurrently
  with the test's own coherence traffic

Every run is judged four ways, in increasing order of how hard they are to fool:
`INV` (the Layer 1 checkers), `HANG` (every core retired its whole program),
`SC_OP` (the architectural outcome is in the exhaustively enumerated SC-legal
set), `SC_AX` (the DUT's own commit trace has no cycle in `po ∪ rf ∪ co ∪ fr`).

### Outcome diversity is a first-class metric

The report prints `seen/SC`: how many distinct SC-legal outcomes the sweep
actually produced, out of how many are legal. **A litmus test whose whole sweep
yields one outcome is not being raced, no matter how green it looks.** This is
not a theoretical concern — it is how the two most important bugs in this
project were found:

* The first version released all four cores from a single `start` signal. Every
  core issued its first request on the same cycle, the round-robin pointer
  resolved that tie identically in every run, and the arbiter then forced strict
  alternation forever. All 42 tests passed. Every one of them was exercising
  exactly one interleaving.
* The fix — a seeded per-core start stagger — appeared to work and did not. Every
  seed in the sweep is 16-bit, and the stagger hash read bits *above* the seed's
  significant range, so core 1 led in every single run and the arbiter pointer
  seeding (`seed[17:16]`) was always zero. The `seen/SC` column is what showed
  it: MP sat at 1 of 3 outcomes across the entire sweep.

Both were invisible to every pass/fail check in the project. Only the diversity
metric could see them.

### The stall/skew sweep

Each test is replayed across 13 `(seed, maxd, skew)` configurations. `maxd` is
the inter-operation stall; `skew` is the total start-stagger budget, spent as a
seeded permutation of release ranks so the cores get a clean release *order*
rather than clustered random delays. Sizing is empirical: six configs left MP,
SB, LB and 2+2W at two of their three legal outcomes, twelve reached all three,
and the thirteenth is pinned for coverage (see below).

## Layer 3 — mutation qualification

`model/mutate.py`.

Each defect in the catalog is compiled into the RTL through a `+define+` and
faces the *identical* regression the clean design passed — same tests, same
seeds, same checkers, via the same `regress()` entry point. A mutant that
survives is a hole in the verification, and the report names it.

The report records not just kill/survive but **which class of check killed it**:

* **black-box** (`SC_OP`, `SC_AX`) — caught from the architectural interface
  alone. This check would still exist on real silicon.
* **liveness** (`HANG`) — a deadlock. No data comparison would ever notice it.
* **white-box only** (`INV`) — caught only by probes into the cache arrays. Real
  silicon has no such probes, so this is the weakest kind of kill and is
  reported separately rather than averaged into the score.

`BUG_ARB_FIXED_PRIO` exists only in the RTL. Layer 0 has no arbiter and
structurally cannot model it, which is the point of having Layer 3 at all.

### What the survivors changed

Two mutants survived the first qualification run. Neither was fixed by tuning
the stimulus until it happened to catch them — both were survivors because a
*property was not being checked at all*, and both produced a new checker.

**`BUG_ARB_FIXED_PRIO` survived** because there was no fairness check. The
existing `STRV` check is a cycle count, and with finite test programs a starved
core always gets served once the greedy core runs out of instructions, well
inside any cycle budget. Fixed priority is perfectly coherent and never
deadlocks; it is only unfair. The fix is `FAIR`, which counts **grants** rather
than cycles: round-robin bounds a continuously-pending request at `NCORE-1`
overtakes, and fixed priority blows straight through that.

**`BUG_MI_NO_CANCEL` survived** the full 13-config sweep — including the
configuration that opens the MI window — because the environment was checking
rule R2's *consequences* instead of the rule. An uncancelled writeback only
corrupts something if the stale `PUTM` happens to land **after** a correct
writeback of the same line; otherwise the new owner is still in `M`, memory is
legitimately stale, and every data comparison stays green. The fix is to check
R1 and R2 directly, one cycle after the snoop commits, rather than waiting for
corrupted data to surface somewhere observable.

That is the general lesson and it is why Layer 3 exists: a checker that verifies
the *effects* of a rule is at the mercy of whether those effects become visible.
A checker that verifies the rule is not.

### SystemVerilog assertion layer

`tb/sva/coherex_sva.sv` restates the bus protocol, rules R1/R2/R4 and SWMR/EXCL
as concurrent assertions, with a cover property for every transient-window
antecedent.

**It is not evaluated in this environment, and no result in RESULTS.md comes
from it.** Icarus has no concurrent assertions, and ModelSim ASE — the edition
bundled with Quartus Lite — parses them and then reports *"System Verilog
assertions are supported only in Questasim"*. `sim/modelsim.do` compiles and
elaborates the file, so it is proven to be valid SystemVerilog and structurally
correct against the design's ports, and that is the entire claim. Running it on
Questa, VCS or Xcelium is what would make it a checker.

---

## Continuous integration

Each layer is its own workflow, running on every push and pull request:

| Workflow | Runs | Needs a simulator | Wall clock |
|---|---|---|---|
| `model-check.yml` | encoding cross-check, Layer 0, SC oracle self-test | no | 7 s |
| `litmus.yml` | Layer 2 full 13-config sweep, then functional coverage | yes | 51 s |
| `mutation.yml` | Layer 3, all mutants, 4 configs each | yes | 110 s |

The whole thing is under two minutes wall clock, which is why none of it is
sampled down or moved to a nightly. Timings are from the first run on
`ubuntu-latest` with `iverilog` from apt; the generous `timeout-minutes` values
are headroom for a slower runner, not an expectation.

**Three workflows rather than three jobs in one**, because GitHub emits a status
badge per *workflow* — so this is what puts a separately-readable badge on each
layer, and gives each one its own run history. They answer different questions
and fail for different reasons, and "the protocol is correct", "the RTL
implements it" and "the environment can detect a bug" should be three visibly
distinct claims.

The cost is honest duplication: three checkouts, and `iverilog` installed twice.
That is a few seconds against a two-minute pipeline. What is deliberately *not*
done is chaining them — `model-check` is faster than the others by two orders of
magnitude, but making them wait on it would only serialise the run without
catching anything sooner.

Coverage lives inside `litmus.yml` rather than in a workflow of its own because
it has no meaning apart from the run it measures: a green coverage badge sitting
next to a red regression badge would be actively misleading.

Two of these are gates rather than reports, which is the point:

* **Coverage fails the build** on an uncovered required bin *or* on a hit to a
  protocol-illegal bin. The second case is a functional failure that no other
  check would notice.
* **Mutation fails the build on a single survivor.** There is no passing score
  below 11/11: a survivor is a hole in the verification, not a tolerable number.

The litmus job runs the **full** sweep rather than a subset. Trimming it would
be false economy — `R2_MI_GETM` is reachable from exactly one configuration, so
a shortened run would fail the coverage gate anyway, and correctly. The mutation
job does use a reduced 4-config sweep, because 11 mutants × 13 configurations is
~7,300 simulations for no additional signal; `mutate.py` runs the clean design
over the same reduced sweep first, so a kill still means "this environment
caught the mutant and passed the good design".

## Bugs found in the design under test

Not injected — found.

| Bug | Symptom | Found by |
|---|---|---|
| Store hit committing inside the snoop window | A store that hits a line in `M` on the same edge the bus latches that line's pre-store contents. The bus carried the old value away, the array kept the new one, and the `M`→`S` demotion one cycle later left two caches in `S` holding **different data** — with rule R3 having already written the stale copy back to memory. | Layer 1 `DV1`, then `DV2` and `VAL` |

The guard for this existed and covered `PH_SNP` only, which is the cycle the
snoop *commits*. The response is sampled a cycle earlier, in `PH_REQ`. Layer 0
could not have found it: in an atomic model there is no "same edge".

It also only appeared after the outcome-diversity fixes above — with the arbiter
locked into strict alternation, the two events could never coincide. A green
regression was hiding a real data-corruption bug behind a stimulus bug.

## Known coverage limits

* **`R2_MI_GETM` is covered, but by one pinned configuration.** A cache in `MI`
  snooped by a `GETM` is reachable and extremely narrow: the arbiter is fair, so
  a contender's `GETM` that is already waiting gets granted *before* the
  eviction starts and the window never opens. It requires the eviction decision
  to land in the single cycle between the grant and the snoop phase. Adding more
  contenders makes it strictly *worse* — they steal the line before core 0 can
  evict it, so no dirty eviction happens at all. A 60-seed sweep of the directed
  `EVICTRACE` test hit it once, and that configuration is pinned into the
  default sweep. It is covered, but it is covered by one point, and a design
  change that moves the window will uncover it — which the coverage report will
  say, rather than going quietly green.
* **`IRIW`, `QUAD` and `UPGRACE`** reach a minority of their legal outcomes
  (5/15, 7/15, 11/256). With four threads the legal set grows factorially while
  the DUT's reachable schedules are bounded by a 3-cycle atomic bus — most of
  those outcomes need reorderings this microarchitecture cannot produce. The
  numbers are reported rather than hidden; they are a property of the design,
  not a gap in the test list.

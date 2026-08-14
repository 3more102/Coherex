# Coherex — protocol specification

This is the document the RTL, the model checker and the checkers all implement.
Where they disagree, this file and `model/mesi_spec.py` are right and the RTL is
wrong; `mesi_spec.py` is the machine-readable version of everything below.

---

## 1. Cluster

Four in-order, blocking cores. One private, direct-mapped, write-back,
write-allocate L1 per core. One atomic snoop bus. One main memory.

| Parameter | Value | Note |
|---|---|---|
| `NCORE` | 4 | power of two; the arbiter's mask assumes it |
| `ADDR_W` | 10 | word address |
| `DATA_W` | 32 | |
| `WPL` | 2 | words per line, so the offset is `addr[0]` |
| `SETS` | 8 | index = `addr[3:1]` |
| `TAG_W` | 6 | tag = `addr[9:4]` |

A core issues one memory operation at a time and stalls until it is
acknowledged. There is no store buffer and no speculation, so the cluster owes
the programmer **Sequential Consistency** — see §6.

## 2. States

| Code | State | Data valid | Retains a copy after a snoop | Owns dirty |
|---|---|---|---|---|
| 0 | `I` | | | |
| 1 | `S` | ✓ | ✓ | |
| 2 | `E` | ✓ | ✓ | |
| 3 | `M` | ✓ | ✓ | ✓ |
| 4 | `IS` | | | |
| 5 | `IM` | | | |
| 6 | `SM` | ✓ | ✓ | |
| 7 | `MI` | ✓ | | ✓ |

`I/S/E/M` are stable. `IS/IM/SM/MI` are **transient**: the cache is in one of
them exactly while it has a bus request outstanding. They are the whole point of
the project — a coherence protocol is easy when transactions are atomic, and
every interesting bug lives in the window where they are not.

The three predicate columns are not decoration. Each is used verbatim by the
RTL, the checkers and the coverage model:

* **Data valid** (`HAS_DATA`) — the set the SWMR/EXCL checkers quantify over. A
  cache in `IS` holding no data cannot violate single-writer/multiple-reader.
* **Retains a copy** (`RETAINS_COPY`) — drives the bus `shared` signal, rule R4.
* **Owns dirty** (`OWNS_DIRTY`) — must supply data to a snooper.

Note `MI` retains **no** copy but **does** own dirty data. That asymmetry is
rule R4 and is easy to get wrong in both directions.

## 3. Bus

One transaction occupies the bus for three phases and runs to completion before
the next is granted:

| Phase | What happens |
|---|---|
| `PH_REQ` | command + address broadcast; snoopers drive their response **combinationally, from their pre-transition state** |
| `PH_SNP` | responses are latched; snoopers commit their state transitions |
| `PH_DAT` | line data and `shared` are returned; the requester commits |

Commands: `GETS`, `GETM`, `UPG`, `PUTM`.

**Arbitration is deliberately NOT atomic with the transaction.** A cache may
raise a request at any time and then sit transient while another cache owns the
bus. That is the window rules R1 and R2 exist for. Arbitration is round-robin;
fixed priority is a bug (`BUG_ARB_FIXED_PRIO`) because it starves high-numbered
cores.

## 4. The four rules

These are the ones that are easy to state and easy to get wrong.

**R1 — `SM` snooped by `GETM`/`UPG` becomes `IM`, and the pending `UPG` is
reissued as a `GETM`.**
A cache in `SM` asked for an upgrade because it held a valid `S` copy. If
somebody else takes ownership first, that copy is gone. Completing the upgrade
would install ownership over stale bytes, so the request must be converted into
one that actually fetches data. Changing the state without reissuing the command
is `BUG_SM_NO_DOWNGRADE`.

**R2 — `MI` snooped by anything supplies the dirty line AND cancels the pending
`PUTM`.**
The cache is evicting a dirty line and a snooper wants it. It must hand the data
over, and it must *not* go on to write the line back afterwards: by then the new
owner may have modified it, and the stale writeback would clobber that. Failing
to cancel is `BUG_MI_NO_CANCEL`; failing to supply is `BUG_MI_NO_SUPPLY`.

**R3 — a dirty supplier on `GETS` writes back to memory in the same
transaction.**
This is what makes the invariant "no cache in `{M, MI}` ⇒ memory is current"
hold, which is in turn what lets DV2 check memory at all. Skipping the flush is
`BUG_M_TO_S_NO_WB`.

**R4 — `shared` is asserted only by states that RETAIN a copy: `{S, E, M, SM}`.**
`MI` supplies data but does not claim sharing, because it is about to drop to
`I`. A cache in `E` that stays silent is `BUG_E_SHARED_SILENT`, and it ends with
two caches both believing they are exclusive.

## 5. Invariants

Checked continuously by `tb/coherence_checker.v` and exhaustively by
`model/mesi_model_check.py`.

| Name | Statement |
|---|---|
| **SWMR** | For any line, either one cache is in a writer state, or any number are readers — never both. |
| **EXCL** | If a cache is in `E` or `M`, no other cache holds valid data for that line. |
| **DV1** | Every cache holding valid data holds the value the golden model says the line has. |
| **DV2** | When no cache is in `{M, MI}`, main memory holds the golden value (this is R3, checked). |
| **NODL** | No deadlock: a cache with a request outstanding eventually completes. |
| **PROG** | Every core retires every operation in its program. |
| **VAL** | Every load returns the value the golden model has for that address at the moment of the ack. |

The golden model is maintained on **core acknowledgements**, not on bus
transactions. The cache commits the data write, the state change, the read data
and the ack on a single clock edge (critical-word forwarding), so the order of
acks observed at the core interface *is* the global memory order. That is what
makes a single-writer golden model well defined.

## 6. Memory model

The cluster implements **Sequential Consistency**. Every execution must be
explainable by some interleaving of the threads' operations that respects each
thread's program order.

Two independent checks are applied to every run (see `model/sc_oracle.py`):

1. **Outcome membership.** The set of SC-legal outcomes is enumerated
   exhaustively by DFS over `(pcs, memory, registers)`, and the DUT's final
   registers and memory must be a member. Black-box: it uses only the
   architectural result.
2. **Axiomatic acyclicity.** The DUT's own commit trace is rebuilt as an
   execution graph and `po ∪ rf ∪ co ∪ fr` must be acyclic — the standard
   axiomatic formulation of SC.

They are not redundant. (1) can pass on a run whose internal ordering was
incoherent but happened to land on a legal final state; (2) catches the ordering
directly but says nothing about whether the *values* were right. A bug has to
fool both.

`FENCE` is accepted by the assembler and is a no-op under SC. It exists so the
same test catalog can be re-pointed at a weaker model later without touching the
programs.

## 7. Encodings

Mirrored bit-for-bit between `rtl/coherex_defs.vh` and `model/mesi_spec.py`.

```
states    I=0  S=1  E=2  M=3  IS=4  IM=5  SM=6  MI=7
commands  NONE=0  GETS=1  GETM=2  UPG=3  PUTM=4
phases    IDLE=0  REQ=1  SNP=2  DAT=3
opcodes   NOP=0  LD=1  ST=2  FENCE=3  HALT=15
```

Program word: `{op[31:28], rd[27:24], addr[23:14], imm[13:0]}`.

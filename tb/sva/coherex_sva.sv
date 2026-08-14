//============================================================================
// Coherex - SystemVerilog assertion layer.
//
// The Verilog-2001 checkers in tb/coherence_checker.v and
// tb/bus_protocol_checker.v are the ones that run everywhere, including under
// Icarus, and they are what the regression depends on.  This module restates
// the protocol as concurrent assertions for simulators that support SVA.
//
// STATUS - stated exactly, because "has SVA" is easy to overclaim:
//   * Compiled and elaborated clean under ModelSim ASE 10.5b (sim/modelsim.do).
//   * NOT EVALUATED there.  ASE parses concurrent assertions and then reports
//     "vsim-8311: System Verilog assertions are supported only in Questasim",
//     so every property in this file is inert under ASE.  A green ASE run says
//     the assertions are syntactically and structurally valid, and nothing
//     more.
//   * Checking them for real needs Questa, VCS or Xcelium.  Until this file has
//     been run on one, treat the procedural checkers as the ones carrying the
//     verification and this file as a formal-ready restatement of the rules.
//
// The regression therefore does not depend on this module, and no result
// reported in docs/RESULTS.md comes from it.
//
// It is not a duplicate for its own sake.  The procedural checkers are written
// as "sample the world every cycle and compare"; these are written as temporal
// implications - "if X is true now, Y must be true in N cycles" - which is the
// form the transient-window rules R1 and R2 are actually stated in, and the
// form that a formal tool could take as-is.
//
// The cover properties matter as much as the assertions.  An assertion that
// never fires because its antecedent never happened is worth nothing, so every
// transient-window rule has a matching cover.
//
// Timing note, since every assertion here depends on it: the bus runs
// PH_REQ -> PH_SNP -> PH_DAT on consecutive cycles.  Snoop responses are
// combinational from PRE-transition state and are latched on the
// PH_REQ -> PH_SNP edge; snoopers commit their transitions on the
// PH_SNP -> PH_DAT edge.  So "the state that answered a snoop" is the state
// during PH_REQ, which is $past(..., 2) as of PH_DAT.
//============================================================================
`include "coherex_defs.vh"

module coherex_sva (
    input wire                            clk,
    input wire                            rst_n,
    input wire                            enable,

    input wire                            bus_active,
    input wire [`PH_W-1:0]                bus_phase,
    input wire [`CMD_W-1:0]               bus_cmd,
    input wire [`ADDR_W-1:0]              bus_addr,
    input wire [`SRC_W-1:0]               bus_src,
    input wire                            bus_shared,
    input wire                            dbg_multi_supply,

    input wire [`NCORE*`CMD_W-1:0]        dbg_pend,
    input wire [`NCORE*`SETS*`ST_W-1:0]   dbg_state,
    input wire [`NCORE*`SETS*`TAG_W-1:0]  dbg_tag
);

    wire [`IDX_W-1:0] b_idx = `A_IDX(bus_addr);
    wire [`TAG_W-1:0] b_tag = `A_TAG(bus_addr);

    function automatic [`ST_W-1:0] cst(input integer c, input integer s);
        cst = dbg_state[(c*`SETS + s)*`ST_W +: `ST_W];
    endfunction

    function automatic [`TAG_W-1:0] ctg(input integer c, input integer s);
        ctg = dbg_tag[(c*`SETS + s)*`TAG_W +: `TAG_W];
    endfunction

    function automatic [`CMD_W-1:0] pnd(input integer c);
        pnd = dbg_pend[c*`CMD_W +: `CMD_W];
    endfunction

    // Reset and the pre-start window are excluded: before the cores are
    // released nothing is driving the bus and every property is vacuous.
    wire active = rst_n && enable;

    default clocking cb @(posedge clk); endclocking
    default disable iff (!active);

    // -----------------------------------------------------------------
    // Bus protocol
    // -----------------------------------------------------------------
    // A transaction runs REQ -> SNP -> DAT -> IDLE with no stalls and no
    // re-entry.  Everything below relies on this shape being exact.
    ap_phase_req_snp: assert property
        (bus_active && bus_phase == `PH_REQ |=> bus_phase == `PH_SNP);
    ap_phase_snp_dat: assert property
        (bus_active && bus_phase == `PH_SNP |=> bus_phase == `PH_DAT);
    ap_phase_dat_idle: assert property
        (bus_active && bus_phase == `PH_DAT |=> bus_phase == `PH_IDLE);

    // Command, address and requester are latched at grant and may not move
    // while the transaction is in flight.  A snooper that answered on one
    // address and transitioned on another would corrupt an unrelated line.
    ap_cmd_stable: assert property
        (bus_active && bus_phase != `PH_DAT |=> $stable(bus_cmd));
    ap_addr_stable: assert property
        (bus_active && bus_phase != `PH_DAT |=> $stable(bus_addr));
    ap_src_stable: assert property
        (bus_active && bus_phase != `PH_DAT |=> $stable(bus_src));

    // SWMR guarantees at most one cache can own the line dirty, so at most one
    // can ever answer with data.
    ap_single_supplier: assert property (!dbg_multi_supply);

    // A cache only occupies a transient state while it has a request pending,
    // and only holds a request while transient.  Break this and the miss FSM
    // has lost track of its own transaction.
    genvar c, s, c2;
    generate
        for (c = 0; c < `NCORE; c = c + 1) begin : g_core
            wire transient = (cst(c, 0) > `ST_M) || (cst(c, 1) > `ST_M) ||
                             (cst(c, 2) > `ST_M) || (cst(c, 3) > `ST_M) ||
                             (cst(c, 4) > `ST_M) || (cst(c, 5) > `ST_M) ||
                             (cst(c, 6) > `ST_M) || (cst(c, 7) > `ST_M);
            ap_pend_implies_transient: assert property
                (pnd(c) != `CMD_NONE |-> transient);
        end
    endgenerate

    // -----------------------------------------------------------------
    // Rule R4 - `shared` is asserted only by states that RETAIN a copy
    // -----------------------------------------------------------------
    // Evaluated over the state during PH_REQ, which is two cycles before the
    // `shared` result is broadcast in PH_DAT.
    function automatic bit any_retains();
        int k;
        any_retains = 0;
        for (k = 0; k < `NCORE; k++)
            if (k[`SRC_W-1:0] != bus_src && ctg(k, b_idx) == b_tag &&
                `RETAINS(cst(k, b_idx)))
                any_retains = 1;
    endfunction

    ap_shared_has_retainer: assert property
        (bus_active && bus_phase == `PH_DAT && bus_shared |->
         $past(any_retains(), 2));

    // -----------------------------------------------------------------
    // Rules R1 and R2 - the transient windows
    // -----------------------------------------------------------------
    wire invalidating = (bus_cmd == `CMD_GETM) || (bus_cmd == `CMD_UPG);

    // The consequents below read cst(c, b_idx) one cycle after the antecedent.
    // That is sound because ap_addr_stable above independently proves bus_addr
    // does not move between PH_SNP and PH_DAT, so b_idx still selects the same
    // set.  If that assertion ever fails these become unreliable, which is the
    // right dependency order: the transport property is the more basic one.
    generate
        for (c = 0; c < `NCORE; c = c + 1) begin : g_rule
            // A genvar cannot be part-selected, so the core's bus id is a
            // localparam of the right width rather than c[`SRC_W-1:0].
            localparam [`SRC_W-1:0] CID = c;

            // Snoop qualification, evaluated during PH_SNP - still the
            // pre-transition state, since the commit lands on the next edge.
            wire snooped = bus_active && (bus_phase == `PH_SNP) &&
                           (CID != bus_src) && (ctg(c, b_idx) == b_tag) &&
                           (cst(c, b_idx) != `ST_I);
            wire [`ST_W-1:0] sst = cst(c, b_idx);

            // R1: SM snooped by an invalidating command must become IM AND
            // reissue as GETM.  Changing state without reissuing leaves an
            // UPG that will complete over data the cache no longer has.
            ap_r1_state: assert property
                (snooped && invalidating && sst == `ST_SM
                 |=> cst(c, b_idx) == `ST_IM);
            ap_r1_reissue: assert property
                (snooped && invalidating && sst == `ST_SM
                 |=> pnd(c) == `CMD_GETM);

            // R2: MI snooped by anything must drop to I AND cancel its PUTM.
            // Leaving the writeback armed clobbers the new owner's line.
            ap_r2_state: assert property
                (snooped && bus_cmd != `CMD_PUTM && sst == `ST_MI
                 |=> cst(c, b_idx) == `ST_I);
            ap_r2_cancel: assert property
                (snooped && bus_cmd != `CMD_PUTM && sst == `ST_MI
                 |=> pnd(c) == `CMD_NONE);

            // A sharer must not survive an invalidating snoop.
            ap_inv_kills_sharer: assert property
                (snooped && invalidating &&
                 (sst == `ST_S || sst == `ST_E || sst == `ST_M)
                 |=> cst(c, b_idx) == `ST_I);

            // The antecedents above are the entire point.  If these covers do
            // not hit, the assertions passed vacuously and proved nothing.
            cp_r1_window: cover property (snooped && invalidating && sst == `ST_SM);
            cp_r2_gets:   cover property (snooped && bus_cmd == `CMD_GETS &&
                                          sst == `ST_MI);
            cp_r2_getm:   cover property (snooped && invalidating && sst == `ST_MI);
        end
    endgenerate

    // -----------------------------------------------------------------
    // SWMR and EXCL, per set, per ordered pair
    // -----------------------------------------------------------------
    generate
        for (s = 0; s < `SETS; s = s + 1) begin : g_set
            for (c = 0; c < `NCORE; c = c + 1) begin : g_a
                for (c2 = c + 1; c2 < `NCORE; c2 = c2 + 1) begin : g_b
                    // Same line, both holding data: at most one may be a
                    // writer (SWMR), and neither may claim exclusivity (EXCL).
                    wire same = `HAS_DATA(cst(c, s)) && `HAS_DATA(cst(c2, s))
                                && (ctg(c, s) == ctg(c2, s));
                    ap_swmr: assert property
                        (!(same && (`WRITER(cst(c, s)) &&
                                    `WRITER(cst(c2, s)))));
                    ap_excl: assert property
                        (!(same && (cst(c, s) == `ST_E ||
                                    cst(c2, s) == `ST_E)));
                end
            end
        end
    endgenerate

endmodule

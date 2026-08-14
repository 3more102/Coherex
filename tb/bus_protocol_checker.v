//============================================================================
// Coherex Layer 1 - bus protocol and liveness checker.
//
// Separate from coherence_checker.v on purpose: these catch defects that leave
// the coherence invariants intact but break the transport or fairness.
// BUG_ARB_FIXED_PRIO, for example, produces perfectly coherent results and is
// only visible as a starved requester.
//============================================================================
`include "coherex_defs.vh"

module bus_protocol_checker #(
    parameter STARVE_LIMIT = 2000,    // cycles a request may wait for a grant
    // Grants to OTHER cores that a continuously-pending request may be
    // overtaken by.  Round-robin bounds this at NCORE-1: once the pointer has
    // swept past every other requester it must land on this one.  The limit is
    // NCORE rather than NCORE-1 so a legal worst case can never trip it.
    //
    // This is the check that catches unfairness, and it has to be counted in
    // GRANTS, not cycles.  STARVE_LIMIT is a cycle count, and with finite test
    // programs a starved core always gets served once the greedy core runs out
    // of instructions - well inside any cycle budget.  Fixed-priority
    // arbitration is therefore perfectly coherent, never deadlocks, and is
    // invisible to every other check in this project.
    parameter FAIR_LIMIT = `NCORE
) (
    input  wire                        clk,
    input  wire                        rst_n,
    input  wire                        enable,

    input  wire                        bus_active,
    input  wire [`PH_W-1:0]            bus_phase,
    input  wire [`CMD_W-1:0]           bus_cmd,
    input  wire [`ADDR_W-1:0]          bus_addr,
    input  wire [`SRC_W-1:0]           bus_src,
    input  wire                        dbg_multi_supply,

    input  wire [`NCORE*`CMD_W-1:0]    dbg_pend,
    input  wire [`NCORE*`SETS*`ST_W-1:0]  dbg_state,
    input  wire [`NCORE*`SETS*`TAG_W-1:0] dbg_tag,

    output reg  [31:0]                 err_count,
    output reg  [31:0]                 txn_seen
);

    reg [`PH_W-1:0] ph_q;
    reg [31:0] age  [0:`NCORE-1];
    reg [31:0] gnts [0:`NCORE-1];     // grants to others while this core waited
    integer c;

    // Rules R1 and R2 are checked DIRECTLY, one cycle after the snoop commits,
    // rather than by waiting for the corrupted data to show up somewhere.
    //
    // That distinction is not stylistic.  A cache that supplies from MI and
    // fails to cancel its PUTM only corrupts anything if the stale writeback
    // happens to land AFTER a correct one for the same line - otherwise the
    // new owner is still in M, memory is legitimately stale, and every data
    // comparison in the project stays green.  Mutation qualification is what
    // exposed that: BUG_MI_NO_CANCEL survived the entire regression, including
    // the configuration that opens the MI window, because the environment was
    // checking the rule's consequences instead of the rule.
    reg snp;
    reg [`NCORE-1:0] mi_snooped_q;    // was in MI and got snooped last cycle
    reg [`NCORE-1:0] sm_snooped_q;    // was in SM and got invalidated last cycle

    function [`CMD_W-1:0] pnd;
        input integer cc;
        pnd = dbg_pend[cc*`CMD_W +: `CMD_W];
    endfunction

    function [`ST_W-1:0] cst;
        input integer cc; input integer ss;
        cst = dbg_state[(cc*`SETS + ss)*`ST_W +: `ST_W];
    endfunction

    function [`TAG_W-1:0] ctg;
        input integer cc; input integer ss;
        ctg = dbg_tag[(cc*`SETS + ss)*`TAG_W +: `TAG_W];
    endfunction

    wire [`IDX_W-1:0] b_idx = `A_IDX(bus_addr);
    wire [`TAG_W-1:0] b_tag = `A_TAG(bus_addr);

    initial begin
        err_count = 32'd0;
        txn_seen  = 32'd0;
        ph_q      = `PH_IDLE;
        for (c = 0; c < `NCORE; c = c + 1) begin
            age[c]  = 32'd0;
            gnts[c] = 32'd0;
        end
        mi_snooped_q = {`NCORE{1'b0}};
        sm_snooped_q = {`NCORE{1'b0}};
        snp          = 1'b0;
    end

    always @(posedge clk) begin
        if (!rst_n) begin
            ph_q <= `PH_IDLE;
            for (c = 0; c < `NCORE; c = c + 1) begin
                age[c]  <= 32'd0;
                gnts[c] <= 32'd0;
            end
            mi_snooped_q <= {`NCORE{1'b0}};
            sm_snooped_q <= {`NCORE{1'b0}};
        end else begin
            ph_q <= bus_phase;

            if (enable) begin

                // ---- PH : legal phase sequence -------------------------
                case (ph_q)
                `PH_IDLE: if (bus_phase != `PH_IDLE && bus_phase != `PH_REQ) begin
                              err_count <= err_count + 32'd1;
                              $display("ERROR PH   t=%0t IDLE -> %0d", $time, bus_phase);
                          end
                `PH_REQ:  if (bus_phase != `PH_SNP) begin
                              err_count <= err_count + 32'd1;
                              $display("ERROR PH   t=%0t REQ -> %0d", $time, bus_phase);
                          end
                `PH_SNP:  if (bus_phase != `PH_DAT) begin
                              err_count <= err_count + 32'd1;
                              $display("ERROR PH   t=%0t SNP -> %0d", $time, bus_phase);
                          end
                `PH_DAT:  if (bus_phase != `PH_IDLE) begin
                              err_count <= err_count + 32'd1;
                              $display("ERROR PH   t=%0t DAT -> %0d", $time, bus_phase);
                          end
                endcase

                // ---- ACT : bus_active tracks the phase ------------------
                if (bus_active !== (bus_phase != `PH_IDLE)) begin
                    err_count <= err_count + 32'd1;
                    $display("ERROR ACT  t=%0t active=%0b phase=%0d", $time, bus_active, bus_phase);
                end

                // ---- SUP : SWMR implies at most one data supplier -------
                if (dbg_multi_supply) begin
                    err_count <= err_count + 32'd1;
                    $display("ERROR SUP  t=%0t more than one cache supplied data", $time);
                end

                // ---- GNT : the granted core must actually want the bus --
                if (bus_active && bus_phase == `PH_REQ) begin
                    txn_seen <= txn_seen + 32'd1;
                    if (bus_cmd == `CMD_NONE) begin
                        err_count <= err_count + 32'd1;
                        $display("ERROR GNT  t=%0t granted core%0d with CMD_NONE", $time, bus_src);
                    end
                end

                // ---- UPG : an upgrade may not race a dirty owner --------
                // The requester still holds S, so SWMR says nobody owns the
                // line dirty.  If one does, the upgrade is about to install a
                // line whose true value lives somewhere else.
                if (bus_active && bus_phase == `PH_REQ && bus_cmd == `CMD_UPG) begin
                    for (c = 0; c < `NCORE; c = c + 1) begin
                        if (c[`SRC_W-1:0] != bus_src && `WRITER(cst(c, b_idx)) &&
                            ctg(c, b_idx) == b_tag) begin
                            err_count <= err_count + 32'd1;
                            $display("ERROR UPG  t=%0t core%0d upgrading 0x%03h while core%0d owns it dirty",
                                     $time, bus_src, bus_addr, c);
                        end
                    end
                end

                // ---- R1 / R2 : the transient-window rules, checked direct
                // Sampled in PH_SNP, which still shows the pre-transition
                // state; the commit lands on the next edge, so the outcome is
                // checked one cycle later against the flags latched here.
                for (c = 0; c < `NCORE; c = c + 1) begin
                    snp = bus_active && (bus_phase == `PH_SNP) &&
                          (c[`SRC_W-1:0] != bus_src) &&
                          (ctg(c, b_idx) == b_tag) && (cst(c, b_idx) != `ST_I);

                    mi_snooped_q[c] <= snp && (bus_cmd != `CMD_PUTM) &&
                                       (cst(c, b_idx) == `ST_MI);
                    sm_snooped_q[c] <= snp && (cst(c, b_idx) == `ST_SM) &&
                                       ((bus_cmd == `CMD_GETM) ||
                                        (bus_cmd == `CMD_UPG));

                    // R2: the writeback must be cancelled outright.  Letting
                    // it proceed clobbers the line the snooper just took.
                    if (mi_snooped_q[c] && pnd(c) != `CMD_NONE) begin
                        err_count <= err_count + 32'd1;
                        $display("ERROR R2   t=%0t core%0d supplied from MI but kept pend=%0d (PUTM not cancelled)",
                                 $time, c, pnd(c));
                    end

                    // R1: the upgrade must be reissued as a GETM.  The S copy
                    // it assumed it had is gone, so completing the UPG would
                    // install ownership over stale bytes.
                    if (sm_snooped_q[c] && pnd(c) != `CMD_GETM) begin
                        err_count <= err_count + 32'd1;
                        $display("ERROR R1   t=%0t core%0d left SM with pend=%0d (expected GETM reissue)",
                                 $time, c, pnd(c));
                    end
                end

                // ---- STRV / FAIR : bounded wait for a grant --------------
                // Two different properties, deliberately kept apart.  STRV is
                // liveness: the request eventually completes.  FAIR is
                // fairness: it completes within a bounded number of OTHER
                // grants.  A design can satisfy the first and violate the
                // second, and fixed-priority arbitration is exactly that case.
                //
                // A pending request whose command changes (rule R1 reissues a
                // UPG as a GETM) is still the same continuous request and does
                // not reset either counter - only a grant or going idle does.
                for (c = 0; c < `NCORE; c = c + 1) begin
                    if (pnd(c) == `CMD_NONE) begin
                        age[c]  <= 32'd0;
                        gnts[c] <= 32'd0;
                    end else if (bus_active && bus_src == c[`SRC_W-1:0]) begin
                        age[c]  <= 32'd0;
                        gnts[c] <= 32'd0;
                    end else begin
                        age[c] <= age[c] + 32'd1;
                        if (age[c] == STARVE_LIMIT) begin
                            err_count <= err_count + 32'd1;
                            $display("ERROR STRV t=%0t core%0d waited %0d cycles for a grant (cmd=%0d)",
                                     $time, c, STARVE_LIMIT, pnd(c));
                        end
                        if (bus_active && bus_phase == `PH_REQ) begin
                            gnts[c] <= gnts[c] + 32'd1;
                            if (gnts[c] == FAIR_LIMIT) begin
                                err_count <= err_count + 32'd1;
                                $display("ERROR FAIR t=%0t core%0d overtaken by %0d grants while pending (cmd=%0d)",
                                         $time, c, FAIR_LIMIT, pnd(c));
                            end
                        end
                    end
                end

            end
        end
    end

endmodule

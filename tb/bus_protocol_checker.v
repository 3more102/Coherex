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
    parameter STARVE_LIMIT = 2000     // cycles a request may wait for a grant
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
    reg [31:0] age [0:`NCORE-1];
    integer c;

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
        for (c = 0; c < `NCORE; c = c + 1) age[c] = 32'd0;
    end

    always @(posedge clk) begin
        if (!rst_n) begin
            ph_q <= `PH_IDLE;
            for (c = 0; c < `NCORE; c = c + 1) age[c] <= 32'd0;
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

                // ---- STARVE : bounded wait for a grant ------------------
                for (c = 0; c < `NCORE; c = c + 1) begin
                    if (pnd(c) == `CMD_NONE) begin
                        age[c] <= 32'd0;
                    end else if (bus_active && bus_src == c[`SRC_W-1:0]) begin
                        age[c] <= 32'd0;
                    end else begin
                        age[c] <= age[c] + 32'd1;
                        if (age[c] == STARVE_LIMIT) begin
                            err_count <= err_count + 32'd1;
                            $display("ERROR STRV t=%0t core%0d waited %0d cycles for a grant (cmd=%0d)",
                                     $time, c, STARVE_LIMIT, pnd(c));
                        end
                    end
                end

            end
        end
    end

endmodule

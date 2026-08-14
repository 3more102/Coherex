//============================================================================
// Coherex - write-back, write-allocate, direct-mapped L1 with a snoopy MESI
// coherence controller.
//
// Implements the state table in model/mesi_spec.py.  Stable states are
// I/S/E/M; the transient states IS/IM/SM/MI exist while this cache has a bus
// request outstanding.  Because the bus is atomic but *arbitration* is not,
// a snoop can land on this cache while it is transient - that window is where
// rules R1 and R2 below live, and where real coherence bugs hide.
//
//   R1  SM snooped by GETM/UPG  -> state becomes IM and the pending UPG is
//       REISSUED AS A GETM.  We lost the S copy the upgrade assumed we had,
//       so upgrading without a data fetch would install stale bytes.
//   R2  MI snooped by anything  -> supply the dirty line and CANCEL the PUTM.
//       Letting the writeback proceed would clobber the new owner's line.
//
// Bug-injection: each `ifdef BUG_* selects one realistic defect from the
// catalog in model/mesi_spec.py, used by the mutation-qualification flow.
//============================================================================
`include "coherex_defs.vh"

module mesi_l1_cache #(
    parameter ID = 0
) (
    input  wire                    clk,
    input  wire                    rst_n,

    // ---- Core (processor) interface -----------------------------------
    input  wire                    core_req,
    input  wire                    core_we,
    input  wire [`ADDR_W-1:0]      core_addr,
    input  wire [`DATA_W-1:0]      core_wdata,
    output reg                     core_ack,
    output reg  [`DATA_W-1:0]      core_rdata,

    // ---- Bus request side ---------------------------------------------
    output wire                    bus_req,
    output wire [`CMD_W-1:0]       bus_req_cmd,
    output wire [`ADDR_W-1:0]      bus_req_addr,
    output wire [`LINE_W-1:0]      bus_req_data,   // dirty line for PUTM

    // ---- Bus broadcast ------------------------------------------------
    input  wire                    bus_active,
    input  wire [`PH_W-1:0]        bus_phase,
    input  wire [`CMD_W-1:0]       bus_cmd,
    input  wire [`ADDR_W-1:0]      bus_addr,
    input  wire [`SRC_W-1:0]       bus_src,
    input  wire                    bus_shared,
    input  wire [`LINE_W-1:0]      bus_data,

    // ---- Snoop response (combinational, sampled in PH_REQ) ------------
    output wire                    snp_shared,
    output wire                    snp_supply,
    output wire [`LINE_W-1:0]      snp_data,

    // ---- Verification exports (read by tb/coherence_checker.v) --------
    output wire [`SETS*`ST_W-1:0]  dbg_state,
    output wire [`SETS*`TAG_W-1:0] dbg_tag,
    output wire [`SETS*`LINE_W-1:0] dbg_data,
    output wire [`CMD_W-1:0]       dbg_pend
);

    // ---- Tag / state / data arrays ------------------------------------
    reg [`ST_W-1:0]   st [0:`SETS-1];
    reg [`TAG_W-1:0]  tg [0:`SETS-1];
    reg [`LINE_W-1:0] dl [0:`SETS-1];

    // ---- Outstanding bus request --------------------------------------
    reg [`CMD_W-1:0]  pend;
    reg [`ADDR_W-1:0] pend_addr;      // PUTM carries the VICTIM's address

    // ---- Miss FSM ------------------------------------------------------
    localparam C_IDLE = 2'd0,
               C_WB   = 2'd1,         // waiting for our PUTM
               C_FILL = 2'd2;         // waiting for our GETS/GETM/UPG
    reg [1:0] fsm;

    integer i;

    // ---- Word select / insert (WPL == 2) -------------------------------
    function [`DATA_W-1:0] wsel;
        input [`LINE_W-1:0] line;
        input               off;
        begin
            wsel = off ? line[63:32] : line[31:0];
        end
    endfunction

    function [`LINE_W-1:0] wins;
        input [`LINE_W-1:0] line;
        input               off;
        input [`DATA_W-1:0] w;
        begin
            wins = off ? {w, line[31:0]} : {line[63:32], w};
        end
    endfunction

    // ---- Address decode -------------------------------------------------
    wire [`IDX_W-1:0] c_idx = `A_IDX(core_addr);
    wire [`TAG_W-1:0] c_tag = `A_TAG(core_addr);
    wire              c_off = `A_OFF(core_addr);
    wire [`ST_W-1:0]  c_st  = st[c_idx];
    wire              c_hit = (tg[c_idx] == c_tag);

    wire [`IDX_W-1:0] s_idx = `A_IDX(bus_addr);
    wire [`TAG_W-1:0] s_tag = `A_TAG(bus_addr);
    wire [`ST_W-1:0]  s_st  = st[s_idx];

    wire [`IDX_W-1:0] p_idx = `A_IDX(pend_addr);
    wire              p_off = `A_OFF(pend_addr);

    // ---- Snoop qualification -------------------------------------------
    // We never snoop our own transaction.  A line in I is invisible to snoops.
    wire snoop_hit = bus_active && (bus_src != ID[`SRC_W-1:0]) &&
                     (tg[s_idx] == s_tag) && (s_st != `ST_I);

    wire snoop_commit = snoop_hit && (bus_phase == `PH_SNP);

    // ---- Snoop response --------------------------------------------------
    // `shared` is driven only by states that RETAIN a copy (rule R4): MI is
    // about to drop to I, so it supplies data but does not claim sharing.
    wire snp_qual = snoop_hit && (bus_cmd != `CMD_PUTM);

`ifdef BUG_E_SHARED_SILENT
    assign snp_shared = snp_qual && `RETAINS(s_st) && !(s_st == `ST_E);
`else
    assign snp_shared = snp_qual && `RETAINS(s_st);
`endif

`ifdef BUG_MI_NO_SUPPLY
    assign snp_supply = snp_qual && `OWNS(s_st) && (s_st != `ST_MI);
`elsif BUG_M_TO_S_NO_WB
    // M downgrades on GETS without flushing, so memory is never refreshed.
    assign snp_supply = snp_qual && `OWNS(s_st) &&
                        !((s_st == `ST_M) && (bus_cmd == `CMD_GETS));
`else
    assign snp_supply = snp_qual && `OWNS(s_st);
`endif

    assign snp_data = dl[s_idx];

    // ---- Bus request drive -----------------------------------------------
    assign bus_req      = (pend != `CMD_NONE);
    assign bus_req_cmd  = pend;
    assign bus_req_addr = pend_addr;
    assign bus_req_data = dl[p_idx];

    // ---- Requester completion qualifier ----------------------------------
    wire my_done = bus_active && (bus_phase == `PH_DAT) &&
                   (bus_src == ID[`SRC_W-1:0]) && (pend != `CMD_NONE);

    // Hold the core off for the whole snoop window on this set, not just the
    // commit edge.
    //
    // snp_data is combinational off dl[], and the bus latches it on the
    // PH_REQ -> PH_SNP edge.  A store that hits this line on that same edge
    // therefore lets the bus carry away the PRE-store contents while the array
    // keeps the post-store value; one cycle later the snoop demotes M -> S and
    // the two caches sit in S holding different data - and rule R3 has already
    // written the stale copy back to memory.  The line is frozen from the
    // cycle its response is sampled until the cycle the transition lands.
    wire core_stall = snoop_hit && (s_idx == c_idx) &&
                      ((bus_phase == `PH_REQ) || (bus_phase == `PH_SNP));

    // ======================================================================
    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            for (i = 0; i < `SETS; i = i + 1) begin
                st[i] <= `ST_I;
                tg[i] <= {`TAG_W{1'b0}};
                dl[i] <= {`LINE_W{1'b0}};
            end
            pend       <= `CMD_NONE;
            pend_addr  <= {`ADDR_W{1'b0}};
            fsm        <= C_IDLE;
            core_ack   <= 1'b0;
            core_rdata <= {`DATA_W{1'b0}};
        end else begin
            core_ack <= 1'b0;

            // ---------------------------------------------------------------
            // 1. Snoop commit (end of PH_SNP)
            // ---------------------------------------------------------------
            if (snoop_commit) begin
                case (bus_cmd)
                `CMD_GETS: begin
                    case (s_st)
                    `ST_S:  ;                                  // stay S
                    `ST_E:  st[s_idx] <= `ST_S;                 // clean downgrade
                    `ST_M:  st[s_idx] <= `ST_S;                 // bus flushes to mem
                    `ST_SM: ;                                   // keeps a valid S copy
                    `ST_MI: begin                               // R2
                        st[s_idx] <= `ST_I;
`ifndef BUG_MI_NO_CANCEL
                        pend      <= `CMD_NONE;
`endif
                    end
                    default: ;                                  // IS / IM: no data yet
                    endcase
                end

                `CMD_GETM, `CMD_UPG: begin
                    case (s_st)
`ifdef BUG_S_NO_INV_ON_GETM
                    `ST_S:  ;                                   // BUG: sharer survives
`else
  `ifdef BUG_UPG_NO_INV
                    `ST_S:  if (bus_cmd != `CMD_UPG) st[s_idx] <= `ST_I;
  `else
                    `ST_S:  st[s_idx] <= `ST_I;
  `endif
`endif
`ifdef BUG_UPG_NO_INV
                    `ST_E:  if (bus_cmd != `CMD_UPG) st[s_idx] <= `ST_I;
`else
                    `ST_E:  st[s_idx] <= `ST_I;
`endif
                    `ST_M:  st[s_idx] <= `ST_I;                 // supplies to new owner
`ifdef BUG_SM_NO_DOWNGRADE
                    `ST_SM: ;                                   // BUG: keeps stale UPG
`else
                    `ST_SM: begin                               // R1
                        st[s_idx] <= `ST_IM;
                        pend      <= `CMD_GETM;
                    end
`endif
                    `ST_MI: begin                               // R2
                        st[s_idx] <= `ST_I;
`ifndef BUG_MI_NO_CANCEL
                        pend      <= `CMD_NONE;
`endif
                    end
                    default: ;                                  // IS / IM
                    endcase
                end

                default: ;                                      // PUTM is not snooped
                endcase
            end

            // ---------------------------------------------------------------
            // 2. Our own transaction completing (PH_DAT)
            //
            // The fill installs the line, merges the store and acks the core
            // on ONE edge (critical-word forwarding).  Splitting those across
            // cycles would leave the array holding a value the core has not
            // been told about yet, and no external checker could then say when
            // the store became architecturally visible.  Here the data write,
            // the state change and the ack are simultaneous, so the ack order
            // observed at the core interface IS the global memory order.
            // ---------------------------------------------------------------
            if (my_done) begin
                case (pend)
                `CMD_GETS: begin
`ifdef BUG_GETS_ALWAYS_E
                    st[p_idx] <= `ST_E;
`else
                    st[p_idx] <= bus_shared ? `ST_S : `ST_E;
`endif
                    dl[p_idx]  <= bus_data;
                    core_rdata <= wsel(bus_data, p_off);
                    core_ack   <= 1'b1;
                    pend       <= `CMD_NONE;
                    fsm        <= C_IDLE;
                end
                `CMD_GETM: begin
                    st[p_idx] <= `ST_M;
                    dl[p_idx] <= wins(bus_data, p_off, core_wdata);
                    core_ack  <= 1'b1;
                    pend      <= `CMD_NONE;
                    fsm       <= C_IDLE;
                end
                `CMD_UPG: begin
                    st[p_idx] <= `ST_M;
                    dl[p_idx] <= wins(dl[p_idx], p_off, core_wdata);
                    core_ack  <= 1'b1;
                    pend      <= `CMD_NONE;
                    fsm       <= C_IDLE;
                end
                `CMD_PUTM: begin
                    // An eviction acks nobody: the core's request is still
                    // pending and reruns from C_IDLE against the freed frame.
                    st[p_idx] <= `ST_I;
                    pend      <= `CMD_NONE;
                end
                default: pend <= `CMD_NONE;
                endcase
            end

            // ---------------------------------------------------------------
            // 3. Miss FSM
            // ---------------------------------------------------------------
            case (fsm)

            C_IDLE: if (core_req && !core_ack && !core_stall) begin
                if (c_st == `ST_I) begin
                    // Allocate the frame and go get the line.
                    tg[c_idx]  <= c_tag;
                    st[c_idx]  <= core_we ? `ST_IM : `ST_IS;
                    pend       <= core_we ? `CMD_GETM : `CMD_GETS;
                    pend_addr  <= core_addr;
                    fsm        <= C_FILL;
                end else if (!c_hit) begin
                    // Conflict miss: free the frame first.
                    if (c_st == `ST_M) begin
`ifdef BUG_NO_WB_ON_EVICT
                        st[c_idx] <= `ST_I;                     // BUG: lost write
`else
                        st[c_idx] <= `ST_MI;
                        pend      <= `CMD_PUTM;
                        pend_addr <= {tg[c_idx], c_idx, 1'b0};
                        fsm       <= C_WB;
`endif
                    end else begin
                        st[c_idx] <= `ST_I;                     // silent drop of S/E
                    end
                end else if (!core_we) begin
                    core_rdata <= wsel(dl[c_idx], c_off);       // read hit
                    core_ack   <= 1'b1;
                end else begin
                    case (c_st)
                    `ST_M: begin
                        dl[c_idx] <= wins(dl[c_idx], c_off, core_wdata);
                        core_ack  <= 1'b1;
                    end
                    `ST_E: begin                                // silent E -> M
                        st[c_idx] <= `ST_M;
                        dl[c_idx] <= wins(dl[c_idx], c_off, core_wdata);
                        core_ack  <= 1'b1;
                    end
                    default: begin                              // S: needs an upgrade
                        st[c_idx] <= `ST_SM;
                        pend      <= `CMD_UPG;
                        pend_addr <= core_addr;
                        fsm       <= C_FILL;
                    end
                    endcase
                end
            end

            C_WB: begin
                // Either the PUTM completed, or a snoop cancelled it (R2).
                if (pend == `CMD_NONE) fsm <= C_IDLE;
            end

            C_FILL: ;   // left by the my_done block above.  An SM->IM
                        // conversion keeps pend non-zero (rule R1), so we stay
                        // here until the reissued GETM actually completes.

            endcase
        end
    end

    // ---- Verification exports --------------------------------------------
    genvar g;
    generate
        for (g = 0; g < `SETS; g = g + 1) begin : g_dbg
            assign dbg_state[g*`ST_W   +: `ST_W]   = st[g];
            assign dbg_tag  [g*`TAG_W  +: `TAG_W]  = tg[g];
            assign dbg_data [g*`LINE_W +: `LINE_W] = dl[g];
        end
    endgenerate
    assign dbg_pend = pend;

endmodule

//============================================================================
// Coherex - atomic snoopy coherence bus with round-robin arbitration.
//
// One transaction occupies the bus for three phases and runs to completion
// before the next is granted:
//
//   PH_REQ   command + address broadcast; snoopers drive their response
//            combinationally from their PRE-transition state
//   PH_SNP   responses latched; snoopers commit their state transition
//   PH_DAT   line data + `shared` returned; the requester commits
//
// Arbitration is NOT atomic with the transaction: caches may raise a request
// at any time and sit transient while somebody else owns the bus.  That is
// deliberate - it is the window that exercises rules R1/R2 in the cache.
//
// Rule R3 lives here: whenever a dirty owner supplies data for a GETS, the
// bus writes that line back to memory in the same transaction, so
// "no cache in {M,MI}" always implies memory is up to date.
//============================================================================
`include "coherex_defs.vh"

module coherence_bus (
    input  wire                        clk,
    input  wire                        rst_n,

    // ---- Per-cache request side (flattened) ---------------------------
    input  wire [`NCORE-1:0]           req,
    input  wire [`NCORE*`CMD_W-1:0]    req_cmd,
    input  wire [`NCORE*`ADDR_W-1:0]   req_addr,
    input  wire [`NCORE*`LINE_W-1:0]   req_data,

    // ---- Per-cache snoop responses (flattened) ------------------------
    input  wire [`NCORE-1:0]           snp_shared,
    input  wire [`NCORE-1:0]           snp_supply,
    input  wire [`NCORE*`LINE_W-1:0]   snp_data,

    // ---- Broadcast ----------------------------------------------------
    output reg                         bus_active,
    output reg  [`PH_W-1:0]            bus_phase,
    output reg  [`CMD_W-1:0]           bus_cmd,
    output reg  [`ADDR_W-1:0]          bus_addr,
    output reg  [`SRC_W-1:0]           bus_src,
    output wire                        bus_shared,
    output wire [`LINE_W-1:0]          bus_data,

    // ---- Main memory --------------------------------------------------
    output wire [`ADDR_W-1:0]          mem_addr,
    output wire                        mem_we,
    output wire [`LINE_W-1:0]          mem_wdata,
    input  wire [`LINE_W-1:0]          mem_rdata,

    // ---- Verification exports ------------------------------------------
    output wire                        dbg_multi_supply,
    // Whether this transaction's data came from a cache rather than from
    // memory.  Cache-to-cache transfer and a memory fill are different paths
    // through the design and each has its own bugs, so coverage has to be able
    // to tell them apart.
    output wire                        dbg_supplied,
    output reg  [31:0]                 dbg_txn_count
);

    localparam [`SRC_W-1:0] MASK = `NCORE - 1;   // NCORE is a power of two

    reg  [`SRC_W-1:0]  rr_ptr;         // round-robin pointer
    reg  [`LINE_W-1:0] t_wdata;        // latched PUTM payload
    reg                r_shared;       // latched OR of snoop `shared`
    reg                r_supply;       // latched OR of snoop `supply`
    reg  [`LINE_W-1:0] r_data;         // latched supplier line

    integer k;
    reg [`SRC_W-1:0] win;
    reg              win_v;
    reg [`SRC_W-1:0] cand;

    // ---- Round-robin arbitration ---------------------------------------
    always @* begin
        win   = {`SRC_W{1'b0}};
        win_v = 1'b0;
        for (k = 0; k < `NCORE; k = k + 1) begin
`ifdef BUG_ARB_FIXED_PRIO
            cand = k[`SRC_W-1:0];                       // BUG: starves high IDs
`else
            cand = (rr_ptr + k[`SRC_W-1:0]) & MASK;
`endif
            if (!win_v && req[cand]) begin
                win   = cand;
                win_v = 1'b1;
            end
        end
    end

    // ---- Snoop response aggregation (excluding the requester) ----------
    // SWMR guarantees at most one supplier; dbg_multi_supply flags a design
    // that has broken that guarantee so the bus checker can catch it.
    reg              a_shared;
    reg              a_supply;
    reg  [`LINE_W-1:0] a_data;
    reg  [2:0]       n_supply;

    always @* begin
        a_shared = 1'b0;
        a_supply = 1'b0;
        a_data   = {`LINE_W{1'b0}};
        n_supply = 3'd0;
        for (k = 0; k < `NCORE; k = k + 1) begin
            if (k[`SRC_W-1:0] != bus_src) begin
                if (snp_shared[k]) a_shared = 1'b1;
                if (snp_supply[k]) begin
                    n_supply = n_supply + 3'd1;
                    if (!a_supply) begin               // lowest index wins
                        a_supply = 1'b1;
                        a_data   = snp_data[k*`LINE_W +: `LINE_W];
                    end
                end
            end
        end
    end

    assign dbg_multi_supply = bus_active && (bus_phase == `PH_REQ) && (n_supply > 3'd1);
    // Taken from r_supply, not from a_supply: r_supply is the latched decision
    // that actually drives the data mux below, so the coverage bin records what
    // the transaction did rather than what the snoop responses offered.
    assign dbg_supplied     = r_supply;

    // ---- Data return -----------------------------------------------------
    assign bus_shared = r_shared;
`ifdef BUG_SNOOP_STALE_SEL
    // BUG: memory always wins the data mux, so a line owned dirty in another
    // cache is returned with its pre-write contents.
    assign bus_data = mem_rdata;
`else
    assign bus_data = r_supply ? r_data : mem_rdata;
`endif

    // ---- Memory port ------------------------------------------------------
    assign mem_addr  = bus_addr;
    // PUTM stores the victim; a dirty GETS supplier is flushed here (rule R3).
    assign mem_we    = bus_active && (bus_phase == `PH_DAT) &&
                       ((bus_cmd == `CMD_PUTM) ||
                        ((bus_cmd == `CMD_GETS) && r_supply));
    assign mem_wdata = (bus_cmd == `CMD_PUTM) ? t_wdata : r_data;

    // ======================================================================
    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            bus_active    <= 1'b0;
            bus_phase     <= `PH_IDLE;
            bus_cmd       <= `CMD_NONE;
            bus_addr      <= {`ADDR_W{1'b0}};
            bus_src       <= {`SRC_W{1'b0}};
            rr_ptr        <= {`SRC_W{1'b0}};
            t_wdata       <= {`LINE_W{1'b0}};
            r_shared      <= 1'b0;
            r_supply      <= 1'b0;
            r_data        <= {`LINE_W{1'b0}};
            dbg_txn_count <= 32'd0;
        end else begin
            case (bus_phase)

            `PH_IDLE: begin
                bus_active <= 1'b0;
                if (win_v) begin
                    bus_active <= 1'b1;
                    bus_phase  <= `PH_REQ;
                    bus_src    <= win;
                    bus_cmd    <= req_cmd [win*`CMD_W  +: `CMD_W];
                    bus_addr   <= req_addr[win*`ADDR_W +: `ADDR_W];
                    t_wdata    <= req_data[win*`LINE_W +: `LINE_W];
                    rr_ptr     <= (win + 1'b1) & MASK;
                end
            end

            `PH_REQ: begin
                // Latch the snoop responses evaluated from pre-transition state.
                r_shared  <= a_shared;
                r_supply  <= a_supply;
                r_data    <= a_data;
                bus_phase <= `PH_SNP;
            end

            `PH_SNP: begin
                // Snoopers commit their transitions this cycle.
                bus_phase <= `PH_DAT;
            end

            `PH_DAT: begin
                // Requester commits this cycle; memory write (if any) lands.
                bus_phase     <= `PH_IDLE;
                bus_active    <= 1'b0;
                bus_cmd       <= `CMD_NONE;
                dbg_txn_count <= dbg_txn_count + 32'd1;
            end

            endcase
        end
    end

endmodule

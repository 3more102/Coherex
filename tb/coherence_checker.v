//============================================================================
// Coherex Layer 1 - coherence invariant checker.
//
// Four independent checks run against the RTL cluster:
//
//  VAL   Every load returns the value of the most recent globally-ordered
//        store to that address.  A golden memory is updated on each store's
//        ack; because the bus serialises ownership transfer, a conflicting
//        load and store can never ack in the same cycle, so ack order IS the
//        global order.  This single check is the strongest one in the file.
//
//  SWMR  Per line, at most one cache may hold it in a writer state {M,MI},
//        and while one does no other cache may retain a readable copy.
//
//  EXCL  A line held in E exists in no other cache.
//
//  DV1   Every cache line holding valid data holds the golden value.
//        Compared against a one-cycle-delayed snapshot of the DUT so that the
//        cache's data write and the golden update line up in time.
//
//  DV2   Main memory matches golden for every line no cache owns dirty.
//        Swept at end of test (final_sweep), which is exactly what catches a
//        dropped writeback: the lost value never comes back.
//============================================================================
`include "coherex_defs.vh"

module coherence_checker (
    input  wire                            clk,
    input  wire                            rst_n,
    input  wire                            enable,

    // ---- Core interfaces -----------------------------------------------
    input  wire [`NCORE-1:0]               core_req,
    input  wire [`NCORE-1:0]               core_we,
    input  wire [`NCORE*`ADDR_W-1:0]       core_addr,
    input  wire [`NCORE*`DATA_W-1:0]       core_wdata,
    input  wire [`NCORE-1:0]               core_ack,
    input  wire [`NCORE*`DATA_W-1:0]       core_rdata,

    // ---- Cluster state exports ------------------------------------------
    input  wire [`NCORE*`SETS*`ST_W-1:0]   dbg_state,
    input  wire [`NCORE*`SETS*`TAG_W-1:0]  dbg_tag,
    input  wire [`NCORE*`SETS*`LINE_W-1:0] dbg_data,

    // ---- Memory debug port ------------------------------------------------
    output reg  [`ADDR_W-1:0]              dbg_mem_addr,
    input  wire [`LINE_W-1:0]              dbg_mem_rdata,

    output reg  [31:0]                     err_count,
    output reg  [31:0]                     chk_count
);

    reg [`DATA_W-1:0] golden [0:(1<<`ADDR_W)-1];

    // One-cycle-delayed snapshot, used only by DV1 (see header).
    reg [`NCORE*`SETS*`ST_W-1:0]   q_state;
    reg [`NCORE*`SETS*`TAG_W-1:0]  q_tag;
    reg [`NCORE*`SETS*`LINE_W-1:0] q_data;
    reg                            q_valid;

    integer a, c, c2, s, w;

    // ---- Flattened-vector accessors --------------------------------------
    function [`ST_W-1:0] cst;
        input integer cc; input integer ss;
        cst = dbg_state[(cc*`SETS + ss)*`ST_W +: `ST_W];
    endfunction

    function [`TAG_W-1:0] ctg;
        input integer cc; input integer ss;
        ctg = dbg_tag[(cc*`SETS + ss)*`TAG_W +: `TAG_W];
    endfunction

    function [`ST_W-1:0] qst;
        input integer cc; input integer ss;
        qst = q_state[(cc*`SETS + ss)*`ST_W +: `ST_W];
    endfunction

    function [`TAG_W-1:0] qtg;
        input integer cc; input integer ss;
        qtg = q_tag[(cc*`SETS + ss)*`TAG_W +: `TAG_W];
    endfunction

    function [`DATA_W-1:0] qword;
        input integer cc; input integer ss; input integer ww;
        qword = q_data[((cc*`SETS + ss)*`WPL + ww)*`DATA_W +: `DATA_W];
    endfunction

    function [`DATA_W-1:0] memword;
        input [`LINE_W-1:0] line; input integer ww;
        memword = ww ? line[63:32] : line[31:0];
    endfunction

    function [`ADDR_W-1:0] mkaddr;             // {tag, index, word}
        input [`TAG_W-1:0] t; input integer ss; input integer ww;
        mkaddr = {t, ss[`IDX_W-1:0], ww[`OFF_W-1:0]};
    endfunction

    function [`DATA_W-1:0] core_w;
        input integer cc;
        core_w = core_wdata[cc*`DATA_W +: `DATA_W];
    endfunction

    function [`DATA_W-1:0] core_r;
        input integer cc;
        core_r = core_rdata[cc*`DATA_W +: `DATA_W];
    endfunction

    function [`ADDR_W-1:0] core_a;
        input integer cc;
        core_a = core_addr[cc*`ADDR_W +: `ADDR_W];
    endfunction

    initial begin
        for (a = 0; a < (1<<`ADDR_W); a = a + 1) golden[a] = {`DATA_W{1'b0}};
        dbg_mem_addr = {`ADDR_W{1'b0}};
        err_count    = 32'd0;
        chk_count    = 32'd0;
        q_valid      = 1'b0;
    end

    // ======================================================================
    always @(posedge clk) begin
        if (!rst_n) begin
            q_valid <= 1'b0;
        end else begin
            q_state <= dbg_state;
            q_tag   <= dbg_tag;
            q_data  <= dbg_data;
            q_valid <= 1'b1;

            if (enable) begin

                // ---- VAL : load values, and golden update on stores --------
                for (c = 0; c < `NCORE; c = c + 1) begin
                    if (core_ack[c]) begin
                        chk_count <= chk_count + 32'd1;
                        if (core_we[c]) begin
                            golden[core_a(c)] <= core_w(c);
                        end else if (core_r(c) !== golden[core_a(c)]) begin
                            err_count <= err_count + 32'd1;
                            $display("ERROR VAL  t=%0t core%0d LD addr=0x%03h got=0x%08h exp=0x%08h",
                                     $time, c, core_a(c), core_r(c), golden[core_a(c)]);
                        end
                    end
                end

                // ---- SWMR / EXCL : structural, every cycle ------------------
                // Only caches that actually hold the line take part.  IS and IM
                // are "I with a request outstanding": they own nothing, and a
                // sharer coexisting with them is not a violation, it is the
                // normal state of affairs right up until the snoop lands.
                for (s = 0; s < `SETS; s = s + 1) begin
                    for (c = 0; c < `NCORE; c = c + 1) begin
                        for (c2 = c + 1; c2 < `NCORE; c2 = c2 + 1) begin
                            if (`HAS_DATA(cst(c, s)) && `HAS_DATA(cst(c2, s)) &&
                                ctg(c, s) == ctg(c2, s)) begin

                                if ((`WRITER(cst(c, s)) &&
                                     (`RETAINS(cst(c2, s)) || `WRITER(cst(c2, s)))) ||
                                    (`WRITER(cst(c2, s)) &&
                                     (`RETAINS(cst(c, s)) || `WRITER(cst(c, s))))) begin
                                    err_count <= err_count + 32'd1;
                                    $display("ERROR SWMR t=%0t set=%0d tag=0x%02h core%0d=%0d core%0d=%0d",
                                             $time, s, ctg(c, s), c, cst(c, s), c2, cst(c2, s));
                                end

                                if ((cst(c, s) == `ST_E) || (cst(c2, s) == `ST_E)) begin
                                    err_count <= err_count + 32'd1;
                                    $display("ERROR EXCL t=%0t set=%0d tag=0x%02h core%0d=%0d core%0d=%0d",
                                             $time, s, ctg(c, s), c, cst(c, s), c2, cst(c2, s));
                                end
                            end
                        end
                    end
                end

                // ---- DV1 : cached data vs golden ----------------------------
                if (q_valid) begin
                    for (c = 0; c < `NCORE; c = c + 1) begin
                        for (s = 0; s < `SETS; s = s + 1) begin
                            if (`HAS_DATA(qst(c, s))) begin
                                for (w = 0; w < `WPL; w = w + 1) begin
                                    if (qword(c, s, w) !== golden[mkaddr(qtg(c, s), s, w)]) begin
                                        err_count <= err_count + 32'd1;
                                        $display("ERROR DV1  t=%0t core%0d set=%0d st=%0d addr=0x%03h have=0x%08h exp=0x%08h",
                                                 $time, c, s, qst(c, s),
                                                 mkaddr(qtg(c, s), s, w), qword(c, s, w),
                                                 golden[mkaddr(qtg(c, s), s, w)]);
                                    end
                                end
                            end
                        end
                    end
                end

            end
        end
    end

    // ======================================================================
    // DV2 - end-of-test memory sweep.  A line whose only up-to-date copy is
    // dirty in some cache is legitimately stale in memory and is skipped.
    // ======================================================================
    task final_sweep;
        integer la, ww, cc, owner;
        begin
            for (la = 0; la < (1<<(`ADDR_W-`OFF_W)); la = la + 1) begin
                dbg_mem_addr = la << `OFF_W;
                #1;
                owner = 0;
                for (cc = 0; cc < `NCORE; cc = cc + 1) begin
                    if (`WRITER(cst(cc, la[`IDX_W-1:0])) &&
                        (ctg(cc, la[`IDX_W-1:0]) == la[`ADDR_W-`OFF_W-1:`IDX_W]))
                        owner = 1;
                end
                if (!owner) begin
                    for (ww = 0; ww < `WPL; ww = ww + 1) begin
                        chk_count = chk_count + 32'd1;
                        if (memword(dbg_mem_rdata, ww) !==
                            golden[(la << `OFF_W) + ww]) begin
                            err_count = err_count + 32'd1;
                            $display("ERROR DV2  t=%0t mem addr=0x%03h have=0x%08h exp=0x%08h",
                                     $time, (la << `OFF_W) + ww,
                                     memword(dbg_mem_rdata, ww),
                                     golden[(la << `OFF_W) + ww]);
                        end
                    end
                end
            end
        end
    endtask

    // Expose the golden value of an address so the TB can print litmus results.
    function [`DATA_W-1:0] golden_of;
        input [`ADDR_W-1:0] ad;
        golden_of = golden[ad];
    endfunction

endmodule

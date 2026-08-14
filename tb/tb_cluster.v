//============================================================================
// Coherex - top-level testbench.
//
// Runs one litmus/random program per core to completion, with all Layer 1
// checkers armed, then dumps a machine-readable result block that
// model/run_litmus.py parses.
//
// Plusargs:
//   +prog0=FILE .. +prog3=FILE   per-core program images ($readmemh)
//   +seed=N                      base seed for the per-core stall LFSRs
//   +maxd=N                      max inter-op stall (0..15); jitter knob
//   +skew=N                      max per-core start stagger, in cycles
//   +timeout=N                   cycle budget
//   +cov                         dump the functional coverage bins
//   +vcd=FILE                    waveform dump
//============================================================================
`timescale 1ns/1ps
`include "coherex_defs.vh"

module tb_cluster;

    localparam PROG_WORDS = 64;

    reg clk = 1'b0;
    reg rst_n = 1'b0;
    always #5 clk = ~clk;

    // Per-core release.  A single global start makes every core issue its
    // first request in the same cycle; the arbiter then resolves that tie the
    // same way in every run, and the whole seed/maxd sweep reproduces one
    // interleaving.  Staggering the releases is what lets the sweep actually
    // reach the different SC-legal outcomes of a litmus test.
    reg [`NCORE-1:0] startv = {`NCORE{1'b0}};
    wire start = |startv;

    integer cycle = 0;
    always @(posedge clk) cycle <= cycle + 1;

    // ---- Core <-> cluster ------------------------------------------------
    wire [`NCORE-1:0]         c_req, c_we, c_ack, c_done;
    wire [`NCORE*`ADDR_W-1:0] c_addr;
    wire [`NCORE*`DATA_W-1:0] c_wdata, c_rdata;
    wire [`NCORE-1:0]         t_valid, t_we;
    wire [`NCORE*`ADDR_W-1:0] t_addr;
    wire [`NCORE*`DATA_W-1:0] t_data;

    // ---- Cluster exports ---------------------------------------------------
    wire [`NCORE*`SETS*`ST_W-1:0]   dbg_state;
    wire [`NCORE*`SETS*`TAG_W-1:0]  dbg_tag;
    wire [`NCORE*`SETS*`LINE_W-1:0] dbg_data;
    wire [`NCORE*`CMD_W-1:0]        dbg_pend;
    wire [`ADDR_W-1:0]              dbg_mem_addr;
    wire [`LINE_W-1:0]              dbg_mem_rdata;
    wire                            bus_active, bus_shared, dbg_multi_supply;
    wire                            dbg_supplied;
    wire [`PH_W-1:0]                bus_phase;
    wire [`CMD_W-1:0]               bus_cmd;
    wire [`ADDR_W-1:0]              bus_addr;
    wire [`SRC_W-1:0]               bus_src;
    wire [`LINE_W-1:0]              bus_data;
    wire [31:0]                     dbg_txn_count;

    coherex_cluster u_dut (
        .clk(clk), .rst_n(rst_n),
        .core_req(c_req), .core_we(c_we), .core_addr(c_addr),
        .core_wdata(c_wdata), .core_ack(c_ack), .core_rdata(c_rdata),
        .dbg_state(dbg_state), .dbg_tag(dbg_tag), .dbg_data(dbg_data),
        .dbg_pend(dbg_pend),
        .dbg_mem_addr(dbg_mem_addr), .dbg_mem_rdata(dbg_mem_rdata),
        .bus_active(bus_active), .bus_phase(bus_phase), .bus_cmd(bus_cmd),
        .bus_addr(bus_addr), .bus_src(bus_src), .bus_shared(bus_shared),
        .bus_data(bus_data), .dbg_multi_supply(dbg_multi_supply),
        .dbg_supplied(dbg_supplied),
        .dbg_txn_count(dbg_txn_count)
    );

    // ---- Cores -------------------------------------------------------------
    // Instantiated explicitly (not in a generate) so the TB can reach each
    // program memory by name for $readmemh.
    reg [31:0] seed = 32'h0000_ACE1;
    reg [31:0] maxd = 32'd7;
    wire [3:0] maxd_w = maxd[3:0];

    wire [8*`DATA_W-1:0] regs0, regs1, regs2, regs3;
    wire [15:0] ops0, ops1, ops2, ops3;

    core_bfm #(.ID(0), .PROG_WORDS(PROG_WORDS)) u_bfm0 (
        .clk(clk), .rst_n(rst_n), .start(startv[0]), .maxd(maxd_w),
        .core_req(c_req[0]), .core_we(c_we[0]),
        .core_addr(c_addr[0*`ADDR_W +: `ADDR_W]),
        .core_wdata(c_wdata[0*`DATA_W +: `DATA_W]),
        .core_ack(c_ack[0]), .core_rdata(c_rdata[0*`DATA_W +: `DATA_W]),
        .done(c_done[0]),
        .tr_valid(t_valid[0]), .tr_we(t_we[0]),
        .tr_addr(t_addr[0*`ADDR_W +: `ADDR_W]),
        .tr_data(t_data[0*`DATA_W +: `DATA_W]), .tr_pc(),
        .dbg_regs(regs0), .dbg_ops(ops0));

    core_bfm #(.ID(1), .PROG_WORDS(PROG_WORDS)) u_bfm1 (
        .clk(clk), .rst_n(rst_n), .start(startv[1]), .maxd(maxd_w),
        .core_req(c_req[1]), .core_we(c_we[1]),
        .core_addr(c_addr[1*`ADDR_W +: `ADDR_W]),
        .core_wdata(c_wdata[1*`DATA_W +: `DATA_W]),
        .core_ack(c_ack[1]), .core_rdata(c_rdata[1*`DATA_W +: `DATA_W]),
        .done(c_done[1]),
        .tr_valid(t_valid[1]), .tr_we(t_we[1]),
        .tr_addr(t_addr[1*`ADDR_W +: `ADDR_W]),
        .tr_data(t_data[1*`DATA_W +: `DATA_W]), .tr_pc(),
        .dbg_regs(regs1), .dbg_ops(ops1));

    core_bfm #(.ID(2), .PROG_WORDS(PROG_WORDS)) u_bfm2 (
        .clk(clk), .rst_n(rst_n), .start(startv[2]), .maxd(maxd_w),
        .core_req(c_req[2]), .core_we(c_we[2]),
        .core_addr(c_addr[2*`ADDR_W +: `ADDR_W]),
        .core_wdata(c_wdata[2*`DATA_W +: `DATA_W]),
        .core_ack(c_ack[2]), .core_rdata(c_rdata[2*`DATA_W +: `DATA_W]),
        .done(c_done[2]),
        .tr_valid(t_valid[2]), .tr_we(t_we[2]),
        .tr_addr(t_addr[2*`ADDR_W +: `ADDR_W]),
        .tr_data(t_data[2*`DATA_W +: `DATA_W]), .tr_pc(),
        .dbg_regs(regs2), .dbg_ops(ops2));

    core_bfm #(.ID(3), .PROG_WORDS(PROG_WORDS)) u_bfm3 (
        .clk(clk), .rst_n(rst_n), .start(startv[3]), .maxd(maxd_w),
        .core_req(c_req[3]), .core_we(c_we[3]),
        .core_addr(c_addr[3*`ADDR_W +: `ADDR_W]),
        .core_wdata(c_wdata[3*`DATA_W +: `DATA_W]),
        .core_ack(c_ack[3]), .core_rdata(c_rdata[3*`DATA_W +: `DATA_W]),
        .done(c_done[3]),
        .tr_valid(t_valid[3]), .tr_we(t_we[3]),
        .tr_addr(t_addr[3*`ADDR_W +: `ADDR_W]),
        .tr_data(t_data[3*`DATA_W +: `DATA_W]), .tr_pc(),
        .dbg_regs(regs3), .dbg_ops(ops3));

    // ---- Checkers ----------------------------------------------------------
    wire [31:0] chk_err, chk_cnt, bus_err, bus_txn;

    coherence_checker u_chk (
        .clk(clk), .rst_n(rst_n), .enable(start),
        .core_req(c_req), .core_we(c_we), .core_addr(c_addr),
        .core_wdata(c_wdata), .core_ack(c_ack), .core_rdata(c_rdata),
        .dbg_state(dbg_state), .dbg_tag(dbg_tag), .dbg_data(dbg_data),
        .dbg_mem_addr(dbg_mem_addr), .dbg_mem_rdata(dbg_mem_rdata),
        .err_count(chk_err), .chk_count(chk_cnt)
    );

    bus_protocol_checker u_bchk (
        .clk(clk), .rst_n(rst_n), .enable(start),
        .bus_active(bus_active), .bus_phase(bus_phase), .bus_cmd(bus_cmd),
        .bus_addr(bus_addr), .bus_src(bus_src),
        .dbg_multi_supply(dbg_multi_supply),
        .dbg_pend(dbg_pend), .dbg_state(dbg_state), .dbg_tag(dbg_tag),
        .err_count(bus_err), .txn_seen(bus_txn)
    );

    // The SVA layer is optional and guarded: it is SystemVerilog, and the
    // regression's reference simulator (Icarus) does not support concurrent
    // assertions.  Compile with -DSVA on a simulator that does - see
    // sim/modelsim.do.
`ifdef SVA
    coherex_sva u_sva (
        .clk(clk), .rst_n(rst_n), .enable(start),
        .bus_active(bus_active), .bus_phase(bus_phase), .bus_cmd(bus_cmd),
        .bus_addr(bus_addr), .bus_src(bus_src), .bus_shared(bus_shared),
        .dbg_multi_supply(dbg_multi_supply),
        .dbg_pend(dbg_pend), .dbg_state(dbg_state), .dbg_tag(dbg_tag)
    );
`endif

    cov_collector u_cov (
        .clk(clk), .rst_n(rst_n), .enable(start),
        .core_req(c_req), .core_we(c_we), .core_addr(c_addr),
        .bus_active(bus_active), .bus_phase(bus_phase), .bus_cmd(bus_cmd),
        .bus_addr(bus_addr), .bus_src(bus_src), .bus_shared(bus_shared),
        .bus_supplied(dbg_supplied),
        .dbg_pend(dbg_pend), .dbg_state(dbg_state), .dbg_tag(dbg_tag)
    );

    // ---- Commit trace ------------------------------------------------------
    integer ci;
    always @(posedge clk) begin
        if (rst_n) begin
            for (ci = 0; ci < `NCORE; ci = ci + 1) begin
                if (t_valid[ci])
                    $display("TRACE %0d %0d %0s 0x%03h 0x%08h", cycle, ci,
                             t_we[ci] ? "ST" : "LD",
                             t_addr[ci*`ADDR_W +: `ADDR_W],
                             t_data[ci*`DATA_W +: `DATA_W]);
            end
        end
    end

    // ---- Stimulus ----------------------------------------------------------
    reg [1023:0] fn;
    reg [1023:0] vcdfile;
    integer timeout = 200000;
    integer maxskew = 24;
    integer skw [0:`NCORE-1];
    integer ord [0:`NCORE-1];
    reg [31:0] sk;
    integer i, j, k, tmp, gap;
    integer total_err;

    // Avalanche mix.  The sweep's seeds are small (16-bit), so anything that
    // derives a decision by shifting the seed right reads bits that are always
    // zero and produces the same decision for every seed.  This spreads the
    // low bits across all 32 before anything is extracted.
    function [31:0] mix;
        input [31:0] v;
        reg [31:0] x;
        begin
            x   = v ^ 32'h9E37_79B9;
            x   = x ^ (x >> 13);
            x   = x * 32'h5BD1_E995;
            x   = x ^ (x >> 15);
            x   = x * 32'h27D4_EB2D;
            x   = x ^ (x >> 16);
            mix = x;
        end
    endfunction

    task load_prog4;
        integer k;
        begin
            for (k = 0; k < PROG_WORDS; k = k + 1) begin
                u_bfm0.prog[k] = 32'hF000_0000;   // OP_HALT
                u_bfm1.prog[k] = 32'hF000_0000;
                u_bfm2.prog[k] = 32'hF000_0000;
                u_bfm3.prog[k] = 32'hF000_0000;
            end
            if ($value$plusargs("prog0=%s", fn)) $readmemh(fn, u_bfm0.prog);
            if ($value$plusargs("prog1=%s", fn)) $readmemh(fn, u_bfm1.prog);
            if ($value$plusargs("prog2=%s", fn)) $readmemh(fn, u_bfm2.prog);
            if ($value$plusargs("prog3=%s", fn)) $readmemh(fn, u_bfm3.prog);
        end
    endtask

    task dump_regs;
        integer k;
        begin
            for (k = 0; k < 8; k = k + 1) begin
                $display("RESULT 0 r%0d 0x%08h", k, regs0[k*`DATA_W +: `DATA_W]);
                $display("RESULT 1 r%0d 0x%08h", k, regs1[k*`DATA_W +: `DATA_W]);
                $display("RESULT 2 r%0d 0x%08h", k, regs2[k*`DATA_W +: `DATA_W]);
                $display("RESULT 3 r%0d 0x%08h", k, regs3[k*`DATA_W +: `DATA_W]);
            end
        end
    endtask

    initial begin
        // $value$plusargs is a function, not a task: its result has to be
        // consumed.  Absent plusargs leave the declared defaults in place.
        if (!$value$plusargs("seed=%d",    seed))    seed    = 32'h0000_ACE1;
        if (!$value$plusargs("maxd=%d",    maxd))    maxd    = 32'd7;
        if (!$value$plusargs("timeout=%d", timeout)) timeout = 200000;
        if (!$value$plusargs("skew=%d",    maxskew)) maxskew = 24;

        if ($value$plusargs("vcd=%s", vcdfile)) begin
            $dumpfile("coherex.vcd");
            $dumpvars(0, tb_cluster);
        end

        load_prog4;

        repeat (5) @(posedge clk);
        rst_n = 1'b1;
        repeat (2) @(posedge clk);

        // Seed AFTER reset: reset reloads the SEED parameter, and the per-core
        // seeds must differ or every core stalls identically and the transient
        // windows never open.
        u_bfm0.lfsr = seed[15:0] ^ 16'h1111;
        u_bfm1.lfsr = seed[15:0] ^ 16'h2222;
        u_bfm2.lfsr = seed[15:0] ^ 16'h4444;
        u_bfm3.lfsr = seed[15:0] ^ 16'h8888;

        // The arbiter powers up pointing at core 0, so core 0 wins every tie
        // in every run of the entire regression.  Real silicon has no such
        // guarantee, and a protocol that only works when one particular core
        // is favoured is broken.  Seeding the pointer costs nothing and makes
        // the sweep cover all four tie-break orders.
        u_dut.u_bus.rr_ptr = mix(seed ^ 32'hA5A5_0001);

        // Release the cores at staggered cycles (see startv above).
        //
        // The stagger is a seeded PERMUTATION with even spacing, not an
        // independent random draw per core.  Drawing each core's delay
        // independently clusters them: two cores land within a transaction of
        // each other, the round-robin arbiter locks them into strict
        // alternation, and the run reproduces the same interleaving that
        // skew=0 already produced.  Ranking the cores and spacing the ranks
        // guarantees a clean release ORDER, and varying the seed varies which
        // core leads - which is what actually reaches the outcomes where one
        // core runs its whole program before another starts.
        //
        // Masked into a plain unsigned reg before each modulo: `integer` is
        // signed, and a signed operand would let % return a negative value.
        for (i = 0; i < `NCORE; i = i + 1) ord[i] = i;
        for (i = `NCORE-1; i > 0; i = i - 1) begin
            sk       = mix(seed + i) & 32'h0000_FFFF;
            j        = sk % (i + 1);
            tmp      = ord[i];
            ord[i]   = ord[j];
            ord[j]   = tmp;
        end
        gap = (`NCORE > 1) ? (maxskew / (`NCORE - 1)) : 0;
        for (i = 0; i < `NCORE; i = i + 1) skw[ord[i]] = i * gap;

        for (k = 0; k <= maxskew; k = k + 1) begin
            for (i = 0; i < `NCORE; i = i + 1)
                if (skw[i] == k) startv[i] = 1'b1;
            @(posedge clk);
        end
        startv = {`NCORE{1'b1}};

        // Run until every core halts, or the budget runs out.
        while (cycle < timeout && c_done !== {`NCORE{1'b1}}) @(posedge clk);

        if (c_done !== {`NCORE{1'b1}})
            $display("ERROR TMO  t=%0t cores did not halt (done=%b)", $time, c_done);

        // Let the last transaction drain before the structural sweep.
        repeat (20) @(posedge clk);

        u_chk.final_sweep;

        dump_regs;
        for (i = 0; i < 64; i = i + 1)
            $display("FINALMEM 0x%03h 0x%08h", i, u_chk.golden_of(i[`ADDR_W-1:0]));

        if ($test$plusargs("cov")) u_cov.dump;

        total_err = chk_err + bus_err + ((c_done === {`NCORE{1'b1}}) ? 0 : 1);
        $display("OPS %0d %0d %0d %0d", ops0, ops1, ops2, ops3);
        $display("CYCLES %0d", cycle);
        $display("TXNS %0d", dbg_txn_count);
        $display("CHECKS %0d", chk_cnt);
        $display("ERRORS %0d", total_err);
        $display("STATUS %0s", (total_err == 0) ? "PASS" : "FAIL");
        $finish;
    end

endmodule

//============================================================================
// Coherex - cluster top: NCORE coherent L1 caches on one atomic snoop bus,
// backed by a single main memory.
//
// All per-core ports are flattened vectors so the design stays Verilog-2001
// and compiles unchanged on Icarus, ModelSim, Quartus and Vivado.
//============================================================================
`include "coherex_defs.vh"

module coherex_cluster (
    input  wire                          clk,
    input  wire                          rst_n,

    // ---- Core interfaces (flattened, one slice per core) --------------
    input  wire [`NCORE-1:0]             core_req,
    input  wire [`NCORE-1:0]             core_we,
    input  wire [`NCORE*`ADDR_W-1:0]     core_addr,
    input  wire [`NCORE*`DATA_W-1:0]     core_wdata,
    output wire [`NCORE-1:0]             core_ack,
    output wire [`NCORE*`DATA_W-1:0]     core_rdata,

    // ---- Verification exports ------------------------------------------
    output wire [`NCORE*`SETS*`ST_W-1:0]   dbg_state,
    output wire [`NCORE*`SETS*`TAG_W-1:0]  dbg_tag,
    output wire [`NCORE*`SETS*`LINE_W-1:0] dbg_data,
    output wire [`NCORE*`CMD_W-1:0]        dbg_pend,

    input  wire [`ADDR_W-1:0]            dbg_mem_addr,
    output wire [`LINE_W-1:0]            dbg_mem_rdata,

    output wire                          bus_active,
    output wire [`PH_W-1:0]              bus_phase,
    output wire [`CMD_W-1:0]             bus_cmd,
    output wire [`ADDR_W-1:0]            bus_addr,
    output wire [`SRC_W-1:0]             bus_src,
    output wire                          bus_shared,
    output wire [`LINE_W-1:0]            bus_data,
    output wire                          dbg_multi_supply,
    output wire                          dbg_supplied,
    output wire [31:0]                   dbg_txn_count
);

    // ---- Cache -> bus ---------------------------------------------------
    wire [`NCORE-1:0]         c_req;
    wire [`NCORE*`CMD_W-1:0]  c_req_cmd;
    wire [`NCORE*`ADDR_W-1:0] c_req_addr;
    wire [`NCORE*`LINE_W-1:0] c_req_data;
    wire [`NCORE-1:0]         c_snp_shared;
    wire [`NCORE-1:0]         c_snp_supply;
    wire [`NCORE*`LINE_W-1:0] c_snp_data;

    // ---- Bus <-> memory --------------------------------------------------
    wire [`ADDR_W-1:0]  m_addr;
    wire                m_we;
    wire [`LINE_W-1:0]  m_wdata;
    wire [`LINE_W-1:0]  m_rdata;

    genvar g;
    generate
        for (g = 0; g < `NCORE; g = g + 1) begin : g_cache
            mesi_l1_cache #(.ID(g)) u_cache (
                .clk          (clk),
                .rst_n        (rst_n),

                .core_req     (core_req[g]),
                .core_we      (core_we[g]),
                .core_addr    (core_addr [g*`ADDR_W +: `ADDR_W]),
                .core_wdata   (core_wdata[g*`DATA_W +: `DATA_W]),
                .core_ack     (core_ack[g]),
                .core_rdata   (core_rdata[g*`DATA_W +: `DATA_W]),

                .bus_req      (c_req[g]),
                .bus_req_cmd  (c_req_cmd [g*`CMD_W  +: `CMD_W]),
                .bus_req_addr (c_req_addr[g*`ADDR_W +: `ADDR_W]),
                .bus_req_data (c_req_data[g*`LINE_W +: `LINE_W]),

                .bus_active   (bus_active),
                .bus_phase    (bus_phase),
                .bus_cmd      (bus_cmd),
                .bus_addr     (bus_addr),
                .bus_src      (bus_src),
                .bus_shared   (bus_shared),
                .bus_data     (bus_data),

                .snp_shared   (c_snp_shared[g]),
                .snp_supply   (c_snp_supply[g]),
                .snp_data     (c_snp_data[g*`LINE_W +: `LINE_W]),

                .dbg_state    (dbg_state[g*`SETS*`ST_W   +: `SETS*`ST_W]),
                .dbg_tag      (dbg_tag  [g*`SETS*`TAG_W  +: `SETS*`TAG_W]),
                .dbg_data     (dbg_data [g*`SETS*`LINE_W +: `SETS*`LINE_W]),
                .dbg_pend     (dbg_pend [g*`CMD_W        +: `CMD_W])
            );
        end
    endgenerate

    coherence_bus u_bus (
        .clk              (clk),
        .rst_n            (rst_n),
        .req              (c_req),
        .req_cmd          (c_req_cmd),
        .req_addr         (c_req_addr),
        .req_data         (c_req_data),
        .snp_shared       (c_snp_shared),
        .snp_supply       (c_snp_supply),
        .snp_data         (c_snp_data),
        .bus_active       (bus_active),
        .bus_phase        (bus_phase),
        .bus_cmd          (bus_cmd),
        .bus_addr         (bus_addr),
        .bus_src          (bus_src),
        .bus_shared       (bus_shared),
        .bus_data         (bus_data),
        .mem_addr         (m_addr),
        .mem_we           (m_we),
        .mem_wdata        (m_wdata),
        .mem_rdata        (m_rdata),
        .dbg_multi_supply (dbg_multi_supply),
        .dbg_supplied     (dbg_supplied),
        .dbg_txn_count    (dbg_txn_count)
    );

    mem_model u_mem (
        .clk       (clk),
        .addr      (m_addr),
        .we        (m_we),
        .wdata     (m_wdata),
        .rdata     (m_rdata),
        .dbg_addr  (dbg_mem_addr),
        .dbg_rdata (dbg_mem_rdata)
    );

endmodule

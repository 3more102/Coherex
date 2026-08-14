//============================================================================
// Coherex - main memory behind the coherence bus.
//
// Line-granular, combinational read, synchronous write.  A separate debug read
// port lets the coherence checker sample memory without perturbing the bus
// port (hierarchical memory reads are not portable across simulators).
//============================================================================
`include "coherex_defs.vh"

module mem_model (
    input  wire                 clk,
    input  wire [`ADDR_W-1:0]   addr,
    input  wire                 we,
    input  wire [`LINE_W-1:0]   wdata,
    output wire [`LINE_W-1:0]   rdata,

    // ---- Verification read port ---------------------------------------
    input  wire [`ADDR_W-1:0]   dbg_addr,
    output wire [`LINE_W-1:0]   dbg_rdata
);

    reg [`LINE_W-1:0] mem [0:`LINES-1];

    wire [`ADDR_W-`OFF_W-1:0] la  = addr[`ADDR_W-1:`OFF_W];
    wire [`ADDR_W-`OFF_W-1:0] dla = dbg_addr[`ADDR_W-1:`OFF_W];

    assign rdata     = mem[la];
    assign dbg_rdata = mem[dla];

    integer i;
    initial begin
        for (i = 0; i < `LINES; i = i + 1) mem[i] = {`LINE_W{1'b0}};
    end

    always @(posedge clk) begin
        if (we) mem[la] <= wdata;
    end

endmodule

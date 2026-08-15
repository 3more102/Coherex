//============================================================================
// Coherex - program-driven core model.
//
// Executes a straight-line litmus program out of `prog`, one blocking memory
// op at a time, and emits a commit trace.  Each op is preceded by a
// pseudo-random stall so that different cores' transactions interleave
// differently from run to run -- that jitter is what drives requests into the
// transient windows (SM/MI being snooped) that the coherence rules exist for.
//
// Program word: { op[31:28], rd[27:24], addr[23:14], imm[13:0] }
// The generator gives every store a globally unique imm, so the litmus
// checker can recover reads-from directly from a loaded value.
//
// The TB loads `prog` hierarchically with $readmemh, so a new test needs no
// recompile.
//============================================================================
`include "coherex_defs.vh"

module core_bfm #(
    parameter ID         = 0,
    parameter PROG_WORDS = 64,
    parameter SEED       = 16'hACE1
) (
    input  wire                 clk,
    input  wire                 rst_n,
    input  wire                 start,

    // Stall mask: each inter-op delay is lfsr[3:0] & maxd, so 0 runs the cores
    // back-to-back and 15 spreads them out.  A port rather than a parameter
    // because the regression sweeps it without recompiling.
    input  wire [3:0]           maxd,

    output reg                  core_req,
    output reg                  core_we,
    output reg  [`ADDR_W-1:0]   core_addr,
    output reg  [`DATA_W-1:0]   core_wdata,
    input  wire                 core_ack,
    input  wire [`DATA_W-1:0]   core_rdata,

    output reg                  done,

    // ---- Commit trace (one-cycle pulse) --------------------------------
    output reg                  tr_valid,
    output reg                  tr_we,
    output reg  [`ADDR_W-1:0]   tr_addr,
    output reg  [`DATA_W-1:0]   tr_data,
    output reg  [15:0]          tr_pc,

    // ---- Architectural register file export ----------------------------
    output wire [8*`DATA_W-1:0] dbg_regs,
    output reg  [15:0]          dbg_ops
);

    reg [31:0] prog [0:PROG_WORDS-1];
    reg [`DATA_W-1:0] regs [0:7];

    localparam B_IDLE  = 3'd0,
               B_STALL = 3'd1,
               B_FETCH = 3'd2,
               B_WAIT  = 3'd3,
               B_DONE  = 3'd4;

    reg [2:0]  fsm;
    reg [15:0] pc;
    reg [15:0] lfsr;
    reg [3:0]  stall;
    reg [2:0]  cur_rd;   // regs[] has 8 entries; i_rd's top bit is never read
    reg        cur_we;

    wire [31:0] iw   = prog[pc[$clog2(PROG_WORDS)-1:0]];
    wire [3:0]  i_op = iw[31:28];
    wire [3:0]  i_rd = iw[27:24];
    wire [`ADDR_W-1:0] i_ad = iw[23:14];
    wire [13:0] i_im = iw[13:0];

    integer j;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            fsm        <= B_IDLE;
            pc         <= 16'd0;
            lfsr       <= SEED;
            stall      <= 4'd0;
            core_req   <= 1'b0;
            core_we    <= 1'b0;
            core_addr  <= {`ADDR_W{1'b0}};
            core_wdata <= {`DATA_W{1'b0}};
            done       <= 1'b0;
            tr_valid   <= 1'b0;
            tr_we      <= 1'b0;
            tr_addr    <= {`ADDR_W{1'b0}};
            tr_data    <= {`DATA_W{1'b0}};
            tr_pc      <= 16'd0;
            cur_rd     <= 3'd0;
            cur_we     <= 1'b0;
            dbg_ops    <= 16'd0;
            for (j = 0; j < 8; j = j + 1) regs[j] <= {`DATA_W{1'b0}};
        end else begin
            tr_valid <= 1'b0;
            // Galois-ish 16-bit LFSR; never all-zero because SEED is non-zero.
            lfsr <= {lfsr[14:0], lfsr[15] ^ lfsr[13] ^ lfsr[12] ^ lfsr[10]};

            case (fsm)

            B_IDLE: if (start) begin
                stall <= lfsr[3:0] & maxd;
                fsm   <= B_STALL;
            end

            B_STALL: if (stall == 4'd0) fsm <= B_FETCH;
                     else               stall <= stall - 4'd1;

            B_FETCH: begin
                case (i_op)
                `OP_NOP,
                `OP_FENCE: begin
                    // The cluster is sequentially consistent, so a fence is
                    // architecturally a no-op; it is kept so that programs
                    // written for a weaker model still assemble.
                    pc    <= pc + 16'd1;
                    stall <= lfsr[3:0] & maxd;
                    fsm   <= B_STALL;
                end

                `OP_LD: begin
                    core_req  <= 1'b1;
                    core_we   <= 1'b0;
                    core_addr <= i_ad;
                    cur_rd    <= i_rd;
                    cur_we    <= 1'b0;
                    fsm       <= B_WAIT;
                end

                `OP_ST: begin
                    core_req   <= 1'b1;
                    core_we    <= 1'b1;
                    core_addr  <= i_ad;
                    core_wdata <= {{(`DATA_W-14){1'b0}}, i_im};
                    cur_we     <= 1'b1;
                    fsm        <= B_WAIT;
                end

                default: begin              // OP_HALT and anything unknown
                    done <= 1'b1;
                    fsm  <= B_DONE;
                end
                endcase
            end

            B_WAIT: if (core_ack) begin
                if (!cur_we) regs[cur_rd] <= core_rdata;

                tr_valid <= 1'b1;
                tr_we    <= cur_we;
                tr_addr  <= core_addr;
                tr_data  <= cur_we ? core_wdata : core_rdata;
                tr_pc    <= pc;
                dbg_ops  <= dbg_ops + 16'd1;

                core_req <= 1'b0;
                pc       <= pc + 16'd1;
                stall    <= lfsr[3:0] & maxd;
                fsm      <= B_STALL;
            end

            B_DONE: done <= 1'b1;

            endcase
        end
    end

    genvar g;
    generate
        for (g = 0; g < 8; g = g + 1) begin : g_regs
            assign dbg_regs[g*`DATA_W +: `DATA_W] = regs[g];
        end
    endgenerate

endmodule

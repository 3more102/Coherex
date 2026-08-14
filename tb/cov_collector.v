//============================================================================
// Coherex - functional coverage collector.
//
// Emits structured bins; model/coverage.py turns the sub-indices into readable
// names using the state/command tables in mesi_spec.py, so there is exactly one
// place where a state is named.
//
//   A  state occupancy           A <state>
//   B  state transition          B <from> <to>
//   C  snoop cross               C <snooped_state> <bus_cmd>
//   D  local request cross       D <effective_state> <is_write>
//   E  bus transaction cross     E <cmd> <shared> <supplied>
//   F  named corner events       F <event>          (names in coverage.py)
//   G  request concurrency       G <n_pending>
//
// Group F is the interesting one: those bins are the transient-window races
// that rules R1 and R2 exist for.  A regression that leaves them at zero has
// not tested coherence, it has tested a cache.
//============================================================================
`include "coherex_defs.vh"

module cov_collector (
    input  wire                            clk,
    input  wire                            rst_n,
    input  wire                            enable,

    input  wire [`NCORE-1:0]               core_req,
    input  wire [`NCORE-1:0]               core_we,
    input  wire [`NCORE*`ADDR_W-1:0]       core_addr,

    input  wire                            bus_active,
    input  wire [`PH_W-1:0]                bus_phase,
    input  wire [`CMD_W-1:0]               bus_cmd,
    input  wire [`ADDR_W-1:0]              bus_addr,
    input  wire [`SRC_W-1:0]               bus_src,
    input  wire                            bus_shared,
    input  wire                            bus_supplied,

    input  wire [`NCORE*`CMD_W-1:0]        dbg_pend,
    input  wire [`NCORE*`SETS*`ST_W-1:0]   dbg_state,
    input  wire [`NCORE*`SETS*`TAG_W-1:0]  dbg_tag
);

    // ---- Group F event codes (mirrored in model/coverage.py) -----------
    localparam F_R1_SM_INVAL   = 0,   // SM snooped by GETM/UPG  -> rule R1
               F_R2_MI_GETS    = 1,   // MI snooped by GETS      -> rule R2
               F_R2_MI_GETM    = 2,   // MI snooped by GETM/UPG  -> rule R2
               F_IS_SNOOPED    = 3,
               F_IM_SNOOPED    = 4,
               F_EVICT_DIRTY   = 5,   // PUTM issued
               F_EVICT_CLEAN   = 6,
               F_SILENT_E_M    = 7,
               F_GETS_RET_E    = 8,
               F_GETS_RET_S    = 9,
               F_UPG_ISSUED    = 10,
               F_MULTI_PENDING = 11;
    localparam NF = 12;

    localparam NST = 8, NCMD = 5, NDST = 5;

    localparam BASE_A = 0,
               BASE_B = BASE_A + NST,
               BASE_C = BASE_B + NST*NST,
               BASE_D = BASE_C + NST*NCMD,
               BASE_E = BASE_D + NDST*2,
               BASE_F = BASE_E + NCMD*2*2,
               BASE_G = BASE_F + NF,
               NBINS  = BASE_G + `NCORE + 1;

    reg [31:0] cov [0:NBINS-1];

    reg [`NCORE*`SETS*`ST_W-1:0] st_q;
    reg [`NCORE-1:0]             req_q;
    reg [`PH_W-1:0]              ph_q;
    reg                          rst_q;

    integer c, s, i, n;
    reg [`ADDR_W-1:0] ca;

    function [`ST_W-1:0] cst;
        input integer cc; input integer ss;
        cst = dbg_state[(cc*`SETS + ss)*`ST_W +: `ST_W];
    endfunction

    function [`ST_W-1:0] pst;
        input integer cc; input integer ss;
        pst = st_q[(cc*`SETS + ss)*`ST_W +: `ST_W];
    endfunction

    function [`TAG_W-1:0] ctg;
        input integer cc; input integer ss;
        ctg = dbg_tag[(cc*`SETS + ss)*`TAG_W +: `TAG_W];
    endfunction

    function [`CMD_W-1:0] pnd;
        input integer cc;
        pnd = dbg_pend[cc*`CMD_W +: `CMD_W];
    endfunction

    function [`ADDR_W-1:0] core_a;
        input integer cc;
        core_a = core_addr[cc*`ADDR_W +: `ADDR_W];
    endfunction

    wire [`IDX_W-1:0] b_idx = `A_IDX(bus_addr);
    wire [`TAG_W-1:0] b_tag = `A_TAG(bus_addr);

    initial for (i = 0; i < NBINS; i = i + 1) cov[i] = 32'd0;

    task hit; input integer idx; begin cov[idx] = cov[idx] + 32'd1; end endtask

    always @(posedge clk) begin
        st_q  <= dbg_state;
        req_q <= core_req;
        ph_q  <= bus_phase;
        rst_q <= rst_n;

        if (rst_n && rst_q && enable) begin

            // ---- A / B : occupancy and transitions ---------------------
            for (c = 0; c < `NCORE; c = c + 1) begin
                for (s = 0; s < `SETS; s = s + 1) begin
                    hit(BASE_A + cst(c, s));
                    if (cst(c, s) != pst(c, s))
                        hit(BASE_B + pst(c, s)*NST + cst(c, s));
                end
            end

            // ---- C / F : snoop cross, sampled in PH_SNP ----------------
            // PH_SNP still shows pre-transition state, which is what a snoop
            // coverage bin should record.
            if (bus_active && bus_phase == `PH_SNP) begin
                for (c = 0; c < `NCORE; c = c + 1) begin
                    if (c[`SRC_W-1:0] != bus_src &&
                        cst(c, b_idx) != `ST_I && ctg(c, b_idx) == b_tag) begin

                        hit(BASE_C + cst(c, b_idx)*NCMD + bus_cmd);

                        if (cst(c, b_idx) == `ST_SM &&
                            (bus_cmd == `CMD_GETM || bus_cmd == `CMD_UPG))
                            hit(BASE_F + F_R1_SM_INVAL);
                        if (cst(c, b_idx) == `ST_MI && bus_cmd == `CMD_GETS)
                            hit(BASE_F + F_R2_MI_GETS);
                        if (cst(c, b_idx) == `ST_MI &&
                            (bus_cmd == `CMD_GETM || bus_cmd == `CMD_UPG))
                            hit(BASE_F + F_R2_MI_GETM);
                        if (cst(c, b_idx) == `ST_IS) hit(BASE_F + F_IS_SNOOPED);
                        if (cst(c, b_idx) == `ST_IM) hit(BASE_F + F_IM_SNOOPED);
                    end
                end
            end

            // ---- D : local request cross, on the rising edge of req ----
            for (c = 0; c < `NCORE; c = c + 1) begin
                if (core_req[c] && !req_q[c]) begin
                    // A_IDX/A_TAG part-select their argument, so the address
                    // has to land in a net before it can be decomposed.
                    ca = core_a(c);
                    // Effective state for this address: a tag mismatch on a
                    // valid line is its own bin (a conflict eviction).
                    if (cst(c, `A_IDX(ca)) == `ST_I)
                        hit(BASE_D + 0*2 + core_we[c]);
                    else if (ctg(c, `A_IDX(ca)) != `A_TAG(ca))
                        hit(BASE_D + 4*2 + core_we[c]);         // CONFLICT bin
                    else
                        hit(BASE_D + cst(c, `A_IDX(ca))*2 + core_we[c]);
                end
            end

            // ---- E / F : bus transaction outcome, sampled in PH_DAT ----
            if (bus_active && bus_phase == `PH_DAT) begin
                hit(BASE_E + (bus_cmd*2 + bus_shared)*2 + bus_supplied);
                if (bus_cmd == `CMD_GETS) begin
                    if (bus_shared) hit(BASE_F + F_GETS_RET_S);
                    else            hit(BASE_F + F_GETS_RET_E);
                end
                if (bus_cmd == `CMD_UPG)  hit(BASE_F + F_UPG_ISSUED);
                if (bus_cmd == `CMD_PUTM) hit(BASE_F + F_EVICT_DIRTY);
            end

            // ---- F : silent transitions and clean evictions ------------
            for (c = 0; c < `NCORE; c = c + 1) begin
                for (s = 0; s < `SETS; s = s + 1) begin
                    if (pst(c, s) == `ST_E && cst(c, s) == `ST_M)
                        hit(BASE_F + F_SILENT_E_M);
                    if ((pst(c, s) == `ST_S || pst(c, s) == `ST_E) &&
                        cst(c, s) == `ST_I && !(bus_active && bus_phase == `PH_SNP))
                        hit(BASE_F + F_EVICT_CLEAN);
                end
            end

            // ---- G : how many caches wanted the bus at once ------------
            n = 0;
            for (c = 0; c < `NCORE; c = c + 1)
                if (pnd(c) != `CMD_NONE) n = n + 1;
            hit(BASE_G + n);
            if (n > 1) hit(BASE_F + F_MULTI_PENDING);

        end
    end

    // ---- Dump ------------------------------------------------------------
    task dump;
        integer f, k, a, b;
        begin
            $display("COVBINS %0d", NBINS);
            for (k = 0; k < NST; k = k + 1)
                $display("COV A %0d %0d", k, cov[BASE_A + k]);
            for (a = 0; a < NST; a = a + 1)
                for (b = 0; b < NST; b = b + 1)
                    $display("COV B %0d %0d %0d", a, b, cov[BASE_B + a*NST + b]);
            for (a = 0; a < NST; a = a + 1)
                for (b = 0; b < NCMD; b = b + 1)
                    $display("COV C %0d %0d %0d", a, b, cov[BASE_C + a*NCMD + b]);
            for (a = 0; a < NDST; a = a + 1)
                for (b = 0; b < 2; b = b + 1)
                    $display("COV D %0d %0d %0d", a, b, cov[BASE_D + a*2 + b]);
            for (a = 0; a < NCMD; a = a + 1)
                for (b = 0; b < 2; b = b + 1)
                    for (f = 0; f < 2; f = f + 1)
                        $display("COV E %0d %0d %0d %0d", a, b, f,
                                 cov[BASE_E + (a*2 + b)*2 + f]);
            for (k = 0; k < NF; k = k + 1)
                $display("COV F %0d %0d", k, cov[BASE_F + k]);
            for (k = 0; k <= `NCORE; k = k + 1)
                $display("COV G %0d %0d", k, cov[BASE_G + k]);
        end
    endtask

endmodule

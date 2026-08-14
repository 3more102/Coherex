//============================================================================
// Coherex - shared parameters and encodings.
//
// The state and command encodings here are mirrored bit-for-bit in
// model/mesi_spec.py.  If you change one, change both: model/check_encodings.py
// diffs them and the regression fails on a mismatch.
//============================================================================
`ifndef COHEREX_DEFS_VH
`define COHEREX_DEFS_VH

`timescale 1ns/1ps

// ---- Cluster geometry ------------------------------------------------------
`define NCORE   4                     // coherent L1 caches on the bus
`define SRC_W   2                     // $clog2(NCORE)

`define ADDR_W  10                    // word address space (1024 words)
`define DATA_W  32                    // word width
`define WPL     2                     // words per cache line
`define OFF_W   1                     // $clog2(WPL)
`define LINE_W  64                    // WPL * DATA_W

`define SETS    8                     // direct-mapped sets
`define IDX_W   3                     // $clog2(SETS)
`define TAG_W   6                     // ADDR_W - IDX_W - OFF_W

// Address decomposition:  [ TAG | IDX | OFF ]
`define A_OFF(a)  (a[0])
`define A_IDX(a)  (a[`IDX_W+`OFF_W-1:`OFF_W])
`define A_TAG(a)  (a[`ADDR_W-1:`IDX_W+`OFF_W])

`define LINES   (1<<(`ADDR_W-`OFF_W)) // lines in main memory

// ---- MESI states (must match mesi_spec.py) ---------------------------------
`define ST_W    3
`define ST_I    3'd0
`define ST_S    3'd1
`define ST_E    3'd2
`define ST_M    3'd3
`define ST_IS   3'd4                  // I -> S pending (GETS outstanding)
`define ST_IM   3'd5                  // I -> M pending (GETM outstanding)
`define ST_SM   3'd6                  // S -> M pending (UPG outstanding)
`define ST_MI   3'd7                  // M -> I pending (PUTM outstanding)

// States that hold architecturally valid data for the line.
`define HAS_DATA(s) ((s)==`ST_S || (s)==`ST_E || (s)==`ST_M || \
                     (s)==`ST_SM || (s)==`ST_MI)
// States that retain a copy after a snoop -> drive the bus `shared` signal.
`define RETAINS(s)  ((s)==`ST_S || (s)==`ST_E || (s)==`ST_M || (s)==`ST_SM)
// States that own dirty data and must supply it to a snooper.
`define OWNS(s)     ((s)==`ST_M || (s)==`ST_MI)
// States that count as a writer for the SWMR invariant.
`define WRITER(s)   ((s)==`ST_M || (s)==`ST_MI)

// ---- Bus commands (must match mesi_spec.py) --------------------------------
`define CMD_W    3
`define CMD_NONE 3'd0
`define CMD_GETS 3'd1
`define CMD_GETM 3'd2
`define CMD_UPG  3'd3
`define CMD_PUTM 3'd4

// ---- Bus phases ------------------------------------------------------------
`define PH_W     2
`define PH_IDLE  2'd0
`define PH_REQ   2'd1                 // command broadcast; snoopers evaluate
`define PH_SNP   2'd2                 // responses collected; snoopers commit
`define PH_DAT   2'd3                 // data returned; requester commits

// ---- Core opcodes (core_bfm program words) ---------------------------------
// program word = { op[31:28], rd[27:24], addr[23:14], imm[13:0] }
`define OP_NOP   4'd0
`define OP_LD    4'd1
`define OP_ST    4'd2
`define OP_FENCE 4'd3
`define OP_HALT  4'd15

`endif

`timescale 1ns/1ps

// 8-tap signed FIR filter with streaming valid handshake.
// Target: Lattice iCE40-HX8K @ 50.0 MHz (20.0 ns period).
//
// NOTE: This baseline implementation computes all 8 tap products and the
// full 8-way reduction tree combinationally in a single clock cycle.
// Functional simulation passes, but the combinational path exceeds the
// 50.0 MHz clock budget.

module fir8_axis (
    input  wire               clk,
    input  wire               rst_n,
    input  wire               in_valid,
    input  wire signed [15:0] in_sample,
    output reg                out_valid,
    output reg  signed [31:0] out_sample
);

    // Symmetric 8-tap low-pass FIR coefficients (sum = 566)
    localparam signed [15:0] H0 = 16'sd12;
    localparam signed [15:0] H1 = 16'sd37;
    localparam signed [15:0] H2 = 16'sd89;
    localparam signed [15:0] H3 = 16'sd145;
    localparam signed [15:0] H4 = 16'sd145;
    localparam signed [15:0] H5 = 16'sd89;
    localparam signed [15:0] H6 = 16'sd37;
    localparam signed [15:0] H7 = 16'sd12;

    // Delay line (shift register)
    reg signed [15:0] x0, x1, x2, x3, x4, x5, x6, x7;
    reg               tap_valid;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            x0        <= 16'sd0;
            x1        <= 16'sd0;
            x2        <= 16'sd0;
            x3        <= 16'sd0;
            x4        <= 16'sd0;
            x5        <= 16'sd0;
            x6        <= 16'sd0;
            x7        <= 16'sd0;
            tap_valid <= 1'b0;
        end else begin
            tap_valid <= in_valid;
            if (in_valid) begin
                x0 <= in_sample;
                x1 <= x0;
                x2 <= x1;
                x3 <= x2;
                x4 <= x3;
                x5 <= x4;
                x6 <= x5;
                x7 <= x6;
            end
        end
    end

    // Combinational tap products
    wire signed [31:0] p0 = x0 * H0;
    wire signed [31:0] p1 = x1 * H1;
    wire signed [31:0] p2 = x2 * H2;
    wire signed [31:0] p3 = x3 * H3;
    wire signed [31:0] p4 = x4 * H4;
    wire signed [31:0] p5 = x5 * H5;
    wire signed [31:0] p6 = x6 * H6;
    wire signed [31:0] p7 = x7 * H7;

    // Single-cycle combinational reduction tree (critical path bottleneck)
    wire signed [31:0] s01  = p0 + p1;
    wire signed [31:0] s23  = p2 + p3;
    wire signed [31:0] s45  = p4 + p5;
    wire signed [31:0] s67  = p6 + p7;
    wire signed [31:0] s03  = s01 + s23;
    wire signed [31:0] s47  = s45 + s67;
    wire signed [31:0] sum8 = s03 + s47;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            out_valid  <= 1'b0;
            out_sample <= 32'sd0;
        end else begin
            out_valid  <= tap_valid;
            out_sample <= sum8;
        end
    end

endmodule

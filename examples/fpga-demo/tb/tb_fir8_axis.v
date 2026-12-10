`timescale 1ns/1ps

module tb_fir8_axis;

    reg                clk;
    reg                rst_n;
    reg                in_valid;
    reg  signed [15:0] in_sample;
    wire               out_valid;
    wire signed [31:0] out_sample;

    fir8_axis dut (
        .clk        (clk),
        .rst_n      (rst_n),
        .in_valid   (in_valid),
        .in_sample  (in_sample),
        .out_valid  (out_valid),
        .out_sample (out_sample)
    );

    // 50 MHz clock (20 ns period)
    initial clk = 1'b0;
    always #10 clk = ~clk;

    // Golden reference model
    localparam signed [15:0] H0 = 16'sd12;
    localparam signed [15:0] H1 = 16'sd37;
    localparam signed [15:0] H2 = 16'sd89;
    localparam signed [15:0] H3 = 16'sd145;
    localparam signed [15:0] H4 = 16'sd145;
    localparam signed [15:0] H5 = 16'sd89;
    localparam signed [15:0] H6 = 16'sd37;
    localparam signed [15:0] H7 = 16'sd12;

    reg signed [15:0] ref_x [0:7];
    reg signed [31:0] exp_fifo [0:255];
    integer exp_wr;
    integer exp_rd;
    integer errors;
    integer checked;
    integer i;
    integer lfsr;

    task push_sample;
        input signed [15:0] s;
        reg signed [31:0] expected;
        begin
            @(negedge clk);
            in_valid  = 1'b1;
            in_sample = s;

            // Update golden shift register
            ref_x[7] = ref_x[6];
            ref_x[6] = ref_x[5];
            ref_x[5] = ref_x[4];
            ref_x[4] = ref_x[3];
            ref_x[3] = ref_x[2];
            ref_x[2] = ref_x[1];
            ref_x[1] = ref_x[0];
            ref_x[0] = s;

            expected = ref_x[0] * H0 + ref_x[1] * H1 + ref_x[2] * H2 + ref_x[3] * H3
                     + ref_x[4] * H4 + ref_x[5] * H5 + ref_x[6] * H6 + ref_x[7] * H7;
            exp_fifo[exp_wr] = expected;
            exp_wr = exp_wr + 1;
        end
    endtask

    task push_bubble;
        begin
            @(negedge clk);
            in_valid  = 1'b0;
            in_sample = 16'sd0;
        end
    endtask

    // Output checker on rising clock edge
    always @(posedge clk) begin
        if (rst_n && out_valid) begin
            if (exp_rd >= exp_wr) begin
                $display("FAIL: unexpected out_valid with sample=%0d (no expected entry)", out_sample);
                errors = errors + 1;
            end else begin
                if (out_sample !== exp_fifo[exp_rd]) begin
                    $display("FAIL: sample[%0d] got=%0d expected=%0d",
                             exp_rd, out_sample, exp_fifo[exp_rd]);
                    errors = errors + 1;
                end
                exp_rd  = exp_rd + 1;
                checked = checked + 1;
            end
        end
    end

    initial begin
        rst_n     = 1'b0;
        in_valid  = 1'b0;
        in_sample = 16'sd0;
        exp_wr    = 0;
        exp_rd    = 0;
        errors    = 0;
        checked   = 0;
        lfsr      = 32'h1ACE_B00C;
        for (i = 0; i < 8; i = i + 1)
            ref_x[i] = 16'sd0;

        repeat (4) @(posedge clk);
        @(negedge clk);
        rst_n = 1'b1;

        // 1. Impulse response (checks all 8 tap weights)
        push_sample(16'sd1000);
        for (i = 0; i < 9; i = i + 1)
            push_sample(16'sd0);

        // 2. Step response (checks DC gain = 566)
        for (i = 0; i < 12; i = i + 1)
            push_sample(16'sd100);

        // 3. Signed negative and alternating samples with bubbles
        push_bubble();
        push_sample(-16'sd500);
        push_bubble();
        push_bubble();
        push_sample(16'sd750);
        push_sample(-16'sd1024);
        push_bubble();
        push_sample(16'sd2048);

        // 4. 64 pseudo-random signed samples back-to-back
        for (i = 0; i < 64; i = i + 1) begin
            lfsr = {lfsr[30:0], lfsr[31] ^ lfsr[21] ^ lfsr[1] ^ lfsr[0]};
            push_sample($signed(lfsr[15:0]) >>> 2);
        end

        // Drain pipeline
        for (i = 0; i < 12; i = i + 1)
            push_bubble();

        if (checked != exp_wr) begin
            $display("FAIL: output count mismatch: checked=%0d expected=%0d", checked, exp_wr);
            errors = errors + 1;
        end

        if (errors == 0) begin
            $display("PASS: fir8_axis functional testbench (%0d/%0d samples matched)", checked, exp_wr);
            $finish(0);
        end else begin
            $display("FAIL: fir8_axis functional testbench (%0d errors)", errors);
            $fatal(1);
        end
    end

endmodule

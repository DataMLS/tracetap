TOP        ?= fir8_axis
TARGET_MHZ ?= 50.0
RTL        := rtl/fir8_axis.v
TB         := tb/tb_fir8_axis.v
BUILD_DIR  := build

.PHONY: all sim lint synth timing pnr clean

all: sim timing

$(BUILD_DIR):
	@mkdir -p $(BUILD_DIR)

sim: $(BUILD_DIR)
	iverilog -g2012 -Wall -o $(BUILD_DIR)/tb_$(TOP).vvp $(TB) $(RTL)
	vvp $(BUILD_DIR)/tb_$(TOP).vvp

lint:
	verilator --lint-only -Wall $(RTL)

synth: $(BUILD_DIR)
	yosys -q -p "read_verilog $(RTL); synth_ice40 -top $(TOP); write_json $(BUILD_DIR)/$(TOP).json"

timing: lint synth
	python3 scripts/timing_check.py --json $(BUILD_DIR)/$(TOP).json --top $(TOP) --target-mhz $(TARGET_MHZ)

pnr: synth
	@if command -v nextpnr-ice40 >/dev/null 2>&1; then \
		nextpnr-ice40 --hx8k --freq $(TARGET_MHZ) --json $(BUILD_DIR)/$(TOP).json --asc $(BUILD_DIR)/$(TOP).asc; \
	else \
		echo "nextpnr-ice40 not found. Install via OSS CAD Suite or Homebrew:"; \
		echo "  brew tap YosysHQ/oss-cad-suite && brew install --cask oss-cad-suite"; \
		echo "  # or build nextpnr-ice40 from https://github.com/YosysHQ/nextpnr"; \
		exit 1; \
	fi

clean:
	rm -rf $(BUILD_DIR)

# HIL tests

Setting up a new HIL host? See [INSTALL.md](INSTALL.md).

## Running tests

From the repository root:

```bash
cd hil
source venv/bin/activate

export HIL_IO_USERNAME=...
export HIL_IO_KEY=...
export HIL_WIFI_SSID=...
export HIL_WIFI_PASSWORD=...
# optional: the tests start a ProtoMQ broker on this host for each test
export HIL_PROTOMQ_HOST=<this host's IP, as the DUT sees it>  # default: LAN IP
export HIL_PROTOMQ_PORT=1884                                 # MQTT port
export HIL_PROTOMQ_HTTP_PORT=5173                            # API/web UI port
export HIL_PROTOMQ_DIR=~/ProtoMQ                             # checkout
export HIL_WS_BOARDS_DIR=~/Wippersnapper_Boards               # board definitions
export HIL_WS_COMPONENTS_DIR=~/Wippersnapper_Components       # component definitions (main)
export HIL_WS_PROTOBUF_DIR=~/Wippersnapper_Protobuf           # sensor.proto, VERSION (api-v2)
# The i2c tests build an Add's types from the component definition:
#   git clone https://github.com/adafruit/Wippersnapper_Components.git ~/Wippersnapper_Components

pytest firmware/provisioning/ --log-cli-level=INFO
```

If the venv doesn't exist yet, create it first:

```bash
cd hil
python3 -m venv --system-site-packages venv  # Pi 5 Blinka needs the apt python3-lgpio
source venv/bin/activate
pip3 install --upgrade adafruit-python-shell
wget https://raw.githubusercontent.com/adafruit/Raspberry-Pi-Installer-Scripts/master/raspi-blinka.py
sudo -E env PATH=$PATH python3 raspi-blinka.py  # enables I2C, installs Blinka into the venv; reboots
pip install -r requirements.txt
```

## Probes

The board entry's `probes` in `hil-boards.json` describe how this host is
wired to the DUT's pins, one probe per role, each with a hardware `type`:

```json
"probes": {
  "digital_gpio": { "type": "mcp23017_gpio", "address": "0x20", "pin_map": { "D14": "GPA0" } },
  "pwm_input": { "type": "pi_gpio", "pin_map": { "D27": "D16" } },
  "analog_input": { "type": "mcp4728_dac", "address": "0x60", "pin_map": { "A34": "A" } },
  "onewire_sensor": { "type": "ds18b20", "pin": "D33" },
  "uart_sensor": { "type": "pms5003", "pin_rx": "D7", "pin_tx": "D8" },
  "neopixel_strand": { "type": "neopixel", "pin": "D26", "num": 10, "ordering": "RGBW" },
  "dotstar_strand": { "type": "dotstar", "pin_data": "D19", "pin_clock": "D5", "num": 8, "ordering": "BRG" },
  "i2c_bus": { "type": "i2c_devices", "port": 0, "addresses": ["0x77"] }
}
```

- `digital_gpio` (`mcp23017_gpio`): tests that check the DUT's pin levels
  (e.g. `digital/`'s write tests) read them through an MCP23017 on this
  host's I2C bus. `pin_map` maps a DUT pin to the expander pin it's wired
  to, `GPA0`-`GPA7` or `GPB0`-`GPB7`. Check the expander shows up with
  `i2cdetect -y 1`.
- `pwm_input` (`pi_gpio`): tests that time the DUT's PWM output (`pwm/`)
  wire it straight to one of this host's GPIOs, measured with
  `pulseio.PulseIn`. `pin_map` maps a DUT pin to the host's Blinka `board`
  pin, e.g. `D16` for GPIO16 (header pin 36). `pwm/` tests the first DUT
  pin in it.
- `analog_input` (`mcp4728_dac`): tests that feed a voltage into the DUT's
  analog input drive it from a channel of an MCP4728 quad DAC on this host's
  I2C bus. `pin_map` maps a DUT pin to the DAC channel wired to it, `A`-`D`;
  the DUT pin is the name the broker sends, e.g. `A34` for the Feather ESP32
  V2's `A2` (GPIO34). Channels use the DAC's internal 2.048V reference at 2x
  gain, 0-4.095V in 1mV steps (an output can't go above the DAC's VDD).
  Optional `max_voltage` (default `3.3`) is the most the probe will drive,
  to stay within the DUT's logic level. Every firmware test ends with all
  four channels powered down at 0V, saved to the DAC's EEPROM, whether or
  not the board has this probe.
- `onewire_sensor` (`ds18b20`): the `ds18x20/` tests talk to a DS18B20
  wired to the DUT, not to this host. `pin` is the DUT pin its data line is
  on, the name the broker sends (e.g. `D33`), with a 4.7k pull-up to 3V.
- `uart_sensor` (`pms5003`): the `uart/` tests talk to a PMS5003 wired to
  the DUT's UART, not to this host. `pin_rx`/`pin_tx` are the DUT pins
  the broker sends (e.g. `D7`/`D8`): the sensor's TX goes to `pin_rx`, its
  RX to `pin_tx`. The tests build the Add from
  `components/uart/pms5003/definition.json` in Wippersnapper_Components.
- `neopixel_strand` (`neopixel`): the `pixels/` tests drive a NeoPixel
  strand wired to the DUT, not to this host. The pins are the names the broker sends: `D` plus the
  GPIO number, as the firmware takes the number after the first character
  (e.g. `D26` for the Feather ESP32 V2's `A0`, not `A0`). The data line
  is on `pin`. `num` (default `1`) is the pixel count, `ordering` the color
  order: `GRB`, `GRBW`, `RGB`, `RGBW` or `BRG`.
- `dotstar_strand` (`dotstar`): the `pixels/` tests drive a DotStar
  strand wired to the DUT, not to this host. Pins are named as for
  `neopixel_strand`: the data line is on `pin_data`, the clock on
  `pin_clock` (e.g. `D19`/`D5`, the Feather ESP32 V2's MOSI/SCK). `num`
  (default `1`) is the pixel count, `ordering` the color order: `GRB`,
  `RGB`, `BRG` (the DotStar default), `GBR` or `BGR`.
- `i2c_bus` (`i2c_devices`): the `i2c/` tests probe the I2C devices wired
  to the DUT, not to this host. `port` is the `i2cPortId` in the board's
  Wippersnapper_Boards `definition.json`, whose `SCL`/`SDA` give the pins
  the tests send (e.g. `D20`/`D22`). `addresses` must list every device on
  that bus (e.g. `["0x77"]` for a BME688): the scan-all test expects
  exactly these. Add to it when wiring more devices. test_i2c_sensors.py
  expects each sensor at the Adafruit breakout's
  default address: MAX17048 `0x36` (with a LiPo attached, it's powered
  from the cell), MLX90632 `0x3a`, INA219 `0x40`, MAX44009 `0x4a`,
  ENS160 `0x53`, VCNL4040 `0x60`, SEN66 `0x6b`, BME688 `0x77`.

Tests that need a probe are skipped on boards without one.

AO-00 (`tests_hil_board_utils/test_ao00_pulsein_selfcheck.py`) measures
what PulseIn can capture before the `pwm/` tests rely on it. It drives
GPIO16 from the Pi's own hardware PWM, wired GPIO12 (header pin 32) -> 1 kΩ
-> GPIO16 (header pin 36), with `dtoverlay=pwm,pin=12,func=4` in
`/boot/firmware/config.txt`. It reports, per frequency, the missed edges and
the duty error left after averaging, and the highest frequency with no
missed edges.

## CI firmware

For now, `build-hil.yml`'s `hil-test` job flashes the prebuilt firmware in
the board entry's `firmware_dir` (`hil-boards.json`, e.g.
`/home/pi/firmware/feather_esp32_v2`) on the HIL host, not the `build` job's
artifact, and doesn't wait for `build`. So CI tests whatever is in that dir,
not the PR's `src/`: copy a new build there (exactly one `*.combined.bin`
and one `*.partitions.bin`) to test a firmware change.
`run_firmware_suite.sh` passes `--firmware-dir` only if `FIRMWARE_DIR` is
set.

To go back to testing the `build` artifact, in `hil-test`: add `build` back
to `needs`, download the `hil-firmware-<board>` artifact into a dir, and
export that dir as `FIRMWARE_DIR`.

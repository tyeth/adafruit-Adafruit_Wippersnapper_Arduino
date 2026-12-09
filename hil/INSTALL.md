# Guide: Setting up a HIL Host for testing Adafruit WipperSnapper Firmware

Note: This is intended for developers at Adafruit Industries. It is not supported, documented, or guaranteed to work outside of the WipperSnapper project whatsoever!

## What is this?

Adafruit's Adafruit.io WipperSnapper project has a rather complicated set of requirements. Notably, a WipperSnapper device communicates with the Adafruit IO MQTT broker via the "WipperSnapper API" (a protobuf-based API). 

Because testing entire suites of component types and firmware is extremely time consuming, we've decided to automate it using a hardware-in-the-loop (HIL) system. This system is isolated from Adafruit IO.

## System Design
A Raspberry Pi (the HIL host) is wired to a board known as the Device Under Test (the DUT).

The HIL host is entirely run via GitHub and GitHub Actions since it acts as a "self-hosted runner". Once the host is set up, users do not interact with it via ssh or physically. It is a fixture that is triggered thru GitHub.

**When does the HIL host run?**
* A new release of Adafruit IO WipperSnapper is created via GitHub
* It may also be manually triggered by Adafruit Staff from the Adafruit WipperSnapper GitHub repo.

The HIL Host includes its own MQTT broker (ProtoMQ). It is designed to act exactly like Adafruit IO's MQTT broker. During test runs, the HIL host is able to "act like the Adafruit IO MQTT broker" and validates what the DUT does both on the broker-side and electrically on its pins.

**Design**

```
                 GitHub Actions (build-hil.yml)
                          │ self-hosted runner, label "ws-hil-01"
                          ▼
┌──────────────────────── HIL host (Raspberry Pi 5) ────────────────────────┐
│  pytest (hil/firmware)                                                    │
│    ├─ hil_board_utils.py ── esptool, mklittlefs ──── USB serial ──┐       │
│    ├─ uhubctl ───────────── USB hub port power ───────────────────┤       │
│    ├─ hil_protomq.py ────── ProtoMQ broker (:1884) ◄── WiFi ──┐   │       │
│    └─ hil_probe.py ──────── I2C / GPIO probes ────── wires ─┐ │   │       │
└─────────────────────────────────────────────────────────────┼─┼───┼───────┘
                                                              ▼ │   ▼
                                                      ┌─────────┴───────┐
                                                      │   DUT (ESP32…)  │
                                                      └─────────────────┘
```

**Parts:**

| Part | Role |
|------|------|
| pytest + fixtures (`hil/firmware/conftest.py`) | This handles the test runner. All tests are developed for Pytest. The pytest fixture chain is `board → flashed_board → serial / device_uid / protomq → checkin` |
| `hil_board_utils.py` | This "multitool" utility can: Create a LittleFS image holding the test's `secrets.json` (sized from the firmware's `partitions.bin`), Erase and flashes a DUT with esptool, find a DUT's serial port across a hub, and watch the DUT's serial output |
| `uhubctl` | Required to power-cycle the DUT's USB hub port, for firmware uploads, clean boots and to recover a hung board |
| ProtoMQ (`hil_protomq.py`) |  MQTT broker that speaks the WipperSnapper protobuf API. Each test starts its own broker instance, auto-responds to or asserts on device→broker messages, and publishes broker→device commands through ProtoMQ's HTTP API |
| Probes (`hil_probe.py`, the board entry's `probes`) | This is the host-side hardware wired to the DUT: MCP23017 (reads digital levels), MCP4728 DAC (drives analog inputs), Pi GPIO PulseIn (PWM and Servo), DS18B20 for OneWire/DS OneWire, PMS5003 (UART), a NeoPixel strand, and a strand of I2C sensors |
| `hil-boards.json` | Each DUT has one entry in this file: chip, hub port, `firmware_dir`, the tests in each suite, and probe wiring |
| Wippersnapper_Boards / _Components / _Protobuf | board definitions (used by ProtoMQ to simulate the Adafruit IO checkin process), component definitions (for simulating Adafruit IO sending sensor-specific configuration and values for I2c and UART), and the api-v2 protos for use with ProtoMQ |

**What one test does:**

1. Builds the secrets for its scenario (`good`, `invalid_password`, …) from
   `creds.env`. The IO credentials and broker host point the DUT at
   ProtoMQ on this host, not at io.adafruit.com.
2. Erases and flashes the DUT: the firmware `*.combined.bin` plus the
   secrets LittleFS image. API tests share one flash while their scenario
   matches; system tests always start from an erased chip.
3. Starts ProtoMQ and power-cycles the DUT.
4. The DUT joins WiFi, connects to ProtoMQ, and checks in.
5. The test publishes commands (e.g. add a digital output, write a pixel)
   and asserts on the DUT's replies on the broker, its serial log, and the
   probes' readings of its pins.
6. Stops the broker and saves `<test>.serial.log` and `<test>.protomq.log`.

**Suites:** each board entry lists `smoke_tests` (a few smoke
tests that touch the whole stack, run in the order listed: protobuf bundle
version, WiFi, MQTT, checkin, every component added at once), `api_tests` (component behaviour over the
API) and `system_tests` (provisioning, network and MQTT failure handling).
CI runs smoke first and skips the rest if it fails; then api, then system.
`nightly_tests` (one test per component) are the nightly canary:
`nightly-hil.yml` (on the default branch) dispatches `build-hil.yml` with
`suite=nightly` every night, building the latest `adafruit/migrate-api-v2`.

> **Skipped for now: the protobuf bundle version check**
> (`provisioning/test_bundle_version.py::test_protobuf_bundle_version_reported`,
> first in `smoke_tests`). It checks that the firmware's protos match the
> Wippersnapper_Protobuf `api-v2` checkout that ProtoMQ imports. They don't
> yet: the firmware's generated protos are `2.0.0-alpha.1`
> (`src/protos/VERSION`), while `api-v2` is at `2.0.0-alpha.6`. That's a
> known gap until the firmware's protos are regenerated, not a bench
> problem, so the test is in the board entry's `skip_tests` with that
> reason. Until then ProtoMQ runs newer protos than the firmware, so a test
> that fails on a renamed or changed field may be this gap. Remove the skip
> once `src/protos/VERSION` matches `api-v2`'s `VERSION`.

**CI:** `build-hil.yml` builds the firmware with `WS_HIL_BUILD` defined
(this keeps nearby SSIDs out of the public logs). It then runs on the
self-hosted `ws-hil-01` runner: once per board in `hil-boards.json`, one
board at a time, `hil-test` re-clones the three Wippersnapper repos,
downloads that board's `hil-firmware-<board>` build artifact, and runs
`run_firmware_suite.sh smoke`, then `api` (plus `system` on releases or
`suite: full`) if smoke passed,
against it. So a PR's HIL check tests the PR's own firmware; if a build
fails, HIL is skipped. Logs and JUnit XML are uploaded as
`hil-logs-<board>`. CI only runs on the `brentru` fork, and never for PRs
from other forks.

**Re-running failed tests:** in a failed run, *Re-run failed jobs* re-runs
only the tests that failed. Each suite keeps pytest's cache and its result
in `~/hil-runs/<run_id>/<board>/` on the HIL host (kept 14 days), so on a
re-run a suite that passed runs nothing, a failed one runs `pytest
--last-failed`, and one whose attempt timed out or was cancelled runs in
full.


How to set up a Raspberry Pi as a hardware-in-the-loop (HIL) host and run
the tests in `hil/` against a board under test (DUT). Written against a
Raspberry Pi 5 on Raspberry Pi OS (Debian 13 "trixie"), 64-bit. For what the
tests do and how probes are wired, see [README.md](README.md). Coding
agents: follow [INSTALL.agent.md](INSTALL.agent.md) instead.

The finished host has:

| What | Where (default) | Used for |
|------|-----------------|----------|
| This repo | anywhere, e.g. `~/Adafruit_Wippersnapper_Arduino` | the tests, run from `hil/` |
| Python venv | `hil/venv` | pytest, Blinka, sensor drivers |
| `esptool` | on `PATH` | erasing and flashing the DUT |
| `mklittlefs` | on `PATH` | building the secrets filesystem image |
| `uhubctl` | `/usr/sbin/uhubctl` | power-cycling the DUT's USB port |
| Node.js 18+ and ProtoMQ | `~/ProtoMQ` | the MQTT broker each test starts |
| Wippersnapper_Boards | `~/Wippersnapper_Boards` | board definitions |
| Wippersnapper_Components | `~/Wippersnapper_Components` (`main`) | component definitions (i2c, uart) |
| Wippersnapper_Protobuf | `~/Wippersnapper_Protobuf` (`api-v2`) | protos for ProtoMQ and the i2c tests |
| Credentials | `~/.config/hil/creds.env` | WiFi and IO credentials |
| Firmware | the board entry's `firmware_dir` | the build manual runs flash (CI flashes its own build) |

## 1. System packages and permissions

```bash
sudo apt update
sudo apt install -y git python3-venv python3-pip python3-lgpio \
  i2c-tools uhubctl nodejs npm build-essential pipx
```

Add your user to the groups the tests need (serial ports, I2C, GPIO, USB),
then log out and back in:

```bash
sudo usermod -aG dialout,i2c,gpio,plugdev "$USER"
```

## 2. Interfaces and overlays

Enable I2C (`sudo raspi-config` -> Interface Options -> I2C, or let
`raspi-blinka.py` do it in step 7). For the AO-00 PulseIn self-check, add
the hardware PWM overlay on GPIO12. `/boot/firmware/config.txt` should end
up containing:

```ini
dtparam=i2c_arm=on
dtoverlay=pwm,pin=12,func=4
```

Reboot after editing it.

## 3. USB port power (uhubctl)

The tests power-cycle the DUT through a USB hub with per-port power
switching. Find the hub and port the DUT is on:

```bash
sudo uhubctl
```

Note the hub location (e.g. `3-1.3`) and port number for the board entry
in step 10.

To run uhubctl without sudo, run the RUN-3 installer once the board entry
exists (step 10). It generates the udev rules from `hil-boards.json`:

```bash
sudo setup/install-hw-access.sh --dry-run hil-boards.json   # shows the rules first
sudo setup/install-hw-access.sh hil-boards.json
```

It writes `/etc/udev/rules.d/60-hil-serial.rules` (a stable
`/dev/hil-<board>` symlink for each board's serial port) and
`/etc/udev/rules.d/60-hil-hub-power.rules`. The second gives group `plugdev`
power switching on the hubs listed in `hil-boards.json` only: write on the
listed ports' sysfs `disable` files (and their USB3 peers), and on those
hubs' usbfs nodes, which uhubctl must open read/write. Other hubs and the
root hubs stay root-only. It also adds the `runner` user to the groups the
probes need. Re-run it after changing `location` or `probes`.

Write on a hub's usbfs node lets uhubctl's libusb fallback reach every port
of that hub, so plug only the DUTs into the listed hubs.

```bash
uhubctl -l 3-1.3 -p 1 -a cycle   # should work without sudo, as a plugdev member
```

Earlier versions of this guide had a `52-uhubctl.rules` that gave `dialout`
every Realtek hub port, and a `52-usb.rules` giving `plugdev` write on every
USB device. The installer retires both (backups in `/var/backups/hil-run3/`).

Alternatively, pass `--sudo` to pytest (runs `sudo -n uhubctl`, which needs
a passwordless sudoers entry for uhubctl).

## 4. esptool

Install it user-wide so it's on `PATH` outside the venv (v4 and v5 both
work):

```bash
pipx install esptool
esptool version
```

(`pip install --user --break-system-packages esptool` also works; it
lands in `~/.local/bin`.)

## 5. mklittlefs

Build it from source and install it on `PATH`:

```bash
git clone --recursive https://github.com/earlephilhower/mklittlefs.git ~/mklittlefs
cd ~/mklittlefs
make
sudo install -m 755 mklittlefs /usr/local/bin/
mklittlefs --version
```

If it's not on `PATH`, `hil_board_utils.py` can't find it and the flash
fixtures fail.

## 6. Wippersnapper repos and ProtoMQ

```bash
cd ~
git clone https://github.com/adafruit/Wippersnapper_Boards.git
git clone --branch main https://github.com/adafruit/Wippersnapper_Components.git
git clone --branch api-v2 https://github.com/adafruit/Wippersnapper_Protobuf.git
git clone --branch hil-work https://github.com/adafruit/ProtoMQ.git   # the HIL tests need the hil-work branch
```

CI (`build-hil.yml`'s `hil-test` job) re-clones the first three before
every run. On a manual setup, `git pull` them now and then so the tests
don't run against stale definitions.

Set up ProtoMQ against the api-v2 protos:

```bash
cd ~/ProtoMQ
npm install
echo '{ "protobufSource": "../Wippersnapper_Protobuf/proto" }' > .env.json
npm run import-protos
npm run build-web
```

Check it starts, then stop it (Ctrl-C). The tests start and stop their own
broker, so don't leave one running on port 1884:

```bash
node main.js --mqtt-port=1884 --http-port=5173
```

Rerun `npm run import-protos` whenever Wippersnapper_Protobuf changes. CI
(`build-hil.yml`'s `hil-test` job) resets `~/ProtoMQ` to `hil-work` and
re-imports the protos before every run.

## 7. This repo and the Python venv

```bash
git clone https://github.com/adafruit/Adafruit_Wippersnapper_Arduino.git
cd Adafruit_Wippersnapper_Arduino/hil
python3 -m venv --system-site-packages venv   # Pi 5 Blinka needs the apt python3-lgpio
source venv/bin/activate
pip install --upgrade adafruit-python-shell
wget https://raw.githubusercontent.com/adafruit/Raspberry-Pi-Installer-Scripts/master/raspi-blinka.py
sudo -E env PATH=$PATH python3 raspi-blinka.py   # enables I2C, installs Blinka into the venv; reboots
```

After the reboot:

```bash
cd Adafruit_Wippersnapper_Arduino/hil
source venv/bin/activate
pip install -r requirements.txt
```

## 8. Credentials

```bash
mkdir -p ~/.config/hil
cp creds.env.example ~/.config/hil/creds.env
chmod 600 ~/.config/hil/creds.env
nano ~/.config/hil/creds.env
```

Fill in `HIL_IO_USERNAME`, `HIL_IO_KEY`, `HIL_WIFI_SSID` and
`HIL_WIFI_PASSWORD`. The WiFi network must be one the DUT can join and
from which it can reach this host (the DUT connects to the ProtoMQ broker
here, not to Adafruit IO). Set `HIL_PROTOMQ_HOST` if the DUT reaches this
host at an address other than its LAN IP. Never commit this file.

`run_firmware_suite.sh` loads it itself. For manual pytest runs, add this to
`~/.bashrc`:

```bash
if [ -f ~/.config/hil/creds.env ]; then set -a; . ~/.config/hil/creds.env; set +a; fi
```

## 9. Firmware

Manual (local) test runs flash the build in the board entry's
`firmware_dir`. CI never uses it: it flashes its own build artifact. The dir
must hold exactly one `*.combined.bin` and one `*.partitions.bin`, e.g.:

```
/var/lib/hil/firmware/feather_esp32_v2/
  wippersnapper.feather_esp32_v2.littlefs.<version>.combined.bin
  wippersnapper.feather_esp32_v2.littlefs.<version>.partitions.bin
  ... (bootloader, boot_app0, elf, map: ignored)
```

Use a build with `WS_HIL_BUILD` defined (`build-hil.yml` writes
`src/ws_hil_config.h` for this), e.g. the `hil-firmware-<board>` artifact
from a `build-hil.yml` run. To test a different dir without editing the
board entry, pass `--firmware-dir` (or set `FIRMWARE_DIR` for
`run_firmware_suite.sh`).

Keep `firmware_dir` outside your home directory so the `runner` user can read
it (`/home/pi` is mode 0700):

```bash
sudo install -d -o "$USER" -g runner -m 2750 /var/lib/hil/firmware /var/lib/hil/firmware/feather_esp32_v2
```

## 10. Board entry

Edit `hil-boards.json` (or pass your own file with `--boards`):

- `board`: the name passed to `--board`
- `wippersnapper_boards_id`: the board's folder in Wippersnapper_Boards
- `chip`, `flash_baud`, `read_baud`, `auto_reset`: esptool and serial settings
- `location`: the uhubctl `hub` and `port` from step 3
- `firmware_dir`: from step 9
- `smoke_tests`, `api_tests`, `system_tests`, `skip_tests`: which tests run in each suite
  and which are skipped. A `skip_tests` item is a test path, or a group
  `{"reason": "...", "tests": [paths]}` whose reason shows in each skip
  message (e.g. hardware that isn't wired up yet).
- `probes`: how the host is wired to the DUT; see [README.md](README.md#probes).
  Tests whose probe is missing are skipped, so start with none if the
  wiring isn't done yet.

Check the host-side I2C probes show up (e.g. MCP23017 at `0x20`, MCP4728
at `0x60`):

```bash
i2cdetect -y 1
```

## 11. Smoke test

With the DUT plugged into the hub port, from `hil/`:

```bash
source venv/bin/activate
pytest tests_hil_board_utils/test_hil_probe.py --log-cli-level=INFO   # host probes
pytest firmware/checkin/ --board feather_esp32_v2 --log-cli-level=INFO  # flash + ProtoMQ + checkin
```

If checkin passes, flashing, port power, serial, the broker and the
credentials all work.

## 12. Running the tests

Manually, from `hil/` with the venv active:

```bash
pytest firmware --board feather_esp32_v2 --suite smoke --log-cli-level=INFO
pytest firmware --board feather_esp32_v2 --suite api --log-cli-level=INFO
pytest firmware --board feather_esp32_v2 --suite system --log-cli-level=INFO
pytest firmware/provisioning/ --log-cli-level=INFO   # one folder
pytest firmware -k io_user                           # by name
pytest firmware --suite api --run-slow               # include slow (sleep soak) tests
```

Useful options: `--serial-log-dir DIR` (serial and `<test>.protomq.log`
logs per test), `--firmware-dir DIR`, `--boards FILE`, `--uhubctl PATH`,
`--sudo`, `--timeout=600`.

The way CI runs them:

```bash
cd hil
BOARD=feather_esp32_v2 LOG_DIR=/tmp/hil-logs ./run_firmware_suite.sh smoke
BOARD=feather_esp32_v2 LOG_DIR=/tmp/hil-logs ./run_firmware_suite.sh api
BOARD=feather_esp32_v2 LOG_DIR=/tmp/hil-logs ./run_firmware_suite.sh system
```

This writes `junit-<suite>.xml` and the serial logs to `LOG_DIR`. Create
`LOG_DIR` first.

## 13. Self-hosted CI runner (optional)

To have `build-hil.yml` run on this host, run the RUN-2 installer. It
creates an unprivileged `runner` user, registers the runner as `ws-hil-01`
(label `ws-hil-01`) and installs it as a systemd service that survives
reboots and crashes. Get a registration token from repo Settings -> Actions
-> Runners -> New self-hosted runner, then, from `hil/`:

```bash
read -rs RUNNER_REG_TOKEN && export RUNNER_REG_TOKEN
sudo --preserve-env=RUNNER_REG_TOKEN setup/install-runner-service.sh
unset RUNNER_REG_TOKEN
sudo setup/test-runner-service.sh --no-disrupt setup/install-runner-service.sh   # acceptance test
```

Jobs run as `runner`, so `~` in a job is `/home/runner` (mode 0700), not
your home. The installer also sets up what the jobs need there:

- `~/.config/hil/creds.env`: a copy of your `~/.config/hil/creds.env` from
  step 8 (or `HIL_CREDS_SRC`). Re-run the installer after you change your
  copy.
- `~/ProtoMQ`: ProtoMQ's `hil-work` branch, set up as in step 6.

Jobs don't use your pipx `esptool` (step 4): each job installs the version
pinned in `hil/requirements.txt` into its venv.

Re-running the installer on a configured host needs no token and doesn't
restart or re-register the runner. Every job re-clones the three
Wippersnapper repos, resets `~/ProtoMQ` to `hil-work` and re-imports the
protos. It flashes the run's build artifact, not `firmware_dir`, and creates
its own `hil/venv` in the checkout.

## Troubleshooting

| Symptom | Check |
|---------|-------|
| `mklittlefs not found on PATH` | step 5; `which mklittlefs` |
| `no working esptool found on PATH` | step 4; `esptool version` |
| uhubctl permission denied | step 3: re-run `setup/install-hw-access.sh`; you're in `plugdev` (`id`); the hub/port is in `hil-boards.json` |
| DUT serial port not found | `location` hub/port match `uhubctl` output; the port is powered |
| `node not found on PATH` | step 1; `node --version` (18+) |
| ProtoMQ port in use | a broker left running: `pgrep -af 'node main.js'`, then kill it |
| DUT never checks in | `HIL_PROTOMQ_HOST` is reachable from the DUT's WiFi; check `<test>.protomq.log` and the serial log |
| Probe tests skipped | the board entry has no such probe, or it's not on `i2cdetect -y 1` |
| `$HIL_... is not set` | `creds.env` not sourced (step 8) |

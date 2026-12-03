"""
Cross-platform HIL tests for the pwm component: the duty cycle the broker
asks for is the duty the pin shows, on every architecture WipperSnapper v2
builds for (ESP32 family, ESP8266, RP2040/RP2350, SAMD), and pwm.Add's
is_inverted turns the pin active-low.

They sit beside test_pwm.py (Brent's, ESP32 LEDC-specific) and leave it
untouched. Every check is a fraction of full scale, turned into a broker
duty_cycle by duty_counts() alone, so the duty contract is one constant:
PROTOCOL_DUTY_BITS.

Exercises:
- `src/components/pwm/controller.cpp::Handle_PWM_Add()` (is_inverted)
- `src/components/pwm/hardware.cpp::attach()` (resolution, frequency on
  non-ESP32 cores)
- `src/components/pwm/hardware.cpp::writeDutyCycle()` (scaling, inversion)
- `src/components/pwm/hardware.cpp::detach()`

Platform coverage: the harness flashes with esptool merged images only
(hil_board_utils.ESP_BOOTLOADER_OFFSETS), so on ESP8266, RP2 and SAMD these
tests skip with that reason until the harness can flash those chips. The
pwm_input probe may be Brent's pi_gpio or hil_power_bridge's siglent_scpi
scope probe.
"""

import logging

import pytest

import hil_board_utils

log = logging.getLogger("hil.pwm.platforms")

# The duty contract: duty_cycle is 0..65535 (16-bit) whatever the pin's
# resolution, and the firmware scales it to the chip's own
# (adafruit/Adafruit_Wippersnapper_Arduino#1188,
# adafruit/Wippersnapper_Protobuf#244). None would mean the old counts at the
# Add's resolution (adafruit/Adafruit_Wippersnapper_Arduino#1051).
PROTOCOL_DUTY_BITS = 16

# Maximum time to wait for the DUT to check in, in seconds.
CHECKIN_TIMEOUT = 30
# The broker's default PWM frequency, in Hz, and resolution, in bits.
DEFAULT_FREQUENCY = 5000
DEFAULT_RESOLUTION = 12
# Maximum time to wait for the DUT to report an error after a message.
ERROR_WINDOW = 3
# Periods the pulse probe measures the duty over.
DUTY_PERIODS = 100
# The probe's duty error (Brent's pi_gpio figure; the scope is tighter).
PROBE_DUTY_ERROR = 0.006
# The measured period may be this far from the requested frequency's.
PERIOD_TOLERANCE = 0.01
# Fractions of full scale written, clear of 0% and 100%.
SCAN_FRACTIONS = (0.10, 0.25, 0.50, 0.75, 0.90)
# Quiet window for a pin held fully on or off, in seconds.
QUIET_WINDOW = 0.5

WRITE_LOG = (r"\[pwm\] Wrote to pin: {pin}\[pwm\] Message type: 2"
             r"\[pwm\] Payload value: {value}\b")

# What each architecture's PWM can do, as the firmware should drive it.
# resolutions: Add resolutions the duty scan covers on that core.
# sets_frequency: whether the core can run the Add's frequency (the Arduino
# SAMD core has no analogWriteFreq(), so its period isn't checked).
PLATFORMS = {
    "esp32": {"resolutions": (8, 10, 12), "sets_frequency": True},
    "esp8266": {"resolutions": (8, 10, 12), "sets_frequency": True},
    "rp2": {"resolutions": (8, 10, 12), "sets_frequency": True},
    "samd": {"resolutions": (8, 10, 12), "sets_frequency": False},
}
# The ESP8266 Feather's built-in LED pin, which is active-low.
ESP8266_LED_PIN = "D0"


def platform_of(chip):
    """The PLATFORMS key for a board entry's chip."""
    chip = (chip or "").lower()
    if chip.startswith("esp32"):
        return "esp32"
    if chip == "esp8266":
        return "esp8266"
    if chip.startswith("rp2"):
        return "rp2"
    if chip.startswith("samd"):
        return "samd"
    raise ValueError(f"no PWM expectations for chip {chip!r}")


def duty_counts(fraction, resolution):
    """The broker duty_cycle for fraction (0-1) of full scale."""
    bits = PROTOCOL_DUTY_BITS or resolution
    full = 2 ** bits
    return min(round(fraction * full), full - 1)


def full_on(resolution):
    """The broker duty_cycle that holds the pin fully on."""
    return 2 ** (PROTOCOL_DUTY_BITS or resolution) - 1


@pytest.fixture(autouse=True)
def platform(board):
    """This board's PLATFORMS entry; skips when the harness can't flash the
    chip (it runs before flashed_board, so nothing is touched)."""
    try:
        name = platform_of(board.chip)
    except ValueError as e:
        pytest.skip(str(e))
    if board.chip not in hil_board_utils.ESP_BOOTLOADER_OFFSETS:
        pytest.skip(f"the harness can't flash {board.chip} yet: it writes "
                    f"esptool merged images for ESP32-family chips only")
    return {"name": name, **PLATFORMS[name]}


@pytest.fixture
def pwm_pin(pulse_probe):
    """The DUT's PWM pin under test: the first pin in the pwm_input probe's
    pin_map, which the probe measures."""
    return next(iter(pulse_probe.pin_map))


# Edge-rate headroom a probe needs over the signal ("a couple of times").
PROBE_OVERSAMPLE = 2


def _require(pulse_probe, frequency):
    """Skip unless the pwm_input probe can follow a ``frequency`` Hz PWM
    signal at PROBE_OVERSAMPLE x and time an edge within PROBE_DUTY_ERROR
    of a period. Probes that declare no capabilities (Brent's own
    PulseInProbe) are assumed capable; hil_power_bridge's declare theirs."""
    caps = getattr(pulse_probe, "capabilities", None)
    why = caps and caps.shortfall(frequency, "digital", PROBE_OVERSAMPLE,
                                  PROBE_DUTY_ERROR)
    if why:
        pytest.skip(f"pwm_input probe can't measure {frequency} Hz: {why}")


def _add(serial, protomq, uid, pin, frequency=DEFAULT_FREQUENCY,
         resolution=DEFAULT_RESOLUTION, inverted=False):
    """pwm.Add pin, expect the DUT to attach it with no error."""
    add = {"pin": pin, "frequency": frequency, "resolution": resolution}
    if inverted:
        add["isInverted"] = True
    protomq.publish(uid, {"pwm": {"add": add}})
    protomq.expect_b2d_message(uid, "pwm.add", match=add, timeout=5)
    serial.expect(rf"^\[pwm\] Attached pin: {pin}", timeout=CHECKIN_TIMEOUT)
    protomq.assert_no_d2b_message(uid, "error.component", match={"pin": pin},
                                  within=ERROR_WINDOW)


def _write(serial, protomq, uid, pin, duty_cycle):
    """pwm.Write duty_cycle to pin, expect the DUT to apply it with no
    error."""
    write = {"pin": pin, "dutyCycle": duty_cycle}
    protomq.publish(uid, {"pwm": {"write": write}})
    protomq.expect_b2d_message(uid, "pwm.write", match=write, timeout=5)
    serial.expect(WRITE_LOG.format(pin=pin, value=duty_cycle), timeout=5)
    protomq.assert_no_d2b_message(uid, "error.component", match={"pin": pin},
                                  within=ERROR_WINDOW)


def _remove(serial, protomq, uid, pin):
    """pwm.Remove pin, expect the DUT to release it with no error."""
    protomq.publish(uid, {"pwm": {"remove": {"pin": pin}}})
    serial.expect(rf"^\[pwm\] Removed pin: {pin}", timeout=CHECKIN_TIMEOUT)
    protomq.assert_no_d2b_message(uid, "error.component", match={"pin": pin},
                                  within=ERROR_WINDOW)


def _assert_duty(pulse_probe, pin, fraction, resolution, platform,
                 frequency=DEFAULT_FREQUENCY, what=""):
    """The pin runs at fraction duty, within 1 LSB of the resolution plus
    the probe's error, and at frequency where the core can set it."""
    duty, period_us = pulse_probe.measure(pin, periods=DUTY_PERIODS)
    tolerance = 1 / 2 ** resolution + PROBE_DUTY_ERROR
    assert abs(duty - fraction) <= tolerance, (
        f"{platform['name']} {pin}{what} at {resolution}-bit: measured "
        f"{duty:.3%}, expected {fraction:.3%} +/- {tolerance:.3%}")
    if platform["sets_frequency"]:
        expected = 1e6 / frequency
        assert abs(period_us - expected) <= PERIOD_TOLERANCE * expected, (
            f"{platform['name']} {pin}{what}: period {period_us:.2f}us, "
            f"expected {expected:.0f}us ({frequency} Hz) "
            f"+/- {PERIOD_TOLERANCE:.0%}")


def _assert_still(pulse_probe, pin, level, what=""):
    """No edges for QUIET_WINDOW and the line reads level."""
    count = pulse_probe.count_pulses(pin, QUIET_WINDOW)
    assert count == 0, (
        f"{pin}{what} should be still but had {count} pulses in "
        f"{QUIET_WINDOW}s")
    assert pulse_probe.level(pin) == level, (
        f"{pin}{what} should read {'HIGH' if level else 'LOW'}")


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
@pytest.mark.parametrize("resolution", (8, 10, 12))
def test_pwm_duty_scan(board, board_definition, secrets_name, flashed_board,
                       serial, power, device_uid, protomq, pulse_probe,
                       pwm_pin, checkin, platform, resolution):
    """Each fraction of full scale the broker writes is the duty the pin
    shows, at every resolution the platform covers."""
    if resolution not in platform["resolutions"]:
        pytest.skip(f"{platform['name']} doesn't cover {resolution}-bit")
    # --- Arrange ------------------------------------------------------
    _require(pulse_probe, DEFAULT_FREQUENCY)
    uid = checkin()
    _add(serial, protomq, uid, pwm_pin, resolution=resolution)

    # --- Act / Assert -------------------------------------------------
    for fraction in SCAN_FRACTIONS:
        _write(serial, protomq, uid, pwm_pin,
               duty_counts(fraction, resolution))
        _assert_duty(pulse_probe, pwm_pin, fraction, resolution, platform)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_pwm_full_scale_and_zero(board, board_definition, secrets_name,
                                 flashed_board, serial, power, device_uid,
                                 protomq, pulse_probe, pwm_pin, checkin,
                                 platform):
    """Full scale holds the pin HIGH (100%, not a sliver of it: the bug
    seen on 2026-12-02 was 6.23%, 255 written at 12-bit), and 0 holds it
    LOW."""
    # --- Arrange ------------------------------------------------------
    _require(pulse_probe, DEFAULT_FREQUENCY)
    uid = checkin()
    _add(serial, protomq, uid, pwm_pin)
    _write(serial, protomq, uid, pwm_pin,
           duty_counts(0.5, DEFAULT_RESOLUTION))
    _assert_duty(pulse_probe, pwm_pin, 0.5, DEFAULT_RESOLUTION, platform)

    # --- Act / Assert -------------------------------------------------
    _write(serial, protomq, uid, pwm_pin, full_on(DEFAULT_RESOLUTION))
    _assert_still(pulse_probe, pwm_pin, level=True, what=" at full scale")
    _write(serial, protomq, uid, pwm_pin, 0)
    _assert_still(pulse_probe, pwm_pin, level=False, what=" at 0")


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
@pytest.mark.parametrize("frequency", (1000, 2000))
def test_pwm_frequency(board, board_definition, secrets_name, flashed_board,
                       serial, power, device_uid, protomq, pulse_probe,
                       pwm_pin, checkin, platform, frequency):
    """The Add's frequency is the pin's frequency (on ESP8266/RP2 too,
    through analogWriteFreq())."""
    if not platform["sets_frequency"]:
        pytest.skip(f"the {platform['name']} core can't set a PWM frequency")
    # --- Arrange ------------------------------------------------------
    _require(pulse_probe, frequency)
    uid = checkin()
    _add(serial, protomq, uid, pwm_pin, frequency=frequency)

    # --- Act / Assert -------------------------------------------------
    _write(serial, protomq, uid, pwm_pin,
           duty_counts(0.5, DEFAULT_RESOLUTION))
    _assert_duty(pulse_probe, pwm_pin, 0.5, DEFAULT_RESOLUTION, platform,
                 frequency=frequency)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_pwm_is_inverted(board, board_definition, secrets_name, flashed_board,
                         serial, power, device_uid, protomq, pulse_probe,
                         pwm_pin, checkin, platform):
    """pwm.Add with is_inverted drives the pin active-low: it idles HIGH
    (off) once attached, a duty of f shows as 1 - f, full scale holds it
    LOW and 0 holds it HIGH."""
    # --- Arrange / Act ------------------------------------------------
    _require(pulse_probe, DEFAULT_FREQUENCY)
    uid = checkin()
    _add(serial, protomq, uid, pwm_pin, inverted=True)

    # --- Assert -------------------------------------------------------
    # Attached, not yet written: logical off, which is HIGH
    _assert_still(pulse_probe, pwm_pin, level=True,
                  what=" (inverted, before any write)")
    for fraction in SCAN_FRACTIONS:
        _write(serial, protomq, uid, pwm_pin,
               duty_counts(fraction, DEFAULT_RESOLUTION))
        _assert_duty(pulse_probe, pwm_pin, 1 - fraction, DEFAULT_RESOLUTION,
                     platform, what=f" (inverted, wrote {fraction:.0%})")
    _write(serial, protomq, uid, pwm_pin, full_on(DEFAULT_RESOLUTION))
    _assert_still(pulse_probe, pwm_pin, level=False,
                  what=" (inverted, full scale)")
    _write(serial, protomq, uid, pwm_pin, 0)
    _assert_still(pulse_probe, pwm_pin, level=True, what=" (inverted, 0)")


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_pwm_esp8266_inverts_only_when_asked(board, board_definition,
                                             secrets_name, flashed_board,
                                             serial, power, device_uid,
                                             protomq, pulse_probe, pwm_pin,
                                             checkin, platform):
    """On the ESP8266 Feather only its active-low LED pin is inverted
    (by the broker's is_inverted), not every PWM pin: a plain Add on another
    pin runs at the duty written. Firmware up to 2026-12-02 flipped every
    native pin whenever STATUS_LED_PIN was defined."""
    if platform["name"] != "esp8266":
        pytest.skip("ESP8266-only")
    assert pwm_pin != ESP8266_LED_PIN, (
        f"wire the pwm_input probe to a pin other than the LED pin "
        f"{ESP8266_LED_PIN}")
    # --- Arrange ------------------------------------------------------
    _require(pulse_probe, DEFAULT_FREQUENCY)
    uid = checkin()
    _add(serial, protomq, uid, pwm_pin)

    # --- Act / Assert -------------------------------------------------
    _write(serial, protomq, uid, pwm_pin,
           duty_counts(0.25, DEFAULT_RESOLUTION))
    _assert_duty(pulse_probe, pwm_pin, 0.25, DEFAULT_RESOLUTION, platform,
                 what=" (not inverted)")
    _write(serial, protomq, uid, pwm_pin, 0)
    _assert_still(pulse_probe, pwm_pin, level=False, what=" (not inverted, 0)")
    _remove(serial, protomq, uid, pwm_pin)

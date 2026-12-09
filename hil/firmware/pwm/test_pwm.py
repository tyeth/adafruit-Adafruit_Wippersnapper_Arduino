"""
HIL tests for Adafruit Wippersnapper firmware's pwm component.

Exercises:
- `src/components/pwm/controller.cpp::Router()`
- `src/components/pwm/controller.cpp::Handle_PWM_Add()`
- `src/components/pwm/controller.cpp::Handle_PWM_Write()`
- `src/components/pwm/hardware.cpp::attach()`
- `src/components/pwm/hardware.cpp::writeDutyCycle()`
- `src/components/pwm/hardware.cpp::analogWrite()` (ESP32's ledcWrite())
- `src/components/pwm/controller.cpp::Handle_PWM_Remove()`
- `src/components/pwm/hardware.cpp::detach()`
"""

import logging
import re
import time

import pytest


log = logging.getLogger("hil.pwm")

# Maximum time to wait for the DUT to check in, in seconds.
CHECKIN_TIMEOUT = 30
# The broker's default fixed PWM frequency, in Hz.
DEFAULT_FREQUENCY = 5000
# The broker's default PWM resolution, in bits: the ESP32 LEDC timer's.
DEFAULT_RESOLUTION = 12
# pwm.Write.duty_cycle's full scale: a fixed 0-65535 whatever the pin's
# resolution, which the firmware scales to the pin's own
# (adafruit/Adafruit_Wippersnapper_Arduino#1188).
DUTY_FULL_SCALE = 65535
# 25%, 50% and 75% of full scale.
DUTY_25, DUTY_50, DUTY_75 = 16384, 32768, 49152
# Maximum time to wait for the DUT to report an error after handling a message, in seconds.
ERROR_WINDOW = 3
# Number of PWM periods the pulse probe measures the duty over.
DUTY_PERIODS = 100
# Maximum acceptable error for the pulse probe's measured duty.
PROBE_DUTY_ERROR = 0.006  # Pi GPIO probe jitter at 5 kHz: seen up to +/-0.53%
# Period tolerance for the pulse probe's measured period.
PERIOD_TOLERANCE = 0.005
# Duty cycles to scan during tests, as fractions of full scale.
SCAN_DUTIES = (0.10, 0.25, 0.50, 0.75, 0.90)
# Quiet window after a write during which no edges should be detected.
QUIET_WINDOW = 0.5

# Regular expression to match the DUT's write log line for a given pin and value.
WRITE_LOG = (r"\[pwm\] Wrote to pin: {pin}\[pwm\] Message type: 2"
             r"\[pwm\] Payload value: {value}\b")

# The same for a frequency (tone) write, payload type 3.
TONE_LOG = (r"\[pwm\] Wrote to pin: {pin}\[pwm\] Message type: 3"
            r"\[pwm\] Payload value: {value}\b")
# A tone frequency ledcWriteTone() hits exactly: 80 MHz / 2^10 / 78.125, so
# the frequency writeTone() returns equals the one asked for and the write
# succeeds (Handle_PWM_Write() compares them).
TONE_FREQUENCY = 1000
# ledcWriteTone() always reconfigures the pin's LEDC timer to 10 bits.
TONE_RESOLUTION = 10

# How far the first period at a new duty may come before the write's printf line.
# The line reaches the host ~10.8ms after ledcWrite() on the Feather ESP32 V2,
# ~7ms to send it at 115200 baud plus the USB-UART bridge's buffering
WRITE_LATENCY_BOUND = -0.012
# How long to keep recording after the write's printf line
RECORD_AFTER_WRITE = 0.3
# Maximum number of pulses to record after the write's printf line
RECORD_MAX_PULSES = 30000

# Tolerances for period and duty measurements during transitions.
PERIOD_DUTY_TOLERANCE = 0.03
PERIOD_LENGTH_TOLERANCE = 0.05

# Maximum number of periods that may be in transition between old and new duty.
MAX_TRANSITION_PERIODS = 1

# The smallest duty cycle above full scale, which the DUT must reject, and
# the maximum valid LEDC frequency for the tests.
OVER_FULL_SCALE = DUTY_FULL_SCALE + 1
MAX_LEDC_FREQ = 1_000_000
# Lines the DUT prints when it crashes or reboots.
CRASH_RE = re.compile(r"Guru Meditation|Backtrace:|rst:0x|ESP Reset Reason")


@pytest.fixture
def pwm_pin(pulse_probe):
    """The DUT's PWM output pin under test: the first pin in the board
    entry's pwm_input probe's pin_map, which the pulse probe measures."""
    return next(iter(pulse_probe.pin_map))


def _add(serial, protomq, uid, pin, frequency=DEFAULT_FREQUENCY,
         resolution=DEFAULT_RESOLUTION, inverted=False):
    """Send a pwm.Add for pin at frequency and resolution, active-low if
    inverted, leaving the initial write empty, and expect the DUT to
    attach it."""
    add = {"pin": pin, "frequency": frequency, "resolution": resolution}
    if inverted:
        add["isInverted"] = True
    protomq.publish(uid, {"pwm": {"add": add}})
    protomq.expect_b2d_message(uid, "pwm.add", match=add, timeout=5)

    # Handle_PWM_Add() logs the pin, without a newline, only once attach()
    # succeeds; on failure it publishes a component error instead
    serial.expect(rf"^\[pwm\] Attached pin: {pin}", timeout=CHECKIN_TIMEOUT)
    protomq.assert_no_d2b_message(uid, "error.component", match={"pin": pin},
                                  within=ERROR_WINDOW)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_pwm_add(board, board_definition, secrets_name, flashed_board,
                 serial, power, device_uid, protomq, pwm_pin, checkin):
    # --- Arrange ------------------------------------------------------
    # DUT checks in
    uid = checkin()

    # --- Act / Assert -------------------------------------------------
    # The broker adds the PWM pin at 5 kHz, 12-bit and the DUT attaches it
    _add(serial, protomq, uid, pwm_pin)


def _write_duty(serial, protomq, uid, pin, duty_cycle):
    """Send a pwm.Write of duty_cycle to pin and expect the DUT to apply
    it and report no error for it."""
    write = {"pin": pin, "dutyCycle": duty_cycle}
    protomq.publish(uid, {"pwm": {"write": write}})
    protomq.expect_b2d_message(uid, "pwm.write", match=write, timeout=5)
    serial.expect(WRITE_LOG.format(pin=pin, value=duty_cycle), timeout=5)
    # Handle_PWM_Write() publishes a component error on failure. This also
    # gives the DUT time to apply the write.
    protomq.assert_no_d2b_message(uid, "error.component", match={"pin": pin},
                                  within=ERROR_WINDOW)


def _assert_pwm(pulse_probe, pin, duty_cycle, resolution, frequency):
    """Measure pin over DUTY_PERIODS periods and check it runs at
    frequency with duty_cycle's duty: duty_cycle / DUTY_FULL_SCALE, which
    the firmware scales to the pin's resolution, so the duty may be off by
    1 LSB of that resolution plus the probe's error."""
    duty, period_us = pulse_probe.measure(pin, periods=DUTY_PERIODS)

    full_scale = DUTY_FULL_SCALE
    expected = duty_cycle / full_scale
    tolerance = 1 / 2 ** resolution + PROBE_DUTY_ERROR
    assert abs(duty - expected) <= tolerance, (
        f"{pin} dutyCycle {duty_cycle}/{full_scale}: measured {duty:.3%}, "
        f"expected {expected:.3%} +/- {tolerance:.3%} "
        f"(period {period_us:.2f}us)")
    expected_period = 1e6 / frequency
    assert abs(period_us - expected_period) <= (
        PERIOD_TOLERANCE * expected_period), (
        f"{pin} dutyCycle {duty_cycle}/{full_scale}: measured period "
        f"{period_us:.2f}us, expected {expected_period:.0f}us "
        f"+/- {PERIOD_TOLERANCE:.1%}")


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_pwm_duty_cycle_sweep(board, board_definition, secrets_name,
                              flashed_board, serial, power, device_uid,
                              protomq, pulse_probe, pwm_pin, checkin):
    """Writing the PWM pin 25%, 50% and 75% duty drives it at each duty,
    at the Add's frequency, as the pulse probe measures."""
    # --- Arrange ------------------------------------------------------
    # DUT checks in and adds the PWM pin at 5 kHz, 12-bit
    uid = checkin()
    _add(serial, protomq, uid, pwm_pin)

    # --- Act / Assert -------------------------------------------------
    # The broker sweeps the PWM pin through 25%, 50% and 75% duty, and the
    # pulse probe measures each over DUTY_PERIODS periods
    for duty_cycle in (DUTY_25, DUTY_50, DUTY_75):
        _write_duty(serial, protomq, uid, pwm_pin, duty_cycle)
        _assert_pwm(pulse_probe, pwm_pin, duty_cycle, DEFAULT_RESOLUTION,
                    DEFAULT_FREQUENCY)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
@pytest.mark.parametrize("resolution", [10, 12])
def test_pwm_ledc_duty_scan(board, board_definition, secrets_name,
                            flashed_board, serial, power, device_uid,
                            protomq, pulse_probe, pwm_pin, checkin,
                            resolution):
    # --- Arrange ------------------------------------------------------
    # DUT checks in and adds the PWM pin at 5 kHz and resolution, which
    # ledcAttach() sets the LEDC timer to: 2 ** resolution steps a period
    uid = checkin()
    _add(serial, protomq, uid, pwm_pin, resolution=resolution)

    # --- Act / Assert -------------------------------------------------
    # The broker scans the duty across SCAN_DUTIES of the 16-bit full
    # scale, e.g. 32768 for 50%, which the firmware scales to the LEDC
    # timer's resolution (2048/4096 at 12-bit) for the pulse probe to
    # measure that duty
    for fraction in SCAN_DUTIES:
        duty_cycle = round(fraction * DUTY_FULL_SCALE)
        _write_duty(serial, protomq, uid, pwm_pin, duty_cycle)
        _assert_pwm(pulse_probe, pwm_pin, duty_cycle, resolution,
                    DEFAULT_FREQUENCY)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_pwm_duty_min_max_cycle(board, board_definition, secrets_name,
                            flashed_board, serial, power, device_uid,
                            protomq, pulse_probe, pwm_pin, checkin):
    """The duty's top end, 65535, holds the pin fully on (100%), and 0
    holds it fully off (0%)."""
    # --- Arrange ------------------------------------------------------
    # DUT checks in and adds the PWM pin at 5 kHz, 12-bit, running at 50%
    # so each end is a change from a toggling pin
    uid = checkin()
    _add(serial, protomq, uid, pwm_pin)
    _write_duty(serial, protomq, uid, pwm_pin, DUTY_50)
    _assert_pwm(pulse_probe, pwm_pin, DUTY_50, DEFAULT_RESOLUTION,
                DEFAULT_FREQUENCY)

    # --- Act / Assert -------------------------------------------------
    # Top end: 65535 scales to 2 ** 12, the LEDC timer's fully-on duty,
    # so the pin holds HIGH with no edges
    _write_duty(serial, protomq, uid, pwm_pin, DUTY_FULL_SCALE)
    _assert_quiet(pulse_probe, pwm_pin, level=True)

    # Bottom end: 0 holds the pin LOW with no edges
    _write_duty(serial, protomq, uid, pwm_pin, 0)
    _assert_quiet(pulse_probe, pwm_pin, level=False)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_pwm_inverted(board, board_definition, secrets_name, flashed_board,
                      serial, power, device_uid, protomq, pulse_probe,
                      pwm_pin, checkin):
    """An is_inverted (active-low) pin idles HIGH, logical off, once
    attached, and a 25% duty drives it 75% HIGH."""
    # --- Arrange ------------------------------------------------------
    # DUT checks in
    uid = checkin()

    # --- Act / Assert -------------------------------------------------
    # The broker adds the PWM pin at 5 kHz, 12-bit, active-low: attach()
    # parks it at duty 0, which an inverted pin drives fully HIGH
    _add(serial, protomq, uid, pwm_pin, inverted=True)
    _assert_quiet(pulse_probe, pwm_pin, level=True)

    # 25% drives full - 25%: the pin is HIGH 75% of each period
    _write_duty(serial, protomq, uid, pwm_pin, DUTY_25)
    _assert_pwm(pulse_probe, pwm_pin, DUTY_75, DEFAULT_RESOLUTION,
                DEFAULT_FREQUENCY)


def _write_tone(serial, protomq, uid, pin, frequency):
    """Send a pwm.Write of a tone frequency to pin and expect the DUT to
    play it (ledcWriteTone(): about 50% duty at frequency) with no error."""
    write = {"pin": pin, "frequency": frequency}
    protomq.publish(uid, {"pwm": {"write": write}})
    protomq.expect_b2d_message(uid, "pwm.write", match=write, timeout=5)
    serial.expect(TONE_LOG.format(pin=pin, value=frequency), timeout=5)
    protomq.assert_no_d2b_message(uid, "error.component", match={"pin": pin},
                                  within=ERROR_WINDOW)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_pwm_duty_after_tone(board, board_definition, secrets_name,
                             flashed_board, serial, power, device_uid,
                             protomq, pulse_probe, pwm_pin, checkin):
    """A duty write after a tone scales to the timer ledcWriteTone() left
    behind (10-bit, at the tone's frequency), not the Add's 12-bit timer
    (adafruit/Adafruit_Wippersnapper_Arduino#1190: 25% and 50% came out
    fully on, 1024 and 2048 counts on a 1024-count timer)."""
    # --- Arrange ------------------------------------------------------
    # DUT checks in and adds the PWM pin at 5 kHz, 12-bit
    uid = checkin()
    _add(serial, protomq, uid, pwm_pin)

    # --- Act / Assert -------------------------------------------------
    # The tone: ledcWriteTone() retunes the timer to TONE_FREQUENCY at
    # 10 bits and writes 0x1FF/1024, about 50%
    _write_tone(serial, protomq, uid, pwm_pin, TONE_FREQUENCY)
    _assert_pwm(pulse_probe, pwm_pin, DUTY_50, TONE_RESOLUTION,
                TONE_FREQUENCY)

    # Duty writes after it measure their duty on the 10-bit timer, still at
    # the tone's frequency, instead of holding the pin fully on
    for duty_cycle in (DUTY_25, DUTY_50):
        _write_duty(serial, protomq, uid, pwm_pin, duty_cycle)
        _assert_pwm(pulse_probe, pwm_pin, duty_cycle, TONE_RESOLUTION,
                    TONE_FREQUENCY)


def _remove(serial, protomq, uid, pin):
    """Send a pwm.Remove for pin and expect the DUT to remove it."""
    protomq.publish(uid, {"pwm": {"remove": {"pin": pin}}})
    # Handle_PWM_Remove() logs the pin without a newline
    serial.expect(rf"^\[pwm\] Removed pin: {pin}", timeout=CHECKIN_TIMEOUT)
    protomq.assert_no_d2b_message(uid, "error.component", match={"pin": pin},
                                  within=ERROR_WINDOW)


def _assert_quiet(pulse_probe, pin, level):
    """Check pin shows no edge for QUIET_WINDOW and reads level."""
    count = pulse_probe.count_pulses(pin, QUIET_WINDOW)
    assert count == 0, (
        f"{pin} should be still but had {count} pulses in {QUIET_WINDOW}s")
    assert pulse_probe.level(pin) == level, (
        f"{pin} should read {'HIGH' if level else 'LOW'}")


def _periods(lengths):
    """(start in us from the first pulse, duty, length in us) of each full
    high+low period in a recording, dropping the first, maybe partial,
    pair."""
    periods, start = [], lengths[0] + lengths[1]
    for high, low in zip(lengths[2::2], lengths[3::2]):
        periods.append((start, high / (high + low), high + low))
        start += high + low
    return periods


def _at(period, duty, length):
    """Whether period is at duty and length, within one period's
    tolerance."""
    _, measured, measured_length = period
    return (abs(measured - duty) <= PERIOD_DUTY_TOLERANCE
            and abs(measured_length - length)
            <= PERIOD_LENGTH_TOLERANCE * length)


def _edge_jitter(periods, i, length):
    """Whether off-duty period i is PulseIn timestamping one edge late:
    the right length, and the periods either side at the same duty as
    each other."""
    if not 0 < i < len(periods) - 1:
        return False
    _, before, _ = periods[i - 1]
    _, after, _ = periods[i + 1]
    return (abs(periods[i][2] - length) <= PERIOD_LENGTH_TOLERANCE * length
            and abs(before - after) <= PERIOD_DUTY_TOLERANCE)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_duty_update_timing(board, board_definition, secrets_name,
                                 flashed_board, serial, power, device_uid,
                                 protomq, pulse_probe, pwm_pin, checkin,
                                 record_property):
    """Tests that a duty cycle change shows up before the write's log line.
    """
    # --- Arrange ------------------------------------------------------
    # The PWM pin runs at 25%, 12-bit, 5 kHz
    old, new = DUTY_25, DUTY_75
    full_scale = DUTY_FULL_SCALE
    period_us = 1e6 / DEFAULT_FREQUENCY
    uid = checkin()
    _add(serial, protomq, uid, pwm_pin)
    _write_duty(serial, protomq, uid, pwm_pin, old)
    _assert_pwm(pulse_probe, pwm_pin, old, DEFAULT_RESOLUTION,
                DEFAULT_FREQUENCY)

    # --- Act ----------------------------------------------------------
    # The pulse probe records the pin while the broker changes it to 75%,
    # until RECORD_AFTER_WRITE after the DUT logs the write
    since = serial.mark()
    started = pulse_probe.start_record(pwm_pin, RECORD_MAX_PULSES)
    write = {"pin": pwm_pin, "dutyCycle": new}
    protomq.publish(uid, {"pwm": {"write": write}})
    m = serial.expect(WRITE_LOG.format(pin=pwm_pin, value=new), timeout=5)
    written = next(l.time for l in serial.lines(since)
                   if l.text == m.string)
    time.sleep(RECORD_AFTER_WRITE)
    lengths = pulse_probe.stop_record(pwm_pin)
    protomq.assert_no_d2b_message(uid, "error.component",
                                  match={"pin": pwm_pin}, within=0.1)

    # --- Assert -------------------------------------------------------
    # Every period is at the old duty, then at most MAX_TRANSITION_PERIODS
    # at neither, then every one at the new duty
    periods = _periods(lengths)
    is_old = [_at(p, old / full_scale, period_us) for p in periods]
    is_new = [_at(p, new / full_scale, period_us) for p in periods]
    assert is_old and is_old[0], (
        f"{pwm_pin} wasn't at {old}/{full_scale} when the recording began")
    assert is_new[-1], (
        f"{pwm_pin} isn't at {new}/{full_scale} {RECORD_AFTER_WRITE}s after "
        f"the write was logged: last period {periods[-1]}")
    last_old = max(i for i, o in enumerate(is_old) if o)
    first_new = min(i for i, n in enumerate(is_new) if n)
    assert first_new > last_old, (
        f"{pwm_pin} went back to {old}/{full_scale} after reaching "
        f"{new}/{full_scale}: period {last_old} at {periods[last_old]}")
    stray_old = [i for i in range(last_old) if not is_old[i]]
    stray_new = [i for i in range(first_new, len(periods)) if not is_new[i]]
    garbled = [i for i in stray_old + stray_new
               if not _edge_jitter(periods, i, period_us)]
    assert not garbled, (
        f"{pwm_pin} had garbled periods away from the change: "
        f"{[periods[i] for i in garbled[:5]]}")
    if stray_old or stray_new:
        log.info("%s ignored %d single-period PulseIn edge jitter: %s",
                 pwm_pin, len(stray_old) + len(stray_new),
                 [periods[i] for i in (stray_old + stray_new)[:5]])
    between = first_new - last_old - 1
    assert between <= MAX_TRANSITION_PERIODS, (
        f"{pwm_pin} had {between} periods at neither duty between "
        f"{old} and {new}: {periods[last_old + 1:first_new][:5]}")

    # The first period at the new duty starts before the write's log
    # line, by no more than WRITE_LATENCY_BOUND
    changed = started + periods[first_new][0] / 1e6
    latency = changed - written
    record_property("ao05_latency_ms", round(latency * 1000, 3))
    log.info("%s duty change %+.2fms from the write's log line, %d periods "
             "between", pwm_pin, latency * 1000, between)
    assert WRITE_LATENCY_BOUND <= latency <= 0, (
        f"{pwm_pin} reached {new}/{full_scale} {latency * 1000:+.2f}ms from "
        f"the write's log line, outside {WRITE_LATENCY_BOUND * 1000:.0f} "
        f"to 0ms")


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_pwm_remove(board, board_definition, secrets_name, flashed_board,
                     serial, power, device_uid, protomq, pulse_probe, pwm_pin,
                     checkin):
    """Test removing a PWM pin stops its output and leaves it LOW."""
    # --- Arrange ------------------------------------------------------
    # The PWM pin runs at 50%, 12-bit, 5 kHz
    uid = checkin()
    _add(serial, protomq, uid, pwm_pin)
    _write_duty(serial, protomq, uid, pwm_pin, DUTY_50)
    _assert_pwm(pulse_probe, pwm_pin, DUTY_50, DEFAULT_RESOLUTION,
                DEFAULT_FREQUENCY)

    # --- Act ----------------------------------------------------------
    _remove(serial, protomq, uid, pwm_pin)

    # --- Assert -------------------------------------------------------
    # No edges afterward, and the line reads LOW with the probe's
    # pull-down
    _assert_quiet(pulse_probe, pwm_pin, level=False)


def _modify(serial, protomq, uid, pin, frequency, duty_cycle):
    """Send a pwm.Modify of pin to frequency, 12-bit, with an initial write
    of duty_cycle, and expect the DUT to remove and re-add it with no
    error."""
    add = {"pin": pin, "frequency": frequency,
           "resolution": DEFAULT_RESOLUTION,
           "write": {"pin": pin, "dutyCycle": duty_cycle}}
    modify = {"remove": {"pin": pin}, "add": add}
    protomq.publish(uid, {"pwm": {"modify": modify}})
    protomq.expect_b2d_message(uid, "pwm.modify", match=modify, timeout=5)
    # The remove and add each log their pin without a newline, so they
    # share a line with the add's initial write
    serial.expect(rf"\[pwm\] Removed pin: {pin}\[pwm\] Attached pin: "
                  rf"{pin}\[pwm\] Processing initial write\.\.\.",
                  timeout=CHECKIN_TIMEOUT)
    protomq.assert_no_d2b_message(uid, "error.component", match={"pin": pin},
                                  within=ERROR_WINDOW)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_pwm_modify(board, board_definition, secrets_name, flashed_board,
                     serial, power, device_uid, protomq, pulse_probe,
                     pwm_pin, checkin):
    """Test that a pwm.Modify of the PWM pin's duty and frequency takes
    effect."""
    # --- Arrange ------------------------------------------------------
    # The PWM pin runs at 25%, 12-bit, 5 kHz
    uid = checkin()
    _add(serial, protomq, uid, pwm_pin)
    _write_duty(serial, protomq, uid, pwm_pin, DUTY_25)
    _assert_pwm(pulse_probe, pwm_pin, DUTY_25, DEFAULT_RESOLUTION,
                DEFAULT_FREQUENCY)

    # --- Act / Assert -------------------------------------------------
    # Duty: Modify to 75%, given as the Add's initial write
    _modify(serial, protomq, uid, pwm_pin, DEFAULT_FREQUENCY, DUTY_75)
    _assert_pwm(pulse_probe, pwm_pin, DUTY_75, DEFAULT_RESOLUTION,
                DEFAULT_FREQUENCY)

    # Frequency: Modify to 2 kHz at 50%
    _modify(serial, protomq, uid, pwm_pin, 2000, DUTY_50)
    _assert_pwm(pulse_probe, pwm_pin, DUTY_50, DEFAULT_RESOLUTION, 2000)


def _expect_add_rejected(serial, protomq, uid, pin, frequency,
                         message="Failed to attach pin"):
    """Send a pwm.Add for pin at frequency, 12-bit, and expect the DUT to
    reject it with a component error: message is Handle_PWM_Add()'s own
    check ("Invalid PWM frequency") or attach() failing ("Failed to attach
    pin")."""
    add = {"pin": pin, "frequency": frequency,
           "resolution": DEFAULT_RESOLUTION}
    protomq.publish(uid, {"pwm": {"add": add}})
    protomq.expect_d2b_message(
        uid, "error.component",
        match={"pin": pin, "message": message},
        timeout=CHECKIN_TIMEOUT)


def _expect_write_rejected(protomq, uid, pin, duty_cycle):
    """Send a pwm.Write of an out-of-range duty_cycle and expect the DUT to
    reject it: writeDutyCycle() fails and Handle_PWM_Write() publishes a
    component error."""
    write = {"pin": pin, "dutyCycle": duty_cycle}
    protomq.publish(uid, {"pwm": {"write": write}})
    protomq.expect_b2d_message(uid, "pwm.write", match=write, timeout=5)
    protomq.expect_d2b_message(
        uid, "error.component",
        match={"pin": pin, "message": "Failed to write to pin"},
        timeout=CHECKIN_TIMEOUT)


def _assert_valid_config(serial, protomq, uid, pulse_probe, pin):
    """Add pin at 5 kHz, 12-bit, write 50% and measure it, showing the DUT
    still takes a valid configuration."""
    _add(serial, protomq, uid, pin)
    _write_duty(serial, protomq, uid, pin, DUTY_50)
    _assert_pwm(pulse_probe, pin, DUTY_50, DEFAULT_RESOLUTION, DEFAULT_FREQUENCY)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_pwm_invalid_values(board, board_definition, secrets_name,
                             flashed_board, serial, power, device_uid,
                             protomq, pulse_probe, pwm_pin, checkin):
    """Tests for a duty cycle above maximum and invalid frequencies."""
    # --- Arrange ------------------------------------------------------
    uid = checkin()
    since = serial.mark()
    _add(serial, protomq, uid, pwm_pin)

    # --- Act / Assert -------------------------------------------------
    # Duty outside 0-65535 (above full scale, or negative): the DUT rejects
    # the write with a component error and the pin keeps its last duty
    _write_duty(serial, protomq, uid, pwm_pin, DUTY_50)
    _assert_pwm(pulse_probe, pwm_pin, DUTY_50, DEFAULT_RESOLUTION,
                DEFAULT_FREQUENCY)
    for bad in (OVER_FULL_SCALE, -1):
        _expect_write_rejected(protomq, uid, pwm_pin, bad)
        _assert_pwm(pulse_probe, pwm_pin, DUTY_50, DEFAULT_RESOLUTION,
                    DEFAULT_FREQUENCY)

    # Frequency 0: no broker Add sends it (a variable-frequency piezo
    # attaches at 1 kHz, duty 0), and Handle_PWM_Add() rejects it before
    # attach()
    _expect_add_rejected(serial, protomq, uid, pwm_pin, 0,
                         message="Invalid PWM frequency")
    _assert_valid_config(serial, protomq, uid, pulse_probe, pwm_pin)

    # Frequency beyond what a 12-bit LEDC timer reaches: rejected
    _expect_add_rejected(serial, protomq, uid, pwm_pin, MAX_LEDC_FREQ)
    _assert_valid_config(serial, protomq, uid, pulse_probe, pwm_pin)

    # The DUT didn't crash or reboot throughout
    serial.assert_none(CRASH_RE, since=since)

"""
Component Adds shared by the checkin componentAdds tests
(checkin/test_checkin_component_adds.py) and the runtime components.Add
tests (components/): each Add the broker sends, what the DUT logs when it
applies it, and how to check the component then works. Also the
fixtures both use, which their test modules import.

Needs the i2c, pixels and uart helpers on sys.path, as checkin/conftest.py
and components/conftest.py put them.
"""

import logging
import time

import pytest

import hil_board_utils
import i2c_helpers as i2c
import pixels_helpers as px
import uart_helpers as uart
from hil_sensors import FAST, MUX_SENSORS, SENSORS
from i2c_helpers import INTERVAL_LATE, PERIOD as I2C_PERIOD

log = logging.getLogger("hil.component_adds")

# The digital output and input: D14 starts high from the Add's write, D32
# is a pulled-up input
DIGITAL_OUT = "D14"
DIGITAL_IN = "D32"
# digital.Direction values, as Handle_Digital_Add() prints them
D_INPUT_PULL_UP, D_OUTPUT = 2, 3
# How long a digital pin may take to reach a written or driven value
PIN_TIMEOUT = 2
# Analog: the DAC's voltage, the Add's period (s), and how far a T_RAW
# value may be from it as a fraction of full scale (as test_analog_in.py)
ANALOG_VOLTS = 1.65
ANALOG_PERIOD = 5
RAW_MAX = 2 ** 16
RAW_TOLERANCE = 0.08
# T_RAW, as Handle_Analog_Add() prints it
T_RAW = 18
# Servo: the broker's defaults (as test_servo.py)
SERVO_FREQ = 50
SERVO_MIN_US = 500
SERVO_MAX_US = 2500
SERVO_PERIODS = 25
PULSE_WIDTH_TOLERANCE = 7
# PWM: the broker's defaults, and the Add's initial write, 50% duty
PWM_FREQ = 5000
PWM_RESOLUTION = 12
PWM_DUTY = 2048
PWM_PERIODS = 100
PROBE_DUTY_ERROR = 0.006  # Pi GPIO probe jitter at 5 kHz: seen up to +/-0.53%
PERIOD_TOLERANCE = 0.005
# DS18x20: as test_ds18x20.py
DS_RESOLUTION = 12
DS_PERIOD = 10
CELSIUS = "T_OBJECT_TEMPERATURE"
TEMP_RANGE = (5.0, 50.0)
# How long after its Add the first event of an input or sensor may take
FIRST_EVENT_TIMEOUT = 15
# The sensor the I2C test adds
I2C_DEVICE = "bme688"
# An address in I2C_DEVICE's i2cAddresses with nothing wired to it (the
# BME688's other address): a sensor saved on Adafruit IO, then unplugged
# between boots
UNPLUGGED_ADDRESS = 0x76
UNPLUGGED_ERROR = "Failed to initialize driver, check wiring + address!"
# Pixels: the colors written to an added strand, 0xWWRRGGBB
PIXELS_RED = 0x00FF0000
PIXELS_GREEN = 0x0000FF00
# UART: how long the PMS5003 may take to publish an event holding
# readings, skipping those whose reads all failed while it warms up (as
# test_uart_pms5003.py), and how often to poll the broker
UART_DATA_TIMEOUT = 180
UART_POLL_INTERVAL = 0.5

def power_on(board, power):
    """Power the DUT on, if it isn't, and wait for its serial port."""
    loc = board.entry["location"]
    hil_board_utils._power_on(loc["hub"], loc["port"], **power)
    port = str(hil_board_utils.wait_for_port(board.entry, timeout=15))
    if port != board.port:
        pytest.fail(f"board '{board.name}' came back on {port}, not "
                    f"{board.port}", pytrace=False)


@pytest.fixture(scope="module", autouse=True)
def powered_after_module(board, power):
    """Leave the DUT powered on for the tests after this module's."""
    yield
    power_on(board, power)


@pytest.fixture(autouse=True)
def powered_between_tests(board, power, powered_after_module):
    """Power the DUT on before the test and off after it, so the inputs
    and sensors it added don't keep publishing into the next test."""
    power_on(board, power)
    loc = board.entry["location"]
    yield
    hil_board_utils._power_off(loc["hub"], loc["port"], **power)
    hil_board_utils.wait_for_port_gone(board.entry, timeout=10)
    hil_board_utils.clear_port(board.name)


@pytest.fixture
def analog_pin(dac_probe):
    return next(iter(dac_probe.pin_map))


@pytest.fixture
def pulse_pin(pulse_probe):
    return next(iter(pulse_probe.pin_map))


# --- Adds, and what the DUT logs when it applies each -------------------


def digital_out_add(pin=DIGITAL_OUT):
    return {"pin": pin, "gpioDirection": "D_OUTPUT",
            "write": {"pin": pin, "value": {"boolValue": True}}}


def digital_in_add(pin=DIGITAL_IN):
    return {"pin": pin, "gpioDirection": "D_INPUT_PULL_UP",
            "sampleMode": "SM_EVENT"}


def expect_digital(serial, pin, direction):
    serial.expect(r"^\[digital\] Added new pin:$", timeout=5)
    serial.expect(rf"^Pin Name: {pin.lstrip('D')}$", timeout=5)
    serial.expect(rf"^Direction: {direction}$", timeout=5)


def analog_add(pin):
    return {"pin": pin, "readMode": "T_RAW", "sampleMode": "SM_TIMER",
            "period": ANALOG_PERIOD}


def expect_analog(serial, pin):
    serial.expect(r"^\[analog\] Added new pin:$", timeout=5)
    serial.expect(rf"^Pin Name: {pin}$", timeout=5)
    serial.expect(rf"^Read Mode: {T_RAW}$", timeout=5)


def servo_add(pin):
    return {"servoPin": pin, "freq": SERVO_FREQ,
            "minPulseWidth": SERVO_MIN_US, "maxPulseWidth": SERVO_MAX_US}


def expect_servo(serial, pin):
    # writeMicroseconds() logs without a newline, so it shares the line
    serial.expect(rf"\[servo\] Set Pulse Width: {SERVO_MIN_US} uS on pin: "
                  rf"{pin[1:]}\[servo\] Servo attached to pin: {pin}",
                  timeout=5)


def pwm_add(pin):
    return {"pin": pin, "frequency": PWM_FREQ, "resolution": PWM_RESOLUTION,
            "write": {"pin": pin, "dutyCycle": PWM_DUTY}}


def expect_pwm(serial, pin):
    # "Attached pin: <pin>" has no newline, so the write's log follows it
    serial.expect(rf"\[pwm\] Attached pin: {pin}\[pwm\] Processing initial "
                  r"write\.\.\.", timeout=5)


def ds18x20_add(pin):
    return {"onewirePin": pin, "sensorResolution": DS_RESOLUTION,
            "period": DS_PERIOD, "types": [CELSIUS]}


def expect_ds18x20(serial):
    serial.expect(r"^\[ds18x20\] Handle_Ds18x20Add MESSAGE\.\.\.$", timeout=5)
    serial.expect(r"^\[ds18x\] New Sensor Added!$", timeout=5)


def expect_pixels(serial, strand):
    px.expect_added(serial, strand, timeout=5)


def expect_mux(serial):
    # InitMux() prints no newline on success
    serial.expect(r"\[i2c\] Initializing MUX driver\.\.\.", timeout=5,
                  partial=True)


# --- What each component does once added --------------------------------


def assert_no_component_errors(protomq, uid):
    errors = protomq.d2b_since(uid, "error.component", 0)
    assert not errors, f"expected no error.component, got {errors}"


def assert_digital_out(serial, protomq, probe, uid, pin):
    """pin is high from the Add's write; a digital.Write drives it low."""
    assert probe.value(pin), f"{pin} should be high from the Add's write"
    with probe.expect_digitalout_transition(pin, True, False,
                                            timeout=PIN_TIMEOUT):
        protomq.publish(uid, {"digital": {"write": {
            "pin": pin, "value": {"boolValue": False}}}})


def assert_digital_in(protomq, probe, uid, pin):
    """pin publishes its pulled-up 1, then 0 once the probe drives it low."""
    first = protomq.expect_d2b_message(uid, "digital.event",
                                       match={"pin": pin},
                                       timeout=FIRST_EVENT_TIMEOUT)
    assert first["value"].get("boolValue", False) is True, (
        f"expected {pin}'s pull-up to read 1 first: {first}")
    probe.drive(pin, False)
    try:
        event = protomq.expect_d2b_message(uid, "digital.event",
                                           match={"pin": pin},
                                           timeout=PIN_TIMEOUT)
        assert event["value"].get("boolValue", False) is False, (
            f"expected {pin} to read 0 once driven low: {event}")
    finally:
        probe.release(pin)


def assert_analog(protomq, dac_probe, uid, pin, ref_voltage):
    """With the DAC at ANALOG_VOLTS, pin's next timer event reads near it.
    Events from before the DAC was set are skipped."""
    volts = dac_probe.set_voltage(pin, ANALOG_VOLTS)
    set_at = time.time()
    expected = volts / ref_voltage * RAW_MAX
    deadline = time.monotonic() + FIRST_EVENT_TIMEOUT + ANALOG_PERIOD
    while True:
        event = protomq.expect_d2b_message(
            uid, "analog.event", match={"pin": pin},
            timeout=max(deadline - time.monotonic(), 0.1))
        if protomq.last_d2b_time(uid) > set_at + 0.2:
            break
    value = event["value"].get("floatValue", 0)
    log.info("%s read %.0f, expected %.0f", pin, value, expected)
    assert abs(value - expected) <= RAW_TOLERANCE * RAW_MAX, (
        f"{pin} read {value:.0f}, expected {expected:.0f} +/- "
        f"{RAW_TOLERANCE * RAW_MAX:.0f} for the DAC's {volts:.3f}V")


def assert_pulse(pulse_probe, pin, periods, frequency, duty=None,
                 width_us=None):
    """pin runs at frequency, with duty (a fraction) or a width_us pulse."""
    measured, period_us = pulse_probe.measure(pin, periods=periods)
    log.info("%s: duty %.3f%%, period %.2fus", pin, measured * 100,
             period_us)
    expected_period = 1e6 / frequency
    assert abs(period_us - expected_period) <= (
        PERIOD_TOLERANCE * expected_period), (
        f"{pin}: period {period_us:.2f}us, expected {expected_period:.0f}us")
    if duty is not None:
        tolerance = 1 / 2 ** PWM_RESOLUTION + PROBE_DUTY_ERROR
        assert abs(measured - duty) <= tolerance, (
            f"{pin}: duty {measured:.3%}, expected {duty:.3%} +/- "
            f"{tolerance:.3%}")
    if width_us is not None:
        width = measured * period_us
        assert abs(width - width_us) <= PULSE_WIDTH_TOLERANCE, (
            f"{pin}: pulse {width:.1f}us, expected {width_us}us +/- "
            f"{PULSE_WIDTH_TOLERANCE}us")


def assert_ds18x20(protomq, uid, pin):
    event = protomq.expect_d2b_message(uid, "ds18x20.event",
                                       match={"onewirePin": pin},
                                       timeout=FIRST_EVENT_TIMEOUT)
    events = event.get("events", [])
    assert [e.get("type") for e in events] == [CELSIUS], event
    value = events[0].get("floatValue")
    assert value is not None and TEMP_RANGE[0] <= value <= TEMP_RANGE[1], (
        f"expected {CELSIUS} {TEMP_RANGE}, got {value}: {event}")


def assert_pixels_lit(hil_camera, color_name):
    """The camera sees the strand lit in color_name."""
    capture = hil_camera()
    log.info("%s saw %s (%s)", capture["model"],
             capture["result"]["neopixel"], capture["image"])
    assert capture["result"]["neopixel"] == {
        "pixels_power_status": "on", "pixels_color": color_name}, capture


def assert_uart(protomq, uid, add):
    """The PMS5003 publishes an event holding its readings."""
    uart.expect_event(protomq, uid, add, UART_DATA_TIMEOUT,
                      interval=UART_POLL_INTERVAL, with_data=True)


def assert_i2c_events(protomq, uid, sensors):
    """A full i2c.Event from each (dev, types, value_range, space)."""
    for dev, types, value_range, space in sensors:
        i2c.full_events_on(protomq, uid, dev, space, types, 0, 1,
                           FIRST_EVENT_TIMEOUT + I2C_PERIOD + INTERVAL_LATE,
                           value_range)


# --- Everything wired to the DUT --------------------------------------------


def all_i2c(i2c_devices, i2c_address_space, i2c_mux, component_definition):
    """[(I2cDevice, types, value_range, address space, fast)] for every
    sensor in SENSORS the i2c_bus probe lists on the bus, then every one in
    MUX_SENSORS on each mux channel the probe lists it on."""
    sensors = []
    for name, (address, value_range, _, speed) in SENSORS.items():
        if address in i2c_devices.addresses:
            dev = i2c.device(i2c_devices, component_definition, name, address)
            sensors.append((dev, dev.types(), value_range, i2c_address_space,
                            speed == FAST))
    for name, (address, value_range, _, speed) in MUX_SENSORS.items():
        dev, channels = i2c.mux_device(i2c_mux, component_definition, name,
                                       address)
        for channel in channels:
            space = i2c.mux_address_space(i2c_address_space, i2c_mux, channel)
            sensors.append((dev, dev.types(), value_range, space,
                            speed == FAST))
    return sensors


def optional_fixture(request, name):
    """The fixture name's value, or None if it skips the test (the board
    entry has no probe for it)."""
    try:
        return request.getfixturevalue(name)
    except pytest.skip.Exception:
        log.info("no %s on this bench, leaving it out", name)
        return None


def run_adds_all(request, board_definition, serial, protomq, probe,
                 pulse_probe, pulse_pin, onewire_pin, i2c_devices,
                 i2c_address_space, i2c_mux, component_definition, apply,
                 dac_probe=None, analog_pin=None):
    """Add everything the board entry's probes say is wired to the DUT, in
    one components.Add, and check each component works. apply(adds,
    expect_adds) sends adds (as ProtoMQ's JSON has it, e.g.
    {"digitalAdds": [...]}), calls expect_adds() to check the add logs in
    order on serial, and returns the DUT's UID: in a checkin.Response or a
    runtime components.Add. Without dac_probe and analog_pin, the analog
    Add and its check are left out, and without onewire_pin the DS18x20's;
    the pixel strands and the UART sensor are left out if the entry has no
    probe for them. The DUT's UID."""
    # --- Arrange ------------------------------------------------------
    # The pwm_input pin is a PWM output here, not a servo: it's the only
    # pin the pulse probe measures. The mux's Add comes before the sensors
    # on its channels. Slow sensors (minutes of warm-up) are only checked
    # to initialize.
    with_analog = analog_pin is not None
    strands = [s for s in (optional_fixture(request, "neopixel_strand"),
                           optional_fixture(request, "dotstar_strand"))
               if s is not None]
    uart_pins = optional_fixture(request, "uart_pins")
    uart_add = (uart.add_msg(component_definition("uart", uart.NAME),
                             *uart_pins) if uart_pins is not None else None)
    sensors = all_i2c(i2c_devices, i2c_address_space, i2c_mux,
                      component_definition)
    mux_add = {"descriptor": i2c.mux_descriptor(i2c_address_space, i2c_mux),
               "name": i2c_mux.type}
    adds = {"digitalAdds": [digital_out_add(), digital_in_add()]}
    if with_analog:
        adds["analogAdds"] = [analog_add(analog_pin)]
    adds["pwmAdds"] = [pwm_add(pulse_pin)]
    if strands:
        adds["pixelsAdds"] = [px.add_msg(strand) for strand in strands]
    if onewire_pin is not None:
        adds["ds18x20Adds"] = [ds18x20_add(onewire_pin)]
    if uart_add is not None:
        adds["uartAdds"] = [uart_add]
    adds["i2cAdds"] = [mux_add] + [i2c.add_msg(dev, space, types)
                                   for dev, types, _, space, _ in sensors]
    log.info("adds: %s", adds)

    def expect_adds():
        # The DUT decodes components.Add's fields in field-number order,
        # and each repeated field's Adds in order
        expect_digital(serial, DIGITAL_OUT, D_OUTPUT)
        expect_digital(serial, DIGITAL_IN, D_INPUT_PULL_UP)
        if with_analog:
            expect_analog(serial, analog_pin)
        expect_pwm(serial, pulse_pin)
        for strand in strands:
            expect_pixels(serial, strand)
        if onewire_pin is not None:
            expect_ds18x20(serial)
        if uart_add is not None:
            uart.expect_added(serial)
        expect_mux(serial)
        for dev, _, _, _, _ in sensors:
            i2c.expect_driver_initialized(serial, dev)

    # --- Act ----------------------------------------------------------
    probe.release()
    uid = apply(adds, expect_adds)

    # --- Assert -------------------------------------------------------
    assert_digital_in(protomq, probe, uid, DIGITAL_IN)
    assert_digital_out(serial, protomq, probe, uid, DIGITAL_OUT)
    assert_pulse(pulse_probe, pulse_pin, PWM_PERIODS, PWM_FREQ,
                 duty=PWM_DUTY / 2 ** PWM_RESOLUTION)
    if onewire_pin is not None:
        assert_ds18x20(protomq, uid, onewire_pin)
    if with_analog:
        assert_analog(protomq, dac_probe, uid, analog_pin,
                      float(board_definition.definition["mcuRefVoltage"]))
    assert_i2c_events(protomq, uid, [(dev, types, value_range, space)
                                      for dev, types, value_range, space, fast
                                      in sensors if fast])
    # Each strand takes a pixels.Write; what it shows is checked by the
    # single-strand tests, which photograph it
    for strand in strands:
        px.write(serial, protomq, uid, strand, PIXELS_GREEN)
    # Last: the PMS5003 can take minutes to publish readings
    if uart_add is not None:
        assert_uart(protomq, uid, uart_add)
    assert_no_component_errors(protomq, uid)
    return uid

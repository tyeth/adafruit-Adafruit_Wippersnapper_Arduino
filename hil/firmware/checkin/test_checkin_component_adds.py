"""
HIL tests for the componentAdds of Adafruit Wippersnapper firmware's
checkin: the components the broker's checkin.Response tells the DUT to
set up, so they survive between boots. The DUT applies each Add while it
decodes the response, before it sends checkin.Complete; no component
message comes from the broker after checkin.

One test per component type, then one adding everything wired to the DUT
(the board entry's probes in hil-boards.json) in a single response. Each
checks the DUT logs the Add during checkin, and that the component then
works: the probes read the outputs, and the DUT publishes events for the
inputs and sensors.

Exercises:
- `src/components/checkin/model.cpp::cbSetupResponse()`
- `src/components/checkin/model.cpp::ReconcileAdd()`
- `src/components/components/controller.cpp::cbDigitalAdds()`,
  `cbAnalogAdds()`, `cbServoAdds()`, `cbPWMAdds()`, `cbPixelsAdds()`,
  `cbDs18x20Adds()`, `cbUartAdds()`, `cbI2cAdds()`
- `src/wippersnapper.cpp::handleCheckinResponse()`
"""

import json
import logging
import re
import time

import pytest

import hil_protomq
import i2c_helpers as i2c
import pixels_helpers as px
import uart_helpers as uart
# The fixtures (analog_pin, pulse_pin, powered_*) are imported for pytest
from component_adds import (  # noqa: F401
    DIGITAL_OUT,
    D_OUTPUT,
    I2C_DEVICE,
    PIXELS_RED,
    PWM_DUTY,
    PWM_FREQ,
    PWM_PERIODS,
    PWM_RESOLUTION,
    SENSORS,
    SERVO_FREQ,
    SERVO_MIN_US,
    SERVO_PERIODS,
    UNPLUGGED_ADDRESS,
    UNPLUGGED_ERROR,
    all_i2c,
    analog_add,
    analog_pin,
    assert_analog,
    assert_digital_out,
    assert_ds18x20,
    assert_i2c_events,
    assert_no_component_errors,
    assert_pixels_lit,
    assert_pulse,
    assert_uart,
    digital_out_add,
    ds18x20_add,
    expect_analog,
    expect_digital,
    expect_ds18x20,
    expect_mux,
    expect_pixels,
    expect_pwm,
    expect_servo,
    powered_after_module,
    powered_between_tests,
    pulse_pin,
    pwm_add,
    run_adds_all,
    servo_add,
)

log = logging.getLogger("hil.checkin")


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_checkin_adds_digital(board, secrets_name, flashed_board, serial,
                              protomq, probe, checkin):
    # --- Arrange / Act ------------------------------------------------
    # The checkin.Response adds D14 as an output, written high
    probe.release(DIGITAL_OUT)
    uid = checkin(
        {"digitalAdds": [digital_out_add()]},
        lambda: expect_digital(serial, DIGITAL_OUT, D_OUTPUT))

    # --- Assert -------------------------------------------------------
    # D14 is high, and the controller has it: a digital.Write drives it low
    assert_digital_out(serial, protomq, probe, uid, DIGITAL_OUT)
    assert_no_component_errors(protomq, uid)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_checkin_adds_analog(board, board_definition, secrets_name,
                             flashed_board, serial, protomq, dac_probe,
                             analog_pin, checkin):
    # --- Arrange / Act ------------------------------------------------
    # The checkin.Response adds the DAC's pin as a T_RAW SM_TIMER input
    uid = checkin({"analogAdds": [analog_add(analog_pin)]},
                  lambda: expect_analog(serial, analog_pin))

    # --- Assert -------------------------------------------------------
    assert_analog(protomq, dac_probe, uid, analog_pin,
                  float(board_definition.definition["mcuRefVoltage"]))
    assert_no_component_errors(protomq, uid)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_checkin_adds_servo(board, secrets_name, flashed_board, serial,
                            protomq, pulse_probe, pulse_pin, checkin):
    # --- Arrange / Act ------------------------------------------------
    uid = checkin({"servoAdds": [servo_add(pulse_pin)]},
                  lambda: expect_servo(serial, pulse_pin))

    # --- Assert -------------------------------------------------------
    # 50 Hz at the minimum, 500us, pulse
    assert_pulse(pulse_probe, pulse_pin, SERVO_PERIODS, SERVO_FREQ,
                 width_us=SERVO_MIN_US)
    assert_no_component_errors(protomq, uid)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_checkin_adds_pwm(board, secrets_name, flashed_board, serial,
                          protomq, pulse_probe, pulse_pin, checkin):
    # --- Arrange / Act ------------------------------------------------
    uid = checkin({"pwmAdds": [pwm_add(pulse_pin)]},
                  lambda: expect_pwm(serial, pulse_pin))

    # --- Assert -------------------------------------------------------
    # 5 kHz at the initial write's 50% duty
    assert_pulse(pulse_probe, pulse_pin, PWM_PERIODS, PWM_FREQ,
                 duty=PWM_DUTY / 2 ** PWM_RESOLUTION)
    assert_no_component_errors(protomq, uid)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_checkin_adds_ds18x20(board, secrets_name, flashed_board, serial,
                              protomq, onewire_pin, checkin):
    # --- Arrange / Act ------------------------------------------------
    uid = checkin({"ds18x20Adds": [ds18x20_add(onewire_pin)]},
                  lambda: expect_ds18x20(serial))

    # --- Assert -------------------------------------------------------
    assert_ds18x20(protomq, uid, onewire_pin)
    assert_no_component_errors(protomq, uid)


def _run_adds_pixels(serial, protomq, checkin, strand, hil_camera):
    """Check in with an Add for strand, then light it with a pixels.Write:
    the controller has it, on the pins the Add gave."""
    # --- Arrange / Act ------------------------------------------------
    uid = checkin({"pixelsAdds": [px.add_msg(strand)]},
                  lambda: expect_pixels(serial, strand))

    # --- Assert -------------------------------------------------------
    # pixels.Write of red -> "[pixels]: Filling strand!"
    px.write(serial, protomq, uid, strand, PIXELS_RED)
    assert_pixels_lit(hil_camera, "red")
    assert_no_component_errors(protomq, uid)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_checkin_adds_neopixel(board, secrets_name, flashed_board, serial,
                               protomq, neopixel_strand, hil_camera,
                               checkin):
    _run_adds_pixels(serial, protomq, checkin, neopixel_strand, hil_camera)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_checkin_adds_dotstar(board, secrets_name, flashed_board, serial,
                              protomq, dotstar_strand, hil_camera, checkin):
    _run_adds_pixels(serial, protomq, checkin, dotstar_strand, hil_camera)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_bug_checkin_pixels_add_initial_write(board, secrets_name,
                                              flashed_board, serial, protomq,
                                              neopixel_strand, hil_camera,
                                              checkin):
    """
    pixels.proto: an Add's write is an "Optional initial write for a
    strand of pixels, used during check-in". Handle_Pixels_Add() doesn't
    read it, so a strand added during checkin stays unlit until the
    broker sends a pixels.Write.
    """
    # --- Arrange / Act ------------------------------------------------
    # The checkin.Response adds the strand with an initial write of red,
    # and the broker sends no pixels.Write after
    strand = neopixel_strand
    uid = checkin({"pixelsAdds": [px.add_msg(strand, color=PIXELS_RED)]},
                  lambda: expect_pixels(serial, strand))

    # --- Assert -------------------------------------------------------
    assert_pixels_lit(hil_camera, "red")
    assert_no_component_errors(protomq, uid)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_checkin_adds_uart(board, secrets_name, flashed_board, serial,
                           protomq, uart_pins, component_definition,
                           checkin):
    # --- Arrange ------------------------------------------------------
    pin_rx, pin_tx = uart_pins
    add = uart.add_msg(component_definition("uart", uart.NAME), pin_rx,
                       pin_tx)

    # --- Act ----------------------------------------------------------
    # drvUartPm25::begin() waits for the sensor to boot, inside checkin
    uid = checkin({"uartAdds": [add]}, lambda: uart.expect_added(serial))

    # --- Assert -------------------------------------------------------
    assert_uart(protomq, uid, add)
    assert_no_component_errors(protomq, uid)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_checkin_adds_i2c(board, secrets_name, flashed_board, serial,
                          protomq, i2c_devices, i2c_address_space,
                          component_definition, checkin):
    # --- Arrange ------------------------------------------------------
    address, value_range, _, _ = SENSORS[I2C_DEVICE]
    dev = i2c.device(i2c_devices, component_definition, I2C_DEVICE, address)
    types = dev.types()

    # --- Act ----------------------------------------------------------
    uid = checkin(
        {"i2cAdds": [i2c.add_msg(dev, i2c_address_space, types)]},
        lambda: i2c.expect_driver_initialized(serial, dev))

    # --- Assert -------------------------------------------------------
    assert_i2c_events(protomq, uid,
                      [(dev, types, value_range, i2c_address_space)])
    assert_no_component_errors(protomq, uid)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_checkin_adds_i2c_unplugged(board, secrets_name, flashed_board,
                                    serial, protomq, i2c_devices,
                                    i2c_address_space, component_definition,
                                    checkin):
    # --- Arrange ------------------------------------------------------
    # The checkin.Response adds I2C_DEVICE at an address nothing answers
    # (unplugged since the last boot), then the one that's wired
    address, value_range, _, _ = SENSORS[I2C_DEVICE]
    if UNPLUGGED_ADDRESS in i2c_devices.addresses:
        pytest.fail(f"i2c_bus probe lists 0x{UNPLUGGED_ADDRESS:02x}, which "
                    "this test needs empty", pytrace=False)
    dev = i2c.device(i2c_devices, component_definition, I2C_DEVICE, address)
    unplugged = i2c.I2cDevice(dev.name, UNPLUGGED_ADDRESS, dev.component)
    types = dev.types()

    def expect_adds():
        # The unplugged sensor's driver fails to begin(), the wired one's
        # initializes
        serial.expect(r"^\[i2c\] Creating sensor driver\.\.\.$", timeout=5)
        serial.expect(r"^\[i2c\] ERROR: Failed to initialize I2C driver!$",
                      timeout=5)
        i2c.expect_driver_initialized(serial, dev)

    # --- Act ----------------------------------------------------------
    uid = checkin(
        {"i2cAdds": [i2c.add_msg(unplugged, i2c_address_space, types),
                     i2c.add_msg(dev, i2c_address_space, types)]},
        expect_adds)

    # --- Assert -------------------------------------------------------
    # The DUT completed checkin (checkin() expects it) and reports the
    # unplugged sensor as a component error, not by rebooting
    errors = protomq.d2b_since(uid, "error.component", 0)
    assert any(e.get("message") == UNPLUGGED_ERROR
               and e.get("i2c", {}).get("address") == UNPLUGGED_ADDRESS
               for e in errors), (
        f"expected an error.component for 0x{UNPLUGGED_ADDRESS:02x}: "
        f"{errors}")
    serial.assert_none(r"Unable to decode checkin response|ERROR \[RESET\]")
    # The wired sensor works, and nothing is read from the unplugged one
    assert_i2c_events(protomq, uid,
                      [(dev, types, value_range, i2c_address_space)])
    events = [e for e in protomq.d2b_since(uid, "i2c.event", 0)
              if e.get("descriptor", {}).get("address") == UNPLUGGED_ADDRESS]
    assert not events, f"expected no i2c.event from 0x76: {events}"


# --- Everything wired to the DUT in one checkin.Response ------------------


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_checkin_adds_all(request, board, board_definition, secrets_name,
                          flashed_board, serial, protomq, probe, dac_probe,
                          analog_pin, pulse_probe, pulse_pin, onewire_pin,
                          i2c_devices, i2c_address_space, i2c_mux,
                          component_definition, checkin):
    run_adds_all(request, board_definition, serial, protomq, probe, pulse_probe,
                 pulse_pin, onewire_pin, i2c_devices, i2c_address_space,
                 i2c_mux, component_definition, checkin,
                 dac_probe=dac_probe, analog_pin=analog_pin)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_checkin_adds_all_without_dac(request, board, board_definition,
                                      secrets_name, flashed_board, serial,
                                      protomq, probe, pulse_probe, pulse_pin,
                                      onewire_pin, i2c_devices,
                                      i2c_address_space, i2c_mux,
                                      component_definition, checkin):
    """As test_checkin_adds_all, without the analog input, for a bench
    whose DAC isn't wired to the DUT."""
    run_adds_all(request, board_definition, serial, protomq, probe, pulse_probe,
                 pulse_pin, onewire_pin, i2c_devices, i2c_address_space,
                 i2c_mux, component_definition, checkin)


# --- Stress: as many Adds as one checkin.Response can carry ---------------

# The MQTT buffer (WS_MQTT_BUFFER_SZ): the checkin.Response, its topic and
# MQTT's header must fit, so the largest payload is about BUF - 8 -
# len(topic). The DUT's UID is only known after the boot, so the topic is
# estimated with the longest UID suffix, and a margin left under it.
STRESS_MQTT_BUF = 2048
STRESS_UID_SUFFIX_MAX = 12
STRESS_MARGIN = 16
# The digital inputs' timer period (s), and how long every pin may take
# to report once after checkin
STRESS_DIGITAL_PERIOD = 10
STRESS_EVENT_TIMEOUT = 2 * STRESS_DIGITAL_PERIOD + 10
D_INPUT = 1


def _stress_digital_add(pin):
    """A digital.Add of pin as a plain input reporting on a timer: it
    drives nothing, so it's safe on every pin, wired or not."""
    return {"pin": pin, "gpioDirection": "D_INPUT", "sampleMode": "SM_TIMER",
            "period": STRESS_DIGITAL_PERIOD}


def _stress_response(board_definition, component_adds):
    """The checkin.Response the checkin fixture sends, as a B2D message."""
    definition = board_definition.definition
    return {"checkin": {"response": {
        "response": "R_OK",
        "totalGpioPins": len(definition["components"]["digitalPins"]),
        "totalAnalogPins": len(definition["components"]["analogPins"]),
        "referenceVoltage": definition["mcuRefVoltage"],
        "componentAdds": component_adds}}}


def _stress_max_size(board_definition, flashed_board):
    """The largest checkin.Response payload sure to fit the MQTT buffer."""
    user = json.loads(flashed_board.secrets_path.read_text())["io_username"]
    topic_max = (len(user) + len("/ws-b2d/") + len(board_definition.board_id)
                 + STRESS_UID_SUFFIX_MAX)
    return STRESS_MQTT_BUF - 8 - topic_max - STRESS_MARGIN


def _wait_digital_pins(protomq, uid, pins, mark, timeout):
    """Wait until every pin in pins has published a digital.event since
    mark; the pins that didn't."""
    deadline = time.monotonic() + timeout
    while True:
        seen = {e.get("pin") for e in protomq.d2b_since(uid, "digital.event",
                                                        mark)}
        missing = [p for p in pins if p not in seen]
        if not missing or time.monotonic() > deadline:
            return missing
        time.sleep(0.5)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_checkin_adds_stress(board, board_definition, secrets_name,
                             flashed_board, serial, protomq, probe,
                             onewire_pin, i2c_devices, i2c_address_space,
                             i2c_mux, component_definition, checkin):
    """One checkin.Response with as many Adds as fit the MQTT buffer: a
    digital input on every board pin (but the 1-Wire pin), the DS18x20,
    the mux and every I2C sensor wired to the DUT, then re-Adds of one
    digital input (a re-Add replaces the pin) up to the size limit. The
    DUT must apply every Add, finish checkin, and run them all."""
    # --- Arrange ------------------------------------------------------
    pins = [p["name"] for p in
            board_definition.definition["components"]["digitalPins"]
            if p["name"] != onewire_pin]
    sensors = all_i2c(i2c_devices, i2c_address_space, i2c_mux,
                      component_definition)
    mux_add = {"descriptor": i2c.mux_descriptor(i2c_address_space, i2c_mux),
               "name": i2c_mux.type}
    base = {
        "digitalAdds": [_stress_digital_add(p) for p in pins],
        "ds18x20Adds": [ds18x20_add(onewire_pin)],
        "i2cAdds": [mux_add] + [i2c.add_msg(dev, space, types)
                                for dev, types, _, space, _ in sensors],
    }

    # Pad with re-Adds of the last pin to the largest count that fits
    limit = _stress_max_size(board_definition, flashed_board)
    pad_pin = pins[-1]
    candidates = []
    for k in range(200):
        adds = dict(base, digitalAdds=base["digitalAdds"]
                    + [_stress_digital_add(pad_pin)] * k)
        candidates.append(adds)
    sizes = hil_protomq.encoded_sizes(
        [_stress_response(board_definition, a) for a in candidates])
    fitting = [i for i, n in enumerate(sizes) if n <= limit]
    assert fitting, (f"the distinct Adds alone are {sizes[0]} B, over the "
                     f"{limit} B limit")
    pad = fitting[-1]
    adds, size = candidates[pad], sizes[pad]
    digital = [a["pin"] for a in adds["digitalAdds"]]
    total = (len(digital) + len(adds["ds18x20Adds"]) + len(adds["i2cAdds"]))
    log.info("stress: %d Adds (%d digital incl. %d re-Adds of %s, 1 "
             "ds18x20, %d i2c) in %d B of %d B", total, len(digital), pad,
             pad_pin, len(adds["i2cAdds"]), size, limit)

    def expect_adds():
        # In field-number order: digital, ds18x20, then i2c
        for pin in digital:
            expect_digital(serial, pin, D_INPUT)
        expect_ds18x20(serial)
        expect_mux(serial)
        for dev, _, _, _, _ in sensors:
            i2c.expect_driver_initialized(serial, dev)

    # --- Act ----------------------------------------------------------
    probe.release()
    boot = serial.mark()
    uid = checkin(adds, expect_adds)
    mark = 0

    # --- Assert -------------------------------------------------------
    # The whole response arrived in one piece, and no Add failed
    rx = [int(m.group(1)) for l in serial.lines(boot)
          if (m := re.search(r"^\[mqtt\] B2D rx len=(\d+) ", l.text))]
    assert size in rx, f"no B2D rx len={size}; got {rx}"
    added = sum(1 for l in serial.lines(boot)
                if l.text == "[digital] Added new pin:")
    assert added == len(digital), (f"{added} digital Adds logged, expected "
                                   f"{len(digital)}")
    serial.assert_none(r"component adds failed|ERROR \[RESET\]|"
                       r"larger than buffer size", since=boot)
    assert_no_component_errors(protomq, uid)

    # Every component runs: each digital input reports on its timer, the
    # DS18x20 and the fast I2C sensors publish events
    missing = _wait_digital_pins(protomq, uid, pins, mark,
                                 STRESS_EVENT_TIMEOUT)
    assert not missing, (f"no digital.event within {STRESS_EVENT_TIMEOUT}s "
                         f"for {missing}")
    assert_ds18x20(protomq, uid, onewire_pin)
    assert_i2c_events(protomq, uid, [(dev, types, value_range, space)
                                      for dev, types, value_range, space, fast
                                      in sensors if fast])
    assert_no_component_errors(protomq, uid)

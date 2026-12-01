"""
HIL tests for Adafruit Wippersnapper firmware's runtime components.Add:
the components the broker tells the DUT to set up after checkin, in one
components.B2D message, while it runs its app loop.

One test per component type, mirroring checkin/'s componentAdds tests:
the DUT checks in with no componentAdds, then the broker sends a
components.Add. router() only stores it; update() applies it from the app
loop, logging "[components] Adding components" and then each Add. Each
test checks the DUT logs the Add, and that the component then works: the
probes read the outputs, and the DUT publishes events for the inputs and
sensors.

Exercises:
- `src/wippersnapper.cpp::routeBrokerToDevice()`, `ProcessPackets()`
- `src/components/components/controller.cpp::router()`, `update()`
- `src/components/components/controller.cpp::cbDigitalAdds()`,
  `cbAnalogAdds()`, `cbServoAdds()`, `cbPWMAdds()`, `cbPixelsAdds()`,
  `cbDs18x20Adds()`, `cbUartAdds()`, `cbI2cAdds()`
"""

import pytest

import i2c_helpers as i2c
import pixels_helpers as px
import uart_helpers as uart
# The fixtures (analog_pin, pulse_pin, powered_*) are imported for pytest
from component_adds import (  # noqa: F401
    DIGITAL_IN,
    DIGITAL_OUT,
    D_INPUT_PULL_UP,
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
    analog_add,
    analog_pin,
    assert_analog,
    assert_digital_in,
    assert_digital_out,
    assert_ds18x20,
    assert_i2c_events,
    assert_no_component_errors,
    assert_pixels_lit,
    assert_pulse,
    assert_uart,
    digital_in_add,
    digital_out_add,
    ds18x20_add,
    expect_analog,
    expect_digital,
    expect_ds18x20,
    expect_pixels,
    expect_pwm,
    expect_servo,
    optional_fixture,
    powered_after_module,
    powered_between_tests,
    pulse_pin,
    pwm_add,
    run_adds_all,
    servo_add,
)

# How long after the broker sends the components.Add the DUT may take to
# start applying it: update() runs once per app loop, after
# ProcessPackets() polls the broker for up to WS_MQTT_POLL_TIMEOUT_MS
APPLY_TIMEOUT = 10
# What update() logs, and publishes as an error.device, when adds fail
FAILED_ADDS = r"\[components\] ERROR: (\d+) of (\d+) component adds failed"


def _add(serial, protomq, uid, adds, expect_adds):
    """Send uid a components.Add holding adds (a components.Add, as
    ProtoMQ's JSON has it, e.g. {"digitalAdds": [...]}), expect the DUT
    to start applying it, then call expect_adds() to check the add logs
    in order on serial. The serial mark from before the send."""
    mark = serial.mark()
    protomq.publish(uid, {"components": {"add": adds}})
    protomq.expect_b2d_message(uid, "components.add", timeout=5)
    serial.expect(r"^\[components\] Adding components$",
                  timeout=APPLY_TIMEOUT)
    expect_adds()
    return mark


def _assert_applied(serial, protomq, uid, mark):
    """The DUT applied the components.Add as a runtime Add: nothing failed
    or was reconciled against the checkin, and it didn't reboot."""
    serial.assert_none(rf"{FAILED_ADDS}|^\[components\] ERROR|"
                       r"^\[checkin\] Component|ERROR \[RESET\]", since=mark)
    errors = [e for e in protomq.d2b_since(uid, "error.device", 0)
              if e.get("message", "").startswith("[components]")]
    assert not errors, f"expected no [components] error.device: {errors}"
    assert_no_component_errors(protomq, uid)


# --- One test per component type -----------------------------------------


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_digital(board, secrets_name, flashed_board, serial,
                              protomq, probe, checkin):
    # --- Arrange ------------------------------------------------------
    probe.release(DIGITAL_OUT)
    uid = checkin()

    # --- Act ----------------------------------------------------------
    # The components.Add adds D14 as an output, written high
    mark = _add(serial, protomq, uid, {"digitalAdds": [digital_out_add()]},
                lambda: expect_digital(serial, DIGITAL_OUT, D_OUTPUT))

    # --- Assert -------------------------------------------------------
    # D14 is high, and the controller has it: a digital.Write drives it low
    assert_digital_out(serial, protomq, probe, uid, DIGITAL_OUT)
    _assert_applied(serial, protomq, uid, mark)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_analog(board, board_definition, secrets_name,
                             flashed_board, serial, protomq, dac_probe,
                             analog_pin, checkin):
    # --- Arrange ------------------------------------------------------
    uid = checkin()

    # --- Act ----------------------------------------------------------
    # The components.Add adds the DAC's pin as a T_RAW SM_TIMER input
    mark = _add(serial, protomq, uid, {"analogAdds": [analog_add(analog_pin)]},
                lambda: expect_analog(serial, analog_pin))

    # --- Assert -------------------------------------------------------
    assert_analog(protomq, dac_probe, uid, analog_pin,
                  float(board_definition.definition["mcuRefVoltage"]))
    _assert_applied(serial, protomq, uid, mark)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_servo(board, secrets_name, flashed_board, serial,
                            protomq, pulse_probe, pulse_pin, checkin):
    # --- Arrange ------------------------------------------------------
    uid = checkin()

    # --- Act ----------------------------------------------------------
    mark = _add(serial, protomq, uid, {"servoAdds": [servo_add(pulse_pin)]},
                lambda: expect_servo(serial, pulse_pin))

    # --- Assert -------------------------------------------------------
    # 50 Hz at the minimum, 500us, pulse
    assert_pulse(pulse_probe, pulse_pin, SERVO_PERIODS, SERVO_FREQ,
                 width_us=SERVO_MIN_US)
    _assert_applied(serial, protomq, uid, mark)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_pwm(board, secrets_name, flashed_board, serial,
                          protomq, pulse_probe, pulse_pin, checkin):
    # --- Arrange ------------------------------------------------------
    uid = checkin()

    # --- Act ----------------------------------------------------------
    mark = _add(serial, protomq, uid, {"pwmAdds": [pwm_add(pulse_pin)]},
                lambda: expect_pwm(serial, pulse_pin))

    # --- Assert -------------------------------------------------------
    # 5 kHz at the initial write's 50% duty
    assert_pulse(pulse_probe, pulse_pin, PWM_PERIODS, PWM_FREQ,
                 duty=PWM_DUTY / 2 ** PWM_RESOLUTION)
    _assert_applied(serial, protomq, uid, mark)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_ds18x20(board, secrets_name, flashed_board, serial,
                              protomq, onewire_pin, checkin):
    # --- Arrange ------------------------------------------------------
    uid = checkin()

    # --- Act ----------------------------------------------------------
    mark = _add(serial, protomq, uid,
                {"ds18x20Adds": [ds18x20_add(onewire_pin)]},
                lambda: expect_ds18x20(serial))

    # --- Assert -------------------------------------------------------
    assert_ds18x20(protomq, uid, onewire_pin)
    _assert_applied(serial, protomq, uid, mark)


def _run_adds_pixels(serial, protomq, checkin, strand, hil_camera):
    """Add strand at runtime, then light it with a pixels.Write: the
    controller has it, on the pins the Add gave."""
    # --- Arrange ------------------------------------------------------
    uid = checkin()

    # --- Act ----------------------------------------------------------
    mark = _add(serial, protomq, uid, {"pixelsAdds": [px.add_msg(strand)]},
                lambda: expect_pixels(serial, strand))

    # --- Assert -------------------------------------------------------
    # pixels.Write of red -> "[pixels]: Filling strand!"
    px.write(serial, protomq, uid, strand, PIXELS_RED)
    assert_pixels_lit(hil_camera, "red")
    _assert_applied(serial, protomq, uid, mark)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_neopixel(board, secrets_name, flashed_board, serial,
                               protomq, neopixel_strand, hil_camera,
                               checkin):
    _run_adds_pixels(serial, protomq, checkin, neopixel_strand, hil_camera)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_dotstar(board, secrets_name, flashed_board, serial,
                              protomq, dotstar_strand, hil_camera, checkin):
    _run_adds_pixels(serial, protomq, checkin, dotstar_strand, hil_camera)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_uart(board, secrets_name, flashed_board, serial,
                           protomq, uart_pins, component_definition,
                           checkin):
    # --- Arrange ------------------------------------------------------
    pin_rx, pin_tx = uart_pins
    add = uart.add_msg(component_definition("uart", uart.NAME), pin_rx,
                       pin_tx)
    uid = checkin()

    # --- Act ----------------------------------------------------------
    # drvUartPm25::begin() waits for the sensor to boot, inside update()
    mark = _add(serial, protomq, uid, {"uartAdds": [add]},
                lambda: uart.expect_added(serial))

    # --- Assert -------------------------------------------------------
    assert_uart(protomq, uid, add)
    _assert_applied(serial, protomq, uid, mark)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_i2c(board, secrets_name, flashed_board, serial,
                          protomq, i2c_devices, i2c_address_space,
                          component_definition, checkin):
    # --- Arrange ------------------------------------------------------
    address, value_range, _, _ = SENSORS[I2C_DEVICE]
    dev = i2c.device(i2c_devices, component_definition, I2C_DEVICE, address)
    types = dev.types()
    uid = checkin()

    # --- Act ----------------------------------------------------------
    mark = _add(serial, protomq, uid,
                {"i2cAdds": [i2c.add_msg(dev, i2c_address_space, types)]},
                lambda: i2c.expect_driver_initialized(serial, dev))

    # --- Assert -------------------------------------------------------
    assert_i2c_events(protomq, uid,
                      [(dev, types, value_range, i2c_address_space)])
    _assert_applied(serial, protomq, uid, mark)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_i2c_unplugged(board, secrets_name, flashed_board,
                                    serial, protomq, i2c_devices,
                                    i2c_address_space, component_definition,
                                    checkin):
    # --- Arrange ------------------------------------------------------
    # The components.Add adds I2C_DEVICE at an address nothing answers,
    # then the one that's wired
    address, value_range, _, _ = SENSORS[I2C_DEVICE]
    if UNPLUGGED_ADDRESS in i2c_devices.addresses:
        pytest.fail(f"i2c_bus probe lists 0x{UNPLUGGED_ADDRESS:02x}, which "
                    "this test needs empty", pytrace=False)
    dev = i2c.device(i2c_devices, component_definition, I2C_DEVICE, address)
    unplugged = i2c.I2cDevice(dev.name, UNPLUGGED_ADDRESS, dev.component)
    types = dev.types()
    uid = checkin()

    def expect_adds():
        # The unplugged sensor's driver fails to begin(), the wired one's
        # initializes, then update() reports the batch: 1 of the 2 failed
        serial.expect(r"^\[i2c\] Creating sensor driver\.\.\.$", timeout=5)
        serial.expect(r"^\[i2c\] ERROR: Failed to initialize I2C driver!$",
                      timeout=5)
        i2c.expect_driver_initialized(serial, dev)
        serial.expect(rf"^{FAILED_ADDS}$", timeout=5)

    # --- Act ----------------------------------------------------------
    mark = _add(serial, protomq, uid,
                {"i2cAdds": [i2c.add_msg(unplugged, i2c_address_space, types),
                             i2c.add_msg(dev, i2c_address_space, types)]},
                expect_adds)

    # --- Assert -------------------------------------------------------
    # The unplugged sensor is a component error, the batch a device error,
    # and the DUT keeps running
    errors = protomq.d2b_since(uid, "error.component", 0)
    assert any(e.get("message") == UNPLUGGED_ERROR
               and e.get("i2c", {}).get("address") == UNPLUGGED_ADDRESS
               for e in errors), (
        f"expected an error.component for 0x{UNPLUGGED_ADDRESS:02x}: "
        f"{errors}")
    protomq.expect_d2b_message(
        uid, "error.device",
        match={"message": "[components] ERROR: 1 of 2 component adds "
                          "failed"},
        timeout=5)
    serial.assert_none(r"^\[checkin\] Component|ERROR \[RESET\]", since=mark)
    # The wired sensor works, and nothing is read from the unplugged one
    assert_i2c_events(protomq, uid,
                      [(dev, types, value_range, i2c_address_space)])
    events = [e for e in protomq.d2b_since(uid, "i2c.event", 0)
              if e.get("descriptor", {}).get("address") == UNPLUGGED_ADDRESS]
    assert not events, f"expected no i2c.event from 0x76: {events}"


# --- Everything wired to the DUT in one components.Add --------------------


def _run_adds_runtime_all(request, board_definition, serial, protomq, probe,
                          pulse_probe, pulse_pin, i2c_devices,
                          i2c_address_space, i2c_mux, component_definition,
                          checkin, dac_probe=None, analog_pin=None):
    """Check in with no componentAdds, then add everything the board
    entry's probes say is wired to the DUT in one runtime components.Add,
    and check each component works (component_adds.run_adds_all()). The
    DS18x20 is left out if the entry has no probe for it, as the pixel
    strands and the UART sensor are. update() applies the whole message
    at once."""
    marks = []

    def apply(adds, expect_adds):
        uid = checkin()
        marks.append(_add(serial, protomq, uid, adds, expect_adds))
        return uid

    uid = run_adds_all(request, board_definition, serial, protomq, probe,
                       pulse_probe, pulse_pin,
                       optional_fixture(request, "onewire_pin"), i2c_devices,
                       i2c_address_space, i2c_mux, component_definition,
                       apply, dac_probe=dac_probe, analog_pin=analog_pin)
    (mark,) = marks
    applied = sum(1 for line in serial.lines(mark)
                  if line.text == "[components] Adding components")
    assert applied == 1, (f"expected one components.Add applied, the DUT "
                          f"logged {applied}")
    _assert_applied(serial, protomq, uid, mark)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_all(request, board, board_definition, secrets_name,
                          flashed_board, serial, protomq, probe, dac_probe,
                          analog_pin, pulse_probe, pulse_pin, i2c_devices,
                          i2c_address_space, i2c_mux, component_definition,
                          checkin):
    _run_adds_runtime_all(request, board_definition, serial, protomq, probe,
                          pulse_probe, pulse_pin, i2c_devices,
                          i2c_address_space, i2c_mux, component_definition,
                          checkin, dac_probe=dac_probe, analog_pin=analog_pin)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_all_without_dac(request, board, board_definition,
                                      secrets_name, flashed_board, serial,
                                      protomq, probe, pulse_probe, pulse_pin,
                                      i2c_devices, i2c_address_space, i2c_mux,
                                      component_definition, checkin):
    """As test_adds_runtime_all, without the analog input, for a bench
    whose DAC isn't wired to the DUT."""
    _run_adds_runtime_all(request, board_definition, serial, protomq, probe,
                          pulse_probe, pulse_pin, i2c_devices,
                          i2c_address_space, i2c_mux, component_definition,
                          checkin)


# --- Edge cases ------------------------------------------------------------

# Servo: a second Add for the same pin, with a different pulse range; the
# Add writes min_pulse_width, so the pin's pulse shows which Add it runs
SERVO_READD_MIN_US = 1000
SERVO_READD_MAX_US = 2000
# How long a removed servo's pin must stay still
QUIET_WINDOW = 0.5
# A pin name longer than digital.options' max_size (64): nanopb fails to
# decode that digital.Add with "string overflow"
OVERSIZED_PIN = "D" + "9" * 69
# The burst: one components.Add per pin, each an output starting high, sent
# back-to-back; more than router() can queue (WS_COMPONENTS_MAX_PENDING_ADDS)
BURST_PINS = ["D14", "D15", "D27", "D33"]


def _remove_servo(serial, protomq, uid, pin):
    remove = {"servoPin": pin}
    protomq.publish(uid, {"servo": {"remove": remove}})
    protomq.expect_b2d_message(uid, "servo.remove", match=remove, timeout=5)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_readd_servo(board, secrets_name, flashed_board, serial,
                                  protomq, pulse_probe, pulse_pin, checkin):
    """A runtime Add for a servo that already exists replaces it, as a
    checkin's Add does: the pin runs the new Add's pulse, and the
    controller holds one servo on it, which one servo.Remove removes."""
    # --- Arrange ------------------------------------------------------
    uid = checkin()
    _add(serial, protomq, uid, {"servoAdds": [servo_add(pulse_pin)]},
         lambda: expect_servo(serial, pulse_pin))
    assert_pulse(pulse_probe, pulse_pin, SERVO_PERIODS, SERVO_FREQ,
                 width_us=SERVO_MIN_US)

    # --- Act ----------------------------------------------------------
    # The same pin again, with a different pulse range
    readd = {"servoPin": pulse_pin, "freq": SERVO_FREQ,
             "minPulseWidth": SERVO_READD_MIN_US,
             "maxPulseWidth": SERVO_READD_MAX_US}
    mark = _add(serial, protomq, uid, {"servoAdds": [readd]},
                lambda: serial.expect(
                    rf"\[servo\] Servo attached to pin: {pulse_pin}$",
                    timeout=5, partial=True))

    # --- Assert -------------------------------------------------------
    # The pin runs the new Add's minimum pulse, with no error
    assert_pulse(pulse_probe, pulse_pin, SERVO_PERIODS, SERVO_FREQ,
                 width_us=SERVO_READD_MIN_US)
    _assert_applied(serial, protomq, uid, mark)

    # One servo.Remove removes the pin's only servo and stills it; a second
    # finds none left. Two "removed" lines mean the re-Add left the first
    # servo behind
    _remove_servo(serial, protomq, uid, pulse_pin)
    serial.expect(rf"\[servo\] Servo removed from pin: {pulse_pin}$",
                  timeout=5)
    count = pulse_probe.count_pulses(pulse_pin, QUIET_WINDOW)
    assert count == 0, (f"{pulse_pin} should be still after its servo was "
                        f"removed, had {count} pulses in {QUIET_WINDOW}s")
    removed_mark = serial.mark()
    _remove_servo(serial, protomq, uid, pulse_pin)
    protomq.expect_d2b_message(
        uid, "error.component",
        match={"message": "No active servos to remove", "pin": pulse_pin},
        timeout=5)
    serial.assert_none(r"\[servo\] Servo removed from pin",
                       since=removed_mark)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_readd_uart(board, secrets_name, flashed_board, serial,
                                 protomq, uart_pins, component_definition,
                                 checkin):
    """A runtime Add for a UART device that already exists replaces it,
    as a checkin's Add does: no "Port already in use", and the controller
    holds one device on the port, which one uart.Remove removes. Only
    the Adds and Removes are checked, not the sensor's readings, so the
    PMS5003 needn't answer."""
    # --- Arrange ------------------------------------------------------
    pin_rx, pin_tx = uart_pins
    add = uart.add_msg(component_definition("uart", uart.NAME), pin_rx,
                       pin_tx)
    uid = checkin()
    _add(serial, protomq, uid, {"uartAdds": [add]},
         lambda: uart.expect_added(serial))

    # --- Act ----------------------------------------------------------
    mark = _add(serial, protomq, uid, {"uartAdds": [add]},
                lambda: uart.expect_added(serial))

    # --- Assert -------------------------------------------------------
    _assert_applied(serial, protomq, uid, mark)

    # One uart.Remove removes the port's only device; a second finds none
    remove = {"descriptor": add["descriptor"]}
    protomq.publish(uid, {"uart": {"remove": remove}})
    serial.expect(r"^\[uart\] Removed UART device on port \d+$", timeout=5)
    protomq.publish(uid, {"uart": {"remove": remove}})
    protomq.expect_d2b_message(
        uid, "error.component",
        match={"message": "Port not found for removal"}, timeout=5)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_then_write(board, secrets_name, flashed_board, serial,
                                 protomq, probe, checkin):
    """A digital.Write sent right after the components.Add that adds its
    pin finds the pin: ProcessPackets() stops reading at a pending Add, so
    update() applies the Add before the Write is read."""
    # --- Arrange ------------------------------------------------------
    probe.release(DIGITAL_OUT)
    uid = checkin()
    # D14 as an output starting low, then a Write driving it high
    add = {"pin": DIGITAL_OUT, "gpioDirection": "D_OUTPUT",
           "write": {"pin": DIGITAL_OUT, "value": {"boolValue": False}}}
    write = {"pin": DIGITAL_OUT, "value": {"boolValue": True}}
    mark = serial.mark()

    # --- Act ----------------------------------------------------------
    # Back-to-back, so the Write arrives before the Add is applied
    protomq.publish(uid, {"components": {"add": {"digitalAdds": [add]}}})
    protomq.publish(uid, {"digital": {"write": write}})

    # --- Assert -------------------------------------------------------
    # The Add, then the Write, in that order
    serial.expect(r"^\[components\] Adding components$",
                  timeout=APPLY_TIMEOUT)
    expect_digital(serial, DIGITAL_OUT, D_OUTPUT)
    serial.expect(rf"^\[digital\] Writing: (1|true) to Pin "
                  rf"{DIGITAL_OUT[1:]}$", timeout=5)
    assert probe.value(DIGITAL_OUT), f"{DIGITAL_OUT} should be high"
    _assert_applied(serial, protomq, uid, mark)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_burst(board, secrets_name, flashed_board, serial,
                            protomq, probe, checkin):
    """components.Add messages sent back-to-back, more than router() can
    queue, are all applied, in order: ProcessPackets() stops reading at
    a pending Add, so none is dropped."""
    # --- Arrange ------------------------------------------------------
    missing = [p for p in BURST_PINS if p not in probe.pin_map]
    assert not missing, f"digital_gpio probe has no {missing}"
    probe.release()
    uid = checkin()
    mark = serial.mark()

    # --- Act ----------------------------------------------------------
    for pin in BURST_PINS:
        protomq.publish(uid, {"components": {"add": {
            "digitalAdds": [digital_out_add(pin)]}}})

    # --- Assert -------------------------------------------------------
    # Each Add applied on its own, in the order sent
    for pin in BURST_PINS:
        serial.expect(r"^\[components\] Adding components$",
                      timeout=APPLY_TIMEOUT)
        expect_digital(serial, pin, D_OUTPUT)
    for pin in BURST_PINS:
        assert probe.value(pin), f"{pin} should be high from its Add"
    serial.assert_none(r"Too many pending component adds", since=mark)
    _assert_applied(serial, protomq, uid, mark)


@pytest.mark.parametrize("secrets_name", ["good"], indirect=True)
def test_adds_runtime_decode_failure(board, secrets_name, flashed_board,
                                     serial, protomq, probe, checkin):
    """A digital.Add that fails to decode, between two that don't, is
    skipped and counted: the other two are applied, and update() reports
    1 of 3 failed."""
    # --- Arrange ------------------------------------------------------
    probe.release()
    uid = checkin()
    adds = {"digitalAdds": [
        digital_out_add(),
        {"pin": OVERSIZED_PIN, "gpioDirection": "D_OUTPUT"},
        digital_in_add(),
    ]}

    def expect_adds():
        expect_digital(serial, DIGITAL_OUT, D_OUTPUT)
        serial.expect(r"^\[components\] ERROR: Failed to decode digital "
                      r"add: ", timeout=5)
        expect_digital(serial, DIGITAL_IN, D_INPUT_PULL_UP)
        serial.expect(r"^\[components\] ERROR: 1 of 3 component adds "
                      r"failed$", timeout=5)

    # --- Act ----------------------------------------------------------
    mark = _add(serial, protomq, uid, adds, expect_adds)

    # --- Assert -------------------------------------------------------
    protomq.expect_d2b_message(
        uid, "error.device",
        match={"message": "[components] ERROR: 1 of 3 component adds "
                          "failed"},
        timeout=5)
    # The two valid pins work
    assert_digital_out(serial, protomq, probe, uid, DIGITAL_OUT)
    assert_digital_in(protomq, probe, uid, DIGITAL_IN)
    serial.assert_none(r"^\[checkin\] Component|ERROR \[RESET\]", since=mark)
    assert_no_component_errors(protomq, uid)

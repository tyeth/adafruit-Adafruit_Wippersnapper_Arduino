"""Helpers shared by the UART HIL tests and the checkin tests that add a
UART sensor: a PMS5003's uart.Add, and expecting the DUT to add it and
publish its events.
"""

import logging

import pytest

import i2c_helpers  # on sys.path from uart/ or checkin/ conftest.py

log = logging.getLogger("hil.uart")

# The component's name in Wippersnapper_Components, and the Add's name
NAME = "pms5003"
# Read every PERIOD seconds
PERIOD = 10
# The Add's serial settings the definition doesn't give
FORMAT = "PF_8N1"
SERIAL_TIMEOUT_MS = 1000
# How long after checkin the DUT may take to handle a message, as the
# checkin fixture allows for the checkin itself.
CHECKIN_TIMEOUT = 30
# drvUartPm25::begin() waits 3 s for the sensor to boot before the Add
# finishes
ADD_TIMEOUT = CHECKIN_TIMEOUT + 5


def add_msg(component, pin_rx, pin_tx, period=PERIOD):
    """A uart.Add for the PMS5003 on pin_rx/pin_tx, reading every
    subcomponent in its definition every period seconds."""
    definition = component.definition
    return {
        "name": NAME,
        "descriptor": {"pinRx": pin_rx, "pinTx": pin_tx},
        "cfgSerial": {"baudRate": definition["baudRate"], "format": FORMAT,
                      "timeout": SERIAL_TIMEOUT_MS,
                      "swSerialInvert": definition["inverted"]},
        "cfgDevice": {"pm25aqi": {"isPm1006": False, "period": period,
                                  "types": types(component)}},
    }


def types(component):
    """The Add's types map for every subcomponent in the definition,
    {str(index): ws.sensor.Type name}."""
    try:
        return i2c_helpers.subcomponent_types(component)
    except i2c_helpers.ComponentDefinitionError as e:
        pytest.fail(str(e), pytrace=False)


def expect_added(serial):
    """Expect Handle_UartAdd() to add the PMS5003."""
    serial.expect(r"^\[uart\] Added PM2\.5 AQI device!$",
                  timeout=CHECKIN_TIMEOUT)
    serial.expect(rf"^\[uart\] Added UART device: {NAME}$",
                  timeout=ADD_TIMEOUT)


def expect_event(protomq, uid, add, timeout, interval=0.05,
                 with_data=False):
    """Expect the broker to get a uart.event from the device add added:
    its descriptor the Add's pinRx only (the firmware names a UART device
    by its RX pin and leaves pinTx unset on events), holding a sensor
    event per type in the Add, in the Add's order, each a non-negative
    float. If with_data, skip events holding no sensor events (every read
    failed) until one does.
    Polls the broker every interval seconds. Returns when the broker
    received it, in seconds since the epoch, and {type: value}."""
    descriptor = add["descriptor"]
    expected_descriptor = {"pinRx": descriptor["pinRx"]}
    match = {"descriptor": expected_descriptor}
    if with_data:
        match["events"] = "*"
    event = protomq.expect_d2b_message(uid, "uart.event", match=match,
                                       timeout=timeout, interval=interval)
    assert event.get("descriptor") == expected_descriptor, (
        f"expected the event's descriptor to be {expected_descriptor}, "
        f"got {event.get('descriptor')}: {event}")
    types = add["cfgDevice"]["pm25aqi"]["types"]
    expected = [types[k] for k in sorted(types, key=int)]
    events = event.get("events", [])
    got = [e.get("type") for e in events]
    assert got == expected, (
        f"expected sensor events of {expected}, got {got}: {event}")
    values = {}
    for sensor_event in events:
        kind = sensor_event["type"]
        value = sensor_event.get("floatValue")
        assert value is not None, f"expected a floatValue for {kind}: {event}"
        # A particle concentration can't be negative; 0 is clean air
        assert value >= 0, f"expected {kind} >= 0, got {value}: {event}"
        values[kind] = value
    received = protomq.last_d2b_time(uid)
    log.info("%s: %s at %s", descriptor, values, received)
    return received, values

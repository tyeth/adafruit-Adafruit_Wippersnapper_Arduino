"""Read and drive the DUT's pins from the HIL host, through an I2C GPIO
expander wired to them, for HIL tests that check what the DUT drives on a
pin, or what it reads from one.

The board entry's probes describe the wiring, one per role:

    "probes": {
      "digital_gpio": {"type": "mcp23017_gpio", "address": "0x20",
                       "pin_map": {"D14": "GPA0", "D32": "GPA1"}},
      "pwm_input": {"type": "pi_gpio", "pin_map": {"D27": "D16"}},
      "analog_input": {"type": "mcp4728_dac", "address": "0x60",
                       "pin_map": {"A34": "A"}},
      "onewire_sensor": {"type": "ds18b20", "pin": "D33"}
    }

digital_gpio is a Probe: pin_map maps a DUT pin name to the expander pin
it's wired to, GPA0-GPA7 or GPB0-GPB7.

    probe = Probe(entry["probes"]["digital_gpio"])
    probe.value("D14")                       # read it once, now
    with probe.expect_digitalout_transition("D14", False, True, timeout=2):
        pmq.publish(uid, {"digital": {"write": ...}})   # make it go high
    probe.drive("D32", True)                 # drive the DUT's input high
    probe.release("D32")                     # back to an input, not driving
    probe.release()                          # every expander pin, mapped or not

The MCP23017 keeps driving its outputs when the DUT loses power, which can
damage both, so all 16 expander pins are made inputs with no pull when a
Probe is made, by release() with no pin, and by close().

pwm_input is a PulseInProbe: it times the DUT's PWM output on a host GPIO
wired to the DUT pin, from the kernel's gpiod edge timestamps (an I2C
expander can't time edges). pin_map maps a DUT pin name to the host's
Blinka board pin name.

    pulse_probe = PulseInProbe(entry["probes"]["pwm_input"])
    duty, period_us = pulse_probe.measure("D27", periods=100)

On a Pi 5 the GPIOs are on RP1, behind a PCIe link that drops into ASPM
L1 when idle. An edge interrupt that has to wake the link is timestamped
~5.2us late, but one arriving within ~43us of the last isn't, so pulses
shorter than ~43us read ~5.2us short. While recording, a PulseInProbe
keeps the link awake with _PcieKeepAlive.

analog_input is a DacProbe: it drives a voltage into the DUT's analog
input from a channel of an MCP4728 quad DAC on the host's I2C bus.
pin_map maps a DUT pin name to the DAC channel it's wired to, A-D. The
channels use the DAC's internal 2.048V reference at 2x gain, so 0-4.095V
in 1mV steps (outputs can't go above the DAC's VDD). The optional
max_voltage, 3.3V if not given, is the most the probe will drive, to keep
within the DUT's logic level.

    dac_probe = DacProbe(entry["probes"]["analog_input"])
    dac_probe.set_voltage("A34", 1.65)       # or .write("A34", 2048)
    dac_probe.release()                      # all 4 channels to 0V, powered down

onewire_sensor isn't driven from the host: it's a DS18B20 wired to the
DUT, with its 4.7k pull-up. pin is the DUT pin its data line is on, the
name the broker sends.

    pin = onewire_sensor_pin(entry["probes"]["onewire_sensor"])   # "D33"

Blinka and adafruit_mcp230xx are imported when a Probe, PulseInProbe or
DacProbe is made, so this module imports on hosts without them.
"""

import contextlib
import logging
import os
import re
import statistics
import subprocess
import sys
import threading
import time

# The probe roles a board entry's probes may have, and the hardware types
# each supports.
PROBE_TYPES = {"digital_gpio": ("mcp23017_gpio",), "pwm_input": ("pi_gpio",),
               "analog_input": ("mcp4728_dac",),
               "onewire_sensor": ("ds18b20",), "i2c_bus": ("i2c_devices",),
               "uart_sensor": ("pms5003",), 
               "neopixel_strand": ("neopixel",),
               "dotstar_strand": ("dotstar",)}
EXPANDER_PINS = 16
EXPANDER_PIN_RE = re.compile(r"^GP([AB])([0-7])$")
# A DUT digital pin name as the broker sends it; the firmware's
# Handle_Ds18x20Add() takes the GPIO number after the "D"
DUT_DIGITAL_PIN_RE = re.compile(r"^D\d+$")
TRACE_SAMPLES = 10  # samples shown when a transition times out

log = logging.getLogger("hil.probe")


class ProbeError(Exception):
    """The probe's config is invalid, or a pin isn't mapped."""


class ProbeTimeout(ProbeError, AssertionError):
    """A pin didn't reach the expected value in time."""


def resolve_expander_pin(name):
    """The MCP23017 pin number for name: GPA0-GPA7 -> 0-7, GPB0-GPB7 -> 8-15."""
    m = EXPANDER_PIN_RE.match(name) if isinstance(name, str) else None
    if not m:
        raise ValueError(f"expander pin must be GPA0-GPA7 or GPB0-GPB7, got {name!r}")
    bank, pin = m.groups()
    return (8 if bank == "B" else 0) + int(pin)


def _check_type(role, config):
    """The config's type, if role supports it."""
    probe_type = config.get("type")
    if probe_type not in PROBE_TYPES[role]:
        raise ProbeError(f"{role} probe 'type' must be one of "
                         f"{PROBE_TYPES[role]}, got {probe_type!r}")
    return probe_type


def onewire_sensor_pin(config):
    """The DUT pin an onewire_sensor probe's sensor is on, e.g. "D33"."""
    _check_type("onewire_sensor", config)
    pin = config.get("pin")
    if not isinstance(pin, str) or not DUT_DIGITAL_PIN_RE.match(pin):
        raise ProbeError(f"onewire_sensor probe 'pin' must be a DUT digital "
                         f"pin like 'D33', got {pin!r}")
    return pin


def uart_sensor_pins(config):
    """The DUT pins a uart_sensor probe's sensor is wired to, as the
    broker names them: (pin_rx, pin_tx), e.g. ("D7", "D8"). pin_rx is the
    DUT pin receiving the sensor's TX."""
    _check_type("uart_sensor", config)
    pins = []
    for key in ("pin_rx", "pin_tx"):
        pin = config.get(key)
        if not isinstance(pin, str) or not DUT_DIGITAL_PIN_RE.match(pin):
            raise ProbeError(f"uart_sensor probe '{key}' must be a DUT "
                             f"digital pin like 'D7', got {pin!r}")
        pins.append(pin)
    if pins[0] == pins[1]:
        raise ProbeError(f"uart_sensor probe 'pin_rx' and 'pin_tx' must "
                         f"differ, both are {pins[0]!r}")
    return tuple(pins)


# The color orderings a strand probe may have, as Order names in
# pixels.proto without the "O_" prefix: those GetStrandOrderNeoPixel()
# maps (it maps any other to its default)
NEOPIXEL_ORDERINGS = ("GRB", "GRBW", "RGB", "RGBW", "BRG")
# Those GetStrandOrderDotStar() maps (it maps any other to BRG, the
# DotStar default in pixels.proto)
DOTSTAR_ORDERINGS = ("GRB", "RGB", "BRG", "GBR", "BGR")


def _strand_pin(role, config, key, example):
    """The DUT pin config's key names, checked as for role."""
    pin = config.get(key)
    if not isinstance(pin, str) or not DUT_DIGITAL_PIN_RE.match(pin):
        raise ProbeError(f"{role} probe '{key}' must be a DUT digital pin "
                         f"like {example!r}, got {pin!r}")
    return pin


def _strand_num_ordering(role, config, orderings):
    """config's pixel count (default 1) and color ordering, as a
    pixels.proto Order, e.g. (10, "O_RGBW")."""
    num = config.get("num", 1)
    if isinstance(num, bool) or not isinstance(num, int) or num < 1:
        raise ProbeError(f"{role} probe 'num' must be a pixel count of at "
                         f"least 1, got {num!r}")
    ordering = config.get("ordering")
    if ordering not in orderings:
        raise ProbeError(f"{role} probe 'ordering' must be one of "
                         f"{orderings}, got {ordering!r}")
    return num, f"O_{ordering}"


def neopixel_strand(config):
    """The DUT pin, pixel count and color ordering of a neopixel_strand
    probe's strand, as the broker names them: (pin, num, ordering), e.g.
    ("D26", 10, "O_RGBW")."""
    role = "neopixel_strand"
    _check_type(role, config)
    pin = _strand_pin(role, config, "pin", "D26")
    return (pin, *_strand_num_ordering(role, config, NEOPIXEL_ORDERINGS))


def dotstar_strand(config):
    """The DUT data and clock pins, pixel count and color ordering of a
    dotstar_strand probe's strand, as the broker names them:
    (pin_data, pin_clock, num, ordering), e.g. ("D19", "D5", 8, "O_BRG")."""
    role = "dotstar_strand"
    _check_type(role, config)
    pin_data = _strand_pin(role, config, "pin_data", "D19")
    pin_clock = _strand_pin(role, config, "pin_clock", "D5")
    if pin_data == pin_clock:
        raise ProbeError(f"{role} probe 'pin_data' and 'pin_clock' must "
                         f"differ, both are {pin_data!r}")
    return (pin_data, pin_clock,
            *_strand_num_ordering(role, config, DOTSTAR_ORDERINGS))


# The 7-bit I2C addresses a device can have; the rest are reserved, and the
# firmware's ProbeAddresses() skips them
I2C_ADDRESS_MIN, I2C_ADDRESS_MAX = 0x08, 0x77


def i2c_bus_devices(config):
    """An i2c_bus probe's DUT I2C port and the addresses of the devices
    wired to it: (port id, sorted addresses). The port id is the
    i2cPortId in the board's definition.json."""
    _check_type("i2c_bus", config)
    port = config.get("port", 0)
    if isinstance(port, bool) or not isinstance(port, int) or port < 0:
        raise ProbeError(f"i2c_bus probe 'port' must be an i2cPortId like 0, "
                         f"got {port!r}")
    addresses = config.get("addresses")
    if not isinstance(addresses, list) or not addresses:
        raise ProbeError(f"i2c_bus probe 'addresses' must be a list like "
                         f"[\"0x77\"], got {addresses!r}")
    parsed = []
    for address in addresses:
        try:
            value = int(address, 16)
        except (TypeError, ValueError):
            value = None
        if value is None or not I2C_ADDRESS_MIN <= value <= I2C_ADDRESS_MAX:
            raise ProbeError(f"i2c_bus probe address must be hex "
                             f"0x{I2C_ADDRESS_MIN:02x}-0x{I2C_ADDRESS_MAX:02x}, "
                             f"got {address!r}")
        if value in parsed:
            raise ProbeError(f"i2c_bus probe address {address!r} is listed twice")
        parsed.append(value)
    return port, sorted(parsed)


# The I2C muxes an i2c_bus probe's mux may be, as Handle_Add() names them,
# and their channel counts
I2C_MUX_CHANNELS = {"pca9546": 4, "pca9548": 8}


def _i2c_address(value, what):
    try:
        address = int(value, 16)
    except (TypeError, ValueError):
        address = None
    if address is None or not I2C_ADDRESS_MIN <= address <= I2C_ADDRESS_MAX:
        raise ProbeError(f"{what} must be hex 0x{I2C_ADDRESS_MIN:02x}-"
                         f"0x{I2C_ADDRESS_MAX:02x}, got {value!r}")
    return address


def i2c_bus_mux(config):
    """An i2c_bus probe's mux, wired to the DUT's I2C port, and the devices
    on its channels: (type, address, {channel: sorted addresses}), or None
    if it has none. Every channel is in the dict, empty if nothing is
    wired to it, e.g.

        "mux": {"type": "pca9546", "address": "0x70",
                "channels": {"0": ["0x38"], "2": ["0x10"]}}
    """
    mux = config.get("mux")
    if mux is None:
        return None
    if not isinstance(mux, dict):
        raise ProbeError(f"i2c_bus probe 'mux' must be an object, got {mux!r}")
    mux_type = mux.get("type")
    if mux_type not in I2C_MUX_CHANNELS:
        raise ProbeError(f"i2c_bus probe mux 'type' must be one of "
                         f"{tuple(I2C_MUX_CHANNELS)}, got {mux_type!r}")
    address = _i2c_address(mux.get("address"), "i2c_bus probe mux 'address'")
    count = I2C_MUX_CHANNELS[mux_type]
    channels = {channel: [] for channel in range(count)}
    wired = mux.get("channels", {})
    if not isinstance(wired, dict):
        raise ProbeError(f"i2c_bus probe mux 'channels' must be an object "
                         f"like {{\"0\": [\"0x38\"]}}, got {wired!r}")
    for key, addresses in wired.items():
        if not (isinstance(key, str) and key.isdigit()
                and int(key) < count):
            raise ProbeError(f"i2c_bus probe mux channel must be \"0\"-"
                             f"\"{count - 1}\" for a {mux_type}, got {key!r}")
        if not isinstance(addresses, list):
            raise ProbeError(f"i2c_bus probe mux channel {key} must be a "
                             f"list like [\"0x38\"], got {addresses!r}")
        parsed = []
        for value in addresses:
            value = _i2c_address(value, f"i2c_bus probe mux channel {key} "
                                        "address")
            if value in parsed or value == address:
                raise ProbeError(f"i2c_bus probe mux channel {key} lists "
                                 f"0x{value:02x} twice, or the mux's own")
            parsed.append(value)
        channels[int(key)] = sorted(parsed)
    return mux_type, address, channels


class Probe:
    def __init__(self, config):
        probe_type = _check_type("digital_gpio", config)
        try:
            self.address = int(str(config.get("address")), 0)
        except ValueError:
            raise ProbeError(f"digital_gpio probe 'address' must be an I2C "
                             f"address like \"0x20\", got "
                             f"{config.get('address')!r}") from None
        pin_map = config.get("pin_map")
        if not isinstance(pin_map, dict):
            raise ProbeError("digital_gpio probe 'pin_map' must be an object, "
                             "e.g. {\"D14\": \"GPA0\"}")
        # Resolve now, so a typo fails before the test runs
        self.pin_map = {dut: resolve_expander_pin(exp) for dut, exp in pin_map.items()}

        import board
        import busio
        import digitalio
        from adafruit_mcp230xx.mcp23017 import MCP23017

        self._direction_input = digitalio.Direction.INPUT
        self._direction_output = digitalio.Direction.OUTPUT
        self._i2c = busio.I2C(board.SCL, board.SDA)
        self._mcp = MCP23017(self._i2c, address=self.address)
        self._pins = {}
        log.info("probe %s at 0x%02x: %s", probe_type, self.address, pin_map)
        self.release()  # an earlier run may have left pins driving

    def _pin(self, dut_pin):
        if dut_pin not in self._pins:
            if dut_pin not in self.pin_map:
                raise ProbeError(f"DUT pin {dut_pin!r} isn't in the probe's "
                                 f"pin_map {sorted(self.pin_map)}")
            pin = self._mcp.get_pin(self.pin_map[dut_pin])
            pin.direction = self._direction_input
            pin.pull = None
            self._pins[dut_pin] = pin
        return self._pins[dut_pin]

    def drive(self, dut_pin, value):
        """Drive the DUT pin to value. Sets the output latch before making
        the expander pin an output, so it doesn't glitch to the old latch."""
        pin = self._pin(dut_pin)
        pin.value = value
        pin.direction = self._direction_output
        log.info("probe driving %s %d", dut_pin, value)

    def release(self, dut_pin=None):
        """Stop driving the DUT pin: make the expander pin an input with no
        pull. With no pin, do that to all 16 expander pins."""
        if dut_pin is not None:
            pins = [self._pin(dut_pin)]
        else:
            pins = [self._mcp.get_pin(n) for n in range(EXPANDER_PINS)]
        for pin in pins:
            pin.direction = self._direction_input
            pin.pull = None
        if dut_pin is None:
            log.info("released all probe pins")

    def value(self, dut_pin):
        """The DUT pin's level right now."""
        return bool(self._pin(dut_pin).value)

    @contextlib.contextmanager
    def expect_digitalout_transition(self, dut_pin, from_value, to_value, *,
                                     frequency=200, timeout=2):
        """Check dut_pin reads from_value now, sample it at frequency Hz while
        the block runs (the block sends the command), then wait until it
        reads to_value, at most timeout seconds after entering."""
        start = time.monotonic()
        initial = self.value(dut_pin)
        assert initial == from_value, (
            f"{dut_pin} should start at {int(from_value)} but reads {int(initial)}")

        samples = [(0.0, initial)]
        reached = threading.Event()
        stop = threading.Event()

        def sample():
            interval = 1 / frequency
            while not stop.is_set():
                value = self.value(dut_pin)
                samples.append((time.monotonic() - start, value))
                if value == to_value:
                    reached.set()
                    return
                stop.wait(interval)

        sampler = threading.Thread(target=sample, name=f"probe-{dut_pin}", daemon=True)
        sampler.start()
        try:
            yield samples
            remaining = timeout - (time.monotonic() - start)
            if not reached.wait(max(remaining, 0)):
                trace = ", ".join(f"{t:.3f}s={int(v)}" for t, v in samples[-TRACE_SAMPLES:])
                raise ProbeTimeout(
                    f"{dut_pin} didn't go {int(from_value)} -> {int(to_value)} "
                    f"within {timeout}s: last read {int(samples[-1][1])} "
                    f"({len(samples)} samples; last: {trace})")
            log.info("%s went %d -> %d at %.3fs", dut_pin, from_value, to_value,
                     samples[-1][0])
        finally:
            stop.set()
            sampler.join()

    def close(self):
        """Release all 16 expander pins, so it drives nothing into the DUT
        after the test, then free the I2C bus."""
        try:
            self.release()
        finally:
            self._i2c.deinit()


# The host's MCP4728 quad DAC, always at this address
DAC_ADDRESS = 0x60
DAC_CHANNELS = 4
# PD 01 powers a channel down with its output pulled to GND through 1k,
# so it reads 0V.
DAC_PD_1K = 0b01
# Fast Write, one 2-byte word per channel A-D: 00 PD1 PD0 D11-D8, D7-D0.
# Changes only the input registers, which drive the outputs now.
DAC_RELEASE_CMD = bytes([DAC_PD_1K << 4, 0x00] * DAC_CHANNELS)
# Sequential Write from channel A (01010 DAC1 DAC0 UDAC), then one word
# per channel A-D: VREF PD1 PD0 Gx D11-D8, D7-D0. Writes the input
# registers and the EEPROM, which the DAC loads at power up.
DAC_SAVE_CMD = bytes([0b01010000] + [DAC_PD_1K << 5, 0x00] * DAC_CHANNELS)
DAC_EEPROM_TIMEOUT = 0.5  # the datasheet's EEPROM write is 50ms at most
DAC_MAX = 4095  # 12-bit
# Internal 2.048V reference at 2x gain: 4.096V full scale, 1mV per step
DAC_VREF_INTERNAL = 0b1
DAC_GAIN_2X = 0b1
DAC_FULL_SCALE = 2 * 2.048
# The most a DacProbe drives if its config has no max_voltage, the DUT's
# logic level
DAC_DEFAULT_MAX_VOLTAGE = 3.3


def _dac_read(i2c, address):
    """Each channel's (ready, (PD, value) of its input register, (PD,
    value) of its EEPROM). The DAC sends 6 bytes per channel: input
    register status, high, low, then EEPROM status, high, low."""
    buf = bytearray(6 * DAC_CHANNELS)
    i2c.readfrom_into(address, buf)
    channels = []
    for ch in range(DAC_CHANNELS):
        b = buf[6 * ch:6 * ch + 6]
        input_reg = ((b[1] >> 5) & 0b11, ((b[1] & 0x0F) << 8) | b[2])
        eeprom = ((b[4] >> 5) & 0b11, ((b[4] & 0x0F) << 8) | b[5])
        channels.append((bool(b[0] & 0x80), input_reg, eeprom))
    return channels


def release_dac(address=DAC_ADDRESS):
    """Power down all four channels of the MCP4728 at address, value 0
    and output pulled to GND through 1k, so it drives nothing into the
    DUT, then read them back to check. Saves that to the EEPROM too, so
    the DAC powers up released, but only when the EEPROM differs, to
    spare its write endurance."""
    import board
    import busio

    released = (DAC_PD_1K, 0)
    i2c = busio.I2C(board.SCL, board.SDA)
    try:
        while not i2c.try_lock():
            time.sleep(0.001)
        try:
            i2c.writeto(address, DAC_RELEASE_CMD)
            channels = _dac_read(i2c, address)
            # NOTE: the EEPROM is only written when it differs, since it's
            # rated for ~1M writes (~11 months at 3,000 tests/day if written
            # every test). We may want to write it unconditionally in the
            # future, e.g. if something can change the EEPROM without this
            # readback catching it; that costs 25-50ms per test.
            saved = all(eeprom == released for _, _, eeprom in channels)
            if not saved:
                i2c.writeto(address, DAC_SAVE_CMD)
                # RDY/BSY reads 0 while the EEPROM write is in progress
                deadline = time.monotonic() + DAC_EEPROM_TIMEOUT
                while True:
                    time.sleep(0.01)
                    channels = _dac_read(i2c, address)
                    if all(ready for ready, _, _ in channels):
                        break
                    if time.monotonic() > deadline:
                        raise ProbeError(f"DAC 0x{address:02x} EEPROM write "
                                         f"didn't finish in "
                                         f"{DAC_EEPROM_TIMEOUT}s")
        finally:
            i2c.unlock()
    finally:
        i2c.deinit()
    for ch, (_, input_reg, eeprom) in enumerate(channels):
        for where, (power_down, value) in (("output", input_reg),
                                           ("EEPROM", eeprom)):
            if (power_down, value) != released:
                raise ProbeError(f"DAC 0x{address:02x} channel {'ABCD'[ch]} "
                                 f"{where} didn't power down: PD "
                                 f"{power_down:02b}, value {value}")
    log.info("released all DAC channels at 0x%02x%s", address,
             "" if saved else ", saved to EEPROM")


class DacProbe:
    """Drive the DUT's analog inputs from the channels of an MCP4728 quad
    DAC, referenced to its internal 2.048V at 2x gain, so a channel
    outputs 4.096V * value / 4096, value mV, up to max_voltage."""

    def __init__(self, config):
        probe_type = _check_type("analog_input", config)
        try:
            self.address = int(str(config.get("address")), 0)
        except ValueError:
            raise ProbeError(f"analog_input probe 'address' must be an I2C "
                             f"address like \"0x60\", got "
                             f"{config.get('address')!r}") from None
        pin_map = config.get("pin_map")
        if not isinstance(pin_map, dict):
            raise ProbeError("analog_input probe 'pin_map' must be an object, "
                             "e.g. {\"A34\": \"A\"}")
        self.pin_map = {}
        for dut, channel in pin_map.items():
            if channel not in ("A", "B", "C", "D"):
                raise ProbeError(f"analog_input probe channel for {dut!r} "
                                 f"must be A-D, got {channel!r}")
            self.pin_map[dut] = "ABCD".index(channel)
        self.max_voltage = float(config.get("max_voltage",
                                            DAC_DEFAULT_MAX_VOLTAGE))
        if not 0 < self.max_voltage <= DAC_FULL_SCALE:
            raise ProbeError(f"analog_input probe 'max_voltage' must be "
                             f"0-{DAC_FULL_SCALE}V, got {self.max_voltage}")
        # The highest value write() takes, compared as an integer so float
        # rounding can't make max_voltage itself (e.g. 3.3) read as over
        self._max_value = min(int(self.max_voltage / DAC_FULL_SCALE
                                  * (DAC_MAX + 1) + 1e-6), DAC_MAX)

        import board
        import busio

        self._i2c = busio.I2C(board.SCL, board.SDA)
        log.info("dac probe %s at 0x%02x: %s, max %.3fV", probe_type,
                 self.address, pin_map, self.max_voltage)
        self.release()  # an earlier run may have left channels driving

    def write(self, dut_pin, value):
        """Power up the DAC channel wired to dut_pin and set it to value,
        0-4095 (mV), with Multi-Write (01000 DAC1 DAC0 UDAC, then VREF PD1
        PD0 Gx D11-D8, D7-D0): internal reference, 2x gain, output updated
        now. Refuses a value over max_voltage."""
        if dut_pin not in self.pin_map:
            raise ProbeError(f"DUT pin {dut_pin!r} isn't in the DAC probe's "
                             f"pin_map {sorted(self.pin_map)}")
        if not 0 <= value <= DAC_MAX:
            raise ProbeError(f"DAC value must be 0-{DAC_MAX}, got {value}")
        volts = DAC_FULL_SCALE * value / (DAC_MAX + 1)
        if value > self._max_value:
            raise ProbeError(f"DAC value {value} is {volts:.3f}V, over the "
                             f"probe's max_voltage {self.max_voltage}V")
        channel = self.pin_map[dut_pin]
        high = DAC_VREF_INTERNAL << 7 | DAC_GAIN_2X << 4 | value >> 8
        cmd = bytes([0b01000000 | channel << 1, high, value & 0xFF])
        while not self._i2c.try_lock():
            time.sleep(0.001)
        try:
            self._i2c.writeto(self.address, cmd)
        finally:
            self._i2c.unlock()
        log.info("dac driving %s (channel %s) %d, %.3fV", dut_pin,
                 "ABCD"[channel], value, volts)

    def set_voltage(self, dut_pin, volts):
        """Drive dut_pin to the nearest volts the DAC can make, 0 to
        max_voltage, and return the voltage it's set to."""
        if not 0 <= volts <= self.max_voltage:
            raise ProbeError(f"DAC voltage must be 0-{self.max_voltage}V, "
                             f"got {volts}")
        value = min(int(volts / DAC_FULL_SCALE * (DAC_MAX + 1) + 0.5), DAC_MAX)
        self.write(dut_pin, value)
        return DAC_FULL_SCALE * value / (DAC_MAX + 1)

    def release(self):
        """Power down all four channels, outputs pulled to 0V, saved to the
        EEPROM (see release_dac())."""
        release_dac(self.address)

    def close(self):
        """Release all four channels, then free the I2C bus."""
        try:
            self.release()
        finally:
            self._i2c.deinit()


def missed_edges(lengths, period_us):
    """How many edges a capture of pulse lengths (us) of a period_us signal
    missed. Every recorded pulse ends on an edge, so the time they cover
    holds 2 pulses per period; any fewer recorded were merged by a missed
    edge."""
    return max(round(2 * sum(lengths) / period_us) - len(lengths), 0)


class _EdgeRecorder:
    """Records a host GPIO's edges as the kernel timestamps them, through a
    gpiod v2 line request read by a background thread, until stop().
    Nothing is buffered in a helper process, so a recording is only bounded
    by max_edges."""

    # The kernel's queue of edges not yet read, the most it allows: about
    # 100ms of a 5 kHz PWM signal, against reader thread stalls
    EVENT_BUFFER = 1024
    # How long the reader thread waits for edges before checking stop
    POLL = 0.01

    def __init__(self, chip_path, line, max_edges):
        import gpiod
        from gpiod.line import Clock, Direction, Edge

        self._rising = gpiod.EdgeEvent.Type.RISING_EDGE
        self._max_edges = max_edges
        self._request = gpiod.request_lines(
            chip_path, consumer="hil-pulse-probe",
            event_buffer_size=self.EVENT_BUFFER,
            config={line: gpiod.LineSettings(
                direction=Direction.INPUT, edge_detection=Edge.BOTH,
                event_clock=Clock.MONOTONIC)})
        # (timestamp_ns, rising, line_seqno) of each edge, oldest first
        self.edges = []
        self.overflowed = False
        self._error = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=f"pulse-probe-{line}")
        self._thread.start()

    def _read(self, timeout):
        if not self._request.wait_edge_events(timeout):
            return False
        for e in self._request.read_edge_events(self.EVENT_BUFFER):
            if len(self.edges) >= self._max_edges:
                self.overflowed = True
                continue
            self.edges.append((e.timestamp_ns, e.event_type == self._rising,
                               e.line_seqno))
        return True

    def _run(self):
        try:
            while not self._stop.is_set():
                self._read(self.POLL)
            while self._read(0):  # the edges up to stop()
                pass
        except Exception as e:  # pylint: disable=broad-except
            self._error = e

    def stop(self):
        """Stop recording and release the line; returns edges. Raises
        ProbeError if the reader thread failed."""
        self._stop.set()
        self._thread.join(timeout=2)
        try:
            self._request.release()
        except Exception:  # pylint: disable=broad-except
            pass  # the reader thread's error, if any, says more
        if self._thread.is_alive():
            raise ProbeError("edge reader thread didn't stop")
        if self._error is not None:
            raise ProbeError(f"edge reader failed: {self._error!r}")
        return self.edges

    def dropped(self):
        """How many edges the kernel dropped, from gaps in line_seqno."""
        return sum(b[2] - a[2] - 1 for a, b in zip(self.edges, self.edges[1:]))

    def lengths(self):
        """The pulse lengths, in us, between the edges from the first rising
        one: high first."""
        start = next((i for i, e in enumerate(self.edges) if e[1]), None)
        if start is None:
            return []
        edges = self.edges[start:]
        return [(b[0] - a[0]) / 1000 for a, b in zip(edges, edges[1:])]


class _PcieKeepAlive:
    """Keeps the Pi 5's PCIe link to RP1 out of ASPM L1 by reading an RP1
    GPIO status register in a tight loop, in a child process pinned to
    the last CPU (edge IRQs land on CPU0). Reads have no side effects. Does
    nothing, with a warning, where RP1's GPIO window can't be mapped (not
    a Pi 5, or no access to /dev/gpiomem0)."""

    # RP1's GPIO register window, which rpi-gpiomem only maps whole
    DEVICE = "/dev/gpiomem0"
    WINDOW = 0x30000
    # The child exits if this process dies, checking after this many reads
    _SCRIPT = """
import mmap, os, struct, sys
ppid = os.getppid()
os.sched_setaffinity(0, {int(sys.argv[3])})
fd = os.open(sys.argv[1], os.O_RDWR | os.O_SYNC)
m = mmap.mmap(fd, int(sys.argv[2]), mmap.MAP_SHARED,
              mmap.PROT_READ | mmap.PROT_WRITE)
read = struct.unpack_from
while os.getppid() == ppid:
    for _ in range(100000):
        read("<I", m, 0)  # GPIO0 STATUS
"""

    def __init__(self):
        self._proc = None
        if not os.path.exists(self.DEVICE):
            log.info("pulse probe: no %s, not keeping a PCIe link awake",
                     self.DEVICE)
            return
        cpu = max(os.sched_getaffinity(0))
        self._proc = subprocess.Popen(
            [sys.executable, "-c", self._SCRIPT, self.DEVICE,
             str(self.WINDOW), str(cpu)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            # Still running after this means it mapped the window
            _, err = self._proc.communicate(timeout=0.2)
        except subprocess.TimeoutExpired:
            log.info("pulse probe: keeping the RP1 PCIe link awake (pid %d, "
                     "CPU%d)", self._proc.pid, cpu)
            return
        log.warning("pulse probe: can't keep the RP1 PCIe link awake, "
                    "pulses under ~43us will read ~5us short: %s",
                    err.decode(errors="replace").strip().splitlines()[-1:])
        self._proc = None

    def stop(self):
        if self._proc is not None:
            self._proc.kill()
            self._proc.wait()
            self._proc = None


class PulseInProbe:
    """Time the DUT's PWM output on host GPIOs from the kernel's edge
    timestamps (gpiod v2 edge events). The host pins are only ever inputs,
    so they never drive the DUT.

    Records with the RP1 PCIe link held awake (_PcieKeepAlive), started
    by the first recording and stopped by close().

    This used to be Blinka's pulseio.PulseIn, whose libgpiod_pulsein helper
    stores pulses in a fixed 1,000-entry array without checking maxlen
    against it, so longer captures overran it and the helper segfaulted."""

    # The host's GPIO chip the pin_map's board pins are lines of
    CHIP = "/dev/gpiochip0"
    # Times measure() recaptures after one misses edges, in case the
    # reader thread stalls past the kernel's EVENT_BUFFER
    STALL_RETRIES = 2

    def __init__(self, config):
        _check_type("pwm_input", config)
        pin_map = config.get("pin_map")
        if not isinstance(pin_map, dict):
            raise ProbeError("pwm_input probe 'pin_map' must be an object, "
                             "e.g. {\"D27\": \"D16\"}")

        import board

        self.pin_map = {}
        for dut, host in pin_map.items():
            if not hasattr(board, host):
                raise ProbeError(f"pwm_input probe pin {host!r} for {dut!r} "
                                 f"isn't a board pin")
            self.pin_map[dut] = getattr(board, host)
        # DUT pin -> the _EdgeRecorder start_record() began on it
        self._recordings = {}
        self._keepalive = None
        log.info("pulse probe: %s", pin_map)

    def _line(self, dut_pin):
        if dut_pin not in self.pin_map:
            raise ProbeError(f"DUT pin {dut_pin!r} isn't in the pulse "
                             f"probe's pin_map {sorted(self.pin_map)}")
        return self.pin_map[dut_pin].id

    def _record(self, dut_pin, max_edges):
        """A new _EdgeRecorder on dut_pin's host line, ending any recording
        start_record() began on it."""
        line = self._line(dut_pin)
        self._end_recording(dut_pin)
        if self._keepalive is None:
            self._keepalive = _PcieKeepAlive()
        try:
            return _EdgeRecorder(self.CHIP, line, max_edges)
        except OSError as e:
            raise ProbeError(f"{dut_pin}: can't watch {self.CHIP} line "
                             f"{line}: {e}") from e

    def _end_recording(self, dut_pin):
        recording = self._recordings.pop(dut_pin, None)
        if recording is not None:
            recording.stop()

    def _check_dropped(self, dut_pin, recording):
        dropped = recording.dropped()
        if dropped:
            log.warning("%s: the kernel dropped %d edges", dut_pin, dropped)

    def capture(self, dut_pin, count, timeout=2):
        """Capture count pulse lengths of dut_pin, an active high signal, in
        us. The first is a high pulse, so even indexes are high pulses and
        odd ones low, as long as no edge was missed."""
        # count pulses take count + 1 edges from the first rising one, which
        # may be the second edge
        recording = self._record(dut_pin, count + 2)
        start = time.monotonic()
        try:
            while len(recording.lengths()) < count:
                if time.monotonic() - start > timeout:
                    got = len(recording.lengths())
                    raise ProbeTimeout(
                        f"{dut_pin}: only {got} of {count} pulses within "
                        f"{timeout}s, is it toggling?")
                time.sleep(0.005)
        finally:
            recording.stop()
        self._check_dropped(dut_pin, recording)
        return recording.lengths()[:count]

    def measure(self, dut_pin, periods=100, timeout=2):
        """Capture periods full high+low periods of dut_pin, an active high
        PWM output, and return its duty (0-1) and mean period in us.
        Recaptures up to STALL_RETRIES times if a capture misses edges."""
        for attempt in range(self.STALL_RETRIES + 1):
            lengths = self.capture(dut_pin, 2 * periods, timeout)
            pairs = [h + l for h, l in zip(lengths[0::2], lengths[1::2])]
            # The median period ignores the few pairs a miss merges, so
            # this doesn't assume the DUT's frequency is right
            missed = missed_edges(lengths, statistics.median(pairs))
            if not missed:
                break
            log.warning("%s capture %d missed %d edges%s", dut_pin,
                        attempt + 1, missed,
                        ", retrying" if attempt < self.STALL_RETRIES else "")
        else:
            raise ProbeError(f"{dut_pin}: all {self.STALL_RETRIES + 1} "
                             f"captures missed edges, last {missed}")
        high, low = lengths[0::2], lengths[1::2]
        period_lengths = [h + l for h, l in zip(high, low)]
        duty = sum(high) / sum(period_lengths)
        period_us = statistics.mean(period_lengths)
        log.info("%s duty %.2f%%, period %.1fus (min %.1f, max %.1f) over %d "
                 "periods", dut_pin, duty * 100, period_us,
                 min(period_lengths), max(period_lengths), periods)
        return duty, period_us

    def count_pulses(self, dut_pin, window):
        """How many edges dut_pin had over window seconds: 0 if it held
        one level throughout."""
        recording = self._record(dut_pin, 1_000_000)
        try:
            time.sleep(window)
        finally:
            edges = recording.stop()
        return len(edges)

    def start_record(self, dut_pin, max_pulses):
        """Start recording dut_pin's pulses, at most max_pulses of them,
        and return the time.time() the recording started, the clock
        SerialMonitor stamps lines with. The first pulse recorded is the
        first high one starting after that, within one period."""
        recording = self._record(dut_pin, max_pulses + 2)
        self._recordings[dut_pin] = recording
        return time.time()

    def stop_record(self, dut_pin):
        """Stop the recording start_record() began and return its pulse
        lengths, in us, high first."""
        recording = self._recordings.pop(dut_pin)
        recording.stop()
        if recording.overflowed:
            raise ProbeError(f"{dut_pin}: recording filled "
                             f"({len(recording.edges)} edges), its end is "
                             f"lost")
        self._check_dropped(dut_pin, recording)
        lengths = recording.lengths()
        log.info("%s recorded %d pulses", dut_pin, len(lengths))
        return lengths

    def level(self, dut_pin):
        """dut_pin's level now, read with the host pin's pull-down on, so
        an undriven DUT pin reads low. Ends any recording on the pin."""
        line = self._line(dut_pin)
        self._end_recording(dut_pin)
        import lgpio
        chip = lgpio.gpiochip_open(0)
        try:
            lgpio.gpio_claim_input(chip, line, lgpio.SET_PULL_DOWN)
            try:
                time.sleep(0.01)
                return bool(lgpio.gpio_read(chip, line))
            finally:
                lgpio.gpio_free(chip, line)
        finally:
            lgpio.gpiochip_close(chip)

    def close(self):
        """End every recording and stop keeping the PCIe link awake."""
        for dut_pin in list(self._recordings):
            try:
                self._end_recording(dut_pin)
            except ProbeError as e:
                log.warning("%s: %s", dut_pin, e)
        if self._keepalive is not None:
            self._keepalive.stop()
            self._keepalive = None

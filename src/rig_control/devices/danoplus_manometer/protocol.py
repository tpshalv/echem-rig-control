"""DANOPLUS digital manometer protocol (OEM PC software "GT5101").

No published document exists. The layout below was read from the vendor's
own ``Protocol.dll`` (class ``Protocol.Analyse``) and confirmed against a unit
on 2026-12-03; see README.md and decision 0030.

USB HID through a WCH "CH10x" bridge, VID 4348 / PID 55FF, no report IDs,
16-byte reports each way. A request is a three-letter ASCII command, optional
argument bytes, then ``#`` padding. Replies start with ``D`` and the command's
digit. Only the commands below are sent; the vendor's memory-delete (``C8W``),
alarm, logging-rate and clock commands are deliberately not implemented.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum
from math import isfinite
from threading import RLock
from time import monotonic

from rig_control.transports.hid_report import HidReportTransport


VENDOR_ID = 0x4348
PRODUCT_ID = 0x55FF
PAYLOAD_SIZE = 16
PADDING = b"#"

LINK = b"C1W"            # + 01 (link on) / 00 (link off). The gauge does not reply.
READ_LIVE = b"C4R"       # -> D4W live reading.
READ_SETTINGS = b"C3R"   # -> D3W settings block.
WRITE_SETTINGS = b"C3W"  # + settings block -> D3R acknowledgement.


class ManometerProtocolError(ValueError):
    """A reply cannot be trusted as a manometer reading."""


class GaugeMode(IntEnum):
    PRESSURE = 0
    DIFFERENTIAL = 1
    MAX = 2
    MIN = 3
    AVERAGE = 4

    @property
    def is_live(self) -> bool:
        return self in (GaugeMode.PRESSURE, GaugeMode.DIFFERENTIAL)


@dataclass(frozen=True, slots=True)
class GaugeUnit:
    code: int
    label: str          # As recorded; see rig_control.devices.differential_pressure.
    is_pressure: bool = True


#: Unit codes in the vendor's GetMainUnit order. Readings are recorded in the
#: unit the gauge reports, confirmed from every reply; screens and exports
#: convert (Settings › Units › differential pressures, psi by default).
UNITS: dict[int, GaugeUnit] = {unit.code: unit for unit in (
    GaugeUnit(0, "bar"), GaugeUnit(1, "mbar"), GaugeUnit(2, "kPa"), GaugeUnit(3, "kgf/cm2"),
    GaugeUnit(4, "mmHg"), GaugeUnit(5, "cmH2O"), GaugeUnit(6, "ozf/in2"), GaugeUnit(7, "psi"),
    GaugeUnit(8, "inHg"), GaugeUnit(9, "inH2O"), GaugeUnit(10, "ftH2O"), GaugeUnit(11, "hPa"),
    GaugeUnit(12, "Pa"), GaugeUnit(13, "m/s", False), GaugeUnit(14, "fpm", False),
)}


@dataclass(frozen=True, slots=True)
class LiveReading:
    value: float          # In the gauge's display unit.
    unit: GaugeUnit
    over_range: bool
    mode: GaugeMode
    gauge_clock: datetime | None  # The gauge's own clock; may be unset or wrong.

    def require_pressure(self) -> "LiveReading":
        if not self.unit.is_pressure:
            raise ManometerProtocolError(
                f"Gauge is showing {self.unit.label}, an airflow unit; set it to a pressure unit")
        return self


@dataclass(frozen=True, slots=True)
class GaugeSettings:
    records: int                  # Records currently held in the gauge's logger.
    logging_interval: int         # Logger interval, as the gauge stores it.
    internal_logging: bool
    auto_off_minutes: int         # 0 = never switch off.
    buzzer: int                   # Raw byte, preserved unchanged on write.

    def as_payload(self) -> bytes:
        for name, value, limit in (("records", self.records, 0xFFFF),
                                   ("logging_interval", self.logging_interval, 0xFFFF),
                                   ("auto_off_minutes", self.auto_off_minutes, 0xFF),
                                   ("buzzer", self.buzzer, 0xFF)):
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= limit:
                raise ValueError(f"{name} must be an integer 0..{limit}")
        return (self.records.to_bytes(2, "big") + self.logging_interval.to_bytes(2, "big")
                + bytes([int(self.internal_logging), self.auto_off_minutes, self.buzzer]))


def build_request(command: bytes, argument: bytes = b"") -> bytes:
    body = command + argument
    if len(body) > PAYLOAD_SIZE:
        raise ValueError("Manometer request is longer than one report")
    return body + PADDING * (PAYLOAD_SIZE - len(body))


def _require_header(reply: bytes, header: bytes) -> None:
    if len(reply) < PAYLOAD_SIZE or reply[:3] != header:
        raise ManometerProtocolError(f"Expected {header.decode()} reply, got {reply.hex(' ')}")


def _gauge_clock(reply: bytes) -> datetime | None:
    try:
        return datetime(2000 + reply[10], reply[11], reply[12], reply[13], reply[14], reply[15])
    except ValueError:
        return None


def parse_live(reply: bytes) -> LiveReading:
    _require_header(reply, b"D4W")
    raw = int.from_bytes(reply[3:5], "big", signed=True)
    unit_code, decimals = reply[5], reply[6]
    if unit_code not in UNITS:
        raise ManometerProtocolError(f"Unknown unit code {unit_code} in {reply.hex(' ')}")
    if decimals > 6:
        raise ManometerProtocolError(f"Implausible decimal count {decimals} in {reply.hex(' ')}")
    try:
        mode = GaugeMode(reply[8])
    except ValueError:
        raise ManometerProtocolError(f"Unknown gauge mode {reply[8]} in {reply.hex(' ')}") from None
    return LiveReading(raw / 10 ** decimals, UNITS[unit_code], reply[7] != 0, mode, _gauge_clock(reply))


def parse_settings(reply: bytes) -> GaugeSettings:
    _require_header(reply, b"D3W")
    return GaugeSettings(
        int.from_bytes(reply[3:5], "big"), int.from_bytes(reply[5:7], "big"),
        reply[7] != 0, reply[8], reply[9],
    )


class ManometerProtocol:
    def __init__(self, transport: HidReportTransport, timeout_seconds: float = 1.0,
                 *, trace: Callable[[str, bytes], None] | None = None) -> None:
        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or not isfinite(timeout_seconds) or timeout_seconds <= 0):
            raise ValueError("Protocol timeout must be finite and positive")
        if transport.payload_size != PAYLOAD_SIZE:
            raise ValueError(f"Manometer reports are {PAYLOAD_SIZE} bytes")
        self.transport = transport
        self.timeout_seconds = timeout_seconds
        self._trace = trace
        self._lock = RLock()

    def _send(self, request: bytes) -> None:
        self.transport.write(request)
        if self._trace is not None:
            self._trace("TX", request)

    def _request(self, request: bytes, header: bytes) -> bytes:
        with self._lock:
            # A late reply to a timed-out request must not answer this one.
            self.transport.discard_pending()
            self._send(request)
            deadline = monotonic() + self.timeout_seconds
            while (remaining := deadline - monotonic()) > 0:
                reply = self.transport.read(timeout_seconds=remaining)
                if not reply:
                    break
                if self._trace is not None:
                    self._trace("RX", reply)
                if reply[:3] == header:
                    return reply
            raise TimeoutError(f"No {header.decode()} reply from the manometer; is it switched on?")

    def link(self) -> None:
        """Tell the gauge a PC is attached, as the vendor software does first."""
        with self._lock:
            self._send(build_request(LINK, b"\x01"))

    def read_live(self) -> LiveReading:
        return parse_live(self._request(build_request(READ_LIVE), b"D4W"))

    def read_settings(self) -> GaugeSettings:
        return parse_settings(self._request(build_request(READ_SETTINGS), b"D3W"))

    def write_settings(self, settings: GaugeSettings) -> None:
        self._request(build_request(WRITE_SETTINGS, settings.as_payload()), b"D3R")

"""Fixed-size USB HID report I/O for instruments behind HID-UART bridge chips.

Some cheap meters (the DANOPLUS manometer's WCH "CH10x" bridge, VID 4348 /
PID 55FF) appear as a vendor-defined HID device instead of a COM port. Their
reports have no report ID: every exchange is one fixed-size payload. Device
protocols own the payload layout; this module only opens, writes and reads.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable
from math import isfinite
from typing import Any, Protocol


class HidReportTransport(ABC):
    """One open HID device exchanging fixed-size, report-ID-less payloads."""

    @property
    @abstractmethod
    def is_open(self) -> bool: ...

    @property
    @abstractmethod
    def payload_size(self) -> int:
        """Bytes per report, excluding the (zero) report-ID byte."""

    @abstractmethod
    def open(self) -> None: ...

    @abstractmethod
    def close(self) -> None: ...

    @abstractmethod
    def discard_pending(self) -> None:
        """Drop reports already queued, so the next read answers the next request."""

    @abstractmethod
    def write(self, payload: bytes) -> None:
        """Send exactly one report of payload_size bytes."""

    @abstractmethod
    def read(self, *, timeout_seconds: float) -> bytes:
        """Return one report payload, or empty bytes on timeout."""


class _HidDevice(Protocol):
    def open(self, vendor_id: int, product_id: int) -> None: ...
    def open_path(self, path: bytes) -> None: ...
    def close(self) -> None: ...
    def set_nonblocking(self, enabled: bool) -> Any: ...
    def write(self, data: list[int]) -> int: ...
    def read(self, size: int, timeout_ms: int = 0) -> list[int]: ...


def _validate_timeout(value: float) -> None:
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not isfinite(value) or value <= 0):
        raise ValueError("HID timeout must be finite and positive")


def list_hid_paths(vendor_id: int, product_id: int) -> tuple[str, ...]:
    """Paths of every attached HID interface with this vendor and product ID."""
    try:
        import hid
    except ImportError as error:
        raise RuntimeError("USB HID instruments require pip install -e .[hardware] (hidapi)") from error
    return tuple(
        item["path"].decode("ascii", "replace")
        for item in hid.enumerate(vendor_id, product_id)
    )


class HidapiReportTransport(HidReportTransport):
    """hidapi-backed transport for one HID device chosen by IDs or by path.

    With no path, exactly one matching device must be attached: two identical
    gauges would otherwise be indistinguishable and could swap between runs.
    """

    def __init__(self, vendor_id: int, product_id: int, payload_size: int, *,
                 path: str | None = None,
                 device_factory: Callable[[], _HidDevice] | None = None,
                 path_lister: Callable[[int, int], tuple[str, ...]] | None = None) -> None:
        for name, value in (("vendor_id", vendor_id), ("product_id", product_id)):
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFFFF:
                raise ValueError(f"{name} must be a 16-bit integer")
        if isinstance(payload_size, bool) or not isinstance(payload_size, int) or not 1 <= payload_size <= 64:
            raise ValueError("HID payload size must be 1..64 bytes")
        if path is not None and (not isinstance(path, str) or not path.strip()):
            raise ValueError("HID path must be nonempty text when given")
        self._vendor_id, self._product_id = vendor_id, product_id
        self._payload_size = payload_size
        self._path = path.strip() if path else None
        self._factory = device_factory
        self._lister = path_lister or list_hid_paths
        self._device: _HidDevice | None = None

    @property
    def is_open(self) -> bool:
        return self._device is not None

    @property
    def payload_size(self) -> int:
        return self._payload_size

    def _new_device(self) -> _HidDevice:
        if self._factory is not None:
            return self._factory()
        try:
            import hid
        except ImportError as error:
            raise RuntimeError("USB HID instruments require pip install -e .[hardware] (hidapi)") from error
        return hid.device()

    def open(self) -> None:
        if self.is_open:
            raise RuntimeError("HID device is already open")
        ids = f"{self._vendor_id:04X}:{self._product_id:04X}"
        path = self._path
        if path is None:
            paths = self._lister(self._vendor_id, self._product_id)
            if not paths:
                raise OSError(f"No USB HID device {ids} is attached")
            if len(paths) > 1:
                raise OSError(f"{len(paths)} USB HID devices {ids} are attached; set hid_path to choose one")
            path = paths[0]
        device = self._new_device()
        try:
            device.open_path(path.encode("ascii"))
            # Non-blocking, so an untimed read (discard_pending) returns at
            # once; hidapi's read(n, 0) would otherwise wait forever. Timed
            # reads still wait for their timeout.
            device.set_nonblocking(True)
        except Exception as error:
            try:
                device.close()
            finally:
                raise OSError(f"Could not open USB HID device {ids}: {error}") from error
        self._device = device

    def close(self) -> None:
        try:
            if self._device is not None:
                self._device.close()
        finally:
            self._device = None

    def _require_open(self) -> _HidDevice:
        if self._device is None:
            raise RuntimeError("HID device is not open")
        return self._device

    def discard_pending(self) -> None:
        device = self._require_open()
        for _ in range(64):  # Bounded: a streaming device cannot trap the caller.
            if not device.read(64):
                return

    def write(self, payload: bytes) -> None:
        device = self._require_open()
        if not isinstance(payload, bytes) or len(payload) != self._payload_size:
            raise ValueError(f"HID payload must be exactly {self._payload_size} bytes")
        written = device.write([0, *payload])
        if written != len(payload) + 1:
            raise OSError(f"Incomplete HID write: {written} of {len(payload) + 1} bytes")

    def read(self, *, timeout_seconds: float) -> bytes:
        device = self._require_open()
        _validate_timeout(timeout_seconds)
        data = device.read(64, max(1, round(timeout_seconds * 1000)))
        return bytes(data)

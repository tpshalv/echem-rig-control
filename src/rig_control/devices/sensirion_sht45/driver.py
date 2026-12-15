"""One SHT45 located by its sensor serial number across USB bridges."""

from datetime import UTC, datetime
from math import log
from threading import RLock

from rig_control.devices.base import Device
from rig_control.devices.measurement_source import DeviceMeasurement, MeasurementSource
from rig_control.devices.sensirion_sht45.configuration import Sht45Configuration
from rig_control.devices.sensirion_sht45.protocol import (
    Mcp2221I2c, Sht45Protocol, REPORT_SIZE, USB_PRODUCT_ID, USB_VENDOR_ID,
)
from rig_control.models import DeviceStatus, Measurement, Quality
from rig_control.transports.hid_report import HidapiReportTransport, HidReportTransport, list_hid_paths


def discover_sht45(*, timeout_seconds: float = 1.0,
                   paths: tuple[str, ...] | None = None,
                   transport_factory=None) -> tuple[tuple[str, str], ...]:
    """Return sensor serial and HID path for each readable bridge."""
    found = []
    for path in paths if paths is not None else list_hid_paths(USB_VENDOR_ID, USB_PRODUCT_ID):
        transport = (transport_factory(path) if transport_factory else
                     HidapiReportTransport(USB_VENDOR_ID, USB_PRODUCT_ID, REPORT_SIZE, path=path))
        try:
            transport.open()
            bus = Mcp2221I2c(transport, timeout_seconds)
            bus.start()
            found.append((Sht45Protocol(bus).serial_number(), path))
        except OSError:
            # Another rig device may already hold this HID path.
            continue
        finally:
            transport.close()
    return tuple(found)


class SensirionSht45(Device, MeasurementSource):
    passive_reconnect = True

    def __init__(self, configuration: Sht45Configuration, *, paths=None, transport_factory=None):
        self.configuration = configuration
        self._paths = paths
        self._transport_factory = transport_factory
        self._transport: HidReportTransport | None = None
        self._protocol: Sht45Protocol | None = None
        self._status = DeviceStatus.DISCONNECTED
        self._lock = RLock()

    @property
    def device_id(self) -> str:
        return self.configuration.device_id

    @property
    def calibration_id(self) -> str:
        return f"sht45_{self.configuration.serial_number.upper()}"

    @property
    def status(self) -> DeviceStatus:
        return self._status

    def connect(self) -> None:
        with self._lock:
            if self._transport is not None:
                raise RuntimeError("SHT45 is already connected")
            self._status = DeviceStatus.CONNECTING
            try:
                paths = self._paths() if self._paths else list_hid_paths(USB_VENDOR_ID, USB_PRODUCT_ID)
                failures = []
                for path in paths:
                    transport = (self._transport_factory(path) if self._transport_factory else
                                 HidapiReportTransport(USB_VENDOR_ID, USB_PRODUCT_ID, REPORT_SIZE, path=path))
                    try:
                        transport.open()
                        bus = Mcp2221I2c(transport, self.configuration.timeout_seconds)
                        bus.start()
                        protocol = Sht45Protocol(bus)
                        serial = protocol.serial_number()
                        if serial.upper() == self.configuration.serial_number.upper():
                            protocol.measure()
                            self._transport, self._protocol = transport, protocol
                            self._status = DeviceStatus.READY
                            return
                    except (OSError, TimeoutError, ValueError) as error:
                        failures.append(f"{path}: {error}")
                    finally:
                        if self._transport is not transport:
                            transport.close()
                raise OSError(f"SHT45 {self.configuration.serial_number} was not found on an available MCP2221 bridge"
                              + (f" ({'; '.join(failures)})" if failures else ""))
            except Exception:
                self._status = DeviceStatus.DISCONNECTED
                raise

    def disconnect(self) -> None:
        with self._lock:
            try:
                if self._transport is not None:
                    self._transport.close()
            finally:
                self._transport = self._protocol = None
                self._status = DeviceStatus.DISCONNECTED

    def read_measurements(self) -> tuple[DeviceMeasurement, ...]:
        with self._lock:
            if self._protocol is None:
                raise RuntimeError("SHT45 is not connected")
            try:
                temperature, humidity = self._protocol.measure()
            except Exception:
                self._status = DeviceStatus.FAULTED
                raise
            stamp = datetime.now(UTC)
            self._status = DeviceStatus.READY
            readings = [
                DeviceMeasurement("humidity", Measurement(humidity, "%RH", stamp,
                                  Quality.GOOD if 0 <= humidity <= 100 else Quality.UNCERTAIN)),
                DeviceMeasurement("temperature", Measurement(temperature, "degC", stamp,
                                  Quality.GOOD if -40 <= temperature <= 125 else Quality.UNCERTAIN)),
            ]
            if humidity > 0:
                # Magnus approximation over water. Out-of-range RH is kept raw
                # above, while the derived dew point is flagged as uncertain.
                effective_rh = min(humidity, 100.0)
                gamma = log(effective_rh / 100) + 17.62 * temperature / (243.12 + temperature)
                dew_point = 243.12 * gamma / (17.62 - gamma)
                readings.append(DeviceMeasurement("dew_point", Measurement(
                    dew_point, "degC", stamp,
                    Quality.GOOD if 0 < humidity <= 100 and -40 <= temperature <= 80 else Quality.UNCERTAIN,
                )))
            return tuple(readings)

from dataclasses import replace
from datetime import UTC, datetime
from threading import RLock

from rig_control.devices.danoplus_manometer.configuration import ManometerConfiguration
from rig_control.devices.danoplus_manometer.protocol import (
    GaugeSettings, LiveReading, ManometerProtocol,
)
from rig_control.devices.measurement_source import DeviceMeasurement
from rig_control.devices.sensor import Sensor
from rig_control.models import DeviceStatus, Measurement, Quality
from rig_control.read_retry import retry_read


CHANNEL = "pressure"


def measurement_from(reading: LiveReading, timestamp: datetime) -> Measurement:
    """One live reading in the unit the gauge reported for it.

    The unit comes from the same reply as the number, so a display changed
    mid-run is recorded truthfully; screens and exports convert to the
    chosen differential-pressure unit (psi by default).

    Max/Min/Avg modes show a held statistic, not the present pressure, so they
    are recorded as BAD rather than dropped: the gap stays explained. Over
    range is UNCERTAIN, matching the Alicat over-range flags.
    """
    if not reading.mode.is_live:
        quality = Quality.BAD
    elif reading.over_range:
        quality = Quality.UNCERTAIN
    else:
        quality = Quality.GOOD
    reading.require_pressure()
    return Measurement(reading.value, reading.unit.label, timestamp, quality)


class DanoplusManometer(Sensor):
    """Differential pressure from a DANOPLUS (GT5101 OEM) handheld manometer."""

    # Connecting only links, reads and (with keep_awake) re-applies auto-off
    # "never"; nothing on the rig changes, so polling may retry unattended.
    passive_reconnect = True

    def __init__(self, configuration: ManometerConfiguration, protocol: ManometerProtocol,
                 *, read_attempts: int = 3, read_retry_delay_seconds: float = 0.1) -> None:
        self.configuration = configuration
        self._protocol = protocol
        self._status = DeviceStatus.DISCONNECTED
        self._settings: GaugeSettings | None = None
        self._settings_changed: GaugeSettings | None = None
        self._read_attempts = read_attempts
        self._read_retry_delay_seconds = read_retry_delay_seconds
        self._lock = RLock()

    @property
    def device_id(self) -> str:
        return self.configuration.device_id

    @property
    def channels(self) -> tuple[str, ...]:
        return (CHANNEL,)

    @property
    def status(self) -> DeviceStatus:
        return self._status

    @property
    def settings(self) -> GaugeSettings | None:
        """Gauge settings as last read back during connect."""
        return self._settings

    @property
    def settings_before_change(self) -> GaugeSettings | None:
        """The settings found at connect, when keep_awake had to change them."""
        return self._settings_changed

    def connect(self) -> None:
        with self._lock:
            if self._protocol.transport.is_open:
                raise RuntimeError(f"Manometer {self.device_id!r} is already connected")
            self._status = DeviceStatus.CONNECTING
            try:
                self._protocol.transport.open()
                self._protocol.link()
                settings = self._read(self._protocol.read_settings)
                self._settings_changed = None
                if self.configuration.keep_awake and (settings.auto_off_minutes or settings.internal_logging):
                    wanted = replace(settings, auto_off_minutes=0, internal_logging=False)
                    self._protocol.write_settings(wanted)
                    confirmed = self._read(self._protocol.read_settings)
                    if confirmed.auto_off_minutes or confirmed.internal_logging:
                        raise RuntimeError(
                            "Gauge did not accept auto-off 'never' and logging off "
                            f"(reads back {confirmed})")
                    self._settings_changed, settings = settings, confirmed
                self._settings = settings
                measurement_from(self._read(self._protocol.read_live), datetime.now(UTC))
                self._status = DeviceStatus.READY
            except Exception as error:
                try:
                    self._protocol.transport.close()
                finally:
                    self._settings = None
                    self._status = DeviceStatus.FAULTED
                raise RuntimeError(f"Manometer {self.device_id!r} failed to connect: "
                                   f"{type(error).__name__}: {error}") from error

    def disconnect(self) -> None:
        with self._lock:
            try:
                self._protocol.transport.close()
            finally:
                self._settings = None
                self._status = DeviceStatus.DISCONNECTED

    def _read(self, operation):
        return retry_read(operation, attempts=self._read_attempts,
                          initial_delay_seconds=self._read_retry_delay_seconds)

    def read_measurement(self) -> Measurement:
        with self._lock:
            if self._status is not DeviceStatus.READY:
                raise RuntimeError(f"Manometer {self.device_id!r} is not ready")
            try:
                reading = self._read(self._protocol.read_live)
                return measurement_from(reading, datetime.now(UTC))
            except Exception as error:
                # FAULTED hands recovery to polling's passive reconnect, which
                # re-links and re-checks auto-off (a gauge that was switched
                # off may come back with factory settings).
                self._status = DeviceStatus.FAULTED
                raise RuntimeError(f"Manometer {self.device_id!r} failed to read: "
                                   f"{type(error).__name__}: {error}") from error

    def read_measurements(self) -> tuple[DeviceMeasurement, ...]:
        return (DeviceMeasurement(CHANNEL, self.read_measurement()),)

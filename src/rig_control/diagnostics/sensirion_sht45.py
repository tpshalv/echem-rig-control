"""Read-only SHT45 commissioning check."""

from dataclasses import dataclass

from rig_control.devices.measurement_source import DeviceMeasurement
from rig_control.devices.sensirion_sht45.configuration import Sht45Configuration
from rig_control.devices.sensirion_sht45.driver import SensirionSht45


@dataclass(frozen=True, slots=True)
class Sht45Diagnostic:
    serial_number: str
    readings: tuple[DeviceMeasurement, ...]


def check_sht45(configuration: Sht45Configuration) -> Sht45Diagnostic:
    device = SensirionSht45(configuration)
    try:
        device.connect()
        return Sht45Diagnostic(configuration.serial_number, device.read_measurements())
    finally:
        device.disconnect()

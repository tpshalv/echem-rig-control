from dataclasses import dataclass
from math import isfinite

from rig_control.rig_profile import DeviceBackend, DeviceCapability, RigProfile
from rig_control.devices.sensirion_sht45.protocol import USB_PRODUCT_ID, USB_VENDOR_ID

DRIVER = "sensirion_sht45"
CONNECTION_TYPE = "usb_hid"


@dataclass(frozen=True, slots=True)
class Sht45Configuration:
    device_id: str
    serial_number: str
    timeout_seconds: float = 1.0

    def __post_init__(self) -> None:
        if not isinstance(self.device_id, str) or not self.device_id.strip():
            raise ValueError("SHT45 device ID is required")
        if (not isinstance(self.serial_number, str) or len(self.serial_number) != 8
                or any(char not in "0123456789abcdefABCDEF" for char in self.serial_number)):
            raise ValueError("SHT45 serial number must be eight hex digits")
        if (isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, (int, float))
                or not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0):
            raise ValueError("SHT45 timeout must be finite and positive")


def configuration_from_profile(profile: RigProfile, device_id: str) -> Sht45Configuration:
    role = profile.get_role(device_id)
    if (role.driver != DRIVER or role.backend is not DeviceBackend.REAL
            or role.capability is not DeviceCapability.HUMIDITY_SENSOR):
        raise ValueError("SHT45 requires a real humidity sensor role")
    if role.connection_id is None or profile.get_connection(role.connection_id).connection_type != CONNECTION_TYPE:
        raise ValueError("SHT45 requires a usb_hid connection")
    serial = role.expected_identity.serial_number if role.expected_identity else None
    if serial is None:
        raise ValueError("SHT45 requires its expected sensor serial number")
    parameters = dict(profile.get_connection(role.connection_id).parameters) | dict(role.connection_parameters)
    if (parameters.get("vendor_id", USB_VENDOR_ID), parameters.get("product_id", USB_PRODUCT_ID)) != (USB_VENDOR_ID, USB_PRODUCT_ID):
        raise ValueError("SHT45 requires an MCP2221 USB bridge (04D8:00DD)")
    return Sht45Configuration(device_id, serial, parameters.get("timeout_seconds", 1.0))

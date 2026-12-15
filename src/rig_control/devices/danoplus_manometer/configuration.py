from dataclasses import dataclass
from math import isfinite

from rig_control.devices.danoplus_manometer.protocol import PRODUCT_ID, VENDOR_ID
from rig_control.rig_profile import DeviceBackend, DeviceCapability, RigProfile


DRIVER = "danoplus_manometer"
CONNECTION_TYPE = "usb_hid"
PRESSURE_CAPABILITIES = frozenset({
    DeviceCapability.PRESSURE_SENSOR_DIFFERENTIAL,
    DeviceCapability.PRESSURE_SENSOR_RELATIVE,
})


@dataclass(frozen=True, slots=True)
class ManometerConfiguration:
    device_id: str
    hid_path: str | None = None
    timeout_seconds: float = 1.0
    # Keep auto power-off at "never" and the gauge's own logger off, so a run
    # of days neither loses the gauge nor fills its memory.
    keep_awake: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.device_id, str) or not self.device_id.strip():
            raise ValueError("Device ID must be nonempty text")
        if self.hid_path is not None and (not isinstance(self.hid_path, str) or not self.hid_path.strip()):
            raise ValueError("HID path must be nonempty text when given")
        if (isinstance(self.timeout_seconds, bool)
                or not isinstance(self.timeout_seconds, (int, float))
                or not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0):
            raise ValueError("Timeout must be finite and positive")
        if not isinstance(self.keep_awake, bool):
            raise ValueError("keep_awake must be true or false")


def configuration_from_profile(profile: RigProfile, device_id: str) -> ManometerConfiguration:
    role = profile.get_role(device_id)
    if (role.driver != DRIVER or role.backend is not DeviceBackend.REAL
            or role.capability not in PRESSURE_CAPABILITIES):
        raise ValueError("DANOPLUS manometer requires a real differential or relative pressure-sensor role")
    if role.connection_id is None:
        raise ValueError(f"Manometer requires a {CONNECTION_TYPE} connection")
    connection = profile.get_connection(role.connection_id)
    if connection.connection_type != CONNECTION_TYPE:
        raise ValueError(f"Manometer connection must use {CONNECTION_TYPE}")
    if sum(r.connection_id == role.connection_id for r in profile.enabled_roles) > 1:
        raise ValueError("One manometer role must own the USB connection")
    parameters = dict(connection.parameters) | dict(role.connection_parameters)
    if (parameters.get("vendor_id", VENDOR_ID), parameters.get("product_id", PRODUCT_ID)) != (VENDOR_ID, PRODUCT_ID):
        raise ValueError("DANOPLUS manometer USB IDs are fixed at 4348:55FF")
    path = parameters.get("path")
    if path is not None and not isinstance(path, str):
        raise ValueError("path must be text")
    return ManometerConfiguration(
        device_id, path or None, parameters.get("timeout_seconds", 1.0),
        role.settings.get("keep_awake", True),
    )

from dataclasses import replace
import re

from rig_control.devices.kamoer_m1_stp.configuration import KamoerM1StpConfiguration
from rig_control.devices.pump import PumpLimits
from rig_control.devices.tasi_ta612c.configuration import Ta612cConfiguration
from rig_control.devices.atlas_ezo_hum.configuration import EzoHumConfiguration
from rig_control.devices.sensirion_sht45.configuration import Sht45Configuration, DRIVER as SHT45_DRIVER
from rig_control.devices.sensirion_sht45.protocol import USB_PRODUCT_ID as SHT45_USB_PID, USB_VENDOR_ID as SHT45_USB_VID

from rig_control.rig_profile import (
    ConnectionDefinition,
    DeviceBackend,
    DeviceCapability,
    DeviceRole,
    ExpectedDeviceIdentity,
    RigProfile,
)


from rig_control.devices.alicat.protocol_fields import AlicatFrameField
from rig_control.devices.alicat.verification import default_frame_layout
from rig_control.diagnostics.alicat import DiscoveredAlicat

from rig_control.ui.device_setup.types import (
    SCPI_POWER_SUPPLY_DRIVERS,
    AddAlicatRequest,
    AddKeithleyRequest,
    AddGuardianRequest,
    AddKamoerM1StpRequest,
    AddTemperatureProbeRequest,
    AddEzoHumRequest,
    AddSht45Request,
    AddManometerRequest,
    AddGcRequest,
)
from rig_control.devices.agilent_990_gc.configuration import (
    CONNECTION_TYPE as GC_CONNECTION_TYPE,
    DRIVER as GC_DRIVER,
    GcConfiguration,
)
from rig_control.devices.danoplus_manometer.configuration import (
    CONNECTION_TYPE as MANOMETER_CONNECTION_TYPE,
    DRIVER as MANOMETER_DRIVER,
    ManometerConfiguration,
)
from rig_control.devices.danoplus_manometer.protocol import (
    PRODUCT_ID as MANOMETER_PRODUCT_ID,
    VENDOR_ID as MANOMETER_VENDOR_ID,
)

class DeviceProfileBuilder:
    """Build validated candidate profiles without saving or probing hardware."""

    def __init__(self, profile: RigProfile) -> None:
        self._profile = profile

    def with_new_sht45(self, request: AddSht45Request) -> RigProfile:
        if not isinstance(request, AddSht45Request):
            raise TypeError("request must be an AddSht45Request")
        device_id, hardware_label = self._validate_new_device_identity(request.device_id, request.hardware_label)
        config = Sht45Configuration(device_id, request.serial_number.upper(), request.timeout_seconds)
        for role in self._profile.device_roles:
            if (role.driver == SHT45_DRIVER and role.expected_identity
                    and role.expected_identity.serial_number == config.serial_number):
                raise ValueError(f"SHT45 {config.serial_number} is already configured as {role.device_id}")
        connection_id = self._unique_connection_id(f"sht45_usb_{device_id}")
        connection = ConnectionDefinition(connection_id, "usb_hid", {
            "vendor_id": SHT45_USB_VID, "product_id": SHT45_USB_PID,
            "timeout_seconds": config.timeout_seconds,
        })
        settings = {"hardware_label": hardware_label}
        if request.purpose_label.strip():
            settings["purpose_label"] = request.purpose_label.strip()
        role = DeviceRole(device_id, hardware_label, DeviceCapability.HUMIDITY_SENSOR, SHT45_DRIVER,
                          backend=DeviceBackend.REAL, connection_id=connection_id, settings=settings,
                          expected_identity=ExpectedDeviceIdentity(manufacturer="Sensirion", model="SHT45",
                                                                   serial_number=config.serial_number),
                          system="Gas handling", poll_interval_seconds=request.poll_interval_seconds)
        return replace(self._profile, connections=self._profile.connections + (connection,),
                       device_roles=self._profile.device_roles + (role,))

    def with_new_alicat(
        self,
        request: AddAlicatRequest,
        detected: DiscoveredAlicat,
    ) -> RigProfile:
        """Build a candidate profile for one Alicat, using its detected role.

        The capability, frame layout and engineering units all come from the
        instrument itself. Nothing here asks the operator to choose a role.
        """

        if not isinstance(request, AddAlicatRequest):
            raise TypeError("request must be an AddAlicatRequest")
        if not isinstance(detected, DiscoveredAlicat):
            raise TypeError("detected must be a DiscoveredAlicat")
        device_id, hardware_label = self._validate_new_device_identity(
            request.device_id,
            request.hardware_label,
        )
        port = request.port.strip()
        if not port:
            raise ValueError("COM port cannot be empty")
        address = request.unit_address.strip().upper()
        if len(address) != 1 or not "A" <= address <= "Z":
            raise ValueError("Alicat address must be one letter A-Z")
        if address != detected.address.strip().upper():
            raise ValueError(
                f"The configuration was read from address {detected.address!r}, "
                f"not {address!r}"
            )
        if not detected.usable:
            raise ValueError(
                detected.configuration_error
                or "The instrument's control configuration could not be read"
            )

        is_controller = detected.is_controller is not False
        is_bpr = detected.detected_role == "bpr"
        if is_bpr and not request.downstream_valve_acknowledged:
            raise ValueError(
                "The back-pressure installation warning has not been acknowledged"
            )

        frame_fields = detected.frame_fields or default_frame_layout(
            controller=is_controller
        )
        units = alicat_frame_units(detected, frame_fields)
        flow_unit = units["flow_unit"]
        maximum_flow = _alicat_maximum_flow(request, detected, flow_unit)

        connection = self._find_alicat_connection(port)
        connections = self._profile.connections
        if connection is None:
            connection_id = self._unique_connection_id(
                f"alicat_bus_{port}"
            )
            connection = ConnectionDefinition(
                connection_id=connection_id,
                connection_type="serial_text",
                parameters={
                    "port": port,
                    "baud_rate": 19200,
                    "timeout_seconds": 1.0,
                },
            )
            connections += (connection,)

        for role in self._profile.enabled_roles:
            existing_address = role.connection_parameters.get("address")
            if (
                role.driver == "alicat"
                and role.connection_id == connection.connection_id
                and isinstance(existing_address, str)
                and existing_address.strip().upper() == address
            ):
                raise ValueError(
                    f"Address {address!r} is already used by "
                    f"{role.device_id!r} on {port}"
                )

        settings = {
            "maximum_flow": float(maximum_flow),
            "flow_unit": flow_unit,
            "volumetric_flow_unit": units["volumetric_flow_unit"],
            "pressure_unit": units["pressure_unit"],
            "temperature_unit": units["temperature_unit"],
            "frame_fields": ",".join(field.value for field in frame_fields),
            "hardware_label": hardware_label,
        }
        if units["totalized_flow_unit"] is not None:
            settings["totalized_flow_unit"] = units["totalized_flow_unit"]
        if is_bpr:
            # A record that the installation warning was shown and accepted.
            settings.update(
                downstream_valve_confirmed=True,
                maximum_pressure_bara=DEFAULT_MAXIMUM_PRESSURE_BARA,
            )
        purpose = request.purpose_label.strip()
        if purpose:
            settings["purpose_label"] = purpose

        role = DeviceRole(
            device_id=device_id,
            friendly_name=hardware_label,
            capability=(
                DeviceCapability.BACK_PRESSURE_CONTROLLER if is_bpr else
                DeviceCapability.MASS_FLOW_CONTROLLER
                if is_controller
                else DeviceCapability.MASS_FLOW_METER
            ),
            driver="alicat",
            backend=DeviceBackend.REAL,
            required=True,
            enabled=True,
            expected_identity=ExpectedDeviceIdentity(
                manufacturer="Alicat",
                model=detected.model,
                serial_number=detected.serial_number,
            ),
            connection_id=connection.connection_id,
            connection_parameters={"address": address},
            settings=settings,
            poll_interval_seconds=request.poll_interval_seconds,
        )
        return replace(
            self._profile,
            connections=connections,
            device_roles=self._profile.device_roles + (role,),
        )

    def with_new_keithley(
        self,
        request: AddKeithleyRequest,
    ) -> RigProfile:
        if not isinstance(request, AddKeithleyRequest):
            raise TypeError("request must be an AddKeithleyRequest")
        if request.driver not in SCPI_POWER_SUPPLY_DRIVERS:
            raise ValueError(
                f"Unsupported power-supply driver {request.driver!r}"
            )
        device_id, hardware_label = self._validate_new_device_identity(
            request.device_id,
            request.hardware_label,
        )
        method = request.connection_method.strip().casefold()
        if method not in {"ethernet", "visa"}:
            raise ValueError(
                "Power-supply connection method must be Ethernet or VISA"
            )
        if request.visa_backend not in {"@py", "@ni"}:
            raise ValueError("Power-supply VISA backend must be '@py' or '@ni'")
        host = request.host.strip()
        resource_name = request.resource_name.strip()
        if method == "visa":
            if not resource_name:
                raise ValueError(
                    "Power-supply VISA resource name cannot be empty"
                )
        else:
            if not host:
                raise ValueError(
                    "Power-supply host name or IP address cannot be empty"
                )
            if not isinstance(request.port, int) or isinstance(request.port, bool):
                raise TypeError("Power-supply port must be an integer")
            if not 1 <= request.port <= 65535:
                raise ValueError("Power-supply port must be between 1 and 65535")

        numeric_limits = {
            "timeout": request.timeout_seconds,
            "maximum voltage": request.maximum_voltage,
            "maximum current": request.maximum_current,
            "maximum power": request.maximum_power,
        }
        if not isinstance(request.visa_baud_rate, int) or isinstance(
            request.visa_baud_rate, bool
        ):
            raise TypeError("Power-supply VISA baud rate must be an integer")
        if request.visa_baud_rate <= 0:
            raise ValueError(
                "Power-supply VISA baud rate must be greater than zero"
            )
        for name, value in numeric_limits.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"Power-supply {name} must be numeric")
            if value <= 0:
                raise ValueError(
                    f"Power-supply {name} must be greater than zero"
                )

        for role in self._profile.enabled_roles:
            if (
                role.driver not in SCPI_POWER_SUPPLY_DRIVERS
                or role.connection_id is None
            ):
                continue
            connection = self._profile.get_connection(role.connection_id)
            existing_resource = connection.parameters.get("resource_name")
            existing_host = connection.parameters.get("host")
            existing_port = connection.parameters.get("port")
            duplicate = (
                method == "visa"
                and isinstance(existing_resource, str)
                and existing_resource.casefold() == resource_name.casefold()
            ) or (
                method == "ethernet"
                and
                isinstance(existing_host, str)
                and existing_host.casefold() == host.casefold()
                and existing_port == request.port
            )
            if duplicate:
                raise ValueError(
                    f"Power-supply target "
                    f"{resource_name if method == 'visa' else f'{host}:{request.port}'} "
                    "is already used "
                    f"by {role.device_id!r}"
                )

        target = resource_name if method == "visa" else host
        connection_id = self._unique_connection_id(
            f"{SCPI_POWER_SUPPLY_DRIVERS[request.driver]['connection_prefix']}_{method}_"
            + re.sub(
                r"[^a-z0-9]+",
                "_",
                target.casefold(),
            ).strip("_")
        )
        connection = ConnectionDefinition(
            connection_id=connection_id,
            connection_type=("visa_scpi" if method == "visa" else "socket_scpi"),
            parameters=(
                {
                    "resource_name": resource_name,
                    "baud_rate": request.visa_baud_rate,
                    "visa_backend": request.visa_backend,
                    "timeout_seconds": float(request.timeout_seconds),
                }
                if method == "visa"
                else {
                    "host": host,
                    "port": request.port,
                    "timeout_seconds": float(request.timeout_seconds),
                }
            ),
        )
        settings = {
            "maximum_voltage": float(request.maximum_voltage),
            "maximum_current": float(request.maximum_current),
            "maximum_power": float(request.maximum_power),
            "hardware_label": hardware_label,
        }
        purpose = request.purpose_label.strip()
        if purpose:
            settings["purpose_label"] = purpose

        role = DeviceRole(
            device_id=device_id,
            friendly_name=hardware_label,
            capability=DeviceCapability.DC_POWER_SUPPLY,
            driver=request.driver,
            backend=DeviceBackend.REAL,
            required=True,
            enabled=True,
            expected_identity=ExpectedDeviceIdentity(
                manufacturer=str(
                    SCPI_POWER_SUPPLY_DRIVERS[request.driver]["manufacturer"]
                ),
                model=str(SCPI_POWER_SUPPLY_DRIVERS[request.driver]["model"]),
            ),
            connection_id=connection_id,
            settings=settings,
            poll_interval_seconds=request.poll_interval_seconds,
        )
        return replace(
            self._profile,
            connections=self._profile.connections + (connection,),
            device_roles=self._profile.device_roles + (role,),
        )

    def with_new_guardian(
        self,
        request: AddGuardianRequest,
    ) -> RigProfile:
        if not isinstance(request, AddGuardianRequest):
            raise TypeError("request must be an AddGuardianRequest")
        device_id, hardware_label = self._validate_new_device_identity(
            request.device_id,
            request.hardware_label,
        )
        port = request.port.strip()
        if not port:
            raise ValueError("Guardian requires a serial port")
        timeout = request.timeout_seconds
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise TypeError("Guardian timeout must be numeric")
        if timeout <= 0:
            raise ValueError("Guardian timeout must be greater than zero")
        for name, value in (
            ("maximum temperature", request.maximum_temperature),
            ("maximum speed", request.maximum_speed),
        ):
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"Guardian {name} must be numeric")
            if value <= 0:
                raise ValueError(f"Guardian {name} must be greater than zero")

        for role in self._profile.enabled_roles:
            if role.driver != "ohaus_guardian_5000" or role.connection_id is None:
                continue
            connection = self._profile.get_connection(role.connection_id)
            existing_port = connection.parameters.get("port")
            if (
                isinstance(existing_port, str)
                and existing_port.casefold() == port.casefold()
            ):
                raise ValueError(
                    f"Port {port!r} is already used by {role.device_id!r}"
                )

        connection_id = self._unique_connection_id(f"guardian_serial_{port}")
        connection = ConnectionDefinition(
            connection_id=connection_id,
            connection_type="serial_text",
            parameters={
                "port": port,
                "baud_rate": 9600,
                "timeout_seconds": float(timeout),
            },
        )

        settings: dict[str, object] = {"hardware_label": hardware_label}
        if request.maximum_temperature is not None:
            settings["maximum_temperature"] = float(request.maximum_temperature)
        if request.maximum_speed is not None:
            settings["maximum_speed"] = float(request.maximum_speed)
        purpose = request.purpose_label.strip()
        if purpose:
            settings["purpose_label"] = purpose

        role = DeviceRole(
            device_id=device_id,
            friendly_name=hardware_label,
            capability=DeviceCapability.HOTPLATE_STIRRER,
            driver="ohaus_guardian_5000",
            backend=DeviceBackend.REAL,
            required=True,
            enabled=True,
            expected_identity=ExpectedDeviceIdentity(manufacturer="OHAUS"),
            connection_id=connection_id,
            settings=settings,
            poll_interval_seconds=request.poll_interval_seconds,
        )
        return replace(
            self._profile,
            connections=self._profile.connections + (connection,),
            device_roles=self._profile.device_roles + (role,),
        )

    def with_new_temperature_probe(self, request: AddTemperatureProbeRequest) -> RigProfile:
        if not isinstance(request, AddTemperatureProbeRequest):
            raise TypeError("request must be an AddTemperatureProbeRequest")
        device_id, hardware_label = self._validate_new_device_identity(request.device_id, request.hardware_label)
        port = request.port.strip()
        if not port:
            raise ValueError("Temperature probe requires a serial port")
        timeout = float(request.timeout_seconds)
        if timeout <= 0:
            raise ValueError("Temperature probe timeout must be positive")
        channels = tuple(c.strip() for c in request.channels.split(","))
        configuration = Ta612cConfiguration(device_id, port, timeout, channels)
        for role in self._profile.enabled_roles:
            if role.connection_id is None:
                continue
            connection = self._profile.get_connection(role.connection_id)
            if role.driver == "tasi_ta612c" and str(connection.parameters.get("port", "")).casefold() == port.casefold():
                raise ValueError(f"Port {port!r} is already used by {role.device_id!r}")
        connection_id = self._unique_connection_id(f"thermocouple_serial_{port}")
        connection = ConnectionDefinition(connection_id, "serial_binary", {"port": port, "baud_rate": 9600, "timeout_seconds": timeout})
        settings = {"channels": ",".join(configuration.channels), "hardware_label": hardware_label}
        if request.purpose_label.strip():
            settings["purpose_label"] = request.purpose_label.strip()
        role = DeviceRole(device_id, hardware_label, DeviceCapability.TEMPERATURE_SENSOR, "tasi_ta612c", connection_id=connection_id, settings=settings, system="Thermal", poll_interval_seconds=request.poll_interval_seconds)
        return replace(self._profile, connections=self._profile.connections + (connection,), device_roles=self._profile.device_roles + (role,))

    def with_new_gc(self, request: AddGcRequest) -> RigProfile:
        if not isinstance(request, AddGcRequest):
            raise TypeError("request must be an AddGcRequest")
        device_id, hardware_label = self._validate_new_device_identity(request.device_id, request.hardware_label)
        configuration = GcConfiguration(device_id, request.host.strip(), int(request.port), 1,
                                        float(request.timeout_seconds), request.wmod_path.strip())
        for role in self._profile.enabled_roles:
            if role.driver == GC_DRIVER and role.connection_id is not None:
                connection = self._profile.get_connection(role.connection_id)
                if (connection.parameters.get("host"), connection.parameters.get("port")) == (
                        configuration.host, configuration.port):
                    # One persistent connection, used by one worker only.
                    raise ValueError(f"{configuration.host}:{configuration.port} is already used by {role.device_id!r}")
        connection_id = self._unique_connection_id(f"gc_modbus_{device_id}")
        connection = ConnectionDefinition(connection_id, GC_CONNECTION_TYPE, {
            "host": configuration.host, "port": configuration.port, "unit_id": configuration.unit_id,
            "timeout_seconds": configuration.timeout_seconds,
        })
        settings = {"hardware_label": hardware_label, "wmod_path": configuration.wmod_path}
        if request.purpose_label.strip():
            settings["purpose_label"] = request.purpose_label.strip()
        role = DeviceRole(device_id, hardware_label, DeviceCapability.GAS_CHROMATOGRAPH, GC_DRIVER,
                          connection_id=connection_id, settings=settings, system="Analysis",
                          poll_interval_seconds=request.poll_interval_seconds)
        return replace(self._profile, connections=self._profile.connections + (connection,),
                       device_roles=self._profile.device_roles + (role,))

    def with_new_manometer(self, request: AddManometerRequest) -> RigProfile:
        if not isinstance(request, AddManometerRequest):
            raise TypeError("request must be an AddManometerRequest")
        device_id, hardware_label = self._validate_new_device_identity(request.device_id, request.hardware_label)
        configuration = ManometerConfiguration(device_id, None, float(request.timeout_seconds), request.keep_awake)
        for role in self._profile.enabled_roles:
            if role.driver == MANOMETER_DRIVER:
                # Without a chosen HID path a second identical gauge is ambiguous.
                raise ValueError(f"A DANOPLUS manometer is already configured as {role.device_id!r}")
        connection_id = self._unique_connection_id(f"manometer_usb_{device_id}")
        connection = ConnectionDefinition(connection_id, MANOMETER_CONNECTION_TYPE, {
            "vendor_id": MANOMETER_VENDOR_ID, "product_id": MANOMETER_PRODUCT_ID,
            "timeout_seconds": configuration.timeout_seconds,
        })
        settings = {"hardware_label": hardware_label, "keep_awake": configuration.keep_awake}
        if request.purpose_label.strip():
            settings["purpose_label"] = request.purpose_label.strip()
        role = DeviceRole(device_id, hardware_label, DeviceCapability.PRESSURE_SENSOR_DIFFERENTIAL, MANOMETER_DRIVER,
                          connection_id=connection_id, settings=settings, system="Gas flow",
                          poll_interval_seconds=request.poll_interval_seconds)
        return replace(self._profile, connections=self._profile.connections + (connection,), device_roles=self._profile.device_roles + (role,))

    def with_new_ezo_hum(self, request: AddEzoHumRequest) -> RigProfile:
        if not isinstance(request, AddEzoHumRequest):
            raise TypeError("request must be an AddEzoHumRequest")
        device_id, hardware_label = self._validate_new_device_identity(
            request.device_id, request.hardware_label
        )
        configuration = EzoHumConfiguration(
            device_id, request.port.strip(), request.timeout_seconds,
            request.include_dew_point,
        )
        for role in self._profile.enabled_roles:
            if role.connection_id is None:
                continue
            connection = self._profile.get_connection(role.connection_id)
            existing_port = connection.parameters.get("port")
            if (
                isinstance(existing_port, str)
                and existing_port.casefold() == configuration.port.casefold()
            ):
                raise ValueError(
                    f"Port {configuration.port!r} is already used by {role.device_id!r}"
                )
        connection_id = self._unique_connection_id(
            f"ezo_hum_serial_{configuration.port}"
        )
        connection = ConnectionDefinition(
            connection_id, "serial_text", {
                "port": configuration.port,
                "baud_rate": 9600,
                "timeout_seconds": configuration.timeout_seconds,
            }
        )
        settings: dict[str, object] = {
            "hardware_label": hardware_label,
            "include_dew_point": configuration.include_dew_point,
        }
        purpose = request.purpose_label.strip()
        if purpose:
            settings["purpose_label"] = purpose
        role = DeviceRole(
            device_id, hardware_label, DeviceCapability.HUMIDITY_SENSOR,
            "atlas_ezo_hum", backend=DeviceBackend.REAL,
            connection_id=connection_id, settings=settings,
            expected_identity=ExpectedDeviceIdentity(
                manufacturer="Atlas Scientific", model="EZO-HUM"
            ),
            system="Gas handling", poll_interval_seconds=request.poll_interval_seconds,
        )
        return replace(
            self._profile,
            connections=self._profile.connections + (connection,),
            device_roles=self._profile.device_roles + (role,),
        )

    def with_new_kamoer_m1_stp(self, request: AddKamoerM1StpRequest) -> RigProfile:
        if not isinstance(request, AddKamoerM1StpRequest):
            raise TypeError("request must be an AddKamoerM1StpRequest")
        device_id, hardware_label = self._validate_new_device_identity(request.device_id, request.hardware_label)
        port = request.port.strip()
        if not port:
            raise ValueError("Peristaltic pump requires a serial port")
        # Reuses the driver's own validation (slave range, timeout, speed limit)
        # rather than duplicating it here.
        configuration = KamoerM1StpConfiguration(
            device_id, port, request.slave, float(request.timeout_seconds),
            PumpLimits(request.maximum_speed_rpm),
        )
        for role in self._profile.enabled_roles:
            if role.connection_id is None:
                continue
            connection = self._profile.get_connection(role.connection_id)
            if role.driver == "kamoer_m1_stp" and str(connection.parameters.get("port", "")).casefold() == port.casefold():
                raise ValueError(f"Port {port!r} is already used by {role.device_id!r}")
        connection_id = self._unique_connection_id(f"pump_serial_{port}")
        connection = ConnectionDefinition(connection_id, "serial_binary", {"port": port, "baud_rate": 9600, "timeout_seconds": configuration.timeout_seconds})
        settings = {"slave": configuration.slave, "maximum_speed_rpm": configuration.limits.maximum_speed_rpm}
        if request.purpose_label.strip():
            settings["purpose_label"] = request.purpose_label.strip()
        role = DeviceRole(device_id, hardware_label, DeviceCapability.PERISTALTIC_PUMP, "kamoer_m1_stp", connection_id=connection_id, settings=settings, system="Fluid handling")
        return replace(self._profile, connections=self._profile.connections + (connection,), device_roles=self._profile.device_roles + (role,))

    def _find_alicat_connection(
        self,
        port: str,
    ) -> ConnectionDefinition | None:
        for connection in self._profile.connections:
            configured_port = connection.parameters.get("port")
            if (
                connection.connection_type == "serial_text"
                and isinstance(configured_port, str)
                and configured_port.casefold() == port.casefold()
                and any(
                    role.driver == "alicat"
                    and role.connection_id == connection.connection_id
                    for role in self._profile.device_roles
                )
            ):
                return connection
        return None

    def _unique_connection_id(self, value: str) -> str:
        base = re.sub(
            r"[^a-z0-9]+",
            "_",
            value.casefold(),
        ).strip("_")
        existing = {
            connection.connection_id for connection in self._profile.connections
        }
        candidate = base
        suffix = 2
        while candidate in existing:
            candidate = f"{base}_{suffix}"
            suffix += 1
        return candidate

    def _validate_new_device_identity(
        self,
        device_id_value: str,
        hardware_label_value: str,
    ) -> tuple[str, str]:
        device_id = device_id_value.strip()
        if not re.fullmatch(r"[a-z][a-z0-9_]*", device_id):
            raise ValueError(
                "Device ID must start with a lowercase letter and contain "
                "only lowercase letters, numbers, and underscores"
            )
        if any(
            role.device_id == device_id for role in self._profile.device_roles
        ):
            raise ValueError(f"Device ID {device_id!r} already exists")
        hardware_label = hardware_label_value.strip()
        if not hardware_label:
            raise ValueError("Hardware label cannot be empty")
        return device_id, hardware_label


#: The rig's normal ceiling; a deliberate override lives in app settings.
DEFAULT_MAXIMUM_PRESSURE_BARA = 2.5

#: Unused by a pressure controller, which never accepts a flow setpoint.
BPR_PLACEHOLDER_FLOW_LIMIT = 1.0

#: Used only for a column the instrument did not print a unit for.
_FALLBACK_UNITS = {
    AlicatFrameField.MASS_FLOW: "SCCM",
    AlicatFrameField.VOLUMETRIC_FLOW: "CCM",
    AlicatFrameField.ABSOLUTE_PRESSURE: "psia",
    AlicatFrameField.GAS_TEMPERATURE: "degC",
}


def alicat_frame_units(
    detected: DiscoveredAlicat,
    frame_fields: tuple[AlicatFrameField, ...],
) -> dict[str, str | None]:
    """Associate each frame column with the unit the instrument reports.

    The data-frame table names a unit per column, so a reading keeps the unit
    its instrument printed. For the controlled variable the LR setpoint unit
    wins: it is what a setpoint is accepted and read back in.
    """

    def column(field: AlicatFrameField) -> str | None:
        return detected.unit_for(field) or _FALLBACK_UNITS.get(field)

    units: dict[str, str | None] = {
        "flow_unit": column(AlicatFrameField.MASS_FLOW),
        "volumetric_flow_unit": column(AlicatFrameField.VOLUMETRIC_FLOW),
        "pressure_unit": column(AlicatFrameField.ABSOLUTE_PRESSURE),
        "temperature_unit": column(AlicatFrameField.GAS_TEMPERATURE),
        "totalized_flow_unit": None,
    }
    setpoint_unit = (detected.setpoint_unit or "").strip()
    if setpoint_unit:
        if detected.detected_role == "bpr":
            units["pressure_unit"] = setpoint_unit
        else:
            units["flow_unit"] = setpoint_unit
    if AlicatFrameField.TOTALIZED_FLOW in frame_fields:
        units["totalized_flow_unit"] = (
            detected.unit_for(AlicatFrameField.TOTALIZED_FLOW)
            or units["volumetric_flow_unit"]
        )
    return units


def _alicat_maximum_flow(
    request: AddAlicatRequest,
    detected: DiscoveredAlicat,
    flow_unit: str,
) -> float:
    if request.maximum_flow is not None:
        if isinstance(request.maximum_flow, bool) or not isinstance(
            request.maximum_flow, (int, float)
        ):
            raise TypeError("Maximum flow must be numeric")
        if request.maximum_flow <= 0:
            raise ValueError("Maximum flow must be greater than zero")
        return float(request.maximum_flow)
    if detected.detected_role == "mfc" and detected.maximum_setpoint:
        return float(detected.maximum_setpoint)
    if detected.inferred_maximum_flow_sccm:
        # The model name states a range in SCCM. Convert it into the unit this
        # instrument actually reports, or a meter would be given a limit a
        # thousand times too large.
        scale = {"sccm": 1.0, "slpm": 0.001}.get(flow_unit.strip().casefold())
        if scale is not None:
            return float(detected.inferred_maximum_flow_sccm) * scale
    if detected.detected_role == "bpr":
        # A pressure controller is never sent a flow setpoint, so this limit
        # is a placeholder; its pressure ceiling is what bounds its control.
        return BPR_PLACEHOLDER_FLOW_LIMIT
    raise ValueError(
        f"The instrument did not report a flow range in {flow_unit}, so enter "
        "its maximum flow"
    )

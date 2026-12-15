from dataclasses import replace

import pytest

from rig_control.devices.sensirion_sht45.configuration import Sht45Configuration
from rig_control.devices.sensirion_sht45.driver import SensirionSht45, discover_sht45
from rig_control.calibrated_channels import CalibratedChannels
from rig_control.devices.linear_calibration import CalibrationPoint
from rig_control.devices.measurement_source import DeviceMeasurement
from rig_control.instrument_settings.calibration import HumidityCalibrationService
from rig_control.models import Measurement
from rig_control.devices.sensirion_sht45.protocol import Mcp2221I2c, Sht45Protocol, crc8
from rig_control.rig_profile_loading import load_rig_profile
from rig_control.ui.device_setup.model import DeviceSetupViewModel
from rig_control.ui.device_setup.profile_builders import DeviceProfileBuilder
from rig_control.ui.device_setup.types import AddSht45Request


def words(first, second):
    a, b = first.to_bytes(2, "big"), second.to_bytes(2, "big")
    return a + bytes((crc8(a),)) + b + bytes((crc8(b),))


class Bridge:
    def __init__(self, serial="1234ABCD"):
        self.serial = serial
        self.is_open = False
        self.payload_size = 64
        self.commands = []
        self.last = b""
        self.pending = b""

    def open(self):
        self.is_open = True

    def close(self):
        self.is_open = False

    def write(self, data):
        self.last = data
        self.commands.append(data)
        if data[0] == 0x90 and data[4] == 0x89:
            self.pending = words(int(self.serial[:4], 16), int(self.serial[4:], 16))
        if data[0] == 0x90 and data[4] == 0xFD:
            self.pending = words(32768, 32768)

    def read(self, *, timeout_seconds):
        response = bytearray(64)
        response[0] = self.last[0]
        if self.last[0] == 0x10:
            response[3] = 0x20 if self.last[3] == 0x20 else 0
        if self.last[0] == 0x40:
            response[3] = len(self.pending)
            response[4:4 + len(self.pending)] = self.pending
            self.pending = b""
        return bytes(response)


def test_mcp2221_sht45_protocol_and_crc():
    bridge = Bridge()
    bridge.open()
    bus = Mcp2221I2c(bridge)
    bus.start()
    sensor = Sht45Protocol(bus)
    assert sensor.serial_number() == "1234ABCD"
    temperature, humidity = sensor.measure()
    assert temperature == pytest.approx(42.5, abs=0.01)
    assert humidity == pytest.approx(56.5, abs=0.01)
    assert any(command[:4] == b"\x91\x06\x00\x89" for command in bridge.commands)
    with pytest.raises(ValueError, match="CRC"):
        sensor._words(b"\0" * 6)


def test_two_bridges_match_sensor_serial_and_reject_mismatch():
    bridges = {"first": Bridge("1234ABCD"), "second": Bridge("AABBCCDD")}
    assert discover_sht45(paths=tuple(bridges), transport_factory=bridges.get) == (
        ("1234ABCD", "first"), ("AABBCCDD", "second"))
    device = SensirionSht45(Sht45Configuration("outlet_humidity", "AABBCCDD"),
                            paths=lambda: tuple(bridges), transport_factory=bridges.get)
    device.connect()
    assert [reading.channel for reading in device.read_measurements()] == ["humidity", "temperature", "dew_point"]
    assert not bridges["first"].is_open and bridges["second"].is_open
    device.disconnect()
    wrong = SensirionSht45(Sht45Configuration("inlet_humidity", "DEADBEEF"),
                           paths=lambda: tuple(bridges), transport_factory=bridges.get)
    with pytest.raises(OSError, match="was not found"):
        wrong.connect()


def test_setup_adds_sensor_with_serial_and_checks_before_save(tmp_path):
    profile = load_rig_profile("rig-profile.esp32.toml")
    # The sample profile already uses inlet and outlet, so give the new probe its own role.
    request = AddSht45Request("third_humidity", "Third humidity", "", "AABBCCDD")
    candidate = DeviceProfileBuilder(profile).with_new_sht45(request)
    assert candidate.get_role("third_humidity").expected_identity.serial_number == "AABBCCDD"
    with pytest.raises(ValueError, match="already configured"):
        DeviceProfileBuilder(candidate).with_new_sht45(replace(request, device_id="fourth_humidity"))
    model = DeviceSetupViewModel(profile, profile_path=tmp_path / "profile.toml",
                                 sht45_checker=lambda configuration: type("Diagnostic", (), {
                                     "serial_number": configuration.serial_number, "readings": ()})())
    result = model.add_sht45_and_check(request)
    assert result.succeeded
    assert model.profile.get_role("third_humidity").driver == "sensirion_sht45"


def test_sht45_does_not_inherit_calibration_for_replaced_ezo_role(tmp_path):
    service = HumidityCalibrationService(directory=tmp_path)
    for calibration_id in ("inlet_humidity", "sht45_1234ABCD"):
        candidate = service.fit_candidate(calibration_id, "salt fit", "operator",
                                          [CalibrationPoint(30, 35), CalibrationPoint(70, 79)])
        assert service.accept(candidate).succeeded
    sensor = SensirionSht45(Sht45Configuration("inlet_humidity", "AABBCCDD"))
    raw = (DeviceMeasurement("humidity", Measurement(40, "%RH")),)
    calibrated = CalibratedChannels(humidity=service)
    assert calibrated.add_to(sensor, raw) == raw
    matching = SensirionSht45(Sht45Configuration("inlet_humidity", "1234ABCD"))
    assert calibrated.add_to(matching, raw)[1].channel == "humidity_co2_corrected"

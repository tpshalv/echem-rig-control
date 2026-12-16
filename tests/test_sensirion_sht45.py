from dataclasses import replace
import json

import pytest

from rig_control.control.commands import CommandSource, HeatSht45
from rig_control.control.service import ControlAccessError, RigControlService
from rig_control.devices.manager import DeviceManager
from rig_control.devices.sensirion_sht45 import driver
from rig_control.devices.sensirion_sht45.configuration import Sht45Configuration
from rig_control.devices.sensirion_sht45.driver import SensirionSht45, discover_sht45
from rig_control.calibrated_channels import CalibratedChannels
from rig_control.devices.linear_calibration import CalibrationPoint
from rig_control.devices.measurement_source import DeviceMeasurement
from rig_control.instrument_settings.calibration import HumidityCalibrationService
from rig_control.models import Measurement, Quality
from rig_control.experiment_recording import ExperimentRecorder
from rig_control.polling import PollingService
from rig_control.ui.operation.model import OperationViewModel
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
        if data[0] == 0x90 and data[4] == 0x32:
            self.pending = words(50000, 4000)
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


@pytest.fixture
def probe(monkeypatch):
    bridge = Bridge()
    monkeypatch.setattr("rig_control.devices.sensirion_sht45.protocol.sleep", lambda _: None)
    device = SensirionSht45(Sht45Configuration("probe", bridge.serial),
                             paths=lambda: ("usb",), transport_factory=lambda _: bridge)
    device.connect()
    try:
        yield device, bridge
    finally:
        device.disconnect()


def pulses(bridge):
    return sum(c[0] == 0x90 and c[4] == 0x32 for c in bridge.commands)


def test_manual_pulse_is_audited_and_flags_only_affected_probe(probe, monkeypatch, tmp_path):
    sensor, bridge = probe
    monkeypatch.setattr(driver, "monotonic", lambda: 100)
    manager = DeviceManager()
    manager.register(sensor)
    events = []
    service = RigControlService(manager, event_sink=lambda event, _: events.append(event))
    model = OperationViewModel(manager, PollingService(manager, interval_seconds=60),
                               ExperimentRecorder(), service, profile_id="test")

    def action():
        return next(row for row in model.channel_rows() if row.channel == "sht45_heater")

    assert action().writable and action().editor == "action"
    assert not model.apply_channel_value("probe", "sht45_heater", True).succeeded
    with pytest.raises(ControlAccessError):
        service.execute(HeatSht45("probe", False, CommandSource.RECIPE))
    assert pulses(bridge) == 0
    assert model.apply_channel_value("probe", "sht45_heater", "short").succeeded
    audit = json.loads(events[-1].message)
    assert audit["command"] == "HeatSht45" and audit["outcome"] == "succeeded"
    assert audit["parameters"]["extended"] is False
    assert not action().writable and "Cooling" in action().value
    assert not model.apply_channel_value("probe", "sht45_heater", "extended").succeeded
    assert pulses(bridge) == 1
    raw = sensor.read_measurements()
    assert raw[0].measurement.value == pytest.approx(56.5, abs=0.01)
    humidity = HumidityCalibrationService(directory=tmp_path)
    fit = humidity.fit_candidate(sensor.calibration_id, "salt", "TPS",
                                 [CalibrationPoint(30, 35), CalibrationPoint(70, 79)])
    assert humidity.accept(fit).succeeded
    corrected = CalibratedChannels(humidity=humidity).add_to(sensor, raw)
    assert len(corrected) == 4
    assert all(r.measurement.quality is Quality.BAD for r in corrected)
    monkeypatch.setattr(driver, "monotonic", lambda: 161)
    assert action().writable
    assert all(r.measurement.quality is Quality.GOOD for r in sensor.read_measurements())
    sensor.disconnect()
    assert not model.channel_rows()


def test_no_heat_at_high_temperature_or_during_fault_lock(probe, monkeypatch):
    sensor, bridge = probe
    manager = DeviceManager()
    manager.register(sensor)
    service = RigControlService(manager)
    service.enter_fault_lock()
    with pytest.raises(ControlAccessError):
        service.execute(HeatSht45("probe", False, CommandSource.MANUAL))
    monkeypatch.setattr(sensor._protocol, "measure", lambda: (65, 50))
    with pytest.raises(ValueError, match="65"):
        sensor.start_heater(extended=True)
    assert sensor.heater_phase == "idle" and pulses(bridge) == 0


@pytest.mark.parametrize("stop", ["disconnect", "enter_safe_state", "complete", "error"])
def test_extended_recovery_is_finite_and_cancellable(probe, monkeypatch, stop):
    sensor, bridge = probe
    pending = []

    class DeferredThread:
        def __init__(self, *, target, args, **kwargs):
            self.run = lambda: target(*args)

        def start(self):
            pending.append(self.run)

    monkeypatch.setattr(driver, "Thread", DeferredThread)
    sensor.start_heater(extended=True)
    assert sensor.heater_phase == "heating" and pulses(bridge) == 1
    assert all(r.measurement.quality is Quality.BAD for r in sensor.read_measurements())
    waits = []
    token = sensor._heating

    def wait(seconds):
        waits.append(seconds)
        return token.is_set()

    monkeypatch.setattr(token, "wait", wait)
    if stop == "error":
        monkeypatch.setattr(sensor._protocol, "measure", lambda: (66, 50))
    elif stop != "complete":
        getattr(sensor, stop)()
    pending.pop()()
    assert sensor.heater_phase == "cooling"
    assert pulses(bridge) == (60 if stop == "complete" else 1)
    assert waits == [2.0] * (59 if stop == "complete" else 1)
    assert bool(sensor.heater_error) == (stop == "error")


def test_manual_recovery_during_recipe_is_never_pinned_and_stops_on_close(probe, monkeypatch):
    from concurrent.futures import Future
    from rig_control.recipes.execution import RecipeRunner

    sensor, bridge = probe
    manager = DeviceManager()
    manager.register(sensor)
    control = RigControlService(manager)
    runner = RecipeRunner(control, manager)
    model = OperationViewModel(manager, PollingService(manager, interval_seconds=60),
                               ExperimentRecorder(), control, profile_id="test", recipe_runner=runner)
    control.begin_recipe_control()
    assert not model.apply_channel_value("probe", "sht45_heater", "extended").succeeded
    assert pulses(bridge) == 0

    def submit(work):
        result = Future()
        result.set_result(work())
        return result

    monkeypatch.setattr(runner, "_submit", submit)
    runner.override(HeatSht45("probe", True, CommandSource.MANUAL), pin=True)
    assert not runner._pins
    assert control.history[-1].command.source is CommandSource.RECIPE_OVERRIDE
    assert pulses(bridge) == 1 and sensor.heater_phase == "heating"
    assert not model.shutdown()
    assert sensor.heater_phase == "cooling"


def test_heater_request_does_not_survive_a_recipe_timeout(probe, monkeypatch):
    from concurrent.futures import Future
    from rig_control.recipes.execution import RecipeRunner, RevisionRefused

    sensor, bridge = probe
    manager = DeviceManager()
    manager.register(sensor)
    control = RigControlService(manager)
    runner = RecipeRunner(control, manager)
    pending = Future()
    monkeypatch.setattr(runner, "_submit", lambda work: pending)
    with pytest.raises(RevisionRefused, match="cancelled"):
        runner.override(HeatSht45("probe", False, CommandSource.MANUAL), pin=False, timeout=0)
    assert pending.cancelled() and pulses(bridge) == 0

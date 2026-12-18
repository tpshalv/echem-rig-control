from collections import deque
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import json

import pytest

from rig_control.data.in_memory_writer import InMemoryExperimentWriter
from rig_control.data.records import MeasurementRecord
from rig_control.devices.manager import DeviceManager
from rig_control.devices.simulated_sensor import SimulatedSensor
from rig_control.devices.simulated_mfc import SimulatedMassFlowController
from rig_control.devices.simulated_power_supply import SimulatedPowerSupply
from rig_control.devices.mass_flow_controller import MassFlowControllerLimits
from rig_control.devices.power_supply import (
    PowerSupplyLimits,
    PowerSupplyOperatingMode,
)
from rig_control.experiment_recording import ExperimentRecorder
from rig_control.devices.pump import Pump, PumpDirection, PumpLimits
from rig_control.devices.linear_calibration import CalibrationPoint
from rig_control.instrument_settings.calibration import PumpCalibrationService
from rig_control.models import DeviceStatus, Event, Measurement, Quality
from rig_control.polling import PollingBatch, PollingFailure, PollingService
from rig_control.control.service import RigControlService
from rig_control.ui.operation.model import LiveMeasurementRow, OperationViewModel
from rig_control.rig_profile import DeviceBackend, DeviceCapability, DeviceRole, RigProfile


class _StubPump(Pump):
    """Minimal, stateful Pump for tests -- no real I/O."""

    def __init__(self, device_id: str, maximum_speed_rpm: float = 100.0) -> None:
        self._device_id = device_id
        self._status = DeviceStatus.READY
        self._limits = PumpLimits(maximum_speed_rpm)
        self._speed_setpoint_rpm: float | None = None
        self._direction: PumpDirection | None = None
        self._running: bool | None = None

    @property
    def device_id(self) -> str:
        return self._device_id

    @property
    def status(self) -> DeviceStatus:
        return self._status

    def connect(self) -> None:
        self._status = DeviceStatus.READY

    def disconnect(self) -> None:
        self._status = DeviceStatus.DISCONNECTED

    @property
    def limits(self) -> PumpLimits:
        return self._limits

    @property
    def speed_setpoint_rpm(self) -> float | None:
        return self._speed_setpoint_rpm

    def set_speed_rpm(self, rpm: float) -> None:
        self._speed_setpoint_rpm = rpm

    @property
    def direction(self) -> PumpDirection | None:
        return self._direction

    def set_direction(self, direction: PumpDirection) -> None:
        self._direction = direction

    @property
    def running(self) -> bool | None:
        return self._running

    def start(self) -> None:
        self._running = True

    def stop(self) -> None:
        self._running = False

    def enter_safe_state(self) -> None:
        self._running = False


FIXED_TIME = datetime(2026, 8, 18, 15, 0, tzinfo=UTC)


def make_model() -> tuple[
    OperationViewModel,
    DeviceManager,
    PollingService,
    InMemoryExperimentWriter,
]:
    manager = DeviceManager()
    manager.register(SimulatedSensor("temperature", 25.0, "degC"))
    writer = InMemoryExperimentWriter()
    recorder = ExperimentRecorder(writer_factory=lambda _root: writer)
    polling = PollingService(
        manager,
        interval_seconds=60.0,
        batch_handler=recorder.record_batch,
    )
    return (
        OperationViewModel(
            manager,
            polling,
            recorder,
            RigControlService(manager),
            profile_id="simulation",
        ),
        manager,
        polling,
        writer,
    )


def measurement_batch(
    value: float = 25.0,
    timestamp: datetime = FIXED_TIME,
) -> PollingBatch:
    return PollingBatch(
        started_at=FIXED_TIME,
        finished_at=FIXED_TIME,
        measurements=(
            MeasurementRecord(
                device_id="temperature",
                channel="temperature",
                measurement=Measurement(
                    value,
                    "degC",
                    timestamp=timestamp,
                    quality=Quality.GOOD,
                ),
            ),
        ),
        failures=(),
        events=(),
    )


def test_connect_all_connects_configured_devices() -> None:
    model, manager, _, _ = make_model()

    results = model.connect_all()

    assert all(result.succeeded for result in results)
    assert manager.summaries()[0].status.value == "ready"


def test_monitoring_has_explicit_start_and_stop() -> None:
    model, _, _, _ = make_model()

    started = model.start_monitoring()
    stopped = model.stop_monitoring()

    assert started.succeeded is True
    assert stopped.succeeded is True
    assert model.is_monitoring is False


def test_recording_requires_monitoring_and_output_folder() -> None:
    model, _, _, _ = make_model()

    inactive = model.start_recording(
        experiment_id="EXP-1",
        operator="operator",
        output_directory="data",
    )
    model.start_monitoring()
    missing_folder = model.start_recording(
        experiment_id="EXP-1",
        operator="operator",
        output_directory="",
    )
    model.stop_monitoring()

    assert inactive.succeeded is False
    assert "monitoring" in inactive.summary
    assert missing_folder.succeeded is False
    assert "output folder" in missing_folder.summary


def test_start_and_stop_recording_use_existing_recorder() -> None:
    model, _, _, writer = make_model()
    model.start_monitoring()

    started = model.start_recording(
        experiment_id="EXP-1",
        operator="operator",
        output_directory="unused",
        notes="test notes",
    )

    assert started.succeeded is True
    assert model.is_recording is True
    assert writer.metadata is not None
    assert writer.metadata.extra["rig_profile_id"] == "simulation"
    assert writer.metadata.notes == "test notes"

    stopped = model.stop_recording()
    model.stop_monitoring()
    assert stopped.succeeded is True
    assert model.is_recording is False


def test_start_recording_attaches_active_pump_calibration(tmp_path) -> None:
    manager = DeviceManager()
    manager.register(_StubPump("pump1"))
    writer = InMemoryExperimentWriter()
    recorder = ExperimentRecorder(writer_factory=lambda _root: writer)
    polling = PollingService(manager, interval_seconds=60.0, batch_handler=recorder.record_batch)
    calibration_service = PumpCalibrationService(directory=tmp_path)
    calibration_service.accept(calibration_service.fit_candidate(
        "pump1", "2026-10-27", "operator",
        [CalibrationPoint(10.0, 20.0), CalibrationPoint(20.0, 42.0), CalibrationPoint(30.0, 61.0)],
        "new tubing",
    ))
    model = OperationViewModel(
        manager, polling, recorder, RigControlService(manager),
        profile_id="simulation", pump_calibration_service=calibration_service,
    )
    active = calibration_service.active_calibration("pump1")

    model.start_monitoring()
    started = model.start_recording(experiment_id="EXP-1", operator="operator", output_directory="unused")

    assert started.succeeded is True
    (recorded,) = json.loads(writer.metadata.extra["calibrations_json"])
    assert recorded["device_id"] == "pump1"
    assert recorded["kind"] == "pump"
    assert (recorded["name"], recorded["notes"]) == ("2026-10-27", "new tubing")
    assert recorded["slope"] == pytest.approx(active.fit.slope)
    assert recorded["intercept"] == pytest.approx(active.fit.intercept)


def test_start_recording_omits_pumps_with_no_accepted_calibration(tmp_path) -> None:
    manager = DeviceManager()
    manager.register(_StubPump("pump1"))
    writer = InMemoryExperimentWriter()
    recorder = ExperimentRecorder(writer_factory=lambda _root: writer)
    polling = PollingService(manager, interval_seconds=60.0, batch_handler=recorder.record_batch)
    model = OperationViewModel(
        manager, polling, recorder, RigControlService(manager),
        profile_id="simulation", pump_calibration_service=PumpCalibrationService(directory=tmp_path),
    )

    model.start_monitoring()
    started = model.start_recording(experiment_id="EXP-1", operator="operator", output_directory="unused")

    assert started.succeeded is True
    assert "calibrations_json" not in writer.metadata.extra


def test_monitoring_cannot_stop_while_recording() -> None:
    model, _, _, _ = make_model()
    model.start_monitoring()
    model.start_recording(
        experiment_id="EXP-1",
        operator="operator",
        output_directory="unused",
    )

    result = model.stop_monitoring()

    assert result.succeeded is False
    assert "Stop experiment recording" in result.summary
    model.shutdown()


def test_polling_queue_updates_live_measurements() -> None:
    model, _, polling, _ = make_model()
    polling.results.put(measurement_batch(27.5))

    count = model.collect_polling_results()

    assert count == 1
    assert model.measurement_rows()[0].value == 27.5
    assert model.measurement_rows()[0].quality == "good"


def test_measurement_history_has_configurable_bounded_default() -> None:
    model, _, polling, _ = make_model()

    assert model.history_limit == 120
    for value in range(125):
        polling._enqueue_result(measurement_batch(float(value)))
    model.collect_polling_results()

    history = model.measurement_history("temperature", "temperature")
    assert len(history) == 120
    assert history[0].value == 5.0
    assert history[-1].value == 124.0


def test_reducing_history_limit_keeps_newest_readings() -> None:
    model, _, polling, _ = make_model()
    for value in range(5):
        polling.results.put(measurement_batch(float(value)))
    model.collect_polling_results()

    model.set_history_limit(3)

    assert model.history_limit == 3
    assert [
        row.value
        for row in model.measurement_history(
            "temperature",
            "temperature",
        )
    ] == [2.0, 3.0, 4.0]


def test_changed_history_limit_applies_to_future_readings() -> None:
    model, _, polling, _ = make_model()
    model.set_history_limit(2)
    for value in range(3):
        polling.results.put(measurement_batch(float(value)))
    model.collect_polling_results()

    assert [
        row.value
        for row in model.measurement_history(
            "temperature",
            "temperature",
        )
    ] == [1.0, 2.0]


def test_period_history_spans_time_range_and_preserves_spike() -> None:
    model, _, polling, _ = make_model()
    for second in range(700):
        value = 500.0 if second == 250 else float(second % 10)
        polling.results.put(
            measurement_batch(value, FIXED_TIME + timedelta(seconds=second))
        )
        model.collect_polling_results()

    recent = model.measurement_history("temperature", "temperature")
    period = model.measurement_history_for_period(
        "temperature", "temperature", 600
    )

    assert len(recent) == 120
    assert len(period) <= 500
    assert period[0].timestamp <= FIXED_TIME + timedelta(seconds=109)
    assert period[-1].timestamp == FIXED_TIME + timedelta(seconds=699)
    assert any(row.value == 500.0 for row in period)


def test_whole_run_history_is_bounded_and_keeps_endpoints() -> None:
    model, _, polling, _ = make_model()
    for second in range(1_100):
        polling.results.put(
            measurement_batch(
                float(second), FIXED_TIME + timedelta(seconds=second)
            )
        )
        model.collect_polling_results()

    period = model.measurement_history_for_period(
        "temperature", "temperature", None
    )

    assert len(period) <= 500
    assert period[0].value == 0.0
    assert period[-1].value == 1_099.0


def test_long_selected_period_keeps_raw_resolution_for_short_run() -> None:
    model, _, polling, _ = make_model()
    model.set_history_limit(500)
    for second in range(200):
        polling.results.put(
            measurement_batch(
                float(second), FIXED_TIME + timedelta(seconds=second)
            )
        )
        model.collect_polling_results()

    eight_hours = model.measurement_history_for_period(
        "temperature", "temperature", 28_800
    )

    assert len(eight_hours) == 200
    assert [row.value for row in eight_hours] == [float(i) for i in range(200)]


@pytest.mark.parametrize("invalid", [0, 1, -1])
def test_history_limit_validation_is_clear(invalid: int) -> None:
    model, _, _, _ = make_model()

    with pytest.raises(ValueError, match="at least 2"):
        model.set_history_limit(invalid)

def test_history_limit_rejects_boolean() -> None:
    model, _, _, _ = make_model()

    with pytest.raises(TypeError, match="integer"):
        model.set_history_limit(True)  # type: ignore[arg-type]


def test_device_warning_persists_until_a_successful_read() -> None:
    model, _, polling, _ = make_model()
    polling.results.put(measurement_batch())
    model.collect_polling_results()
    polling.results.put(
        PollingBatch(
            started_at=FIXED_TIME,
            finished_at=FIXED_TIME,
            measurements=(),
            failures=(
                PollingFailure(
                    device_id="temperature",
                    operation="read measurements",
                    error_type="OSError",
                    message="connection lost",
                ),
            ),
            events=(Event("temperature", "Polling failed"),),
        )
    )
    model.collect_polling_results()

    assert model.warnings() == (
        ("temperature", "OSError: connection lost"),
    )
    assert model.measurement_rows()[0].quality == "stale"
    assert len(model.measurement_history("temperature", "temperature")) == 1
    assert len(model.events) == 1

    polling.results.put(measurement_batch())
    model.collect_polling_results()
    assert model.warnings() == ()


def test_retained_events_are_bounded() -> None:
    model, _, polling, _ = make_model()
    model._events = deque(maxlen=3)
    for index in range(5):
        polling.results.put(
            PollingBatch(
                started_at=FIXED_TIME,
                finished_at=FIXED_TIME,
                measurements=(),
                failures=(),
                events=(Event("test", f"event {index}"),),
            )
        )
    model.collect_polling_results()

    assert [event.message for event in model.events] == [
        "event 2",
        "event 3",
        "event 4",
    ]


def test_shutdown_stops_feature_services_but_leaves_session_devices_connected() -> None:
    model, manager, _, _ = make_model()
    model.connect_all()
    model.start_monitoring()

    failures = model.shutdown()

    assert failures == ()
    assert model.is_monitoring is False
    assert manager.summaries()[0].status.value == "ready"


def test_unified_channels_separate_measurements_from_limits_and_setpoints() -> None:
    manager = DeviceManager()
    manager.register(SimulatedPowerSupply("supply", PowerSupplyLimits(30, 5, 100)))
    manager.register(SimulatedMassFlowController(
        "mfc", MassFlowControllerLimits(2000, "sccm")
    ))
    writer = InMemoryExperimentWriter()
    recorder = ExperimentRecorder(writer_factory=lambda _root: writer)
    polling = PollingService(manager, interval_seconds=60, batch_handler=recorder.record_batch)
    profile = RigProfile("rig", "Rig", (
        DeviceRole("supply", "Main supply", DeviceCapability.DC_POWER_SUPPLY,
                   "simulated", DeviceBackend.SIMULATED),
        DeviceRole("mfc", "Hydrogen MFC", DeviceCapability.MASS_FLOW_CONTROLLER,
                   "simulated", DeviceBackend.SIMULATED),
    ))
    model = OperationViewModel(
        manager, polling, recorder, RigControlService(manager),
        profile_id="rig", profile=profile,
    )
    model.connect_all()
    model._measurements[("supply", "voltage")] = LiveMeasurementRow(
        "supply", "voltage", 4.9, "V", "good", FIXED_TIME
    )
    model._measurements[("supply", "current")] = LiveMeasurementRow(
        "supply", "current", 0.4, "A", "good", FIXED_TIME
    )
    model._measurements[("mfc", "mass_flow")] = LiveMeasurementRow(
        "mfc", "mass_flow", 95, "sccm", "good", FIXED_TIME
    )

    rows = {(row.device_id, row.channel): row for row in model.channel_rows()}

    assert model.systems() == ("Electrical", "Gas flow")
    assert rows[("supply", "voltage")].writable is False
    assert rows[("supply", "voltage")].value == 4.9
    assert rows[("supply", "voltage_setpoint")].writable is True
    assert rows[("supply", "voltage_setpoint")].value == 0.0
    assert rows[("supply", "current")].writable is False
    assert rows[("supply", "current_limit")].writable is True
    assert rows[("mfc", "mass_flow")].writable is False
    assert rows[("mfc", "setpoint")].writable is True


def test_pump_dashboard_rows_and_manual_commands() -> None:
    manager = DeviceManager()
    manager.register(_StubPump("pump1", maximum_speed_rpm=150.0))
    writer = InMemoryExperimentWriter()
    recorder = ExperimentRecorder(writer_factory=lambda _root: writer)
    polling = PollingService(manager, interval_seconds=60, batch_handler=recorder.record_batch)
    profile = RigProfile("rig", "Rig", (
        DeviceRole("pump1", "Feed pump", DeviceCapability.PERISTALTIC_PUMP,
                   "kamoer_m1_stp", DeviceBackend.REAL),
    ))
    model = OperationViewModel(
        manager, polling, recorder, RigControlService(manager),
        profile_id="rig", profile=profile,
    )

    assert model.systems() == ("Fluid handling",)
    rows = {(row.device_id, row.channel): row for row in model.channel_rows()}
    assert rows[("pump1", "speed_setpoint")].writable is True
    assert rows[("pump1", "speed_setpoint")].editor == "number"
    assert rows[("pump1", "speed_setpoint")].maximum == 150.0
    assert rows[("pump1", "direction")].editor == "direction"
    assert rows[("pump1", "direction")].value is None
    assert rows[("pump1", "running")].editor == "running"
    assert rows[("pump1", "running")].value is None

    speed_result = model.apply_channel_value("pump1", "speed_setpoint", 42.5)
    direction_result = model.apply_channel_value("pump1", "direction", "reverse")
    running_result = model.apply_channel_value("pump1", "running", True)

    assert speed_result.succeeded is True
    assert direction_result.succeeded is True
    assert running_result.succeeded is True

    rows = {(row.device_id, row.channel): row for row in model.channel_rows()}
    assert rows[("pump1", "speed_setpoint")].value == 42.5
    assert rows[("pump1", "direction")].value == "reverse"
    assert rows[("pump1", "running")].value is True


def test_hotplate_dashboard_rows_and_manual_commands() -> None:
    from rig_control.devices.ohaus_guardian_5000 import OhausGuardian5000
    from rig_control.devices.ohaus_guardian_5000.configuration import GuardianLimits
    from tests.test_ohaus_guardian_5000 import Instrument

    manager = DeviceManager()
    hotplate = OhausGuardian5000("hotplate", Instrument(),
                                 GuardianLimits(maximum_temperature=300.0))
    manager.register(hotplate)
    writer = InMemoryExperimentWriter()
    recorder = ExperimentRecorder(writer_factory=lambda _root: writer)
    polling = PollingService(manager, interval_seconds=60, batch_handler=recorder.record_batch)
    profile = RigProfile("rig", "Rig", (
        DeviceRole("hotplate", "Guardian 5000", DeviceCapability.HOTPLATE_STIRRER,
                   "ohaus_guardian_5000", DeviceBackend.REAL),
    ))
    model = OperationViewModel(
        manager, polling, recorder, RigControlService(manager),
        profile_id="rig", profile=profile,
    )
    assert model.channel_rows() == ()  # Nothing until connected.

    results = model.connect_all()
    assert results[0].succeeded is True
    # A second press reports the device as already connected, not an error.
    again = model.connect_all()
    assert again[0].succeeded is True and "already connected" in again[0].summary

    assert model.systems() == ("Thermal",)
    rows = {row.channel: row for row in model.channel_rows()}
    assert rows["temperature"].value is None and rows["temperature"].unit == "degC"
    assert rows["stir_speed"].unit == "rpm"
    assert rows["target_temperature"].writable is True
    assert rows["target_temperature"].value == 100.0
    assert rows["target_temperature"].maximum == 300.0  # Rig ceiling below 360 rating.
    assert rows["target_speed"].minimum == 50.0 and rows["target_speed"].maximum == 1800
    assert rows["heating_enabled"].editor == "boolean"
    assert rows["heating_enabled"].value is False
    assert rows["operating_mode_readback"].value == "idle"

    assert model.apply_channel_value("hotplate", "target_temperature", 150.0).succeeded
    assert model.apply_channel_value("hotplate", "target_speed", 400.0).succeeded
    assert model.apply_channel_value("hotplate", "heating_enabled", True).succeeded
    assert model.apply_channel_value("hotplate", "stirring_enabled", True).succeeded
    rows = {row.channel: row for row in model.channel_rows()}
    assert rows["target_temperature"].value == 150.0
    assert rows["target_speed"].value == 400.0
    assert rows["heating_enabled"].value is True
    assert rows["stirring_enabled"].value is True

    refused = model.apply_channel_value("hotplate", "target_temperature", 350.0)
    assert refused.succeeded is False  # Above the rig ceiling.
    assert model.apply_channel_value("hotplate", "heating_enabled", False).succeeded
    assert hotplate.heating_enabled is False


def test_channel_labels_swap_with_power_supply_operating_mode() -> None:
    manager = DeviceManager()
    manager.register(SimulatedPowerSupply("supply", PowerSupplyLimits(30, 108, 1080)))
    writer = InMemoryExperimentWriter()
    recorder = ExperimentRecorder(writer_factory=lambda _root: writer)
    polling = PollingService(manager, interval_seconds=60, batch_handler=recorder.record_batch)
    profile = RigProfile("rig", "Rig", (
        DeviceRole("supply", "Main supply", DeviceCapability.DC_POWER_SUPPLY,
                   "simulated", DeviceBackend.SIMULATED),
    ))
    model = OperationViewModel(
        manager, polling, recorder, RigControlService(manager),
        profile_id="rig", profile=profile,
    )
    model.connect_all()

    default_rows = {
        (row.device_id, row.channel): row for row in model.channel_rows()
    }
    assert default_rows[("supply", "voltage")].channel_name == "Voltage"
    assert default_rows[("supply", "voltage_setpoint")].channel_name == "Voltage limit"
    assert default_rows[("supply", "current_limit")].channel_name == "Current setpoint"
    # The conservative manual defaults leave both source settings at zero.
    assert default_rows[("supply", "voltage_setpoint")].value == 0.0
    assert default_rows[("supply", "current_limit")].value == 0.0

    result = model.manual_control.set_power_supply_operating_mode(
        "supply", PowerSupplyOperatingMode.CONSTANT_VOLTAGE,
    )
    assert result.succeeded is True

    switched_rows = {
        (row.device_id, row.channel): row for row in model.channel_rows()
    }
    assert switched_rows[("supply", "voltage_setpoint")].channel_name == "Voltage setpoint"
    assert switched_rows[("supply", "current_limit")].channel_name == "Current limit"


def test_connected_device_channels_are_visible_before_monitoring_starts() -> None:
    model, _, _, _ = make_model()

    assert model.channel_rows() == ()
    model.connect_all()
    rows = model.channel_rows()

    assert len(rows) == 1
    assert rows[0].device_id == "temperature"
    assert rows[0].channel == "measurement"
    assert rows[0].value is None
    assert rows[0].timestamp is None

    model._measurements[("temperature", "measurement")] = LiveMeasurementRow(
        "temperature", "measurement", 24.5, "degC", "good", FIXED_TIME
    )
    live_rows = model.channel_rows()

    assert len(live_rows) == 1
    assert live_rows[0].value == 24.5


def test_explicit_profile_system_overrides_inferred_system() -> None:
    model, manager, polling, _ = make_model()
    profile = RigProfile("simulation", "Simulation", (
        DeviceRole(
            "temperature", "Chamber sensor", DeviceCapability.TEMPERATURE_SENSOR,
            "simulated", DeviceBackend.SIMULATED, system="Environment",
        ),
    ))
    overridden = OperationViewModel(
        manager, polling, model._experiment_recorder,
        RigControlService(manager), profile_id="simulation", profile=profile,
    )

    assert overridden.systems() == ("Environment",)


def test_watchdog_rearm_uses_existing_manual_control_path() -> None:
    model, _, _, _ = make_model()
    calls = []
    model.manual_control = SimpleNamespace(
        rearm_controller=lambda device_id: (
            calls.append(device_id)
            or SimpleNamespace(succeeded=True, summary="Watchdog rearmed", technical_details=None)
        )
    )

    result = model.apply_channel_value("esp32", "watchdog_rearm", True)

    assert result.succeeded is True
    assert calls == ["esp32"]


def test_flow_rows_and_entries_follow_the_chosen_display_unit():
    """A flow typed in SCCM must reach a SLPM instrument as SLPM."""

    from rig_control.devices.mass_flow_controller import MassFlowControllerLimits
    from rig_control.devices.simulated_mfc import SimulatedMassFlowController
    from rig_control.display_units import DisplayUnits

    device = SimulatedMassFlowController("mfc_a", MassFlowControllerLimits(2.0, "SLPM"))
    manager = DeviceManager()
    manager.register(device)
    device.connect()
    model = OperationViewModel(
        manager,
        PollingService(manager),
        ExperimentRecorder(),
        RigControlService(manager),
        profile_id="test",
        display_units=DisplayUnits(flow="SCCM"),
    )

    row = {r.channel: r for r in model.channel_rows()}["setpoint"]
    assert row.unit == "SCCM"
    assert row.maximum == 2000.0  # 2 SLPM shown in SCCM

    assert model.apply_channel_value("mfc_a", "setpoint", 200).succeeded

    # The device holds its own unit; 200 SCCM is 0.2 SLPM.
    assert device.flow_setpoint == pytest.approx(0.2)
    assert {r.channel: r for r in model.channel_rows()}["setpoint"].value == pytest.approx(200.0)


def test_native_display_units_leave_flow_exactly_as_the_device_has_it():
    from rig_control.devices.mass_flow_controller import MassFlowControllerLimits
    from rig_control.devices.simulated_mfc import SimulatedMassFlowController
    from rig_control.display_units import NATIVE, DisplayUnits

    device = SimulatedMassFlowController("mfc_a", MassFlowControllerLimits(2.0, "SLPM"))
    manager = DeviceManager()
    manager.register(device)
    device.connect()
    model = OperationViewModel(
        manager, PollingService(manager), ExperimentRecorder(),
        RigControlService(manager), profile_id="test", display_units=DisplayUnits(NATIVE, NATIVE),
    )

    assert model.apply_channel_value("mfc_a", "setpoint", 1.5).succeeded

    assert device.flow_setpoint == 1.5
    row = {r.channel: r for r in model.channel_rows()}["setpoint"]
    assert (row.unit, row.value, row.maximum) == ("SLPM", 1.5, 2.0)


def _calibrated_pump_model(tmp_path, points):
    manager = DeviceManager()
    manager.register(_StubPump("pump1", maximum_speed_rpm=150.0))
    recorder = ExperimentRecorder(writer_factory=lambda _root: InMemoryExperimentWriter())
    polling = PollingService(manager, interval_seconds=60, batch_handler=recorder.record_batch)
    calibration_service = PumpCalibrationService(directory=tmp_path)
    if points:
        calibration_service.accept(
            calibration_service.fit_candidate("pump1", "2026-10-27", "operator", points)
        )
    model = OperationViewModel(
        manager, polling, recorder, RigControlService(manager),
        profile_id="simulation", pump_calibration_service=calibration_service,
    )
    return model, manager.get("pump1")


def test_pump_flow_setpoint_is_converted_to_rpm_with_the_active_calibration(tmp_path) -> None:
    # flow = 2 * rpm + 4
    model, pump = _calibrated_pump_model(
        tmp_path, [CalibrationPoint(10.0, 24.0), CalibrationPoint(50.0, 104.0)]
    )

    row = {row.channel: row for row in model.channel_rows()}["flow_setpoint"]
    assert row.unit == "mL/min"
    assert row.writable is True
    assert row.maximum == pytest.approx(304.0)

    result = model.apply_channel_value("pump1", "flow_setpoint", 64.0)

    assert result.succeeded is True
    assert pump.speed_setpoint_rpm == pytest.approx(30.0)
    assert "30 rpm" in result.summary
    row = {row.channel: row for row in model.channel_rows()}["flow_setpoint"]
    assert row.value == pytest.approx(64.0)


def test_pump_flow_outside_calibrated_speeds_is_flagged_as_extrapolated(tmp_path) -> None:
    model, pump = _calibrated_pump_model(
        tmp_path, [CalibrationPoint(10.0, 24.0), CalibrationPoint(50.0, 104.0)]
    )

    result = model.apply_channel_value("pump1", "flow_setpoint", 204.0)

    assert result.succeeded is True
    assert pump.speed_setpoint_rpm == pytest.approx(100.0)
    assert "extrapolated" in result.summary


def test_pump_flow_below_the_calibration_line_is_refused(tmp_path) -> None:
    model, pump = _calibrated_pump_model(
        tmp_path, [CalibrationPoint(10.0, 24.0), CalibrationPoint(50.0, 104.0)]
    )

    result = model.apply_channel_value("pump1", "flow_setpoint", 2.0)

    assert result.succeeded is False
    assert pump.speed_setpoint_rpm != pytest.approx(-1.0)


def test_uncalibrated_pump_has_no_flow_setpoint(tmp_path) -> None:
    model, _ = _calibrated_pump_model(tmp_path, [])

    assert "flow_setpoint" not in {row.channel for row in model.channel_rows()}
    assert model.apply_channel_value("pump1", "flow_setpoint", 10.0).succeeded is False


def test_connecting_devices_starts_monitoring_automatically() -> None:
    model, _, _, _ = make_model()
    assert model.is_monitoring is False

    results = model.connect_all()

    assert all(result.succeeded for result in results)
    assert model.is_monitoring is True
    model.stop_monitoring()


def test_connecting_with_nothing_connected_does_not_start_monitoring() -> None:
    manager = DeviceManager()
    recorder = ExperimentRecorder(writer_factory=lambda _root: InMemoryExperimentWriter())
    polling = PollingService(manager, interval_seconds=60, batch_handler=recorder.record_batch)
    model = OperationViewModel(
        manager, polling, recorder, RigControlService(manager), profile_id="simulation",
    )

    model.connect_all()

    assert model.is_monitoring is False


def test_graph_history_is_in_the_display_units_like_the_table() -> None:
    from rig_control.display_units import DisplayUnits

    model, _, polling, _ = make_model()
    model._display_units = DisplayUnits(flow="SCCM", current="mA")
    for second, (channel, value, unit) in enumerate([("mass_flow", 0.2, "SLPM"), ("current", 0.25, "A")]):
        polling.results.put(PollingBatch(
            started_at=FIXED_TIME, finished_at=FIXED_TIME,
            measurements=(MeasurementRecord(
                device_id="dev", channel=channel,
                measurement=Measurement(value, unit, timestamp=FIXED_TIME + timedelta(seconds=second),
                                        quality=Quality.GOOD)),),
            failures=(), events=(),
        ))
        model.collect_polling_results()

    flow = model.display_history_for_period("dev", "mass_flow", None)
    current = model.display_history_for_period("dev", "current", None)
    assert [(r.value, r.unit) for r in flow] == [(200.0, "SCCM")]
    assert [(r.value, r.unit) for r in current] == [(250.0, "mA")]
    # The stored history keeps the instrument's own units.
    assert model.measurement_history("dev", "mass_flow")[0].unit == "SLPM"
    assert model.display_unit("temperature", "degC") == "degC"


def test_graph_data_is_saved_in_the_display_units_whether_or_not_recording(tmp_path) -> None:
    import csv
    from rig_control.display_units import DisplayUnits

    model, _, polling, _ = make_model()
    model._display_units = DisplayUnits(current="mA")
    for second in range(3):
        polling.results.put(PollingBatch(
            started_at=FIXED_TIME, finished_at=FIXED_TIME,
            measurements=(MeasurementRecord(
                device_id="dev", channel="current",
                measurement=Measurement(0.25 + second, "A", timestamp=FIXED_TIME + timedelta(seconds=second),
                                        quality=Quality.GOOD)),),
            failures=(), events=(),
        ))
        model.collect_polling_results()
    assert not model.is_recording

    result = model.save_graph_data(model.graph_data_snapshot(None), tmp_path, "Whole run")
    assert result.succeeded, result.summary
    folder = next(tmp_path.iterdir())
    assert folder.name.startswith("Graph data ") and folder.name.endswith("(Whole run)")
    with open(folder / "all channels.csv", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert [(r["device"], r["channel"], r["unit"], float(r["value"]), r["resolution"]) for r in rows] == [
        ("dev", "current", "mA", 250.0, "full"), ("dev", "current", "mA", 1250.0, "full"),
        ("dev", "current", "mA", 2250.0, "full")]
    assert (folder / "dev current.csv").read_text(encoding="utf-8") == (folder / "all channels.csv").read_text(encoding="utf-8")
    assert rows[0]["time_utc"] == FIXED_TIME.astimezone(UTC).isoformat()


def test_saving_graph_data_with_nothing_monitored_says_so(tmp_path) -> None:
    model, *_ = make_model()
    result = model.save_graph_data(model.graph_data_snapshot(600), tmp_path, "Last 10 minutes")
    assert not result.succeeded and "no graph data yet" in result.summary


def test_recorded_channel_choices_are_saved_per_profile(tmp_path) -> None:
    import tkinter as tk

    from rig_control.data.recording_policy import ALWAYS, OFF, load_policy
    from rig_control.ui.operation.recorded_channels_dialog import RecordedChannelsDialog

    model, _, polling, _ = make_model()
    model.recording_policy_path = tmp_path / "recording.json"
    polling.results.put(measurement_batch(27.5))
    model.collect_polling_results()
    (choice,) = model.recording_choices()
    assert (choice.mode, choice.default) == (ALWAYS, ALWAYS)

    root = tk.Tk()
    root.withdraw()
    saved = []
    try:
        dialog = RecordedChannelsDialog(root, choices=(choice,), recording=True, on_save=saved.append)
        dialog._modes[choice.key].set("Off")
        dialog._save()
        assert not dialog.window.winfo_exists()
    finally:
        root.destroy()
    assert saved == [{choice.key: OFF}]
    result = model.save_recording_modes(saved[0])
    assert result.succeeded
    assert load_policy(model.recording_policy_path).mode(*choice.key) == OFF
    assert model.recording_choices()[0].mode == OFF
    model.shutdown()


def test_gc_snapshot_drops_missing_results_and_does_not_repeat_history():
    from queue import Queue
    manager = DeviceManager()
    service = SimpleNamespace(results=Queue())
    model = OperationViewModel(manager, service, ExperimentRecorder(), RigControlService(manager),
                               profile_id="test")
    for number in (1, 1, 2, 2):
        stamp = datetime(2026, 12, 15, 12, number, tzinfo=UTC)
        values = {"run_number": number, "co_detected": int(number == 1),
                  "co_amount": 800 if number == 1 else 0}
        if number == 1:
            values.update(co_rt=15, co_fe=8.41)
        records = tuple(MeasurementRecord("gc", name, Measurement(value, "", stamp))
                        for name, value in values.items())
        service.results.put(PollingBatch(stamp, stamp, records, (), ()))
        model.collect_polling_results()
    latest = {item.channel: item.value for item in model.measurement_rows()}
    assert latest == {"run_number": 2, "co_detected": 0, "co_amount": 0}
    assert [item.value for item in model.measurement_history("gc", "co_amount")] == [800, 0]
    assert len(model.measurement_history("gc", "co_fe")) == 1

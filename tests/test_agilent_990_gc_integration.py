"""The GC inside the app: Device Setup, the Settings page, the status text, a whole session."""

import json
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from rig_control.application_session import ApplicationSession
from rig_control.devices.agilent_990_gc.configuration import GcSettings, PeakSlot, load_settings
from rig_control.devices.agilent_990_gc.driver import CONNECTED, GcStatus
from rig_control.devices.agilent_990_gc.modbus import InputRegisterSource
from rig_control.devices.agilent_990_gc.register_map import load_register_map
from rig_control.devices.agilent_990_gc.simulator import NOMINAL_PEAKS, GcSimulator
from rig_control.devices.agilent_990_gc.tracker import RunTracker
from rig_control.devices.agilent_990_gc.snapshot import GcSnapshot
from rig_control.diagnostics.agilent_990_gc import read_gc
from rig_control.instrument_settings.gc import GcSettingsService
from rig_control.devices.manager import DeviceManager
from rig_control.rig_profile import DeviceBackend, DeviceCapability, DeviceRole, RigProfile
from rig_control.rig_profile_loading import load_rig_profile
from rig_control.ui.device_setup.model import DeviceSetupViewModel
from rig_control.ui.device_setup.types import AddGcRequest
from rig_control.ui.instrument_settings.gc_panel import format_code_names, parse_code_names
from rig_control.ui.operation.gc_window import gc_status_lines, peak_rows

WMOD = Path(__file__).parent / "captures" / "agilent_990_gc" / "GC_Modbus_v1.wmod"
MAP = load_register_map(WMOD)


class OneShotSource(InputRegisterSource):
    def __init__(self) -> None:
        simulator = GcSimulator(MAP)
        simulator.post_run_number(96, datetime(2026, 12, 15, 9, 0))
        simulator.post_results(NOMINAL_PEAKS)
        self._registers, self._open = simulator.registers(), False

    @property
    def is_open(self) -> bool:
        return self._open

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def read_input_registers(self, address: int, count: int) -> list[int]:
        return self._registers[address:address + count]


def test_device_setup_adds_a_checked_gc(tmp_path) -> None:
    base = replace(load_rig_profile("rig-profile.example.toml"), connections=(), device_roles=())
    seen = []

    def checker(configuration):
        seen.append(configuration)
        return read_gc(configuration, OneShotSource())

    path = tmp_path / "rig-profile.toml"
    model = DeviceSetupViewModel(base, profile_path=path, gc_checker=checker)
    result = model.add_gc_and_check(AddGcRequest("micro_gc", "Agilent 990", "Outlet", str(WMOD)))
    assert result.succeeded, result.technical_details
    assert "run 96" in result.technical_details and "GC_Modbus_v1" in result.technical_details
    saved = load_rig_profile(path)
    role = saved.get_role("micro_gc")
    assert role.capability is DeviceCapability.GAS_CHROMATOGRAPH and role.system == "Analysis"
    assert role.poll_interval_seconds == 2.0 and role.settings["wmod_path"] == str(WMOD)
    connection = saved.get_connection(role.connection_id)
    assert connection.connection_type == "modbus_tcp"
    assert (connection.parameters["host"], connection.parameters["port"]) == ("192.168.100.100", 502)
    assert seen[0].host == "192.168.100.100"
    second = model.add_gc_and_check(AddGcRequest("gc2", "Second", "", str(WMOD)))
    assert not second.succeeded and "already used" in second.technical_details
    missing = model.add_gc_and_check(AddGcRequest("gc3", "Third", "", "", host="10.0.0.5"))
    assert not missing.succeeded and "wmod" in missing.technical_details


def test_diagnostic_report_lists_every_peak_and_the_raw_block() -> None:
    report = read_gc(replace_config(), OneShotSource()).report()
    assert "ch2 p2: 950000" in report and "ch1 p4: not detected" in report
    assert report.count("ch") >= 10 and "Raw registers: 0000 0060" in report


def replace_config():
    from rig_control.devices.agilent_990_gc.configuration import GcConfiguration
    return GcConfiguration("gc", wmod_path=str(WMOD))


def test_code_names_text_round_trips_and_rejects_mistakes() -> None:
    tables = parse_code_names("# note\ncalibration_status 2 = out of date\n\ncalibration_level 9 = level 9 (?)\n")
    assert tables == {"calibration_status": {2: "out of date"}, "calibration_level": {9: "level 9 (?)"}}
    assert parse_code_names(format_code_names(tables)) == tables
    for bad, message in (("calibration_status = x", "table code = name"),
                         ("colour 2 = red", "unknown table"), ("sample_type two = x", "whole number")):
        with pytest.raises(ValueError, match=message):
            parse_code_names(bad)


def test_settings_service_saves_and_applies_to_the_connected_gc(tmp_path) -> None:
    settings_path = tmp_path / "gc.toml"
    profile = RigProfile("t", "T", (DeviceRole(
        "gc", "Micro GC", DeviceCapability.GAS_CHROMATOGRAPH, "agilent_990_gc", backend=DeviceBackend.SIMULATED,
        settings={"wmod_path": str(WMOD), "settings_path": str(settings_path)}),))
    from rig_control.devices.agilent_990_gc.build import create_gc
    manager = DeviceManager()
    gc = create_gc(profile, "gc")
    manager.register(gc)
    gc.connect()
    service = GcSettingsService(manager, profile)
    view = service.read("gc")
    assert view.settings.slot(1, 1).label == "H2" and view.settings_path == settings_path
    slots = tuple(replace(slot, amount_unit="ppm") for slot in view.settings.slots)
    result = service.save("gc", GcSettings(slots=slots, transit_delay_s=45))
    assert result.succeeded and "Applied" in result.summary
    assert gc.settings.transit_delay_s == 45 and gc.settings.slot(2, 2).amount_unit == "ppm"
    assert load_settings(settings_path).transit_delay_s == 45
    gc.disconnect()


def test_status_text_shows_state_progress_results_and_alarms() -> None:
    tracker = RunTracker(GcSettings(slots=(PeakSlot(1, 1, "H2", rt_min_s=46, rt_max_s=52),)), gc_timezone=UTC)
    simulator = GcSimulator(MAP)
    simulator.post_run_number(96, datetime(2026, 12, 15, 9, 0))
    peaks = dict(NOMINAL_PEAKS)
    peaks[(1, 1)] = (1500.0, 87.2, 1.0, 1.0)
    simulator.post_results(peaks)
    now = datetime(2026, 12, 15, 9, 5, tzinfo=UTC)
    tracker.feed(GcSnapshot.decode(MAP, simulator.registers(), now))
    simulator.set(2211, 1)
    simulator.set(161, 30)
    record = tracker.baseline
    status = GcStatus(connection=CONNECTED, last_read_at=now, live=GcSnapshot.decode(
        MAP, simulator.registers(), now).live_fields(), instrument_state_name="ready",
        sequence_state_name="automation", method_run_time_s=60, latest_confirmed=record.to_dict(),
        last_confirmed_at=now - timedelta(seconds=75), source="test")
    lines = gc_status_lines(status, now + timedelta(seconds=3))
    assert lines["progress"] == "Running: 30 s of 60 s"
    assert lines["run"].startswith("Run 96 (analysis)") and "confirmed 78 s ago" in lines["run"]
    assert "column 80.0 / 60.0 °C, 200.0 / 200.0 kPa" in lines["conditions"]  # Pa shown as kPa
    assert lines["alarms"] == "Alarms: overall alarm"
    rows = peak_rows(status)
    assert rows[0][0] == "H2" and rows[0][-1] == "OUTSIDE"


@pytest.mark.parametrize("stop_during_injection", [False, True, "recipe"])
def test_a_whole_session_records_gc_runs_into_the_run_folder(tmp_path, stop_during_injection) -> None:
    profile = RigProfile("gc_rig", "GC rig", (DeviceRole(
        "gc", "Micro GC", DeviceCapability.GAS_CHROMATOGRAPH, "agilent_990_gc", backend=DeviceBackend.SIMULATED,
        # 3 polls x 0.5 s outlasts the simulator's 1 s gap between run number and results,
        # as 3 x 2 s does on the GC.
        poll_interval_seconds=0.5,
        settings={"wmod_path": str(WMOD), "settings_path": str(tmp_path / "gc.toml"),
                  "archive_directory": str(tmp_path / "archive"),
                  "simulated_run_time_s": 1.5, "simulated_cycle_s": 4.0}),))
    from rig_control.app_settings_loading import load_app_settings
    settings = load_app_settings("app-settings.default.toml")
    settings = replace(settings, values={**settings.values, "technical_log_path": str(tmp_path / "log.txt"),
                                         "publish_interval_seconds": 0.2})
    session = ApplicationSession(profile, settings)
    try:
        session.device_manager.connect("gc")
        from rig_control.data.experiment import ExperimentMetadata
        metadata = ExperimentMetadata(experiment_id="TS-GC-TEST", operator="TS", started_at=datetime.now(UTC))
        if stop_during_injection == "recipe":
            from rig_control.recipes import EndState, Recipe, WaitStep
            from rig_control.recipes.execution import RecipeRunState
            session.polling_service.start()
            session.recipe_runner.start(Recipe("GC", steps=(WaitStep(1),), end_state=EndState(keep_recording=False)),
                                        recording_root=tmp_path, metadata=metadata)
            result = session.recipe_runner.join(20)
            assert result is not None and result.state is RecipeRunState.COMPLETED
            run = session.experiment_recorder.experiment_directory
        else:
            session.experiment_recorder.start(metadata=metadata, root_directory=tmp_path)
            session.polling_service.start()
            run = session.experiment_recorder.experiment_directory
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                path = run / "gc" / "gc-runs.jsonl"
                if stop_during_injection and session.gas_chromatographs()[0].status_snapshot().live.get("running_time_s"):
                    break
                if path.exists() and '"confirmed"' in path.read_text(encoding="utf-8"):
                    break
                time.sleep(0.2)
            if not stop_during_injection:
                session.polling_service.stop()
            else:
                assert not path.exists()
            session.experiment_recorder.stop()
    finally:
        session.close()
    lines = [json.loads(line) for line in (run / "gc" / "gc-runs.jsonl").read_text(encoding="utf-8").splitlines()]
    confirmed = [line for line in lines if line["status"] == "confirmed"]
    assert confirmed and all(peak["detected"] for peak in confirmed[0]["peaks"] if peak["label"] == "H2")
    metadata = json.loads((run / "metadata.json").read_text(encoding="utf-8"))
    summary = json.loads(metadata["extra"]["gas_chromatographs_json"])
    assert summary["gc"]["map_name"] == "GC_Modbus_v1"
    assert list((tmp_path / "archive" / "gc").glob("gc-runs_*.jsonl"))
    journal = (run / "measurements.journal.jsonl")
    journal_text = journal.read_text(encoding="utf-8") if journal.exists() else ""
    if not journal_text:
        import gzip
        journal_text = gzip.open(next(run.glob("measurements.journal.jsonl*")), "rt", encoding="utf-8").read()
    assert '"channel":"h2_amount"' in journal_text

    from openpyxl import load_workbook
    document = json.loads((run / "gc" / "TS-GC-TEST.gcsummary").read_text(encoding="utf-8"))
    assert len(document["injections"]) == 1
    assert '"channel":"h2o_amount"' not in journal_text
    workbook = load_workbook(run / "TS-GC-TEST.xlsx", read_only=True)
    try:
        header, *data = list(workbook["GC"].values)
        peaks = {row[2]: dict(zip(header, row)) for row in data}
        assert peaks["H2"]["height"] > 0
        assert peaks["H2O"]["height"] > 0 and peaks["H2O"]["concentration"] is None
        assert peaks["CO2"]["concentration"] < 1_000_000
        assert peaks["H2"]["injection_time_pc"].tzinfo is None
    finally:
        workbook.close()

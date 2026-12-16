from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from rig_control.devices.agilent_990_gc import codes
from rig_control.devices.agilent_990_gc.configuration import GcSettings
from rig_control.devices.agilent_990_gc.register_map import load_register_map
from rig_control.devices.agilent_990_gc.simulator import NOMINAL_PEAKS, GcSimulator
from rig_control.devices.agilent_990_gc.snapshot import GcSnapshot
from rig_control.devices.agilent_990_gc.tracker import (
    CONFIRMED, PENDING, PRESENT_AT_STARTUP, TRANSIENT, UNCONFIRMED, RunTracker,
)
from rig_control.models import EventSeverity

MAP = load_register_map(Path(__file__).parent / "captures" / "agilent_990_gc" / "GC_Modbus_v1.wmod")
START = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
GOOD_PEAKS = dict(NOMINAL_PEAKS)


class Rig:
    """A simulated GC polled every 2 s into a tracker on a fake clock."""

    def __init__(self, settings: GcSettings | None = None) -> None:
        self.gc = GcSimulator(MAP)
        self.tracker = RunTracker(settings or GcSettings(), gc_timezone=UTC)
        self.now = START
        self.records, self.events, self.health = [], [], []

    def poll(self, times: int = 1):
        update = None
        for _ in range(times):
            snapshot = GcSnapshot.decode(MAP, self.gc.registers(), self.now)
            update = self.tracker.feed(snapshot)
            self.records += update.records
            self.events += update.events
            self.health += update.health
            self.now += timedelta(seconds=2)
        return update

    def end_run(self, run_number: int, injection: datetime, peaks=None, *, staged: bool = True, **kwargs):
        self.gc.post_run_number(run_number, injection.replace(tzinfo=None))
        if staged:
            self.poll()  # The GC posts the run number about a second before the results
        self.gc.post_results(peaks or GOOD_PEAKS, **kwargs)

    def kinds(self):
        return [event.kind for event in self.events]

    def statuses(self):
        latest = {}
        for record in self.records:
            latest[record.record_id] = record.status
        return list(latest.values())


def started_rig(**settings) -> Rig:
    rig = Rig(GcSettings(**settings) if settings else None)
    rig.end_run(95, START - timedelta(minutes=5), staged=False)
    rig.poll()
    return rig


def test_first_poll_is_a_baseline_not_a_new_run() -> None:
    rig = started_rig()
    assert rig.statuses() == [PRESENT_AT_STARTUP]
    assert rig.records[0].run_number == 95
    assert rig.kinds() == ["startup_baseline"]
    assert rig.health[0]["reason"] == "startup"
    rig.poll(10)
    assert rig.statuses() == [PRESENT_AT_STARTUP]  # Nothing changed, nothing saved


def test_staged_run_end_leaves_one_transient_and_one_confirmed_record() -> None:
    rig = started_rig()
    new_results = {key: (amount * 1.1, rt, area, height) for key, (amount, rt, area, height) in GOOD_PEAKS.items()}
    rig.end_run(96, START, new_results)
    rig.poll(4)
    assert rig.statuses() == [PRESENT_AT_STARTUP, TRANSIENT, CONFIRMED]
    assert rig.tracker.latest_confirmed.to_dict()["peaks"][0]["amount"] == pytest.approx(1650.0)
    confirmed = rig.tracker.latest_confirmed
    assert confirmed.run_number == 96
    assert "run_confirmed" in rig.kinds() and "runs_missed" not in rig.kinds()


def test_confirmation_needs_the_configured_number_of_unchanged_polls() -> None:
    rig = started_rig(confirmation_polls=3)
    rig.end_run(96, START, staged=False)
    rig.poll(3)  # Saving poll + 2 unchanged
    assert rig.statuses()[-1] == PENDING
    rig.poll()
    assert rig.statuses()[-1] == CONFIRMED
    rig.poll(10)
    assert rig.statuses().count(CONFIRMED) == 1


def test_a_change_back_to_the_confirmed_results_is_not_a_second_run() -> None:
    rig = started_rig()
    rig.end_run(96, START, staged=False)
    rig.poll(4)
    rig.gc.set(codes.UNKNOWN_PEAKS, 9)  # A glitch...
    rig.poll()
    rig.gc.set(codes.UNKNOWN_PEAKS, 0)  # ...that goes away
    rig.poll(6)
    assert rig.statuses() == [PRESENT_AT_STARTUP, CONFIRMED, TRANSIENT]


def test_undetected_peaks_are_none_and_flagged_not_zero() -> None:
    rig = started_rig()
    peaks = dict(GOOD_PEAKS)
    peaks[(1, 2)] = None  # No CO this run
    rig.end_run(96, START, peaks, staged=False)
    rig.poll(4)
    rows = {row["label"]: row for row in rig.tracker.latest_confirmed.to_dict()["peaks"]}
    assert rows["CO"]["detected"] is False
    assert rows["CO"]["amount"] is None and rows["CO"]["rt_s"] is None
    assert rows["H2"]["detected"] is True and rows["H2"]["amount"] == pytest.approx(1500.0)
    assert rows["Ch1 spare 4"]["detected"] is False


def test_retention_time_outside_its_window_is_flagged_never_relabelled() -> None:
    rig = started_rig()
    peaks = dict(GOOD_PEAKS)
    peaks[(1, 1)] = (1500.0, 87.2, 2.1e5, 9.0e4)  # Today's channel 1 mislabel
    rig.end_run(96, START, peaks, staged=False)
    rig.poll(4)
    warnings = [e for e in rig.events if e.kind == "rt_out_of_window"]
    assert len(warnings) == 1
    assert warnings[0].message == "Ch1 peak 1 'H2' at 87.2 s, expected 46-52 s: peak table/method changed?"
    row = rig.tracker.latest_confirmed.to_dict()["peaks"][0]
    assert (row["label"], row["rt_in_window"]) == ("H2", False)
    rig2 = started_rig()
    rig2.end_run(96, START, staged=False)
    rig2.poll(4)
    assert rig2.tracker.latest_confirmed.to_dict()["peaks"][0]["rt_in_window"] is True
    assert "rt_out_of_window" not in rig2.kinds()


def test_run_number_jump_and_reset_are_events() -> None:
    rig = started_rig()
    rig.end_run(98, START, staged=False)
    rig.poll(4)
    assert [e.message for e in rig.events if e.kind == "runs_missed"] == [
        "GC run number jumped from 95 to 98: 2 run(s) missed (not recorded here)."]
    rig.end_run(1, START + timedelta(minutes=2), staged=False)
    rig.poll(4)
    assert "counter_reset" in rig.kinds()


def test_calibration_runs_and_status_changes_are_events() -> None:
    rig = started_rig()
    rig.gc.set(codes.CALIBRATION_LEVEL, 9)  # Seen on the GC, unexplained
    rig.end_run(96, START, staged=False, sample_type=1)
    rig.poll(4)
    assert "calibration_run" in rig.kinds()
    changed = [e.message for e in rig.events if e.kind == "calibration_changed"]
    assert changed == ["GC calibration level changed from none to code 9 (raw 0 -> 9)."]
    record = rig.tracker.latest_confirmed.to_dict()
    assert (record["sample_type_name"], record["calibration_level"]) == ("calibration", 9)


def test_alarms_raise_and_clear_once() -> None:
    rig = started_rig()
    rig.gc.set(codes.OVERALL_ALARM, 1)
    rig.gc.set(codes.ERROR_NUMBER, 42)
    rig.gc.set(codes.INSTRUMENT_STATE, 5)
    rig.poll(3)
    alarms = [e for e in rig.events if e.kind == "alarm"]
    assert sorted(e.message for e in alarms) == [
        "GC instrument state: critical/fatal error.", "GC overall alarm set.", "GC reports error number 42."]
    assert all(e.severity in (EventSeverity.WARNING, EventSeverity.ERROR) for e in alarms)
    rig.gc.set(codes.OVERALL_ALARM, 0)
    rig.poll(2)
    assert [e.message for e in rig.events if e.kind == "alarm_cleared"] == ["GC overall alarm set cleared."]
    assert [h["reason"] for h in rig.health].count("alarm_change") == 2


def test_stale_warning_when_automation_runs_without_new_results() -> None:
    rig = started_rig(stale_after_s=150)
    rig.gc.set(codes.SEQUENCE_STATE, codes.AUTOMATION)
    rig.poll(70)  # 140 s
    assert "stale_results" not in rig.kinds()
    rig.poll(10)
    assert rig.kinds().count("stale_results") == 1
    rig.end_run(96, rig.now.replace(tzinfo=None), staged=False)
    rig.poll(80)
    assert rig.kinds().count("stale_results") == 2  # Re-armed by the new run


def test_clock_offset_comes_from_the_running_time() -> None:
    rig = started_rig(transit_delay_s=12)
    gc_clock_ahead = timedelta(seconds=37)
    injection_pc = rig.now
    for running in range(0, 60, 2):
        rig.gc.set(codes.RUNNING_TIME, running)
        rig.gc.set(codes.INSTRUMENT_STATE, codes.RUNNING_STATE)
        rig.poll()
    rig.end_run(96, injection_pc + gc_clock_ahead, staged=False)
    rig.poll(4)
    record = rig.tracker.latest_confirmed
    assert record.clock_offset_source == "running_time"
    assert record.gc_pc_clock_offset_s == pytest.approx(37, abs=0.01)
    assert record.injection_time_pc == injection_pc
    assert record.sample_time_pc == injection_pc - timedelta(seconds=12)
    data = record.to_dict()
    assert data["injection_time_gc"] == (injection_pc + gc_clock_ahead).replace(tzinfo=None).isoformat()


def test_finish_marks_a_pending_record_unconfirmed() -> None:
    rig = started_rig()
    rig.end_run(96, START, staged=False)
    rig.poll()
    update = rig.tracker.finish(rig.now)
    assert [r.status for r in update.records] == [UNCONFIRMED]


def test_record_dict_keeps_raw_registers_and_map_identity() -> None:
    rig = started_rig()
    data = rig.records[0].to_dict()
    assert data["map_name"] == "GC_Modbus_v1" and data["map_sha256"] == MAP.sha256
    assert len(data["raw_registers_hex"].split()) == 118
    assert data["conditions"]["ch1_column_pressure_pa"] == pytest.approx(199998.0)
    assert data["settings_version"] == "defaults"

import csv
import gzip
import json
from datetime import UTC, datetime, timedelta

import pytest

from rig_control.data import journal_files
from rig_control.data.directory_writer import DirectoryExperimentWriter
from rig_control.data.experiment import ExperimentMetadata
from rig_control.data.export import export_excel
from rig_control.data.journal_files import (
    COMPRESSED_MEASUREMENTS,
    EXPORT_CACHE,
    MEASUREMENTS,
    compress_measurement_journal,
    measurement_journal,
    read_measurement_journal_text,
)
from rig_control.data.records import MeasurementRecord
from rig_control.data.recording_policy import (
    ALWAYS,
    METADATA_KEY,
    OFF,
    ON_CHANGE,
    ChannelFilter,
    RecordingPolicy,
    default_mode,
    load_policy,
    save_policy,
)
from rig_control.data.recovery import read_json_lines
from rig_control.experiment_recording import ExperimentRecorder
from rig_control.models import Measurement, Quality
from rig_control.polling import PollingBatch

START = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def record(channel, value, seconds, device="psu", unit="V", quality=Quality.GOOD):
    return MeasurementRecord(device, channel, Measurement(
        value, unit, START + timedelta(seconds=seconds), quality))


def batch(*records):
    return PollingBatch(START, START, tuple(records), (), ())


def test_setpoints_limits_and_states_default_to_on_change():
    for channel in ("voltage_setpoint", "current_limit", "setpoint", "output_enabled",
                    "pressure_setpoint_absolute", "running", "valve_hold"):
        assert default_mode(channel) == ON_CHANGE, channel
    for channel in ("voltage", "current", "mass_flow", "humidity", "valve_drive_percent"):
        assert default_mode(channel) == ALWAYS, channel


def test_choices_override_defaults_and_round_trip(tmp_path):
    policy = RecordingPolicy().with_mode("mfc", "gas_temperature", OFF)
    policy = policy.with_mode("psu", "current_limit", ALWAYS)
    policy = policy.with_mode("psu", "voltage_setpoint", ON_CHANGE)  # Its default: not stored.
    assert policy.overrides == {"mfc": {"gas_temperature": OFF}, "psu": {"current_limit": ALWAYS}}
    path = tmp_path / "policy.json"
    save_policy(path, policy)
    assert load_policy(path) == policy
    assert load_policy(tmp_path / "missing.json") == RecordingPolicy()
    (tmp_path / "bad.json").write_text("not json", encoding="utf-8")
    assert load_policy(tmp_path / "bad.json") == RecordingPolicy()


def test_on_change_keeps_changes_quality_changes_and_a_reminder():
    keep = ChannelFilter(RecordingPolicy(heartbeat_seconds=60)).keep
    kept = [
        [r.measurement.timestamp.second for r in
         keep((record("voltage_setpoint", value, seconds, quality=quality),))]
        for value, seconds, quality in (
            (6.0, 0, Quality.GOOD),    # first: kept
            (6.0, 1, Quality.GOOD),    # same: skipped
            (6.0, 2, Quality.STALE),   # quality changed: kept, after the reading before it
            (6.0, 3, Quality.STALE),   # skipped
            (7.0, 4, Quality.STALE),   # value changed: kept, after the reading before it
            (7.0, 63, Quality.STALE),  # within a minute of the last kept: skipped
            (7.0, 64, Quality.STALE),  # a minute on: reminder kept on its own
            (8.0, 65, Quality.STALE),  # changed straight after a kept reading
        )
    ]
    assert kept == [[0], [], [1, 2], [], [3, 4], [], [4], [5]]


def test_off_channels_are_dropped_and_always_channels_kept():
    policy = RecordingPolicy().with_mode("psu", "voltage", OFF)
    keep = ChannelFilter(policy).keep
    assert keep((record("voltage", 1.0, 0), record("current", 2.0, 0, unit="A"))) == (
        record("current", 2.0, 0, unit="A"),)
    assert len(keep((record("current", 2.0, 1, unit="A"),) * 3)) == 3


def test_recorder_filters_and_stores_the_policy_it_used(tmp_path):
    policy = RecordingPolicy().with_mode("psu", "voltage", OFF)
    recorder = ExperimentRecorder(policy_provider=lambda: policy)
    recorder.start(metadata=ExperimentMetadata("RUN", "Op", START), root_directory=tmp_path)
    for second in range(5):
        recorder.record_batch(batch(
            record("voltage", 1.0 + second, second),
            record("current", 0.5, second, unit="A"),
            record("voltage_setpoint", 6.0, second),
        ))
    directory = recorder.experiment_directory
    recorder.stop()

    metadata = json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
    assert RecordingPolicy.from_metadata(metadata) == policy
    assert METADATA_KEY in metadata["extra"]
    lines = [json.loads(line) for line in read_measurement_journal_text(directory).splitlines()]
    assert [line["channel"] for line in lines].count("voltage") == 0
    assert [line["channel"] for line in lines].count("current") == 5
    assert [line["channel"] for line in lines].count("voltage_setpoint") == 1

    # The export fills the on-change setpoint into every row, the others as read.
    with (directory / "RUN.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    setpoint = next(header for header in rows[0] if header.startswith("psu.voltage_setpoint"))
    assert [row[setpoint] for row in rows] == ["6.0"] * 5


def test_stop_compresses_the_journal_and_removes_the_cache(tmp_path):
    writer = DirectoryExperimentWriter(tmp_path, export_bin_seconds=2.0)
    writer.open_experiment(ExperimentMetadata("RUN", "Op", START))
    writer.write_measurements(record("voltage", float(second), second) for second in range(10))
    directory = writer.experiment_directory
    plain_text = (directory / MEASUREMENTS).read_text(encoding="utf-8")
    writer.close_experiment()

    assert not (directory / MEASUREMENTS).exists()
    assert not (directory / EXPORT_CACHE).exists()
    assert measurement_journal(directory) == directory / COMPRESSED_MEASUREMENTS
    with gzip.open(directory / COMPRESSED_MEASUREMENTS, "rt", encoding="utf-8") as stream:
        assert stream.read() == plain_text
    state = json.loads((directory / "recording-state.json").read_text(encoding="utf-8"))
    assert state["state"] == "complete"
    assert state["export_bin_seconds"] == 2.0
    assert "tidy_error" not in state
    assert read_json_lines(directory / COMPRESSED_MEASUREMENTS).records[0]["channel"] == "voltage"

    # A later export of the finished run reads the compressed journal, keeps
    # its interval, and leaves no cache behind.
    csv_before = (directory / "RUN.csv").read_text(encoding="utf-8-sig")
    (directory / "RUN.csv").unlink()
    export_excel(directory)
    assert (directory / "RUN.csv").read_text(encoding="utf-8-sig") == csv_before
    assert not (directory / EXPORT_CACHE).exists()


def test_a_copy_that_does_not_read_back_keeps_the_plain_journal(tmp_path, monkeypatch):
    (tmp_path / MEASUREMENTS).write_text('{"a": 1}\n', encoding="utf-8")
    monkeypatch.setattr(journal_files, "_digest", lambda _stream: ("wrong", 0))
    with pytest.raises(OSError, match="did not read back"):
        compress_measurement_journal(tmp_path)
    assert (tmp_path / MEASUREMENTS).read_text(encoding="utf-8") == '{"a": 1}\n'
    assert not (tmp_path / COMPRESSED_MEASUREMENTS).exists()
    assert list(tmp_path.iterdir()) == [tmp_path / MEASUREMENTS]


def test_a_failed_tidy_is_noted_and_the_run_still_completes(tmp_path, monkeypatch):
    def fail(_directory):
        raise OSError("disk full")

    monkeypatch.setattr("rig_control.data.directory_writer.compress_measurement_journal", fail)
    writer = DirectoryExperimentWriter(tmp_path)
    writer.open_experiment(ExperimentMetadata("RUN", "Op", START))
    writer.write_measurements((record("voltage", 1.0, 0),))
    directory = writer.experiment_directory
    writer.close_experiment()
    state = json.loads((directory / "recording-state.json").read_text(encoding="utf-8"))
    assert state["state"] == "complete"
    assert state["tidy_error"] == "OSError: disk full"
    assert (directory / MEASUREMENTS).exists()

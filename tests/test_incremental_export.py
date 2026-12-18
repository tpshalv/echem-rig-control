import csv
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from threading import Event, Thread

from openpyxl import load_workbook
import pytest

from rig_control.data.export import build_wide_rows, export_excel
from rig_control.data.incremental_export import IncrementalCsvExporter


START = datetime(2026, 9, 24, tzinfo=UTC)


def record(second, value, channel="temperature"):
    return dict(device_id="probe", channel=channel, unit="degC", value=value,
                timestamp=(START + timedelta(seconds=second)).isoformat(), quality="good")


def prepare(directory):
    (directory / "metadata.json").write_text('{"experiment_id": "test"}', encoding="utf-8")
    (directory / "measurements.journal.jsonl").touch()
    (directory / "events.journal.jsonl").touch()
    return IncrementalCsvExporter(directory)


def append(directory, records):
    with (directory / "measurements.journal.jsonl").open("a", encoding="utf-8") as stream:
        for item in records:
            stream.write(json.dumps(item) + "\n")


def rows(directory):
    with (directory / f"{directory.name}.csv").open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.reader(stream))


def test_live_csv_appends_without_replacing_old_rows_and_retains_tail(tmp_path, monkeypatch):
    exporter = prepare(tmp_path)
    append(tmp_path, [record(i, 20 + i) for i in range(5)])
    exporter.update()
    before = exporter.path.read_bytes()
    assert len(rows(tmp_path)) == 4  # Header and seconds 0, 1, 2; latest two held.
    append(tmp_path, [record(i, 20 + i) for i in range(5, 10)])

    def no_replacement(*args):
        raise AssertionError("An ordinary live update must append, not replace")

    monkeypatch.setattr(Path, "replace", no_replacement)
    # A new exporter instance also resumes from the persisted byte offset.
    IncrementalCsvExporter(tmp_path).update()
    assert exporter.path.read_bytes().startswith(before)
    assert len(rows(tmp_path)) == 9
    exporter.update(final=True)
    assert len(rows(tmp_path)) == 11
    exporter.update(final=True)
    assert len(rows(tmp_path)) == 11  # No duplicate rows after repeated export.


def test_seldom_needed_columns_come_after_every_main_reading(tmp_path):
    exporter = prepare(tmp_path)
    channels = ("totalized_flow", "mass_flow", "valve_drive_percent", "absolute_pressure")
    append(tmp_path, [dict(record(0, 1.0, channel), device_id=device)
                      for device in ("mfc_a", "bpr_a") for channel in channels])
    exporter.update(final=True)
    header = [name.split(" [")[0] for name in rows(tmp_path)[0]]
    assert header == [
        "timestamp_utc",
        "bpr_a.absolute_pressure", "bpr_a.mass_flow", "mfc_a.absolute_pressure", "mfc_a.mass_flow",
        "bpr_a.totalized_flow", "bpr_a.valve_drive_percent",
        "mfc_a.totalized_flow", "mfc_a.valve_drive_percent",
        "notes", "qc_flags",
    ]
    headers, _ = build_wide_rows([json.loads(line) for line in
                                  (tmp_path / "measurements.journal.jsonl").read_text().splitlines()])
    assert [name.split(" [")[0] for name in headers] == header


def test_a_csv_part_written_in_the_old_column_order_is_rebuilt(tmp_path, monkeypatch):
    import sqlite3
    from rig_control.data import incremental_export

    exporter = prepare(tmp_path)
    append(tmp_path, [record(i, 20 + i) for i in range(5)])
    exporter.update()
    rebuilt = []
    real = incremental_export.replace_atomically
    monkeypatch.setattr(incremental_export, "replace_atomically",
                        lambda *args: (rebuilt.append(args), real(*args)))
    append(tmp_path, [record(i, 20 + i) for i in range(5, 8)])
    exporter.update()
    assert not rebuilt  # Same order: rows are appended.

    connection = sqlite3.connect(exporter.database)
    connection.execute("DELETE FROM state WHERE key='column_order'")  # As an older version left it.
    connection.commit()
    connection.close()
    append(tmp_path, [record(i, 20 + i) for i in range(8, 10)])
    exporter.update()
    assert rebuilt


def test_late_readings_new_channels_and_averages_match_full_export(tmp_path):
    exporter = prepare(tmp_path)
    first = [record(0.1, 20), record(1, 21), record(5, 25)]
    append(tmp_path, first)
    exporter.update()
    later = [record(0.2, 22), record(0.3, 30, "target_setpoint"),
             record(0.4, 35, "target_setpoint"), record(8, 28)]
    append(tmp_path, later)
    exporter.update(final=True)
    headers, expected = build_wide_rows(first + later)
    assert rows(tmp_path) == [headers, *[[str(cell) for cell in row] for row in expected]]


def test_partial_journal_line_is_not_consumed_until_complete(tmp_path):
    exporter = prepare(tmp_path)
    path = tmp_path / "measurements.journal.jsonl"
    encoded = json.dumps(record(0, 21))
    path.write_text(encoded[:20], encoding="utf-8")
    exporter.update(final=True)
    assert rows(tmp_path) == [["timestamp_utc", "notes", "qc_flags"]]
    with path.open("a", encoding="utf-8") as stream:
        stream.write(encoded[20:] + "\n")
    exporter.update(final=True)
    assert rows(tmp_path)[1][1] == "21.0"


def test_retry_after_failed_csv_write_does_not_double_count(tmp_path, monkeypatch):
    exporter = prepare(tmp_path)
    append(tmp_path, [record(0, 20)])
    exporter.update(final=True)
    append(tmp_path, [record(0.1, 22)])
    replace = Path.replace

    def locked(*args):
        raise PermissionError("CSV is open elsewhere")

    monkeypatch.setattr(Path, "replace", locked)
    with pytest.raises(PermissionError):
        exporter.update(final=True)
    monkeypatch.setattr(Path, "replace", replace)
    exporter.update(final=True)
    assert rows(tmp_path)[1][1] == "21.0"
    # Recover a partially appended CSV (e.g. process interrupted before commit).
    with exporter.path.open("ab") as stream:
        stream.write(b"partial,row")
    exporter.update(final=True)
    assert len(rows(tmp_path)) == 2
    assert rows(tmp_path)[1][1] == "21.0"


def test_excel_has_no_raw_sheet_splits_data_and_preserves_subsecond_interval(tmp_path, monkeypatch):
    prepare(tmp_path)
    append(tmp_path, [record(i / 2, 20 + i) for i in range(8)])
    IncrementalCsvExporter(tmp_path, 0.5).update(final=True)
    monkeypatch.setattr("rig_control.data.export.EXCEL_ROW_LIMIT", 4)
    path = export_excel(tmp_path)  # Infer saved half-second interval after restart.
    workbook = load_workbook(path, read_only=True)
    try:
        assert workbook.sheetnames == ["Overview", "Data", "Data 2", "Data 3", "Units", "Events", "Notes"]
        data = [row for name in ("Data", "Data 2", "Data 3")
                for row in list(workbook[name].values)[1:]]
        assert len(data) == 8
        assert [row[1] for row in data] == list(range(20, 28))
        assert data[1][0].microsecond == 500_000
        assert workbook["Data"]["A2"].number_format.endswith(".000")
    finally:
        workbook.close()


def test_snapshot_stays_consistent_while_new_readings_are_exported(tmp_path):
    exporter = prepare(tmp_path)
    append(tmp_path, [record(0, 20), record(1, 21)])
    exporter.update(final=True)
    with exporter.snapshot() as (_, snapshot_rows):
        append(tmp_path, [record(2, 22)])
        exporter.update(final=True)
        assert len(list(snapshot_rows)) == 2
    assert len(rows(tmp_path)) == 4


def test_on_demand_excel_does_not_block_recording(tmp_path, monkeypatch):
    from rig_control.data.directory_writer import DirectoryExperimentWriter
    from rig_control.data.experiment import ExperimentMetadata
    from rig_control.data.records import MeasurementRecord
    from rig_control.experiment_recording import ExperimentRecorder
    from rig_control.models import Measurement
    from rig_control.polling import PollingBatch

    recorder = ExperimentRecorder(writer_factory=lambda path: DirectoryExperimentWriter(
        path, live_export_interval_seconds=0))
    recorder.start(metadata=ExperimentMetadata("test", "tester"), root_directory=tmp_path)
    entered, release, recorded = Event(), Event(), Event()
    failures = []
    real_export = __import__("rig_control.data.export", fromlist=["export_excel"]).export_excel

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return real_export(*args, **kwargs)

    monkeypatch.setattr("rig_control.data.directory_writer.export_excel", delayed)

    def exporting():
        try:
            recorder.export_excel()
        except Exception as error:
            failures.append(error)

    thread = Thread(target=exporting)
    thread.start()
    assert entered.wait(5)

    def acquire():
        item = MeasurementRecord("probe", "temperature", Measurement(25, "degC", START))
        recorder.record_batch(PollingBatch(START, START, (item,), (), ()))
        recorded.set()

    acquisition = Thread(target=acquire)
    acquisition.start()
    try:
        assert recorded.wait(2), "Excel export held the acquisition lock"
        assert recorder.is_recording
    finally:
        release.set()
        thread.join(5)
        acquisition.join(5)
    assert not failures
    assert recorder.diagnostic_metrics()["measurement_records_written"] == 1
    recorder.stop()
    assert (recorder.experiment_directory / f"{recorder.experiment_directory.name}.xlsx").exists()


def test_export_rejects_non_experiment_folder_without_creating_cache(tmp_path):
    with pytest.raises(ValueError, match="Choose an experiment folder"):
        export_excel(tmp_path)
    assert not (tmp_path / "export-cache.sqlite3").exists()


def _supply_and_flow(second):
    stamp = (START + timedelta(seconds=second)).isoformat()
    return [
        dict(device_id="supply", channel="current", unit="A", value=0.25, timestamp=stamp, quality="good"),
        dict(device_id="supply", channel="current_density", unit="mA/cm2", value=50.0, timestamp=stamp,
             quality="good"),
        dict(device_id="mfc", channel="mass_flow", unit="SLPM", value=0.2, timestamp=stamp, quality="good"),
        dict(device_id="bpr", channel="absolute_pressure", unit="bara", value=1.0, timestamp=stamp, quality="good"),
        dict(device_id="probe", channel="temperature", unit="degC", value=25.0, timestamp=stamp, quality="good"),
    ]


def test_exports_use_the_units_fixed_when_the_run_started_with_current_and_density(tmp_path):
    exporter = prepare(tmp_path)
    units = {"pressure": "psia", "flow": "SCCM", "current": "mA", "density": "mA/cm²"}
    (tmp_path / "metadata.json").write_text(json.dumps(
        {"experiment_id": "test", "extra": {"export_units": json.dumps(units)}}), encoding="utf-8")
    append(tmp_path, _supply_and_flow(0) + _supply_and_flow(1))
    exporter.update(final=True)
    header, first = rows(tmp_path)[:2]
    cells = dict(zip(header, first))
    assert float(cells["supply.current [mA]"]) == 250.0
    assert float(cells["supply.current_density [mA/cm2]"]) == 50.0
    assert float(cells["mfc.mass_flow [SCCM]"]) == 200.0
    assert float(cells["bpr.absolute_pressure [psia]"]) == pytest.approx(14.503774, rel=1e-6)
    assert float(cells["probe.temperature [degC]"]) == 25.0
    # The raw log keeps the instrument's units.
    assert '"unit": "A"' in (tmp_path / "measurements.journal.jsonl").read_text(encoding="utf-8")

    workbook = load_workbook(export_excel(tmp_path, bin_seconds=1.0, refresh=False), read_only=True)
    try:
        units_sheet = [tuple(row) for row in workbook["Units"].iter_rows(values_only=True)]
        assert ("supply.current [mA]", "mA", "A") in units_sheet
        assert ("mfc.mass_flow [SCCM]", "SCCM", "SLPM") in units_sheet
        data_header = next(workbook["Data"].iter_rows(values_only=True))
        assert "supply.current_density [mA/cm2]" in data_header
    finally:
        workbook.close()


def test_runs_recorded_before_export_units_keep_their_instrument_units(tmp_path):
    exporter = prepare(tmp_path)
    append(tmp_path, _supply_and_flow(0))
    exporter.update(final=True)
    header, first = rows(tmp_path)[:2]
    cells = dict(zip(header, first))
    assert float(cells["supply.current [A]"]) == 0.25 and float(cells["mfc.mass_flow [SLPM]"]) == 0.2


def test_late_injections_rewrite_only_recent_csv_rows(tmp_path, monkeypatch):
    from rig_control.data import incremental_export

    exporter = prepare(tmp_path)
    records = [record(i, i) for i in range(610)] + [record(0, 10, "co_fe")]
    append(tmp_path, records)
    exporter.update()
    before = exporter.path.read_bytes()
    original = IncrementalCsvExporter.rows
    starts = []

    def check_tail(self, *args, **kwargs):
        starts.append(kwargs["after"])
        return original(self, *args, **kwargs)

    monkeypatch.setattr(IncrementalCsvExporter, "rows", check_tail)
    monkeypatch.setattr(incremental_export, "replace_atomically",
                        lambda *_: pytest.fail("Unexpected full rebuild"))
    for index in (492, 505, 525):
        late = [record(index, 20 + index, "co_fe")]
        append(tmp_path, late)
        records.extend(late)
        IncrementalCsvExporter(tmp_path).update()
    exporter.update(final=True)
    assert all(after >= START.timestamp() + 470 for after in starts)
    assert exporter.path.read_bytes().startswith(before[:5000])
    headers, expected = build_wide_rows(records)
    assert rows(tmp_path) == [headers, *[[str(cell) for cell in row] for row in expected]]

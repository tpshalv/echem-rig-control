from collections import defaultdict
from datetime import datetime, timezone
import json
from math import floor
from pathlib import Path
from typing import Any

from rig_control.atomic_replace import replace_atomically
from rig_control.cell_area import AREA_METADATA_KEY
from rig_control.data.run_conditions import (
    FIELDS as RUN_CONDITION_FIELDS, GENERAL_METADATA_KEY as RUN_GENERAL_KEY,
    METADATA_KEY as RUN_CONDITIONS_KEY, PRECONDITION_METADATA_KEY as RUN_PRECONDITIONS_KEY,
    display_value,
)
from rig_control.data.electrolysers import AREA_FIELD, DETAIL_FIELDS, ELECTROLYSER_METADATA_KEY
from rig_control.data.annotations import (
    Annotation,
    RunReview,
    format_annotation_cell,
    format_duration,
    latest_run_review,
    read_annotations,
)
from rig_control.power_supply_telemetry import state_label


LAST_VALUE_CHANNELS = {
    "indicator_state",
    "active_setpoint",
    "target_setpoint",
    "alarm_state",
    "error_status",
    "voltage_setpoint",
    "current_limit",
    "output_enabled",
    "regulation_mode",
}
ANNOTATION_HEADERS = ["notes", "qc_flags"]

#: Channels seldom needed after a run; exports put their columns last, after
#: every device's main readings. The Operation screen lists them under
#: "Details" for the same reason.
DETAIL_CHANNELS = frozenset({
    "volumetric_flow", "gas_temperature", "valve_hold", "totalized_flow", "gas",
    "dew_point", "operating_mode_readback",
})


def is_detail_channel(channel: str) -> bool:
    """True for a seldom-needed channel, including any Alicat valve drive."""
    return channel in DETAIL_CHANNELS or (
        channel.startswith("valve_drive") and channel.endswith("_percent")
    )


def annotation_cells(
    annotations: tuple[Annotation, ...],
    bin_seconds: float,
) -> dict[int, tuple[str, str]]:
    """Place each note in the export bin its time rounds to, like a reading."""
    cells: dict[int, tuple[list[str], list[str]]] = defaultdict(lambda: ([], []))
    for note in annotations:
        bucket = floor(note.timestamp.timestamp() / bin_seconds + 0.5)
        cells[bucket][0 if note.kind == "lab_note" else 1].append(
            format_annotation_cell(note)
        )
    return {
        bucket: (" | ".join(lab_notes), " | ".join(qc_flags))
        for bucket, (lab_notes, qc_flags) in cells.items()
    }


def export_experiment_files(
    experiment_directory: str | Path,
    *,
    bin_seconds: float = 1.0,
) -> tuple[Path, Path]:
    """Finish the incremental CSV and stream a compact Excel workbook."""
    csv_path = export_wide_csv(experiment_directory, bin_seconds=bin_seconds)
    return csv_path, export_excel(experiment_directory, bin_seconds=bin_seconds,
                                  refresh=False)


def export_wide_csv(
    experiment_directory: str | Path,
    *,
    bin_seconds: float = 1.0,
    final: bool = True,
) -> Path:
    from rig_control.data.incremental_export import IncrementalCsvExporter

    return IncrementalCsvExporter(experiment_directory, bin_seconds).update(final=final)


def _recorded_bin_seconds(directory: Path) -> float:
    """The export interval a finished run kept in its recording state."""
    try:
        state = json.loads((directory / "recording-state.json").read_text(encoding="utf-8"))
        value = float(state.get("export_bin_seconds", 1.0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 1.0
    return value if value > 0 else 1.0


def export_excel(
    experiment_directory: str | Path,
    *,
    bin_seconds: float | None = None,
    refresh: bool = True,
) -> Path:
    """Export a snapshot without stopping recording or loading the run into RAM."""
    from rig_control.data.incremental_export import (
        IncrementalCsvExporter, export_file_stem, export_unit, export_units,
    )

    from rig_control.data.journal_files import (
        EXPORT_CACHE, MEASUREMENTS, has_measurement_journal,
    )

    directory = Path(experiment_directory)
    for name in ("metadata.json", "events.journal.jsonl"):
        if not (directory / name).is_file():
            raise ValueError(f"Choose an experiment folder containing {name}")
    if not has_measurement_journal(directory):
        raise ValueError(f"Choose an experiment folder containing {MEASUREMENTS}")
    if bin_seconds is None:
        # A folder selected after restart keeps its recorded export interval.
        import sqlite3

        cache = directory / EXPORT_CACHE
        bin_seconds = _recorded_bin_seconds(directory)
        if cache.exists():
            connection = sqlite3.connect(cache)
            try:
                row = connection.execute(
                    "SELECT value FROM state WHERE key='bin_seconds'"
                ).fetchone()
                if row is not None:
                    bin_seconds = float(json.loads(row[0]))
            finally:
                connection.close()
    exporter = IncrementalCsvExporter(directory, bin_seconds)
    if refresh:
        state_path = directory / "recording-state.json"
        recording = (state_path.exists() and json.loads(
            state_path.read_text(encoding="utf-8")).get("state") == "recording")
        exporter.update(final=not recording)
    metadata = json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
    path = directory / f"{export_file_stem(directory)}.xlsx"
    # Capture an event boundary as well, so an active journal cannot keep an
    # on-demand export running indefinitely.
    events_path = directory / "events.journal.jsonl"
    events_end = events_path.stat().st_size
    annotations = read_annotations(directory)
    with exporter.snapshot() as (signals, rows):
        units = export_units(metadata)
        unit_rows = [(header, export_unit(units, channel, unit), unit)
                     for header, (_device, channel, unit) in zip(exporter.headers(signals, metadata)[1:], signals)]
        _write_xlsx(path, metadata=metadata, unit_rows=unit_rows,
                    wide_headers=exporter.headers(signals, metadata), wide_rows=rows,
                    events=_iter_jsonl(events_path, events_end), bin_seconds=bin_seconds,
                    annotations=annotations, review=latest_run_review(directory))
    if refresh and not recording:
        from rig_control.data.journal_files import (
            is_compressed, measurement_journal, remove_export_cache,
        )

        if is_compressed(measurement_journal(directory)):
            remove_export_cache(directory)  # Finished and tidied: keep it that way.
    return path


def build_wide_rows(
    measurements: list[dict[str, Any]],
    *,
    bin_seconds: float = 1.0,
    channel_labels: dict[str, dict[str, str]] | None = None,
    annotations: tuple[Annotation, ...] = (),
) -> tuple[list[str], list[list[object]]]:
    """Bin long-form observations onto a regular grid without carrying values."""
    if bin_seconds <= 0:
        raise ValueError("Export bin size must be positive")
    signals: dict[tuple[str, str], str] = {}
    buckets: dict[int, dict[tuple[str, str], list[dict[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for record in measurements:
        key = (str(record["device_id"]), str(record["channel"]))
        unit = str(record["unit"])
        previous_unit = signals.setdefault(key, unit)
        if previous_unit != unit:
            raise ValueError(f"Signal {key} changed unit from {previous_unit} to {unit}")
        timestamp = datetime.fromisoformat(str(record["timestamp"]))
        if timestamp.tzinfo is None:
            raise ValueError("Measurement timestamp has no timezone")
        bucket = floor(timestamp.timestamp() / bin_seconds + 0.5)
        buckets[bucket][key].append(record)

    ordered_signals = sorted(signals, key=lambda key: (is_detail_channel(key[1]), key))
    headers = ["timestamp_utc"] + [
        f"{device_id}.{channel}"
        + (f" ({channel_labels[device_id][channel]})"
           if channel_labels and channel in channel_labels.get(device_id, {}) else "")
        + f" [{signals[(device_id, channel)]}]"
        for device_id, channel in ordered_signals
    ] + ANNOTATION_HEADERS
    notes = annotation_cells(annotations, bin_seconds)
    rows: list[list[object]] = []
    for bucket in sorted(set(buckets) | set(notes)):
        timestamp = datetime.fromtimestamp(
            bucket * bin_seconds, tz=timezone.utc
        ).isoformat()
        row: list[object] = [timestamp]
        for signal in ordered_signals:
            records = buckets[bucket].get(signal, [])
            if not records:
                row.append("")
                continue
            if signal[1] in LAST_VALUE_CHANNELS:
                selected = max(records, key=lambda item: str(item["timestamp"]))
                row.append(state_label(float(selected["value"]), signals[signal]))
            else:
                values = [float(record["value"]) for record in records]
                row.append(sum(values) / len(values))
        row.extend(notes.get(bucket, ("", "")))
        rows.append(row)
    return headers, rows


def _channel_labels(metadata: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Labels are snapshotted at recording start; raw channel IDs never change."""
    labels = json.loads(metadata.get("extra", {}).get("channel_labels_json", "{}"))
    if not isinstance(labels, dict) or any(
        not isinstance(channels, dict)
        or any(not isinstance(label, str) for label in channels.values())
        for channels in labels.values()
    ):
        raise ValueError("Invalid recorded channel labels")
    return labels


def _calibrations(metadata: dict[str, Any]) -> list[dict[str, Any]]:
    """Calibrations active at recording start, for the overview summary.

    Only a readable summary - the raw JSON row stays in the metadata listing
    - so an unreadable value shows nothing rather than failing the export.
    """
    try:
        calibrations = json.loads(metadata.get("extra", {}).get("calibrations_json", "[]"))
    except (TypeError, ValueError):
        return []
    if not isinstance(calibrations, list):
        return []
    return [calibration for calibration in calibrations if isinstance(calibration, dict)]


def _electrolyser_rows(metadata: dict[str, Any]) -> list[tuple[str, str]]:
    """The electrolyser's build details as they were at run start, one row each.

    Only filled-in fields are recorded, so only those show; the full record
    stays in metadata.json. An unreadable value shows nothing.
    """
    try:
        build = json.loads(metadata.get("extra", {}).get(ELECTROLYSER_METADATA_KEY, "{}"))
    except (TypeError, ValueError):
        return []
    if not isinstance(build, dict) or not build:
        return []
    labels = dict(DETAIL_FIELDS)
    rows = [(f"Electrolyser {label}", str(build[key]))
            for key, label in (("builder", "builder"), ("built_on", "build date"),
                               ("copied_from", "copied from"))
            if build.get(key)]
    details = build.get("details")
    for key, value in (details.items() if isinstance(details, dict) else ()):
        if key != AREA_FIELD:  # Already shown as the run's active area.
            label = labels.get(key)
            if label is None and key.startswith("custom."):
                parts = key.split(".", 2)
                if len(parts) == 3:
                    label = f"{parts[1]}: {parts[2]}"
            rows.append((f"Electrolyser: {label or key}", str(value)))
    return rows


def _iter_jsonl(path: Path, end: int):
    with path.open("rb") as stream:
        while stream.tell() < end:
            line = stream.readline(end - stream.tell())
            if not line.endswith(b"\n"):
                break
            if line.strip():
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError(f"{path.name} contains a non-object record")
                yield value


def _gc_export_rows(directory: Path) -> tuple[list[str], list[list[object]]]:
    """Flatten the recorded GC results into the compact workbook GC sheet."""
    from rig_control.devices.agilent_990_gc.analysis import concentration_ppm
    from rig_control.devices.agilent_990_gc.store import read_latest_records
    from rig_control.devices.agilent_990_gc.tracker import CONFIRMED

    path = directory / "gc" / "gc-runs.jsonl"
    if not path.exists():
        return [], []
    records = read_latest_records(path)
    headers = ["injection_time_pc", "run_number", "peak", "detected", "area", "height", "RT (s)",
               "concentration", "unit", "FE (%)", "Total FE (%)", "Peak SPC (%)", "SPC (%)",
               "CO2 depletion (%)", "carbon accounted (%)", "QC flags"]
    rows = []
    for record in records:
        if record.get("status") != CONFIRMED:
            continue
        analysis = record.get("analysis") or {}
        gases = analysis.get("gases") or {}
        balance = analysis.get("carbon_balance") or {}
        balance_gases = balance.get("gases") or {}
        for peak in record.get("peaks", ()):
            if not peak.get("enabled"):
                continue
            label = peak.get("label", "")
            amount = concentration_ppm(peak)
            rows.append([record.get("injection_time_pc") or record.get("sample_time_pc"),
                         record.get("run_number"), label, bool(peak.get("detected")),
                         peak.get("area") if peak.get("detected") else 0,
                         peak.get("height") if peak.get("detected") else 0,
                         peak.get("rt_s") if peak.get("detected") else "", amount,
                         "ppm" if amount is not None else "", (gases.get(label) or {}).get("fe_percent"),
                         analysis.get("total_fe_percent"), (balance_gases.get(label) or {}).get("spc_percent"),
                         balance.get("single_pass_conversion_percent"),
                         balance.get("co2_depletion_percent"), balance.get("carbon_accounted_percent"),
                         "; ".join((analysis.get("inputs") or {}).get("qc_flags") or [])])
    return headers, rows


EXCEL_ROW_LIMIT = 1_048_576
EXCEL_COLUMN_LIMIT = 16_384


def _write_xlsx(
    path: Path,
    *,
    metadata: dict[str, Any],
    wide_headers: list[str],
    wide_rows,
    events,
    bin_seconds: float,
    annotations: tuple[Annotation, ...] = (),
    review: RunReview | None = None,
    unit_rows: list[tuple[str, str, str]] = (),
) -> None:
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    if len(wide_headers) > EXCEL_COLUMN_LIMIT:
        raise ValueError("Too many signals for an Excel worksheet; use the CSV export")
    workbook = Workbook(write_only=True)
    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(color="FFFFFF", bold=True)
    time_format = "yyyy-mm-dd hh:mm:ss" + (".000" if bin_seconds < 1 else "")

    def cells(sheet, values, *, header=False):
        result = []
        for value in values:
            cell = WriteOnlyCell(sheet, value=value)
            # Labels and operator notes must remain text, including leading '='.
            if isinstance(value, str):
                cell.data_type = "s"
            if isinstance(value, datetime):
                cell.number_format = time_format
            if header:
                cell.fill, cell.font = header_fill, header_font
            result.append(cell)
        return result

    def table(name, headers, rows):
        part = 0
        sheet = None
        count = 0
        for row in rows:
            if sheet is None or count >= EXCEL_ROW_LIMIT:
                if sheet is not None:
                    sheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{count}"
                part += 1
                sheet = workbook.create_sheet(name if part == 1 else f"{name} {part}")
                sheet.freeze_panes = "A2"
                sheet.sheet_view.showGridLines = False
                for index, label in enumerate(headers, 1):
                    sheet.column_dimensions[get_column_letter(index)].width = (
                        23 if index == 1 else min(max(len(label) + 2, 16), 45)
                    )
                sheet.append(cells(sheet, headers, header=True))
                count = 1
            sheet.append(cells(sheet, row))
            count += 1
        if sheet is None:
            sheet = workbook.create_sheet(name)
            sheet.freeze_panes = "A2"
            sheet.append(cells(sheet, headers, header=True))
            count = 1
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{count}"

    overview = workbook.create_sheet("Overview")
    overview.column_dimensions["A"].width = 34
    overview.column_dimensions["B"].width = 85
    overview.freeze_panes = "A4"
    overview.sheet_view.showGridLines = False
    overview.append(cells(overview, ["Run export"]))
    overview.append([])
    overview.append(cells(overview, ["Field", "Value"], header=True))
    # The run review leads, so the first sheet answers "was this run any good?"
    overview.append(cells(overview, [
        "Overall QC", review.overall_qc_label if review else "Not reviewed"]))
    overview.append(cells(overview, ["Run ID", metadata.get("experiment_id") or ""]))
    overview.append(cells(overview, [
        "Electrolyser ID", metadata.get("electrolyser_id") or "not recorded"]))
    overview.append(cells(overview, ["Operator", metadata.get("operator") or ""]))
    overview.append(cells(overview, ["Started at", metadata.get("started_at") or ""]))
    overview.append(cells(overview, ["Short description",
                                     metadata.get("extra", {}).get("description") or ""]))
    overview.append(cells(overview, [
        "Active area (cm²)", metadata.get("extra", {}).get(AREA_METADATA_KEY) or "not recorded"]))
    for label, value in _electrolyser_rows(metadata):
        overview.append(cells(overview, [label, value]))
    try:
        run_general = json.loads(metadata.get("extra", {}).get(RUN_GENERAL_KEY, "{}"))
    except (TypeError, ValueError):
        run_general = {}
    if isinstance(run_general, dict):
        for key, label in (("rig", "Rig"), ("project", "Project"),
                           ("objective", "Objective / long description"),
                           ("experiment_series", "Experiment series"),
                           ("repeat_of", "Repeat of"),
                           ("protocol_or_recipe", "Protocol or recipe")):
            if run_general.get(key):
                overview.append(cells(overview, [label, str(run_general[key])]))
        custom = run_general.get("custom")
        if isinstance(custom, dict):
            for name, value in custom.items():
                if value:
                    overview.append(cells(overview, [f"General: {name}", str(value)]))
    overview.append(cells(overview, ["Start notes", metadata.get("notes") or ""]))
    try:
        run_conditions = json.loads(metadata.get("extra", {}).get(RUN_CONDITIONS_KEY, "{}"))
    except (TypeError, ValueError):
        run_conditions = {}
    if isinstance(run_conditions, dict) and run_conditions:
        overview.append(cells(overview, ["Experiment type", run_conditions.get("experiment_type", "")]))
        if run_conditions.get("break_in"):
            overview.append(cells(overview, ["Break-in procedure", run_conditions["break_in"]]))
        values = run_conditions.get("values", {})
        varied = run_conditions.get("varied", [])
        if isinstance(values, dict):
            for key, label, unit in RUN_CONDITION_FIELDS:
                value = values.get(key)
                if value or key in varied:
                    overview.append(cells(overview, [f"Main: {label}", display_value(key, value or "", unit)
                                                 + (" (varied)" if key in varied else "")]))
        custom = run_conditions.get("custom")
        if isinstance(custom, dict):
            for name, value in custom.items():
                if value:
                    overview.append(cells(overview, [f"Settings: {name}", str(value)]))
    try:
        preconditions = json.loads(metadata.get("extra", {}).get(RUN_PRECONDITIONS_KEY, "{}"))
    except (TypeError, ValueError):
        preconditions = {}
    if isinstance(preconditions, dict):
        for key, label in (("purge_gas", "Purge gas"), ("purge_flow", "Purge flow rate (sccm)"),
                           ("purge_duration", "Purge duration"),
                           ("break_in", "Break-in procedure")):
            if preconditions.get(key):
                overview.append(cells(overview, [label, str(preconditions[key])]))
        custom = preconditions.get("custom")
        if isinstance(custom, dict):
            for name, value in custom.items():
                if value:
                    overview.append(cells(overview, [f"Preconditioning: {name}", str(value)]))
    overview.append(cells(overview, ["End notes", review.end_notes if review else ""]))
    if review is not None:
        overview.append(cells(overview, [
            "Reviewed at (UTC)", _excel_datetime(review.reviewed_at.isoformat())]))
    overview.append(cells(overview, ["Notes during run", len(annotations)]))
    for calibration in _calibrations(metadata):
        notes = str(calibration.get("notes") or "").strip()
        overview.append(cells(overview, [
            f"Calibration: {calibration.get('device_name') or calibration.get('device_id')}",
            str(calibration.get("name", "")) + (f" — {notes}" if notes else ""),
        ]))
    flow = json.loads(metadata.get("extra", {}).get("excess_flow_json", "{}"))
    calibrations = _calibrations(metadata)
    if flow.get("calibration"):
        calibrations = [*calibrations, flow["calibration"]]
    if calibrations or flow:
        sheet = workbook.create_sheet("Calibrations")
        sheet.column_dimensions["A"].width = 30
        sheet.column_dimensions["B"].width = 45
        sheet.column_dimensions["C"].width = 100
        sheet.append(cells(sheet, ["Calibration / model", "Field", "Value"], header=True))
        for entry in calibrations:
            identity = entry.get("id") or entry.get("name") or entry.get("device_id", "")
            for key, value in entry.items():
                serialized = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)
                # Excel cells have a 32767-character limit. Preserve all chunks.
                for offset in range(0, max(len(serialized), 1), 30000):
                    sheet.append(cells(sheet, [identity, key if not offset else f"{key} continued", serialized[offset:offset+30000]]))
        for key, value in flow.items():
            if key != "calibration":
                sheet.append(cells(sheet, ["Excess flow", key, json.dumps(value, ensure_ascii=False)]))
    for key, value in metadata.items():
        if key in {"notes", "experiment_id", "electrolyser_id", "operator", "started_at"}:
            continue
        if key == "extra":
            for extra_key, extra_value in dict(value).items():
                if extra_key not in {AREA_METADATA_KEY, ELECTROLYSER_METADATA_KEY, RUN_CONDITIONS_KEY,
                                     RUN_GENERAL_KEY, RUN_PRECONDITIONS_KEY, "description"}:
                    overview.append(cells(overview, [f"extra.{extra_key}", extra_value]))
        else:
            overview.append(cells(overview, [key, value]))
    overview.append(cells(overview, ["Time interval (seconds)", bin_seconds]))
    overview.append(cells(overview, ["Binning method",
        "Nearest time bin; readings averaged, setpoints/states use latest; missing signals blank. "
        "Channels recorded on change hold their last value until it changes."]))
    overview.append(cells(overview, ["Original readings",
        "Full readings and timestamps remain in measurements.journal.jsonl "
        "(compressed to measurements.journal.jsonl.gz once the run is complete)."]))
    overview.append(cells(overview, ["Exported at (UTC)", datetime.now(timezone.utc).replace(tzinfo=None)]))
    gc_headers, gc_rows = _gc_export_rows(path.parent)
    if gc_rows:
        table("GC", gc_headers,
              ([_excel_datetime(row[0]), *row[1:]] for row in gc_rows))
    table("Data", wide_headers,
          ([_excel_datetime(row[0]), *row[1:]] for row in wide_rows))
    # Each column's unit here, and the instrument's own unit kept in the raw log.
    table("Units", ["column", "unit in this file", "unit recorded (measurements.journal.jsonl)"],
          ([header, shown, recorded] for header, shown, recorded in unit_rows))
    event_headers = ["timestamp", "severity", "source", "message"]
    table("Events", event_headers,
          ([_excel_datetime(event.get("timestamp")),
            *(event.get(key) for key in event_headers[1:])] for event in events))
    table("Notes",
          ["timestamp", "type", "text", "uncertainty", "placed", "signal",
           "recorded_at", "edited"],
          ([_excel_datetime(note.timestamp.isoformat()), note.kind_label, note.text,
            format_duration(note.uncertainty_seconds) if note.uncertainty_seconds else "",
            "from graph" if note.origin == "graph" else "typed",
            ".".join(note.signal) if note.signal else "",
            _excel_datetime(note.created_at.isoformat()),
            "yes" if note.edited else ""] for note in annotations))
    temporary = path.with_name(f"{path.stem}.tmp{path.suffix}")
    try:
        workbook.save(temporary)
        replace_atomically(temporary, path)
    finally:
        workbook.close()
        temporary.unlink(missing_ok=True)


def _excel_datetime(value: object) -> datetime | object:
    if not isinstance(value, str):
        return value
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed

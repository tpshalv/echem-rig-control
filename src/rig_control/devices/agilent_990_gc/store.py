"""Where GC runs, health and events are saved.

Two destinations get the same lines:

- A continuous archive, ``<archive>/<device id>/``, one set of files per
  month, written whenever the GC is monitored, recording or not, so a run
  is never lost because nobody pressed Record.
- The active recording's folder, ``<run>/gc/``, while a run is recorded.

Files (JSON Lines are the record; the CSV is for convenience):

- ``gc-runs*.jsonl``: one line each time a record is saved or changes status
  (pending -> confirmed/transient). The newest line per ``record_id`` is the
  record's state, as in the notes journal.
- ``gc-runs*.csv``: one row per record once its status is final.
- ``gc-health*.jsonl`` and ``gc-events*.jsonl``.
- ``gc-metadata/<map hash>_<settings version>.json``: the register map,
  settings, units and code names each record was made with. Never rewritten.
"""

import csv
import io
import json
import os
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any

from rig_control.atomic_replace import replace_atomically
from rig_control.devices.agilent_990_gc.tracker import (
    CONFIRMED, PENDING, PRESENT_AT_STARTUP, GcEvent, GcRunRecord,
)

SCHEMA = "agilent_990_gc.v1"
#: Units of values stored as read; converted only for display.
UNITS = {
    "cabinet_temperature_c": "degC", "ambient_pressure_kpa": "kPa", "column_temperature_c": "degC",
    "injector_temperature_c": "degC", "column_pressure_pa": "Pa", "running_time_s": "s", "rt_s": "s",
    "area": "GC area units", "height": "counts", "amount": "amount_units of the slot (from GC settings)",
    "timestamps": "ISO 8601; *_pc are PC clock (UTC), injection_time_gc is the GC's own clock (no zone)",
}
_RUN_COLUMNS = (
    "record_id", "status", "run_number", "injection_time_gc", "received_time_pc", "confirmed_time_pc",
    "gc_pc_clock_offset_s", "clock_offset_source", "injection_time_pc", "transit_delay_s", "sample_time_pc",
    "sample_type", "sample_type_name", "sum_of_concentrations", "unknown_peaks", "calibration_status",
    "calibration_status_name", "calibration_level", "calibration_level_name", "error_number", "error_flag",
    "overall_alarm", "calibration_alarm",
)
_PEAK_COLUMNS = ("label", "amount", "amount_units", "rt_s", "area", "height", "detected", "rt_in_window")
_TAIL_COLUMNS = ("map_name", "map_sha256", "settings_version", "raw_registers_hex")


class GcDataStore:
    def __init__(self, device_id: str, archive_root: Path | None,
                 recording_directory: Callable[[], Path | None] = lambda: None) -> None:
        self._device_id = device_id
        self._archive = None if archive_root is None else Path(archive_root) / _safe(device_id)
        self._recording_directory = recording_directory
        self._lock = Lock()
        self._metadata: dict[str, Any] | None = None
        self._metadata_name = ""
        self._written_metadata: set[Path] = set()

    def set_metadata(self, metadata: dict[str, Any]) -> str:
        """Register the description of the map and settings in use; returns its file name."""
        name = f"{metadata['map']['sha256'][:8]}_{metadata['settings']['version']}.json"
        with self._lock:
            self._metadata, self._metadata_name = {"schema": SCHEMA, "units": UNITS, **metadata}, name
        return name

    def write(self, records: Iterable[GcRunRecord] = (), events: Iterable[GcEvent] = (),
              health: Iterable[dict[str, Any]] = (), *, now: datetime | None = None) -> list[str]:
        """Append to every destination; returns problems instead of raising."""
        records, events, health = list(records), list(events), list(health)
        if not (records or events or health):
            return []
        now = now or datetime.now(UTC)
        problems = []
        with self._lock:
            for directory, suffix in self._destinations(now):
                try:
                    self._write_metadata(directory)
                    self._append_jsonl(directory / f"gc-runs{suffix}.jsonl",
                                       ({**r.to_dict(), "metadata_file": self._metadata_name} for r in records))
                    self._append_jsonl(directory / f"gc-events{suffix}.jsonl", (e.to_dict() for e in events))
                    self._append_jsonl(directory / f"gc-health{suffix}.jsonl", health)
                    final = [r for r in records if r.status != PENDING]
                    if final:
                        self._append_csv(directory, suffix, final)
                except Exception as error:  # noqa: BLE001 - reported, never fatal to polling
                    problems.append(f"{directory}: {type(error).__name__}: {error}")
        return problems

    def _destinations(self, now: datetime) -> list[tuple[Path, str]]:
        found = []
        if self._archive is not None:
            found.append((self._archive, f"_{now:%Y-%m}"))
        try:
            run = self._recording_directory()
        except Exception:  # noqa: BLE001
            run = None
        if run is not None:
            found.append((Path(run) / "gc", ""))
        return found

    def _write_metadata(self, directory: Path) -> None:
        if self._metadata is None:
            return
        path = directory / "gc-metadata" / self._metadata_name
        if path in self._written_metadata:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            temporary = path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(self._metadata, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            replace_atomically(temporary, path)
        self._written_metadata.add(path)

    @staticmethod
    def _append_jsonl(path: Path, items: Iterable[dict[str, Any]]) -> None:
        lines = [json.dumps(item, ensure_ascii=False, separators=(",", ":")) for item in items]
        if not lines:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as file:
            file.write("\n".join(lines) + "\n")
            file.flush()
            os.fsync(file.fileno())

    def _append_csv(self, directory: Path, suffix: str, records: list[GcRunRecord]) -> None:
        slots = [row["slot"] for row in records[0].peak_rows()]
        header = list(_RUN_COLUMNS) + [f"{slot}_{name}" for slot in slots for name in _PEAK_COLUMNS] + list(
            _TAIL_COLUMNS)
        path = directory / f"gc-runs{suffix}.csv"
        if path.exists() and _first_line(path) != _csv_line(header):
            # A different map gives different columns: keep it in its own file.
            path = directory / f"gc-runs{suffix}_map-{records[0].snapshot.register_map.hash8}.csv"
        new = not path.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="") as file:
            writer = csv.writer(file)
            if new:
                writer.writerow(header)
            for record in records:
                data = record.to_dict()
                row = [_cell(data.get(column)) for column in _RUN_COLUMNS]
                for peak in data["peaks"]:
                    row += [_cell(peak.get(name)) for name in _PEAK_COLUMNS]
                row += [_cell(data.get(column)) for column in _TAIL_COLUMNS]
                writer.writerow(row)
            file.flush()
            os.fsync(file.fileno())


def read_latest_records(path: str | Path, *, include_transient: bool = False) -> list[dict[str, Any]]:
    """Each record's newest line from a gc-runs JSONL file, in first-saved order.

    Transient records are left out unless asked for; this is the reader that
    later calculations (Faradaic efficiency, carbon balance) should use.
    """
    latest: dict[str, dict[str, Any]] = {}
    with Path(path).open(encoding="utf-8") as file:
        for line in file:
            if line.strip():
                item = json.loads(line)
                latest[item["record_id"]] = item
    kept = (CONFIRMED, PRESENT_AT_STARTUP)
    return [item for item in latest.values() if include_transient or item["status"] in kept]


def _first_line(path: Path) -> str:
    with path.open(encoding="utf-8", newline="") as file:
        return file.readline().rstrip("\r\n")


def _csv_line(values: list[str]) -> str:
    buffer = io.StringIO()
    csv.writer(buffer).writerow(values)
    return buffer.getvalue().rstrip("\r\n")


def _cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    return value


def _safe(text: str) -> str:
    return "".join(c if c.isalnum() or c in "._-" else "_" for c in text) or "gc"

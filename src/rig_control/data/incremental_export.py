"""Disk-backed time bins and append-only updates for the usual live CSV path.

The journals remain authoritative. This rebuildable SQLite cache bounds memory,
remembers the journal byte offset, and permits Excel to read a consistent snapshot
while recording continues. Ordinary updates append completed rows. A delayed
injection rewrites the affected tail from a recent byte offset. A new signal
requires a streamed rebuild because it changes the CSV header.
Operator notes can be added for earlier times, edited or deleted, so any change
to the notes journal also rebuilds the CSV. Notes are rare, so this stays cheap.
"""

from contextlib import contextmanager
import csv
from datetime import datetime, timezone
from itertools import groupby
import json
from math import ceil, floor, isfinite
from pathlib import Path
import os
import sqlite3

from rig_control.atomic_replace import replace_atomically
from rig_control.data.annotations import read_annotation_journal, resolve_annotations
from rig_control.data.journal_files import (
    EXPORT_CACHE,
    is_compressed,
    measurement_journal,
    open_measurement_journal,
)
from rig_control.data.recording_policy import ON_CHANGE, RecordingPolicy
from rig_control.data.export import (
    ANNOTATION_HEADERS,
    LAST_VALUE_CHANNELS,
    _channel_labels,
    annotation_cells,
    is_detail_channel,
)
from rig_control.power_supply_telemetry import state_label


#: Changed whenever the column order changes, so a CSV part-written in the
#: old order is rebuilt rather than appended to.
COLUMN_ORDER = 2


def export_file_stem(directory: str | Path) -> str:
    """Exports are named after their recording folder, i.e. the experiment ID.

    Excel refuses to open two workbooks with the same file name, so a fixed
    name like ``experiment.xlsx`` stopped two runs being compared side by side.
    """

    return Path(directory).absolute().name or "experiment"


class IncrementalCsvExporter:
    def __init__(self, directory: str | Path, bin_seconds: float = 1.0) -> None:
        if not isfinite(bin_seconds) or bin_seconds <= 0:
            raise ValueError("Export bin size must be finite and positive")
        self.directory = Path(directory)
        self.bin_seconds = bin_seconds
        self.path = self.directory / f"{export_file_stem(self.directory)}.csv"
        self.database = self.directory / EXPORT_CACHE

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.database, timeout=60)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA cache_size=-4096")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS signals (
                    device TEXT, channel TEXT, unit TEXT,
                    PRIMARY KEY (device, channel));
                CREATE TABLE IF NOT EXISTS bins (
                    bucket INTEGER, device TEXT, channel TEXT,
                    total REAL, count INTEGER, latest_time REAL, latest_value REAL,
                    PRIMARY KEY (bucket, device, channel));
            """)
            yield connection
        finally:
            connection.close()

    @staticmethod
    def _state(connection) -> dict:
        return {key: json.loads(value) for key, value in connection.execute(
            "SELECT key, value FROM state"
        )}

    @staticmethod
    def _save(connection, **values) -> None:
        connection.executemany(
            "INSERT OR REPLACE INTO state VALUES (?, ?)",
            ((key, json.dumps(value)) for key, value in values.items()),
        )

    def update(self, *, final: bool = False) -> Path:
        """Consume complete new journal lines, then append settled CSV bins."""
        with self._connect() as connection:
            # Serialize writers, including independently requested exports.
            connection.execute("BEGIN IMMEDIATE")
            state = self._state(connection)
            journal = measurement_journal(self.directory)
            # A compressed journal belongs to a finished run: read it to the end.
            end = None if is_compressed(journal) else journal.stat().st_size
            if (state.get("bin_seconds") != self.bin_seconds
                    or state.get("journal") not in (None, journal.name)
                    or (end is not None and state.get("offset", 0) > end)):
                connection.execute("DELETE FROM bins")
                connection.execute("DELETE FROM signals")
                connection.execute("DELETE FROM state")
                state = {}
            offset = state.get("offset", 0)
            dirty = state.get("dirty")
            schema_changed = state.get("schema_changed", False)
            with open_measurement_journal(self.directory) as stream:
                stream.seek(offset)
                while end is None or stream.tell() < end:
                    line = (stream.readline() if end is None
                            else stream.readline(end - stream.tell()))
                    if not line.endswith(b"\n"):
                        break  # A concurrent writer may be partway through a line.
                    offset = stream.tell()
                    if not line.strip():
                        continue
                    record = json.loads(line)
                    device, channel = str(record["device_id"]), str(record["channel"])
                    unit = str(record["unit"])
                    existing = connection.execute(
                        "SELECT unit FROM signals WHERE device=? AND channel=?",
                        (device, channel),
                    ).fetchone()
                    if existing is None:
                        connection.execute("INSERT INTO signals VALUES (?, ?, ?)",
                                           (device, channel, unit))
                        schema_changed = True
                    elif existing[0] != unit:
                        raise ValueError(f"Signal {(device, channel)} changed unit")
                    timestamp = datetime.fromisoformat(str(record["timestamp"]))
                    if timestamp.tzinfo is None:
                        raise ValueError("Measurement timestamp has no timezone")
                    seconds = timestamp.timestamp()
                    bucket = floor(seconds / self.bin_seconds + 0.5)
                    value = float(record["value"])
                    connection.execute("""
                        INSERT INTO bins VALUES (?, ?, ?, ?, 1, ?, ?)
                        ON CONFLICT(bucket, device, channel) DO UPDATE SET
                            total=total+excluded.total, count=count+1,
                            latest_value=CASE WHEN excluded.latest_time >= latest_time
                                THEN excluded.latest_value ELSE latest_value END,
                            latest_time=MAX(latest_time, excluded.latest_time)
                        """, (bucket, device, channel, value, seconds, value))
                    dirty = bucket if dirty is None else min(dirty, bucket)
            self._save(connection, offset=offset, bin_seconds=self.bin_seconds,
                       dirty=dirty, schema_changed=schema_changed, journal=journal.name)
            # Persist ingestion first. If writing CSV fails, a retry still knows
            # which bins need exporting and does not count their readings twice.
            connection.commit()
            connection.execute("BEGIN IMMEDIATE")
            state = self._state(connection)
            notes, notes_size = self.notes()
            maximum = connection.execute("SELECT MAX(bucket) FROM bins").fetchone()[0]
            if final:
                maximum = _latest_bucket(maximum, notes)
            through = (maximum if final or maximum is None
                       else maximum - max(1, ceil(2 / self.bin_seconds)))
            previous = state.get("through")
            if previous is not None and through is not None:
                through = max(previous, through)
            dirty = state.get("dirty")
            rebuild = (
                state.get("schema_changed", False)
                # A CSV begun with another column order must not get rows in this one.
                or state.get("column_order") != COLUMN_ORDER
                or not self.path.exists()
                or self.path.stat().st_size != state.get("csv_size")
                or state.get("annotations_size", 0) != notes_size
            )
            signals = self.signals(connection)
            metadata_path = self.directory / "metadata.json"
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            self._units = export_units(metadata)
            self._policy = RecordingPolicy.from_metadata(metadata)
            headers = self.headers(signals, metadata)
            # Each checkpoint ends on a complete CSV record, even with quoted
            # multiline notes. Only reuse offsets from a matching schema/file.
            checkpoints = state.get("checkpoints", [])
            resume = None
            if not rebuild and previous is not None and dirty is not None and dirty <= previous:
                checkpoints = [point for point in checkpoints if point[0] < dirty]
                if checkpoints:
                    previous, resume = checkpoints[-1]
                else:
                    rebuild = True

            def write_rows(stream, after):
                writer = csv.writer(stream)
                for index, row in enumerate(self.rows(connection, signals, after=after,
                                                      through=through, notes=notes), 1):
                    writer.writerow(row)
                    if index % 120 == 0:
                        stamp = datetime.fromisoformat(row[0]).timestamp()
                        checkpoints.append((round(stamp / self.bin_seconds), stream.tell()))
                stream.flush()
                os.fsync(stream.fileno())
                if through is not None and (not checkpoints or checkpoints[-1][0] != through):
                    checkpoints.append((through, stream.tell()))

            if rebuild:
                checkpoints = []
                temporary = self.path.with_suffix(".csv.tmp")
                with temporary.open("w", encoding="utf-8-sig", newline="") as stream:
                    csv.writer(stream).writerow(headers)
                    write_rows(stream, None)
                replace_atomically(temporary, self.path)
            elif through is not None and (previous is None or through > previous):
                if resume is None:
                    with self.path.open("a", encoding="utf-8", newline="") as stream:
                        write_rows(stream, previous)
                else:
                    # The journal and dirty marker are already committed. A
                    # partial write forces recovery on the next update.
                    with self.path.open("r+", encoding="utf-8", newline="") as stream:
                        stream.seek(resume)
                        write_rows(stream, previous)
                        stream.truncate()
                        os.fsync(stream.fileno())
            self._save(connection, through=through, dirty=None, schema_changed=False,
                       column_order=COLUMN_ORDER, checkpoints=checkpoints[-128:],
                       csv_size=self.path.stat().st_size, annotations_size=notes_size)
            connection.commit()
        return self.path

    @staticmethod
    def signals(connection) -> tuple:
        """Columns by device and channel, with the seldom-needed ones last."""
        return tuple(sorted(
            connection.execute("SELECT device, channel, unit FROM signals"),
            key=lambda signal: (is_detail_channel(signal[1]), signal[0], signal[1]),
        ))

    @staticmethod
    def headers(signals, metadata) -> list[str]:
        labels = _channel_labels(metadata)
        units = export_units(metadata)
        return ["timestamp_utc"] + [
            f"{device}.{channel}"
            + (f" ({labels[device][channel]})" if channel in labels.get(device, {}) else "")
            + f" [{export_unit(units, channel, unit)}]" for device, channel, unit in signals
        ] + ANNOTATION_HEADERS

    def notes(self) -> tuple[dict[int, tuple[str, str]], int]:
        """Note cells by export bin, plus the journal bytes they came from."""
        records, size = read_annotation_journal(self.directory)
        return annotation_cells(resolve_annotations(records), self.bin_seconds), size

    def _timestamp(self, bucket: int) -> str:
        return datetime.fromtimestamp(bucket * self.bin_seconds, timezone.utc).isoformat()

    def rows(self, connection, signals, *, after=None, through=None, notes=None):
        if through is None:
            return
        if notes is None:
            notes, _size = self.notes()
        # A note may fall in a bin with no readings; it still gets its own row.
        note_buckets = sorted(
            bucket for bucket in notes
            if bucket <= through and (after is None or bucket > after)
        )
        blank = [""] * len(signals)
        units = getattr(self, "_units", None)
        next_note = 0
        query = "SELECT bucket, device, channel, total, count, latest_value FROM bins WHERE bucket<=?"
        parameters = [through]
        if after is not None:
            query += " AND bucket>?"
            parameters.append(after)
        query += " ORDER BY bucket, device, channel"
        carry = self._carried(connection, signals, after)
        hold = self._hold_buckets()
        for bucket, records in groupby(connection.execute(query, parameters), key=lambda row: row[0]):
            while next_note < len(note_buckets) and note_buckets[next_note] < bucket:
                note_bucket = note_buckets[next_note]
                yield [self._timestamp(note_bucket), *blank, *notes[note_bucket]]
                next_note += 1
            if next_note < len(note_buckets) and note_buckets[next_note] == bucket:
                next_note += 1
            values = {
                (device, channel): _bin_value(channel, total, count, latest)
                for _, device, channel, total, count, latest in records
            }
            for key, held in carry.items():
                if key in values:
                    carry[key] = (bucket, values[key])
                elif held is not None and bucket - held[0] <= hold:
                    values[key] = held[1]
            yield [self._timestamp(bucket),
                   *(state_label(export_value(units, channel, values[(device, channel)], unit), unit)
                     if (device, channel) in values else ""
                     for device, channel, unit in signals),
                   *notes.get(bucket, ("", ""))]
        for note_bucket in note_buckets[next_note:]:
            yield [self._timestamp(note_bucket), *blank, *notes[note_bucket]]

    def _hold_buckets(self) -> int:
        """How many bins a value recorded on change is carried forward.

        Such a channel is re-recorded at least every heartbeat while its
        device reports, so a longer gap means the device stopped reporting.
        """
        policy = getattr(self, "_policy", None)
        heartbeat = policy.heartbeat_seconds if policy is not None else 60.0
        return ceil((2 * heartbeat + self.bin_seconds) / self.bin_seconds)

    def _carried(self, connection, signals, after) -> dict:
        """Channels recorded on change, with the value held before ``after``."""
        policy = getattr(self, "_policy", None)
        if policy is None:
            return {}
        carry = {}
        for device, channel, _unit in signals:
            if policy.mode(device, channel) != ON_CHANGE:
                continue
            held = None
            if after is not None:
                row = connection.execute(
                    "SELECT bucket, total, count, latest_value FROM bins"
                    " WHERE device=? AND channel=? AND bucket<=?"
                    " ORDER BY bucket DESC LIMIT 1",
                    (device, channel, after),
                ).fetchone()
                if row is not None:
                    held = (row[0], _bin_value(channel, *row[1:]))
            carry[(device, channel)] = held
        return carry

    @contextmanager
    def snapshot(self):
        """A stable SQLite read transaction; live ingestion can continue in WAL."""
        with self._connect() as connection:
            connection.execute("BEGIN")
            signals = self.signals(connection)
            metadata = json.loads((self.directory / "metadata.json").read_text(encoding="utf-8"))
            self._units = export_units(metadata)
            self._policy = RecordingPolicy.from_metadata(metadata)
            notes, _size = self.notes()
            maximum = _latest_bucket(
                connection.execute("SELECT MAX(bucket) FROM bins").fetchone()[0], notes
            )
            yield signals, self.rows(connection, signals, through=maximum, notes=notes)


def export_units(metadata: dict) -> "DisplayUnits | None":
    """The units a run's CSV and Excel use, fixed when it started; None (instrument units) before that existed."""
    from rig_control.display_units import EXPORT_UNITS_KEY, DisplayUnits

    raw = dict(metadata.get("extra", {})).get(EXPORT_UNITS_KEY)
    if not raw:
        return None
    try:
        stored = dict(json.loads(raw) if isinstance(raw, str) else raw)
        # Runs started before differential pressures had a display unit keep
        # theirs as recorded, so re-exporting an old run never changes it.
        stored.setdefault("differential_pressure", "native")
        return DisplayUnits(**stored)
    except (TypeError, ValueError):
        return None  # Unreadable: instrument units are always truthful.


def export_unit(units, channel: str, unit: str) -> str:
    """The unit a column is exported in, in ASCII like the recordings (mA/cm2)."""
    shown = unit if units is None else units.show_reading(channel, 1.0, unit)[1]
    return shown.replace("²", "2")


def export_value(units, channel: str, value: float, unit: str) -> float:
    return value if units is None else units.show_reading(channel, value, unit)[0]


def _bin_value(channel: str, total: float, count: int, latest: float) -> float:
    return latest if channel in LAST_VALUE_CHANNELS else total / count


def _latest_bucket(measurement_maximum: int | None, notes: dict) -> int | None:
    """A note after the last reading still belongs in a complete export."""
    candidates = [bucket for bucket in (measurement_maximum, max(notes, default=None))
                  if bucket is not None]
    return max(candidates, default=None)

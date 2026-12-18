"""Turn a stream of decoded polls into GC run records, events and health rows.

Pure logic with no I/O, so every rule can be tested without a GC.

Saving and confirmation
    Any change in a result field (run number, injection time, sample type,
    peak values, sum, unknown peaks, calibration status/level) saves a new
    record as ``pending``. It becomes ``confirmed`` once the result fields
    stay unchanged for ``confirmation_polls`` further polls. A pending record
    replaced before then becomes ``transient``: kept, ignored by default. The
    GC updates its registers in stages (run number first, results about a
    second later), so a run normally leaves one transient and one confirmed
    record. A change back to the last confirmed results only retires the
    pending record, so there is still one confirmed record per run.

Startup
    The first poll is saved as ``present_at_startup``: results of a run that
    finished before the app was watching, not a new run.

Clock alignment
    The GC's clock is not in the map, only the injection time of the last
    run. During a run, every poll gives the injection moment on the PC clock
    as (poll time - running time 161). Their median, paired with the
    reported injection time, gives the GC-PC clock offset; the median of the
    last ten offsets converts injection times to the PC clock. Results
    describe the gas at injection; ``sample_time_pc`` also subtracts the
    sample-line transit delay, giving when that gas left the cell.
"""

import statistics
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from typing import Any

from rig_control.devices.agilent_990_gc import codes
from rig_control.devices.agilent_990_gc.codes import CodeNames
from rig_control.devices.agilent_990_gc.configuration import GcSettings, PeakSlot
from rig_control.devices.agilent_990_gc.snapshot import GcSnapshot, PeakValues
from rig_control.models import EventSeverity


PENDING = "pending"
CONFIRMED = "confirmed"
TRANSIENT = "transient"
PRESENT_AT_STARTUP = "present_at_startup"
UNCONFIRMED = "unconfirmed"  # Still pending when monitoring stopped

#: Clock offsets used for converting injection times (median of these).
OFFSET_HISTORY = 10


@dataclass(frozen=True, slots=True)
class GcEvent:
    kind: str
    message: str
    severity: EventSeverity
    timestamp: datetime
    run_number: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"timestamp": self.timestamp.isoformat(), "kind": self.kind, "severity": self.severity.value,
                "run_number": self.run_number, "message": self.message}


@dataclass(slots=True)
class GcRunRecord:
    """One saved state of the GC's result registers."""

    record_id: str
    status: str
    snapshot: GcSnapshot
    received_time_pc: datetime
    settings: GcSettings
    code_names: CodeNames
    confirmed_time_pc: datetime | None = None
    injection_time_pc: datetime | None = None
    gc_pc_clock_offset_s: float | None = None
    clock_offset_source: str = "none"
    #: FE and carbon balance, added by the driver once the record is final.
    analysis: dict[str, Any] | None = None

    @property
    def run_number(self) -> int | None:
        return self.snapshot.run_number

    @property
    def injection_time_gc(self) -> datetime | None:
        return self.snapshot.injection_time_gc

    @property
    def sample_time_pc(self) -> datetime | None:
        if self.injection_time_pc is None:
            return None
        return self.injection_time_pc - timedelta(seconds=self.settings.transit_delay_s)

    def peak_rows(self) -> list[dict[str, Any]]:
        rows = []
        for peak in self.snapshot.peaks():
            slot = self.settings.slot(peak.channel, peak.peak_number) or PeakSlot(
                peak.channel, peak.peak_number, f"Ch{peak.channel} peak {peak.peak_number}", enabled=False)
            rows.append({
                "slot": slot.key, "channel": peak.channel, "peak": peak.peak_number, "label": slot.label,
                "enabled": slot.enabled, "amount": peak.amount, "amount_units": slot.amount_unit,
                "rt_s": peak.rt_s, "area": peak.area, "height": peak.height, "detected": peak.detected,
                "rt_window_s": [slot.rt_min_s, slot.rt_max_s] if slot.has_window else None,
                "rt_in_window": rt_in_window(slot, peak),
            })
        return rows

    def to_dict(self) -> dict[str, Any]:
        snap = self.snapshot
        sample_type = snap.get_int(codes.SAMPLE_TYPE)
        status_code = snap.get_int(codes.CALIBRATION_STATUS)
        level = snap.get_int(codes.CALIBRATION_LEVEL)
        live = snap.live_fields()
        return {
            "record_id": self.record_id, "status": self.status, "run_number": self.run_number,
            "injection_time_gc": _iso(self.injection_time_gc),
            "received_time_pc": _iso(self.received_time_pc),
            "confirmed_time_pc": _iso(self.confirmed_time_pc),
            "gc_pc_clock_offset_s": self.gc_pc_clock_offset_s,
            "clock_offset_source": self.clock_offset_source,
            "injection_time_pc": _iso(self.injection_time_pc),
            "transit_delay_s": self.settings.transit_delay_s,
            "sample_time_pc": _iso(self.sample_time_pc),
            "sample_type": sample_type, "sample_type_name": self.code_names.name("sample_type", sample_type),
            "peaks": self.peak_rows(),
            "sum_of_concentrations": snap.mainboard_fields((codes.SUM_OF_CONCENTRATIONS,)).get(
                "sum_of_concentrations"),
            "unknown_peaks": snap.get_int(codes.UNKNOWN_PEAKS),
            "calibration_status": status_code,
            "calibration_status_name": self.code_names.name("calibration_status", status_code),
            "calibration_level": level,
            "calibration_level_name": self.code_names.name("calibration_level", level),
            # Conditions when the record was last updated (saved or confirmed).
            "conditions": live,
            "error_number": live.get("error_number"), "error_flag": live.get("error_flag"),
            "overall_alarm": live.get("overall_alarm"), "calibration_alarm": live.get("calibration_alarm"),
            "raw_registers_hex": snap.raw_hex,
            "map_name": snap.register_map.name, "map_sha256": snap.register_map.sha256,
            "settings_version": self.settings.version,
            "analysis": self.analysis,
        }


def rt_in_window(slot: PeakSlot, peak: PeakValues) -> bool | None:
    if not slot.has_window or not peak.detected or peak.rt_s is None:
        return None
    return slot.rt_min_s <= peak.rt_s <= slot.rt_max_s


@dataclass(slots=True)
class TrackerUpdate:
    #: Records saved or changed by this poll, in the order they changed.
    records: list[GcRunRecord] = field(default_factory=list)
    events: list[GcEvent] = field(default_factory=list)
    health: list[dict[str, Any]] = field(default_factory=list)

    def extend(self, other: "TrackerUpdate") -> None:
        self.records.extend(other.records)
        self.events.extend(other.events)
        self.health.extend(other.health)


class RunTracker:
    def __init__(self, settings: GcSettings, *, gc_timezone: tzinfo | None = None) -> None:
        self.settings = settings
        self.code_names = CodeNames(settings.code_names)
        #: The GC's clock is read as this zone; None = the PC's local zone.
        self._gc_timezone = gc_timezone
        self._previous: GcSnapshot | None = None
        self._pending: GcRunRecord | None = None
        self._unchanged_polls = 0
        self.baseline: GcRunRecord | None = None
        self.latest_confirmed: GcRunRecord | None = None
        self._reference: GcRunRecord | None = None  # Last confirmed, else the baseline
        self._offsets: deque[float] = deque(maxlen=OFFSET_HISTORY)
        self._run_starts: list[float] = []  # PC epoch estimates during the current run
        self._completed_run_start: float | None = None
        self._previous_running_time: int | None = None
        self._active_conditions: dict[str, str] = {}
        self._sequence_state: int | None = None
        self._automation_since: datetime | None = None
        self._stale_warned = False
        self.last_confirmed_at: datetime | None = None

    def update_settings(self, settings: GcSettings) -> None:
        self.settings = settings
        self.code_names = CodeNames(settings.code_names)

    @property
    def pending(self) -> GcRunRecord | None:
        return self._pending

    @property
    def clock_offset_s(self) -> float | None:
        return statistics.median(self._offsets) if self._offsets else None

    def feed(self, snap: GcSnapshot) -> TrackerUpdate:
        update = TrackerUpdate()
        self._observe_running_time(snap)
        if self._previous is None:
            self._start(snap, update)
        else:
            self._track_results(snap, update)
        self._check_conditions(snap, update)
        self._check_sequence(snap, update)
        self._previous = snap
        return update

    def finish(self, now: datetime) -> TrackerUpdate:
        """Monitoring stopped: a still-pending record can no longer be confirmed."""
        update = TrackerUpdate()
        if self._pending is not None:
            self._pending.status = UNCONFIRMED
            update.records.append(self._pending)
            self._pending = None
        self._previous = None  # The next poll after a reconnect is compared afresh
        return update

    def resume(self, snap: GcSnapshot) -> TrackerUpdate:
        """First poll after a reconnect: compare with what was known, not a new startup."""
        if self._reference is None:
            return self.feed(snap)
        self._previous = self._reference.snapshot
        return self.feed(snap)

    # -- results -----------------------------------------------------------

    def _new_record(self, snap: GcSnapshot, status: str) -> GcRunRecord:
        record = GcRunRecord(uuid.uuid4().hex[:12], status, snap, snap.read_at, self.settings, self.code_names)
        self._apply_clock(record, measured=None)
        return record

    def _start(self, snap: GcSnapshot, update: TrackerUpdate) -> None:
        record = self._new_record(snap, PRESENT_AT_STARTUP)
        self.baseline = self._reference = record
        self.last_confirmed_at = snap.read_at
        update.records.append(record)
        update.health.append(self._health_row(snap, "startup"))
        update.events.append(GcEvent(
            "startup_baseline",
            f"GC results present at startup: run {snap.run_number}, injected {_iso(snap.injection_time_gc)} "
            "(GC clock); recorded as present_at_startup, not as a new run.",
            EventSeverity.INFO, snap.read_at, snap.run_number))

    def _track_results(self, snap: GcSnapshot, update: TrackerUpdate) -> None:
        signature = snap.result_signature
        if signature != self._previous.result_signature:
            if self._pending is not None:
                self._pending.status = TRANSIENT
                update.records.append(self._pending)
                self._pending = None
            if self._reference is not None and signature == self._reference.snapshot.result_signature:
                return  # Back to the results already confirmed: not a new run
            self._pending = self._new_record(snap, PENDING)
            self._unchanged_polls = 0
            update.records.append(self._pending)
            return
        if self._pending is None:
            return
        self._unchanged_polls += 1
        if self._unchanged_polls >= self.settings.confirmation_polls:
            self._confirm(snap, update)

    def _confirm(self, snap: GcSnapshot, update: TrackerUpdate) -> None:
        record = self._pending
        assert record is not None
        self._pending = None
        # The result words are unchanged by definition; this poll's live words
        # give the conditions at confirmation.
        record.snapshot = snap
        record.settings, record.code_names = self.settings, self.code_names
        record.status = CONFIRMED
        record.confirmed_time_pc = snap.read_at
        self._apply_clock(record, measured=self._take_completed_run_start())
        update.records.append(record)
        update.health.append(self._health_row(snap, "run_confirmed", record.run_number))
        update.events.extend(self._confirmed_events(record))
        self._reference = self.latest_confirmed = record
        self.last_confirmed_at = snap.read_at
        self._stale_warned = False

    def _confirmed_events(self, record: GcRunRecord) -> list[GcEvent]:
        at, run = record.confirmed_time_pc or record.received_time_pc, record.run_number
        events = []
        previous = self._reference
        sample_type = record.snapshot.get_int(codes.SAMPLE_TYPE)
        events.append(GcEvent(
            "run_confirmed",
            f"GC run {run} confirmed ({self.code_names.name('sample_type', sample_type)}), "
            f"injected {_injection_text(record)}.",
            EventSeverity.INFO, at, run))
        if previous is not None and run is not None and previous.run_number is not None:
            step = run - previous.run_number
            if step > 1:
                events.append(GcEvent("runs_missed",
                    f"GC run number jumped from {previous.run_number} to {run}: {step - 1} run(s) missed "
                    "(not recorded here).", EventSeverity.WARNING, at, run))
            elif step < 0:
                events.append(GcEvent("counter_reset",
                    f"GC run number went back from {previous.run_number} to {run}: counter reset "
                    "(GC restarted or sequence restarted?).", EventSeverity.WARNING, at, run))
            elif step == 0:
                events.append(GcEvent("results_changed",
                    f"GC results changed without a new run number (still {run}): reprocessed?",
                    EventSeverity.WARNING, at, run))
        for row in record.peak_rows():
            if row["enabled"] and row["rt_in_window"] is False:
                low, high = row["rt_window_s"]
                events.append(GcEvent("rt_out_of_window",
                    f"Ch{row['channel']} peak {row['peak']} {row['label']!r} at {row['rt_s']:.1f} s, expected "
                    f"{low:g}-{high:g} s: peak table/method changed?", EventSeverity.WARNING, at, run))
        if sample_type in codes.CALIBRATION_SAMPLE_TYPES:
            events.append(GcEvent("calibration_run",
                f"GC run {run} is a {self.code_names.name('sample_type', sample_type)} run.",
                EventSeverity.INFO, at, run))
        if previous is not None:
            for parameter, table in ((codes.CALIBRATION_STATUS, "calibration_status"),
                                     (codes.CALIBRATION_LEVEL, "calibration_level")):
                before, now = previous.snapshot.get_int(parameter), record.snapshot.get_int(parameter)
                if before != now:
                    events.append(GcEvent("calibration_changed",
                        f"GC {table.replace('_', ' ')} changed from {self.code_names.name(table, before)} "
                        f"to {self.code_names.name(table, now)} (raw {before} -> {now}).",
                        EventSeverity.WARNING, at, run))
        return events

    # -- clock -------------------------------------------------------------

    def _observe_running_time(self, snap: GcSnapshot) -> None:
        running = snap.get_int(codes.RUNNING_TIME)
        previous = self._previous_running_time
        if running is not None and running > 0:
            if previous is not None and running < previous:
                self._end_run()  # A new run began before a 0 was seen
            self._run_starts.append(snap.read_at.timestamp() - running)
        elif previous:
            self._end_run()
        self._previous_running_time = running

    def _end_run(self) -> None:
        if self._run_starts:
            self._completed_run_start = statistics.median(self._run_starts)
        self._run_starts = []

    def _take_completed_run_start(self) -> float | None:
        start, self._completed_run_start = self._completed_run_start, None
        return start

    def _gc_epoch(self, moment: datetime) -> float:
        return moment.replace(tzinfo=self._gc_timezone).timestamp() if self._gc_timezone else moment.timestamp()

    def _apply_clock(self, record: GcRunRecord, measured: float | None) -> None:
        injection = record.injection_time_gc
        if injection is None:
            return
        gc_epoch = self._gc_epoch(injection)
        if measured is not None:
            self._offsets.append(gc_epoch - measured)
        offset, source = self.clock_offset_s, "running_time"
        if offset is None and self.settings.method_run_time_s > 0 and record.status == CONFIRMED:
            # No run watched yet: assume it ended when its results appeared.
            start = record.received_time_pc.timestamp() - self.settings.method_run_time_s
            offset, source = gc_epoch - start, "method_run_time"
        if offset is None:
            offset, source = 0.0, "assumed_zero"
        record.gc_pc_clock_offset_s = round(offset, 3)
        record.clock_offset_source = source
        record.injection_time_pc = datetime.fromtimestamp(gc_epoch - offset, tz=record.received_time_pc.tzinfo)

    # -- live conditions -----------------------------------------------------

    def _conditions(self, snap: GcSnapshot) -> dict[str, tuple[str, EventSeverity]]:
        active = {}
        for parameter, name in ((codes.ERROR_FLAG, "error flag"), (codes.OVERALL_ALARM, "overall alarm"),
                                (codes.CALIBRATION_ALARM, "calibration alarm")):
            if snap.get_int(parameter) == 1:
                active[name] = (f"GC {name} set", EventSeverity.ERROR if parameter == codes.ERROR_FLAG
                                else EventSeverity.WARNING)
        error = snap.get_int(codes.ERROR_NUMBER)
        if error:
            active[f"error {error}"] = (f"GC reports error number {error}", EventSeverity.ERROR)
        state = snap.get_int(codes.INSTRUMENT_STATE)
        if state in codes.FAULT_STATES:
            active[f"state {state}"] = (f"GC instrument state: {self.code_names.name('instrument_state', state)}",
                                        EventSeverity.ERROR if state != 6 else EventSeverity.WARNING)
        return active

    def _check_conditions(self, snap: GcSnapshot, update: TrackerUpdate) -> None:
        active = self._conditions(snap)
        changed = False
        for key, (message, severity) in active.items():
            if key not in self._active_conditions:
                update.events.append(GcEvent("alarm", message + ".", severity, snap.read_at, snap.run_number))
                changed = True
        for key, message in self._active_conditions.items():
            if key not in active:
                update.events.append(GcEvent("alarm_cleared", message + " cleared.", EventSeverity.INFO,
                                             snap.read_at, snap.run_number))
                changed = True
        self._active_conditions = {key: message for key, (message, _severity) in active.items()}
        if changed and self._previous is not None:
            update.health.append(self._health_row(snap, "alarm_change"))

    def _check_sequence(self, snap: GcSnapshot, update: TrackerUpdate) -> None:
        sequence = snap.get_int(codes.SEQUENCE_STATE)
        if sequence != self._sequence_state:
            if self._sequence_state is not None:
                update.events.append(GcEvent("sequence_state",
                    f"GC sequence state: {self.code_names.name('sequence_state', self._sequence_state)} -> "
                    f"{self.code_names.name('sequence_state', sequence)}.", EventSeverity.INFO, snap.read_at))
            self._automation_since = snap.read_at if sequence == codes.AUTOMATION else None
            self._stale_warned = False
            self._sequence_state = sequence
        if sequence != codes.AUTOMATION or self._stale_warned:
            return
        since = max(filter(None, (self.last_confirmed_at, self._automation_since)))
        quiet = (snap.read_at - since).total_seconds()
        if quiet > self.settings.stale_after_s:
            self._stale_warned = True
            update.events.append(GcEvent("stale_results",
                f"GC is in automation but no new run has been confirmed for {quiet:.0f} s "
                f"(expected within {self.settings.stale_after_s:g} s).", EventSeverity.WARNING,
                snap.read_at, snap.run_number))

    def _health_row(self, snap: GcSnapshot, reason: str, run_number: int | None = None) -> dict[str, Any]:
        live = snap.live_fields()
        state, sequence = live.get("instrument_state"), live.get("sequence_state")
        return {"timestamp": _iso(snap.read_at), "reason": reason, "run_number": run_number,
                "instrument_state_name": self.code_names.name("instrument_state", state),
                "sequence_state_name": self.code_names.name("sequence_state", sequence),
                **live, "map_name": snap.register_map.name, "map_sha256": snap.register_map.sha256}


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def _injection_text(record: GcRunRecord) -> str:
    if record.injection_time_pc is not None:
        return f"{record.injection_time_pc.astimezone():%Y-%m-%d %H:%M:%S} (PC clock)"
    return "at an unreadable time"

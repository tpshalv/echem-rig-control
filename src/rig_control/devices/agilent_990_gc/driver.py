"""Agilent 990 Micro GC, read only, over Modbus TCP.

Each poll reads the whole register map in one request, decodes it, feeds
the run tracker, saves what changed (runs, health, events) and returns
channels for the shared dashboard and recording. The UI reads
``status_snapshot()``, a cached copy that never touches the network.

The link looks after itself: a failed read closes the connection and the
next polls reconnect with backoff (2 s doubling to 60 s), however long the
GC is off or unplugged. The polling service's own reconnect gives up after
a few attempts, which suits instruments whose reconnect changes the rig;
the GC is only read, so it never gives up.
"""

import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from time import monotonic
from typing import Any

from rig_control.devices.agilent_990_gc import codes
from rig_control.devices.agilent_990_gc.analysis import co_h2_split, concentration_ppm
from rig_control.devices.agilent_990_gc.configuration import GcConfiguration, GcSettings, load_settings
from rig_control.devices.agilent_990_gc.modbus import InputRegisterSource
from rig_control.devices.agilent_990_gc.register_map import RegisterMap, load_register_map
from rig_control.devices.agilent_990_gc.snapshot import GcSnapshot
from rig_control.devices.agilent_990_gc.store import GcDataStore
from rig_control.devices.agilent_990_gc.tracker import (
    CONFIRMED, PRESENT_AT_STARTUP, GcEvent, GcRunRecord, RunTracker, TrackerUpdate,
)
from rig_control.devices.base import Device
from rig_control.devices.measurement_source import DeviceMeasurement, MeasurementSource
from rig_control.models import DeviceStatus, Event, EventSeverity, EventSink, Measurement


CONNECTED, STALE, DISCONNECTED, NOT_STARTED = "connected", "stale", "disconnected", "not started"
RECENT_EVENTS = 200

#: Live channels: (channel, parameter, analytical channel, unit).
_LIVE_CHANNELS = (
    ("instrument_state", codes.INSTRUMENT_STATE, 0, ""),
    ("sequence_state", codes.SEQUENCE_STATE, 0, ""),
    ("running_time", codes.RUNNING_TIME, 0, "s"),
    ("cabinet_temperature", codes.CABINET_TEMPERATURE, 0, "degC"),
    ("ambient_pressure", codes.AMBIENT_PRESSURE, 0, "kPa"),
    ("ch1_column_temperature", codes.COLUMN_TEMPERATURE, 1, "degC"),
    ("ch2_column_temperature", codes.COLUMN_TEMPERATURE, 2, "degC"),
    ("ch1_column_pressure", codes.COLUMN_PRESSURE, 1, "Pa"),
    ("ch2_column_pressure", codes.COLUMN_PRESSURE, 2, "Pa"),
    ("ch1_injector_temperature", codes.INJECTOR_TEMPERATURE, 1, "degC"),
    ("ch2_injector_temperature", codes.INJECTOR_TEMPERATURE, 2, "degC"),
    ("error_number", codes.ERROR_NUMBER, 0, ""),
    ("overall_alarm", codes.OVERALL_ALARM, 0, ""),
)


LIVE_CHANNELS = frozenset(row[0] for row in _LIVE_CHANNELS)


def channel_name(label: str) -> str:
    """'Composite (air)' -> 'composite_air', for result channel names."""
    label = label.translate(str.maketrans("₀₁₂₃₄₅₆₇₈₉", "0123456789"))
    return re.sub(r"[^0-9a-z]+", "_", label.casefold()).strip("_") or "peak"


def analysis_channels(analysis: dict[str, Any] | None) -> list[tuple[str, float, str]]:
    """(channel, value, unit) of a run's FE and carbon balance that could be calculated."""
    if not analysis or "gases" not in analysis:
        return []
    found = []
    for label, gas in analysis["gases"].items():
        if gas.get("fe_percent") is not None:
            found.append((f"{channel_name(label)}_fe", gas["fe_percent"], "%"))
    if analysis.get("total_fe_percent") is not None:
        found.append(("total_fe", analysis["total_fe_percent"], "%"))
    split = co_h2_split(analysis)
    if split is not None:
        co, h2 = split
        found.extend((("co_normalized", co, "%"), ("h2_normalized", h2, "%")))
        if h2 > 0:
            found.append(("co_h2_ratio", co / h2, "ratio"))
    balance = analysis.get("carbon_balance") or {}
    for label, gas in balance.get("gases", {}).items():
        if gas.get("percent_of_co2_in") is not None:
            found.append((f"{channel_name(label)}_percent_of_co2_in", gas["percent_of_co2_in"], "%"))
        if gas.get("spc_percent") is not None:
            found.append((f"{channel_name(label)}_spc", gas["spc_percent"], "%"))
    for key, channel in (("single_pass_conversion_percent", "spc"), ("co2_depletion_percent", "co2_depletion"),
                         ("carbon_accounted_percent", "carbon_accounted"),
                         ("outlet_to_inlet_flow_percent", "outlet_to_inlet_flow")):
        if balance.get(key) is not None:
            found.append((channel, balance[key], "%"))
    return found


@dataclass(frozen=True, slots=True)
class GcStatus:
    """What the GC panel shows; built by the polling worker, read by the UI."""

    connection: str = NOT_STARTED
    last_read_at: datetime | None = None
    last_error: str = ""
    live: dict[str, Any] = field(default_factory=dict)
    instrument_state_name: str = ""
    sequence_state_name: str = ""
    method_run_time_s: float = 0.0
    latest_confirmed: dict[str, Any] | None = None
    last_confirmed_at: datetime | None = None
    pending_record: bool = False
    recent_events: tuple[GcEvent, ...] = ()
    map_name: str = ""
    map_sha256: str = ""
    settings_version: str = ""
    clock_offset_s: float | None = None
    source: str = ""


class Agilent990Gc(Device, MeasurementSource):
    """Results, live state and run records from an Agilent 990 Micro GC."""

    def __init__(self, configuration: GcConfiguration, source: InputRegisterSource, *,
                 store: GcDataStore | None = None, event_sink: EventSink | None = None,
                 poll_interval_seconds: float = 2.0,
                 settings_loader: Callable[[], GcSettings] | None = None,
                 map_loader: Callable[[], RegisterMap] | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                 seconds: Callable[[], float] = monotonic,
                 gc_timezone=None) -> None:
        self.configuration = configuration
        self._source = source
        self._store = store
        self._event_sink = event_sink
        self._poll_interval = poll_interval_seconds
        self._load_settings = settings_loader or (lambda: load_settings(configuration.resolved_settings_path))
        self._load_map = map_loader or (lambda: load_register_map(configuration.wmod_path))
        self._clock, self._seconds = clock, seconds
        self._gc_timezone = gc_timezone
        self._lock = RLock()
        self._status = DeviceStatus.DISCONNECTED
        self._wanted = False
        self._map: RegisterMap | None = None
        self._settings: GcSettings | None = None
        self._tracker: RunTracker | None = None
        self._link_lost_at: datetime | None = None
        self._retry_delay = 2.0
        self._next_attempt = 0.0
        self._last_error = ""
        self._events: deque[GcEvent] = deque(maxlen=RECENT_EVENTS)
        self._status_snapshot = GcStatus(source=source.describe())
        self._last_snapshot: GcSnapshot | None = None
        self._never_connected = True
        #: (peak rows, sample time, settings) -> FE and carbon balance; set by the session.
        self._analysis: Callable[[list[dict[str, Any]], datetime | None, GcSettings], dict[str, Any]] | None = None

    # -- Device -----------------------------------------------------------

    @property
    def device_id(self) -> str:
        return self.configuration.device_id

    @property
    def status(self) -> DeviceStatus:
        return self._status

    @property
    def register_map(self) -> RegisterMap | None:
        return self._map

    @property
    def settings(self) -> GcSettings | None:
        return self._settings

    def attach_store(self, store: GcDataStore) -> None:
        """Where runs, health and events go; given by the application session."""
        with self._lock:
            self._store = store
            self._describe_to_store()

    def attach_analysis(self, analysis) -> None:
        """FE and carbon balance from the rig's flow and current, added to final records."""
        with self._lock:
            self._analysis = analysis

    def recording_summary(self) -> dict[str, Any]:
        """Map and settings in use, frozen into a recording's metadata."""
        with self._lock:
            return {"map_name": self._map.name if self._map else None,
                    "map_sha256": self._map.sha256 if self._map else None,
                    "settings_version": self._settings.version if self._settings else None,
                    "transit_delay_s": self._settings.transit_delay_s if self._settings else None,
                    "data_folder": "gc/"}

    def connect(self) -> None:
        with self._lock:
            self._status = DeviceStatus.CONNECTING
            try:
                self._load_configuration(initial=True)
            except Exception as error:
                self._status = DeviceStatus.FAULTED
                self._wanted = False
                self._last_error = f"{type(error).__name__}: {error}"
                self._publish_status()
                raise RuntimeError(f"GC {self.device_id!r} cannot start: {self._last_error}") from error
            self._wanted = True
            try:
                self._open_link()
                self._process(self._read_snapshot(), resuming=self._tracker is not None)
            except Exception as error:
                # Keep trying from the polls: the GC may simply be off for now.
                self._link_failed(error, announce=False)
                raise RuntimeError(f"GC {self.device_id!r} did not answer ({self._source.describe()}): "
                                   f"{type(error).__name__}: {error}. Retrying while monitoring.") from error
            self._never_connected = False
            self._status = DeviceStatus.READY

    def disconnect(self) -> None:
        with self._lock:
            self._wanted = False
            try:
                if self._tracker is not None:
                    self._save(self._tracker.finish(self._clock()))
            finally:
                self._source.close()
                self._status = DeviceStatus.DISCONNECTED
                self._publish_status()

    def finalize_summary(self, directory: Path | None = None) -> tuple[str, ...]:
        """Write the active run summary on demand, normally when recording stops."""
        if self._store is None:
            return ("GC storage is unavailable",)
        return tuple(self._store.write_summary(directory))

    def pending_timeout_s(self, status: GcStatus) -> float:
        """Bound the wait for the current method and stable result polls."""
        remaining = 0.0
        if status.live.get("instrument_state") == codes.RUNNING_STATE or status.live.get("running_time_s"):
            remaining = max(0, (status.method_run_time_s or 180) - (status.live.get("running_time_s") or 0))
        polls = self._settings.confirmation_polls if self._settings else 3
        return min(300.0, remaining + (polls + 3) * self._poll_interval + 5.0)

    # -- polling ------------------------------------------------------------

    def read_measurements(self) -> tuple[DeviceMeasurement, ...]:
        with self._lock:
            if not self._wanted:
                raise RuntimeError(f"GC {self.device_id!r} is not connected")
            if not self._source.is_open:
                wait = self._next_attempt - self._seconds()
                if wait > 0:
                    raise ConnectionError(f"GC link down ({self._last_error}); next attempt in {wait:.0f} s")
                try:
                    self._open_link()
                    self._reload_map_if_changed()
                except Exception as error:
                    self._link_failed(error)
                    raise ConnectionError(f"GC reconnect failed: {self._last_error}") from error
            try:
                snapshot = self._read_snapshot()
            except Exception as error:
                self._link_failed(error)
                raise ConnectionError(f"GC read failed: {self._last_error}") from error
            if self._link_lost_at is not None:
                down = (self._clock() - self._link_lost_at).total_seconds()
                self._link_lost_at = None
                message = ("GC connected." if self._never_connected
                           else f"GC connection restored after {down:.0f} s.")
                self._emit(GcEvent("connection_restored", message, EventSeverity.INFO, self._clock()))
            self._never_connected = False
            self._status = DeviceStatus.READY
            return self._process(snapshot)

    def _open_link(self) -> None:
        self._source.open()
        self._retry_delay = 2.0

    def _read_snapshot(self) -> GcSnapshot:
        assert self._map is not None
        registers = self._source.read_input_registers(self._map.start, self._map.count)
        return GcSnapshot.decode(self._map, registers, self._clock())

    def _link_failed(self, error: Exception, *, announce: bool = True) -> None:
        self._source.close()
        self._last_error = f"{type(error).__name__}: {error}"
        self._next_attempt = self._seconds() + self._retry_delay
        self._retry_delay = min(self._retry_delay * 2, 60.0)
        self._status = DeviceStatus.DEGRADED
        if self._link_lost_at is None:
            self._link_lost_at = self._clock()
            if announce:
                self._emit(GcEvent("connection_lost", f"GC connection lost: {self._last_error}. Retrying.",
                                   EventSeverity.WARNING, self._link_lost_at))
        self._publish_status()

    def _process(self, snapshot: GcSnapshot, *, resuming: bool = False) -> tuple[DeviceMeasurement, ...]:
        assert self._tracker is not None
        update = self._tracker.resume(snapshot) if resuming else self._tracker.feed(snapshot)
        self._save(update)
        self._last_snapshot = snapshot
        self._publish_status()
        return self._measurements(snapshot, [r for r in update.records if r.status == CONFIRMED])

    def _analyse(self, records: list[GcRunRecord]) -> None:
        if self._analysis is None:
            return
        for record in records:
            if record.status not in (CONFIRMED, PRESENT_AT_STARTUP) or record.analysis is not None:
                continue
            try:
                record.analysis = self._analysis(record.peak_rows(), record.sample_time_pc, record.settings)
            except Exception as error:  # noqa: BLE001 - the raw record is still saved
                record.analysis = {"error": f"{type(error).__name__}: {error}"}
                self._notify(Event(self.device_id, f"GC run {record.run_number}: FE/carbon balance failed: "
                                   f"{record.analysis['error']}", EventSeverity.WARNING))

    def _save(self, update: TrackerUpdate) -> None:
        self._analyse(update.records)
        for event in update.events:
            self._emit(event, store=False)
        if self._store is not None:
            for problem in self._store.write(update.records, update.events, update.health):
                self._notify(Event(self.device_id, f"GC data could not be saved to {problem}",
                                   EventSeverity.ERROR))

    def _emit(self, event: GcEvent, *, store: bool = True) -> None:
        self._events.append(event)
        if store and self._store is not None:
            for problem in self._store.write(events=(event,)):
                self._notify(Event(self.device_id, f"GC event could not be saved to {problem}",
                                   EventSeverity.ERROR))
        self._notify(Event(self.device_id, event.message, event.severity, event.timestamp))

    def _notify(self, event: Event) -> None:
        if self._event_sink is None:
            return
        try:
            self._event_sink(event, None)
        except Exception:  # noqa: BLE001 - a failing log must not stop the GC being read
            pass

    def _measurements(self, snapshot: GcSnapshot, confirmed: list[GcRunRecord]) -> tuple[DeviceMeasurement, ...]:
        at = snapshot.read_at
        readings = []
        for channel, parameter, analytical, unit in _LIVE_CHANNELS:
            value = snapshot.get(parameter, analytical)
            if value is not None and value == value:  # Skip NaN
                readings.append(DeviceMeasurement(channel, Measurement(float(value), unit, at)))
        for record in confirmed[-1:]:
            # Results appear once, when the run is confirmed: one row per run in
            # the shared journal. The GC run files carry the injection time.
            # Analytical values are indexed by injection time.  Live instrument
            # state above remains indexed by the time it was read.
            result_at = record.injection_time_pc or record.sample_time_pc or at
            readings.append(DeviceMeasurement("run_number", Measurement(float(record.run_number or 0), "", result_at)))
            for row in record.peak_rows():
                if not row["enabled"]:
                    continue
                name = channel_name(row["label"])
                readings.append(DeviceMeasurement(f"{name}_detected", Measurement(float(row["detected"]), "", result_at)))
                for metric, unit in (("area", "GC area units"), ("height", "counts"), ("rt", "s")):
                    value = row.get("rt_s" if metric == "rt" else metric)
                    if not row["detected"] and metric != "rt":
                        value = 0.0
                    if value is not None:
                        readings.append(DeviceMeasurement(f"{name}_{metric}", Measurement(float(value), unit, result_at)))
                ppm = concentration_ppm(row)
                if ppm is not None:
                    readings.append(DeviceMeasurement(f"{name}_amount", Measurement(ppm, "ppm", result_at)))
            readings.extend(DeviceMeasurement(channel, Measurement(value, unit, result_at))
                            for channel, value, unit in analysis_channels(record.analysis))
        return tuple(readings)

    # -- configuration --------------------------------------------------------

    def _load_configuration(self, *, initial: bool) -> None:
        register_map = self._load_map()
        settings = self._load_settings()
        if self._map is not None and register_map.sha256 != self._map.sha256:
            self._emit(GcEvent("map_changed",
                               f"GC register map changed: {self._map.name} ({self._map.hash8}) -> "
                               f"{register_map.name} ({register_map.hash8}).", EventSeverity.WARNING, self._clock()))
        self._map = register_map
        self._apply_settings(settings, announce=not initial)

    def _reload_map_if_changed(self) -> None:
        try:
            register_map = self._load_map()
        except Exception as error:  # noqa: BLE001 - keep the map in use
            self._notify(Event(self.device_id, f"GC map file unreadable, keeping {self._map.name}: {error}",
                               EventSeverity.WARNING))
            return
        if self._map is None or register_map.sha256 != self._map.sha256:
            previous, self._map = self._map, register_map
            self._emit(GcEvent("map_changed",
                               f"GC register map changed: {previous.name if previous else 'none'} -> "
                               f"{register_map.name} ({register_map.hash8}).", EventSeverity.WARNING, self._clock()))
            self._describe_to_store()

    def apply_settings(self, settings: GcSettings) -> None:
        """New labels, windows, delays from the Settings page, without reconnecting."""
        with self._lock:
            self._apply_settings(settings, announce=True)
            self._publish_status()

    def _apply_settings(self, settings: GcSettings, *, announce: bool) -> None:
        changed = self._settings is not None and settings.version != self._settings.version
        self._settings = settings
        if self._tracker is None:
            self._tracker = RunTracker(settings, gc_timezone=self._gc_timezone)
        else:
            self._tracker.update_settings(settings)
        self._describe_to_store()
        window = self._poll_interval * settings.confirmation_polls
        if window < 3.0:
            # The GC posts the run number about 1 s before the results; a shorter
            # window could confirm the half-updated state.
            self._emit(GcEvent("settings_warning",
                               f"Confirmation takes only {window:g} s ({settings.confirmation_polls} polls x "
                               f"{self._poll_interval:g} s); allow at least 3 s so a run is not confirmed "
                               "between its run number and its results.", EventSeverity.WARNING, self._clock()))
        if announce and changed:
            self._emit(GcEvent("settings_changed", f"GC settings changed (version {settings.version}).",
                               EventSeverity.INFO, self._clock()))

    def _describe_to_store(self) -> None:
        if self._store is None or self._map is None or self._settings is None:
            return
        self._store.set_metadata({
            "device_id": self.device_id, "map": self._map.describe(), "settings": self._settings.describe(),
            "code_names": self._tracker.code_names.as_dict() if self._tracker else {},
            "connection": {"source": self._source.describe(), "read": "input registers (FC4) only, one "
                           f"request of {self._map.count} registers"},
            "decoding": {"float": "CDAB (low word first)", "int32": "ABCD (high word first)",
                         "int16": "signed", "addresses": "0-based, no shift"},
        })

    # -- status for the UI ------------------------------------------------------

    def _publish_status(self) -> None:
        tracker, snapshot = self._tracker, self._last_snapshot
        names = tracker.code_names if tracker else None
        live = snapshot.live_fields() if snapshot else {}
        connection = (CONNECTED if self._wanted and self._source.is_open and self._link_lost_at is None
                      else DISCONNECTED if self._wanted or self._map is not None else NOT_STARTED)
        latest = tracker.latest_confirmed if tracker else None
        self._status_snapshot = GcStatus(
            connection=connection,
            last_read_at=snapshot.read_at if snapshot else None,
            last_error=self._last_error,
            live=live,
            instrument_state_name=names.name("instrument_state", live.get("instrument_state")) if names else "",
            sequence_state_name=names.name("sequence_state", live.get("sequence_state")) if names else "",
            method_run_time_s=self._settings.method_run_time_s if self._settings else 0.0,
            latest_confirmed=latest.to_dict() if latest else None,
            last_confirmed_at=latest.confirmed_time_pc if latest else None,
            pending_record=bool(tracker and tracker.pending),
            recent_events=tuple(self._events),
            map_name=self._map.name if self._map else "",
            map_sha256=self._map.sha256 if self._map else "",
            settings_version=self._settings.version if self._settings else "",
            clock_offset_s=tracker.clock_offset_s if tracker else None,
            source=self._source.describe(),
        )

    def status_snapshot(self, now: datetime | None = None) -> GcStatus:
        """Latest status; 'stale' when connected but no read for 3 poll intervals."""
        status = self._status_snapshot
        if status.connection == CONNECTED and status.last_read_at is not None:
            age = ((now or self._clock()) - status.last_read_at).total_seconds()
            if age > 3 * self._poll_interval:
                return GcStatus(**{**{f: getattr(status, f) for f in GcStatus.__dataclass_fields__},
                                   "connection": STALE})
        return status

    def latest_records(self) -> dict[str, Any] | None:
        """The latest confirmed run, for calculations that use other instruments too."""
        return self._status_snapshot.latest_confirmed

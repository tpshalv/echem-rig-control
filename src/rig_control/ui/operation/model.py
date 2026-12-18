from rig_control.devices.pressure_controller import PressureController
from rig_control.calibrated_channels import CURRENT_DENSITY_CHANNEL
from rig_control.cell_area import CellArea, CellAreaMissing, DENSITY_UNIT
from rig_control.display_units import DisplayUnits, Quantity, convert
from array import array
from bisect import bisect_left
from collections import deque
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from math import floor
from pathlib import Path
import json
from queue import Empty
from traceback import format_exc

from rig_control.data.annotations import (
    Annotation,
    AnnotationRecord,
    RunReview,
    append_run_review,
    deleted_annotation,
    edited_annotation,
    latest_run_review,
    new_annotation,
    read_annotations,
    resolve_annotations,
)
from rig_control.data.electrolysers import ELECTROLYSER_METADATA_KEY, load_electrolyser, run_folder
from rig_control.data.experiment import ExperimentMetadata
from rig_control.data.graph_data_export import GraphDataChannel, write_graph_data
from rig_control.data.recording_policy import (
    RecordingPolicy, default_mode, load_policy, save_policy,
)
from rig_control.data.experiment_naming import (
    existing_recording,
    make_experiment_id,
    remove_recording,
)
from rig_control.devices.manager import DeviceManager
from rig_control.experiment_recording import ExperimentRecorder
from rig_control.flow.indicator import SOURCE as EXCESS_FLOW_SOURCE, STATE_EXCESS, STATE_EXCESS_AND_FE
from rig_control.devices.atlas_ezo_hum.driver import AtlasEzoHum
from rig_control.devices.agilent_990_gc.driver import LIVE_CHANNELS, Agilent990Gc
from rig_control.devices.sensirion_sht45.driver import SensirionSht45
from rig_control.devices.linear_calibration import Calibration
from rig_control.instrument_settings.calibration import (
    CalibrationService,
    HumidityCalibrationService,
    PumpCalibrationService,
)
from rig_control.models import Event, Measurement, Quality
from rig_control.polling import PollingService
from rig_control.power_supply_telemetry import state_label
from rig_control.control.commands import EnterDeviceSafeState
from rig_control.control.service import RigControlService
from rig_control.devices.mass_flow_controller import MassFlowController
from rig_control.devices.power_supply import PowerSupply, PowerSupplyOperatingMode
from rig_control.devices.esp32_controller import Esp32Controller
from rig_control.devices.lumel_re72 import LumelRe72
from rig_control.devices.ohaus_guardian_5000.driver import OhausGuardian5000
from rig_control.devices.pump import Pump, PumpDirection
from rig_control.devices.temperature_probe import TemperatureProbe
from rig_control.models import DeviceStatus
from rig_control.rig_profile import DeviceCapability, RigProfile
from rig_control.ui.manual_control.model import ManualControlViewModel
from rig_control.ui.manual_control.types import PowerSupplyManualSafety
from rig_control.recipes.execution import RecipeRunner


#: Not polled: drawn from the supply's current setpoint and the active area.
DENSITY_SETPOINT_HISTORY = "current_density_setpoint"


@dataclass(frozen=True, slots=True)
class OperationActionResult:
    succeeded: bool
    summary: str
    technical_details: str | None = None


@dataclass(frozen=True, slots=True)
class LiveMeasurementRow:
    device_id: str
    channel: str
    value: float
    unit: str
    quality: str
    timestamp: datetime


class _Samples:
    """Compact time-ordered (timestamp, value, quality code) storage."""

    __slots__ = ("times", "values", "qualities")

    def __init__(self) -> None:
        self.times = array("d")
        self.values = array("d")
        self.qualities = bytearray()

    def __len__(self) -> int:
        return len(self.times)

    def append(self, timestamp: float, value: float, quality: int) -> None:
        self.times.append(timestamp)
        self.values.append(value)
        self.qualities.append(quality)

    def drop_oldest(self, count: int) -> None:
        del self.times[:count]
        del self.values[:count]
        del self.qualities[:count]

    def nearest_index(self, timestamp: float) -> int | None:
        if not self.times:
            return None
        index = bisect_left(self.times, timestamp)
        candidates = [i for i in (index - 1, index) if 0 <= i < len(self.times)]
        return min(candidates, key=lambda i: abs(self.times[i] - timestamp))


def _extrema_in_order(samples: _Samples, start: int, stop: int) -> tuple[int, ...]:
    """Indices of the lowest and highest value in ``[start, stop)``, oldest first."""

    chunk = samples.values[start:stop]
    lowest = start + chunk.index(min(chunk))
    highest = start + chunk.index(max(chunk))
    if lowest == highest:
        return (lowest,)
    return (lowest, highest) if lowest < highest else (highest, lowest)


def _binned_indices(
    samples: _Samples,
    start: int,
    stop: int,
    bin_seconds: float,
) -> list[int]:
    """Min and max of each fixed-width time bin over ``[start, stop)``.

    Bins sit on an absolute time grid, so a refresh only changes the bins
    new readings land in instead of reshuffling the whole trace.
    """

    times = samples.times
    selected: list[int] = []
    index = start
    current_bin = floor(times[start] / bin_seconds)
    while index < stop:
        current_bin = max(current_bin, floor(times[index] / bin_seconds))
        end = bisect_left(times, (current_bin + 1) * bin_seconds, index, stop)
        end = max(end, index + 1)  # Guards against float rounding at an edge.
        selected.extend(_extrema_in_order(samples, index, end))
        index = end
        current_bin += 1
    return selected


class _ChannelHistory:
    """Bounded history for one live signal.

    Every reading from the last ``_RAW_SECONDS`` is kept as-is, which covers
    every fixed graph period at full detail. A second, fixed-size copy spans
    the whole run at an even resolution that halves whenever it fills, so a
    run of any length costs the same memory. Graph queries take the slice
    for the selected period and reduce it to the min and max of fixed-width
    time bins, so the point count never depends on which store was used.
    """

    # Full detail for "Last 8 hours"; longer periods draw their older part
    # from the thinned whole-run store.
    _RAW_SECONDS = 28_800
    _RAW_LIMIT = 100_000  # Backstop for very fast polling.
    _RUN_LIMIT = 10_000
    _TRIM_CHUNK = 1_024

    def __init__(self, recent_limit: int) -> None:
        self._recent_limit = recent_limit
        self._raw = _Samples()
        self._run = _Samples()
        # Readings per group feeding the whole-run store; 1 keeps them all.
        self._group_size = 1
        self._group: list[tuple[float, float, int]] = []
        self._qualities: list[str] = []
        self._quality_codes: dict[str, int] = {}
        self._identity: tuple[str, str, str] | None = None
        self._timezone = None
        self._first_time: float | None = None

    def append(self, row: LiveMeasurementRow) -> None:
        try:
            value = float(row.value)
        except (TypeError, ValueError):
            return  # Not something a graph can draw.
        timestamp = row.timestamp.timestamp()
        self._identity = (row.device_id, row.channel, row.unit)
        if self._first_time is None:
            self._first_time = timestamp
        self._timezone = row.timestamp.tzinfo
        quality = self._quality_codes.get(row.quality)
        if quality is None:
            quality = self._quality_codes[row.quality] = len(self._qualities)
            self._qualities.append(row.quality)

        if self._raw and timestamp < self._raw.times[-1]:
            # GC results arrive after the run but are deliberately timestamped
            # at injection. Keep those sparse analytical points in the trace.
            index = bisect_left(self._raw.times, timestamp)
            self._raw.times.insert(index, timestamp)
            self._raw.values.insert(index, value)
            self._raw.qualities.insert(index, quality)
            run_index = bisect_left(self._run.times, timestamp)
            self._run.times.insert(run_index, timestamp)
            self._run.values.insert(run_index, value)
            self._run.qualities.insert(run_index, quality)
            self._first_time = min(self._first_time, timestamp)
            return

        self._raw.append(timestamp, value, quality)
        self._trim_raw()
        self._append_to_run(timestamp, value, quality)

    def _trim_raw(self) -> None:
        times = self._raw.times
        expired = bisect_left(times, times[-1] - self._RAW_SECONDS)
        excess = max(expired, len(times) - self._RAW_LIMIT)
        if excess >= self._TRIM_CHUNK:
            self._raw.drop_oldest(excess)

    def _append_to_run(self, timestamp: float, value: float, quality: int) -> None:
        if self._group_size == 1:
            self._run.append(timestamp, value, quality)
        else:
            self._group.append((timestamp, value, quality))
            if len(self._group) >= self._group_size:
                lowest = min(self._group, key=lambda sample: sample[1])
                highest = max(self._group, key=lambda sample: sample[1])
                for sample in sorted({lowest, highest}):
                    self._run.append(*sample)
                self._group.clear()
        if len(self._run) >= self._RUN_LIMIT:
            self._halve_run()

    def _halve_run(self) -> None:
        """Keep the min and max of every four samples: half the points, same span."""

        old = self._run
        self._run = _Samples()
        for start in range(0, len(old), 4):
            for index in _extrema_in_order(old, start, min(start + 4, len(old))):
                self._run.append(
                    old.times[index], old.values[index], old.qualities[index]
                )
        # New readings must arrive at the density the halved store now has:
        # one sample per reading becomes two per four, then two per eight...
        self._group_size = 4 if self._group_size == 1 else self._group_size * 2

    def recent_rows(self) -> tuple[LiveMeasurementRow, ...]:
        count = min(self._recent_limit, len(self._raw))
        return tuple(
            self._row(self._raw, index)
            for index in range(len(self._raw) - count, len(self._raw))
        )

    def rows_for_period(
        self,
        seconds: int | None,
        limit: int = 500,
    ) -> tuple[LiveMeasurementRow, ...]:
        if not self._raw:
            return ()
        latest = self._raw.times[-1]
        run_start = self._first_time
        start = run_start if seconds is None else max(latest - seconds, run_start)
        # Size bins from the data actually shown: a 15-minute run in the
        # 8-hour view must not get 8-hour-wide bins.
        span = latest - start

        raw_start = self._raw.times[0]
        sources: list[tuple[_Samples, int, int]] = []
        if start < raw_start:
            # Older than the raw store: only the whole-run store has it.
            sources.append(
                (
                    self._run,
                    bisect_left(self._run.times, start),
                    bisect_left(self._run.times, raw_start),
                )
            )
        sources.append(
            (self._raw, bisect_left(self._raw.times, start), len(self._raw))
        )
        sources = [source for source in sources if source[2] > source[1]]

        if sum(stop - begin for _samples, begin, stop in sources) <= limit:
            return tuple(
                self._row(samples, index)
                for samples, begin, stop in sources
                for index in range(begin, stop)
            )

        # Two points per bin, one extra bin for grid alignment, one split at
        # the junction between stores, plus both endpoints keeps us in limit.
        bin_seconds = max(span, 1e-6) / max(1, (limit - 6) // 2)
        rows: list[LiveMeasurementRow] = []
        last = len(sources) - 1
        for position, (samples, begin, stop) in enumerate(sources):
            indices = _binned_indices(samples, begin, stop, bin_seconds)
            if position == 0:
                indices.insert(0, begin)
            if position == last:
                indices.append(stop - 1)
            rows.extend(
                self._row(samples, index) for index in dict.fromkeys(indices)
            )
        return tuple(rows)

    def period_copy(self, seconds: int | None) -> GraphDataChannel | None:
        """Every retained reading in the period, copied for saving elsewhere.

        Only array slices are copied here, so it is quick enough for the UI
        thread; turning them into rows is left to the writer.
        """
        if not self._raw or self._identity is None:
            return None
        latest = self._raw.times[-1]
        start = self._first_time if seconds is None else max(latest - seconds, self._first_time)
        raw_start = self._raw.times[0]
        run_begin = bisect_left(self._run.times, start)
        run_end = bisect_left(self._run.times, raw_start) if start < raw_start else run_begin
        raw_begin = bisect_left(self._raw.times, start)
        device_id, channel, unit = self._identity
        return GraphDataChannel(
            device_id=device_id,
            channel=channel,
            unit=unit,
            times=self._run.times[run_begin:run_end] + self._raw.times[raw_begin:],
            values=self._run.values[run_begin:run_end] + self._raw.values[raw_begin:],
            quality_codes=bytes(self._run.qualities[run_begin:run_end] + self._raw.qualities[raw_begin:]),
            quality_names=tuple(self._qualities),
            thinned_count=run_end - run_begin,
        )

    def nearest(self, timestamp: float) -> LiveMeasurementRow | None:
        """The retained reading closest in time; every candidate is a real reading."""

        candidates = [
            (samples, index)
            for samples in (self._raw, self._run)
            if (index := samples.nearest_index(timestamp)) is not None
        ]
        if not candidates:
            return None
        samples, index = min(
            candidates,
            key=lambda candidate: abs(candidate[0].times[candidate[1]] - timestamp),
        )
        return self._row(samples, index)

    def set_recent_limit(self, limit: int) -> None:
        self._recent_limit = limit

    def retained_count(self) -> int:
        return len(self._raw) + len(self._run) + len(self._group)

    def _row(self, samples: _Samples, index: int) -> LiveMeasurementRow:
        device_id, channel, unit = self._identity
        return LiveMeasurementRow(
            device_id=device_id,
            channel=channel,
            value=samples.values[index],
            unit=unit,
            quality=self._qualities[samples.qualities[index]],
            timestamp=datetime.fromtimestamp(samples.times[index], self._timezone),
        )


@dataclass(frozen=True, slots=True)
class RunReviewContext:
    """What the end-of-run review shows: the plan, what happened, any review so far."""

    directory: Path
    experiment_id: str
    start_notes: str
    annotations: tuple[Annotation, ...]
    review: RunReview | None


# A note may be placed at most this far ahead of the clock, to absorb the
# moment between capturing a time and saving it.
_ANNOTATION_CLOCK_SLACK = timedelta(seconds=5)


@dataclass(frozen=True, slots=True)
class RecordingChoice:
    """How one live channel is recorded, for the recorded-channels dialog."""

    device_id: str
    device_name: str
    channel: str
    channel_name: str
    mode: str
    default: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.device_id, self.channel)


@dataclass(frozen=True, slots=True)
class OperationChannelRow:
    """One measured or adjustable value shown on the Operation screen."""

    device_id: str
    device_name: str
    channel: str
    channel_name: str
    value: float | bool | str | None
    unit: str
    quality: str
    timestamp: datetime | None
    system: str
    writable: bool = False
    editor: str = "number"
    minimum: float | None = None
    maximum: float | None = None
    #: The same value as another quantity, shown beside it, e.g. "50 mA/cm²"
    #: beside a current or "250 mA" beside a density.
    equivalent: str = ""

    @property
    def key(self) -> tuple[str, str]:
        return (self.device_id, self.channel)


#: Editable rows whose typed value may carry a unit, by the quantity it is.
_ENTRY_QUANTITIES = {
    "setpoint": Quantity.FLOW,
    "pressure_setpoint_absolute": Quantity.PRESSURE,
    "current_limit": Quantity.CURRENT,
    "current_density_setpoint": Quantity.DENSITY,
}
#: Readings in amperes shown in the display current unit.
_CURRENT_CHANNELS = frozenset({"current", "current_limit"})


def _quantity_text(value: float, unit: str) -> str:
    return f"{value:.4g} {unit}"


class OperationViewModel:
    """GUI-independent coordination for monitoring and recording."""

    def __init__(
        self,
        device_manager: DeviceManager,
        polling_service: PollingService,
        experiment_recorder: ExperimentRecorder,
        control_service: RigControlService,
        *,
        profile_id: str,
        profile: RigProfile | None = None,
        history_limit: int = 120,
        event_limit: int = 1_000,
        power_supply_safety: PowerSupplyManualSafety | None = None,
        pump_calibration_service: CalibrationService | None = None,
        humidity_calibration_service: CalibrationService | None = None,
        display_units: DisplayUnits | None = None,
        recipe_runner: RecipeRunner | None = None,
        leak_check=None,
        excess_flow=None,
        cell_area: CellArea | None = None,
        recording_policy_path: Path | None = None,
    ) -> None:
        self._cell_area = cell_area or CellArea()
        #: Where the choice of recorded channels is kept; None: not offered.
        self.recording_policy_path = recording_policy_path
        self._validate_history_limit(history_limit)
        self._validate_event_limit(event_limit)
        self._device_manager = device_manager
        self._control_service = control_service
        self._display_units = display_units or DisplayUnits()
        self._polling_service = polling_service
        self._experiment_recorder = experiment_recorder
        self._pump_calibration_service = pump_calibration_service or PumpCalibrationService()
        self._humidity_calibration_service = (
            humidity_calibration_service or HumidityCalibrationService()
        )
        self.manual_control = ManualControlViewModel(
            device_manager,
            control_service,
            power_supply_safety=power_supply_safety,
        )
        self._profile_id = profile_id
        self._profile = profile
        self.recipe_runner = recipe_runner
        #: What manual changes do while a recipe runs: "blocked", "until_next"
        #: (until the recipe next sets that setting) or "pin" (for the rest of the run).
        self.override_mode = "blocked"
        self.manual_control.override_router = self._route_override
        self.leak_check = leak_check
        self.excess_flow = excess_flow
        self._measurements: dict[
            tuple[str, str], LiveMeasurementRow
        ] = {}
        self._history_limit = history_limit
        self._measurement_histories: dict[
            tuple[str, str], _ChannelHistory
        ] = {}
        self._warnings: dict[str, str] = {}
        self._events: deque[Event] = deque(maxlen=event_limit)
        self._annotation_records: list[AnnotationRecord] = []
        self._annotations: tuple[Annotation, ...] = ()

    @property
    def profile(self) -> RigProfile | None:
        """Active profile, used by the recipe editor for friendly device labels."""
        return self._profile

    @property
    def display_units(self) -> DisplayUnits:
        """Units the screens show and accept, e.g. mA for recipe currents."""
        return self._display_units

    @property
    def cell_area(self) -> CellArea:
        """The active area entered for this cell; shared with recipes and recording."""
        return self._cell_area

    def amps_for_density(self, density: float) -> float:
        return self._cell_area.amps_for(density)

    def parse_entry(self, row: "OperationChannelRow", text: str) -> float:
        """A typed value in the row's own unit; a unit typed after it wins (``250 mA``).

        A unit of another quantity, or one that could mean gauge pressure, is
        refused, so the number can never be taken in the wrong unit.
        """
        quantity = _ENTRY_QUANTITIES.get(row.channel)
        if quantity is None:
            return float(text)
        return self._display_units.read(text, quantity, row.unit, native_unit=row.unit)

    def amps_for_entry(self, row: "OperationChannelRow", value: float) -> float | None:
        """The amperes an entered current or density row value means; None for other rows."""
        if row.channel == "current_limit":
            return convert(value, self._display_units.current, "A", Quantity.CURRENT)
        if row.channel == "current_density_setpoint":
            return self.amps_for_density(convert(value, self._display_units.density, "mA/cm²", Quantity.DENSITY))
        return None

    def _current_equivalent(self, amps: float | None) -> str:
        """The density an amperes value is, at the entered area; empty without one."""
        density = None if amps is None else self._cell_area.density_for(amps)
        return "" if density is None else _quantity_text(*self._display_units.show_density(density))

    def _density_equivalent(self, ma_per_cm2: float | None) -> str:
        if ma_per_cm2 is None or self._cell_area.cm2 is None:
            return ""
        return _quantity_text(*self._display_units.show_current(self._cell_area.amps_for(ma_per_cm2)))

    def active_area_forgotten(self, electrolyser_id: str) -> bool:
        """No area, yet this looks like a real cell: one is named or a supply is on."""
        if self._cell_area.cm2 is not None:
            return False
        return bool(electrolyser_id.strip()) or any(
            isinstance(device, PowerSupply) and device.output_enabled is True
            for device in map(self._device_manager.get, self._device_manager.device_ids)
        )

    @property
    def is_monitoring(self) -> bool:
        return self._polling_service.is_running

    @property
    def is_recording(self) -> bool:
        return self._experiment_recorder.is_recording

    @property
    def waiting_for_gc(self) -> bool:
        return self._experiment_recorder.stop_time is not None

    @property
    def events(self) -> tuple[Event, ...]:
        return tuple(self._events)

    @property
    def history_limit(self) -> int:
        return self._history_limit

    def measurement_rows(self) -> tuple[LiveMeasurementRow, ...]:
        return tuple(
            self._measurements[key]
            for key in sorted(self._measurements)
        )

    def systems(self) -> tuple[str, ...]:
        """Return only systems represented by configured devices."""

        systems = {
            self._system_for_device(device_id)
            for device_id in self._device_manager.device_ids
        }
        preferred = ("Electrical", "Thermal", "Gas flow", "Fluid handling", "GC", "Other")
        return tuple(
            sorted(
                systems,
                key=lambda value: (
                    preferred.index(value) if value in preferred else len(preferred),
                    value.casefold(),
                ),
            )
        )

    def channel_rows(self, system: str | None = None) -> tuple[OperationChannelRow, ...]:
        """Join polled readings and typed controls into unified UI rows."""

        rows: dict[tuple[str, str], OperationChannelRow] = {}
        for reading in self.measurement_rows():
            if reading.channel == CURRENT_DENSITY_CHANNEL and self._cell_area.cm2 is None:
                continue  # The area was cleared; the last density no longer means anything.
            device = (self._device_manager.get(reading.device_id)
                      if reading.device_id in self._device_manager.device_ids else None)
            if isinstance(device, Agilent990Gc) and reading.channel in LIVE_CHANNELS:
                continue  # Instrument diagnostics live in the GC popout.
            writable = (
                isinstance(device, MassFlowController)
                and reading.channel == "setpoint"
                and getattr(device, "control_ready", True)
            ) or (
                isinstance(device, LumelRe72)
                and reading.channel == "target_setpoint"
            )
            maximum = None
            channel_name = self._labelled_channel_name(reading.device_id, reading.channel)
            if isinstance(device, MassFlowController) and reading.channel == "setpoint":
                maximum = device.limits.maximum_flow
            value, unit = self._for_display(reading.channel, reading.value, reading.unit)
            if reading.channel == "regulation_mode":
                value, unit = state_label(reading.value, reading.unit), ""
            if maximum is not None:
                maximum = self._for_display(reading.channel, maximum, reading.unit)[0]
            equivalent = ""
            if isinstance(reading.value, (int, float)) and not isinstance(reading.value, bool):
                if reading.channel == "current" and reading.unit == "A":
                    equivalent = self._current_equivalent(float(reading.value))
                elif reading.channel == CURRENT_DENSITY_CHANNEL:
                    equivalent = self._density_equivalent(float(reading.value))
            row = OperationChannelRow(
                device_id=reading.device_id,
                device_name=self._device_name(reading.device_id),
                channel=reading.channel,
                channel_name=channel_name,
                value=value,
                unit=unit,
                quality=reading.quality,
                timestamp=reading.timestamp,
                system=self._system_for_device(reading.device_id),
                writable=writable,
                minimum=0.0 if writable else None,
                maximum=maximum,
                equivalent=equivalent,
            )
            rows[row.key] = row

        for device_id in self._device_manager.device_ids:
            device = self._device_manager.get(device_id)
            if device.status is DeviceStatus.DISCONNECTED:
                continue
            device_name = self._device_name(device_id)
            device_system = self._system_for_device(device_id)
            supply_mode = (
                self.manual_control.power_supply_mode(device_id)
                if isinstance(device, PowerSupply)
                else None
            )
            for channel, channel_name, unit in self._expected_measurements(
                device_id, device
            ):
                if (device_id, channel) not in rows:
                    rows[(device_id, channel)] = OperationChannelRow(
                        device_id, device_name, channel, channel_name,
                        None,
                        unit, "", None, device_system,
                    )
            if isinstance(device, SensirionSht45):
                phase = device.heater_phase
                ready = device.status is DeviceStatus.READY and phase == "idle"
                label = {"heating": "Heating...", "cooling": "Cooling...", "idle": "Heat sensor"}[phase]
                rows[(device_id, "sht45_heater")] = OperationChannelRow(
                    device_id, device_name, "sht45_heater", "Sensor heater",
                    label, "", "good" if ready else "uncertain", None, device_system, ready, "action",
                )
                if device.heater_error:
                    rows[(device_id, "sht45_error")] = OperationChannelRow(
                        device_id, device_name, "sht45_error", "Heater status",
                        device.heater_error, "", "bad", None, device_system,
                    )
            if hasattr(device, "verification_message"):
                rows[(device_id, "control_verification")] = OperationChannelRow(
                    device_id, device_name, "control_verification", "Alicat control mode",
                    device.verification_message, "", "good" if device.control_ready else "bad", None, device_system)
            if isinstance(device, PressureController):
                policy = device.pressure_policy
                ready = device.status is DeviceStatus.READY and device.control_ready
                actual = device.pressure_setpoint_pa
                maximum = device.maximum_pressure_pa / 100_000
                # Alicat pressure control is absolute only, so the operator
                # enters and reads one absolute value in the instrument's own
                # frame of reference.
                setpoint_value, setpoint_unit = self._display_units.show_pressure(
                    0.0 if actual is None else actual / 100_000, "bara"
                )
                rows[(device_id, "pressure_setpoint_absolute")] = OperationChannelRow(
                    device_id, device_name, "pressure_setpoint_absolute",
                    f"BPR pressure setpoint (absolute, {setpoint_unit})",
                    None if actual is None else setpoint_value, setpoint_unit,
                    "good" if ready else "bad", None, device_system, ready,
                    "number", 0.0,
                    self._display_units.show_pressure(maximum, "bara")[0])
                rows[(device_id, "resume_pressure_control")] = OperationChannelRow(
                    device_id, device_name, "resume_pressure_control", "Resume BPR regulation",
                    "Resume (may discharge gas downstream)", "", "good" if ready else "bad", None, device_system,
                    ready and device.valve_hold is not False, "action")
                ceiling, ceiling_unit = self._display_units.show_pressure(maximum, "bara")
                rows[(device_id, "pressure_ceiling")] = OperationChannelRow(
                    device_id, device_name, "pressure_ceiling",
                    "HIGH PRESSURE OVERRIDE ACTIVE" if policy.overridden else "Maximum permitted pressure",
                    ceiling, ceiling_unit,
                    "warning" if policy.overridden else "good", None, device_system)
            if isinstance(device, PowerSupply):
                voltage_name = (
                    "Voltage setpoint"
                    if supply_mode is PowerSupplyOperatingMode.CONSTANT_VOLTAGE
                    else "Voltage limit"
                )
                rows[(device_id, "voltage_setpoint")] = OperationChannelRow(
                    device_id, device_name, "voltage_setpoint", voltage_name,
                    device.voltage_setpoint, "V", "good", None, device_system,
                    True, "number", 0.0, device.limits.maximum_voltage,
                    )
            if isinstance(device, MassFlowController):
                key = (device_id, "setpoint")
                if key not in rows:
                    native = device.limits.flow_unit
                    setpoint, flow_unit = self._display_units.show_flow(
                        device.flow_setpoint, native
                    )
                    rows[key] = OperationChannelRow(
                        device_id, device_name, "setpoint", "Flow setpoint",
                        setpoint, flow_unit, "good", None,
                        device_system, getattr(device, "control_ready", True), "number", 0.0,
                        self._display_units.show_flow(
                            device.limits.maximum_flow, native
                        )[0],
                    )
            if isinstance(device, PowerSupply):
                mode = supply_mode
                current_limit_name = (
                    "Current setpoint"
                    if mode is PowerSupplyOperatingMode.CONSTANT_CURRENT
                    else "Current limit"
                )
                # Shown and entered in the display current unit; the supply is
                # always commanded in amperes (see apply_channel_value).
                units = self._display_units
                amps = device.current_limit
                rows[(device_id, "current_limit")] = OperationChannelRow(
                    device_id, device_name, "current_limit", current_limit_name,
                    None if amps is None else units.show_current(amps)[0], units.current,
                    "good", None, device_system,
                    True, "number", 0.0, units.show_current(device.limits.maximum_current)[0],
                    self._current_equivalent(amps),
                )
                # The same setting as the row above, entered per area; the
                # supply is still commanded in amperes through that row's path.
                density = None if amps is None else self._cell_area.density_for(amps)
                has_area = self._cell_area.cm2 is not None
                most = self._cell_area.density_for(device.limits.maximum_current)
                rows[(device_id, "current_density_setpoint")] = OperationChannelRow(
                    device_id, device_name, "current_density_setpoint",
                    current_limit_name.replace("Current", "Current density")
                    + ("" if has_area else " (enter active area)"),
                    None if density is None else round(units.show_density(density)[0], 6), units.density,
                    "good" if has_area else "bad", None, device_system,
                    has_area, "number", 0.0,
                    None if most is None else units.show_density(most)[0],
                    "" if amps is None else _quantity_text(*units.show_current(amps)) if has_area else "",
                )
                rows[(device_id, "output_enabled")] = OperationChannelRow(
                    device_id, device_name, "output_enabled", "Output",
                    device.output_enabled, "", "good", None, device_system,
                    True, "boolean",
                )
                rows[(device_id, "operating_mode")] = OperationChannelRow(
                    device_id, device_name, "operating_mode", "Requested operating mode",
                    mode.value, "", "good", None, device_system, True, "mode",
                )
            if isinstance(device, Pump):
                rows[(device_id, "speed_setpoint")] = OperationChannelRow(
                    device_id, device_name, "speed_setpoint", "Speed setpoint",
                    device.speed_setpoint_rpm, "rpm", "good", None, device_system,
                    True, "number", 0.0, device.limits.maximum_speed_rpm,
                )
                calibration = self._active_pump_calibration(device_id)
                if calibration is not None:
                    # Derived from the speed setpoint through the active
                    # calibration; entering a flow converts it back to rpm.
                    fit = calibration.fit
                    rows[(device_id, "flow_setpoint")] = OperationChannelRow(
                        device_id, device_name, "flow_setpoint", "Flow setpoint (calibrated)",
                        None if device.speed_setpoint_rpm is None
                        else round(fit.y_for_x(device.speed_setpoint_rpm), 3),
                        "mL/min", "good", None, device_system, True, "number",
                        max(fit.intercept, 0.0),
                        fit.y_for_x(device.limits.maximum_speed_rpm),
                    )
                rows[(device_id, "direction")] = OperationChannelRow(
                    device_id, device_name, "direction", "Direction",
                    device.direction.value if device.direction is not None else None,
                    "", "good", None, device_system, True, "direction",
                )
                rows[(device_id, "running")] = OperationChannelRow(
                    device_id, device_name, "running", "Running",
                    device.running, "", "good", None, device_system, True, "running",
                )
            if isinstance(device, OhausGuardian5000):
                rows.update(self._hotplate_rows(device_id, device_name, device_system, device))
            if isinstance(device, Esp32Controller):
                status = device.controller_status
                rows[(device_id, "watchdog_tripped")] = OperationChannelRow(
                    device_id, device_name, "watchdog_tripped", "Watchdog tripped",
                    status.get("watchdog_tripped") is True, "", "good", None,
                    device_system,
                )
                rows[(device_id, "watchdog_rearm")] = OperationChannelRow(
                    device_id, device_name, "watchdog_rearm", "Watchdog",
                    "Rearm", "", "good", None, device_system, True, "action",
                )
                rows[(device_id, "safe_state_active")] = OperationChannelRow(
                    device_id, device_name, "safe_state_active", "Safe state active",
                    status.get("safe_state_active") is True, "", "good", None,
                    device_system,
                )

        selected = (
            row for row in rows.values()
            if system is None or row.system == system
        )
        return tuple(sorted(selected, key=lambda row: (
            row.system.casefold(), row.device_name.casefold(), row.channel_name.casefold()
        )))

    @staticmethod
    def _hotplate_rows(
        device_id: str, device_name: str, system: str, device: OhausGuardian5000,
    ) -> dict[tuple[str, str], OperationChannelRow]:
        spec = device.model_spec
        if spec is None:
            return {}
        # The editor range is the lowest of the model rating and any rig or
        # run ceiling; the driver re-checks all of them on every write.
        ready = device.status is DeviceStatus.READY
        quality = "good" if ready else "bad"
        rows: dict[tuple[str, str], OperationChannelRow] = {}

        def ceiling(rating: float, *limits: float | None) -> float:
            return min([rating, *(limit for limit in limits if limit is not None)])

        def add(channel: str, name: str, value, unit: str, editor: str = "number",
                minimum: float | None = None, maximum: float | None = None) -> None:
            rows[(device_id, channel)] = OperationChannelRow(
                device_id, device_name, channel, name, value, unit, quality, None,
                system, ready, editor, minimum, maximum,
            )

        if spec.heating:
            add("target_temperature", "Target temperature", device.target_temperature,
                "degC", minimum=0.0, maximum=ceiling(
                    spec.maximum_temperature, device.limits.maximum_temperature,
                    device.run_limits.maximum_temperature))
            add("heating_enabled", "Heating", device.heating_enabled, "", "boolean")
        if spec.stirring:
            add("target_speed", "Target stir speed", device.target_speed, "rpm",
                minimum=float(spec.minimum_speed), maximum=ceiling(
                    spec.maximum_speed, device.limits.maximum_speed,
                    device.run_limits.maximum_speed))
            add("stirring_enabled", "Stirring", device.stirring_enabled, "", "boolean")
        mode = device.operating_mode
        rows[(device_id, "operating_mode_readback")] = OperationChannelRow(
            device_id, device_name, "operating_mode_readback", "Hotplate mode",
            None if mode is None else mode.name.replace("_", " ").lower(), "",
            "bad" if mode is None or mode.name == "ERROR" else "good", None, system,
        )
        return rows

    #: Channels this preference covers. Volumetric flow and the totaliser
    #: are different quantities with their own units and are left alone.
    _PRESSURE_CHANNELS = frozenset({"absolute_pressure", "pressure_setpoint_absolute"})
    _FLOW_CHANNELS = frozenset({"mass_flow", "setpoint", "excess_flow"})
    _CURRENT_CHANNELS = _CURRENT_CHANNELS

    def _for_display(self, channel: str, value, unit: str):
        """Convert one reading into the unit this rig is set to show."""

        # The same rules as the exports, so screens and files agree.
        return self._display_units.show_reading(channel, value, unit)

    def _route_override(self, command) -> str | None:
        """Send a manual command to the running recipe as an override, if overrides are on."""
        runner = self.recipe_runner
        if self.override_mode == "blocked" or runner is None or not runner.is_running:
            return None
        return runner.override(command, pin=self.override_mode == "pin")

    def apply_channel_value(
        self, device_id: str, channel: str, value: float | bool | str
    ) -> OperationActionResult:
        """Apply one editable channel through existing typed commands."""

        if channel == "flow_setpoint":
            return self._set_pump_flow(device_id, float(value))
        if channel == "sht45_heater":
            if value not in ("short", "extended"):
                return OperationActionResult(False, "Choose a heater pulse or extended recovery.")
            result = self.manual_control.heat_sht45(device_id, extended=value == "extended")
        elif channel == "pressure_setpoint_absolute":
            # The unit shown on the row is the unit the value is sent in, so a
            # number can never be separated from what it means.
            result = self.manual_control.set_pressure_setpoint(
                device_id, float(value), self._display_units.entry_pressure_unit("bara")
            )
        elif channel == "resume_pressure_control":
            result = self.manual_control.resume_pressure_control(device_id)
        elif channel == "setpoint":
            device = self._device_manager.get(device_id)
            unit = ""
            if isinstance(device, MassFlowController):
                # A device that is not an MFC is refused by the command
                # itself, which is where that check belongs.
                native = device.limits.flow_unit
                entered = self._display_units.entry_flow_unit(native)
                unit = "" if entered == native else entered
            result = self.manual_control.set_mfc_flow(device_id, float(value), unit)
        elif channel == "voltage_setpoint":
            result = self.manual_control.set_power_supply_voltage(device_id, float(value))
        elif channel == "current_limit":
            # Entered in the display current unit; the supply is commanded in amperes.
            amps = convert(float(value), self._display_units.current, "A", Quantity.CURRENT)
            result = self._with_entry(self.manual_control.set_power_supply_current(device_id, amps),
                                      f"{float(value):g} {self._display_units.current}", amps)
        elif channel == "current_density_setpoint":
            density = convert(float(value), self._display_units.density, "mA/cm²", Quantity.DENSITY)
            try:
                amps = self._cell_area.amps_for(density)
            except CellAreaMissing as error:
                return OperationActionResult(False, str(error))
            result = self._with_entry(self.manual_control.set_power_supply_current(device_id, amps),
                                      f"{float(value):g} {self._display_units.density}", amps)
        elif channel == "output_enabled":
            result = self.manual_control.set_power_supply_output(device_id, bool(value))
        elif channel == "operating_mode":
            result = self.manual_control.set_power_supply_operating_mode(
                device_id, PowerSupplyOperatingMode(str(value))
            )
        elif channel == "watchdog_rearm":
            result = self.manual_control.rearm_controller(device_id)
        elif channel == "target_setpoint":
            result = self.manual_control.set_temperature_setpoint(
                device_id, float(value)
            )
        elif channel == "speed_setpoint":
            result = self.manual_control.set_pump_speed(device_id, float(value))
        elif channel == "direction":
            result = self.manual_control.set_pump_direction(
                device_id, PumpDirection(str(value))
            )
        elif channel == "running":
            result = self.manual_control.set_pump_running(device_id, bool(value))
        elif channel == "target_temperature":
            result = self.manual_control.set_hotplate_temperature(device_id, float(value))
        elif channel == "target_speed":
            result = self.manual_control.set_hotplate_speed(device_id, float(value))
        elif channel == "heating_enabled":
            result = self.manual_control.set_hotplate_heating(device_id, bool(value))
        elif channel == "stirring_enabled":
            result = self.manual_control.set_hotplate_stirring(device_id, bool(value))
        else:
            return OperationActionResult(False, f"Channel {channel!r} is read-only.")
        return OperationActionResult(
            result.succeeded, result.summary, result.technical_details
        )

    @staticmethod
    def _with_entry(result, entered: str, amps: float):
        """Say what was typed and what was sent, so a unit slip can be traced."""
        if not result.succeeded:
            return result
        return type(result)(True, f"{result.summary} (entered {entered}; sent {amps:.6g} A)",
                            result.technical_details)

    def _device_name(self, device_id: str) -> str:
        if device_id == EXCESS_FLOW_SOURCE:
            return "Excess flow / rough FE"
        if self._profile is None:
            return device_id
        try:
            role = self._profile.get_role(device_id)
            return role.friendly_name + (" [BPR]" if role.capability is DeviceCapability.BACK_PRESSURE_CONTROLLER else "")
        except KeyError:
            return device_id

    def _expected_measurements(self, device_id: str, device: object) -> tuple[tuple[str, str, str], ...]:
        if isinstance(device, Agilent990Gc):
            return (("total_fe", "Total FE (GC)", "%"), ("spc", "Single-pass conversion (GC)", "%"),
                    ("carbon_accounted", "Carbon accounted (GC)", "%"),
                    ("co2_depletion", "CO2 depletion (GC)", "%"))
        if isinstance(device, TemperatureProbe):
            return tuple((channel, self._labelled_channel_name(device_id, channel), "degC")
                         for channel in device.channels)
        if isinstance(device, PowerSupply):
            return (("voltage", "Voltage", "V"), ("current", "Current draw", self._display_units.current)) + (
                () if self._cell_area.cm2 is None
                else ((CURRENT_DENSITY_CHANNEL, "Current density", self._display_units.density),)
            )
        if isinstance(device, MassFlowController):
            return (("mass_flow", "Measured mass flow", device.limits.flow_unit),)
        if isinstance(device, OhausGuardian5000):
            capabilities = device.capabilities
            return (
                (("temperature", "Plate temperature", "degC"),) if "heating" in capabilities else ()
            ) + (
                (("stir_speed", "Stir speed", "rpm"),) if "stirring" in capabilities else ()
            )
        if self._profile is None:
            return (("measurement", "Measurement", ""),)
        try:
            role = self._profile.get_role(device_id)
        except KeyError:
            return ()
        capability = role.capability
        if capability is DeviceCapability.MASS_FLOW_METER:
            unit = str(role.settings.get("flow_unit", ""))
            return (("mass_flow", "Measured mass flow", unit),)
        if capability is DeviceCapability.TEMPERATURE_SENSOR:
            return (("temperature", "Temperature", ""),)
        if capability is DeviceCapability.HUMIDITY_SENSOR:
            return (("humidity", "Humidity", ""),)
        if capability in {
            DeviceCapability.PRESSURE_SENSOR_ABSOLUTE,
            DeviceCapability.PRESSURE_SENSOR_RELATIVE,
            DeviceCapability.PRESSURE_SENSOR_DIFFERENTIAL,
        }:
            return (("pressure", "Pressure", ""),)
        return ()

    def _system_for_device(self, device_id: str) -> str:
        if device_id == EXCESS_FLOW_SOURCE:
            return "Gas flow"
        if self._profile is None:
            return "Other"
        try:
            role = self._profile.get_role(device_id)
        except KeyError:
            return "Other"
        if role.capability is DeviceCapability.GAS_CHROMATOGRAPH:
            return "GC"
        if role.system is not None:
            return role.system.strip()
        capability = role.capability
        if capability in {
            DeviceCapability.DC_POWER_SUPPLY,
            DeviceCapability.POTENTIOSTAT,
        }:
            return "Electrical"
        if capability in {
            DeviceCapability.TEMPERATURE_SENSOR,
            DeviceCapability.HUMIDITY_SENSOR,
            DeviceCapability.TEMPERATURE_CONTROLLER,
            DeviceCapability.HOTPLATE_STIRRER,
        }:
            return "Thermal"
        if capability in {
            DeviceCapability.MASS_FLOW_CONTROLLER,
            DeviceCapability.MASS_FLOW_METER,
            DeviceCapability.BACK_PRESSURE_CONTROLLER,
            DeviceCapability.PRESSURE_SENSOR_ABSOLUTE,
            DeviceCapability.PRESSURE_SENSOR_RELATIVE,
            DeviceCapability.PRESSURE_SENSOR_DIFFERENTIAL,
        }:
            return "Gas flow"
        if capability is DeviceCapability.PERISTALTIC_PUMP:
            return "Fluid handling"
        return "Other"

    def _labelled_channel_name(self, device_id: str, channel: str) -> str:
        if channel in {"h2_fe", "co_fe"}:
            try:
                if isinstance(self._device_manager.get(device_id), Agilent990Gc):
                    return f"{channel.split('_')[0].upper()} FE (GC)"
            except KeyError:
                pass
        if self._profile is not None:
            try:
                label = self._profile.get_role(device_id).channel_labels.get(channel)
            except KeyError:
                label = None
            if label:
                return f"{label} ({channel})"
        return self._channel_name(channel)

    @staticmethod
    def _channel_name(channel: str) -> str:
        names = {
            "mass_flow": "Mass flow",
            "volumetric_flow": "Volumetric flow",
            "absolute_pressure": "Absolute pressure",
            "gas_temperature": "Gas temperature",
            "totalized_flow": "Totalized flow",
            "setpoint": "Flow setpoint",
            "current": "Current draw",
            "voltage": "Voltage",
            "regulation_mode": "Actual regulation mode",
            "humidity_co2_corrected": "Humidity (CO2 corrected)",
            "flow_setpoint": "Flow setpoint (calibrated)",
            "excess_flow": "Excess flow (leak-corrected)",
            "h2_fe": "Rough H2 FE",
            "co_fe": "Rough CO FE",
            "indicator_state": "Excess flow state",
        }
        gas, _, metric = channel.partition("_")
        if gas in {"h2", "co", "co2", "ch4", "h2o", "c2h4", "c2h6", "c3h6", "c3h8"} and channel not in names:
            title = {"rt": "RT", "fe": "FE", "amount": "concentration", "spc": "SPC",
                     "percent_of_co2_in": "% of CO₂ in"}.get(metric, metric.replace("_", " "))
            return f"{gas.upper()} {title}"
        return names.get(channel, channel.replace("_", " ").capitalize())

    def measurement_history(
        self,
        device_id: str,
        channel: str,
    ) -> tuple[LiveMeasurementRow, ...]:
        history = self._measurement_histories.get((device_id, channel))
        return () if history is None else history.recent_rows()

    def measurement_history_for_period(
        self,
        device_id: str,
        channel: str,
        seconds: int | None,
    ) -> tuple[LiveMeasurementRow, ...]:
        """Return at most 500 representative points over a selected period."""

        history = self._measurement_histories.get((device_id, channel))
        return () if history is None else history.rows_for_period(seconds)

    def display_history_for_period(
        self,
        device_id: str,
        channel: str,
        seconds: int | None,
    ) -> tuple[LiveMeasurementRow, ...]:
        """``measurement_history_for_period`` in the display units, so graphs match the table.

        ``current_density_setpoint`` is the supply's current setpoint over the
        entered active area, so it can be drawn against the density drawn.
        """

        if channel == DENSITY_SETPOINT_HISTORY:
            return self._density_setpoint_history(device_id, seconds)
        rows = self.measurement_history_for_period(device_id, channel, seconds)
        if not rows:
            return rows
        unit = self.display_unit(channel, rows[-1].unit)
        if unit == rows[-1].unit:
            return rows
        return tuple(
            replace(row, value=self._for_display(channel, row.value, row.unit)[0], unit=unit)
            if row.unit == rows[-1].unit and isinstance(row.value, (int, float)) and not isinstance(row.value, bool)
            else row
            for row in rows
        )

    def _density_setpoint_history(
        self, device_id: str, seconds: int | None
    ) -> tuple[LiveMeasurementRow, ...]:
        if self._cell_area.cm2 is None:
            return ()
        unit = self._display_units.density
        rows = []
        for row in self.measurement_history_for_period(device_id, "current_limit", seconds):
            amps = row.value
            if row.unit != "A" or not isinstance(amps, (int, float)) or isinstance(amps, bool):
                continue
            density = self._cell_area.density_for(float(amps))
            if density is not None:
                shown = convert(density, DENSITY_UNIT, unit, Quantity.DENSITY)
                rows.append(replace(row, channel=DENSITY_SETPOINT_HISTORY, value=shown, unit=unit))
        return tuple(rows)

    def has_density_setpoint_history(self, device_id: str) -> bool:
        """True when a supply's current setpoint can be drawn as a density."""
        return self._cell_area.cm2 is not None and (device_id, "current_limit") in self._measurements

    def graph_data_snapshot(self, seconds: int | None) -> tuple[GraphDataChannel, ...]:
        """Copy every channel's graph history for a period, in the display units.

        Quick enough for the UI thread; write it with ``save_graph_data``.
        """
        copies = []
        for history in self._measurement_histories.values():
            copy = history.period_copy(seconds)
            if copy is None:
                continue
            unit = self.display_unit(copy.channel, copy.unit)
            if unit != copy.unit:
                copy = replace(
                    copy,
                    unit=unit,
                    convert=lambda value, c=copy.channel, u=copy.unit: self._for_display(c, value, u)[0],
                )
            copies.append(copy)
        return tuple(copies)

    def save_graph_data(
        self,
        snapshot: tuple[GraphDataChannel, ...],
        directory: str | Path,
        period: str,
    ) -> OperationActionResult:
        """Write a ``graph_data_snapshot`` to a new folder; safe off the UI thread."""

        try:
            folder = write_graph_data(snapshot, directory, period=period)
        except Exception as error:
            return self._failure("save graph data", error)
        return OperationActionResult(True, f"Graph data saved to {folder}")

    def recording_choices(self) -> tuple[RecordingChoice, ...]:
        """Every channel reporting now, with how it will be recorded."""

        policy = self._recording_policy()
        names = {row.key: row for row in self.channel_rows()}
        choices = []
        for reading in self.measurement_rows():
            key = (reading.device_id, reading.channel)
            row = names.get(key)
            choices.append(RecordingChoice(
                reading.device_id,
                row.device_name if row is not None else self._device_name(reading.device_id),
                reading.channel,
                row.channel_name if row is not None else self._channel_name(reading.channel),
                policy.mode(*key),
                default_mode(reading.channel),
            ))
        return tuple(sorted(choices, key=lambda c: (c.device_name.casefold(), c.channel_name.casefold())))

    def save_recording_modes(self, modes: dict[tuple[str, str], str]) -> OperationActionResult:
        """Keep the chosen modes for future recordings of this rig profile."""

        if self.recording_policy_path is None:
            return OperationActionResult(False, "Recorded channels cannot be chosen here.")
        policy = self._recording_policy()
        for (device_id, channel), mode in modes.items():
            policy = policy.with_mode(device_id, channel, mode)
        try:
            save_policy(self.recording_policy_path, policy)
        except Exception as error:
            return self._failure("save the recorded channels", error)
        later = " from the next recording" if self.is_recording else ""
        return OperationActionResult(True, f"Recorded channels saved; they apply{later}.")

    def _recording_policy(self) -> RecordingPolicy:
        if self.recording_policy_path is None:
            return RecordingPolicy()
        return load_policy(self.recording_policy_path)

    def display_unit(self, channel: str, unit: str) -> str:
        """The unit a reading of this channel is shown in on screens and graphs."""

        if channel in {"output_enabled", "regulation_mode"}:
            return unit
        return self._for_display(channel, 1.0, unit)[1]

    def gas_chromatographs(self) -> tuple[Agilent990Gc, ...]:
        """GCs in this session, for the live GC window (it reads their cached status)."""
        return tuple(device for device_id in self._device_manager.device_ids
                     if isinstance(device := self._device_manager.get(device_id), Agilent990Gc))

    def latest_measurement(
        self,
        device_id: str,
        channel: str,
    ) -> Measurement | None:
        row = self._measurements.get((device_id, channel))
        if row is None:
            return None
        return Measurement(
            value=row.value,
            unit=row.unit,
            timestamp=row.timestamp,
            quality=Quality(row.quality),
        )

    def set_history_limit(self, history_limit: int) -> None:
        """Change retained points while preserving the newest readings."""

        self._validate_history_limit(history_limit)
        if history_limit == self._history_limit:
            return

        self._history_limit = history_limit
        for history in self._measurement_histories.values():
            history.set_recent_limit(history_limit)

    def warnings(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(self._warnings.items()))

    def diagnostic_metrics(self) -> dict[str, object]:
        """Describe UI-retained state for the runtime health journal."""

        heartbeat_diagnostics = {
            device_id: device.heartbeat_diagnostics()
            for device_id in self._device_manager.device_ids
            if isinstance(
                (device := self._device_manager.get(device_id)),
                Esp32Controller,
            )
        }
        return {
            "latest_measurement_count": len(self._measurements),
            "history_channel_count": len(self._measurement_histories),
            "history_point_count": sum(
                history.retained_count()
                for history in self._measurement_histories.values()
            ),
            "history_limit_per_channel": self._history_limit,
            "warning_count": len(self._warnings),
            "retained_event_count": len(self._events),
            "event_limit": self._events.maxlen,
            "esp32_heartbeats": heartbeat_diagnostics,
        }

    def faulted_devices(self) -> tuple[str, ...]:
        """Faulted devices that reconnecting would put in their safe state first."""

        return tuple(
            device_id for device_id in self._device_manager.device_ids
            if (device := self._device_manager.get(device_id)).status is DeviceStatus.FAULTED
            and not device.passive_reconnect
        )

    def connect_all(self, *, reconnect_faulted: bool = False) -> tuple[OperationActionResult, ...]:
        """Connect every device not yet connected.

        A faulted device that is not a passive sensor is cycled (disconnect,
        which applies its safe state, then connect) only when
        ``reconnect_faulted`` says the operator agreed to that.
        """

        results: list[OperationActionResult] = []
        for device_id in self._device_manager.device_ids:
            device = self._device_manager.get(device_id)
            status = device.status
            if status is DeviceStatus.FAULTED and not device.passive_reconnect and not reconnect_faulted:
                results.append(OperationActionResult(False, (
                    f"{device_id!r} is faulted and was left as it is; reconnecting "
                    "puts it in its safe state first.")))
                continue
            if status not in (DeviceStatus.DISCONNECTED, DeviceStatus.FAULTED):
                # Pressing Connect again must not re-open ports already in use.
                results.append(OperationActionResult(True, f"{device_id!r} is already connected."))
                continue
            try:
                if status is DeviceStatus.FAULTED:
                    # A faulted driver refuses use until it is cycled.
                    self._device_manager.reconnect(device_id)
                else:
                    self._device_manager.connect(device_id)
            except Exception as error:
                results.append(
                    OperationActionResult(
                        False,
                        f"Could not connect {device_id!r}: "
                        f"{type(error).__name__}: {error}",
                        format_exc(),
                    )
                )
                continue
            results.append(
                OperationActionResult(
                    True,
                    f"Reconnected {device_id!r}." if status is DeviceStatus.FAULTED
                    else f"Connected {device_id!r}.",
                )
            )
        for default_result in self.manual_control.initialize_manual_power_supply_defaults():
            results.append(
                OperationActionResult(
                    default_result.succeeded,
                    default_result.summary,
                    default_result.technical_details,
                )
            )
        connected = any(
            self._device_manager.get(device_id).status is not DeviceStatus.DISCONNECTED
            for device_id in self._device_manager.device_ids
        )
        if connected and not self.is_monitoring:
            # Connected devices that nobody polls look exactly like broken
            # sensors, so monitoring follows connection rather than waiting
            # for a separate button press.
            results.append(self.start_monitoring())
        return tuple(results)

    def start_monitoring(self) -> OperationActionResult:
        try:
            self._polling_service.start()
        except Exception as error:
            return self._failure("start monitoring", error)
        return OperationActionResult(True, "Background monitoring started.")

    def stop_monitoring(self) -> OperationActionResult:
        if self.leak_check is not None and self.leak_check.is_running:
            return OperationActionResult(False, "Stop the leak check before stopping monitoring.")
        if self.is_recording:
            return OperationActionResult(
                False,
                "Stop experiment recording before stopping monitoring.",
            )
        try:
            self._polling_service.stop()
        except Exception as error:
            return self._failure("stop monitoring", error)
        return OperationActionResult(True, "Background monitoring stopped.")

    def _active_pump_calibration(self, device_id: str) -> Calibration | None:
        try:
            return self._pump_calibration_service.active_calibration(device_id)
        except Exception:
            # An unreadable history only hides the flow row; rpm still works.
            return None

    def _set_pump_flow(self, device_id: str, flow_ml_per_min: float) -> OperationActionResult:
        """Convert a flow to rpm with the active calibration and send that speed."""

        calibration = self._active_pump_calibration(device_id)
        if calibration is None:
            return OperationActionResult(
                False,
                f"Pump {device_id!r} has no readable calibration; set its speed in rpm instead.",
            )
        fit = calibration.fit
        rpm = round(fit.x_for_y(flow_ml_per_min), 2)
        if rpm < 0:
            return OperationActionResult(
                False,
                f"{flow_ml_per_min:g} mL/min is below what calibration "
                f"{calibration.name} reaches: its line gives "
                f"{fit.intercept:g} mL/min at 0 rpm.",
            )
        result = self.manual_control.set_pump_speed(device_id, rpm)
        if not result.succeeded:
            return OperationActionResult(False, result.summary, result.technical_details)
        speeds = [point.x for point in calibration.points]
        note = (
            "" if min(speeds) <= rpm <= max(speeds)
            else f" That is outside the calibrated {min(speeds):g}-{max(speeds):g} rpm, "
            "so the flow is extrapolated."
        )
        return OperationActionResult(
            True,
            f"Set pump {device_id!r} to {flow_ml_per_min:g} mL/min ({rpm:g} rpm, "
            f"calibration {calibration.name}).{note}",
        )

    def _calibration_metadata(self) -> dict[str, str]:
        """Record which calibration was active for each device at run start.

        Stores the calibration name rather than a bare file path: each
        device's calibration history file is append-only, so a path alone
        would not say which entry inside it was active for this particular
        run. The fit and notes are also copied in directly, so a run's
        calibrated channels stay self-describing even if the history file is
        later edited or lost. A device with no accepted calibration, or a
        calibration history that cannot be read, is simply omitted - this
        is traceability metadata, not something that should block starting
        a recording.
        """

        calibrations = []
        for device_id in self._device_manager.device_ids:
            device = self._device_manager.get(device_id)
            if isinstance(device, Pump):
                service = self._pump_calibration_service
            elif isinstance(device, (AtlasEzoHum, SensirionSht45)):
                service = self._humidity_calibration_service
            else:
                continue
            try:
                calibration = service.active_calibration(getattr(device, "calibration_id", device_id))
            except Exception:
                continue
            if calibration is None:
                continue
            calibrations.append({
                "device_id": device_id,
                "device_name": self._device_name(device_id),
                "kind": service.kind.label,
                "name": calibration.name,
                "notes": calibration.notes,
                "slope": calibration.fit.slope,
                "intercept": calibration.fit.intercept,
                "r_squared": calibration.fit.r_squared,
            })
        if not calibrations:
            return {}
        return {"calibrations_json": json.dumps(calibrations, ensure_ascii=False)}

    def plan_recording(
        self,
        *,
        operator: str,
        output_directory: str | Path,
        started_at: datetime,
        description: str = "",
        electrolyser_id: str | None = None,
        notes: str | None = None,
        experiment_id: str | None = None,
        experiment_type: str = "manual",
        extra: dict[str, str] | None = None,
    ) -> tuple[Path, ExperimentMetadata]:
        """Where a run is saved and what it records, for manual and recipe runs alike.

        The run is named ``INITIALS_date_time_description`` (an explicit
        ``experiment_id`` skips naming) and filed in its electrolyser's
        folder, whose build details are copied into the run as they are now.
        Raises ``ValueError`` for missing initials or output folder.
        """
        if not str(output_directory).strip():
            raise ValueError("Choose an experiment output folder before recording.")
        electrolyser_id = (electrolyser_id or "").strip() or None
        experiment_id = experiment_id or make_experiment_id(operator, started_at, description)
        root = run_folder(output_directory, electrolyser_id)
        build = load_electrolyser(root) if electrolyser_id else None
        metadata = ExperimentMetadata(
            experiment_id=experiment_id,
            operator=operator,
            started_at=started_at,
            experiment_type=experiment_type,
            notes=notes or None,
            electrolyser_id=electrolyser_id,
            extra={
                "rig_profile_id": self._profile_id,
                **({"channel_labels_json": json.dumps({
                    role.device_id: dict(role.channel_labels)
                    for role in self._profile.enabled_roles if role.channel_labels
                }, ensure_ascii=False)} if self._profile is not None else {}),
                **self._calibration_metadata(),
                **({ELECTROLYSER_METADATA_KEY: json.dumps(build.to_dict(), ensure_ascii=False)}
                   if build is not None else {}),
                **(extra or {}),
            },
        )
        return root, metadata

    def start_recording(
        self,
        *,
        operator: str,
        output_directory: str | Path,
        description: str = "",
        electrolyser_id: str | None = None,
        notes: str | None = None,
        started_at: datetime | None = None,
        replace_existing: bool = False,
        experiment_id: str | None = None,
        extra: dict[str, str] | None = None,
    ) -> OperationActionResult:
        """Start a manual recording, named and filed by ``plan_recording``.

        ``started_at`` lets the screen fix the time it previewed and checked
        for a clash. ``replace_existing`` deletes a previous recording of the
        same name, which the screen only passes after asking.
        """
        if not self.is_monitoring:
            return OperationActionResult(
                False,
                "Start monitoring before starting experiment recording.",
            )
        if not str(output_directory).strip():
            return OperationActionResult(
                False,
                "Choose an experiment output folder before recording.",
            )
        try:
            root, metadata = self.plan_recording(
                operator=operator,
                output_directory=output_directory,
                started_at=started_at or datetime.now(UTC),
                description=description,
                electrolyser_id=electrolyser_id,
                notes=notes,
                experiment_id=experiment_id,
                extra=extra,
            )
            experiment_id = metadata.experiment_id
            existing = existing_recording(root, experiment_id)
            if existing is not None:
                if not replace_existing:
                    return OperationActionResult(
                        False,
                        f"A recording named {experiment_id!r} already exists "
                        f"in {root}.",
                    )
                remove_recording(existing)
            self._experiment_recorder.start(
                metadata=metadata,
                root_directory=root,
            )
        except Exception as error:
            return self._failure("start experiment recording", error)
        self._annotation_records.clear()
        self._annotations = ()
        return OperationActionResult(
            True,
            f"Recording experiment {experiment_id!r}.",
        )

    def stop_recording(self) -> OperationActionResult:
        try:
            self._experiment_recorder.stop()
        except Exception as error:
            return self._failure("stop experiment recording", error)
        return OperationActionResult(True, "Experiment recording completed.")

    @property
    def experiment_directory(self) -> Path | None:
        return self._experiment_recorder.experiment_directory

    def export_excel(self, directory: str | Path | None = None) -> OperationActionResult:
        try:
            path = self._experiment_recorder.export_excel(directory)
        except Exception as error:
            return self._failure("export Excel", error)
        return OperationActionResult(True, f"Excel exported to {path}")

    @property
    def run_started_at(self) -> datetime | None:
        """Start of the current run, or of the last one once stopped."""
        metadata = self._experiment_recorder.metadata
        return None if metadata is None else metadata.started_at

    @property
    def annotations(self) -> tuple[Annotation, ...]:
        """Notes for the current run (or the last one, once stopped), by time."""
        return self._annotations

    def annotations_between(
        self,
        start: float,
        end: float,
    ) -> tuple[Annotation, ...]:
        return tuple(
            note for note in self._annotations
            if start <= note.timestamp.timestamp() <= end
        )

    def nearest_reading(
        self,
        device_id: str,
        channel: str,
        timestamp: datetime,
    ) -> LiveMeasurementRow | None:
        history = self._measurement_histories.get((device_id, channel))
        return None if history is None else history.nearest(timestamp.timestamp())

    def add_annotation(
        self,
        kind: str,
        text: str,
        timestamp: datetime,
        *,
        origin: str = "typed",
        uncertainty_seconds: float | None = None,
        signal: tuple[str, str] | None = None,
    ) -> OperationActionResult:
        problem = self._annotation_time_problem(timestamp)
        if problem is not None:
            return OperationActionResult(False, problem)
        try:
            record = new_annotation(
                kind=kind, text=text, timestamp=timestamp, origin=origin,
                uncertainty_seconds=uncertainty_seconds, signal=signal,
            )
        except (TypeError, ValueError) as error:
            return OperationActionResult(False, str(error))
        return self._write_annotation(record, "Note added.")

    def edit_annotation(
        self,
        annotation_id: str,
        *,
        kind: str | None = None,
        text: str | None = None,
        timestamp: datetime | None = None,
        origin: str | None = None,
        uncertainty_seconds: float | None = None,
        signal: tuple[str, str] | None = None,
    ) -> OperationActionResult:
        current = self._annotation(annotation_id)
        if current is None:
            return OperationActionResult(False, "That note no longer exists.")
        if timestamp is not None:
            problem = self._annotation_time_problem(timestamp)
            if problem is not None:
                return OperationActionResult(False, problem)
        try:
            record = edited_annotation(
                current, kind=kind, text=text, timestamp=timestamp, origin=origin,
                uncertainty_seconds=uncertainty_seconds, signal=signal,
            )
        except (TypeError, ValueError) as error:
            return OperationActionResult(False, str(error))
        return self._write_annotation(
            record, "Note moved." if timestamp is not None else "Note updated."
        )

    def delete_annotation(self, annotation_id: str) -> OperationActionResult:
        if self._annotation(annotation_id) is None:
            return OperationActionResult(False, "That note no longer exists.")
        return self._write_annotation(deleted_annotation(annotation_id), "Note deleted.")

    def run_review_context(
        self,
        directory: str | Path | None = None,
    ) -> RunReviewContext:
        """Read a run's start notes, notes and review back from its folder."""
        folder = Path(directory) if directory is not None else self.experiment_directory
        if folder is None:
            raise RuntimeError("No experiment folder is available to review")
        metadata_path = folder / "metadata.json"
        if not metadata_path.is_file():
            raise ValueError("Choose an experiment folder containing metadata.json")
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        return RunReviewContext(
            directory=folder,
            experiment_id=str(metadata.get("experiment_id", folder.name)),
            start_notes=metadata.get("notes") or "",
            annotations=read_annotations(folder),
            review=latest_run_review(folder),
        )

    def save_run_review(
        self,
        directory: str | Path,
        overall_qc: str,
        end_notes: str,
    ) -> OperationActionResult:
        try:
            append_run_review(directory, RunReview(
                overall_qc=overall_qc,
                end_notes=end_notes.strip(),
                reviewed_at=datetime.now(UTC),
            ))
        except Exception as error:
            return self._failure("save the run review", error)
        return OperationActionResult(True, "Run review saved.")

    def _annotation(self, annotation_id: str) -> Annotation | None:
        return next(
            (note for note in self._annotations if note.annotation_id == annotation_id),
            None,
        )

    def _annotation_time_problem(self, timestamp: datetime) -> str | None:
        started_at = self._experiment_recorder.recording_started_at
        if started_at is None:
            return "Notes can only be added while recording."
        if timestamp.tzinfo is None:
            return "A note's time must include a timezone."
        if timestamp < started_at:
            return "That time is before this recording started."
        if timestamp > datetime.now(UTC) + _ANNOTATION_CLOCK_SLACK:
            return "A note cannot be placed in the future."
        return None

    def _write_annotation(
        self,
        record: AnnotationRecord,
        summary: str,
    ) -> OperationActionResult:
        if not self.is_recording:
            return OperationActionResult(
                False, "Notes can only be added or changed while recording."
            )
        try:
            self._experiment_recorder.record_annotation(record)
        except Exception as error:
            return self._failure("save the note", error)
        self._annotation_records.append(record)
        self._annotations = resolve_annotations(self._annotation_records)
        return OperationActionResult(True, summary)

    def collect_polling_results(self) -> int:
        """Drain queued batches; intended for a Tk ``after`` callback."""

        count = 0
        while True:
            try:
                batch = self._polling_service.results.get_nowait()
            except Empty:
                return count

            count += 1
            successful_ids: set[str] = set()
            gc_ids = {r.device_id for r in batch.measurements if r.channel == "run_number"}
            if gc_ids:
                current = {(r.device_id, r.channel) for r in batch.measurements}
                for key in tuple(self._measurements):
                    if key[0] in gc_ids and key not in current:
                        del self._measurements[key]
            for record in batch.measurements:
                measurement = record.measurement
                key = (record.device_id, record.channel)
                row = LiveMeasurementRow(
                    device_id=record.device_id,
                    channel=record.channel,
                    value=measurement.value,
                    unit=measurement.unit,
                    quality=measurement.quality.value,
                    timestamp=measurement.timestamp,
                )
                if record.device_id in gc_ids and self._measurements.get(key) == row:
                    successful_ids.add(record.device_id)
                    continue
                self._measurements[key] = row
                history = self._measurement_histories.setdefault(
                    key,
                    _ChannelHistory(self._history_limit),
                )
                history.append(row)
                successful_ids.add(record.device_id)

            # An output-off snapshot has no new V/I reading. Retain the last
            # reading visibly as stale, without inventing zero measurements.
            for record in batch.measurements:
                if record.channel == "output_enabled" and not record.measurement.value:
                    for channel in ("voltage", "current"):
                        key = (record.device_id, channel)
                        if key in self._measurements:
                            self._measurements[key] = replace(
                                self._measurements[key], quality=Quality.STALE.value)
                # A derived value that stopped being calculated must not look live.
                if record.device_id == EXCESS_FLOW_SOURCE and record.channel == "indicator_state":
                    stale = ("h2_fe", "co_fe") if record.measurement.value < STATE_EXCESS_AND_FE else ()
                    stale += ("excess_flow",) if record.measurement.value < STATE_EXCESS else ()
                    for channel in stale:
                        key = (EXCESS_FLOW_SOURCE, channel)
                        if key in self._measurements:
                            self._measurements[key] = replace(self._measurements[key], quality=Quality.STALE.value)

            for device_id in successful_ids:
                self._warnings.pop(device_id, None)
            for failure in batch.failures:
                self._warnings[failure.device_id] = (
                    f"{failure.error_type}: {failure.message}"
                )
                for key, row in tuple(self._measurements.items()):
                    if row.device_id == failure.device_id:
                        self._measurements[key] = replace(
                            row,
                            quality=Quality.STALE.value,
                        )
            self._events.extend(batch.events)

    def shutdown(self, *, wait_for_exports: bool = True) -> tuple[str, ...]:
        """Stop recording and polling for this screen.

        ``wait_for_exports=False`` is the operator's "close anyway": a
        stopped run's final exports are then left to finish in the
        background (or are cut short if the application exits).

        Does not disconnect devices - Operation and Diagnostics share one
        device manager, so device disconnection is only ever done centrally
        by ApplicationSession.close() (see HomeViewModel.close()).
        """

        failures: list[str] = []
        if self.leak_check is not None and self.leak_check.is_running:
            self.leak_check.stop()
            if not self.leak_check.join(10.0):
                self.leak_check.control.enter_global_safe_state()
                failures.append("Leak check did not stop; safe state requested.")
        if self.recipe_runner is not None and self.recipe_runner.is_running:
            self.recipe_runner.stop()
            if self.recipe_runner.join(10.0) is None and not self._experiment_recorder.is_finalising:
                failures.append("Recipe did not stop within 10 seconds.")
        for device_id in self._device_manager.device_ids:
            device = self._device_manager.get(device_id)
            if isinstance(device, SensirionSht45) and device.heater_phase == "heating":
                try:
                    self._control_service.execute(EnterDeviceSafeState(device_id))
                except Exception as error:
                    failures.append(f"Could not stop heating {device_id}: {error}")
        if self.is_recording and not self.waiting_for_gc:
            try:
                self._experiment_recorder.stop()
            except Exception as error:
                failures.append(
                    f"Could not stop recording: {type(error).__name__}: {error}"
                )
        # A run stopped just before closing may still be writing its exports.
        if wait_for_exports:
            self._experiment_recorder.wait_for_finalisation()
        if self.is_monitoring:
            try:
                self._polling_service.stop()
            except Exception as error:
                failures.append(
                    f"Could not stop monitoring: {type(error).__name__}: {error}"
                )
        return tuple(failures)

    @staticmethod
    def _failure(operation: str, error: Exception) -> OperationActionResult:
        return OperationActionResult(
            False,
            f"Could not {operation}: {type(error).__name__}: {error}",
            format_exc(),
        )

    @staticmethod
    def _validate_history_limit(value: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("Trend history limit must be an integer")
        if value < 2:
            raise ValueError("Trend history limit must be at least 2")

    @staticmethod
    def _validate_event_limit(value: int) -> None:
        if not isinstance(value, int) or isinstance(value, bool):
            raise TypeError("Event history limit must be an integer")
        if value <= 0:
            raise ValueError("Event history limit must be positive")

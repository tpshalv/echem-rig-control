"""Flow and current at a GC run's sample time, for FE and carbon balance.

Every polling batch passes through ``observe``: each MFC, outlet flow meter,
BPR flow and supply current is kept for two hours. When the GC confirms a
run (minutes after its sample left the cell), ``analyse`` averages those
readings over a window ending at the run's sample time and hands them to
``agilent_990_gc.analysis``. Which flow and current are used is set in the GC
settings (Settings > Instruments > Gas chromatograph).
"""

from bisect import bisect_left, bisect_right
from collections import deque
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from statistics import fmean
from threading import Lock
from typing import Any

from rig_control.devices.agilent_990_gc.analysis import AnalysisInputs, analyse
from rig_control.devices.agilent_990_gc.configuration import FLOW_AUTO, FLOW_INLET, FLOW_NONE, GcSettings
from rig_control.devices.mass_flow_controller import convert_mass_flow
from rig_control.devices.power_supply import PowerSupply
from rig_control.models import Quality
from rig_control.rig_profile import DeviceCapability, RigProfile

RETENTION_SECONDS = 2 * 3600.
#: With no reading inside the window, the nearest one this close is used.
NEAREST_SECONDS = 15.
_OUTLET_CAPABILITIES = (DeviceCapability.BACK_PRESSURE_CONTROLLER, DeviceCapability.MASS_FLOW_METER)


class GcAnalysisInputs:
    def __init__(self, manager, profile: RigProfile, *,
                 default_current_source: Callable[[], str] = lambda: "") -> None:
        self._manager, self._profile = manager, profile
        self._default_current_source = default_current_source
        self._lock = Lock()
        #: (device, channel) -> deque of (epoch seconds, value) in time order.
        self._history: dict[tuple[str, str], deque[tuple[float, float]]] = {}

    # -- which instruments -------------------------------------------------------

    def _roles(self, *capabilities: DeviceCapability) -> tuple[str, ...]:
        present = set(self._manager.device_ids)
        return tuple(role.device_id for capability in capabilities for role in self._profile.enabled_roles
                     if role.capability is capability and role.device_id in present)

    def inlet_ids(self) -> tuple[str, ...]:
        return self._roles(DeviceCapability.MASS_FLOW_CONTROLLER)

    def outlet_ids(self) -> tuple[str, ...]:
        """BPRs first, then outlet flow meters: the order 'auto' tries them in."""
        return self._roles(*_OUTLET_CAPABILITIES)

    def supply_ids(self) -> tuple[str, ...]:
        return tuple(key for key in self._manager.device_ids if isinstance(self._manager.get(key), PowerSupply))

    # -- history -----------------------------------------------------------------

    def observe(self, batch) -> None:
        flows = set(self.inlet_ids()) | set(self.outlet_ids())
        supplies = set(self.supply_ids())
        with self._lock:
            for record in batch.measurements:
                m = record.measurement
                if m.quality is not Quality.GOOD:
                    continue
                try:
                    if record.channel == "mass_flow" and record.device_id in flows:
                        value = convert_mass_flow(m.value, m.unit, "SCCM")
                    elif record.channel == "current" and record.device_id in supplies and m.unit == "A":
                        value = abs(m.value)
                    else:
                        continue
                except (TypeError, ValueError):
                    continue
                if value is None or value != value:
                    continue
                stamp = m.timestamp.timestamp()
                series = self._history.setdefault((record.device_id, record.channel), deque())
                if series and stamp <= series[-1][0]:
                    continue  # Same reading republished, or out of order
                series.append((stamp, float(value)))
                while series and series[0][0] < stamp - RETENTION_SECONDS:
                    series.popleft()

    def value_at(self, device_id: str, channel: str, centre: float, window_s: float) -> tuple[float | None, str]:
        """Mean over the preceding window, else the latest nearby reading."""
        with self._lock:
            series = list(self._history.get((device_id, channel), ()))
        if not series:
            return None, f"no {device_id} reading"
        stamps = [stamp for stamp, _value in series]
        low, high = bisect_left(stamps, centre - window_s), bisect_right(stamps, centre)
        if high > low:
            return fmean(value for _stamp, value in series[low:high]), ""
        preceding = [item for item in series if item[0] <= centre]
        if preceding and centre - preceding[-1][0] <= NEAREST_SECONDS:
            return preceding[-1][1], ""
        return None, f"no {device_id} reading near the sample time"

    def _transition_flags(self, centre: float) -> tuple[str, ...]:
        flags = []
        low = centre - 30.0
        with self._lock:
            history = tuple(self._history.items())
        for (device_id, channel), values in history:
            previous = None
            for stamp, value in values:
                if stamp < low or stamp > centre:
                    continue
                if previous is not None and abs(value - previous) > max(1e-9, abs(previous) * 0.02):
                    flags.append(f"{device_id} {channel} changed within 30 s of injection")
                    break
                previous = value
        return tuple(dict.fromkeys(flags))

    # -- inputs for one run --------------------------------------------------------

    def _flow(self, choice: str, centre: float, window: float) -> tuple[float | None, str, str, str]:
        """(sccm, source, kind, problem) for one flow choice."""
        if choice == FLOW_NONE:
            return None, "", "", "no fallback flow chosen"
        if choice == FLOW_INLET:
            total, problem = self._sum(self.inlet_ids(), centre, window)
            return total, FLOW_INLET, "inlet", problem
        candidates = self.outlet_ids() if choice == FLOW_AUTO else (choice,)
        if not candidates:
            return None, "", "", "no outlet BPR or flow meter on this rig"
        problems = []
        for device_id in candidates:
            value, problem = self.value_at(device_id, "mass_flow", centre, window)
            if value is not None:
                kind = "inlet" if device_id in self.inlet_ids() else "outlet"
                return value, device_id, kind, ""
            problems.append(problem)
        return None, "", "", "; ".join(problems)

    def _sum(self, device_ids: Iterable[str], centre: float, window: float) -> tuple[float | None, str]:
        device_ids = tuple(device_ids)
        if not device_ids:
            return None, "no inlet MFC on this rig"
        total = 0.0
        for device_id in device_ids:
            value, problem = self.value_at(device_id, "mass_flow", centre, window)
            if value is None:
                return None, problem
            total += value
        return total, ""

    def inputs(self, settings: GcSettings, sample_time: datetime | None) -> AnalysisInputs:
        if sample_time is None:
            problem = "the run has no sample time"
            return AnalysisInputs(flow_status=problem, current_status=problem, co2_inlet_status=problem)
        centre, window = sample_time.timestamp(), settings.averaging_window_s
        notes = []
        qc_flags = self._transition_flags(centre)
        flow, source, kind, problem = self._flow(settings.flow_source, centre, window)
        if flow is None and settings.flow_fallback != FLOW_NONE:
            fallback = self._flow(settings.flow_fallback, centre, window)
            if fallback[0] is not None:
                notes.append(f"flow source {settings.flow_source!r} unavailable ({problem}); "
                             f"used fallback {fallback[1]!r}")
                flow, source, kind, problem = fallback
            else:
                problem = f"{problem}; fallback {settings.flow_fallback!r}: {fallback[3]}"
        outlet, outlet_id = (flow, source) if kind == "outlet" else (None, "")
        if outlet is None:
            outlet, outlet_id, _kind, _problem = self._flow(FLOW_AUTO, centre, window)
        supply = settings.current_source or self._default_current_source() or next(iter(self.supply_ids()), "")
        if supply:
            current, current_problem = self.value_at(supply, "current", centre, window)
        else:
            current, current_problem = None, "no power supply on this rig"
        co2_ids = settings.co2_inlet_ids or self.inlet_ids()
        co2, co2_problem = self._sum(co2_ids, centre, window)
        inlet_total, _problem = self._sum(self.inlet_ids(), centre, window)
        return AnalysisInputs(
            flow_sccm=flow, flow_source=source, flow_kind=kind, flow_status=problem,
            current_a=current, current_source=supply, current_status=current_problem,
            co2_inlet_sccm=co2, co2_inlet_ids=tuple(co2_ids), co2_inlet_status=co2_problem,
            inlet_total_sccm=inlet_total, outlet_sccm=outlet, outlet_id=outlet_id or "",
            window_start=(sample_time - timedelta(seconds=window)).isoformat(),
            window_end=sample_time.isoformat(),
            notes=tuple(notes), qc_flags=qc_flags)

    def analyse(self, peaks: list[dict[str, Any]], sample_time: datetime | None,
                settings: GcSettings) -> dict[str, Any]:
        """The driver's analysis hook: FE and carbon balance for one confirmed run."""
        return analyse(peaks, self.inputs(settings, sample_time), fe_gases=settings.fe_gases)

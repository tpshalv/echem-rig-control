from __future__ import annotations

import tkinter as tk
from dataclasses import dataclass
from datetime import datetime
from math import ceil, floor, log10
from tkinter import font as tkfont
from tkinter import messagebox, ttk
from typing import TYPE_CHECKING

from rig_control.ui.common.theme import HAIRLINE, INFO_TEXT, MUTED_TEXT, SECTION_FONT
from rig_control.ui.common.widgets import HoverToolTip, VerticalScrolledFrame
from rig_control.ui.operation.annotation_overlay import PlotMapping
from rig_control.ui.operation.graph_reader import (
    GraphFrame,
    GraphReader,
    TraceGeometry,
    ValueAxis,
)
from rig_control.ui.operation.trend_window import (
    TIME_RANGES,
    padded_value_range,
)

if TYPE_CHECKING:
    from rig_control.ui.operation.annotation_ui import AnnotationHub


MAX_TRACES_PER_PANEL = 8
TRACE_COLOURS = (
    "#0067A3",
    "#D1495B",
    "#2E8B57",
    "#8A5FBF",
    "#D17A00",
    "#008C95",
    "#A23B72",
    "#596157",
)
RANGE_RELAX_FACTOR = 0.15
MODE_HINTS = {
    "reader": (
        "Double-click a trace to follow it (again to cycle)  •  "
        "Shift-click two points to measure  •  Esc clears"
    ),
    "note": "Click the graph to add a note at that time",
}
TIME_TICK_INTERVALS = (
    1,
    2,
    5,
    10,
    20,
    30,
    60,
    120,
    300,
    600,
    1_800,
    3_600,
    7_200,
    21_600,
    43_200,
)


NICE_STEP_FACTORS = (1, 2, 2.5, 5, 10)


def faded(colour: str, amount: float = 0.65) -> str:
    """Mix a #RRGGBB colour towards white, for traces behind a selected one."""

    channels = (int(colour[index:index + 2], 16) for index in (1, 3, 5))
    return "#" + "".join(
        f"{round(channel + (255 - channel) * amount):02X}" for channel in channels
    )


def value_axis_ticks(
    minimum: float,
    maximum: float,
    *,
    maximum_count: int = 4,
) -> tuple[float, ...]:
    """Return "nice", evenly spaced tick values covering the given range.

    Ticks are not forced to land exactly on minimum/maximum: with a
    reasonable step, the lowest and highest ticks naturally fall close to
    (but not exactly on) the ends of the range, which is enough to read the
    axis at a glance without needing separate always-shown min/max labels.
    """

    span = maximum - minimum
    if span <= 0 or maximum_count < 1:
        return ()
    raw_step = span / maximum_count
    magnitude = 10 ** floor(log10(raw_step))
    step = next(
        (
            factor * magnitude
            for factor in NICE_STEP_FACTORS
            if factor * magnitude >= raw_step
        ),
        NICE_STEP_FACTORS[-1] * magnitude,
    )
    ticks: list[float] = []
    value = ceil(minimum / step) * step
    while value <= maximum + step * 1e-9 and len(ticks) < maximum_count:
        ticks.append(value)
        value += step
    return tuple(ticks)


def time_axis_ticks(
    start: float,
    end: float,
    *,
    maximum_count: int = 7,
) -> tuple[tuple[float, str], ...]:
    """Return clock-aligned ticks using a human-friendly time interval."""

    span = max(0.0, end - start)
    target = span / max(1, maximum_count - 1)
    interval = next(
        (candidate for candidate in TIME_TICK_INTERVALS if candidate >= target),
        TIME_TICK_INTERVALS[-1],
    )
    first = ceil(start / interval) * interval
    last = floor(end / interval) * interval
    if last < first:
        first = last = round(((start + end) / 2) / interval) * interval
    time_format = "%H:%M:%S" if interval < 60 else "%H:%M"
    return tuple(
        (timestamp, datetime.fromtimestamp(timestamp).strftime(time_format))
        for timestamp in range(int(first), int(last) + 1, interval)
    )


@dataclass(frozen=True, slots=True)
class DashboardSignal:
    device_id: str
    channel: str
    label: str
    unit: str
    group: str
    quantity: str = ""
    is_setpoint: bool = False

    @property
    def key(self) -> tuple[str, str]:
        return (self.device_id, self.channel)

    @property
    def display_quantity(self) -> str:
        return self.quantity or self.channel.replace("_", " ").capitalize()


#: Shown in the four quadrants when the dashboard opens, in this order.
DEFAULT_PANEL_TITLES = ("Electrical", "Gas flow", "Humidity", "Pressure")
DENSITY_SETPOINT_CHANNEL = "current_density_setpoint"


def _fits(signals: list[DashboardSignal]) -> tuple[DashboardSignal, ...]:
    """Keep signals in order while the graph allows: two unit scales, eight traces."""

    kept: list[DashboardSignal] = []
    units: list[str] = []
    for signal in signals:
        unit = signal.unit or "value"
        if unit not in units and len(units) == 2:
            continue
        if len(kept) == MAX_TRACES_PER_PANEL:
            break
        if unit not in units:
            units.append(unit)
        kept.append(signal)
    return tuple(kept)


def default_panel_signals(
    signals: tuple[DashboardSignal, ...],
) -> tuple[tuple[DashboardSignal, ...], ...]:
    """The signals each default quadrant shows, from whatever the rig offers now.

    Electrical: current density drawn and its setpoint, with the measured
    voltage on the right axis (plain current when no active area is entered).
    Gas flow: each controller's flow and setpoint, then outlet meters and BPRs.
    Humidity: each probe's RH, the CO2-corrected value where it has one.
    Pressure: every measured pressure, setpoints left out.
    """

    def channel(device_id: str, name: str) -> DashboardSignal | None:
        return next((s for s in signals if s.key == (device_id, name)), None)

    electrical: list[DashboardSignal] = []
    for voltage in (s for s in signals if s.channel == "voltage"):
        device = voltage.device_id
        drawn = channel(device, "current_density")
        setpoint = channel(device, DENSITY_SETPOINT_CHANNEL)
        if drawn is None:
            drawn, setpoint = channel(device, "current"), channel(device, "current_limit")
        electrical += [s for s in (drawn, setpoint, voltage) if s is not None]

    flow_setpoints = {
        s.device_id: s for s in signals if s.channel == "setpoint" and s.group == "Flows"
    }
    controlled: list[DashboardSignal] = []
    outlets: list[DashboardSignal] = []
    for flow in (s for s in signals if s.channel == "mass_flow"):
        setpoint = flow_setpoints.get(flow.device_id)
        if setpoint is None:
            outlets.append(flow)
        else:
            controlled += [flow, setpoint]

    humidity: list[DashboardSignal] = []
    for signal in (s for s in signals if s.group == "Humidity"):
        corrected = channel(signal.device_id, "humidity_co2_corrected")
        if corrected is None or signal is corrected:
            humidity.append(signal)

    pressure = [s for s in signals if s.group == "Pressure" and not s.is_setpoint]
    return tuple(_fits(panel) for panel in (electrical, controlled + outlets, humidity, pressure))


def quadrant_layout(count: int) -> tuple[tuple[int, int, int], ...]:
    """Return row, column and column-span for one to four panels."""

    if count == 1:
        return ((0, 0, 2),)
    if count == 2:
        return ((0, 0, 1), (0, 1, 1))
    if count == 3:
        return ((0, 0, 2), (1, 0, 1), (1, 1, 1))
    if count == 4:
        return ((0, 0, 1), (0, 1, 1), (1, 0, 1), (1, 1, 1))
    raise ValueError("Dashboard must contain between one and four quadrants")


class MultiTraceCanvasRenderer:
    """Persistent canvas renderer supporting at most two unit scales."""

    def __init__(self, canvas) -> None:
        self._canvas = canvas
        self._axis = canvas.create_line(0, 0, 0, 0, state="hidden")
        self._right_axis = canvas.create_line(0, 0, 0, 0, state="hidden")
        self._empty = canvas.create_text(0, 0, state="hidden")
        self._left_unit = canvas.create_text(0, 0, state="hidden")
        self._right_unit = canvas.create_text(0, 0, state="hidden")
        self._time_ticks = tuple(
            (
                canvas.create_line(0, 0, 0, 0, state="hidden"),
                canvas.create_text(0, 0, state="hidden"),
            )
            for _ in range(7)
        )
        self._left_value_ticks = tuple(
            (
                canvas.create_line(0, 0, 0, 0, state="hidden"),
                canvas.create_text(0, 0, state="hidden"),
            )
            for _ in range(4)
        )
        self._right_value_ticks = tuple(
            (
                canvas.create_line(0, 0, 0, 0, state="hidden"),
                canvas.create_text(0, 0, state="hidden"),
            )
            for _ in range(4)
        )
        self._lines: dict[tuple[str, str], int] = {}
        self._displayed_ranges: dict[str, tuple[float, float]] = {}
        self.mapping: PlotMapping | None = None
        #: What the graph reader needs about the last drawn frame.
        self.frame: GraphFrame | None = None

    @property
    def item_count(self) -> int:
        return 35 + len(self._lines)

    def reset(self) -> None:
        """Forget any sticky axis ranges, e.g. when the signal set changes."""

        self._displayed_ranges.clear()

    def trace_nearest(self, x: float, y: float) -> tuple[str, str] | None:
        """The drawn trace passing closest to a point, judged at that x."""

        best: tuple[float, tuple[str, str]] | None = None
        for key, item in self._lines.items():
            if self._canvas.itemcget(item, "state") == "hidden":
                continue
            coordinates = self._canvas.coords(item)
            points = list(zip(coordinates[0::2], coordinates[1::2], strict=False))
            if not points:
                continue
            _px, py = min(points, key=lambda point: abs(point[0] - x))
            distance = abs(py - y)
            if best is None or distance < best[0]:
                best = (distance, key)
        return None if best is None else best[1]

    def _apply_sticky_range(
        self,
        unit: str,
        desired_min: float,
        desired_max: float,
    ) -> tuple[float, float]:
        """Damp axis rescaling: snap outward immediately, relax inward slowly.

        A tight-fit-every-redraw axis makes the trace visibly jump whenever
        the live window's min/max shifts by a small amount. Widening
        immediately keeps new data from ever being clipped off-screen;
        shrinking only gradually keeps the axis (and the trace) visually
        steady between redraws instead of constantly re-fitting.
        """

        previous = self._displayed_ranges.get(unit)
        if previous is None:
            result = (desired_min, desired_max)
        else:
            previous_min, previous_max = previous
            new_min = (
                desired_min
                if desired_min < previous_min
                else previous_min
                + (desired_min - previous_min) * RANGE_RELAX_FACTOR
            )
            new_max = (
                desired_max
                if desired_max > previous_max
                else previous_max
                + (desired_max - previous_max) * RANGE_RELAX_FACTOR
            )
            result = (new_min, new_max)
        self._displayed_ranges[unit] = result
        return result

    def draw(
        self,
        *,
        width: int,
        height: int,
        traces: tuple[
            tuple[DashboardSignal, tuple[object, ...], str], ...
        ],
        view_start: float | None,
        view_end: float | None,
        active: tuple[str, str] | None = None,
    ) -> tuple[float, float] | None:
        for item in self._lines.values():
            self._canvas.itemconfigure(item, state="hidden")
        self.mapping = None
        self.frame = None
        usable = tuple(
            (signal, readings, colour)
            for signal, readings, colour in traces
            if readings
        )
        if not usable:
            self._show_empty(width, height)
            return None

        all_times = [
            reading.timestamp.timestamp()
            for _signal, readings, _colour in usable
            for reading in readings
        ]
        data_start, data_end = min(all_times), max(all_times)
        selected_start = data_start if view_start is None else max(data_start, view_start)
        selected_end = data_end if view_end is None else min(data_end, view_end)
        if selected_end <= selected_start:
            selected_start, selected_end = data_start, data_end

        visible: list[tuple[DashboardSignal, tuple[object, ...], str]] = []
        for signal, readings, colour in usable:
            selected = tuple(
                reading
                for reading in readings
                if selected_start <= reading.timestamp.timestamp() <= selected_end
            )
            if selected:
                visible.append(
                    (signal, selected, colour)
                )
        if not visible:
            self._show_empty(width, height)
            return (selected_start, selected_end)

        units = tuple(dict.fromkeys(signal.unit or "value" for signal, _, _ in visible))
        left_unit = units[0]
        right_unit = units[1] if len(units) > 1 else None
        unit_quantities: dict[str, str] = {}
        for signal, _readings, _colour in visible:
            unit_quantities.setdefault(signal.unit or "value", signal.display_quantity)
        ranges: dict[str, tuple[float, float]] = {}
        for unit in units[:2]:
            values = [
                float(reading.value)
                for signal, readings, _colour in visible
                if (signal.unit or "value") == unit
                for reading in readings
            ]
            minimum, maximum = min(values), max(values)
            desired_min, desired_max = padded_value_range(minimum, maximum, unit)
            ranges[unit] = self._apply_sticky_range(unit, desired_min, desired_max)

        left, top = 60, 18
        right = width - (60 if right_unit else 16)
        bottom = height - 34
        self._canvas.itemconfigure(self._empty, state="hidden")
        self._canvas.coords(self._axis, left, top, left, bottom, right, bottom)
        self._canvas.itemconfigure(self._axis, fill=MUTED_TEXT, state="normal")
        if right_unit:
            self._canvas.coords(self._right_axis, right, top, right, bottom)
            self._canvas.itemconfigure(
                self._right_axis, fill=MUTED_TEXT, state="normal"
            )
        else:
            self._canvas.itemconfigure(self._right_axis, state="hidden")

        span = max(selected_end - selected_start, 1e-9)
        geometries: dict[tuple[str, str], TraceGeometry] = {}
        for signal, readings, colour in visible:
            unit = signal.unit or "value"
            if unit not in ranges:
                continue
            minimum, maximum = ranges[unit]
            points: list[tuple[float, float, float, float]] = []
            for reading in readings:
                timestamp = reading.timestamp.timestamp()
                value = float(reading.value)
                x = left + ((timestamp - selected_start) / span) * (right - left)
                y = bottom - ((value - minimum) / (maximum - minimum)) * (bottom - top)
                points.append((timestamp, value, x, y))
            geometries[signal.key] = TraceGeometry(signal.label, unit, tuple(points))
            item = self._lines.get(signal.key)
            if item is None:
                item = self._canvas.create_line(0, 0, 0, 0, state="hidden")
                self._lines[signal.key] = item
            if len(points) >= 2:
                is_active = signal.key == active
                self._canvas.coords(
                    item, *(value for point in points for value in point[2:])
                )
                self._canvas.itemconfigure(
                    item,
                    fill=colour if active is None or is_active else faded(colour),
                    width=3 if is_active else 2,
                    dash=(6, 4) if signal.is_setpoint else (),
                    state="normal",
                )
        if active in self._lines and active in geometries:
            self._canvas.tag_raise(self._lines[active])

        left_min, left_max = ranges[left_unit]
        self._set_text(
            self._left_unit,
            14,
            (top + bottom) / 2,
            f"{unit_quantities[left_unit]} ({left_unit})",
            "center",
            angle=90,
        )
        self._draw_value_ticks(
            self._left_value_ticks,
            minimum=left_min,
            maximum=left_max,
            axis_x=left,
            label_x=left - 6,
            anchor="e",
            gridline_end=right,
            top=top,
            bottom=bottom,
        )
        if right_unit:
            right_min, right_max = ranges[right_unit]
            self._set_text(
                self._right_unit,
                width - 14,
                (top + bottom) / 2,
                f"{unit_quantities[right_unit]} ({right_unit})",
                "center",
                angle=90,
            )
            self._draw_value_ticks(
                self._right_value_ticks,
                minimum=right_min,
                maximum=right_max,
                axis_x=right,
                label_x=right + 6,
                anchor="w",
                gridline_end=None,
                top=top,
                bottom=bottom,
            )
        else:
            self._canvas.itemconfigure(self._right_unit, state="hidden")
            for mark, label in self._right_value_ticks:
                self._canvas.itemconfigure(mark, state="hidden")
                self._canvas.itemconfigure(label, state="hidden")
        ticks = time_axis_ticks(selected_start, selected_end)
        for index, (mark, label) in enumerate(self._time_ticks):
            if index >= len(ticks):
                self._canvas.itemconfigure(mark, state="hidden")
                self._canvas.itemconfigure(label, state="hidden")
                continue
            timestamp, text = ticks[index]
            x = left + (timestamp - selected_start) / span * (right - left)
            self._canvas.coords(mark, x, bottom, x, bottom + 4)
            self._canvas.itemconfigure(mark, fill=MUTED_TEXT, state="normal")
            self._set_text(label, x, bottom + 7, text, "n")
        self.mapping = PlotMapping(left, top, right, bottom, selected_start, selected_end)
        self.frame = GraphFrame(
            self.mapping,
            tuple(ValueAxis(unit, *ranges[unit]) for unit in units[:2]),
            geometries,
        )
        return (selected_start, selected_end)

    def _draw_value_ticks(
        self,
        slots: tuple[tuple[int, int], ...],
        *,
        minimum: float,
        maximum: float,
        axis_x: float,
        label_x: float,
        anchor: str,
        gridline_end: float | None,
        top: float,
        bottom: float,
    ) -> None:
        ticks = value_axis_ticks(minimum, maximum, maximum_count=len(slots))
        for index, (mark, label) in enumerate(slots):
            if index >= len(ticks):
                self._canvas.itemconfigure(mark, state="hidden")
                self._canvas.itemconfigure(label, state="hidden")
                continue
            value = ticks[index]
            y = bottom - (value - minimum) / (maximum - minimum) * (bottom - top)
            if gridline_end is None:
                end_x = axis_x + 4
                colour = MUTED_TEXT
            else:
                end_x = gridline_end
                colour = HAIRLINE
            self._canvas.coords(mark, axis_x, y, end_x, y)
            self._canvas.itemconfigure(mark, fill=colour, state="normal")
            self._set_text(label, label_x, y, f"{value:.3g}", anchor)

    def _show_empty(self, width: int, height: int) -> None:
        for item in (
            self._axis,
            self._right_axis,
            self._left_unit,
            self._right_unit,
            *(item for pair in self._time_ticks for item in pair),
            *(item for pair in self._left_value_ticks for item in pair),
            *(item for pair in self._right_value_ticks for item in pair),
        ):
            self._canvas.itemconfigure(item, state="hidden")
        self._canvas.coords(self._empty, width / 2, height / 2)
        self._canvas.itemconfigure(
            self._empty,
            text="Add one or more live signals",
            fill=MUTED_TEXT,
            state="normal",
        )

    def _set_text(
        self,
        item: int,
        x: float,
        y: float,
        text: str,
        anchor: str,
        *,
        angle: int = 0,
    ) -> None:
        self._canvas.coords(item, x, y)
        self._canvas.itemconfigure(
            item,
            text=text,
            anchor=anchor,
            angle=angle,
            fill=MUTED_TEXT,
            state="normal",
        )


#: Short forms of channel names for the compact trace list.
SHORT_QUANTITIES = {
    "mass flow": "flow",
    "volumetric flow": "vol. flow",
    "totalized flow": "total",
    "flow setpoint": "set",
    "flow setpoint (calibrated)": "set (cal.)",
    "setpoint": "set",
    "absolute pressure": "P abs",
    "pressure": "P",
    "gas temperature": "gas T",
    "temperature": "T",
    "current draw": "I",
    "current": "I",
    "current limit": "I limit",
    "current setpoint": "I set",
    "current density": "J",
    "current density setpoint": "J set",
    "current density limit": "J limit",
    "voltage": "V",
    "humidity": "RH",
    "humidity (co2 corrected)": "RH (CO2 corr.)",
}
#: Order and titles of the signal groups in the add menu and quadrant titles.
GROUP_TITLES = {
    "Electrical": "Electrical",
    "Flows": "Gas flow",
    "Humidity": "Humidity",
    "Pressure": "Pressure",
    "Temperatures": "Temperature",
    "GC": "GC",
    "All": "Other",
}
TRACE_LIST_WIDTH = 175
NAVIGATION_HINT = "Wheel: zoom  •  drag: pan  •  solid: measured, dashed: setpoint/limit"


def _short_parts(signal: DashboardSignal) -> tuple[str, str]:
    device, separator, quantity = signal.label.partition(" — ")
    if not separator:
        return signal.label, ""
    return device, " " + SHORT_QUANTITIES.get(quantity.casefold(), quantity)


def short_label(signal: DashboardSignal) -> str:
    """Device name plus an abbreviated quantity, e.g. "Wet CO2 flow"."""

    return "".join(_short_parts(signal))


def fitted_text(text: str, available: int, measure) -> str:
    """Cut text to fit a pixel width, ending it with an ellipsis when cut."""

    if measure(text) <= available:
        return text
    while text and measure(text + "…") > available:
        text = text[:-1]
    return text.rstrip() + "…"


def fitted_label(signal: DashboardSignal, available: int, measure) -> str:
    """The short label cut to a width, shortening the device before the quantity."""

    device, quantity = _short_parts(signal)
    if quantity and measure(device + quantity) > available >= measure("…" + quantity) * 2:
        return fitted_text(device, available - measure(quantity), measure) + quantity
    return fitted_text(device + quantity, available, measure)


def panel_title(signals, default_title: str | None) -> str:
    """The quadrant's title: its default theme, or the groups it now shows."""

    if default_title is not None:
        return default_title
    groups = dict.fromkeys(GROUP_TITLES.get(signal.group, "Other") for signal in signals)
    return " + ".join(groups) if groups else "Empty"


class DashboardPanel(ttk.LabelFrame):
    def __init__(
        self,
        parent,
        *,
        signal_provider,
        history_provider,
        annotations: AnnotationHub | None = None,
        title: str = "LIVE GRAPH",
        default_signals=None,
    ) -> None:
        super().__init__(parent, text=title, padding=(8, 4, 8, 6))
        self._signal_provider = signal_provider
        self._history_provider = history_provider
        self._title = title
        #: Picks this panel's signals from those on offer, until the operator
        #: adds or removes signals themselves; kept so they can be restored.
        self._defaults_source = default_signals
        self._default_signals = default_signals
        self._offered: tuple[DashboardSignal, ...] = ()
        self._selected: dict[tuple[str, str], DashboardSignal] = {}
        self._visible: dict[tuple[str, str], tk.BooleanVar] = {}
        #: Each trace keeps its colour while it stays on the graph.
        self._colours: dict[tuple[str, str], str] = {}
        self._trace_rows: list[tuple[ttk.Label, DashboardSignal, tuple[tk.Widget, ...]]] = []
        self._view_start: float | None = None
        self._view_end: float | None = None
        self._follow_live = tk.BooleanVar(value=True)
        self._time_range = tk.StringVar(value="Last 10 minutes")
        self._pan_origin: tuple[int, float, float] | None = None
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        # One toolbar row: period, double-click modes, then the view toggles.
        toolbar = ttk.Frame(self)
        toolbar.grid(row=0, column=0, sticky="ew")
        range_picker = ttk.Combobox(
            toolbar,
            textvariable=self._time_range,
            values=tuple(TIME_RANGES),
            state="readonly",
            width=15,
        )
        range_picker.grid(row=0, column=0, padx=(0, 8))
        range_picker.bind("<<ComboboxSelected>>", lambda _event: self.reset_view())
        HoverToolTip(
            range_picker,
            "Up to 500 representative points are drawn for the period; "
            "the experiment recording keeps full resolution.",
        )
        self._reader_on = tk.BooleanVar(value=False)
        self._note_on = tk.BooleanVar(value=False)
        self._mode_buttons = [
            self._mode_button(toolbar, "Graph reader", self._reader_on, "reader")
        ]
        if annotations is not None:
            self._mode_buttons.append(
                self._mode_button(toolbar, "Add note", self._note_on, "note")
            )
        for column, button in enumerate(self._mode_buttons, start=1):
            button.grid(row=0, column=column, padx=(0, 4))
        follow = ttk.Checkbutton(
            toolbar,
            text="Follow live",
            variable=self._follow_live,
            command=self.refresh,
        )
        follow.grid(row=0, column=3, padx=(8, 0))
        HoverToolTip(follow, "Zooming or dragging the graph unticks this; tick it to return to live.")
        if annotations is not None:
            ttk.Checkbutton(
                toolbar, text="Show notes", variable=annotations.show,
                command=annotations.changed,
            ).grid(row=0, column=4, padx=(8, 0))

        # The graph, and beside it the traces it shows; drag the divider to
        # give the list more room.
        body = ttk.Panedwindow(self, orient="horizontal")
        body.grid(row=1, column=0, sticky="nsew", pady=(4, 0))
        self._canvas = tk.Canvas(
            body,
            background="white",
            highlightthickness=1,
            highlightbackground="#BBBBBB",
        )
        body.add(self._canvas, weight=1)
        side = ttk.Frame(body, width=TRACE_LIST_WIDTH, padding=(6, 0, 0, 0))
        side.grid_propagate(False)
        side.columnconfigure(0, weight=1)
        side.rowconfigure(0, weight=1)
        body.add(side, weight=0)
        self._trace_list = VerticalScrolledFrame(side)
        self._trace_list.grid(row=0, column=0, sticky="nsew")
        self._trace_list.content.bind(
            "<Configure>", lambda _event: self._fit_trace_names(), add="+"
        )
        self._add_button = ttk.Menubutton(side, text="+ Add signal")
        self._add_button.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        self._add_menu = tk.Menu(
            self._add_button, tearoff=False, postcommand=self._build_add_menu
        )
        self._add_button["menu"] = self._add_menu
        self._submenus: list[tk.Menu] = []

        self._mode_hint = ttk.Label(self, text=NAVIGATION_HINT, foreground=MUTED_TEXT)
        self._mode_hint.grid(row=2, column=0, sticky="w", pady=(3, 0))
        self._renderer = MultiTraceCanvasRenderer(self._canvas)
        self._reader = GraphReader(
            self._canvas,
            lambda: self._renderer.frame,
            on_selection=lambda _key: self.refresh(),
        )
        self._annotations = annotations
        self._note_ready = None
        self._notes = None
        if annotations is not None:
            from rig_control.ui.operation.annotation_ui import ChartAnnotations

            self._notes = ChartAnnotations(
                self._canvas, annotations,
                signal_at=self._renderer.trace_nearest,
                signal_label=lambda key: (
                    self._selected[key].label if key in self._selected else ".".join(key)
                ),
            )
            self._notes.adds_on_double_click = False
            self._notes.on_hint = self._note_hint
        self._canvas.bind("<Configure>", lambda _event: self.refresh())
        self._canvas.bind("<MouseWheel>", self._zoom)
        self._canvas.bind("<ButtonPress-1>", self._start_pan, add="+")
        self._canvas.bind("<B1-Motion>", self._pan)
        self._rebuild_trace_list()

    def refresh(self) -> None:
        self._offered = tuple(self._signal_provider())
        self._follow_defaults()
        traces = []
        for signal in self._selected.values():
            if not self._visible[signal.key].get():
                continue
            traces.append(
                (
                    signal,
                    self._history_provider(
                        *signal.key,
                        TIME_RANGES[self._time_range.get()],
                    ),
                    self._colours[signal.key],
                )
            )
        if self._follow_live.get():
            self._view_start = None
            self._view_end = None
        selected = self._renderer.draw(
            width=max(self._canvas.winfo_width(), 100),
            height=max(self._canvas.winfo_height(), 100),
            traces=tuple(traces),
            view_start=self._view_start,
            view_end=self._view_end,
            active=self._reader.selected,
        )
        if selected is not None and not self._follow_live.get():
            self._view_start, self._view_end = selected
        if self._notes is not None:
            self._notes.draw(self._renderer.mapping)
            if self.mode == "note":
                ready = (self._annotations.is_recording, self._renderer.mapping is not None)
                if ready != self._note_ready:
                    self._note_ready = ready
                    self._note_hint()
        self._reader.redraw()  # Last, so the crosshair sits above everything.

    def reset_view(self) -> None:
        self._view_start = None
        self._view_end = None
        self._follow_live.set(True)
        self.refresh()

    @property
    def mode(self) -> str | None:
        if self._reader_on.get():
            return "reader"
        if self._note_on.get():
            return "note"
        return None

    @property
    def title(self) -> str:
        return str(self.cget("text"))

    def _mode_button(self, parent, text: str, variable: tk.BooleanVar, mode: str):
        return tk.Checkbutton(
            parent, text=text, variable=variable, indicatoron=False,
            relief="raised", offrelief="raised", selectcolor="#CFE3F5",
            padx=8, pady=1, command=lambda: self._mode_pressed(mode),
        )

    def _note_hint(self, problem: str | None = None) -> None:
        if self._annotations is None or not self._annotations.is_recording:
            problem = "Start recording to add notes."
        elif self._renderer.mapping is None:
            problem = "Choose a signal with readings to place a note."
        self._mode_hint.configure(text=problem or MODE_HINTS["note"])

    def _mode_pressed(self, mode: str) -> None:
        if mode == "reader" and self._reader_on.get():
            self._note_on.set(False)
        if mode == "note" and self._note_on.get():
            self._reader_on.set(False)
        self._apply_mode()

    def _apply_mode(self) -> None:
        mode = self.mode
        self._reader.set_enabled(mode == "reader")
        cursor = {"reader": "crosshair", "note": "plus"}.get(mode, "")
        if self._notes is not None:
            self._notes.adds_on_double_click = mode == "note"
            self._notes.adds_on_click = mode == "note"
            self._notes.idle_cursor = cursor
        self._canvas.configure(cursor=cursor)
        self._pan_origin = None
        self._mode_hint.configure(text=MODE_HINTS.get(mode, NAVIGATION_HINT))
        self._note_ready = None
        self.refresh()

    def diagnostic_metrics(self) -> dict[str, int]:
        return {
            "selected_traces": len(self._selected),
            "visible_traces": sum(
                variable.get() for variable in self._visible.values()
            ),
            "canvas_items": self._renderer.item_count
            + self._reader.item_count
            + (self._notes.item_count if self._notes is not None else 0),
        }

    @property
    def signal_labels(self) -> tuple[str, ...]:
        return tuple(signal.label for signal in self._selected.values())

    # Choosing traces ------------------------------------------------------

    def _follow_defaults(self) -> None:
        """Show the default signals, picking up devices as they start reporting."""

        if self._default_signals is None:
            return
        wanted = self._default_signals(self._offered)
        if tuple(signal.key for signal in wanted) == tuple(self._selected):
            return
        self._set_signals(wanted)

    def _set_signals(self, signals) -> None:
        self._selected = {signal.key: signal for signal in signals}
        self._visible = {
            key: self._visible.get(key) or tk.BooleanVar(value=True) for key in self._selected
        }
        if self._reader.selected is not None and self._reader.selected not in self._selected:
            self._reader.clear()
        self._renderer.reset()
        self._rebuild_trace_list()

    def cannot_add(self, signal: DashboardSignal) -> str | None:
        """Why a signal cannot go on this graph, or None if it can."""

        if signal.key in self._selected:
            return "on graph"
        if len(self._selected) >= MAX_TRACES_PER_PANEL:
            return "graph full"
        units = {item.unit or "value" for item in self._selected.values()}
        if (signal.unit or "value") not in units and len(units) >= 2:
            return "third unit"
        return None

    def add_signal(self, signal: DashboardSignal) -> bool:
        reason = self.cannot_add(signal)
        if reason == "graph full":
            messagebox.showinfo(
                "Graph is full",
                f"A graph can contain up to {MAX_TRACES_PER_PANEL} signals.",
                parent=self,
            )
        elif reason == "third unit":
            messagebox.showinfo(
                "Too many unit scales",
                "A graph can use at most two different units. "
                "Use another quadrant for the additional signal.",
                parent=self,
            )
        if reason is not None:
            return False
        self._default_signals = None
        self._set_signals((*self._selected.values(), signal))
        self.refresh()
        return True

    def remove_signal(self, key: tuple[str, str]) -> None:
        if key not in self._selected:
            return
        self._default_signals = None
        self._set_signals(
            tuple(signal for signal in self._selected.values() if signal.key != key)
        )
        self.refresh()

    def remove_all(self) -> None:
        self._default_signals = None
        self._set_signals(())
        self.reset_view()

    def restore_defaults(self) -> None:
        if self._defaults_source is None:
            return
        self._default_signals = self._defaults_source
        self._set_signals(self._default_signals(self._offered))
        self.reset_view()

    def _build_add_menu(self) -> None:
        """Fill the add menu from the signals on offer right now."""

        self._offered = tuple(self._signal_provider())
        menu = self._add_menu
        menu.delete(0, "end")
        for submenu in self._submenus:
            submenu.destroy()
        self._submenus.clear()
        groups: dict[str, list[DashboardSignal]] = {group: [] for group in GROUP_TITLES}
        for signal in self._offered:
            groups.get(signal.group, groups["All"]).append(signal)
        for group, signals in groups.items():
            if not signals:
                continue
            submenu = tk.Menu(menu, tearoff=False)
            self._submenus.append(submenu)
            for signal in signals:
                reason = self.cannot_add(signal)
                unit = f" ({signal.unit})" if signal.unit else ""
                submenu.add_command(
                    label=signal.label + unit + (f"   — {reason}" if reason else ""),
                    state="disabled" if reason else "normal",
                    command=lambda signal=signal: self.add_signal(signal),
                )
            menu.add_cascade(label="Other" if group == "All" else group, menu=submenu)
        if not self._offered:
            menu.add_command(label="No live signals yet", state="disabled")
        menu.add_separator()
        following = self._defaults_source is None or self._default_signals is not None
        menu.add_command(
            label="Restore defaults",
            state="disabled" if following else "normal",
            command=self.restore_defaults,
        )
        menu.add_command(
            label="Remove all",
            state="normal" if self._selected else "disabled",
            command=self.remove_all,
        )

    # Trace list -----------------------------------------------------------

    def _rebuild_trace_list(self) -> None:
        self._colours = {
            key: colour for key, colour in self._colours.items() if key in self._selected
        }
        for key in self._selected:
            if key not in self._colours:
                used = set(self._colours.values())
                self._colours[key] = next(
                    (colour for colour in TRACE_COLOURS if colour not in used),
                    TRACE_COLOURS[len(self._colours) % len(TRACE_COLOURS)],
                )
        for child in self._trace_list.content.winfo_children():
            child.destroy()
        self._trace_rows.clear()
        background = ttk.Style().lookup("TFrame", "background") or "SystemButtonFace"
        for index, signal in enumerate(self._selected.values()):
            row = ttk.Frame(self._trace_list.content)
            row.grid(row=index, column=0, sticky="ew")
            row.columnconfigure(2, weight=1)
            check = ttk.Checkbutton(
                row, variable=self._visible[signal.key], command=self._visibility_changed
            )
            check.grid(row=0, column=0)
            swatch = tk.Canvas(
                row, width=22, height=12, highlightthickness=0, background=background
            )
            swatch.create_line(
                2, 6, 20, 6, fill=self._colours[signal.key], width=2,
                dash=(4, 3) if signal.is_setpoint else (),
            )
            swatch.grid(row=0, column=1, padx=(0, 4))
            name = ttk.Label(row, text=short_label(signal))
            name.grid(row=0, column=2, sticky="w")
            remove = ttk.Label(row, text="✕", foreground=MUTED_TEXT, cursor="hand2")
            remove.grid(row=0, column=3, padx=(4, 0))
            remove.bind("<Button-1>", lambda _event, key=signal.key: self.remove_signal(key))
            unit = f" ({signal.unit})" if signal.unit else ""
            HoverToolTip(name, signal.label + unit)
            HoverToolTip(swatch, signal.label + unit)
            HoverToolTip(remove, "Remove from this graph")
            for widget in (name, swatch):
                widget.bind(
                    "<Button-1>", lambda _event, key=signal.key: self._toggle_visible(key)
                )
            self._trace_rows.append((name, signal, (check, swatch, remove)))
        if not self._selected:
            ttk.Label(
                self._trace_list.content, text="No traces yet", foreground=MUTED_TEXT
            ).grid(row=0, column=0, sticky="w", pady=(2, 0))
        self._show_visibility()
        self._fit_trace_names()
        self.configure(
            text=panel_title(
                self._selected.values(),
                self._title if self._default_signals is not None else None,
            )
        )

    def _toggle_visible(self, key: tuple[str, str]) -> None:
        variable = self._visible[key]
        variable.set(not variable.get())
        self._visibility_changed()

    def _visibility_changed(self) -> None:
        self._show_visibility()
        self.refresh()

    def _show_visibility(self) -> None:
        for name, signal, _others in self._trace_rows:
            shown = self._visible[signal.key].get()
            name.configure(foreground="" if shown else MUTED_TEXT)

    def _fit_trace_names(self) -> None:
        """Shorten names with an ellipsis to the list's width."""

        width = self._trace_list.content.winfo_width()
        if width <= 1:
            return
        measure = tkfont.nametofont("TkDefaultFont").measure
        for name, signal, others in self._trace_rows:
            fixed = sum(widget.winfo_reqwidth() for widget in others) + 12
            name.configure(text=fitted_label(signal, width - fixed, measure))

    # Navigation -----------------------------------------------------------

    def _zoom(self, event: tk.Event) -> str:
        if self._view_start is None or self._view_end is None:
            self._follow_live.set(False)
            self.refresh()
        if self._view_start is None or self._view_end is None:
            return "break"
        factor = 0.8 if event.delta > 0 else 1.25
        width = max(self._canvas.winfo_width(), 1)
        fraction = min(max(event.x / width, 0.0), 1.0)
        span = self._view_end - self._view_start
        anchor = self._view_start + span * fraction
        new_span = max(span * factor, 1.0)
        self._view_start = anchor - new_span * fraction
        self._view_end = self._view_start + new_span
        self._follow_live.set(False)
        self.refresh()
        return "break"

    def _start_pan(self, event: tk.Event) -> None:
        if self._view_start is None or self._view_end is None:
            self._follow_live.set(False)
            self.refresh()
        if self._view_start is not None and self._view_end is not None:
            self._pan_origin = (event.x, self._view_start, self._view_end)

    def _pan(self, event: tk.Event) -> None:
        if self._pan_origin is None:
            return
        origin_x, start, end = self._pan_origin
        shift = -(event.x - origin_x) / max(self._canvas.winfo_width(), 1) * (end - start)
        self._view_start = start + shift
        self._view_end = end + shift
        self._follow_live.set(False)
        self.refresh()


class LiveDashboardWindow:
    def __init__(
        self,
        parent,
        *,
        signal_provider,
        history_provider,
        on_close,
        annotations: AnnotationHub | None = None,
    ) -> None:
        self._on_close = on_close
        self._window = tk.Toplevel(parent)
        self._window.title("Comprehensive live dashboard")
        self._window.geometry("1200x760")
        self._window.minsize(850, 560)
        self._window.protocol("WM_DELETE_WINDOW", self.close)
        self._window.columnconfigure(0, weight=1)
        self._window.rowconfigure(1, weight=1)

        header = ttk.Frame(self._window, padding=(10, 8))
        header.grid(row=0, column=0, sticky="ew")
        ttk.Label(header, text="Live dashboard", font=SECTION_FONT).grid(
            row=0, column=0, padx=(0, 12)
        )
        ttk.Label(header, text="Quadrants:").grid(row=0, column=1)
        self._count = tk.IntVar(value=4)
        count = ttk.Spinbox(
            header,
            from_=1,
            to=4,
            width=4,
            textvariable=self._count,
            command=self._apply_layout,
        )
        count.grid(row=0, column=2, padx=(4, 12))
        count.bind("<Return>", lambda _event: self._apply_layout())
        ttk.Label(
            header,
            text="Mouse wheel: zoom time  •  drag: pan  •  tick Follow live to return to live",
        ).grid(row=0, column=3)

        self._body = ttk.Frame(self._window, padding=(8, 0, 8, 8))
        self._body.grid(row=1, column=0, sticky="nsew")
        self._panels = tuple(
            DashboardPanel(
                self._body,
                signal_provider=signal_provider,
                history_provider=history_provider,
                annotations=annotations,
                title=title,
                default_signals=lambda offered, index=index: default_panel_signals(offered)[index],
            )
            for index, title in enumerate(DEFAULT_PANEL_TITLES)
        )
        self._apply_layout()
        self.refresh()

    @property
    def exists(self) -> bool:
        return bool(self._window.winfo_exists())

    def focus(self) -> None:
        self._window.deiconify()
        self._window.lift()
        self._window.focus_set()

    def refresh(self) -> None:
        if not self.exists:
            return
        for panel in self._panels[: self._valid_count()]:
            panel.refresh()

    def close(self) -> None:
        if self.exists:
            self._window.destroy()
        self._on_close()

    @property
    def panels(self) -> tuple[DashboardPanel, ...]:
        return self._panels

    def diagnostic_metrics(self) -> dict[str, int]:
        active = self._panels[: self._valid_count()]
        panel_metrics = tuple(panel.diagnostic_metrics() for panel in active)
        return {
            "active_quadrants": len(active),
            "selected_traces": sum(
                metrics["selected_traces"] for metrics in panel_metrics
            ),
            "visible_traces": sum(
                metrics["visible_traces"] for metrics in panel_metrics
            ),
            "canvas_items": sum(
                metrics["canvas_items"] for metrics in panel_metrics
            ),
        }

    def _valid_count(self) -> int:
        try:
            return min(max(int(self._count.get()), 1), 4)
        except (TypeError, ValueError, tk.TclError):
            return 4

    def _apply_layout(self) -> None:
        count = self._valid_count()
        self._count.set(count)
        for panel in self._panels:
            panel.grid_forget()
        for row in range(2):
            self._body.rowconfigure(row, weight=1)
        for column in range(2):
            self._body.columnconfigure(column, weight=1)
        for panel, (row, column, span) in zip(
            self._panels,
            quadrant_layout(count),
            strict=False,
        ):
            panel.grid(
                row=row,
                column=column,
                columnspan=span,
                sticky="nsew",
                padx=8,
                pady=8,
            )

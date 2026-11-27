from __future__ import annotations

import tkinter as tk
from dataclasses import dataclass
from datetime import datetime
from math import ceil, floor, log10
from tkinter import messagebox, ttk
from typing import TYPE_CHECKING

from rig_control.ui.common.theme import HAIRLINE, INFO_TEXT, MUTED_TEXT, SECTION_FONT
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
    "note": "Double-click the graph to add a note at that time",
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
        super().__init__(parent, text=title, padding=10)
        self._signal_provider = signal_provider
        self._history_provider = history_provider
        #: Picks this panel's signals from those on offer, until the operator
        #: adds or clears signals themselves.
        self._default_signals = default_signals
        self._selected: dict[tuple[str, str], DashboardSignal] = {}
        self._visible: dict[tuple[str, str], tk.BooleanVar] = {}
        self._legend_widgets: list[tk.Widget] = []
        self._view_start: float | None = None
        self._view_end: float | None = None
        self._follow_live = tk.BooleanVar(value=True)
        self._time_range = tk.StringVar(value="Last 10 minutes")
        self._pan_origin: tuple[int, float, float] | None = None
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)

        controls = ttk.Frame(self)
        controls.grid(row=0, column=0, sticky="ew")
        controls.columnconfigure(1, weight=1)
        self._group = ttk.Combobox(
            controls,
            values=("All", "Temperatures", "Flows", "Humidity", "Pressure", "Electrical"),
            state="readonly",
            width=14,
        )
        self._group.set("All")
        self._group.grid(row=0, column=0, padx=(0, 4))
        self._signal = ttk.Combobox(controls, state="readonly")
        self._signal.grid(row=0, column=1, sticky="ew", padx=(0, 4))
        ttk.Button(controls, text="Add", command=self._add_selected).grid(
            row=0, column=2, padx=(0, 4)
        )
        range_picker = ttk.Combobox(
            controls,
            textvariable=self._time_range,
            values=tuple(TIME_RANGES),
            state="readonly",
            width=16,
        )
        range_picker.grid(row=0, column=3, padx=(0, 4))
        range_picker.bind(
            "<<ComboboxSelected>>",
            lambda _event: self.reset_view(),
        )
        ttk.Button(controls, text="Reset", command=self.reset_view).grid(
            row=0, column=4
        )
        ttk.Button(controls, text="Clear", command=self._clear_signals).grid(
            row=0, column=5, padx=(4, 0)
        )
        ttk.Checkbutton(
            controls,
            text="Follow live",
            variable=self._follow_live,
            command=self.refresh,
        ).grid(row=0, column=6, padx=(8, 0))
        if annotations is not None:
            ttk.Checkbutton(
                controls, text="Show notes", variable=annotations.show,
                command=annotations.changed,
            ).grid(row=0, column=7, padx=(8, 0))
        self._group.bind("<<ComboboxSelected>>", lambda _event: self._refresh_choices())

        # What a double-click does depends on which mode button is pressed in;
        # pressing one releases the other, and pressing it again turns it off.
        modes = ttk.Frame(controls)
        modes.grid(row=1, column=0, columnspan=8, sticky="ew", pady=(4, 0))
        modes.columnconfigure(2, weight=1)
        self._reader_on = tk.BooleanVar(value=False)
        self._note_on = tk.BooleanVar(value=False)
        self._mode_buttons = [
            self._mode_button(modes, "Graph reader", self._reader_on, "reader")
        ]
        if annotations is not None:
            self._mode_buttons.append(
                self._mode_button(modes, "Add note", self._note_on, "note")
            )
        for column, button in enumerate(self._mode_buttons):
            button.grid(row=0, column=column, padx=(0, 4))
        self._mode_hint = ttk.Label(modes, foreground=MUTED_TEXT)
        self._mode_hint.grid(row=0, column=2, sticky="w", padx=(8, 0))

        self._legend = ttk.Frame(self)
        self._legend.grid(row=1, column=0, sticky="ew", pady=(4, 2))
        self._canvas = tk.Canvas(
            self,
            background="white",
            highlightthickness=1,
            highlightbackground="#BBBBBB",
        )
        self._canvas.grid(row=2, column=0, sticky="nsew")
        ttk.Label(
            self,
            text=(
                "Measured: solid; setpoint/limit: dashed. "
                "Up to 500 representative points are displayed for this period; "
                "full-resolution data is retained in the experiment recording."
            ),
            foreground=MUTED_TEXT,
        ).grid(row=3, column=0, sticky="w", pady=(3, 0))
        self._renderer = MultiTraceCanvasRenderer(self._canvas)
        self._reader = GraphReader(
            self._canvas,
            lambda: self._renderer.frame,
            on_selection=lambda _key: self.refresh(),
        )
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
        self._canvas.bind("<Configure>", lambda _event: self.refresh())
        self._canvas.bind("<MouseWheel>", self._zoom)
        self._canvas.bind("<ButtonPress-1>", self._start_pan)
        self._canvas.bind("<B1-Motion>", self._pan)
        self._refresh_choices()

    def refresh(self) -> None:
        self._refresh_choices()
        self._follow_defaults()
        traces = []
        for index, signal in enumerate(self._selected.values()):
            if not self._visible[signal.key].get():
                continue
            traces.append(
                (
                    signal,
                    self._history_provider(
                        *signal.key,
                        TIME_RANGES[self._time_range.get()],
                    ),
                    TRACE_COLOURS[index % len(TRACE_COLOURS)],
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

    def _mode_button(self, parent, text: str, variable: tk.BooleanVar, mode: str):
        return tk.Checkbutton(
            parent, text=text, variable=variable, indicatoron=False,
            relief="raised", offrelief="raised", selectcolor="#CFE3F5",
            padx=8, pady=1, command=lambda: self._mode_pressed(mode),
        )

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
            self._notes.idle_cursor = cursor
        self._canvas.configure(cursor=cursor)
        self._mode_hint.configure(text=MODE_HINTS.get(mode, ""))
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

    def _follow_defaults(self) -> None:
        """Show the default signals, picking up devices as they start reporting."""

        if self._default_signals is None:
            return
        wanted = self._default_signals(self._offered)
        if tuple(signal.key for signal in wanted) == tuple(self._selected):
            return
        self._selected = {signal.key: signal for signal in wanted}
        self._visible = {
            key: self._visible.get(key) or tk.BooleanVar(value=True) for key in self._selected
        }
        self._renderer.reset()
        self._rebuild_legend()

    def _stop_following_defaults(self) -> None:
        self._default_signals = None

    def _refresh_choices(self) -> None:
        group = self._group.get()
        self._offered = tuple(self._signal_provider())
        choices = tuple(
            signal
            for signal in self._offered
            if group == "All" or signal.group == group
        )
        self._choice_map = {signal.label: signal for signal in choices}
        self._signal.configure(values=tuple(self._choice_map))
        if self._signal.get() not in self._choice_map:
            self._signal.set(next(iter(self._choice_map), ""))

    def _add_selected(self) -> None:
        signal = self._choice_map.get(self._signal.get())
        if signal is None or signal.key in self._selected:
            return
        if len(self._selected) >= MAX_TRACES_PER_PANEL:
            messagebox.showinfo(
                "Graph is full",
                f"A graph can contain up to {MAX_TRACES_PER_PANEL} signals.",
                parent=self,
            )
            return
        units = {item.unit or "value" for item in self._selected.values()}
        units.add(signal.unit or "value")
        if len(units) > 2:
            messagebox.showinfo(
                "Too many unit scales",
                "A graph can use at most two different units. Use another quadrant for the additional signal.",
                parent=self,
            )
            return
        self._stop_following_defaults()
        self._selected[signal.key] = signal
        self._visible[signal.key] = tk.BooleanVar(value=True)
        self._rebuild_legend()
        self.refresh()

    def _rebuild_legend(self) -> None:
        for widget in self._legend_widgets:
            widget.destroy()
        self._legend_widgets.clear()
        for column, signal in enumerate(self._selected.values()):
            colour = TRACE_COLOURS[column % len(TRACE_COLOURS)]
            checkbox = tk.Checkbutton(
                self._legend,
                text=signal.label,
                variable=self._visible[signal.key],
                command=self.refresh,
                foreground=colour,
                selectcolor="white",
            )
            checkbox.grid(row=0, column=column, sticky="w", padx=(0, 8))
            self._legend_widgets.append(checkbox)

    def _clear_signals(self) -> None:
        self._stop_following_defaults()
        self._selected.clear()
        self._visible.clear()
        self._rebuild_legend()
        self._renderer.reset()
        self._reader.clear()
        self.reset_view()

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
            text="Mouse wheel: zoom time  •  drag: pan  •  Reset: return to live",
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

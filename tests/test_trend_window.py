from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from rig_control.ui.operation.trend_window import (
    TrendCanvasRenderer,
    padded_value_range,
)
from rig_control.ui.operation.dashboard_window import (
    DashboardSignal,
    MultiTraceCanvasRenderer,
    default_panel_signals,
    quadrant_layout,
    time_axis_ticks,
    value_axis_ticks,
)


class FakeCanvas:
    def __init__(self) -> None:
        self.created = 0
        self.configured: dict[int, dict] = {}

    def _create(self, *_args, **_kwargs) -> int:
        self.created += 1
        return self.created

    create_line = _create
    create_text = _create
    create_oval = _create

    def coords(self, *_args) -> None:
        pass

    def itemconfigure(self, item, *_args, **kwargs) -> None:
        self.configured[item] = kwargs


def test_chart_range_adds_space_around_nearly_flat_temperature() -> None:
    minimum, maximum = padded_value_range(21.9, 22.1, "degC")

    assert minimum < 21.9
    assert maximum > 22.1


def test_chart_range_keeps_percentage_axis_physical() -> None:
    assert padded_value_range(0.0, 2.0, "%") == (0.0, 2.2)
    assert padded_value_range(99.0, 100.0, "%RH") == (98.0, 100.0)


def test_chart_renderer_reuses_items_between_refreshes() -> None:
    canvas = FakeCanvas()
    renderer = TrendCanvasRenderer(canvas)

    def draw(point_count: int) -> None:
        renderer.draw(
            bounds=(10, 10, 100, 100),
            points=[(float(index), float(index)) for index in range(point_count)],
            colours=["blue"] * point_count,
            maximum_text="10",
            minimum_text="0",
            first_time_text="12:00:00",
            last_time_text="12:01:00",
        )

    assert canvas.created == 7
    draw(3)
    assert canvas.created == 10
    draw(3)
    draw(2)
    renderer.show_empty(200, 100)
    assert canvas.created == 10
    draw(5)
    assert canvas.created == 12


def test_dashboard_quadrants_fill_available_layout() -> None:
    assert quadrant_layout(1) == ((0, 0, 2),)
    assert quadrant_layout(2) == ((0, 0, 1), (0, 1, 1))
    assert quadrant_layout(3)[0] == (0, 0, 2)
    assert len(quadrant_layout(4)) == 4


def test_dashboard_time_ticks_use_clean_clock_boundaries() -> None:
    start = datetime(2026, 8, 24, 12, 0, 3).timestamp()
    end = datetime(2026, 8, 24, 13, 0, 3).timestamp()

    ticks = time_axis_ticks(start, end)

    assert [label for _timestamp, label in ticks] == [
        "12:10",
        "12:20",
        "12:30",
        "12:40",
        "12:50",
        "13:00",
    ]


def test_dashboard_value_ticks_use_nice_round_numbers() -> None:
    assert value_axis_ticks(0.0, 100.0) == (0.0, 25.0, 50.0, 75.0)
    assert value_axis_ticks(-10.0, 10.0) == (-10.0, -5.0, 0.0, 5.0)


def test_dashboard_value_ticks_stay_within_bounds() -> None:
    ticks = value_axis_ticks(21.9, 22.34)

    assert ticks
    assert all(21.9 <= tick <= 22.34 for tick in ticks)


def test_dashboard_value_ticks_empty_for_zero_span() -> None:
    assert value_axis_ticks(5.0, 5.0) == ()


def test_multi_trace_renderer_draws_value_ticks_covering_the_range() -> None:
    canvas = FakeCanvas()
    renderer = MultiTraceCanvasRenderer(canvas)
    start = datetime(2026, 8, 24, tzinfo=UTC)
    signal = DashboardSignal("sensor", "temperature", "Temperature", "degC", "Temperatures")
    readings = tuple(
        SimpleNamespace(value=float(index) * 10, timestamp=start + timedelta(seconds=index))
        for index in range(10)
    )

    renderer.draw(
        width=600,
        height=300,
        traces=((signal, readings, "blue"),),
        view_start=None,
        view_end=None,
    )

    assert len(renderer._left_value_ticks) == 4
    assert renderer.item_count == 35 + 1


def _rig_signals(*, area: bool) -> tuple[DashboardSignal, ...]:
    s = DashboardSignal
    signals = [
        s("psu", "voltage", "PSU — Voltage", "V", "Electrical"),
        s("psu", "voltage_setpoint", "PSU — Voltage limit", "V", "Electrical", is_setpoint=True),
        s("psu", "current", "PSU — Current draw", "mA", "Electrical"),
        s("psu", "current_limit", "PSU — Current setpoint", "mA", "Electrical", is_setpoint=True),
        s("wet", "mass_flow", "Wet CO2 — Mass flow", "SCCM", "Flows"),
        s("wet", "setpoint", "Wet CO2 — Flow setpoint", "SCCM", "Flows", is_setpoint=True),
        s("wet", "volumetric_flow", "Wet CO2 — Volumetric flow", "CCM", "Flows"),
        s("wet", "absolute_pressure", "Wet CO2 — Pressure", "bara", "Pressure"),
        s("dry", "mass_flow", "Dry CO2 — Mass flow", "SCCM", "Flows"),
        s("dry", "setpoint", "Dry CO2 — Flow setpoint", "SCCM", "Flows", is_setpoint=True),
        s("dry", "absolute_pressure", "Dry CO2 — Pressure", "bara", "Pressure"),
        s("bpr", "mass_flow", "Outlet BPR — Mass flow", "SCCM", "Flows"),
        s("bpr", "setpoint", "Outlet BPR — Setpoint", "bara", "Pressure", is_setpoint=True),
        s("bpr", "absolute_pressure", "Outlet BPR — Pressure", "bara", "Pressure"),
        s("rh_in", "humidity", "Inlet RH — Humidity", "%RH", "Humidity"),
        s("rh_in", "humidity_co2_corrected", "Inlet RH — Humidity (CO2 corrected)", "%RH", "Humidity"),
        s("rh_out", "humidity", "Outlet RH — Humidity", "%RH", "Humidity"),
        s("rh_in", "temperature", "Inlet RH — Temperature", "degC", "Temperatures"),
    ]
    if area:
        signals += [
            s("psu", "current_density", "PSU — Current density", "mA/cm²", "Electrical"),
            s("psu", "current_density_setpoint", "PSU — Current density setpoint", "mA/cm²",
              "Electrical", is_setpoint=True),
        ]
    return tuple(signals)


def _channels(panel) -> list[tuple[str, str]]:
    return [signal.key for signal in panel]


def test_dashboard_opens_with_electrical_flow_humidity_and_pressure_graphs() -> None:
    electrical, flows, humidity, pressure = default_panel_signals(_rig_signals(area=True))

    # Density drawn and set on the left axis, measured voltage on the right.
    assert _channels(electrical) == [
        ("psu", "current_density"), ("psu", "current_density_setpoint"), ("psu", "voltage"),
    ]
    # Each controller with its setpoint, then the outlet; a BPR's setpoint is a pressure.
    assert _channels(flows) == [
        ("wet", "mass_flow"), ("wet", "setpoint"), ("dry", "mass_flow"), ("dry", "setpoint"),
        ("bpr", "mass_flow"),
    ]
    assert _channels(humidity) == [("rh_in", "humidity_co2_corrected"), ("rh_out", "humidity")]
    assert _channels(pressure) == [
        ("wet", "absolute_pressure"), ("dry", "absolute_pressure"), ("bpr", "absolute_pressure"),
    ]


def test_dashboard_electrical_graph_uses_current_until_an_area_is_entered() -> None:
    electrical = default_panel_signals(_rig_signals(area=False))[0]
    assert _channels(electrical) == [("psu", "current"), ("psu", "current_limit"), ("psu", "voltage")]


def test_dashboard_defaults_keep_to_two_unit_scales() -> None:
    signals = _rig_signals(area=False) + (
        DashboardSignal("dp", "measurement", "Cell dP — Measurement", "Pa", "Pressure"),
        DashboardSignal("gauge", "pressure", "Gauge — Pressure", "psig", "Pressure"),
    )
    pressure = default_panel_signals(signals)[3]
    assert {signal.unit for signal in pressure} == {"bara", "Pa"}


def test_dashboard_defaults_are_empty_before_any_device_reports() -> None:
    assert default_panel_signals(()) == ((), (), (), ())


def test_dashboard_signal_quantity_falls_back_to_humanized_channel() -> None:
    explicit = DashboardSignal(
        "ps", "current", "Supply — Current draw", "A", "Electrical", "Current draw"
    )
    assert explicit.display_quantity == "Current draw"

    fallback = DashboardSignal("mfc", "mass_flow", "MFC — Mass flow", "sccm", "Flows")
    assert fallback.display_quantity == "Mass flow"


def test_dashboard_axis_title_uses_signal_quantity_not_group() -> None:
    canvas = FakeCanvas()
    renderer = MultiTraceCanvasRenderer(canvas)
    start = datetime(2026, 8, 24, tzinfo=UTC)
    signal = DashboardSignal(
        "ps", "current", "Supply — Current draw", "A", "Electrical", "Current draw"
    )
    readings = tuple(
        SimpleNamespace(value=float(index), timestamp=start + timedelta(seconds=index))
        for index in range(3)
    )

    renderer.draw(
        width=600,
        height=300,
        traces=((signal, readings, "blue"),),
        view_start=None,
        view_end=None,
    )

    assert canvas.configured[renderer._left_unit]["text"] == "Current draw (A)"


def test_sticky_range_widens_immediately_but_shrinks_gradually() -> None:
    canvas = FakeCanvas()
    renderer = MultiTraceCanvasRenderer(canvas)

    first = renderer._apply_sticky_range("degC", 10.0, 20.0)
    assert first == (10.0, 20.0)

    grown = renderer._apply_sticky_range("degC", 5.0, 30.0)
    assert grown == (5.0, 30.0)

    shrunk = renderer._apply_sticky_range("degC", 10.0, 20.0)
    assert 5.0 < shrunk[0] < 10.0
    assert 20.0 < shrunk[1] < 30.0


def test_sticky_range_reset_clears_state() -> None:
    canvas = FakeCanvas()
    renderer = MultiTraceCanvasRenderer(canvas)
    renderer._apply_sticky_range("degC", 5.0, 30.0)

    renderer.reset()

    assert renderer._apply_sticky_range("degC", 10.0, 20.0) == (10.0, 20.0)


def test_multi_trace_renderer_reuses_one_line_per_signal() -> None:
    canvas = FakeCanvas()
    renderer = MultiTraceCanvasRenderer(canvas)
    start = datetime(2026, 8, 24, tzinfo=UTC)
    signal = DashboardSignal("sensor", "temperature", "Temperature", "degC", "Temperatures")
    readings = tuple(
        SimpleNamespace(value=float(index), timestamp=start + timedelta(seconds=index))
        for index in range(3)
    )

    renderer.draw(
        width=600,
        height=300,
        traces=((signal, readings, "blue"),),
        view_start=None,
        view_end=None,
    )
    created = canvas.created
    renderer.draw(
        width=600,
        height=300,
        traces=((signal, readings, "blue"),),
        view_start=None,
        view_end=None,
    )

    assert canvas.created == created

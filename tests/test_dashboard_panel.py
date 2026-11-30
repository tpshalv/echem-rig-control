from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import tkinter as tk

import pytest

from rig_control.ui.operation.dashboard_window import (
    DashboardPanel,
    DashboardSignal,
    fitted_label,
    fitted_text,
    panel_title,
    short_label,
)

NOW = datetime.now(UTC).replace(microsecond=0)
FLOW = DashboardSignal("wet", "mass_flow", "Wet CO2 — Mass flow", "sccm", "Flows")
SET = DashboardSignal("wet", "setpoint", "Wet CO2 — Flow setpoint", "sccm", "Flows", is_setpoint=True)
RH = DashboardSignal("probe", "humidity", "Inlet humidity — Humidity", "%RH", "Humidity")
VOLTS = DashboardSignal("psu", "voltage", "Main power supply — Voltage", "V", "Electrical")
ODD = DashboardSignal("box", "thing", "Box — Thing", "", "All")
SIGNALS = (FLOW, SET, RH, VOLTS, ODD)


@pytest.fixture
def root():
    window = tk.Tk()
    window.withdraw()
    try:
        yield window
    finally:
        window.destroy()


def make_panel(root, defaults=None):
    history = lambda *_args: (  # noqa: E731
        SimpleNamespace(value=1.0, timestamp=NOW - timedelta(seconds=60)),
        SimpleNamespace(value=2.0, timestamp=NOW),
    )
    panel = DashboardPanel(
        root, signal_provider=lambda: SIGNALS, history_provider=history,
        title="Gas flow", default_signals=defaults,
    )
    panel.pack(fill="both", expand=True)
    root.geometry("700x400")
    root.update()
    panel.refresh()
    return panel


def test_short_labels_keep_the_device_and_shorten_the_quantity():
    assert short_label(FLOW) == "Wet CO2 flow"
    assert short_label(SET) == "Wet CO2 set"
    assert short_label(VOLTS) == "Main power supply V"
    assert short_label(ODD) == "Box Thing"


def test_fitted_text_adds_an_ellipsis_only_when_cut():
    assert fitted_text("abcdef", 6, len) == "abcdef"
    assert fitted_text("abcdef", 4, len) == "abc…"


def test_long_device_names_are_cut_before_the_quantity():
    assert fitted_label(VOLTS, 100, len) == "Main power supply V"
    assert fitted_label(VOLTS, 10, len) == "Main po… V"
    assert fitted_label(VOLTS, 5, len) == "Main…"  # Too narrow to keep the quantity.


def test_title_follows_the_traces_once_changed():
    assert panel_title((FLOW,), "Gas flow") == "Gas flow"
    assert panel_title((FLOW, SET, RH), None) == "Gas flow + Humidity"
    assert panel_title((), None) == "Empty"
    assert panel_title((ODD,), None) == "Other"


def test_adding_and_removing_traces_updates_list_and_title(root):
    panel = make_panel(root, defaults=lambda offered: (FLOW, SET))
    assert panel.signal_labels == (FLOW.label, SET.label)
    assert panel.title == "Gas flow"

    assert panel.add_signal(RH)
    assert panel.title == "Gas flow + Humidity"
    assert panel.cannot_add(RH) == "on graph"
    assert panel.cannot_add(VOLTS) == "third unit"

    panel.remove_signal(FLOW.key)
    assert panel.signal_labels == (SET.label, RH.label)
    colours = dict(panel._colours)
    panel.remove_signal(SET.key)
    assert panel._colours[RH.key] == colours[RH.key]  # Colours stay put.

    panel.remove_all()
    assert panel.signal_labels == ()
    assert panel.title == "Empty"

    panel.restore_defaults()
    assert panel.signal_labels == (FLOW.label, SET.label)
    assert panel.title == "Gas flow"


def test_add_menu_lists_groups_and_greys_out_what_cannot_be_added(root):
    panel = make_panel(root, defaults=lambda offered: (FLOW, RH))
    panel._build_add_menu()
    menu = panel._add_menu
    labels = [menu.entrycget(index, "label") for index in range(menu.index("end") + 1)
              if menu.type(index) != "separator"]
    assert labels == ["Electrical", "Flows", "Humidity", "Other", "Restore defaults", "Remove all"]
    assert menu.entrycget(labels.index("Restore defaults") + 1, "state") == "disabled"
    electrical = panel._submenus[0]
    assert electrical.entrycget(0, "state") == "disabled"
    assert electrical.entrycget(0, "label").endswith("— third unit")
    flows = panel._submenus[1]
    assert flows.entrycget(0, "state") == "disabled"  # Already on the graph.
    assert flows.entrycget(1, "state") == "normal"


def test_hiding_a_trace_from_the_list(root):
    panel = make_panel(root, defaults=lambda offered: (FLOW, SET))
    name, signal, _others = panel._trace_rows[0]
    assert signal is FLOW
    name.event_generate("<Button-1>")
    assert not panel._visible[FLOW.key].get()
    assert panel.diagnostic_metrics()["visible_traces"] == 1

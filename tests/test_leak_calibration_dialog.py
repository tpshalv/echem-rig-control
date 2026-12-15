import tkinter as tk
from datetime import UTC, datetime, timedelta

import pytest

from rig_control.ui.operation.leak_calibration_dialog import (
    LeakCalibrationDialog, ask_leak_calibration, describe, option_label,
)

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
OLD = {
    "id": "2026-11-17_20h49", "created_utc": "2026-11-17T20:55:35+00:00",
    "notes": "BPR setpoint = 1.5bar, no cell", "inlet_ids": ["mfc_a"], "outlet_id": "bpr_a",
    "slope": 1.0268, "intercept_sccm": -63.57, "rmse_sccm": 0.56,
    "points": [
        {"inlet_sccm": 99.9, "outlet_sccm": 38.8, "flags": ["noisy"],
         "conditions": {"pressure_pa": 149984.0}},
        {"inlet_sccm": 200.2, "outlet_sccm": 141.8, "flags": [],
         "conditions": {"pressure_pa": 149991.0}},
    ],
}
NONE = {"id": "none", "created_utc": None, "inlet_ids": ["mfc_a"], "outlet_id": "bpr_a",
        "slope": 1.0, "intercept_sccm": 0.0}


@pytest.fixture
def root():
    window = tk.Tk()
    window.withdraw()
    try:
        yield window
    finally:
        window.destroy()


def test_each_option_says_when_it_was_made_and_its_notes():
    assert option_label(OLD, NOW).endswith("(13 days ago)  ·  BPR setpoint = 1.5bar, no cell")
    assert option_label(NONE, NOW) == "None: excess flow = outlet − inlet"


def test_details_show_the_line_the_offsets_and_the_pressure():
    text, stale = describe(OLD, NOW)
    assert stale
    assert "outlet = 1.0268 × inlet − 63.57 sccm" in text
    assert "100 → -61.1" in text and "200 → -58.4" in text
    assert "21.75 psia" in text and "1.500 bar abs" in text
    assert "1 point flagged" in text
    text, stale = describe(NONE, NOW)
    assert not stale and "bpr_a − (mfc_a)" in text


class FakeIndicator:
    def __init__(self, recent, none=NONE, in_use=None):
        self._recent, self._none, self._in_use = recent, none, in_use
        self.chosen = None

    def recent_calibrations(self):
        return self._recent

    def no_calibration(self):
        return self._none

    def current_calibration(self):
        return self._in_use

    def choose(self, calibration_id):
        self.chosen = calibration_id


def test_asking_opens_on_the_calibration_in_use_and_applies_the_choice(root, monkeypatch):
    indicator = FakeIndicator([OLD], in_use=OLD)
    seen = []

    def answer(parent, window):
        dialog = seen[-1]
        assert dialog.selected["id"] == OLD["id"]
        dialog.select("none")
        dialog._ok()

    original = LeakCalibrationDialog.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        seen.append(self)

    monkeypatch.setattr(LeakCalibrationDialog, "__init__", init)
    monkeypatch.setattr(tk.Misc, "wait_window", answer)
    assert ask_leak_calibration(root, indicator, now_text="Outlet pressure now: bpr_a 21.00 psia")
    assert indicator.chosen == "none"


def test_cancelling_stops_the_start(root, monkeypatch):
    indicator = FakeIndicator([OLD])
    monkeypatch.setattr(tk.Misc, "wait_window", lambda parent, window: window.destroy())
    assert not ask_leak_calibration(root, indicator)
    assert indicator.chosen is None


def test_nothing_is_asked_without_flow_instruments(root):
    assert ask_leak_calibration(root, FakeIndicator([], none=None))
    assert ask_leak_calibration(root, None)

"""Explicit registration of detailed instrument editors.

A potentiostat or GC can supply a dedicated panel and service here without
adding its parameters, acquisition methods or dialogs to Home or app settings.
"""

from collections.abc import Callable
import tkinter as tk

from rig_control.instrument_settings.catalog import InstrumentSettingsCatalog
from rig_control.ui.instrument_settings.re72_panel import Re72SettingsPanel
from rig_control.ui.instrument_settings.calibration_panel import (
    HUMIDITY_PANEL_TEXT,
    PUMP_PANEL_TEXT,
    CalibrationPanel,
)
from rig_control.ui.instrument_settings.base import InstrumentSettingsPanel
from rig_control.ui.instrument_settings.gc_panel import GcSettingsPanel


def create_instrument_panels(
    parent: tk.Misc,
    catalog_provider: Callable[[], InstrumentSettingsCatalog],
    scroll_from_event: Callable[[tk.Event], None],
) -> dict[str, InstrumentSettingsPanel]:
    return {
        "RE72 controllers": Re72SettingsPanel(
            parent, lambda: catalog_provider().re72, scroll_from_event,
        ),
        "Pump calibration": CalibrationPanel(
            parent, lambda: catalog_provider().pump_calibration, scroll_from_event,
            PUMP_PANEL_TEXT,
        ),
        "Gas chromatograph": GcSettingsPanel(
            parent, lambda: catalog_provider().gc, scroll_from_event,
        ),
        "Humidity calibration": CalibrationPanel(
            parent, lambda: catalog_provider().humidity_calibration, scroll_from_event,
            HUMIDITY_PANEL_TEXT,
        ),
    }

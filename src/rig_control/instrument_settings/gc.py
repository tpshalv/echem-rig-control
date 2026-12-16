"""Settings page service for gas chromatographs.

Edits what GC results mean - peak labels, units, retention-time windows,
code names, run and stale times, the sample-line transit delay - in each
GC's settings file, and hands the new settings to the running driver so
they apply from the next poll. Nothing is written to the GC: it is only
ever read.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from rig_control.atomic_replace import replace_atomically
from rig_control.devices.agilent_990_gc.configuration import (
    DRIVER, GcSettings, configuration_from_profile, load_settings, settings_to_toml,
)
from rig_control.devices.agilent_990_gc.driver import Agilent990Gc
from rig_control.devices.manager import DeviceManager
from rig_control.instrument_settings.common import InstrumentSettingResult
from rig_control.models import Event, EventSink
from rig_control.rig_profile import RigProfile


@dataclass(frozen=True, slots=True)
class GcSettingsView:
    device_id: str
    friendly_name: str
    settings_path: Path
    connection_text: str
    map_text: str
    settings: GcSettings


class GcSettingsService:
    def __init__(self, manager: DeviceManager, profile: RigProfile, *, event_sink: EventSink | None = None,
                 is_recording: Callable[[], bool] = lambda: False) -> None:
        self._manager, self._profile, self._event_sink = manager, profile, event_sink
        self._is_recording = is_recording

    def device_ids(self) -> tuple[str, ...]:
        return tuple(role.device_id for role in self._profile.enabled_roles if role.driver == DRIVER)

    def read(self, device_id: str) -> GcSettingsView:
        role = self._profile.get_role(device_id)
        configuration = configuration_from_profile(self._profile, device_id)
        path = configuration.resolved_settings_path
        settings = load_settings(path)
        connection = ("simulated" if role.backend.value == "simulated"
                      else f"Modbus TCP {configuration.host}:{configuration.port}, read only")
        return GcSettingsView(device_id, role.friendly_name, path, connection,
                              f"{Path(configuration.wmod_path).name} ({configuration.wmod_path})", settings)

    def save(self, device_id: str, settings: GcSettings) -> InstrumentSettingResult:
        try:
            path = self.read(device_id).settings_path
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".toml.tmp")
            temporary.write_text(settings_to_toml(settings), encoding="utf-8")
            replace_atomically(temporary, path)
            saved = load_settings(path)
        except Exception as error:  # noqa: BLE001 - shown on the page
            return InstrumentSettingResult(False, f"GC settings not saved: {type(error).__name__}: {error}")
        applied = ""
        if device_id in self._manager.device_ids:
            device = self._manager.get(device_id)
            if isinstance(device, Agilent990Gc):
                device.apply_settings(saved)
                applied = " Applied to the connected GC from its next poll."
        note = (" A run is being recorded: records from now on carry the new settings version."
                if self._is_recording() else "")
        if self._event_sink is not None:
            try:
                self._event_sink(Event(device_id, f"GC settings saved (version {saved.version}) to {path}."), None)
            except Exception:  # noqa: BLE001
                pass
        return InstrumentSettingResult(True, f"Saved GC settings for {device_id}.{applied}{note}")

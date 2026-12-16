"""Connection (rig profile) and analysis settings (GC settings file) for the 990.

The rig profile holds where the GC is: host, port, unit ID, timeout, the
.wmod map and the poll interval. What the results mean - peak labels, amount
units, retention-time windows, code names, cycle time and transit delay -
lives in a small TOML file of its own, because it follows the GC method
rather than the wiring. The file is written with defaults the first time it
is needed, and every record stores a hash of it as ``settings_version``.
"""

import hashlib
import tomllib
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path

from rig_control.app_paths import settings_directory
from rig_control.atomic_replace import replace_atomically
from rig_control.rig_profile import DeviceBackend, DeviceCapability, RigProfile


DRIVER = "agilent_990_gc"
CONNECTION_TYPE = "modbus_tcp"
DEFAULT_HOST = "192.168.100.100"
DEFAULT_PORT = 502
DEFAULT_POLL_INTERVAL_SECONDS = 2.0


@dataclass(frozen=True, slots=True)
class PeakSlot:
    """One position in a channel's peak table, as the GC's map exposes it."""

    channel: int
    peak_number: int
    label: str
    enabled: bool = True
    amount_unit: str = ""
    rt_min_s: float | None = None
    rt_max_s: float | None = None

    def __post_init__(self) -> None:
        if self.channel not in (1, 2) or not 1 <= self.peak_number <= 99:
            raise ValueError(f"Invalid peak slot ch{self.channel} peak {self.peak_number}")
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError(f"Peak slot ch{self.channel} peak {self.peak_number} needs a label")
        if (self.rt_min_s is None) != (self.rt_max_s is None):
            raise ValueError(f"{self.label}: give both rt_min_s and rt_max_s, or neither")
        if self.rt_min_s is not None and not (
                isfinite(self.rt_min_s) and isfinite(self.rt_max_s) and 0 <= self.rt_min_s < self.rt_max_s):
            raise ValueError(f"{self.label}: retention window must have 0 <= min < max")

    @property
    def key(self) -> str:
        return f"ch{self.channel}_p{self.peak_number}"

    @property
    def has_window(self) -> bool:
        return self.rt_min_s is not None

    def describe(self) -> str:
        return f"Ch{self.channel} peak {self.peak_number} {self.label!r}"


DEFAULT_SLOTS = (
    # The H2 window is the one known on the GC: it flags today's channel 1
    # peak-table mislabel. Enter the others from a good run in PROstation.
    PeakSlot(1, 1, "H2", rt_min_s=46.0, rt_max_s=52.0),
    PeakSlot(1, 2, "CO"),
    PeakSlot(1, 3, "CH4"),
    PeakSlot(1, 4, "Ch1 spare 4", enabled=False),
    PeakSlot(1, 5, "Ch1 spare 5", enabled=False),
    PeakSlot(2, 1, "Composite (air)"),
    PeakSlot(2, 2, "CO2"),
    PeakSlot(2, 3, "H2O"),
    PeakSlot(2, 4, "Ch2 spare 4", enabled=False),
    PeakSlot(2, 5, "Ch2 spare 5", enabled=False),
)


@dataclass(frozen=True, slots=True)
class GcSettings:
    slots: tuple[PeakSlot, ...] = DEFAULT_SLOTS
    #: Seconds a run takes, for the progress bar; 0 = unknown (time only).
    method_run_time_s: float = 0.0
    #: Warn when automation runs but no run has been confirmed for this long.
    stale_after_s: float = 150.0
    #: Gas takes this long from the cell to the GC's inlet. Subtracted from
    #: the injection time to give the time the gas left the cell.
    transit_delay_s: float = 0.0
    #: Unchanged polls before a record is confirmed.
    confirmation_polls: int = 3
    code_names: dict[str, dict[int, str]] = field(default_factory=dict)
    version: str = "defaults"

    def __post_init__(self) -> None:
        for name in ("method_run_time_s", "transit_delay_s"):
            value = getattr(self, name)
            if not isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and not negative")
        if not isfinite(self.stale_after_s) or self.stale_after_s <= 0:
            raise ValueError("stale_after_s must be positive")
        if isinstance(self.confirmation_polls, bool) or not 1 <= self.confirmation_polls <= 100:
            raise ValueError("confirmation_polls must be 1-100")
        keys = [slot.key for slot in self.slots]
        if len(set(keys)) != len(keys):
            raise ValueError("A peak slot is listed twice")
        labels = [slot.label.casefold() for slot in self.slots if slot.enabled]
        if len(set(labels)) != len(labels):
            raise ValueError("Enabled peak slots need different labels")

    def slot(self, channel: int, peak_number: int) -> PeakSlot | None:
        return next((s for s in self.slots if (s.channel, s.peak_number) == (channel, peak_number)), None)

    def describe(self) -> dict[str, object]:
        return {
            "version": self.version, "method_run_time_s": self.method_run_time_s,
            "stale_after_s": self.stale_after_s, "transit_delay_s": self.transit_delay_s,
            "confirmation_polls": self.confirmation_polls,
            "slots": [{"channel": s.channel, "peak": s.peak_number, "label": s.label, "enabled": s.enabled,
                       "amount_unit": s.amount_unit, "rt_min_s": s.rt_min_s, "rt_max_s": s.rt_max_s}
                      for s in self.slots],
            "code_names": {table: {str(code): name for code, name in names.items()}
                           for table, names in self.code_names.items()},
        }


def default_settings_path(device_id: str) -> Path:
    return settings_directory() / "gc" / f"{device_id}.toml"


def load_settings(path: str | Path, *, create: bool = True) -> GcSettings:
    """Read the GC settings file, writing the defaults first if it is missing."""
    path = Path(path)
    if not path.exists():
        if not create:
            return GcSettings()
        write_default_settings(path)
    raw = path.read_bytes()
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"GC settings file {path} is not valid TOML: {error}") from None
    return settings_from_document(document, hashlib.sha256(raw).hexdigest()[:12])


def settings_from_document(document: dict, version: str) -> GcSettings:
    general = document.get("general", {})
    slots = []
    for item in document.get("slots", []):
        window = item.get("rt_window_s")
        if window is not None and (not isinstance(window, list) or len(window) != 2):
            raise ValueError(f"rt_window_s must be [min, max] for {item.get('label')!r}")
        slots.append(PeakSlot(
            int(item["channel"]), int(item["peak"]), str(item["label"]), bool(item.get("enabled", True)),
            str(item.get("amount_unit", "")),
            None if not window else float(window[0]), None if not window else float(window[1]),
        ))
    codes = {}
    for table, names in document.get("codes", {}).items():
        codes[str(table)] = {int(code): str(name) for code, name in names.items()}
    return GcSettings(
        tuple(slots) if slots else DEFAULT_SLOTS,
        float(general.get("method_run_time_s", 0.0)),
        float(general.get("stale_after_s", 150.0)),
        float(general.get("transit_delay_s", 0.0)),
        int(general.get("confirmation_polls", 3)),
        codes, version,
    )


def _toml_text(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def settings_to_toml(settings: GcSettings) -> str:
    lines = [
        "# Agilent 990 Micro GC: what the results mean. Edit while the app is closed,",
        "# or reconnect the GC to apply. Peak labels and units come from PROstation's",
        "# method; the map's peak positions are fixed by the .wmod file.",
        "",
        "[general]",
        "# Seconds one run takes (for the progress display); 0 = unknown.",
        f"method_run_time_s = {settings.method_run_time_s:g}",
        "# Warn when the GC is in automation but no run is confirmed for this long.",
        f"stale_after_s = {settings.stale_after_s:g}",
        "# Seconds the gas takes from the cell outlet to the GC inlet.",
        f"transit_delay_s = {settings.transit_delay_s:g}",
        "# Unchanged polls before a run's results are confirmed.",
        f"confirmation_polls = {settings.confirmation_polls}",
        "",
        "# One [[slots]] per peak-table position. rt_window_s = [min, max] enables",
        "# the retention-time check; leave it out to skip the check.",
    ]
    for slot in settings.slots:
        lines += ["", "[[slots]]", f"channel = {slot.channel}", f"peak = {slot.peak_number}",
                  f"label = {_toml_text(slot.label)}", f"enabled = {'true' if slot.enabled else 'false'}",
                  f"amount_unit = {_toml_text(slot.amount_unit)}"]
        if slot.has_window:
            lines.append(f"rt_window_s = [{slot.rt_min_s:g}, {slot.rt_max_s:g}]")
    lines += ["", "# Extra or corrected names for codes, e.g.", "# [codes.calibration_status]",
              '# 2 = "out of date"']
    for table, names in settings.code_names.items():
        lines += ["", f"[codes.{table}]"] + [f"{code} = {_toml_text(name)}" for code, name in names.items()]
    return "\n".join(lines) + "\n"


def write_default_settings(path: str | Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".toml.tmp")
    temporary.write_text(settings_to_toml(GcSettings()), encoding="utf-8")
    replace_atomically(temporary, path)


@dataclass(frozen=True, slots=True)
class GcConfiguration:
    device_id: str
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    unit_id: int = 1  # Ignored by the GC on TCP, sent anyway
    timeout_seconds: float = 3.0
    wmod_path: str = ""
    settings_path: str = ""
    #: Where the continuous GC archive goes; empty = the rig's output folder.
    archive_directory: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.device_id, str) or not self.device_id.strip():
            raise ValueError("Device ID must be nonempty text")
        if not isinstance(self.host, str) or not self.host.strip():
            raise ValueError("GC host must be nonempty text")
        if isinstance(self.port, bool) or not isinstance(self.port, int) or not 1 <= self.port <= 65535:
            raise ValueError("GC port must be 1-65535")
        if isinstance(self.unit_id, bool) or not isinstance(self.unit_id, int) or not 0 <= self.unit_id <= 255:
            raise ValueError("Modbus unit ID must be 0-255")
        if (isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, (int, float))
                or not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0):
            raise ValueError("Timeout must be finite and positive")
        if not isinstance(self.wmod_path, str) or not self.wmod_path.strip():
            raise ValueError("The GC needs the register map: set wmod_path to PROstation's .wmod export")

    @property
    def resolved_settings_path(self) -> Path:
        return Path(self.settings_path) if self.settings_path else default_settings_path(self.device_id)


def configuration_from_profile(profile: RigProfile, device_id: str) -> GcConfiguration:
    role = profile.get_role(device_id)
    if role.driver != DRIVER or role.capability is not DeviceCapability.GAS_CHROMATOGRAPH:
        raise ValueError("Agilent 990 GC requires a gas_chromatograph role")
    settings = dict(role.settings)
    if role.backend is DeviceBackend.SIMULATED:
        parameters: dict = {}
    else:
        if role.connection_id is None:
            raise ValueError(f"Agilent 990 GC requires a {CONNECTION_TYPE} connection")
        connection = profile.get_connection(role.connection_id)
        if connection.connection_type != CONNECTION_TYPE:
            raise ValueError(f"Agilent 990 GC connection must use {CONNECTION_TYPE}")
        if sum(r.connection_id == role.connection_id for r in profile.enabled_roles) > 1:
            # One persistent connection used by one worker only.
            raise ValueError("One GC role must own the Modbus connection")
        parameters = dict(connection.parameters) | dict(role.connection_parameters)
    return GcConfiguration(
        device_id,
        str(parameters.get("host", DEFAULT_HOST)),
        int(parameters.get("port", DEFAULT_PORT)),
        int(parameters.get("unit_id", 1)),
        float(parameters.get("timeout_seconds", 3.0)),
        str(settings.get("wmod_path", "")),
        str(settings.get("settings_path", "")),
        str(settings.get("archive_directory", "")),
    )

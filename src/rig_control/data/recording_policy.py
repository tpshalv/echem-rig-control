"""Which channels a recording keeps, and how often.

Every channel is recorded in one of three ways:

* ``always``: every reading, as the device is polled.
* ``on_change``: a reading only when its value or quality changes, plus a
  reminder every ``HEARTBEAT_SECONDS`` so a gap still shows the value held.
  Exports carry the value forward between readings.
* ``off``: not recorded at all. Screens and graphs still show it.

Setpoints, limits and on/off states default to ``on_change``: they are read
as often as the device, but rarely change. Everything else defaults to
``always``. The operator's choices are kept per rig profile, and each run
stores the policy it used in its metadata so exports read it back.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

from rig_control.data.records import MeasurementRecord

ALWAYS = "always"
ON_CHANGE = "on_change"
OFF = "off"
MODES = (ALWAYS, ON_CHANGE, OFF)
MODE_LABELS = {ALWAYS: "Always", ON_CHANGE: "On change", OFF: "Off"}
HEARTBEAT_SECONDS = 60.0
#: Metadata key holding the policy a run was recorded with.
METADATA_KEY = "recording_channels"

#: Channels that hold a commanded value or a state rather than a measurement.
_STATE_CHANNELS = frozenset({
    "output_enabled", "regulation_mode", "running", "valve_hold",
    "operating_mode_readback", "gas", "indicator_state",
})


def default_mode(channel: str) -> str:
    name = channel.casefold()
    if name in _STATE_CHANNELS or "setpoint" in name or name.endswith("_limit"):
        return ON_CHANGE
    return ALWAYS


@dataclass(frozen=True)
class RecordingPolicy:
    """The operator's per-channel choices over the defaults."""

    overrides: dict[str, dict[str, str]] = field(default_factory=dict)
    heartbeat_seconds: float = HEARTBEAT_SECONDS

    def mode(self, device_id: str, channel: str) -> str:
        if device_id == "excess_flow" and channel.casefold() in {"h2_fe", "co_fe"}:
            return OFF
        chosen = self.overrides.get(device_id, {}).get(channel)
        return chosen if chosen in MODES else default_mode(channel)

    def with_mode(self, device_id: str, channel: str, mode: str) -> RecordingPolicy:
        if mode not in MODES:
            raise ValueError(f"Unknown recording mode {mode!r}")
        overrides = {device: dict(channels) for device, channels in self.overrides.items()}
        device_overrides = overrides.setdefault(device_id, {})
        if mode == default_mode(channel):
            device_overrides.pop(channel, None)
        else:
            device_overrides[channel] = mode
        return RecordingPolicy(
            {device: channels for device, channels in overrides.items() if channels},
            self.heartbeat_seconds,
        )

    def to_dict(self) -> dict[str, object]:
        return {"overrides": self.overrides, "heartbeat_seconds": self.heartbeat_seconds}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_dict(cls, data: object) -> RecordingPolicy:
        if not isinstance(data, dict):
            return cls()
        overrides = {
            str(device): {
                str(channel): mode for channel, mode in channels.items() if mode in MODES
            }
            for device, channels in dict(data.get("overrides") or {}).items()
            if isinstance(channels, dict)
        }
        try:
            heartbeat = float(data.get("heartbeat_seconds", HEARTBEAT_SECONDS))
        except (TypeError, ValueError):
            heartbeat = HEARTBEAT_SECONDS
        return cls(overrides, heartbeat if heartbeat > 0 else HEARTBEAT_SECONDS)

    @classmethod
    def from_metadata(cls, metadata: dict) -> RecordingPolicy | None:
        """The policy a run recorded with; None for runs from before policies."""

        raw = dict(metadata.get("extra") or {}).get(METADATA_KEY)
        if not raw:
            return None
        try:
            return cls.from_dict(json.loads(raw) if isinstance(raw, str) else raw)
        except ValueError:
            return None


def policy_path(settings_directory: Path, rig_profile_id: str) -> Path:
    digest = sha256(rig_profile_id.encode()).hexdigest()[:16]
    return Path(settings_directory) / f"recording-channels-{digest}.json"


def load_policy(path: Path) -> RecordingPolicy:
    """The saved choices; a missing or damaged file means the defaults."""

    try:
        return RecordingPolicy.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return RecordingPolicy()


def save_policy(path: Path, policy: RecordingPolicy) -> None:
    from rig_control.atomic_replace import replace_atomically

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(policy.to_dict(), ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8")
    replace_atomically(temporary, path)


class ChannelFilter:
    """Applies a policy to the readings of one recording.

    When an on-change channel changes, the last unchanged reading before it is
    written too (if it was skipped), so the journal shows a clean step at the
    change rather than a slope back to the previous reminder when plotted.
    """

    def __init__(self, policy: RecordingPolicy) -> None:
        self.policy = policy
        self._modes: dict[tuple[str, str], str] = {}
        #: Last kept (value, unit, quality, seconds) of each on-change channel.
        self._kept: dict[tuple[str, str], tuple[object, str, str, float]] = {}
        #: The latest reading skipped since then, written before a change.
        self._skipped: dict[tuple[str, str], MeasurementRecord] = {}

    def keep(self, records) -> tuple[MeasurementRecord, ...]:
        kept: list[MeasurementRecord] = []
        for record in records:
            kept.extend(self._keeps(record))
        return tuple(kept)

    def _keeps(self, record: MeasurementRecord) -> tuple[MeasurementRecord, ...]:
        key = (record.device_id, record.channel)
        mode = self._modes.get(key)
        if mode is None:
            mode = self._modes[key] = self.policy.mode(*key)
        if mode == ALWAYS:
            return (record,)
        if mode == OFF:
            return ()
        measurement = record.measurement
        seconds = measurement.timestamp.timestamp()
        quality = str(getattr(measurement.quality, "value", measurement.quality))
        state = (measurement.value, measurement.unit, quality)
        previous = self._kept.get(key)
        unchanged = previous is not None and previous[:3] == state
        if unchanged and 0 <= seconds - previous[3] < self.policy.heartbeat_seconds:
            self._skipped[key] = record
            return ()
        self._kept[key] = (*state, seconds)
        skipped = self._skipped.pop(key, None)
        if skipped is not None and not unchanged:
            return (skipped, record)
        return (record,)

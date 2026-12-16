from dataclasses import dataclass

from rig_control.control.commands.common import CommandSource, validate_device_id


@dataclass(frozen=True, slots=True)
class HeatSht45:
    """A single operator-requested treatment, never a recipe setting."""

    device_id: str
    extended: bool
    source: CommandSource

    def __post_init__(self) -> None:
        validate_device_id(self.device_id)
        if not isinstance(self.extended, bool):
            raise TypeError("Choose a short pulse or extended recovery")

"""One decoded read of the whole register map, split into result and live fields."""

from dataclasses import dataclass
from datetime import datetime
from math import isfinite

from rig_control.devices.agilent_990_gc import codes
from rig_control.devices.agilent_990_gc.register_map import (
    RegisterMap, decode_block, registers_hex,
)


@dataclass(frozen=True, slots=True)
class PeakValues:
    """Amount, retention time, area and height of one peak-table position.

    The GC reads 0 for all four when the peak was not detected; that is kept
    as None with ``detected`` False, never as an amount of 0.
    """

    channel: int
    peak_number: int
    amount: float | None
    rt_s: float | None
    area: float | None
    height: float | None
    detected: bool


@dataclass(frozen=True, slots=True)
class GcSnapshot:
    register_map: RegisterMap
    registers: tuple[int, ...]
    values: dict[tuple[int, int, int], float | int]
    read_at: datetime  # PC clock, UTC

    @classmethod
    def decode(cls, register_map: RegisterMap, registers, read_at: datetime) -> "GcSnapshot":
        registers = tuple(int(word) & 0xFFFF for word in registers)
        return cls(register_map, registers, decode_block(register_map, registers), read_at)

    def get(self, parameter: int, channel: int = 0, peak: int = 0) -> float | int | None:
        return self.values.get((parameter, channel, peak))

    def get_int(self, parameter: int, channel: int = 0) -> int | None:
        value = self.get(parameter, channel)
        return None if value is None else int(value)

    @property
    def raw_hex(self) -> str:
        return registers_hex(self.registers)

    @property
    def result_signature(self) -> tuple[int, ...]:
        """Raw words of every result field: compared poll to poll.

        Raw words rather than decoded numbers, so a NaN float still compares
        equal to itself.
        """
        words = []
        for row in self.register_map.rows:
            if row.parameter in codes.RESULT_PARAMETERS:
                offset = row.address - self.register_map.start
                words.extend(self.registers[offset:offset + row.data_type.width])
        return tuple(words)

    @property
    def run_number(self) -> int | None:
        return self.get_int(codes.RUN_NUMBER)

    @property
    def injection_time_gc(self) -> datetime | None:
        """Injection time of the last completed run, on the GC's own clock (naive)."""
        parts = [self.get_int(parameter) for parameter in codes.INJECTION_TIME]
        if any(part is None for part in parts):
            return None
        try:
            return datetime(*parts)  # type: ignore[arg-type]
        except ValueError:
            return None  # All zeros before the first run, or a garbled read

    def peaks(self) -> tuple[PeakValues, ...]:
        positions = sorted({(row.channel, row.peak_number) for row in self.register_map.rows
                            if row.peak_number and row.parameter in codes.PEAK_PARAMETERS})
        result = []
        for channel, peak in positions:
            raw = {name: self.get(parameter, channel, peak) for parameter, name in codes.PEAK_PARAMETERS.items()}
            numbers = [value for value in raw.values() if value is not None]
            detected = any(value != 0 for value in numbers)
            clean = {name: (float(value) if detected and value is not None and isfinite(value) else None)
                     for name, value in raw.items()}
            result.append(PeakValues(channel, peak, clean["amount"], clean["rt_s"], clean["area"],
                                     clean["height"], detected))
        return tuple(result)

    def mainboard_fields(self, parameters) -> dict[str, float | int | None]:
        return {codes.FIELD_NAMES.get(p, f"param_{p}"): _plain(self.get(p))
                for p in parameters if (p, 0, 0) in self.values}

    def live_fields(self) -> dict[str, float | int | None]:
        """State, running time, temperatures, pressures, errors and alarms."""
        fields = self.mainboard_fields((codes.INSTRUMENT_STATE, codes.SEQUENCE_STATE, codes.RUNNING_TIME,
                                        codes.CABINET_TEMPERATURE, codes.AMBIENT_PRESSURE, codes.ERROR_NUMBER,
                                        codes.ERROR_FLAG, codes.OVERALL_ALARM, codes.CALIBRATION_ALARM,
                                        codes.RESULTS_AVAILABLE))
        for parameter in (codes.COLUMN_TEMPERATURE, codes.COLUMN_PRESSURE, codes.INJECTOR_TEMPERATURE):
            for channel in (1, 2):
                if (parameter, channel, 0) in self.values:
                    fields[f"ch{channel}_{codes.FIELD_NAMES[parameter]}"] = _plain(self.get(parameter, channel))
        return fields


def _plain(value: float | int | None) -> float | int | None:
    if isinstance(value, float) and not isfinite(value):
        return None  # JSON has no NaN; the raw hex keeps what was read
    return value

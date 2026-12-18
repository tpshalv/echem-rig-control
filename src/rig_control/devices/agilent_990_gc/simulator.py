"""A GC that exists only as registers: for tests, the mock server and simulation.

``GcSimulator`` holds values and encodes them exactly as the GC does (Float
CDAB, Int32 ABCD, Int16), so the real decoder is exercised. Tests drive it by
hand (end a run in stages, raise alarms, reset the counter);
``CyclingGcSimulator`` runs a repeating method against a clock for the
simulated rig backend and for trying the app without the GC.
"""

import math
import random
from collections.abc import Callable
from datetime import datetime
from threading import Lock
from time import time

from rig_control.devices.agilent_990_gc import codes
from rig_control.devices.agilent_990_gc.analysis import concentration_ppm, unit_factor
from rig_control.devices.agilent_990_gc.configuration import GcSettings
from rig_control.devices.agilent_990_gc.modbus import InputRegisterSource
from rig_control.devices.agilent_990_gc.register_map import RegisterMap, encode_row

#: Plausible values for each peak slot: (amount in ppm, retention time s, area, height).
NOMINAL_PEAKS = {
    (1, 1): (1500.0, 49.0, 2.1e5, 9.0e4),  # H2
    (1, 2): (800.0, 70.0, 6.0e4, 2.0e4),  # CO
    (1, 3): (40.0, 95.0, 4.0e3, 1.5e3),  # CH4
    (2, 1): (5000.0, 28.15, 3.0e5, 1.2e6),  # Composite (air)
    (2, 2): (950000.0, 34.0, 8.0e7, 8.0e7),  # CO2
    (2, 3): (12000.0, 55.0, 2.0e6, 6.0e5),  # H2O
}


class GcSimulator:
    def __init__(self, register_map: RegisterMap) -> None:
        self.register_map = register_map
        self._values: dict[tuple[int, int, int], float | int] = {row.key: 0 for row in register_map.rows}
        self._lock = Lock()
        self.set(codes.INSTRUMENT_STATE, 4)
        self.set(codes.CABINET_TEMPERATURE, 40.0)
        self.set(codes.AMBIENT_PRESSURE, 100.745)
        for channel, column in ((1, 80.0), (2, 60.0)):
            self.set(codes.COLUMN_TEMPERATURE, column, channel)
            self.set(codes.COLUMN_PRESSURE, 199998.0, channel)
            self.set(codes.INJECTOR_TEMPERATURE, 110.0, channel)
        self.set(codes.CALIBRATION_STATUS, 1)

    def set(self, parameter: int, value: float | int, channel: int = 0, peak: int = 0) -> None:
        key = (parameter, channel, peak)
        if key in self._values:  # A parameter the map does not carry is ignored, as on the GC
            with self._lock:
                self._values[key] = value

    def get(self, parameter: int, channel: int = 0, peak: int = 0) -> float | int | None:
        return self._values.get((parameter, channel, peak))

    def set_peak(self, channel: int, peak: int, amount: float, rt_s: float, area: float, height: float) -> None:
        for parameter, value in zip(codes.PEAK_PARAMETERS, (amount, rt_s, area, height)):
            self.set(parameter, value, channel, peak)

    def clear_peak(self, channel: int, peak: int) -> None:
        self.set_peak(channel, peak, 0.0, 0.0, 0.0, 0.0)

    def set_injection_time(self, moment: datetime) -> None:
        for parameter, value in zip(codes.INJECTION_TIME, (moment.year, moment.month, moment.day,
                                                           moment.hour, moment.minute, moment.second)):
            self.set(parameter, value)

    def post_run_number(self, run_number: int, injection: datetime) -> None:
        """First stage of a run ending: the counter and injection time change."""
        self.set(codes.RUN_NUMBER, run_number)
        self.set_injection_time(injection)
        self.set(codes.RUNNING_TIME, 0)
        self.set(codes.INSTRUMENT_STATE, 4)

    def post_results(self, peaks: dict[tuple[int, int], tuple[float, float, float, float] | None],
                     *, sample_type: int = 0, unknown_peaks: int = 0,
                     settings: GcSettings | None = None) -> None:
        """Second stage, about a second later: the results themselves."""
        total = 0.0
        for (channel, peak), values in peaks.items():
            if values is None:
                self.clear_peak(channel, peak)
            else:
                self.set_peak(channel, peak, *values)
                # Synthetic sum is in ppm, even for a method with mixed units.
                if settings is None:
                    total += values[0]
                elif (slot := settings.slot(channel, peak)) and slot.enabled:
                    total += concentration_ppm({"label": slot.label, "amount_units": slot.amount_unit,
                                                "detected": True, "amount": values[0]}) or 0.0
        self.set(codes.SUM_OF_CONCENTRATIONS, total)
        self.set(codes.SAMPLE_TYPE, sample_type)
        self.set(codes.UNKNOWN_PEAKS, unknown_peaks)

    def registers(self) -> list[int]:
        block = [0] * self.register_map.count
        with self._lock:
            for row in self.register_map.rows:
                offset = row.address - self.register_map.start
                block[offset:offset + row.data_type.width] = encode_row(row, self._values[row.key])
        return block


class CyclingGcSimulator:
    """A GC repeating one method forever: run, report results in two stages, wait."""

    def __init__(self, register_map: RegisterMap, *, run_time_s: float = 60.0, cycle_s: float = 75.0,
                 settings: Callable[[], GcSettings | None] = lambda: None,
                 first_run_number: int = 1, clock: Callable[[], float] = time, seed: int = 990) -> None:
        if not 0 < run_time_s < cycle_s - 1:
            raise ValueError("run time must be positive and leave time to post results")
        self.simulator = GcSimulator(register_map)
        self._run_time, self._cycle, self._first = run_time_s, cycle_s, first_run_number
        self._clock = clock
        self._origin = clock()
        self._seed = seed
        self._settings = settings
        self.simulator.set(codes.SEQUENCE_STATE, codes.AUTOMATION)

    def _peaks(self, run_index: int) -> dict[tuple[int, int], tuple[float, float, float, float] | None]:
        rng = random.Random(self._seed * 100003 + run_index)
        drift = 1 + 0.1 * math.sin(run_index / 15)
        settings = self._settings()
        peaks = {}
        for key, (amount, rt, area, height) in NOMINAL_PEAKS.items():
            # Leave room for the other peaks even at maximum CO2 drift.
            variation = rng.uniform(0.99, 1.01) if key == (2, 2) else drift * rng.uniform(0.97, 1.03)
            slot = settings.slot(*key) if settings else None
            factor = unit_factor(slot.amount_unit) if slot else None
            reported = amount * variation * 1e-6 / (factor or 1e-6)
            peaks[key] = (reported, rt + rng.uniform(-0.2, 0.2), area * variation, height * variation)
        return peaks

    def registers(self) -> list[int]:
        now = self._clock()
        elapsed = now - self._origin
        cycle = int(elapsed // self._cycle)
        phase = elapsed - cycle * self._cycle
        completed = cycle + (1 if phase >= self._run_time else 0)
        posted = cycle + (1 if phase >= self._run_time + 1 else 0)
        sim = self.simulator
        if phase < self._run_time:
            sim.set(codes.INSTRUMENT_STATE, codes.RUNNING_STATE)
            sim.set(codes.RUNNING_TIME, int(phase))
        else:
            sim.set(codes.INSTRUMENT_STATE, 4)
            sim.set(codes.RUNNING_TIME, 0)
        if completed:
            injection = datetime.fromtimestamp(self._origin + (completed - 1) * self._cycle)
            sim.set(codes.RUN_NUMBER, self._first + completed - 1)
            sim.set_injection_time(injection.replace(microsecond=0))
        if posted:
            sim.post_results(self._peaks(posted - 1), settings=self._settings())
        return sim.registers()


class SimulatedInputRegisters(InputRegisterSource):
    """Serves a simulator's registers in place of the network; can be 'unplugged'."""

    def __init__(self, registers: Callable[[], list[int]], register_map: RegisterMap) -> None:
        self._registers = registers
        self._map = register_map
        self._open = False
        self.unplugged = False

    def describe(self) -> str:
        return "simulated GC"

    @property
    def is_open(self) -> bool:
        return self._open

    def open(self) -> None:
        if self.unplugged:
            raise ConnectionError("Simulated GC is unplugged")
        self._open = True

    def close(self) -> None:
        self._open = False

    def read_input_registers(self, address: int, count: int) -> list[int]:
        if not self._open or self.unplugged:
            self._open = False
            raise ConnectionError("Simulated GC connection lost")
        block = self._registers()
        start = address - self._map.start
        if start < 0 or start + count > len(block):
            raise IOError("Read outside the simulated map")
        return block[start:start + count]

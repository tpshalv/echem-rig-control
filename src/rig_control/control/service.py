from rig_control.devices.pressure_controller import PressureController
from dataclasses import asdict, dataclass
from collections import deque
from collections.abc import Callable
import json
from datetime import datetime, timezone
from traceback import format_exc
from enum import StrEnum
from threading import RLock
from functools import wraps


def serialized(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._control_lock:
            return method(self, *args, **kwargs)
    return call

from rig_control.control.commands import (
    CommandSource,
    ControlCommand,
    HeatSht45,
    EnterDeviceSafeState,
    SetMfcFlow,
    SetPressureSetpoint,
    ResumePressureControl,
    SetPowerSupplyCurrentLimit,
    SetPowerSupplyOutput,
    SetPowerSupplyVoltage,
    SetControllerOutput,
    RearmController,
    SetTemperatureSetpoint,
    SetPumpDirection,
    SetPumpRunning,
    SetPumpSpeed,
    SetHotplateHeating,
    SetHotplateSpeed,
    SetHotplateStirring,
    SetHotplateTemperature,
)
from rig_control.devices.esp32_controller import Esp32Controller
from rig_control.devices.ohaus_guardian_5000.driver import OhausGuardian5000
from rig_control.devices.lumel_re72 import LumelRe72
from rig_control.devices.manager import DeviceManager
from rig_control.devices.mass_flow_controller import (
    MassFlowController,
)
from rig_control.devices.power_supply import PowerSupply
from rig_control.devices.pump import Pump
from rig_control.devices.sensirion_sht45.driver import SensirionSht45
from rig_control.devices.safe_state import SafeStateCapable
from rig_control.models import Event, EventSeverity, EventSink


class ControlMode(StrEnum):
    """Who may issue ordinary control commands."""

    IDLE = "idle"
    RECIPE_ACTIVE = "recipe_active"
    CALIBRATION_ACTIVE = "calibration_active"
    FAULT_LOCKED = "fault_locked"


class ControlAccessError(RuntimeError):
    """A command is not permitted in the current control mode."""


class LimitExceeded(ControlAccessError):
    """A command asks a device for more than an operating limit allows."""


class ControlExecutionError(RuntimeError):
    """An authorized command failed during execution."""


@dataclass(frozen=True, slots=True)
class ExecutedCommand:
    """Audit record for one successfully executed command."""

    command: ControlCommand
    executed_at: datetime
    message: str

@dataclass(frozen=True, slots=True)
class SafeStateDeviceResult:
    """Result of requesting safe state from one device."""

    device_id: str
    succeeded: bool
    message: str
    technical_details: str | None = None


@dataclass(frozen=True, slots=True)
class GlobalSafeStateResult:
    """Combined result of requesting safe state across the rig."""

    requested_at: datetime
    device_results: tuple[SafeStateDeviceResult, ...]

    @property
    def all_succeeded(self) -> bool:
        return all(
            result.succeeded
            for result in self.device_results
        )

    @property
    def failures(self) -> tuple[SafeStateDeviceResult, ...]:
        return tuple(
            result
            for result in self.device_results
            if not result.succeeded
        )

class RigControlService:
    """Authorize and route commands to registered device capabilities."""

    def __init__(
        self, device_manager: DeviceManager, *, event_sink: EventSink | None = None,
    ) -> None:
        self._device_manager = device_manager
        self._control_lock = RLock()
        self._mode = ControlMode.IDLE
        self._history: list[ExecutedCommand] = []
        self._event_sink = event_sink
        self._audit_failures: deque[str] = deque(maxlen=100)
        #: Operating limits every command must pass, whoever sends it: returns
        #: why a command is refused, or None.  Set by the session.
        self.limit_guard: Callable[[ControlCommand], str | None] | None = None

    def limit_problem(self, command: ControlCommand) -> str | None:
        """Why ``command`` would be refused by the operating limits, without sending it."""
        guard = self.limit_guard
        return None if guard is None else guard(command)

    @property
    def audit_failures(self) -> tuple[str, ...]:
        return tuple(self._audit_failures)

    @property
    def mode(self) -> ControlMode:
        return self._mode

    @property
    def history(self) -> tuple[ExecutedCommand, ...]:
        return tuple(self._history)

    @serialized
    def begin_recipe_control(self) -> None:
        if self.mode is not ControlMode.IDLE:
            raise ControlAccessError(
                "Recipe control can begin only while control mode "
                f"is idle; current mode is {self.mode.value!r}"
            )

        self._mode = ControlMode.RECIPE_ACTIVE

    @serialized
    def end_recipe_control(self) -> None:
        if self.mode is not ControlMode.RECIPE_ACTIVE:
            raise ControlAccessError(
                "Recipe control is not currently active"
            )

        self._mode = ControlMode.IDLE

    @serialized
    def begin_calibration_control(self) -> None:
        if self.mode is not ControlMode.IDLE:
            raise ControlAccessError("Calibration requires idle control")
        self._mode = ControlMode.CALIBRATION_ACTIVE

    @serialized
    def end_calibration_control(self) -> None:
        if self.mode is ControlMode.CALIBRATION_ACTIVE:
            self._mode = ControlMode.IDLE

    @serialized
    def enter_fault_lock(self) -> None:
        """Block ordinary control until explicitly cleared."""

        self._mode = ControlMode.FAULT_LOCKED

    @serialized
    def clear_fault_lock(self) -> None:
        if self.mode is not ControlMode.FAULT_LOCKED:
            raise ControlAccessError(
                "Control service is not fault-locked"
            )

        self._mode = ControlMode.IDLE

    @serialized
    def enter_global_safe_state(
        self,
        source: CommandSource = CommandSource.SAFETY_SYSTEM,
    ) -> GlobalSafeStateResult:
        """Request safe state from every capable device.

        Every device is attempted even if another device fails.
        """

        requested_at = datetime.now(timezone.utc)
        results: list[SafeStateDeviceResult] = []

        # A safe-state request stops recipe control, but it does not create
        # or clear a genuine fault lock.
        if self.mode in {ControlMode.RECIPE_ACTIVE, ControlMode.CALIBRATION_ACTIVE}:
            self._mode = ControlMode.IDLE

        # Stop sources before isolating the downstream GC; attempt every device
        # even if an earlier source could not be stopped.
        stop_order = sorted(self._device_manager.device_ids, key=lambda device_id:
                            isinstance(self._device_manager.get(device_id), PressureController))
        for device_id in stop_order:
            device = self._device_manager.get(device_id)

            # Sensors and other read-only devices may have no physical
            # safe-state action. They are not treated as failures.
            if not isinstance(device, SafeStateCapable):
                continue

            try:
                executed = self.execute(
                    EnterDeviceSafeState(
                        device_id=device_id,
                        source=source,
                    )
                )
            except Exception as error:
                results.append(
                    SafeStateDeviceResult(
                        device_id=device_id,
                        succeeded=False,
                        message=(
                            f"Safe-state request failed for "
                            f"{device_id!r}. "
                            f"{type(error).__name__}: {error}"
                        ),
                        technical_details=format_exc(),
                    )
                )
                continue

            results.append(
                SafeStateDeviceResult(
                    device_id=device_id,
                    succeeded=True,
                    message=executed.message,
                )
            )

        return GlobalSafeStateResult(
            requested_at=requested_at,
            device_results=tuple(results),
        )

    @serialized
    def execute(
        self,
        command: ControlCommand,
    ) -> ExecutedCommand:
        """Authorize, execute and record one command."""

        self._validate_command_type(command)

        # An individual safety command must revoke sweep ownership too; otherwise
        # a later calibration step could undo a device's emergency shutdown.
        if self.mode is ControlMode.CALIBRATION_ACTIVE and (
            isinstance(command, EnterDeviceSafeState) or command.source is CommandSource.SAFETY_SYSTEM
        ):
            self._mode = ControlMode.IDLE

        try:
            self._authorize(command)
            problem = self.limit_problem(command)
            if problem:
                raise LimitExceeded(problem)
            with self._device_manager.operation(command.device_id):
                message = self._dispatch(command)
        except ControlAccessError as error:
            self._audit(command, "blocked", str(error))
            raise
        except Exception as error:
            self._audit(command, "failed", f"{type(error).__name__}: {error}")
            raise ControlExecutionError(
                f"Command {type(command).__name__} failed for "
                f"device {command.device_id!r}: "
                f"{type(error).__name__}: {error}"
            ) from error

        audit_error = self._audit(command, "succeeded", message)
        if audit_error:
            message += f" WARNING: command executed, but audit recording failed: {audit_error}"
        record = ExecutedCommand(
            command=command,
            executed_at=datetime.now(timezone.utc),
            message=message,
        )
        self._history.append(record)

        return record

    def _audit(self, command: ControlCommand, outcome: str, detail: str) -> str | None:
        if self._event_sink is None:
            return None
        event = Event(
            source=command.device_id,
            severity=EventSeverity.INFO if outcome == "succeeded" else EventSeverity.ERROR,
            message=json.dumps({
                "kind": "control_command",
                "command": type(command).__name__,
                "parameters": asdict(command),
                "outcome": outcome,
                "detail": detail,
            }, ensure_ascii=False),
        )
        try:
            self._event_sink(event, None)
        except Exception as error:
            failure = f"{type(error).__name__}: {error}"
            self._audit_failures.append(failure)
            return failure
        return None

    def _authorize(self, command: ControlCommand) -> None:
        if isinstance(command, EnterDeviceSafeState):
            return

        source = command.source
        if isinstance(command, HeatSht45) and source not in (
            CommandSource.MANUAL, CommandSource.RECIPE_OVERRIDE,
        ):
            raise ControlAccessError("SHT45 heating requires a manual request")

        if source is CommandSource.SAFETY_SYSTEM:
            return

        if self.mode is ControlMode.FAULT_LOCKED:
            raise ControlAccessError(
                f"{source.value} command "
                f"{type(command).__name__} is blocked because "
                "the control service is fault-locked"
            )

        if self.mode is ControlMode.CALIBRATION_ACTIVE:
            if source is not CommandSource.CALIBRATION:
                raise ControlAccessError("A flow calibration controls the rig")
            return
        if source is CommandSource.CALIBRATION:
            raise ControlAccessError("Calibration control has ended")

        if self.mode is ControlMode.RECIPE_ACTIVE:
            if source not in (CommandSource.RECIPE, CommandSource.RECIPE_OVERRIDE):
                raise ControlAccessError(
                    f"{source.value} command "
                    f"{type(command).__name__} is blocked while "
                    "a recipe controls the rig"
                )

            return

        if source in (CommandSource.RECIPE, CommandSource.RECIPE_OVERRIDE):
            raise ControlAccessError(
                f"Recipe command {type(command).__name__} is "
                "blocked because recipe control has not begun"
            )

    def _dispatch(self, command: ControlCommand) -> str:
        device = self._device_manager.get(command.device_id)

        if isinstance(command, HeatSht45):
            if not isinstance(device, SensirionSht45):
                raise TypeError("Only SHT45 sensors support this heater command")
            device.start_heater(extended=command.extended)
            action = ("Extended recovery started" if command.extended
                      else "Short pulse complete, cooling for 60 seconds")
            return f"{device.device_id} (SHT45 {device.configuration.serial_number}): {action}."

        if isinstance(command, ResumePressureControl):
            if not isinstance(device, PressureController):
                raise TypeError("Device is not a pressure controller")
            device.resume_regulation()
            return f"Resumed BPR {command.device_id!r} at its verified pressure setpoint."

        if isinstance(command, SetPressureSetpoint):
            if not isinstance(device, PressureController):
                raise TypeError("Device is not a pressure controller")
            device.set_pressure_setpoint(command.value, command.unit)
            return f"Set BPR {command.device_id!r} pressure to {command.value:g} {command.unit}."

        if isinstance(command, SetMfcFlow):
            if not isinstance(device, MassFlowController):
                raise TypeError(
                    f"Device {command.device_id!r} is not a "
                    "mass flow controller"
                )

            device.set_flow_setpoint(command.flow, command.unit)

            return (
                f"Set MFC {command.device_id!r} flow to "
                f"{command.flow} {command.unit or device.limits.flow_unit}."
            )

        if isinstance(command, SetPowerSupplyVoltage):
            supply = self._require_power_supply(
                device,
                command.device_id,
            )
            supply.set_voltage(command.voltage)

            return (
                f"Set power supply {command.device_id!r} "
                f"voltage to {command.voltage} V."
            )

        if isinstance(command, SetPowerSupplyCurrentLimit):
            supply = self._require_power_supply(
                device,
                command.device_id,
            )
            supply.set_current_limit(command.current)

            return (
                f"Set power supply {command.device_id!r} "
                f"current setting to {command.current} A."
            )

        if isinstance(command, SetPowerSupplyOutput):
            supply = self._require_power_supply(
                device,
                command.device_id,
            )
            supply.set_output_enabled(command.enabled)

            state = "enabled" if command.enabled else "disabled"

            return (
                f"Power supply {command.device_id!r} "
                f"output {state}."
            )

        if isinstance(command, SetControllerOutput):
            controller = self._require_esp32_controller(device, command.device_id)
            controller.set_output(command.output_name, command.enabled)
            state = "enabled" if command.enabled else "disabled"
            return f"Controller {command.device_id!r} output {command.output_name!r} {state}."

        if isinstance(command, RearmController):
            controller = self._require_esp32_controller(device, command.device_id)
            controller.rearm()
            return f"Controller {command.device_id!r} watchdog rearmed."

        if isinstance(command, SetTemperatureSetpoint):
            if not isinstance(device, LumelRe72):
                raise TypeError(f"Device {command.device_id!r} is not an RE72")
            device.set_target_setpoint(command.value)
            return (
                f"Set RE72 {command.device_id!r} target setpoint to "
                f"{command.value:g} degC."
            )

        if isinstance(command, SetPumpSpeed):
            pump = self._require_pump(device, command.device_id)
            pump.set_speed_rpm(command.rpm)
            return f"Set pump {command.device_id!r} speed to {command.rpm:g} rpm."

        if isinstance(command, SetPumpDirection):
            pump = self._require_pump(device, command.device_id)
            pump.set_direction(command.direction)
            return f"Set pump {command.device_id!r} direction to {command.direction.value}."

        if isinstance(command, SetPumpRunning):
            pump = self._require_pump(device, command.device_id)
            if command.running:
                pump.start()
            else:
                pump.stop()
            state = "started" if command.running else "stopped"
            return f"Pump {command.device_id!r} {state}."

        if isinstance(command, SetHotplateTemperature):
            hotplate = self._require_hotplate(device, command.device_id)
            hotplate.set_target_temperature(command.temperature)
            return (
                f"Set hotplate {command.device_id!r} target temperature to "
                f"{command.temperature:g} degC."
            )

        if isinstance(command, SetHotplateSpeed):
            hotplate = self._require_hotplate(device, command.device_id)
            hotplate.set_target_speed(command.rpm)
            return f"Set hotplate {command.device_id!r} stir speed to {command.rpm:g} rpm."

        if isinstance(command, SetHotplateHeating):
            hotplate = self._require_hotplate(device, command.device_id)
            if command.enabled:
                hotplate.start_heating()
            else:
                hotplate.stop_heating()
            state = "started" if command.enabled else "stopped"
            return f"Hotplate {command.device_id!r} heating {state}."

        if isinstance(command, SetHotplateStirring):
            hotplate = self._require_hotplate(device, command.device_id)
            if command.enabled:
                hotplate.start_stirring()
            else:
                hotplate.stop_stirring()
            state = "started" if command.enabled else "stopped"
            return f"Hotplate {command.device_id!r} stirring {state}."

        if isinstance(command, EnterDeviceSafeState):
            if not isinstance(device, SafeStateCapable):
                raise TypeError(
                    f"Device {command.device_id!r} does not "
                    "provide a safe-state operation"
                )

            device.enter_safe_state()

            return (
                f"Device {command.device_id!r} entered its "
                "configured safe state."
            )

        raise TypeError(
            f"Unsupported control command: "
            f"{type(command).__name__}"
        )

    @staticmethod
    def _require_power_supply(
        device: object,
        device_id: str,
    ) -> PowerSupply:
        if not isinstance(device, PowerSupply):
            raise TypeError(
                f"Device {device_id!r} is not a power supply"
            )

        return device

    @staticmethod
    def _require_esp32_controller(device: object, device_id: str) -> Esp32Controller:
        if not isinstance(device, Esp32Controller):
            raise TypeError(f"Device {device_id!r} is not an ESP32 controller")
        return device

    @staticmethod
    def _require_pump(device: object, device_id: str) -> Pump:
        if not isinstance(device, Pump):
            raise TypeError(f"Device {device_id!r} is not a pump")
        return device

    @staticmethod
    def _require_hotplate(device: object, device_id: str) -> OhausGuardian5000:
        if not isinstance(device, OhausGuardian5000):
            raise TypeError(f"Device {device_id!r} is not a hotplate")
        return device

    @staticmethod
    def _validate_command_type(command: object) -> None:
        supported_types = (
            HeatSht45,
            SetMfcFlow,
            SetPressureSetpoint,
            ResumePressureControl,
            SetPowerSupplyVoltage,
            SetPowerSupplyCurrentLimit,
            SetPowerSupplyOutput,
            EnterDeviceSafeState,
            SetControllerOutput,
            RearmController,
            SetTemperatureSetpoint,
            SetPumpSpeed,
            SetPumpDirection,
            SetPumpRunning,
            SetHotplateTemperature,
            SetHotplateSpeed,
            SetHotplateHeating,
            SetHotplateStirring,
        )

        if not isinstance(command, supported_types):
            raise TypeError(
                "Control service received an unsupported "
                f"command object: {type(command).__name__}"
            )

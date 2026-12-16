from rig_control.control.commands.pressure import SetPressureSetpoint, ResumePressureControl
from rig_control.control.commands.common import (
    CommandSource,
    EnterDeviceSafeState,
)
from rig_control.control.commands.humidity import HeatSht45
from rig_control.control.commands.mfc import SetMfcFlow
from rig_control.control.commands.power_supply import (
    SetPowerSupplyCurrentLimit,
    SetPowerSupplyOutput,
    SetPowerSupplyVoltage,
)
from rig_control.control.commands.esp32 import (
    RearmController,
    SetControllerOutput,
    SetTemperatureSetpoint,
)
from rig_control.control.commands.pump import (
    SetPumpDirection,
    SetPumpRunning,
    SetPumpSpeed,
)
from rig_control.control.commands.hotplate import (
    SetHotplateHeating,
    SetHotplateSpeed,
    SetHotplateStirring,
    SetHotplateTemperature,
)


ControlCommand = (
    SetPressureSetpoint
    | ResumePressureControl
    | HeatSht45
    | SetMfcFlow
    | SetPowerSupplyVoltage
    | SetPowerSupplyCurrentLimit
    | SetPowerSupplyOutput
    | EnterDeviceSafeState
    | SetControllerOutput
    | RearmController
    | SetTemperatureSetpoint
    | SetPumpSpeed
    | SetPumpDirection
    | SetPumpRunning
    | SetHotplateTemperature
    | SetHotplateSpeed
    | SetHotplateHeating
    | SetHotplateStirring
)


__all__ = [
    "CommandSource",
    "ControlCommand",
    "EnterDeviceSafeState",
    "HeatSht45",
    "SetMfcFlow",
    "SetPressureSetpoint",
    "ResumePressureControl",
    "SetPowerSupplyCurrentLimit",
    "SetPowerSupplyOutput",
    "SetPowerSupplyVoltage",
    "SetControllerOutput",
    "RearmController",
    "SetTemperatureSetpoint",
    "SetPumpDirection",
    "SetPumpRunning",
    "SetPumpSpeed",
    "SetHotplateHeating",
    "SetHotplateSpeed",
    "SetHotplateStirring",
    "SetHotplateTemperature",
]

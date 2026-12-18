"""Construct the GC device from a rig profile role (real or simulated)."""

from rig_control.devices.agilent_990_gc.configuration import (
    DEFAULT_POLL_INTERVAL_SECONDS, configuration_from_profile, load_settings, simulation_defaults,
)
from rig_control.devices.agilent_990_gc.driver import Agilent990Gc
from rig_control.devices.agilent_990_gc.modbus import ModbusTcpInputRegisters
from rig_control.devices.agilent_990_gc.register_map import load_register_map
from rig_control.devices.agilent_990_gc.simulator import CyclingGcSimulator, SimulatedInputRegisters
from rig_control.models import EventSink
from rig_control.rig_profile import DeviceBackend, RigProfile


def create_gc(profile: RigProfile, device_id: str, event_sink: EventSink | None = None) -> Agilent990Gc:
    role = profile.get_role(device_id)
    configuration = configuration_from_profile(profile, device_id)
    interval = role.poll_interval_seconds or DEFAULT_POLL_INTERVAL_SECONDS
    settings_loader = None
    if role.backend is DeviceBackend.SIMULATED:
        register_map = load_register_map(configuration.wmod_path)
        runtime = float(role.settings.get("simulated_run_time_s", 60.0))

        def settings_loader():
            return load_settings(configuration.resolved_settings_path, defaults=simulation_defaults(profile, runtime))

        cycle = CyclingGcSimulator(register_map, settings=lambda: device.settings,
                                   run_time_s=runtime,
                                   cycle_s=float(role.settings.get("simulated_cycle_s", 75.0)))
        source = SimulatedInputRegisters(cycle.registers, register_map)
    else:
        source = ModbusTcpInputRegisters(configuration.host, configuration.port, configuration.unit_id,
                                         configuration.timeout_seconds)
    device = Agilent990Gc(configuration, source, event_sink=event_sink, poll_interval_seconds=interval,
                          settings_loader=settings_loader)
    return device

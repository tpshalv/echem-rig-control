import json
from datetime import datetime, timedelta
from time import monotonic, sleep
from pathlib import Path

from rig_control.app_paths import settings_directory as app_settings_directory
from rig_control.data.recording_policy import load_policy, policy_path
from rig_control.app_settings import AppSettings
from rig_control.app_paths import resolve_output_directory
from rig_control.devices.agilent_990_gc import codes
from rig_control.devices.agilent_990_gc.driver import CONNECTED, Agilent990Gc
from rig_control.devices.agilent_990_gc.store import GcDataStore
from rig_control.display_units import EXPORT_UNITS_KEY
from rig_control.supply_limits import SupplyLimitGuard, instrument_maximums
from rig_control.calibrated_channels import CalibratedChannels
from rig_control.cell_area import CellArea
from rig_control.control.service import RigControlService
from rig_control.data.directory_writer import DirectoryExperimentWriter
from rig_control.data.run_context import capture_run_context
from rig_control.device_factory import create_device_manager
from rig_control.devices.manager import DeviceManager
from rig_control.devices.esp32_controller import Esp32Controller
from rig_control.event_logging import TechnicalEventLogger
from rig_control.experiment_recording import ExperimentRecorder
from rig_control.models import Event, EventSeverity
from rig_control.polling import PollingService
from rig_control.rig_profile import RigProfile
from rig_control.runtime_diagnostics import RuntimeDiagnostics
from rig_control.recipes.execution import RecipeRunner
from rig_control.flow.calibration import LeakCheckStore, load_preferences, preferences_path
from rig_control.flow.gc_inputs import GcAnalysisInputs
from rig_control.flow.indicator import ExcessFlowIndicator
from rig_control.flow.leak_check import LeakCheckRunner


class ApplicationSession:
    """Own all shared runtime objects for one selected rig profile."""

    def __init__(
        self,
        profile: RigProfile,
        settings: AppSettings,
        *,
        settings_directory: str | Path = ".",
    ) -> None:
        self.profile = profile
        self.settings = settings
        log_path = Path(settings.technical_log_path)
        if not log_path.is_absolute():
            log_path = Path(settings_directory) / log_path
        self.technical_log = TechnicalEventLogger(log_path)
        self.technical_log.record(
            Event(source="application", message="Application session started.")
        )
        self.device_manager: DeviceManager = create_device_manager(
            profile,
            event_sink=self.record_control_event,
            pressure_policy=settings.pressure_policy,
            keithley_2280s_nplc=settings.keithley_2280s_nplc,
        )
        self.control_service = RigControlService(
            self.device_manager, event_sink=self.record_control_event,
        )
        #: The operator's choice of which channels are recorded (decisions/0029).
        self.recording_policy_path = policy_path(app_settings_directory(), profile.profile_id)
        self.experiment_recorder = ExperimentRecorder(
            context_provider=self._recording_context,
            finish_injections=self._finish_injections,
            finish_sidecars=self._finish_gc_summaries,
            policy_provider=lambda: load_policy(self.recording_policy_path),
            start_guard=lambda: self.excess_flow.lock,
            writer_factory=lambda root_directory: DirectoryExperimentWriter(
                root_directory,
                export_bin_seconds=settings.export_bin_seconds,
                live_export_interval_seconds=(
                    settings.live_export_interval_seconds
                ),
            )
        )
        #: Flow and current history for each GC run's FE and carbon balance.
        self.gc_inputs = GcAnalysisInputs(self.device_manager, profile,
                                          default_current_source=lambda: self.excess_flow.supply_id)
        self._attach_gc_stores()
        self.cell_area = CellArea(is_locked=lambda: self.experiment_recorder.is_recording)
        self.calibrated_channels = CalibratedChannels(
            is_recording=lambda: self.experiment_recorder.is_recording,
            cell_area=self.cell_area,
        )
        #: Every current and voltage sent to a supply must pass these (decisions/0028).
        self.supply_limits = settings.supply_limits
        self.control_service.limit_guard = SupplyLimitGuard(
            self.supply_limits, lambda: self.cell_area.cm2, instrument_maximums(self.device_manager))
        self.recipe_runner = RecipeRunner(
            self.control_service,
            self.device_manager,
            supply_limits=self.supply_limits,
            recorder=self.experiment_recorder,
            event_sink=lambda event: self.record_control_event(event),
            pump_calibrations=self.calibrated_channels.pumps,
            cell_area=self.cell_area,
        )
        leak_check_store = LeakCheckStore()
        self.excess_flow = ExcessFlowIndicator(self.device_manager, profile.profile_id, store=leak_check_store,
            is_recording=lambda: self.experiment_recorder.is_recording,
            is_paused=lambda: self.leak_check.is_running,
            supply_id=load_preferences(preferences_path(profile.profile_id)).get("supply_id", ""),
            instruments=lambda: (self.leak_check.inlets(), self.leak_check.outlets()),
            preferences_file=preferences_path(profile.profile_id))
        self.polling_service = PollingService(
            self.device_manager,
            publish_interval_seconds=settings.publish_interval_seconds,
            device_intervals_seconds={
                role.device_id: role.poll_interval_seconds
                for role in profile.enabled_roles
                if role.poll_interval_seconds is not None
            },
            batch_handler=self.experiment_recorder.record_batch,
            event_sink=self.technical_log.record,
            derived_readings=self.calibrated_channels.add_to,
            batch_transform=self._process_flow_batch,
            reconnect_delay_seconds=settings.device_reconnect_interval_seconds,
            reconnect_attempts=settings.device_reconnect_attempts,
        )
        self.leak_check = LeakCheckRunner(self.device_manager, self.control_service, leak_check_store, profile,
            monitoring=lambda: self.polling_service.is_running,
            event_sink=lambda event: self.record_control_event(event))
        diagnostic_path = log_path.with_name("runtime-health.jsonl")
        self.runtime_diagnostics = RuntimeDiagnostics(
            diagnostic_path,
            metric_providers={
                "polling": self.polling_service.diagnostic_metrics,
                "recorder": self.experiment_recorder.diagnostic_metrics,
                "esp32_heartbeats": self._esp32_heartbeat_metrics,
            },
            event_sink=self.technical_log.record,
        )
        self.runtime_diagnostics.start()
        self._closed = False

    def gas_chromatographs(self) -> tuple[Agilent990Gc, ...]:
        return _gas_chromatographs(self.device_manager)

    def _attach_gc_stores(self) -> None:
        """GC runs go to a continuous archive, and into the run folder while recording."""
        def recording_directory():
            recorder = self.experiment_recorder
            return recorder.experiment_directory if recorder.is_recording else None
        for gc in self.gas_chromatographs():
            archive = (gc.configuration.archive_directory
                       or resolve_output_directory(self.settings.default_output_directory) / "GC")
            gc.attach_store(GcDataStore(gc.device_id, Path(archive), recording_directory,
                                        lambda: self.experiment_recorder.stop_time))
            gc.attach_analysis(self.gc_inputs.analyse)

    def _finish_injections(self, cutoff: datetime) -> None:
        """Wait for injections already running or being confirmed, including journal delivery."""
        recorder = self.experiment_recorder
        started = recorder.recording_started_at
        pending = {}
        for gc in self.gas_chromatographs():
            status = gc.status_snapshot(cutoff)
            running = status.live.get("instrument_state") == codes.RUNNING_STATE or status.live.get("running_time_s")
            # A just-confirmed record may still be queued between driver and recorder.
            confirming = status.last_confirmed_at and started and status.last_confirmed_at >= started
            if running or status.pending_record or confirming:
                previous = status.last_confirmed_at if running or status.pending_record else None
                # A previous run can still be confirming as the next method
                # starts. Do not finish on the older injection in that case.
                target = None
                if running and status.pending_record and status.last_read_at:
                    target = status.last_read_at - timedelta(seconds=(status.live.get("running_time_s") or 0) + 2)
                pending[gc] = (previous, target, monotonic() + gc.pending_timeout_s(status))
        while pending:
            for gc, (previous, target, deadline) in list(pending.items()):
                status = gc.status_snapshot()
                stamp = (status.latest_confirmed or {}).get("injection_time_pc")
                if stamp and status.last_confirmed_at != previous:
                    injected = datetime.fromisoformat(stamp)
                    delivered = recorder.last_injection(gc.device_id) == injected
                    if injected > cutoff or (delivered and (target is None or injected >= target)):
                        del pending[gc]
                        continue
                if (not self.polling_service.is_running or status.connection != CONNECTED
                        or monotonic() >= deadline):
                    warning = Event(gc.device_id, "Recording ended before the final GC result was available.",
                                    EventSeverity.WARNING)
                    self.technical_log.record(warning)
                    del pending[gc]
            if pending:
                sleep(0.1)

    def _finish_gc_summaries(self, run: Path) -> None:
        for gc in self.gas_chromatographs():
            for problem in gc.finalize_summary(run / "gc"):
                self.technical_log.record(Event(gc.device_id, f"GC summary failed: {problem}", EventSeverity.WARNING))

    def _process_flow_batch(self, batch):
        self.leak_check.observe(batch)
        self.gc_inputs.observe(batch)
        return self.excess_flow.process(batch)

    def _recording_context(self):
        return {**capture_run_context(self.profile, self.settings, self.device_manager),
                **self.calibrated_channels.snapshot(self.device_manager),
                **self.excess_flow.snapshot(),
                **self.cell_area.snapshot(),
                **_gc_context(self.device_manager),
                # Fixed at the start, so a run's CSV and Excel never mix units.
                EXPORT_UNITS_KEY: json.dumps(self.settings.display_units.as_dict(), ensure_ascii=False)}

    def record_control_event(self, event: Event, details: str | None = None) -> None:
        """Send commands to both the technical log and the active run journal."""
        failures = []
        for record in (
            lambda: self.technical_log.record(event, details),
            lambda: self.experiment_recorder.record_event(event),
        ):
            try:
                record()
            except Exception as error:
                failures.append(str(error))
        if failures:
            raise RuntimeError("; ".join(failures))

    def _esp32_heartbeat_metrics(self) -> dict[str, object]:
        return {
            device_id: device.heartbeat_diagnostics()
            for device_id in self.device_manager.device_ids
            if isinstance(
                (device := self.device_manager.get(device_id)),
                Esp32Controller,
            )
        }

    @property
    def is_closed(self) -> bool:
        return self._closed

    def stop_feature_services(self) -> tuple[str, ...]:
        failures: list[str] = []
        if self.leak_check.is_running:
            self.leak_check.stop()
            if not self.leak_check.join(10):
                self.control_service.enter_global_safe_state()
                failures.append("Leak check did not stop within 10 seconds; safe state requested")
        if self.recipe_runner.is_running:
            self.recipe_runner.stop()
            result = self.recipe_runner.join(10.0)
            if result is None and not self.experiment_recorder.is_finalising:
                failures.append("Recipe did not stop within 10 seconds")
        if self.experiment_recorder.is_recording and self.experiment_recorder.stop_time is None:
            try:
                self.experiment_recorder.stop()
            except Exception as error:
                failures.append(f"Could not stop recording: {error}")
        self.experiment_recorder.wait_for_finalisation()
        if self.polling_service.is_running:
            try:
                self.polling_service.stop()
            except Exception as error:
                failures.append(f"Could not stop polling: {error}")
        return tuple(failures)

    def close(self) -> tuple[str, ...]:
        if self._closed:
            return ()
        failures = list(self.stop_feature_services())
        failures.extend(str(error) for error in self.device_manager.disconnect_all())
        try:
            self.runtime_diagnostics.stop()
        except Exception as error:
            failures.append(f"Could not stop runtime diagnostics: {error}")
        self.technical_log.record(
            Event(
                source="application",
                message=(
                    "Application session stopped cleanly."
                    if not failures
                    else "Application session stopped with problems: "
                    + "; ".join(failures)
                ),
            )
        )
        self.technical_log.close()
        self._closed = True
        return tuple(failures)


def _gas_chromatographs(manager: DeviceManager) -> tuple[Agilent990Gc, ...]:
    return tuple(device for device_id in manager.device_ids
                 if isinstance(device := manager.get(device_id), Agilent990Gc))


def _gc_context(manager: DeviceManager) -> dict[str, str]:
    """Map and settings each GC uses, frozen into the run's metadata."""
    gcs = _gas_chromatographs(manager)
    if not gcs:
        return {}
    return {"gas_chromatographs_json": json.dumps({gc.device_id: gc.recording_summary() for gc in gcs})}

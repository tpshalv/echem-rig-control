from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from dataclasses import replace
from threading import Condition, Lock, RLock
from contextlib import nullcontext

from rig_control.data.annotations import AnnotationRecord
from rig_control.data.directory_writer import DirectoryExperimentWriter
from rig_control.data.experiment import ExperimentMetadata
from rig_control.data.recording_policy import METADATA_KEY, ChannelFilter, RecordingPolicy
from rig_control.data.writer import ExperimentWriter
from rig_control.polling import PollingBatch
from rig_control.models import Event


WriterFactory = Callable[[str | Path], ExperimentWriter]


class ExperimentRecorder:
    """Thread-safe bridge from polling batches to an experiment writer."""

    def __init__(
        self,
        *,
        writer_factory: WriterFactory = DirectoryExperimentWriter,
        context_provider: Callable[[], dict[str, str]] | None = None,
        start_guard=None,
        policy_provider: Callable[[], RecordingPolicy] | None = None,
        finish_injections: Callable[[datetime], None] | None = None,
        finish_sidecars: Callable[[Path], None] | None = None,
    ) -> None:
        self._writer_factory = writer_factory
        self._finish_injections = finish_injections
        self._finish_sidecars = finish_sidecars
        self._cutoff: datetime | None = None
        self._injections: dict[str, datetime] = {}
        #: Which channels a new run keeps; fixed when the run starts.
        self._policy_provider = policy_provider
        self._filter: ChannelFilter | None = None
        self._context_provider = context_provider
        self._start_guard = start_guard or nullcontext
        self._lock = RLock()
        self._export_lock = Lock()
        self._finalised = Condition(self._lock)
        self._finalising = 0
        self._last_writer: ExperimentWriter | None = None
        self._writer: ExperimentWriter | None = None
        self._metadata: ExperimentMetadata | None = None
        self._measurement_records_written = 0
        self._event_records_written = 0

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._writer is not None and self._writer.is_open

    def diagnostic_metrics(self) -> dict[str, object]:
        """Return recorder state without retaining measurement data."""

        with self._lock:
            writer = self._writer
            directory = getattr(writer, "experiment_directory", None)
            return {
                "recording": writer is not None and writer.is_open,
                "measurement_records_written": self._measurement_records_written,
                "event_records_written": self._event_records_written,
                "experiment_directory": (
                    str(directory) if directory is not None else None
                ),
            }

    def start(
        self,
        *,
        metadata: ExperimentMetadata,
        root_directory: str | Path,
    ) -> None:
        with self._start_guard():
            self._start(metadata=metadata, root_directory=root_directory)

    def _start(self, *, metadata: ExperimentMetadata, root_directory: str | Path) -> None:
        """Create and open a new experiment recording."""

        # Capture outside the recorder lock: device operations can themselves
        # publish audit events to this recorder.
        if self._context_provider is not None:
            metadata = replace(metadata, extra={
                **metadata.extra, **self._context_provider(),
            })
        policy = self._policy_provider() if self._policy_provider is not None else None
        if policy is not None:
            metadata = replace(metadata, extra={**metadata.extra, METADATA_KEY: policy.to_json()})
        with self._lock:
            if self.is_recording:
                raise RuntimeError("An experiment is already being recorded")

            writer = self._writer_factory(root_directory)
            writer.open_experiment(metadata)
            self._injections.clear()
            self._writer = writer
            self._last_writer = writer
            self._metadata = metadata
            self._filter = None if policy is None else ChannelFilter(policy)
            self._measurement_records_written = 0
            self._event_records_written = 0

    def record_event(self, event: Event) -> None:
        """Record a command/configuration event only while a run is active."""
        with self._lock:
            if self._cutoff is None and self._writer is not None and self._writer.is_open:
                self._writer.write_event(event)
                self._event_records_written += 1

    def record_annotation(self, record: AnnotationRecord) -> None:
        """Record an operator note; unlike events, refuse rather than drop it."""
        with self._lock:
            if self._writer is None or not self._writer.is_open:
                raise RuntimeError("Notes can only be added while recording")
            self._writer.write_annotation(record)

    @property
    def metadata(self) -> ExperimentMetadata | None:
        """Metadata of the current run, or of the last one once stopped."""
        with self._lock:
            return self._metadata

    @property
    def recording_started_at(self) -> datetime | None:
        with self._lock:
            if self._writer is None or self._metadata is None:
                return None
            return self._metadata.started_at

    @property
    def experiment_directory(self) -> Path | None:
        with self._lock:
            return getattr(self._last_writer, "experiment_directory", None)

    def export_excel(self, directory: str | Path | None = None) -> Path:
        """Export outside the acquisition lock so readings keep being saved."""
        from rig_control.data.export import export_excel

        with self._export_lock:
            with self._lock:
                writer = self._last_writer
            if directory is not None:
                return export_excel(directory)
            if not isinstance(writer, DirectoryExperimentWriter):
                raise RuntimeError("No experiment folder is available to export")
            return writer.export_excel()

    @property
    def is_finalising(self) -> bool:
        """True while a stopped run's final CSV/Excel exports are being written."""
        with self._lock:
            return self._finalising > 0

    def wait_for_finalisation(self, timeout: float | None = None) -> bool:
        """Block until every stopped run has finished its final exports."""
        with self._finalised:
            return self._finalised.wait_for(lambda: self._finalising == 0, timeout)

    @property
    def stop_time(self) -> datetime | None:
        with self._lock:
            return self._cutoff

    def last_injection(self, device_id: str) -> datetime | None:
        with self._lock:
            return self._injections.get(device_id)

    def stop(self) -> None:
        """End acquisition, drain outstanding injections, then export the stopped run."""
        with self._lock:
            if not self.is_recording or self._cutoff is not None:
                raise RuntimeError("No experiment is being recorded or stop already in progress")
            writer = self._writer
            self._cutoff = cutoff = datetime.now(UTC)
            self._finalising += 1
        assert writer is not None
        try:
            try:
                # Polling must be able to deliver the final injection while we wait.
                if self._finish_injections is not None:
                    self._finish_injections(cutoff)
            finally:
                with self._lock:
                    self._writer = None
                    self._cutoff = None
                with self._export_lock:
                    try:
                        directory = getattr(writer, "experiment_directory", None)
                        if self._finish_sidecars is not None and directory is not None:
                            self._finish_sidecars(directory)
                    finally:
                        writer.close_experiment()
        finally:
            with self._finalised:
                self._finalising -= 1
                self._finalised.notify_all()

    def record_batch(self, batch: PollingBatch) -> None:
        """Record each newly acquired measurement exactly once."""

        if not isinstance(batch, PollingBatch):
            raise TypeError("Experiment recorder requires a PollingBatch")

        with self._lock:
            if not self.is_recording:
                return

            assert self._writer is not None
            records = batch.measurements
            events = batch.events
            injections = {r.device_id: r.measurement.timestamp for r in records if r.channel == "run_number"}
            if self._cutoff is not None:
                # Only the injection-time channels of an outstanding result. The
                # instrument diagnostics use the later poll timestamp.
                records = tuple(r for r in records if injections.get(r.device_id) == r.measurement.timestamp
                                and r.measurement.timestamp <= self._cutoff)
                if not records:
                    return
                events = ()
            measurements = records if self._filter is None else self._filter.keep(records)
            self._writer.write_events(events)
            self._writer.write_measurements(measurements)
            self._injections.update(injections)
            self._event_records_written += len(events)
            self._measurement_records_written += len(measurements)

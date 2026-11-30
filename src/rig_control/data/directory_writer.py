import json
import os
import re
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import TextIO

from rig_control.atomic_replace import replace_atomically
from rig_control.data.annotations import (
    ANNOTATIONS_JOURNAL,
    AnnotationRecord,
    annotation_record_to_dict,
)
from rig_control.data.experiment import ExperimentMetadata
from rig_control.data.records import MeasurementRecord
from rig_control.data.serialization import (
    DATA_SCHEMA_VERSION,
    event_to_dict,
    experiment_metadata_to_dict,
    measurement_record_to_dict,
)
from rig_control.data.export import export_excel, export_experiment_files, export_wide_csv
from rig_control.data.journal_files import (
    MEASUREMENTS,
    compress_measurement_journal,
    remove_export_cache,
)
from rig_control.data.writer import ExperimentWriter
from rig_control.models import Event


class DirectoryExperimentWriter(ExperimentWriter):
    """Write one experiment into a self-contained directory."""

    def __init__(
        self,
        root_directory: str | Path,
        *,
        export_bin_seconds: float = 1.0,
        live_export_interval_seconds: float = 60.0,
    ) -> None:
        self._root_directory = Path(root_directory)
        self._export_bin_seconds = self._validate_export_bin_seconds(
            export_bin_seconds
        )
        self._live_export_interval_seconds = (
            self._validate_live_export_interval_seconds(
                live_export_interval_seconds
            )
        )
        self._last_live_export_at: float | None = None
        self._live_export_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="rig-live-export",
        )
        self._live_export_future: Future[Path] | None = None
        self._experiment_directory: Path | None = None
        self._metadata: ExperimentMetadata | None = None
        self._measurement_file: TextIO | None = None
        self._event_file: TextIO | None = None
        self._annotation_file: TextIO | None = None
        self._is_open = False

    @property
    def is_open(self) -> bool:
        return self._is_open

    @property
    def experiment_directory(self) -> Path | None:
        return self._experiment_directory

    def open_experiment(
        self,
        metadata: ExperimentMetadata,
    ) -> None:
        if self.is_open:
            raise RuntimeError(
                "An experiment is already open for recording"
            )

        if not isinstance(metadata, ExperimentMetadata):
            raise TypeError(
                "Experiment writer requires ExperimentMetadata"
            )

        directory_name = self._make_directory_name(metadata)
        experiment_directory = (
            self._root_directory / directory_name
        )

        if experiment_directory.exists():
            raise FileExistsError(
                "Experiment output directory already exists: "
                f"{experiment_directory}"
            )

        try:
            experiment_directory.mkdir(
                parents=True,
                exist_ok=False,
            )

            self._write_json_atomically(
                experiment_directory / "metadata.json",
                experiment_metadata_to_dict(metadata),
            )
            snapshot = metadata.extra.get("configuration_snapshot_json")
            if snapshot is not None:
                self._write_json_atomically(
                    experiment_directory / "configuration.json",
                    json.loads(snapshot),
                )
            self._write_json_atomically(
                experiment_directory / "recording-state.json",
                {
                    "schema_version": DATA_SCHEMA_VERSION,
                    "experiment_id": metadata.experiment_id,
                    "state": "recording",
                    "updated_at": datetime.now(
                        timezone.utc
                    ).isoformat(),
                },
            )

            measurement_file = (
                experiment_directory
                / MEASUREMENTS
            ).open(
                "a",
                encoding="utf-8",
                buffering=1,
            )
            event_file = (
                experiment_directory
                / "events.journal.jsonl"
            ).open(
                "a",
                encoding="utf-8",
                buffering=1,
            )
            annotation_file = (
                experiment_directory
                / ANNOTATIONS_JOURNAL
            ).open(
                "a",
                encoding="utf-8",
                buffering=1,
            )

        except Exception:
            self._close_files()
            self._experiment_directory = None
            self._metadata = None
            self._is_open = False
            raise

        self._experiment_directory = experiment_directory
        self._metadata = metadata
        self._measurement_file = measurement_file
        self._event_file = event_file
        self._annotation_file = annotation_file
        self._is_open = True

    def write_measurement(
        self,
        record: MeasurementRecord,
    ) -> None:
        self._require_open()

        if not isinstance(record, MeasurementRecord):
            raise TypeError(
                "Experiment writer requires MeasurementRecord"
            )

        assert self._measurement_file is not None

        self.write_measurements((record,))

    def write_measurements(
        self,
        records: Iterable[MeasurementRecord],
    ) -> None:
        self._require_open()
        prepared = tuple(records)
        if any(not isinstance(record, MeasurementRecord) for record in prepared):
            raise TypeError("Experiment writer requires MeasurementRecord")
        if not prepared:
            return
        assert self._measurement_file is not None
        self._write_json_lines(
            self._measurement_file,
            (measurement_record_to_dict(record) for record in prepared),
        )
        self._refresh_live_export_if_due()

    def write_event(self, event: Event) -> None:
        self._require_open()

        if not isinstance(event, Event):
            raise TypeError(
                "Experiment writer requires Event"
            )

        assert self._event_file is not None

        self.write_events((event,))

    def write_events(self, events: Iterable[Event]) -> None:
        self._require_open()
        prepared = tuple(events)
        if any(not isinstance(event, Event) for event in prepared):
            raise TypeError("Experiment writer requires Event")
        if not prepared:
            return
        assert self._event_file is not None
        self._write_json_lines(
            self._event_file,
            (event_to_dict(event) for event in prepared),
        )
        self._refresh_live_export_if_due()

    def write_annotation(self, record: AnnotationRecord) -> None:
        self._require_open()
        if not isinstance(record, AnnotationRecord):
            raise TypeError("Experiment writer requires AnnotationRecord")
        assert self._annotation_file is not None
        self._write_json_lines(
            self._annotation_file, (annotation_record_to_dict(record),)
        )
        self._refresh_live_export_if_due()

    def close_experiment(self) -> None:
        self._require_open()

        experiment_directory = self._experiment_directory
        metadata = self._metadata

        assert experiment_directory is not None
        assert metadata is not None

        try:
            self._flush_files()
            self._wait_for_live_export()
            self._close_files()
            self._is_open = False
            export_experiment_files(
                experiment_directory,
                bin_seconds=self._export_bin_seconds,
            )
            state = {
                "schema_version": DATA_SCHEMA_VERSION,
                "experiment_id": metadata.experiment_id,
                "state": "complete",
                "export_bin_seconds": self._export_bin_seconds,
            }
            state.update(self._tidy_finished_run(experiment_directory))
            state["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._write_json_atomically(
                experiment_directory / "recording-state.json", state,
            )
        finally:
            self._close_files()
            self._is_open = False
            self._live_export_executor.shutdown(wait=True)

    @staticmethod
    def _tidy_finished_run(directory: Path) -> dict[str, object]:
        """Compress the journal and drop the CSV cache once exports are written.

        Neither step can lose data: the plain journal is removed only after its
        compressed copy reads back identical, and the cache is rebuilt from the
        journal by any later export. A failure leaves the plain journal in place.
        """
        try:
            compress_measurement_journal(directory)
            remove_export_cache(directory)
        except Exception as error:  # noqa: BLE001 - the run is complete either way.
            return {"tidy_error": f"{type(error).__name__}: {error}"}
        return {}

    def export_excel(self) -> Path:
        """Queue a snapshot with CSV updates; journal writes remain independent."""
        if self._experiment_directory is None:
            raise RuntimeError("No experiment is available to export")
        if not self.is_open:
            return export_excel(self._experiment_directory,
                                bin_seconds=self._export_bin_seconds)
        return self._live_export_executor.submit(
            export_excel, self._experiment_directory,
            bin_seconds=self._export_bin_seconds,
        ).result()

    def _require_open(self) -> None:
        if not self.is_open:
            raise RuntimeError(
                "No experiment is open for recording"
            )

    def _close_files(self) -> None:
        if self._measurement_file is not None:
            self._measurement_file.close()
            self._measurement_file = None

        if self._event_file is not None:
            self._event_file.close()
            self._event_file = None

        if self._annotation_file is not None:
            self._annotation_file.close()
            self._annotation_file = None

    def _refresh_live_export_if_due(self) -> None:
        if self._live_export_interval_seconds <= 0:
            return
        if self._experiment_directory is None:
            return
        now = monotonic()
        if (
            self._last_live_export_at is not None
            and now - self._last_live_export_at
            < self._live_export_interval_seconds
        ):
            return
        if self._live_export_future is not None and not self._live_export_future.done():
            return
        self._flush_files()
        self._live_export_future = self._live_export_executor.submit(
            export_wide_csv,
            self._experiment_directory,
            bin_seconds=self._export_bin_seconds,
            final=False,
        )
        self._last_live_export_at = now

    def _wait_for_live_export(self) -> None:
        """Surface any background CSV failure before finalising a recording."""
        if self._live_export_future is not None:
            self._live_export_future.result()

    def _flush_files(self) -> None:
        for file in (
            self._measurement_file, self._event_file, self._annotation_file,
        ):
            if file is None:
                continue
            file.flush()
            os.fsync(file.fileno())

    @staticmethod
    def _make_directory_name(
        metadata: ExperimentMetadata,
    ) -> str:
        # The experiment ID already carries the date and time (see
        # experiment_naming), so the folder is named after it alone.
        safe_experiment_id = re.sub(
            r"[^A-Za-z0-9._-]+",
            "_",
            metadata.experiment_id,
        ).strip("._")

        if not safe_experiment_id:
            safe_experiment_id = "experiment"

        return safe_experiment_id

    @staticmethod
    def _write_json_lines(
        file: TextIO,
        data_items: Iterable[dict[str, object]],
    ) -> None:
        for data in data_items:
            line = json.dumps(
                data,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            file.write(f"{line}\n")
        file.flush()
        os.fsync(file.fileno())

    @staticmethod
    def _write_json_atomically(
        path: Path,
        data: dict[str, object],
    ) -> None:
        temporary_path = path.with_suffix(
            f"{path.suffix}.tmp"
        )

        with temporary_path.open(
            "w",
            encoding="utf-8",
        ) as file:
            json.dump(
                data,
                file,
                ensure_ascii=False,
                indent=2,
            )
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())

        replace_atomically(temporary_path, path)

    @staticmethod
    def _validate_export_bin_seconds(value: float) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError("Export bin size must be a number")
        number = float(value)
        if number <= 0:
            raise ValueError("Export bin size must be greater than zero")
        return number

    @staticmethod
    def _validate_live_export_interval_seconds(value: float) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError("Live export interval must be a number")
        number = float(value)
        if number < 0:
            raise ValueError("Live export interval cannot be negative")
        return number

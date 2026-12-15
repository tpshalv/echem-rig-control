"""Read earlier recordings for use as editable run metadata templates."""

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from rig_control.data.run_conditions import (
    GENERAL_METADATA_KEY, METADATA_KEY, PRECONDITION_METADATA_KEY,
)


@dataclass(frozen=True)
class RunTemplate:
    path: Path
    run_id: str
    started_at: str
    electrolyser_id: str
    description: str
    notes: str
    general: dict
    preconditions: dict
    conditions: dict

    @property
    def label(self) -> str:
        build = self.electrolyser_id or "No electrolyser"
        return f"{self.run_id}  ·  {build}"


def _metadata_block(extra: dict, key: str) -> dict:
    value = extra.get(key, {})
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def load_run_template(metadata_path: str | Path) -> RunTemplate | None:
    path = Path(metadata_path)
    try:
        metadata = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(metadata, dict) or not metadata.get("experiment_id"):
        return None
    extra = metadata.get("extra")
    if not isinstance(extra, dict):
        extra = {}
    general = _metadata_block(extra, GENERAL_METADATA_KEY)
    if not general.get("project") and general.get("experiment_series"):
        general = {**general, "project": general["experiment_series"]}
    return RunTemplate(
        path=path, run_id=str(metadata["experiment_id"]),
        started_at=str(metadata.get("started_at") or ""),
        electrolyser_id=str(metadata.get("electrolyser_id") or ""),
        description=str(extra.get("description") or ""),
        notes=str(metadata.get("notes") or ""), general=general,
        preconditions=_metadata_block(extra, PRECONDITION_METADATA_KEY),
        conditions=_metadata_block(extra, METADATA_KEY),
    )


def list_run_templates(output_directory: str | Path, *, limit: int = 30) -> list[RunTemplate]:
    """Newest readable runs under the configured output folder, across builds."""
    root = Path(output_directory)
    found = []
    for path in root.glob("*/*/metadata.json"):
        template = load_run_template(path)
        if template is not None:
            found.append(template)

    def timestamp(item: RunTemplate) -> float:
        try:
            return datetime.fromisoformat(item.started_at).timestamp()
        except ValueError:
            try:
                return item.path.stat().st_mtime
            except OSError:
                return 0.0

    found.sort(key=lambda item: (timestamp(item), item.run_id), reverse=True)
    return found[:limit]

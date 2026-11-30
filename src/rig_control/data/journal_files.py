"""The measurement journal, plain while recording and gzip-compressed once done.

A run writes ``measurements.journal.jsonl`` line by line. When it stops, the
journal is compressed to ``measurements.journal.jsonl.gz`` (typically 20-30
times smaller), read back and compared, and only then is the plain copy
removed. The compressed file holds exactly the same bytes, so anything that
reads it through :func:`open_measurement_journal` sees no difference.
"""

from __future__ import annotations

import gzip
import hashlib
import os
from pathlib import Path

from rig_control.atomic_replace import replace_atomically

MEASUREMENTS = "measurements.journal.jsonl"
COMPRESSED_MEASUREMENTS = MEASUREMENTS + ".gz"
EXPORT_CACHE = "export-cache.sqlite3"
_CHUNK = 1 << 20


def measurement_journal(directory: str | Path) -> Path:
    """The run's journal: the plain file while it exists, else the compressed one."""

    directory = Path(directory)
    plain = directory / MEASUREMENTS
    compressed = directory / COMPRESSED_MEASUREMENTS
    if not plain.exists() and compressed.exists():
        return compressed
    return plain


def has_measurement_journal(directory: str | Path) -> bool:
    return measurement_journal(directory).is_file()


def is_compressed(path: Path) -> bool:
    return path.suffix == ".gz"


def open_measurement_journal(directory: str | Path):
    """Open the journal for reading bytes, decompressing if needed."""

    path = measurement_journal(directory)
    return gzip.open(path, "rb") if is_compressed(path) else path.open("rb")


def _digest(stream) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(_CHUNK):
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


def compress_measurement_journal(directory: str | Path) -> Path | None:
    """Compress a finished run's journal; returns the .gz path, or None if none.

    The plain journal is removed only after the compressed copy has been
    written, synced to disk and read back to the same SHA-256 and length.
    """

    directory = Path(directory)
    plain = directory / MEASUREMENTS
    compressed = directory / COMPRESSED_MEASUREMENTS
    if not plain.is_file():
        return compressed if compressed.is_file() else None
    temporary = compressed.with_name(compressed.name + ".tmp")
    try:
        digest = hashlib.sha256()
        size = 0
        with plain.open("rb") as source, temporary.open("wb") as raw:
            with gzip.GzipFile(filename=MEASUREMENTS, mode="wb", fileobj=raw,
                               compresslevel=6) as target:
                while chunk := source.read(_CHUNK):
                    digest.update(chunk)
                    size += len(chunk)
                    target.write(chunk)
            raw.flush()
            os.fsync(raw.fileno())
        with gzip.open(temporary, "rb") as check:
            if _digest(check) != (digest.hexdigest(), size):
                raise OSError(f"Compressed copy of {plain} did not read back the same")
        replace_atomically(temporary, compressed)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    plain.unlink()
    return compressed


def remove_export_cache(directory: str | Path) -> None:
    """Drop the CSV working cache; exports rebuild it from the journal if needed."""

    directory = Path(directory)
    for suffix in ("", "-wal", "-shm", "-journal"):
        (directory / (EXPORT_CACHE + suffix)).unlink(missing_ok=True)


def read_measurement_journal_text(directory: str | Path) -> str:
    """The whole journal as text, compressed or not; for small runs and tests."""

    with open_measurement_journal(directory) as stream:
        return stream.read().decode("utf-8")

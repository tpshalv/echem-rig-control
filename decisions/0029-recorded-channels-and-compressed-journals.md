# 0029 — Choosing recorded channels, and compressing finished journals

Status: Accepted and implemented.
Written by: Claude, from discussion with the project maintainer, who chose
per-channel recording, a 1 s power-supply default and end-of-run compression.

## Context

A 14-hour run (23 Nov 2026) left a 1.1 GB folder: an 860 MB measurement
journal, a 255 MB CSV working cache, and 30 MB of CSV and Excel.

- The power supply was polled every 0.1 s, the default offered when a supply
  was added, so it wrote about 55% of all journal lines.
- 69% of readings repeated the channel's previous value. Setpoints, limits
  and on/off states were written at every poll although they change only
  when commanded.
- The journal compresses about 26 times, and the export cache is only a
  working table that any export can rebuild from the journal.

## Decision

- **Each channel is recorded Always, On change or Off**, chosen in
  Operation › Recorded channels… and kept per rig profile
  (`settings/recording-channels-<profile hash>.json`).
  - Setpoints, limits and on/off states default to On change; everything
    else to Always. Only choices differing from the default are stored.
  - On change keeps a reading when its value, unit or quality changes, plus a
    reminder every 60 s. The last unchanged reading before a change is
    written too, so the raw journal plots as a step, not a slope.
  - Off channels are still shown on screens and graphs; only recording skips
    them.
  - A run fixes its policy when it starts and stores it in
    `metadata.json` (`extra.recording_channels`).
- **Exports carry On change channels forward** between readings, for up to
  two reminder intervals; a longer gap means the device stopped reporting
  and the cells are left blank as before. Runs without a stored policy are
  exported exactly as before.
- **Power supplies default to one reading a second** when added. Existing
  profiles keep their interval until changed in Device Setup.
- **When a run stops**, after its CSV and Excel are written:
  - the journal is compressed to `measurements.journal.jsonl.gz`, read back
    and compared by SHA-256 and length, and only then is the plain journal
    removed;
  - `export-cache.sqlite3` is removed;
  - `recording-state.json` records the export interval, which the cache used
    to hold, and any tidy-up error. A failed tidy-up leaves the plain journal
    and still completes the run.
- **Readers accept either journal** through `data/journal_files.py`. Later
  exports of a finished run read the compressed journal and remove the cache
  they rebuild. The echem-viewer hashes the decompressed content, so a run
  keeps its identity, and saved analyses stay attached, once compressed.

## Consequences

- A run recorded with defaults and a 1 s supply interval writes roughly
  22 MB of journal an hour, compressed to about 1 MB at the end.
- The live journal stays plain text, so a crash mid-run loses nothing and
  needs no decompression to recover.
- Scripts outside these two projects that open the journal directly need
  `gzip.open` for finished runs; `pandas.read_json(path, lines=True)`
  handles `.gz` by itself.

# 0031 — Agilent 990 Micro GC, read only over Modbus TCP

Status: Accepted and implemented. Acceptance on the real GC is still open.
Written by: Claude, from the maintainer's implementation brief and the GC's
exported register maps (v1 in use, v2 prepared). The maintainer asked for every
user-editable GC setting, including the transit delay, on its own Settings page.

## Context

- The Micro GC is started, stopped and sequenced in PROstation. The rig needs
  its results next to the electrochemistry, for later Faradaic-efficiency
  and carbon-balance calculations.
- PROstation exposes a configurable Modbus TCP map (input registers only).
- Two properties were verified on the GC before any code was written:
  - Floats are CDAB and Int32 values are ABCD, though PROstation labels both
    "Normal".
  - The GC converts each parameter to the register type the map chooses.
- The GC updates its registers in stages: the run number first, the results
  about 1 s later.
- One analysis cycle takes about 75 s, so the GC can be off or mid-run for
  long stretches.

## Decision

- **Strictly read only.** The transport has one operation, read input
  registers (FC4). The mock server refuses and counts anything else, and the
  tests assert the count is zero.
- **The map is read from PROstation's `.wmod` export, never hard-coded.**
  - Values are decoded by the map's register type.
  - The whole map is read in one request every 2 s.
  - Every record stores the map's name and hash.
- **Change-triggered saving with confirmation.**
  - Any change in a result field saves a pending record. It is confirmed
    after 3 unchanged polls, or marked transient if replaced first. This
    absorbs the staged update and leaves exactly one confirmed record per
    run.
  - The first poll after starting is a `present_at_startup` baseline.
- **Clock alignment from the running time.** Poll time minus running time
  (161) gives the injection moment on the PC clock. The median offset
  converts the GC's injection time. The transit delay gives
  `sample_time_pc`, the time to align with the cell.
- **The GC's own streams.**
  - Runs, health and events are append-only JSONL, plus a runs CSV and
    immutable metadata sidecars.
  - They go to a continuous per-GC archive, and also into `gc/` of the
    active recording.
  - Only the live channels, and one row of amounts per confirmed run, enter
    the shared measurement journal.
- **The driver reconnects itself.** It retries with backoff (up to 60 s)
  for as long as it takes, rather than using polling's passive reconnect,
  which gives up after a few attempts. Reading the GC changes nothing, so
  retrying forever is safe.
- **Settings live in two places.**
  - Where the GC is (address, map file, poll interval) is in the rig
    profile, set through Device Setup.
  - What the results mean is in a per-GC TOML file, edited on Settings >
    Instruments > Gas chromatograph and applied without reconnecting. That
    covers peak labels, units, RT windows, code names, run and stale times,
    and the transit delay. It follows the method, not the wiring.

## Alternatives considered

- **Timestamping each run's amounts at the injection time in the shared
  journal.** Rejected: readings 75 s in the past would force a full CSV
  rebuild on every run of a multi-day recording. The GC files carry the
  injection and sample times instead.
- **Saving GC runs only while recording.** Rejected: the GC runs
  unattended, and a run missed because nobody pressed Record cannot be
  recovered from the app. The archive costs a few kB per run.
- **Using the v2 "results available" flag to detect new results.** Not
  needed, and the GC still runs v1. Change detection works with either map.

## Gaps

- Not yet verified on the GC:
  - Matching PROstation's report.
  - Confirmation within ~10 s of a run ending.
  - The H2 RT warning firing for the current channel 1 mislabel.
  - Surviving an unplugged cable.
- Calibration status codes other than 1, and calibration level 9, are
  unexplained. They are recorded raw.
- Only the H2 retention window (46-52 s) is known. The other windows and all
  amount units must be entered from PROstation's method.
- The GC's clock is assumed to be in the PC's time zone. A different zone
  shows up as a large but harmless offset once a run has been watched; until
  then the offset is assumed to be zero.
- Records are not yet linked to `.D` folders.

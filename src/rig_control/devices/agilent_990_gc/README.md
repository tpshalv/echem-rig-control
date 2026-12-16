# Agilent 990 Micro GC (Modbus TCP, read only)

The app reads the GC's results and status. It never writes to the GC: start,
stop and sequences stay in PROstation. The transport has no write method, and
the tests check that the mock GC receives nothing but reads.

## Setup

1. **Network.** The GC is on a private link through a USB-Ethernet adapter.
   The GC is at `192.168.100.100`, Modbus TCP port 502. Give the adapter a
   static address on the same subnet, for example `192.168.100.10/24`, with
   no gateway.
2. **Register map.** In PROstation, export the Modbus map as a `.wmod` file
   and keep it somewhere permanent. The GC runs **map v1** (67 rows, registers
   0-117); v2 adds register 118, "results available". Every record stores the
   map's name and SHA-256 hash.
3. **Install.** `pip install -e .[hardware]` installs `pymodbus==3.16.3`
   (pinned: 3.10 and later call the unit `device_id=`, older releases
   `slave=`).
4. **Add the GC.** In Device Setup, choose Gas chromatograph > Agilent 990
   Micro GC. Give it the address and the `.wmod` file. The check reads the
   whole map once and shows the decoded values.
5. **Name the peaks.** In Settings > Instruments > Gas chromatograph, set
   each peak slot's label, amount unit and expected retention-time window.
   Set the sample-line transit delay, method run time and stale-warning time
   there too. These settings are stored in
   `<data home>/settings/gc/<device id>.toml`.

Device Setup writes this rig-profile entry, which can also be written by
hand:

```toml
[[connections]]
connection_id = "gc_modbus_micro_gc"
connection_type = "modbus_tcp"

[connections.parameters]
host = "192.168.100.100"
port = 502
unit_id = 1
timeout_seconds = 3.0

[[devices]]
device_id = "micro_gc"
friendly_name = "Agilent 990 Micro GC"
capability = "gas_chromatograph"
driver = "agilent_990_gc"
connection_id = "gc_modbus_micro_gc"
poll_interval_seconds = 2.0
system = "Analysis"

[devices.settings]
wmod_path = 'C:\GC\GC_Modbus_v1.wmod'
# Optional: settings_path (GC settings file), archive_directory (continuous archive).
```

To check from a terminal (read only, no files written):

    python -m rig_control.diagnostics.agilent_990_gc --wmod GC_Modbus_v1.wmod

Compare the printed values with PROstation's report for the same run.

## Quirks

- **Word order.** Floats are **CDAB** (low word first). Int32 values are
  **ABCD**. Int16 values are signed. PROstation labels both orders "Normal",
  but they differ.
- **Decode by the map's register type.** The GC converts each parameter to
  the type chosen in the map, so decoding never assumes a parameter's own
  type.
- **Addresses** are 0-based, with no shift. The GC ignores the unit ID over
  TCP; the app sends 1.
- **One request per poll.** The whole map (118 registers, within the 125
  limit) is read in one function-code-4 request every 2 s. A single worker
  uses the persistent connection.
- **Units are stored as read.** Column pressure is in **Pa**, not kPa;
  ambient pressure is in kPa. Only the GC window converts for display.
- **Undetected peaks** read 0 for amount, RT, area and height. They are
  stored as `null` with `detected: false`, never as an amount of 0.
- **v1 `.wmod` files have no `fn` name field**, so the file name stands in
  for the map name.

## How runs are recorded

- Each poll is split into result fields and live fields. Result fields are
  the run number, injection time, sample type, peak values, sum, unknown
  peaks, and calibration status and level. Live fields are state, sequence,
  running time, temperatures, pressures, errors and alarms.
- Any change in a result field saves a **pending** record. The PC timestamp,
  decoded values and the raw block (`raw_registers_hex`) are all saved.
- The record becomes **confirmed** after 3 more polls (~6 s) without a
  change. If it is replaced before then, it becomes **transient**: it is
  kept, but ignored by default.
  - The GC posts the run number about 1 s before the results, so a run
    normally leaves one transient record and one confirmed record.
  - Poll interval × confirmation polls must stay well above that 1 s gap.
    The driver warns below 3 s.
- The first poll after starting is saved as **present_at_startup**: a
  baseline, not a new run.
- Run-number checks on each confirmed record:
  - +1 is normal.
  - A larger step logs "runs missed".
  - A decrease logs "counter reset".
- **Timestamps.**
  - Results describe the gas at **injection**.
  - The GC's clock is not in the map, so the app measures its offset. During
    a run, poll time minus running time (161) gives the injection moment on
    the PC clock. The median of the last 10 offsets converts
    `injection_time_gc` to `injection_time_pc`.
  - `sample_time_pc` = `injection_time_pc` − transit delay. It is the time
    to align with the cell's current, for example for Faradaic efficiency.
- **Events** go to the technical log, the run's event journal and
  `gc-events`:
  - RT outside its window ("Ch1 peak 1 'H2' at 87.2 s, expected 46-52 s:
    peak table/method changed?"; labels are never changed automatically).
  - Error flag, overall alarm, calibration alarm, error number, and fault
    states 5, 6 and 7.
  - Calibration runs and calibration status/level changes.
  - Link lost or restored, map or settings changed.
  - No new run for 150 s in automation.

## Files

Both destinations get the same lines. JSONL files are append-only; the
newest line per `record_id` is the record's state.
`store.read_latest_records()` reads them, skipping transient records.

| Where | Runs | Health, events |
| --- | --- | --- |
| Continuous archive, `<output folder>/GC/<device id>/` | `gc-runs_YYYY-MM.jsonl` and `.csv` | `gc-health_YYYY-MM.jsonl`, `gc-events_YYYY-MM.jsonl` |
| While recording, `<run folder>/gc/` | `gc-runs.jsonl` and `.csv` | `gc-health.jsonl`, `gc-events.jsonl` |

- `gc-metadata/<map hash>_<settings version>.json` holds the map rows,
  settings, units, code names and decoding rules each record used.
- The shared measurement journal also gets the live channels every poll.
  Each run's `<label>_amount` and `<label>_detected` channels are written
  once, at confirmation, timestamped then. Use the GC run files for
  injection-time alignment.

## Resilience

- A failed read closes the link. Later polls reconnect, with the delay
  doubling from 2 s to 60 s, for as long as it takes. The status shows
  connected, stale (no read for 3 poll intervals) or disconnected.
- A GC that is off when the app starts is picked up when it comes on.
- After a GC reboot the run counter resets, which is logged as an event.
  A lost link never stops the app.

## Testing without the GC

    python -m rig_control.devices.agilent_990_gc.mock_server --wmod GC_Modbus_v1.wmod --port 5020

This serves a GC repeating a 60 s run every 75 s. Point the GC connection at
`127.0.0.1:5020`. A profile role with `backend = "simulated"` uses the same
simulator without a network.

## Not yet

- Linking records to PROstation `.D` folders by run number and injection
  time.
- Derived quantities (Faradaic efficiency, carbon balance) built on the
  confirmed records.
- On the real GC, the acceptance checks are still open: compare a run with
  PROstation's report, confirm a record within ~10 s of a run ending, see the
  H2 RT warning fire, and unplug and replug the cable.
- Calibration status codes other than 1 (OK), and calibration level 9, are
  unexplained. They are recorded raw and shown as "code N".

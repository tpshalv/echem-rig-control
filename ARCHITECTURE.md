# Echem Rig Control Architecture

This document explains the main structure of the rig-control software and where future functionality should be added.

For *why* a given piece of it is shaped the way it is — including
alternatives that were considered and rejected — see `decisions/`, a
retrospective log kept separate from this document so reasoning that gets
superseded stays readable rather than being overwritten.

## Main objective

The program controls and monitors an electrochemistry rig while keeping the user interface, hardware drivers, safety logic, experiment data, and recipes separate.

This allows the rig hardware and user interface to change without requiring the entire program to be rewritten.

## Overall flow

The normal control path is:

    User interface
        -> Control commands
        -> Rig control service
        -> Generic device interfaces
        -> Instrument-specific drivers
        -> Communication transports
        -> Physical hardware

Measurements travel in the opposite direction:

    Physical hardware
        -> Instrument driver
        -> Measurement model
        -> Control and data systems
        -> Live user interface and experiment files

## Where user data lives

Real rig profiles, application settings, technical logs, and recorded
experiment data are per-machine, user-editable state - not source code -
and are kept out of the checkout so re-cloning or updating the repository
never touches them. `app_paths.py` resolves one data-home folder per
machine:

    ECHEM_RIG_CONTROL_HOME env var, if set
        -> that folder exactly (e.g. a portable/USB deployment)
    otherwise %LOCALAPPDATA%\EchemRigControl (Windows)
    otherwise ~/.echem-rig-control (fallback)

with settings/, profiles/ and logs/ subfolders, plus
`app-selection.toml` at the top (which settings file and rig profile are
currently active - see "User interface" below). The default log path
points here too, so a freshly created settings file writes to the data
home without needing to be told to.

Recordings are the exception: they default to `Documents\Rig Data`,
where they are easy to find in File Explorer (or `experiments/` inside
the data home when ECHEM_RIG_CONTROL_HOME is set). A blank output folder
means that default, and a folder name that is not a full path is placed
inside it (`resolve_output_directory`), so where a run is saved never
depends on which folder the app was started from.

The example/simulation profiles shipped in this repository
(`rig-profile.simulation.toml`, `rig-profile.example.toml`) are checked
into git and stay in the repository, since tests and quick demos
reference them directly - they are fixtures, not a real rig's
configuration. A real rig profile, once created through Device Setup,
belongs under the data home's `profiles/` folder instead.

**Moving an existing installation**: if a machine already has
`app-selection.toml`, a rig profile, or a settings file sitting at the
repository root from before this change, move them into the new data
home manually (there is no automatic migration) - update any relative
paths inside `app-selection.toml` to point at the new locations, and
edit `default_output_directory`/`technical_log_path` inside the moved
settings file if they should point at the new `experiments/`/`logs/`
folders too.

## Rig profile

`rig-profile.toml` describes the hardware arrangement expected for a particular rig.

It contains:

- Stable device IDs used by software and recipes.
- Friendly names shown to operators.
- Device capabilities.
- Real or simulated backends.
- Required, optional, and disabled devices.
- Expected manufacturer, model, and serial number.
- Physical connections.
- Device addresses or ESP32 channels.
- Software safety limits and other settings.

The profile does not contain Python code. Adding another configured MFC should eventually require editing the profile through the Rig Setup screen rather than editing the program.

Several devices can share one physical connection. For example:

    Alicat serial connection
        - Nitrogen MFC at address A
        - Wet CO2 MFC at address B
        - Dry CO2 MFC at address C

Similarly, several sensors can share an ESP32 connection while using different channels.

## Device factory

The device factory will read the active rig profile and construct the required Python device objects.

For each enabled role it will:

1. Select the requested driver.
2. Find or create the required physical connection.
3. Apply the configured limits and settings.
4. Create either a real or simulated device.
5. Register the device with the `DeviceManager`.

The current `bootstrap.py` is an earlier hard-coded version of this process. It creates a fixed simulated rig. It will be replaced by a profile-driven `device_factory.py`.

## Device manager

The `DeviceManager` is the program's registry of active devices.

It:

- Stores devices by stable ID.
- Prevents duplicate IDs.
- Finds devices for control and diagnostics.
- Connects and disconnects devices.
- Reports device status.
- Adds useful context when a device operation fails.

It does not need to know the details of Keithley, Alicat, or ESP32 protocols.

## Generic device interfaces

Generic interfaces describe what equipment can do.

Examples include:

- `Device`
- `Sensor`
- `MassFlowController`
- `PowerSupply`
- `SafeStateCapable`

The rest of the program uses these capabilities rather than depending directly on a particular hardware model.

For example, manual MFC controls should work with any future driver that correctly implements `MassFlowController`.

## Instrument drivers

Instrument-specific drivers translate generic operations into commands understood by physical hardware.

Examples include:

- Keithley 2260B driver.
- Keithley 2280S-32-6 driver (reuses the 2260B lifecycle and transports).
- Future Alicat MFC driver.
- Future potentiostat driver.
- ESP32-connected sensor implementations.

A driver is responsible for:

- Sending correct hardware commands.
- Parsing responses.
- Validating reported values.
- Reporting communication failures clearly.
- Reading the actual instrument state after connecting.
- Requesting a safe state where supported.

A driver should not contain GUI layout or recipe logic.

The 2280S profile driver identifier is `keithley_2280s`. It accepts the same
`socket_scpi` and `visa_scpi` connection settings as the 2260B; connection
addresses and ports remain in the rig profile. Its immutable hardware ratings
(32 V, 6 A, 192 W) are separate from profile `PowerSupplyLimits` and run limits.
Both hardware and rig limits are enforced on connection, setpoint changes and
output enable, including the worst-case power `voltage_setpoint * current_limit`.
Like the 2260B, cached state assumes exclusive software control of the supply.

The [2280 reference manual, 077085503](https://download.tek.com/manual/077085503_2280_Ref_Mar_20191.pdf)
confirms the shared source commands. On connection the 2280S selects
`SENS:FUNC "CONC"`, `FORM:ELEM "READ,SOUR,MODE"`, immediate arm/trigger sources, and
`INIT:CONT ON`. Each powered poll uses one `FETC?` for both channels, parsing current,
voltage and actual regulation mode (CC/CV/OFF; manual pp. 7-13 to 7-15), without
switching measurement functions or retriggering. Each poll first observes
`OUTP:STAT?` (p. 7-59), including independent instrument output-off events.
Manual p. 3-13 distinguishes concurrent measured values from the opposite
channel's setting in single-function mode;
[Application Note 3281, p. 4](https://download.tek.com/document/2280S%20Low%20Current%20AppNote.pdf)
identifies `READ,SOUR` as current and voltage measurement data. Missing,
extra, or non-finite fields fail the poll after read retries; there is no
fallback to separate `MEAS` queries. Fetch may repeat a reading if acquisition
has not advanced. The two-value format was verified on hardware; the added MODE
element is covered by simulated transport tests and awaits hardware verification.
Power-supply polling records `voltage_setpoint`, `current_limit`, and
`output_enabled` alongside readings; 2280S additionally records `regulation_mode`.
Setpoints are cached settings read on connect (source queries, p. 7-77) and updated
after successful app writes, assuming exclusive control. Actual regulation mode
is distinct from the manual UI's requested operating mode. Output-off polls retain
settings and state, skip FETCH, and leave V/I absent rather than fabricating zero.
Live V/I rows become stale, and setpoint histories are available in the dashboard's
Electrical selector as dashed overlays on solid measured traces.
Raw journals preserve numeric state codes with explicit code-to-label units;
CSV/Excel render ON/OFF and CC/CV/OFF as text. Exports use the latest setpoint or
state per bin while averaging measured readings. Older runs cannot recover these
channels if they were never recorded.
Settings > Power supply contains the existing safety/default controls and
`keithley_2280s_nplc` (default 0.5; validated range 0.002-12 PLC, supported
at both 50 and 60 Hz). Apply rebuilds the session and Save persists the value
in the application settings file. Each 2280S receives `SENS:CONC:NPLC` once
on connection; polling never changes it. This adjusts integration time only,
leaving Auto Zero, filtering, polling intervals and screen refresh separate.
Direct driver construction without an NPLC option preserves the instrument's
integration setting. Other supply models do not receive this command.
The driver uses `OUTP:STAT` and disables output delays for prompt shutdown.
Measurements require output enabled; the
driver reports an error when it is off. The manual permits 6.1 A programming,
but this driver deliberately enforces the rated 6 A. No `MEAS:POW:DC?` command
is exposed because the manual does not list a power measurement function.

For a 2280S connection, `socket_scpi` is the self-contained Ethernet path.
The raw socket port is normally 5025 on firmware 1.06 and later and 5050 on
older firmware. The device-setup UI defaults the 2280S to 5050 and tells the
user to retry 5025 if identification is refused. A `visa_scpi` profile can use the pure-Python `@py` backend
for existing serial/VISA installations, or explicitly select
`visa_backend = "@ni"` for a USBTMC connection. The latter requires a
separate NI-VISA installation on that computer; NI-VISA is not a general
application dependency and is not needed by Ethernet or by profiles that
continue to use `@py`.

## ESP32 subsystem

The ESP32 is a remote controller rather than one individual sensor.

It can provide access to several connected sensors and outputs. Its subsystem contains:

- Structured message protocol.
- PC-side client.
- Connection session.
- Watchdog behavior.
- Safe-state handling.
- A simulated ESP32 for tests.

Individual ESP32 channels can still appear as separate logical devices in the rig profile and user interface.

## Transports

Transports move messages between the computer and hardware.

Examples include:

- Serial text.
- TCP socket SCPI.
- Duplex text communication.
- Simulated transports.
- Loopback transports used in tests.

Transports do not decide what a voltage, flow rate, or temperature means. They only move commands and responses.

Keeping transports separate allows a driver to use a different connection method without changing the UI or control service.

## Control layer

Control commands describe requested actions such as:

- Set MFC flow.
- Set power-supply voltage.
- Set power-supply current limit.
- Enable or disable power output.
- Enter a safe state.

The `RigControlService` validates whether control is currently permitted and then executes commands on the correct device.

This keeps safety and mode checks out of button handlers.

Future recipes should use the same control service as manual control. This prevents recipes and the UI from implementing different safety rules.

## Safety behavior

Safety is layered.

The PC software provides:

- Configured operating limits.
- Control-mode restrictions.
- Global safe-state requests.
- Device and communication error reporting.
- Recipe pause or stop behavior.

The ESP32 provides:

- Heartbeat monitoring.
- Local watchdog behavior.
- Locally controlled output safe states.

Physical hardware should provide the final independent protection wherever possible. PC software must not be treated as the only protection against hazardous electrical, pressure, flow, or temperature conditions.

## User interface

The UI displays device state and sends requests through the control layer.

It should not communicate directly with serial ports, Ethernet sockets, or instrument protocols.

The Home window is the single application entry point. It selects a rig profile
and a named application-settings file, then opens one feature screen at a time:

- Device Setup.
- Diagnostics.
- Operation, containing monitoring, recording, trends, and manual controls.

One `ApplicationSession` owns the device manager, control service, polling
service, experiment recorder, and technical logger. Diagnostics and Operation
therefore see the same device objects and connection state. Device Setup is the
exception: it temporarily closes that session while editing the profile, then
Home rebuilds the session from the saved profile.

Application-wide preferences are defined by a central settings registry and
stored in swappable TOML files. Rig profiles continue to describe the hardware;
application settings describe software behavior such as the screen publishing
interval and technical-log location.

The Settings window separates **Application** preferences from **Instruments**.
Detailed controller parameters, snapshots, and autotuning live in dedicated
`ui/instrument_settings/` panels backed by UI-independent services in
`instrument_settings/`. The RE72 is the first editor; pump and humidity
calibrations share another (see Calibrated channels). Future potentiostats and
GCs can add their own editors and configuration services through the explicit
catalogs in those packages; their parameters do not belong in Home or in the
application-settings registry. Hardware writes require idle control and no
active feature screen or experiment recording.

Device Setup's main window handles its device table and check history. Its
`dialogs/` package owns profile and instrument dialogs. Its view model coordinates
`profile_editor.py` (saved edits), `profile_builders.py` (candidate configurations),
and `discovery.py` (read-only checks). Dialogs share an explicit context rather
than inheriting the whole window.

Operation's inline controls are the manual-control UI. The old standalone panels
and their duplicate measurement reads have been removed. `ui/manual_control/`
retains the command handling and power-supply safety rules used by Operation;
measurements come from the shared polling service.

The installed command `echem-rig-control` starts Home. Feature windows do not
provide separate application entry points.

## Diagnostics

Diagnostics perform limited, clearly described checks.

Examples include:

- Connect to an instrument.
- Request its identity.
- Compare reported and expected hardware.
- Display connection status.
- Copy detailed technical error information.

Read-only diagnostics must not enable outputs or change operating setpoints.

The future Rig Setup screen will use these diagnostic capabilities to verify the configured hardware.

Physical device configuration and experiment selection are separate. The
local device library is the single source of truth for connection details,
driver choice, hardware labels, and safety limits. Experiment profiles contain
only device IDs plus experiment-specific purpose, required, and enabled
settings. Resolving the two produces the existing `RigProfile` consumed by the
device factory, control services, diagnostics, and user interfaces. This avoids
copying COM ports, network addresses, or safety limits into every experiment.

## Data layer

The data layer is independent of the UI and hardware drivers.

It contains:

- Experiment metadata.
- Measurement records.
- Event records.
- Operator notes and the end-of-run review (`data/annotations.py`).
- Writer interfaces.
- Directory-based experiment writing.
- Recovery from partially written journal files.
- In-memory writers used by tests.

Each session recording freezes the active rig profile, application settings,
software version, and cached device identities/setpoints into `configuration.json`.
The same snapshot is retained in metadata for existing export paths. It includes
explicit real/simulated backends and is labelled as cached state: starting a run
does not query every instrument's configuration registers. Commands routed through
the control service produce structured events with parameters, source, and
success/blocked/failure outcomes in both the technical log and the active run's
event journal. A logging failure after a successful command is reported separately
so it does not suggest that the hardware action needs to be repeated.

Measurements can be recorded consistently regardless of which driver produced them.

Planned export formats include:

- Parquet as the complete structured dataset.
- Wide CSV as a convenient human-facing export.
- Metadata and event information alongside measurements.

## Units and conversions

Numbers must not move through the system without a clear physical meaning.
Each measured or controlled quantity will therefore have a documented
canonical unit used by control logic and saved experiment data.

The system distinguishes three representations:

1. The canonical unit used internally and in saved data.
2. The unit used by a particular instrument or protocol.
3. A convenient display or input unit selected for the user interface.

For example, a recipe duration may be entered as `2 h` in the UI. The UI
converts it to the canonical duration value of `7200 s` before sending it to
the control or recipe layer. Saved data uses `7200` with the unit `s`, rather
than depending on the UI choice.

Initial canonical units are:

| Quantity | Canonical unit | Possible display units |
| --- | --- | --- |
| Duration | second (`s`) | s, min, h, day |
| Timestamp | UTC ISO 8601 timestamp | local date and time |
| Voltage | volt (`V`) | V, mV |
| Current | ampere (`A`) | A, mA |
| Power | watt (`W`) | W, kW |
| Temperature | to be selected before temperature control is added | degC, K |
| Gas flow | rig standard, currently `sccm` | supported flow units |

Canonical does not always mean an SI base unit. A well-defined laboratory
unit such as `sccm` can be more useful than an awkward SI representation.
Consistency and unambiguous metadata are more important than converting every
quantity to an SI base unit.

Conversions belong at system boundaries:

- A driver converts instrument values to canonical units before creating
  shared measurement models.
- A driver converts canonical control values to instrument units before
  sending commands when necessary.
- The UI converts user input to canonical units and converts canonical values
  to the selected display unit.
- Data writers save canonical values and explicit unit identifiers. They do
  not depend on UI display preferences.

Unit identifiers must use one standardized spelling. Values labelled `V`,
`volts`, and `mV` must not be mixed without conversion. The current
`Measurement` model stores a value and a free-text unit; future unit support
will validate these identifiers and conversions centrally rather than
spreading conversion formulas across drivers, recipes, and UI code.

Standard-volume gas-flow units require extra care because the meaning of
"standard" depends on reference temperature and pressure. Those reference
conditions must be defined in the rig configuration or measurement metadata
before conversions between standard-volume flow units are supported.

### Calibrated channels

Some instrument values need converting with a user-measured linear
calibration (decisions/0023): pump rpm to mL/min, and EZO-HUM reported RH to
an estimate of the true RH in a CO2 ambient. The fit and history are shared
(`devices/linear_calibration.py`, `instrument_settings/calibration.py`), and
each kind has a Settings panel built from `ui/instrument_settings/calibration_panel.py`.
`calibrated_channels.py` is handed to the polling service and adds the
calibrated value next to the raw one on every read (`flow_setpoint`,
`humidity_co2_corrected`). Drivers stay calibration-free. The raw value is
always recorded, and the active calibrations (name, notes, fit) are recorded
in the run metadata as `calibrations_json` and summarised on the Excel
overview.

### Gas chromatograph

The Agilent 990 Micro GC is read only over Modbus TCP (decisions/0031;
`devices/agilent_990_gc/README.md`). Its driver decodes the register map
from PROstation's `.wmod` export. `tracker.py` turns polls into run records:
a change is saved as pending, confirmed after 3 unchanged polls, and replaced
records are kept as transient. The tracker also produces events and health
rows, and aligns injection times to the PC clock.

`store.py` writes the GC's own runs, health and events. They go to a
continuous archive (`<output>/GC/<device id>/`) and to `gc/` in the active
recording. The shared journal gets the live channels, and one row of amounts
per confirmed run.

Each confirmed run also gets FE and a carbon balance (decisions/0032).
`flow/gc_inputs.py` keeps two hours of flow and current readings from the
polling batches. `devices/agilent_990_gc/analysis.py` turns those readings,
taken at the run's sample time, into the results. They are written into the
record, `gc-analysis.csv` and the run's `.gcsummary`, which the echem viewer
opens.

The connection (address, map file, poll interval) is in the rig profile.
What the results mean is edited on Settings > Instruments > Gas
chromatograph (`instrument_settings/gc.py`): peak labels, units, retention
windows, code names, and the transit delay used to align results with the
cell. Operation's GC button shows live status from the driver's cached
snapshot.

## Simulation

Simulation is a supported backend, not a temporary collection of throwaway tests.

Simulated devices implement the same interfaces as real devices. This allows:

- UI development without hardware.
- Recipe testing without activating equipment.
- Reproducible automated tests.
- Fault and disconnection testing.

A real profile must never silently fall back to simulation. Simulated devices must always be clearly identified in the UI and saved experiment metadata.

## Testing

Automated tests verify small pieces of behavior and integrations.

Tests do not run during normal rig operation and therefore do not slow the application down.

Hardware tests will be marked separately so the normal test suite can run without connected instruments.

The expected routine is:

    python -m pytest

All tests should pass before committing a completed change.

## Dependency direction

Higher-level code can depend on lower-level interfaces, but hardware-specific details should not leak upward.

Preferred direction:

    UI -> control -> device interfaces
    Drivers -> device interfaces and transports
    Data -> shared measurement and event models
    Factory -> profile, drivers, and transports

Avoid:

    UI -> raw serial commands
    Recipe -> Keithley-specific SCPI
    Data writer -> Tkinter widgets
    Driver -> manual-control window

## Adding future hardware

Adding another unit of an already supported device type should normally mean:

1. Add it to the rig profile.
2. Assign its connection, address, or channel.
3. Record its expected identity.
4. Give it a stable ID and friendly name.
5. Verify it in Rig Setup.

Adding a new hardware model should normally mean:

1. Add or reuse a generic capability interface.
2. Implement the instrument protocol.
3. Implement its driver.
4. Add a device-factory registration.
5. Add simulated and real tests.
6. Add it to a rig profile.

The UI, data layer, and unrelated drivers should not require significant rewrites.

## Near-term consolidation plan

Before recipes are implemented:

1. Connect and verify real Keithley, Alicat, and ESP32 hardware.
2. Add a polling broadcast/snapshot boundary before allowing multiple live
   feature screens to consume readings simultaneously.
3. Design and implement recipe execution through the existing control service.

## Building a standalone exe

Run `python scripts/build_exe.py` (needs `pip install -e .[hardware,build]`). It is not part of normal app or test runs. Output goes to `dist/echem-rig-control-<version>/`; the version comes from `pyproject.toml`. New dynamically imported packages or data files go in the constants at the top of that script.


## Long-run recording exports

The measurement and event journals retain original readings and timestamps.
The live wide CSV, `<experiment ID>.csv`, uses the configured export interval (one second
by default), averaging measurements within each nearest time bin and taking the
latest setpoint/state value. Missing readings remain blank.

CSV refreshes read only newly appended journal lines. A rebuildable
`export-cache.sqlite3` stores aggregate bins and the journal byte offset on disk,
so memory use does not grow with recording length. Ordinary refreshes append
completed rows, holding the latest two seconds of bins for asynchronous readings.
A newly discovered channel or a late reading in an already exported bin triggers
a streamed CSV rebuild to preserve the header and correct values. A failed write
can be retried without counting readings twice. Keep journals as the authoritative
record; the cache is derived data. The export cache is not a recording-resume feature.

Stopping recording finishes the CSV and creates `<experiment ID>.xlsx`. Both
exports are named after the recording folder, so workbooks from different runs
can be open in Excel at the same time. Operation's
**Export Excel** button also creates a snapshot during recording, without holding
the acquisition lock. When idle, it prompts for an existing experiment folder.
The workbook contains Overview, Data, Events and Notes; original raw readings
remain in the journals rather than a duplicate worksheet. Excel is streamed with bounded
memory, and Data/Events continue on numbered sheets at Excel's row limit. Displayed
timestamps use seconds unless a subsecond export interval is configured. An
on-demand snapshot may include the latest, still-incomplete time bin.

## Operator notes

Notes and QC flags made during a run (typed in Operation, or placed by
double-clicking a live graph: on the dashboard only while its **Add note**
mode is pressed in, which it shares exclusively with **Graph reader**; see
decisions/0022) are stored in `annotations.journal.jsonl` as
append-only create/edit/delete records keyed by note ID; the latest record per
ID is the note's current state. Notes are linked to measurements only by time
and never change a reading. The wide CSV carries them in trailing `notes` and
`qc_flags` columns, placed in the same time bins as readings; because a note can
be placed in the past or corrected, any change to the notes journal rebuilds the
CSV. The optional end-of-run review (overall QC flag and end notes) is appended
to `run-review.journal.jsonl`, newest wins, and leads the Excel Overview sheet.
`metadata.json` is never rewritten. Decision 0019 records why.

# 0030 — DANOPLUS manometer over USB HID, kept awake

Status: Accepted and implemented.
Written by: Claude, from discussion with the project maintainer, who bought
the gauge, chose to keep it awake for runs of days, and ruled out installing
the vendor software on the rig PC.

## Context

- A handheld differential manometer (DANOPLUS, ±50 kPa) was bought to add a
  pressure reading to the rig, with leak checks in mind.
- It shows up as a vendor-defined USB HID device (WCH bridge, 4348:55FF), not
  a COM port, so none of the existing serial transports can reach it.
- There is no protocol document, and the vendor software could not be
  installed on the rig PC.
- Out of the box the gauge switches itself off after 10 minutes. It also
  has a 15,996-record internal logger.

## Decision

- **The protocol was taken from the vendor's installer without running
  it.** The Inno Setup payload was decompressed with Python's `lzma` and the
  .NET `Protocol.dll` read as IL. Every command used was then confirmed on
  the gauge. The driver's README records the byte layout.
- **A new `usb_hid` connection type and `HidReportTransport`.** They carry
  fixed-size, report-ID-less reports through `hidapi`, which joins the
  `hardware` extra. Device protocols own the payload layout, as they do for
  serial.
- **The driver sends only link-on, read-live, read-settings and
  write-settings.** It never deletes memory, sets alarms or sets the clock.
- **`keep_awake`, on by default, writes auto-off "never" and logging off at
  every connect.**
  - Only those two bytes change, and they are read back to confirm.
  - A gauge that was off and has reset its settings is corrected on
    reconnect.
  - The gauge's memory is left alone. The rig's journal is the record.
- **One `pressure` channel, recorded in the unit the gauge reports with
  each reading.** The gauge cannot be switched between units over USB: the
  vendor protocol has no unit command.
  - A new display setting, "Show differential pressures in" (psi by
    default), converts screens and exports, like the existing absolute
    pressure, flow and current units. The raw log keeps what the gauge said.
  - The maintainer chose psi, and the gauge's own display is set to psi to
    match.
  - Readings are BAD while the display holds Max/Min/Avg and UNCERTAIN when
    over range, following the Alicat over-range flags.
- **Recovery uses passive reconnect.** A silent gauge faults the device, and
  polling reconnects it unattended, because reconnecting changes nothing on
  the rig.
- **One gauge per PC unless the connection names a HID path.** Identical
  gauges cannot be told apart, so the transport refuses to guess.

## Consequences

- The gauge runs for days off USB power (it charges from the cable) without
  filling its memory or switching off.
- Any run still records gaps honestly. If someone switches the gauge off,
  readings stop and the device shows FAULTED until it answers again.
- Changing the unit on the gauge's display mid-run is recorded truthfully,
  reading by reading, and exports still show one unit.
- The export metadata gains `differential_pressure`. Older runs, which lack
  it, export differential readings as recorded rather than in psi.
- Other OEM "GT5101" gauges will probably work but are untested.

## Gaps

- The water-column unit convention is assumed (4 °C). Mbar, kPa or Pa on the
  display avoid it.
- The resolution near zero depends on the displayed unit. kPa gives
  0.01 kPa (0.1 mbar); psi gives 0.001 psi (0.07 mbar), measured
  2026-12-03. Mbar and Pa are unmeasured.
- The pressure channel is not yet used by the leak check (0024).

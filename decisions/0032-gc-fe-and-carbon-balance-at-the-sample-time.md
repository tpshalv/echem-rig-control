# 0032 — GC Faradaic efficiency and carbon balance, at the sample time

Status: Accepted and implemented. Checked against the simulator and the echem
viewer's reader, not yet on the real GC.
Written by: Claude, from the maintainer's request:

- FE for H2 and CO from the current and the measured outlet flow (BPR);
- a choice of meter in the GC settings, with the inlet flow as a fallback;
- a carbon balance of CO2 in against CO2, CO and H2 out, with the remainder
  left as unknown and not normalised;
- a `.gcsummary` the viewer can open, under the batch processor's new schema
  name, holding everything relevant;
- single-pass conversion, calculated automatically.

## Context

- The GC confirms a run minutes after its gas left the cell. The flow and
  current that belong to the run are therefore those at the run's sample
  time: injection time minus transit delay (decisions/0031). They are not
  the values at confirmation.
- The excess-flow indicator (decisions/0024) gives a rough FE with no GC.
  With the GC, each gas is measured directly.
- echem-GC-batch already defines the FE arithmetic and a `.gcsummary`
  layout. The echem viewer reads that layout (`galaxie-batch.summary` v1).

## Decision

- **Calculated live, for each confirmed run, and stored with the record.**
  - The session keeps two hours of MFC, outlet-meter, BPR and supply-current
    readings from the polling batches.
  - The driver's analysis hook averages them over a window centred on the
    sample time. The default window is 30 s; the nearest reading within 15 s
    is used if the window is empty.
  - The record keeps the inputs it used (which flow, its kind, the current
    source, the window) next to the results, so a run can be recalculated
    offline.
- **Flow source is a setting.**
  - The default is *auto*: the outlet BPR, else an outlet flow meter. A
    specific meter or *inlet* (the sum of the MFCs) can be chosen instead.
  - The fallback defaults to *inlet*. Its use is recorded, because the
    inlet flow leaves out the volume the products add.
- **Same arithmetic as echem-GC-batch.**
  - Ideal gas at 25 °C and 1 atm (the meters' standard), and z·F·rate/I.
  - Live and batch FE can therefore be compared directly.
- **Electron and carbon counts come from the peak label.** For example, H2
  is 2 and 0, CO 2 and 1, CO2 none and 1. A label outside the table is
  recorded but not counted.
- **The amount unit is required.** Without `%`, `ppm` or `fraction`, no FE
  is given and the status says why: a wrong guess would mislead silently.
- **The carbon balance is not normalised.**
  - Each gas is a % of the CO2 fed by the chosen inlet MFCs.
  - Unaccounted = 100 − accounted carbon. It can be negative, and that is
    kept, because it points at a flow or calibration problem.
  - Undetected gases count as 0 and are listed.
- **Single-pass conversion is product-based.**
  - SPC is the carbon in the reduction products (not CO2) as a % of the CO2
    fed, per product and in total. Missing CO2 peaks do not affect it.
  - CO2 depletion (100 − CO2 out %) is reported beside it. It also counts
    CO2 lost to carbonate or crossover, so the two are not interchangeable.
- **The batch processor's summary layout is reused.**
  - The rig writes `<run>/gc/<run name>.gcsummary` with schema
    `echem-gc-batch.summary` v1, the name the batch processor now writes.
    Every key of the layout is filled the same way.
  - Everything else the rig knows about a run is added as further keys, so
    the viewer need not read the raw records.
  - The viewer will match the file to the run because it is inside the run
    folder.
  - Ordinary detected peaks have an empty status, which the viewer reads as
    good quality.

## Consequences

- FE needs the amount units to be entered in Settings once, from the
  PROstation method.
- No correction is made for how a CO2-calibrated meter responds to the
  outlet mixture, nor for CO2 lost to carbonate. Both are visible as
  carbon unaccounted.
- Until the viewer accepts `echem-gc-batch.summary`, it refuses these files,
  as it refuses the batch processor's new ones. With only that name
  accepted, the viewer's current reader loads them without warnings.

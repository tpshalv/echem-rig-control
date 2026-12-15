# DANOPLUS digital manometer

Handheld differential manometer (±50 kPa / ±200 inH2O, sold on Amazon as a
"DANOPLUS Digital Manometer … Data Logger"). The vendor's PC software is an
OEM program called **GT5101**, so other brands built on the same OEM board
will probably work too, but only the DANOPLUS has been tested.

## Connection

- USB HID, **not a COM port**: a WCH "CH10x" bridge, VID `4348`, PID `55FF`,
  product string `CH10x`. Windows lists it as "HID-compliant
  vendor-defined device". It needs `hidapi` (in the `hardware` extra).
- The bridge is powered by USB even when the gauge is off, so the device
  stays listed while the gauge itself is silent. The gauge charges from the
  same USB cable.
- One gauge per PC unless `path` is set on the connection. Two identical
  gauges cannot be told apart by USB ID.

## Protocol

No published document exists. It was read from the vendor's own `Protocol.dll`
(class `Protocol.Analyse`), unpacked from `setup_Pressure_Manometer.exe`
(Inno Setup 6.1, .NET) without installing or running it. It was then
confirmed on a gauge on 2026-12-03.

- Reports carry no report ID and are 16 bytes each way. A request is a
  3-letter ASCII command, then any argument bytes, then `#` padding.
- `C1W 01` links the PC. The vendor software sends it first, and the gauge
  sends no reply.
- `C4R` reads the live value. The reply `D4W` has these bytes:

  | bytes | meaning |
  |---|---|
  | 3–4 | signed big-endian raw value |
  | 5 | unit code |
  | 6 | decimals (value = raw / 10^decimals) |
  | 7 | over-range flag |
  | 8 | mode |
  | 9 | RTC flag |
  | 10–15 | gauge clock: YY MM DD hh mm ss |

- Unit codes: 0 bar, 1 mbar, 2 kPa, 3 kgf/cm², 4 mmHg, 5 cmH₂O, 6 ozf/in²,
  7 psi, 8 inHg, 9 inH₂O, 10 ftH₂O, 11 hPa, 12 Pa, 13 m/s, 14 fpm.
- Mode codes: 0 pressure, 1 differential, 2 max, 3 min, 4 average.
- `C3R` reads the settings. The reply `D3W` has these bytes:

  | bytes | meaning |
  |---|---|
  | 3–4 | records stored |
  | 5–6 | logging interval |
  | 7 | logging enable |
  | 8 | auto-off minutes (0 = never) |
  | 9 | buzzer |

- `C3W` + the same 7 settings bytes writes them. The gauge acknowledges with `D3R`.
- There is **no command to change the display unit**. The vendor software has
  none, and the settings and alarm blocks hold no unit. Use the gauge's UNIT
  button. The vendor never uses `C2`, `C6` or `C7`; those were not probed.
- Not implemented on purpose:
  - `C5R`: read stored memory.
  - `C8W`: **delete memory**.
  - Alarm, logging-frequency and clock commands.

## Behaviour in the rig

- One channel, `pressure`, recorded in **the unit the gauge reports in the
  same reply**. Each reading carries its own confirmed unit, so changing the
  display mid-run never mislabels data.
- Screens and CSV/Excel convert to Settings › Units › **Show differential
  pressures in** (psi, mbar, kPa, Pa, inH2O or native; **psi by default**).
  Like the other display units, a run fixes its export unit when it starts.
  Runs recorded before this setting existed export as recorded.
- Set the gauge's own display to psi as well. The gauge rounds to its
  display, so recording in the unit you work in avoids a second rounding, and
  the Device Setup check says when the display is not in psi. Water-column
  conversions use the 4 °C convention, which the gauge does not document.
- Reading quality:
  - **BAD** while the display shows Max/Min/Avg, because that is a held
    statistic, not the present pressure.
  - **UNCERTAIN** when over range.
  - Airflow units (m/s, fpm) fail the read.
- `keep_awake` (default on) sets auto power-off to *never* and the gauge's
  internal logger to off on every connect. It changes only those two bytes,
  then reads the settings back to check. A gauge that was off and comes back
  with its auto-off re-enabled is corrected on reconnect.
- If the gauge stops answering, its status becomes FAULTED and the
  passive reconnect in polling links again and resumes on its own.
- The gauge's own clock is ignored; readings use the PC clock.

## Check from the command line

```powershell
python -m rig_control.diagnostics.danoplus_manometer            # applies keep_awake
python -m rig_control.diagnostics.danoplus_manometer --leave-settings
```

Add it to a rig in Device Setup › Add device › Pressure sensor ›
DANOPLUS digital manometer (USB).

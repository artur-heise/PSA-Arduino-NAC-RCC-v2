# PSA-Arduino-NAC/RCC (Python port)

Python/tkinter port of the C# WinForms tool *PSA-Arduino-NAC-RCC* (telecoding,
backup/restore and calibration upload for PSA NAC / RCC head units through an
Arduino + MCP2515 bridge running the `arduino-psa-diag` sketch).
Python port: Artur Heise.

## Run

    pip install -r requirements.txt
    python psa_nac_rcc.py

Keep `nac.json` next to the script. An optional `default.nac` in the same folder
pre-fills the editor, as in the original. `samples/308.nac` is a sample backup.

## Layout

| File | Content |
|--|--|
| `psa_nac_lib.py` | No GUI imports: seed/key, CRC, `nac.json` model, parameter editor logic, `.cal` parser, protocol state machine (`NacEngine`), pyserial wrapper |
| `psa_nac_rcc.py` | tkinter front end (main window, parameter dialog) |
| `tests/` | Headless tests with a simulated unit: `python -m unittest discover -s tests -v` |

The engine is single threaded. A reader thread only feeds a queue; the Tk loop
hands lines to the engine and `Thread.Sleep` became `after()` timers.

## Not run on real hardware

Tested: pure functions, the full engine against a simulated unit (connect, read,
write, calibration flash, errors, cancel), the editor, and the GUI logic against
a stub `tkinter`. **Not tested:** real Tk rendering and a real car/unit. Try
reading and backing up first; do not flash with the unit's only copy of a
calibration.

## Differences from the C# version

Fixes:
- **ZI frame checksum.** The C# computed two CRCs for the ZI frame (body, then everything again). It is now one CRC over `3601` + body, like the data frames. Not verified on hardware and flash-critical: compare with a known-good capture first.
- **Zone 2108 save bug.** The C# save code moved BSZ/DZK/DZR/E5B/E88/EIO one byte
  earlier on short zones; the read code does not (it is commented out) and
  `nac.json` already has entries for the short layout. Saving an unchanged form
  therefore wrote bits into the wrong byte. Read and write now agree.
- Calibration files are validated completely *before* anything is sent. The C#
  re-read the file per frame and silently stalled on a malformed line, after the
  flash had been erased.
- `IsCalUploading` is set only after the file validated and the user confirmed.
- Decimal input for the ice-warning temperature accepts `.` and `,` (the C#
  depended on the French culture setting).
- Short or odd zones show "Unsupported by your unit" instead of crashing; blank
  or malformed lines in `.nac` files are skipped; zones unknown to `nac.json`
  are skipped on restore.
- Serial number is re-read on each connect instead of being appended to.
- After a write completes, the "write session" flag is cleared, so a later
  flash cannot be mistaken for a write.
- Waits 1.5 s after opening the port (Uno/Nano reset on open) before the first `00`.
- `nac.json` has one double-encoded string (`dB/ÂµV`), fixed on load.

Deliberately changed:
- The offline version has no network code at all.
- Zones are a list + detail pane instead of 51 notebook tabs.
- Restore asks for confirmation; the manual command box is usable (it was
  permanently disabled in the C#).

Kept as in the original (flagged, not changed):
- Numeric limit is `maxDigit ** size` (255² = 65025 for 2-byte fields).
- KWP2000/SMEG seeds (`6783`) are not handled, as before; only UDS NAC/RCC unlock works.
- Cancel does not stop a running flash (its button is disabled during flashing anyway).

Data quirks in `nac.json` (unchanged): 2125/DST option values (`00..03`) are not
aligned to its `C0` mask, so choosing anything but the first has no effect;
several entries describe overlapping bits of the same byte; zones have no
`description`/`acronyms`, so the editor shows names only.

## Seed/key verification

`seed_key()` reproduces C#'s signed `Int16.Parse(..., HexNumber)` and truncating
division. It matches an independent emulation of the Arduino sketch's 16-bit
`int` arithmetic on 18,000 random inputs. Upstream publishes no expected output,
so it is not verified against a real unit here.

## Licence

`seed_key()` derives from GPL-3.0-or-later code (Copyright 2020 Ludwig V.;
original algorithm by Wouter Bokslag and Jason F.). Treat the port as GPL-3.0
compatible and add a `LICENSE` before publishing. `nac.json`, `ecu` keys and the
protocol come from the original projects.

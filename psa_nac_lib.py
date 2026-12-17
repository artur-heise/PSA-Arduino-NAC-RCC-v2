"""psa_nac_lib - protocol engine and data model for the PSA NAC / RCC tool.

Python port of the C# project "PSA-Arduino-NAC-RCC" (arduino-psa-diag).
This module has no GUI dependency, so everything in here can be tested
headless.  The tkinter front end lives in psa_nac_rcc.py.

Python port: Artur Heise

Credits / provenance (the originals ask for every source to be named):
  * arduino-psa-diag, protocol and ECU key tables: Vlud (ludwig-v)
  * .NET WinForms application: Bagou91 / dragouf (PSA-Arduino-NAC-RCC fork)
  * Seed/key algorithm: original work by Wouter Bokslag and Jason F.
    (prototux); simplified implementation Copyright 2020 Ludwig V.,
    published under GPL-3.0-or-later.  seed_key() below is derived from it.
"""
from __future__ import annotations

import json
import os
import queue
import re
import threading
from dataclasses import dataclass, field
from typing import Callable, Optional

APP_VERSION = "1.2.2"          # version of the C# application this port follows

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

NAC_KEY = "D91C"               # ECU application keys, see ecu.md
RCC_KEY = "F107"

CANCELLED = 1000               # sentinel stored in current_zone_index by Cancel
ZONES_NOT_RETRIED = ("2133", "2145")   # read errors on these are never retried
ARDUINO_BOOT_DELAY_MS = 1500   # Uno/Nano reset when the port opens (DTR)
REBOOT_WAIT_SECONDS = 30

# Zones that are edited through dedicated fields rather than generic widgets.
SPECIAL_ZONES = ("0106", "F190", "F18C")   # Bluetooth name, VIN, serial
EMPTY_VIN_HEX = "F" * 34


# ---------------------------------------------------------------------------
# Seed / key algorithm
# ---------------------------------------------------------------------------
#
# The reference implementations (C# Int16.Parse(..., HexNumber), the AVR
# sketch whose 16-bit `int` wraps, and the PHP version with its explicit sign
# extension) all treat the 16-bit inputs as SIGNED values and use C-style
# truncating division.  Using Python's native unsigned / floor semantics
# gives different (wrong) keys, so the C behaviour is reproduced explicitly.

_SEC_1 = (0xB2, 0x3F, 0xAA)
_SEC_2 = (0xB1, 0x02, 0xAB)


def _int16(hex4: str) -> int:
    value = int(hex4, 16)
    return value - 0x10000 if value & 0x8000 else value


def _c_div(a: int, b: int) -> int:
    quotient = abs(a) // abs(b)
    return quotient if (a < 0) == (b < 0) else -quotient


def _c_mod(a: int, b: int) -> int:
    return a - _c_div(a, b) * b


def _transform(data: int, sec: tuple) -> int:
    result = _c_mod(data, sec[0]) * sec[2] - _c_div(data, sec[0]) * sec[1]
    if result < 0:
        result += sec[0] * sec[2] + sec[1]
    return result


def seed_key(seed: str, app_key: str) -> str:
    """Return the 8 hex digit unlock key for a 4 byte seed and a 2 byte ECU key."""
    if not re.fullmatch(r"[0-9A-Fa-f]{8}", seed or ""):
        raise ValueError(f"invalid seed {seed!r}")
    if not re.fullmatch(r"[0-9A-Fa-f]{4}", app_key or ""):
        raise ValueError(f"invalid ECU key {app_key!r}")
    s = [seed[0:2], seed[2:4], seed[4:6], seed[6:8]]
    res_msb = (_transform(_int16(app_key), _SEC_1)
               | _transform(_int16(s[0] + s[3]), _SEC_2))
    res_lsb = (_transform(_int16(s[1] + s[2]), _SEC_1)
               | _transform(res_msb, _SEC_2))
    return "%08X" % (((res_msb << 16) | res_lsb) & 0xFFFFFFFF)


# ---------------------------------------------------------------------------
# Calibration frame checksum: CRC-16/X-25, transmitted low byte first
# ---------------------------------------------------------------------------

def _make_crc_table() -> list:
    table = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0x8408 if c & 1 else c >> 1
        table.append(c)
    return table


CRC_TABLE = _make_crc_table()


def calibration_hash(hex_data: str) -> str:
    crc = 0xFFFF
    for byte in bytes.fromhex(hex_data):
        crc = CRC_TABLE[(byte ^ crc) & 0xFF] ^ ((crc >> 8) & 0xFF)
    crc ^= 0xFFFF
    text = "%04X" % (crc & 0xFFFF)
    return text[2:4] + text[0:2]


# ---------------------------------------------------------------------------
# Small hex / text helpers
# ---------------------------------------------------------------------------

def hex_to_text(hex_string: str) -> str:
    """Each hex pair becomes one character (zones hold ASCII, e.g. the VIN)."""
    out = []
    for i in range(0, len(hex_string) - 1, 2):
        try:
            out.append(chr(int(hex_string[i:i + 2], 16)))
        except ValueError:
            out.append("?")
    return "".join(out)


def text_to_hex(text: str) -> str:
    if any(ord(c) > 255 for c in text):
        raise ValueError("character outside the 8 bit range")
    return "".join("%02X" % ord(c) for c in text)


# ---------------------------------------------------------------------------
# nac.json zone database
# ---------------------------------------------------------------------------

def _fix_mojibake(value):
    """nac.json contains one UTF-8 string that was double encoded ("dB/ÂµV")."""
    if isinstance(value, str) and ("Â" in value or "Ã" in value):
        try:
            return value.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return value
    if isinstance(value, list):
        return [_fix_mojibake(v) for v in value]
    if isinstance(value, dict):
        return {k: _fix_mojibake(v) for k, v in value.items()}
    return value


class ZoneDb:
    """Wrapper around nac.json (the telecoding / calibration zone description)."""

    def __init__(self, data: dict, root: str = "NAC"):
        self.data = _fix_mojibake(data)
        self.root = root
        self.zones: dict = self.data[root]["zones"]

    @classmethod
    def load(cls, path: str, root: str = "NAC") -> "ZoneDb":
        with open(path, encoding="utf-8-sig") as handle:
            return cls(json.load(handle), root)

    @property
    def zone_keys(self) -> list:
        return list(self.zones)

    def zone_name(self, key: str) -> str:
        return self.zones.get(key, {}).get("name", "")


# ---------------------------------------------------------------------------
# .nac backup files ("ZONE=HEXDATA" per line)
# ---------------------------------------------------------------------------

def read_nac_file(path: str) -> dict:
    values = {}
    with open(path, encoding="utf-8-sig") as handle:
        for line in handle:
            parts = line.strip().split("=")
            if len(parts) < 2 or not parts[0]:
                continue
            values[parts[0]] = parts[1]
    return values


def write_nac_file(path: str, values: dict) -> None:
    with open(path, "w", encoding="utf-8", newline="") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\r\n")


# ---------------------------------------------------------------------------
# Parameter editor model (port of ParamsForm)
# ---------------------------------------------------------------------------

@dataclass
class Param:
    uid: int
    zone: str
    spec: dict
    kind: str                      # combo | number | bits | check | unsupported
    label: str
    detail: str = ""
    hex_value: str = ""
    options: list = field(default_factory=list)
    selected: int = 0
    text: str = ""
    unit: str = ""
    checked: bool = False
    unknown: Optional[str] = None

    @property
    def editable(self) -> bool:
        return self.kind != "unsupported"


@dataclass
class ZoneView:
    code: str
    name: str
    description: str
    params: list


@dataclass
class EditResult:
    changed: dict                  # zone -> new hex, only zones that differ
    summary: list                  # human readable list of modified parameters
    warnings: list                 # validation messages (blocking when online)


class EditError(Exception):
    """Raised for input the editor refuses to save."""


def _format_dsz(value: float) -> str:
    return str(int(value)) if value == int(value) else f"{value:.1f}"


def _parse_number(param: Param, text: str) -> int:
    """Value to store for a numeric widget (raises ValueError when invalid)."""
    text = text.strip()
    if param.spec["name"] == "DSZ":
        if not re.fullmatch(r"[+-]?\d+([.,]\d+)?", text):
            raise ValueError(text)
        raw = int((float(text.replace(",", ".")) - 3.0) * 2.0)   # C# (int) cast
        if not 0 <= raw <= 255:
            raise ValueError(text)
        return raw + 86
    if not re.fullmatch(r"[+-]?\d+", text):
        raise ValueError(text)
    value = int(text)
    if not -32768 <= value <= 32767:
        raise ValueError(text)
    return value


def _lsb_shift(spec: dict) -> int:
    return 8 - spec["maskBinary"].rfind("1") - 1


class ParamEditor:
    """Builds the editable view of a set of zone values and applies edits.

    GUI contract: call build() for a language, show `zones`, then pass the
    widget values to collect().  Widget values are kept by Param.uid:
    combo -> selected index, check -> bool, number/bits -> str.
    """

    def __init__(self, db: ZoneDb, values: dict, lang: str = "en",
                 offline: bool = False):
        self.db = db
        self.values = dict(values)
        self.offline = offline
        self.lang = lang
        self.messages: list = []          # "zone X missing" style notices
        self.vin_text = ""
        self.vin_tag: Optional[str] = None
        self.sn_text = ""
        self.has_bt = False
        self.bt_text = ""
        self.bt_tag = ""
        self.zones: list = []
        self.params: list = []
        self.build(lang)

    # -- construction ------------------------------------------------------

    def _text(self, mapping: dict) -> str:
        return mapping.get(self.lang) or mapping.get("en") or ""

    def build(self, lang: Optional[str] = None) -> None:
        if lang:
            self.lang = lang
        self.messages = []
        values = self.values
        where = "" if self.offline else \
            " Please make a new reading - Disconnect PSA Diag interface if plugged"

        # VIN (F190)
        self.vin_text, self.vin_tag = "", None
        if "F190" in values:
            raw = values["F190"]
            if raw and raw != EMPTY_VIN_HEX:
                self.vin_text, self.vin_tag = hex_to_text(raw), raw
            else:
                self.vin_text, self.vin_tag = "?" * 17, EMPTY_VIN_HEX
        else:
            self.messages.append("VIN (F190) is missing from configuration." + where)

        # Bluetooth name (0106)
        self.has_bt, self.bt_text, self.bt_tag = False, "", ""
        if "0106" in values:
            self.has_bt = True
            self.bt_tag = values["0106"]
            try:
                raw = bytes.fromhex(values["0106"])
            except ValueError:
                raw = b""
            self.bt_text = raw.replace(b"\x00", b"").decode("latin-1")
        else:
            self.messages.append(
                "Bluetooth name (0106) is missing from configuration." + where)

        # Serial (F18C)
        self.sn_text = ""
        if "F18C" in values:
            self.sn_text = hex_to_text(values["F18C"])
        else:
            self.messages.append(
                "NAC serial (F18C) is missing from configuration." + where)

        # Generic zones
        self.zones, self.params = [], []
        seen_unique_names: set = set()
        for code, zone in self.db.zones.items():
            if code in SPECIAL_ZONES or not values.get(code):
                continue                 # unknown / empty zones are not editable
            value = values[code]
            desc = zone.get("description") or {}
            view = ZoneView(code, zone.get("name", ""), self._text(desc), [])
            for spec in zone.get("params", []):
                if spec["name"] in seen_unique_names:
                    continue
                zone_length = int(spec.get("zoneLength", 0) or 0)
                if zone_length > 0:
                    if len(value) != zone_length * 2:
                        continue
                    seen_unique_names.add(spec["name"])
                param = self._build_param(len(self.params), code, spec, value)
                self.params.append(param)
                view.params.append(param)
            self.zones.append(view)

    def _build_param(self, uid: int, zone: str, spec: dict, value: str) -> Param:
        detail = self._text(spec.get("detail", {}))
        label = detail or f"{spec['name']}: {spec['extra_name']}"
        param = Param(uid, zone, spec, "unsupported", label, detail)
        pos = int(spec["pos"]) - 4
        size = int(spec.get("size", 1))
        mask = int(spec["mask"], 16)

        if "listbox" in spec:
            if (pos + 1) * 2 > len(value) or pos < 0:
                param.hex_value = "00"
                return param
            data = int(value[pos * 2:pos * 2 + 2], 16) & mask
            param.kind = "combo"
            param.selected = -1
            for item in spec["listbox"]:
                param.options.append(self._text(item["text"]))
                if item["value"].upper() == "%02X" % data:
                    param.selected = len(param.options) - 1
            if param.selected == -1:
                param.options.append("Unknown 0x%02X" % data)
                param.selected = len(param.options) - 1
                param.unknown = "%02X" % data
            param.hex_value = "%02X" % data
        elif spec["mask"].upper() == "FF":
            if pos < 0 or (pos + size) * 2 > len(value):
                param.hex_value = "00"
                return param
            data = int(value[pos * 2:(pos + size) * 2], 16)
            param.kind = "number"
            param.unit = spec.get("unit", "")
            if spec["name"] == "DSZ":
                param.text = _format_dsz(3.0 + (data - 86) * 0.5)
            else:
                param.text = str(data)
            param.hex_value = "%02X" % data
        elif "11" in spec["maskBinary"]:
            if pos < 0 or (pos + 1) * 2 > len(value):
                param.hex_value = "00"
                return param
            data = (int(value[pos * 2:pos * 2 + 2], 16) & mask) >> _lsb_shift(spec)
            param.kind = "bits"
            param.text = str(data)
            param.hex_value = "%02X" % data
        else:
            if pos < 0 or pos * 2 >= len(value):
                param.hex_value = "00"
                return param
            data = int(value[pos * 2:pos * 2 + 2], 16)
            param.kind = "check"
            param.checked = (data & mask) == mask
            param.hex_value = "%02X" % data
        return param

    def initial_inputs(self) -> dict:
        out = {}
        for p in self.params:
            if p.kind == "combo":
                out[p.uid] = p.selected
            elif p.kind == "check":
                out[p.uid] = p.checked
            elif p.kind in ("number", "bits"):
                out[p.uid] = p.text
        return out

    # -- applying edits ----------------------------------------------------

    # The C# save routine moved some zone 2108 parameters (BSZ, DZK, DZR, E5B,
    # E88, EIO) one byte earlier on short zones, while the reading side did not
    # (that code is commented out there).  nac.json now carries separate
    # entries for the short layout, so the shift double-corrected and wrote
    # those bits into the wrong byte.  Reading and writing use the same
    # position here.

    def collect(self, vin: str, bt_name: str, inputs: dict) -> EditResult:
        warnings: list = []
        if len(vin) != 17 or not re.fullmatch(r"[0-9A-Z?]*", vin):
            warnings.append("VIN incorrect !")
            if not self.offline:
                raise EditError(warnings[-1])
        if self.has_bt and (len(bt_name) > 30 or len(bt_name) == 0
                            or not re.fullmatch(r"[0-9A-Za-z\-_]*", bt_name)):
            warnings.append("Bluetooth Name incorrect !")
            if not self.offline:
                raise EditError(warnings[-1])

        # Pass 1: validate numeric widgets
        for p in self.params:
            if p.kind not in ("number", "bits"):
                continue
            text = str(inputs.get(p.uid, p.text))
            if "?" in text:
                text = "0"
            mask = int(p.spec["mask"], 16)
            max_digit = mask >> _lsb_shift(p.spec)
            where = f"{p.zone}: {p.label}"
            try:
                value = _parse_number(p, text)
            except ValueError:
                raise EditError(f"Incorrect value in {where}") from None
            # Same limit formula as the original (maxDigit ** size).
            max_value = max_digit ** int(p.spec.get("size", 1))
            if value > max_value:
                raise EditError(
                    f"Value greater than maximum value {max_value} in {where}")

        # Pass 2: rebuild the zone data
        cloned = dict(self.values)
        summary: list = []

        try:
            new_vin = "".join("FF" if c == "?" else text_to_hex(c) for c in vin)
        except ValueError:
            raise EditError("VIN incorrect !") from None
        cloned["F190"] = new_vin
        if self.vin_tag is not None and self.vin_tag != new_vin:
            summary.append("F190: VIN")

        if self.has_bt:
            try:
                new_bt = text_to_hex(bt_name).ljust(60, "0")
            except ValueError:
                raise EditError("Bluetooth Name incorrect !") from None
            cloned["0106"] = new_bt
            if self.bt_tag != new_bt:
                summary.append("0106: Bluetooth Name")

        for p in self.params:
            if not p.editable:
                continue
            spec = p.spec
            zone = p.zone
            current = cloned[zone]
            pos = int(spec["pos"]) - 4
            mask = int(spec["mask"], 16)
            try:
                if p.kind == "check":
                    old = int(current[pos * 2:pos * 2 + 2], 16)
                    new = (old | mask) if inputs.get(p.uid, p.checked) \
                        else (old & ~mask & 0xFF)
                    if new != old:
                        summary.append(f"{zone}: {p.detail or p.label}")
                    cloned[zone] = (current[:pos * 2] + "%02X" % new
                                    + current[pos * 2 + 2:])

                elif p.kind == "combo":
                    index = int(inputs.get(p.uid, p.selected))
                    items = spec["listbox"]
                    chosen = items[index]["value"] if 0 <= index < len(items) \
                        else p.unknown
                    old = int(current[pos * 2:pos * 2 + 2], 16)
                    new = (old & ~mask & 0xFF) | int(chosen, 16)
                    if new != old:
                        summary.append(f"{zone}: {p.detail or p.label}")
                    cloned[zone] = (current[:pos * 2] + "%02X" % new
                                    + current[pos * 2 + 2:])

                else:                                     # number / bits
                    text = str(inputs.get(p.uid, p.text))
                    if "?" in text:
                        text = "0"
                    size = int(spec.get("size", 1))
                    shift = _lsb_shift(spec)
                    max_value = (mask >> shift) ** size
                    try:
                        user = _parse_number(p, text)
                    except ValueError:
                        user = 0
                    if 0 <= user <= max_value:
                        if size <= 1:
                            user = (user << shift) & 0xFF
                        old = int(current[pos * 2:(pos + size) * 2], 16)
                        if size > 1:
                            new = user
                        else:
                            new = ((old & ~mask & 0xFF) | user) & 0xFF
                        if new != old:
                            summary.append(f"{zone}: {p.detail or p.label}")
                        cloned[zone] = (current[:pos * 2]
                                        + ("%X" % new).rjust(size * 2, "0")
                                        + current[(pos + size) * 2:])
            except (ValueError, IndexError, KeyError, TypeError):
                raise EditError(f"Incorrect value in {zone}: {p.label}") from None

        changed = {k: cloned[k] for k, v in self.values.items()
                   if k in cloned and cloned[k] != v}
        return EditResult(changed, summary, warnings)


# ---------------------------------------------------------------------------
# Calibration (.cal) files
# ---------------------------------------------------------------------------

class CalibrationError(Exception):
    pass


@dataclass
class CalibrationFile:
    path: str
    name: str
    second_line: str               # the S1100000... header line (zone ZI data)
    frames: list                   # [(address_hex, data_hex), ...]
    line_count: int


def load_calibration(path: str, ecu_key: str) -> CalibrationFile:
    """Parse and validate a .cal file before anything is sent to the unit.

    The C# code re-read the file for every frame and silently stalled on a
    malformed line - after the flash had already been erased.  Validating
    up front turns that into a refusal to start.
    """
    with open(path, encoding="utf-8-sig", errors="replace") as handle:
        lines = [ln.rstrip("\r\n") for ln in handle]
    if len(lines) < 3:
        raise CalibrationError("Calibration file invalid")
    second = lines[1].strip()
    if not (second.startswith("S1100000") and ecu_key in second and len(second) >= 34):
        raise CalibrationError("Calibration file invalid")

    frames, terminated = [], False
    for number, raw in enumerate(lines[2:], start=3):
        line = raw.strip()
        try:
            if line.startswith("S2"):
                addr, data = line[4:10], line[10:-2]
            elif line.startswith("S3"):
                addr, data = line[4:12], line[12:-2]
            elif line.startswith(("S7", "S8")):
                terminated = True
                break
            else:
                raise CalibrationError(
                    f"Calibration file invalid: unexpected record on line {number}")
            bytes.fromhex(addr + data)
            if len(data) % 2 or not data:
                raise ValueError
        except ValueError:
            raise CalibrationError(
                f"Calibration file invalid: bad data on line {number}") from None
        frames.append((addr, data))
    if not terminated:
        raise CalibrationError("Calibration file invalid: missing S7/S8 end record")
    return CalibrationFile(path, os.path.basename(path), second, frames, len(lines))


# Padding of the ZI frame, copied verbatim from the C# source.
_ZI_TAIL = "FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF5C"


def build_zi_frame(second_line: str) -> str:
    """Frame that rewrites the ZI zone from the .cal header line.

    One CRC over "3601" + body, exactly like the data frames.  The C# hashed
    the body, inserted that CRC, then hashed everything again (two CRCs); that
    is treated as a decompilation/copy artefact and fixed here.  Not verified
    against real hardware.
    """
    body = (second_line[8:12] + "0000" + second_line[16:20] + "FFFFFF"
            + second_line[20:28] + "000000FDC7B7E301" + second_line[28:34]
            + _ZI_TAIL)
    frame = "3601" + body
    return frame + calibration_hash(frame)


# ---------------------------------------------------------------------------
# Protocol engine (port of MainForm's state machine)
# ---------------------------------------------------------------------------

@dataclass
class ViewState:
    status: str = ""
    counter: str = ""
    calibration_id: str = ""
    cal_filename: str = ""
    progress_value: int = 0
    progress_max: int = 100
    enabled: dict = field(default_factory=lambda: dict(
        nac=False, read=False, calibration=False, params=False,
        send=False, backup=False, restore=False, cancel=False))


class NacEngine:
    """Talks to the Arduino bridge line by line.

    Single threaded by design: the owner calls on_line() for every line the
    Arduino sends and supplies `schedule(delay_ms, callback)` for the places
    where the C# code used Thread.Sleep.  All view changes go to `self.view`
    and `on_change()` is called afterwards.
    """

    def __init__(self, db: ZoneDb, send_line: Callable[[str], None],
                 log: Callable[[str], None],
                 schedule: Callable[[int, Callable[[], None]], None],
                 on_change: Optional[Callable[[], None]] = None):
        self.db = db
        self._send_line = send_line
        self.log = log
        self._schedule = schedule
        self.on_change = on_change or (lambda: None)
        self.view = ViewState()
        self._generation = 0

        self.nac_key, self.rcc_key = NAC_KEY, RCC_KEY
        self.ecu_key = ""
        self.ecu_type = ""
        self.ecu_serial = ""
        self.calibration_id = "FFFFFF"
        self.open_diag_code = "1003"
        self.end_com_code = "1001"
        self.unlocking_conf_code = "2703"

        self.is_nac_reading = False
        self.write_started = False
        self.is_nac_unlocked = False
        self.need_unlocking = False
        self.is_conf_locked = False
        self.is_cal_uploading = False
        self.is_zi_erased = False
        self.is_cal_received = False

        self.next_command = ""
        self.current_zone_index = 0
        self.retry_count = 0
        self.sent_cal_line_count = 0
        self.current_zone_key = ""

        self.nac_values: dict = {}
        self.new_values: dict = {}
        self._read_list: list = []
        self._write_list: list = []
        self.calibration: Optional[CalibrationFile] = None
        self._reboot_seconds = 0

    # -- plumbing ----------------------------------------------------------

    def _changed(self) -> None:
        self.on_change()

    def _enable(self, **states: bool) -> None:
        self.view.enabled.update(states)
        self._changed()

    def _status(self, text: str) -> None:
        self.view.status = text
        self._changed()

    def _progress(self, value: Optional[int] = None,
                  maximum: Optional[int] = None) -> None:
        if maximum is not None:
            self.view.progress_max = maximum
        if value is not None:
            self.view.progress_value = value
        self._changed()

    def _step(self) -> None:
        self.view.progress_value = min(self.view.progress_value + 1,
                                       self.view.progress_max)
        self._changed()

    def _reset_flags(self) -> None:
        self.is_conf_locked = self.is_cal_uploading = False
        self.is_nac_unlocked = self.need_unlocking = False

    def _later(self, delay_ms: int, callback: Callable[[], None]) -> None:
        generation = self._generation
        self._schedule(delay_ms, lambda: callback()
                       if generation == self._generation else None)

    def send(self, data: str) -> None:
        self.log(f"> {data}\n")
        self._send_line(data)

    # -- connection --------------------------------------------------------

    def connected(self) -> None:
        self._generation += 1
        self._reset_flags()
        self._enable(nac=True)
        self._later(ARDUINO_BOOT_DELAY_MS, lambda: self.send("00"))

    def disconnected(self) -> None:
        self._generation += 1          # drops every pending delayed action
        self._reset_flags()
        self._enable(nac=False, read=False, calibration=False, params=False,
                     send=False, backup=False, restore=False)

    def load_defaults(self, values: dict) -> None:
        """default.nac next to the application pre-fills the editor."""
        self.nac_values = dict(values)
        if self.nac_values:
            self._enable(params=True, read=False)

    # -- user actions ------------------------------------------------------

    def nac_access(self) -> None:
        self._enable(nac=False)
        self.current_zone_index = 0
        self.send(">764:664")          # CAN ids: emit 0x764 / receive 0x664
        self.send(self.open_diag_code)

    def read_parameters(self) -> None:
        self._enable(read=False, calibration=False, params=False,
                     backup=False, restore=False, cancel=True)
        zones = list(self.db.zones.items())
        self._read_list = [(key, zone.get("name", "")) for key, zone in zones]
        self.view.counter = f"0/{len(zones)}"
        self._progress(0, len(zones))
        self.is_nac_reading = True
        self.current_zone_index = 0
        self.nac_values = {}
        key, name = self._read_list[0]
        self.current_zone_key = key
        self._status(name)
        self.send("22" + key)

    def begin_write(self, new_values: dict) -> None:
        """Write the given zones (editor result or restored backup)."""
        if not new_values:
            return
        self.new_values = dict(new_values)
        self._write_list = list(self.new_values)
        self.write_started = True
        self.current_zone_index = 0
        count = len(self.new_values)
        self.view.counter = f"0/{count}"
        self._progress(0, count)
        self.current_zone_key = self._write_list[0]
        self._status(f"{self.current_zone_key}: "
                     f"{self.db.zone_name(self.current_zone_key)}")
        self._enable(cancel=True, backup=False, restore=False)
        self.send(self.open_diag_code)
        self.is_conf_locked = True
        self.next_command = ("2E" + self.current_zone_key
                             + self.new_values[self.current_zone_key])

    def start_calibration(self, calibration: CalibrationFile) -> None:
        self.calibration = calibration
        self.is_cal_uploading = True
        self.is_zi_erased = False
        self.view.cal_filename = calibration.name
        self._progress(0, calibration.line_count)
        self._enable(read=False, calibration=False, cancel=False, nac=False)
        self.send(self.end_com_code)
        self.next_command = "3101FF0081F05A"     # erase flash once unlocked

    def cancel(self) -> None:
        self.current_zone_index = CANCELLED
        self.view.counter = ""
        self.view.status = ""
        self._progress(0)
        self._enable(read=True, calibration=True)
        self._reset_flags()

    # -- incoming data -----------------------------------------------------

    def on_line(self, raw: str) -> None:
        line = raw.strip()
        if not line:
            return
        self.log(f"< {line}\n\n")

        if line.startswith("000000"):                    # Arduino: unit reached
            self._enable(nac=True)
            return
        if line.startswith("5003") and self.is_conf_locked:
            self.send(self.unlocking_conf_code)
            self.is_conf_locked = False
            return
        if line.startswith("50C0") and self.is_conf_locked:      # KWP2000
            self.send("2783")
            self.is_conf_locked = False
            return
        if line.startswith("5002"):                      # download session open
            self.send("2701")
            return
        if line.startswith(("5001", "7F277F")) and self.is_cal_uploading:
            self.send("1002")
            self.need_unlocking = True
            return
        if line.startswith(("5001", "7F277F")):
            self.send(self.open_diag_code)
            self.need_unlocking = True
            return
        if line.startswith("7103FF0401"):
            self._later(100, lambda: self.send("3103FF04"))
            return
        if line.startswith("7601") and self.is_zi_erased:
            self.send("37")                              # flash autocontrol
            return
        if line.startswith("76") and line.endswith("02"):    # frame accepted
            self._step()
            maximum = self.view.progress_max or 1
            percent = self.view.progress_value * 100 // maximum
            self.view.counter = f"{percent}/100"
            self._status(f"Download in progress... {percent}")
            self.sent_cal_line_count += 1
            self._send_next_calibration_frame()
            return
        if line.startswith(("7101FF0001", "7103FF0001")):
            self.send("3103FF00")
            return
        if line.startswith("7103FF0002"):
            self.send("3481110000")                      # prepare flash writing
            return
        if line.startswith("741000") and not self.is_zi_erased:
            self.sent_cal_line_count = 1
            self._send_next_calibration_frame()
            return
        if line.startswith("7101FF0401"):
            self.is_zi_erased = True
            self.send("3103FF04")
            return
        if line.startswith("7103FF0402"):
            self.send("3483110000")                      # prepare ZI writing
            return
        if line.startswith("741000") and self.is_zi_erased:
            if self.calibration is not None:
                self.send(build_zi_frame(self.calibration.second_line))
            return
        if line.startswith("5003") and not self.need_unlocking:
            self.send("22F0FE")                          # ZI zone: calibration
            return
        if line.startswith("50C0") and not self.need_unlocking:
            self.send("21FE")
            return
        if line.startswith("5003") and self.need_unlocking:
            self.need_unlocking = False
            self.send(self.unlocking_conf_code)
            return
        if line.startswith("50C0") and self.need_unlocking:
            self.need_unlocking = False
            self.send("2783")
            return
        if line.startswith("62F18C") and self.is_cal_received:
            self.ecu_serial = hex_to_text(line[6:])
            if self.ecu_serial[:2] == "2D":              # RCC serials start "2D"
                self.ecu_type, self.ecu_key = "rcc", self.rcc_key
            else:
                self.ecu_type, self.ecu_key = "nac", self.nac_key
            self.is_cal_received = False
            self._enable(calibration=True, read=True, send=True, restore=True)
            return
        if line.startswith("62F0FE"):
            self.calibration_id = line[-6:]
            self.view.calibration_id = \
                "current Calibration: 96" + self.calibration_id + "80"
            self.is_cal_received = True
            self._changed()
            self.send("22F080")
            return
        if line.startswith("62F080"):
            self.calibration_id = line[20:30]
            self.send("22F18C")
            return
        if line.startswith("61FE"):
            self.calibration_id = line[-6:]
            self.view.calibration_id = \
                "current Calibration: 96" + self.calibration_id + "80"
            self._changed()
            return

        self._process_response(line)

    def _send_next_calibration_frame(self) -> None:
        if self.sent_cal_line_count <= 0 or self.calibration is None:
            return
        count = self.sent_cal_line_count
        frames = self.calibration.frames
        if count <= len(frames):
            addr, data = frames[count - 1]
            frame = "36" + "%02X" % (count % 256) + addr + "%02X" % (len(data) // 2) + data
            self.send(frame + calibration_hash(frame))
            return
        # end record: all data frames are in, ask the unit to verify the flash
        self.sent_cal_line_count = 0
        self.view.cal_filename = ""
        self._progress(0, 10)
        self.send("37")

    def _unlock_failed(self) -> None:
        self.view.counter = ""
        self._status("NAC/RCC Unlocking failed !")

    def _process_response(self, r: str) -> None:
        if self.current_zone_index == CANCELLED:
            self._reset_flags()
            self.log("OPERATION CANCELED\n")
            return

        if r.startswith(("6703", "6701")):               # seed -> key
            service = "2704" if r.startswith("6703") else "2702"
            seed = r[4:12]
            try:
                key = seed_key(seed, self.ecu_key)
            except ValueError:
                self._unlock_failed()
                return
            self.log(f"Seed: {seed}\n")
            self.send(service + key)
            self.log(f"Key: {key}\n")
        elif r.startswith(("6E2901", "7F2E24")):         # traceability written
            self.log("Tracability OK\n")
            self.write_started = False
            self.send("1103")                            # reboot
            self._start_reboot_check()
        elif r.startswith("54"):
            self.log("Clearing faults OK\n")
        elif r.startswith("77") and self.is_zi_erased:
            self.log("Flash autocontrol OK\n")
            self.send("1103")
            self._start_reboot_check()
        elif r.startswith("77"):
            self.view.counter = ""
            self._status("Flash autocontrol OK")
            self.log("Flash autocontrol OK\n")
            self._later(100, lambda: self.send("3101FF04"))   # erase ZI zone
        elif r.startswith("7F2E78"):
            self.log("Writing in progress\n")
        elif r.startswith("7F1012"):
            self.open_diag_code = "10C0"                 # SMEG/KWP session code
            self.send(self.open_diag_code)
            self.log("Changing Diagnostic Session message\n")
        elif r.startswith("7F3422"):
            self._status("ZI zone not writable... ")
        elif r.startswith("7F3478"):
            self._status("Download in progress... ")
        elif r.startswith("7F3778"):
            self._step()
            value, maximum = self.view.progress_value, self.view.progress_max
            self.view.counter = f"{value * 10}/{maximum * 10}"
            self._status(f"Flash autocontrol in progress... {value * 10}%")
            self.log("Flash autocontrol in progress\n")
        elif r.startswith("5103"):
            self.log("Reboot in progress\n\n")
        elif r.startswith("7F2E7E"):
            self.is_nac_unlocked = False
        elif r.startswith(("6704", "6702")):             # unlocked
            self.is_nac_unlocked = True
            self.log("NAC/RCC Unlocked successfully\n")
            self.current_zone_index = 0
            if self.next_command:
                self.send(self.next_command)
            self.next_command = ""
        elif (self.write_started and self.is_nac_unlocked
              and self.current_zone_index < len(self.new_values)):
            if self._handle_write_ack(r):
                return

        self._handle_read_reply(r)

    def _handle_write_ack(self, r: str) -> bool:
        """Returns True when the response was fully handled."""
        key = self._write_list[self.current_zone_index]
        name = self.db.zone_name(key)
        if not r.startswith("6E"):
            self.log(f"{key} : {name}: Writing error\n")
            self.view.counter = ""
            self.view.calibration_id = ""
            self._progress(0, 30)
            self._status(f"Writing Error ! Invalid value on {key}")
            self._enable(read=False, nac=True, calibration=False, params=False,
                         cancel=False, backup=False, restore=False)
            self.current_zone_index = 0
            self._reset_flags()
            return True
        self.log(f"Zone {name} written successfully\n")
        self._step()
        self.view.counter = f"{self.view.progress_value}/{self.view.progress_max}"
        self.current_zone_index += 1
        if self.current_zone_index < len(self.new_values):
            self.current_zone_key = self._write_list[self.current_zone_index]
            self._status(f"{self.current_zone_key}: "
                         f"{self.db.zone_name(self.current_zone_key)}")
            self.send("2E" + self.current_zone_key
                      + self.new_values[self.current_zone_key])
            return True
        self.send("2E2901FD000000010101")                # traceability zone
        return True

    def _handle_read_reply(self, r: str) -> None:
        if not self.is_nac_reading or self.current_zone_index >= len(self._read_list):
            return
        key = self._read_list[self.current_zone_index][0]
        if r.startswith("7F22"):                         # failed read
            if self.retry_count <= 3 and key not in ZONES_NOT_RETRIED:
                self.retry_count += 1
                self.current_zone_index -= 1
                self._later(500, self._advance_zone_reading)
                return
            self.retry_count = 0
            self.log(f"Error reading zone {key} IGNORING\n")
            self._step()
            self.view.counter = f"{self.view.progress_value}/{self.view.progress_max}"
            self._advance_zone_reading()
            return
        if not r.startswith("62" + key):
            self.log(f"Ignoring unexpected reply while reading {key}: {r}\n")
            return
        self.retry_count = 0
        value = r[len("62" + key):].strip()
        self.log(f"Zone Data: {value}\n")
        self._step()
        self.view.counter = f"{self.view.progress_value}/{self.view.progress_max}"
        self.nac_values[key] = value
        self._advance_zone_reading()

    def _advance_zone_reading(self) -> None:
        if self.current_zone_index >= CANCELLED:
            return
        self.current_zone_index += 1
        if self.current_zone_index < len(self._read_list):
            index = self.current_zone_index
            key, name = self._read_list[index]
            self._status(name)

            def send_next() -> None:
                if self.current_zone_index == index and self.is_nac_reading:
                    self.send("22" + key)
            self._later(100, send_next)
            return
        self.view.status = ""
        self._enable(calibration=True, read=True, params=True,
                     backup=True, restore=True)
        self.is_nac_reading = False
        self.current_zone_index = 0
        self.log("-" * 54 + "\n")
        for key, value in self.nac_values.items():
            self.log(f"{key}={value}\n")

    # -- reboot ------------------------------------------------------------

    def _start_reboot_check(self) -> None:
        self._enable(read=False, nac=False, calibration=False, params=False,
                     cancel=False, backup=False, restore=False)
        self.view.counter = ""
        self.view.calibration_id = ""
        self._progress(0, REBOOT_WAIT_SECONDS)
        self._reboot_seconds = REBOOT_WAIT_SECONDS
        self._status("NAC/RCC rebooting...")
        self._later(0, self._reboot_tick)

    def _reboot_tick(self) -> None:
        if self._reboot_seconds >= 0:
            self._status(f"NAC/RCC rebooting....  {self._reboot_seconds}s")
            self._step()
            self._reboot_seconds -= 1
            self._later(1000, self._reboot_tick)
            return
        self.send("14FFFFFF")                            # clear faults
        self._status("NAC/RCC Up !")
        self._enable(nac=True)
        self.current_zone_index = 0
        self._reset_flags()


# ---------------------------------------------------------------------------
# Serial link to the Arduino
# ---------------------------------------------------------------------------

def list_serial_ports() -> list:
    try:
        from serial.tools import list_ports
    except ImportError:
        return []
    return sorted(p.device for p in list_ports.comports())


class SerialLink:
    """Line oriented pyserial wrapper with a background reader thread.

    Received lines and errors are put on `events` as ("line", text) or
    ("error", text); the GUI polls the queue from its own thread.
    """

    def __init__(self, port: str, baudrate: int = 115200):
        import serial                         # imported lazily: tests need no pyserial
        self._module = serial
        self._serial = serial.Serial()
        self._serial.port = port
        self._serial.baudrate = baudrate
        self._serial.bytesize = serial.EIGHTBITS
        self._serial.parity = serial.PARITY_NONE
        self._serial.stopbits = serial.STOPBITS_ONE
        self._serial.timeout = 0.1
        self._serial.write_timeout = 2
        self.events: "queue.Queue" = queue.Queue()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._write_lock = threading.Lock()

    def open(self) -> None:
        self._serial.open()
        self._stop.clear()
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    @property
    def is_open(self) -> bool:
        return self._serial.is_open

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        if self._serial.is_open:
            self._serial.close()

    def write_line(self, text: str) -> None:
        with self._write_lock:
            self._serial.write((text + "\n").encode("ascii", "replace"))

    def _reader(self) -> None:
        buffer = bytearray()
        while not self._stop.is_set():
            try:
                chunk = self._serial.read(self._serial.in_waiting or 1)
            except (self._module.SerialException, OSError) as exc:
                self.events.put(("error", str(exc)))
                return
            if not chunk:
                continue
            buffer.extend(chunk)
            while True:
                end = buffer.find(b"\n")
                if end < 0:
                    break
                line = bytes(buffer[:end])
                del buffer[:end + 1]
                self.events.put(("line", line.decode("ascii", "replace")))

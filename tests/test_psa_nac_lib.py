"""Headless tests for psa_nac_lib.  Run:  python -m unittest discover -s tests -v"""
import os
import random
import sys
import tempfile
import threading
import time
import types
import unittest
from collections import deque

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import psa_nac_lib as L  # noqa: E402

DB = L.ZoneDb.load(os.path.join(ROOT, "nac.json"))
SAMPLE = L.read_nac_file(os.path.join(ROOT, "samples", "308.nac"))
SEED = "A1B2C3D4"
SAMPLE_SERIAL = L.hex_to_text(SAMPLE["F18C"])


# ---------------------------------------------------------------------------
# Simulated Arduino + unit
# ---------------------------------------------------------------------------

class FakeEcu:
    """Answers like the unit described in protocol.md (UDS flavour)."""

    def __init__(self, zones, serial=SAMPLE_SERIAL, key=L.NAC_KEY):
        self.zones = dict(zones)
        self.serial = serial
        self.key = key
        self.unlocked = False
        self.zi_phase = False
        self.fail_write_zone = None
        self.fail_read = set()
        self.commands = []
        self.writes = []
        self.frames = []
        self.zi_frame = None
        self.bad_frames = 0

    def handle(self, cmd):
        self.commands.append(cmd)
        if cmd.startswith(">") or cmd == "00":
            return ["000000"] if cmd == "00" else []
        if cmd in ("1003",):
            return ["5003003201F4"]
        if cmd == "1001":
            self.unlocked = False
            return ["5001" + "00000000"]
        if cmd == "1002":
            return ["5002" + "00000000"]
        if cmd == "22F0FE":
            return ["62F0FE" + "AABBCC" + "123456"]
        if cmd == "22F080":
            return ["62F080" + "00112233445566778899AABBCC"]
        if cmd == "22F18C":
            return ["62F18C" + L.text_to_hex(self.serial)]
        if cmd.startswith("22") and len(cmd) == 6:
            zone = cmd[2:]
            if zone in self.fail_read:
                return ["7F2211"]
            if zone in self.zones:
                return ["62" + zone + self.zones[zone]]
            return ["7F2231"]
        if cmd in ("2701", "2703"):
            self.unlocked = False
            return [("6701" if cmd == "2701" else "6703") + SEED]
        if cmd.startswith(("2702", "2704")):
            if cmd[4:] == L.seed_key(SEED, self.key):
                self.unlocked = True
                return ["6702" if cmd.startswith("2702") else "6704"]
            return ["7F2713"]
        if cmd.startswith("2E"):
            zone, data = cmd[2:6], cmd[6:]
            if not self.unlocked:
                return ["7F2E7E"]
            if zone == self.fail_write_zone:
                return ["7F2E13"]
            self.writes.append((zone, data))
            if zone != "2901":
                self.zones[zone] = data
            return ["6E" + zone]
        if cmd == "1103":
            return ["5103"]
        if cmd == "14FFFFFF":
            return ["54"]
        if cmd == "3101FF0081F05A":
            return ["7101FF0001"]
        if cmd == "3103FF00":
            return ["7103FF0002"]
        if cmd in ("3481110000", "3483110000"):
            return ["741000"]
        if cmd == "3101FF04":
            self.zi_phase = True
            return ["7101FF0401"]
        if cmd == "3103FF04":
            return ["7103FF0402"]
        if cmd.startswith("36"):
            if self.zi_phase:
                self.zi_frame = cmd
                return ["760102"]
            body, crc = cmd[:-4], cmd[-4:]
            if L.calibration_hash(body) != crc:
                self.bad_frames += 1
                return ["76" + cmd[2:4] + "0A"]
            self.frames.append(body)
            return ["76" + cmd[2:4] + "02"]
        if cmd == "37":
            return ["7F3778", "7F3778", "77"]
        return ["7F0000"]


class Rig:
    """Wires an engine to a FakeEcu and a manual clock."""

    def __init__(self, ecu=None, **ecu_kw):
        self.ecu = ecu or FakeEcu(SAMPLE, **ecu_kw)
        self.replies = deque()
        self.timers = deque()
        self.logs = []
        self.sent = []
        self.engine = L.NacEngine(DB, self._send, self.logs.append,
                                  lambda ms, fn: self.timers.append((ms, fn)))

    def _send(self, line):
        self.sent.append(line)
        self.replies.extend(self.ecu.handle(line))

    def pump(self, limit=200000):
        for _ in range(limit):
            if self.replies:
                self.engine.on_line(self.replies.popleft() + "\r")
            elif self.timers:
                self.timers.popleft()[1]()
            else:
                return
        raise AssertionError("did not settle")

    def identify(self):
        self.engine.connected()
        self.pump()
        self.engine.nac_access()
        self.pump()


# ---------------------------------------------------------------------------
# Pure functions
# ---------------------------------------------------------------------------

def avr_response(pin, chg):
    """Independent re-statement of compute_response() from the Arduino sketch."""
    def transform(msb, lsb, sec):
        data = ((msb << 8) | lsb) & 0xFFFF          # 16 bit int on AVR
        if data & 0x8000:
            data -= 0x10000
        q = int(data / sec[0])                       # C truncation
        result = (data - q * sec[0]) * sec[2] - q * sec[1]
        if result < 0:
            result += sec[0] * sec[2] + sec[1]
        return result
    s1, s2 = (0xB2, 0x3F, 0xAA), (0xB1, 0x02, 0xAB)
    msb = transform(pin >> 8, pin & 0xFF, s1) | transform(chg >> 24 & 0xFF, chg & 0xFF, s2)
    lsb = (transform(chg >> 16 & 0xFF, chg >> 8 & 0xFF, s1)
           | transform(msb >> 8 & 0xFF, msb & 0xFF, s2))
    return ((msb << 16) | lsb) & 0xFFFFFFFF


class PureFunctionTests(unittest.TestCase):
    def test_seed_key_matches_arduino_sketch(self):
        rnd = random.Random(7)
        for app in ("D91C", "F107", "B2B2", "0000", "FFFF"):
            for _ in range(500):
                seed = rnd.getrandbits(32)
                self.assertEqual(L.seed_key("%08X" % seed, app),
                                 "%08X" % avr_response(int(app, 16), seed))

    def test_seed_key_reference_input(self):
        # upstream Main() prints getKey("11111111", "D91C"); no expected value
        # is published, so this pins the current output against regressions.
        self.assertEqual(L.seed_key("11111111", "D91C"), "55E33B97")

    def test_seed_key_validation(self):
        for seed, key in (("123", "D91C"), ("12345678", "D9"), ("ZZZZZZZZ", "D91C")):
            with self.assertRaises(ValueError):
                L.seed_key(seed, key)

    def test_crc_x25(self):
        self.assertEqual(L.CRC_TABLE[:8], [0, 4489, 8978, 12955, 17956, 22445, 25910, 29887])
        crc = L.calibration_hash(b"123456789".hex())      # low byte first
        self.assertEqual(crc[2:] + crc[:2], "906E")

    def test_text_hex(self):
        self.assertEqual(L.hex_to_text("5646"), "VF")
        self.assertEqual(L.text_to_hex("VF"), "5646")
        with self.assertRaises(ValueError):
            L.text_to_hex("\u20ac")

    def test_zi_frame_shape(self):
        second = "S1100000D91C0000112233AABBCCDDEEFF00"
        frame = L.build_zi_frame(second)
        self.assertTrue(frame.startswith("3601" + second[8:12] + "0000"))
        self.assertEqual(len(frame), 4 + 4 + 4 + 4 + 6 + 8 + 16 + 6 + 44 + 4)
        self.assertEqual(frame[-4:], L.calibration_hash(frame[:-4]))   # single CRC, like data frames

    def test_json_mojibake_fixed(self):
        units = [p.get("unit") for z in DB.zones.values() for p in z["params"] if "unit" in p]
        self.assertIn("dB/µV", units)

    def test_nac_file_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.nac")
            L.write_nac_file(path, {"2100": "0740", "F190": "AA"})
            with open(path, "a") as fh:
                fh.write("\r\n\r\nbroken line\r\n")
            self.assertEqual(L.read_nac_file(path), {"2100": "0740", "F190": "AA"})


# ---------------------------------------------------------------------------
# Editor
# ---------------------------------------------------------------------------

def sample_editor(**kw):
    return L.ParamEditor(DB, SAMPLE, **kw)


class EditorTests(unittest.TestCase):
    def test_header_fields(self):
        ed = sample_editor()
        self.assertEqual(ed.vin_text, "VF3LPHNYWFS278599")
        self.assertEqual(ed.sn_text, SAMPLE_SERIAL)
        self.assertTrue(ed.has_bt)
        self.assertEqual(ed.bt_text, "PEUGEOT")

    def test_untouched_form_changes_nothing(self):
        ed = sample_editor()
        result = ed.collect(ed.vin_text, ed.bt_text, ed.initial_inputs())
        self.assertEqual(result.changed, {})
        self.assertEqual(result.summary, [])

    def test_every_parameter_roundtrips(self):
        base = sample_editor()
        tried = 0
        def overlaps(a, b):
            return (a.uid != b.uid and a.zone == b.zone and b.editable
                    and a.spec["pos"] == b.spec["pos"]
                    and int(a.spec["mask"], 16) & int(b.spec["mask"], 16))

        for param in base.params:
            if not param.editable:
                continue
            if any(overlaps(param, other) for other in base.params):
                continue        # several nac.json entries describe the same bits
            inputs = base.initial_inputs()
            if param.kind == "combo":
                if len(param.options) < 2:
                    continue
                inputs[param.uid] = (param.selected + 1) % len(param.options)
                if param.unknown is not None and inputs[param.uid] == len(param.options) - 1:
                    continue
                if inputs[param.uid] < len(param.spec["listbox"]):
                    value = int(param.spec["listbox"][inputs[param.uid]]["value"], 16)
                    if value & ~int(param.spec["mask"], 16) & 0xFF:
                        continue    # nac.json quirk: 2125/DST values are not aligned to the mask
            elif param.kind == "check":
                inputs[param.uid] = not param.checked
            else:
                maxdigit = int(param.spec["mask"], 16) >> L._lsb_shift(param.spec)
                new = int(float(param.text)) + 1 if param.spec["name"] != "DSZ" else None
                if param.spec["name"] == "DSZ":
                    inputs[param.uid] = "5.5"
                elif new <= maxdigit ** int(param.spec.get("size", 1)):
                    inputs[param.uid] = str(new)
                else:
                    continue
            result = base.collect(base.vin_text, base.bt_text, inputs)
            self.assertEqual(len(result.changed), 1, (param.zone, param.label))
            zone, new_hex = next(iter(result.changed.items()))
            self.assertEqual(zone, param.zone)
            self.assertEqual(len(new_hex), len(SAMPLE[zone]))
            # decode(encode(x)) == x
            values = dict(SAMPLE)
            values.update(result.changed)
            again = L.ParamEditor(DB, values)
            twin = next(p for p in again.params if p.uid == param.uid)
            expect = inputs[param.uid]
            got = {"combo": twin.selected, "check": twin.checked}.get(twin.kind, twin.text)
            self.assertEqual(str(got), str(expect), (param.zone, param.label))
            tried += 1
        self.assertGreater(tried, 50)

    def test_combo_only_touches_masked_bits(self):
        ed = sample_editor()
        combo = next(p for p in ed.params if p.kind == "combo" and len(p.options) > 1
                     and int(p.spec["mask"], 16) not in (0xFF,))
        inputs = ed.initial_inputs()
        inputs[combo.uid] = (combo.selected + 1) % len(combo.options)
        new = ed.collect(ed.vin_text, ed.bt_text, inputs).changed[combo.zone]
        old = SAMPLE[combo.zone]
        pos = (int(combo.spec["pos"]) - 4) * 2
        mask = int(combo.spec["mask"], 16)
        diff = int(old[pos:pos + 2], 16) ^ int(new[pos:pos + 2], 16)
        self.assertEqual(diff & ~mask & 0xFF, 0)
        self.assertEqual(old[:pos] + old[pos + 2:], new[:pos] + new[pos + 2:])

    def test_vin_and_bluetooth(self):
        ed = sample_editor()
        result = ed.collect("VF3LPHNYWFS278500", "My_NAC-1", ed.initial_inputs())
        self.assertEqual(set(result.changed), {"F190", "0106"})
        self.assertEqual(result.changed["0106"], L.text_to_hex("My_NAC-1").ljust(60, "0"))
        self.assertEqual(len(result.changed["0106"]), 60)

    def test_validation(self):
        ed = sample_editor()
        for vin, bt in (("SHORT", "x"), ("VF3LPHNYWFS27859!", "x"), ("VF3LPHNYWFS278599", "bad name")):
            with self.assertRaises(L.EditError):
                ed.collect(vin, bt, ed.initial_inputs())
        off = sample_editor(offline=True)
        res = off.collect("SHORT", "x", off.initial_inputs())      # warns, does not raise
        self.assertIn("VIN incorrect !", res.warnings)

    def test_number_validation(self):
        ed = sample_editor()
        number = next(p for p in ed.params if p.kind == "number" and p.spec["name"] != "DSZ")
        for bad in ("abc", "1.5", "99999"):
            inputs = ed.initial_inputs()
            inputs[number.uid] = bad
            with self.assertRaises(L.EditError):
                ed.collect(ed.vin_text, ed.bt_text, inputs)

    def test_dsz_temperature(self):
        ed = sample_editor()
        dsz = next(p for p in ed.params if p.spec["name"] == "DSZ")
        inputs = ed.initial_inputs()
        inputs[dsz.uid] = "5,5"                 # comma accepted like the French original
        new = ed.collect(ed.vin_text, ed.bt_text, inputs).changed["2108"]
        pos = (int(dsz.spec["pos"]) - 4) * 2
        self.assertEqual(new[pos:pos + 2], "5B")             # (5.5-3)*2 + 86
        again = L.ParamEditor(DB, {**SAMPLE, "2108": new})
        self.assertEqual(next(p for p in again.params if p.spec["name"] == "DSZ").text, "5.5")

    def test_short_zone_is_marked_unsupported_not_a_crash(self):
        values = dict(SAMPLE)
        values["2100"] = "07"
        ed = L.ParamEditor(DB, values)
        zone = next(z for z in ed.zones if z.code == "2100")
        self.assertTrue(any(p.kind == "unsupported" for p in zone.params))

    def test_language_switch(self):
        fr = sample_editor(lang="fr")
        en = sample_editor(lang="en")
        self.assertEqual(len(fr.params), len(en.params))
        self.assertNotEqual([p.label for p in fr.params], [p.label for p in en.params])


# ---------------------------------------------------------------------------
# Calibration files
# ---------------------------------------------------------------------------

def make_cal(tmp, key="D91C", broken=None, end=True):
    lines = ["S00600004844521B",
             "S1100000" + key + "0000" + "1122" + "33445566" + "778899" + "AABBCCDDEEFF00"]
    for i in range(3):
        data = bytes(range(i, i + 16)).hex().upper()
        lines.append("S2" + "14" + "%06X" % (0x1000 + i * 16) + data + "00")
    data = bytes(range(40, 48)).hex().upper()
    lines.append("S3" + "10" + "%08X" % 0x80000000 + data + "00")
    if broken:
        lines.insert(broken, "S5030004F6")
    if end:
        lines.append("S804000000FB")
    path = os.path.join(tmp, "test.cal")
    with open(path, "w", newline="") as fh:
        fh.write("\r\n".join(lines) + "\r\n")
    return path


class CalibrationFileTests(unittest.TestCase):
    def test_parse(self):
        with tempfile.TemporaryDirectory() as tmp:
            cal = L.load_calibration(make_cal(tmp), L.NAC_KEY)
        self.assertEqual(len(cal.frames), 4)
        self.assertEqual(cal.frames[0][0], "001000")
        self.assertEqual(cal.frames[3][0], "80000000")
        self.assertEqual(cal.name, "test.cal")

    def test_rejections(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(L.CalibrationError):
                L.load_calibration(make_cal(tmp, key="F107"), L.NAC_KEY)     # wrong unit
            with self.assertRaises(L.CalibrationError):
                L.load_calibration(make_cal(tmp, broken=3), L.NAC_KEY)       # stray record
            with self.assertRaises(L.CalibrationError):
                L.load_calibration(make_cal(tmp, end=False), L.NAC_KEY)      # no S8


# ---------------------------------------------------------------------------
# Engine against the simulated unit
# ---------------------------------------------------------------------------

class EngineTests(unittest.TestCase):
    def test_connect_waits_for_arduino_reset_then_pings(self):
        rig = Rig()
        rig.engine.connected()
        self.assertEqual(rig.sent, [])
        self.assertEqual(rig.timers[0][0], L.ARDUINO_BOOT_DELAY_MS)
        rig.pump()
        self.assertEqual(rig.sent, ["00"])
        self.assertTrue(rig.engine.view.enabled["nac"])

    def test_disconnect_drops_pending_actions(self):
        rig = Rig()
        rig.engine.connected()
        rig.engine.disconnected()
        rig.pump()
        self.assertEqual(rig.sent, [])
        self.assertFalse(any(rig.engine.view.enabled.values()))

    def test_identify_nac(self):
        rig = Rig()
        rig.identify()
        e = rig.engine
        self.assertEqual(rig.sent[1:], [">764:664", "1003", "22F0FE", "22F080", "22F18C"])
        self.assertEqual((e.ecu_type, e.ecu_key), ("nac", "D91C"))
        self.assertEqual(e.view.calibration_id, "current Calibration: 9612345680")
        for name in ("read", "calibration", "send", "restore"):
            self.assertTrue(e.view.enabled[name], name)

    def test_identify_rcc(self):
        rig = Rig(serial="2D" + SAMPLE_SERIAL[2:], key=L.RCC_KEY)
        rig.identify()
        self.assertEqual((rig.engine.ecu_type, rig.engine.ecu_key), ("rcc", "F107"))

    def test_read_all_zones_with_retry_rules(self):
        rig = Rig()
        rig.identify()
        known = [k for k in DB.zone_keys if k in SAMPLE]
        missing = [k for k in DB.zone_keys if k not in SAMPLE]
        self.assertTrue(missing)
        rig.sent.clear()
        rig.engine.read_parameters()
        rig.pump()
        e = rig.engine
        self.assertEqual(e.nac_values, {k: SAMPLE[k] for k in known})
        retried = next(k for k in missing if k not in L.ZONES_NOT_RETRIED)
        self.assertEqual(rig.sent.count("22" + retried), 5)       # 1 + 4 retries
        for k in missing:
            if k in L.ZONES_NOT_RETRIED:
                self.assertEqual(rig.sent.count("22" + k), 1)
        self.assertFalse(e.is_nac_reading)
        for name in ("params", "backup", "restore", "read", "calibration"):
            self.assertTrue(e.view.enabled[name], name)
        self.assertEqual(e.view.progress_value, e.view.progress_max)

    def test_write_flow(self):
        rig = Rig()
        rig.identify()
        ed = sample_editor()
        inputs = ed.initial_inputs()
        flip = [p for p in ed.params if p.kind == "check"][:1] + \
               [p for p in ed.params if p.kind == "check" and p.zone != ed.params[0].zone][:1]
        for p in flip:
            inputs[p.uid] = not p.checked
        result = ed.collect(ed.vin_text, "NEWNAME", inputs)
        self.assertGreaterEqual(len(result.changed), 2)
        rig.sent.clear()
        rig.engine.begin_write(result.changed)
        rig.pump()
        e = rig.engine
        self.assertEqual(rig.sent[0], "1003")
        self.assertEqual(rig.sent[1], "2703")
        self.assertTrue(rig.sent[2].startswith("2704"))
        self.assertEqual(rig.ecu.writes[-1][0], "2901")           # traceability zone last
        self.assertEqual(rig.ecu.writes[-1][1], "FD000000010101")
        self.assertEqual({z: d for z, d in rig.ecu.writes[:-1]}, result.changed)
        self.assertIn("1103", rig.sent)
        self.assertEqual(rig.sent[-1], "14FFFFFF")
        self.assertEqual(e.view.status, "NAC/RCC Up !")
        self.assertTrue(e.view.enabled["nac"])
        self.assertFalse(e.is_nac_unlocked)

    def test_write_error_is_reported_and_stops(self):
        rig = Rig()
        rig.identify()
        zones = [k for k in SAMPLE if k in DB.zones and k not in L.SPECIAL_ZONES][:3]
        rig.ecu.fail_write_zone = zones[1]
        rig.engine.begin_write({z: SAMPLE[z] for z in zones})
        rig.pump()
        e = rig.engine
        self.assertIn("Writing Error", e.view.status)
        self.assertEqual([w[0] for w in rig.ecu.writes], [zones[0]])
        self.assertNotIn("1103", rig.sent)

    def test_wrong_key_does_not_unlock(self):
        rig = Rig(key="0000")
        rig.identify()
        rig.engine.begin_write({"2100": "0741"})
        rig.pump()
        self.assertEqual(rig.ecu.writes, [])
        self.assertTrue(rig.ecu.commands[-1].startswith("2704"))

    def test_unlock_failure_without_known_unit(self):
        rig = Rig()
        rig.engine.on_line("6703" + SEED)          # ecu_key never identified
        self.assertIn("Unlocking failed", rig.engine.view.status)
        self.assertEqual(rig.sent, [])

    def test_cancel_during_read(self):
        rig = Rig()
        rig.identify()
        rig.engine.read_parameters()
        rig.engine.on_line(rig.replies.popleft())  # first zone answered
        rig.engine.cancel()
        rig.timers.clear()
        rig.engine.on_line("62" + "2101" + "00")
        self.assertTrue(any("OPERATION CANCELED" in m for m in rig.logs))
        self.assertTrue(rig.engine.view.enabled["read"])

    def test_calibration_flash_sequence(self):
        rig = Rig()
        rig.identify()
        with tempfile.TemporaryDirectory() as tmp:
            cal = L.load_calibration(make_cal(tmp), rig.engine.ecu_key)
        rig.sent.clear()
        rig.engine.start_calibration(cal)
        rig.pump()
        key = L.seed_key(SEED, L.NAC_KEY)
        expected = ["1001", "1002", "2701", "2702" + key, "3101FF0081F05A", "3103FF00",
                    "3481110000"]
        self.assertEqual(rig.sent[:len(expected)], expected)
        n = len(cal.frames)
        data_frames = rig.sent[len(expected):len(expected) + n]
        for i, (frame, (addr, data)) in enumerate(zip(data_frames, cal.frames), start=1):
            body = "36" + "%02X" % i + addr + "%02X" % (len(data) // 2) + data
            self.assertEqual(frame, body + L.calibration_hash(body))
        tail = rig.sent[len(expected) + n:]
        self.assertEqual(tail[:5], ["37", "3101FF04", "3103FF04", "3483110000",
                                     L.build_zi_frame(cal.second_line)])
        self.assertEqual(tail[5:], ["37", "1103", "14FFFFFF"])
        self.assertEqual(rig.ecu.bad_frames, 0)
        self.assertEqual(len(rig.ecu.frames), n)
        self.assertEqual(rig.engine.view.status, "NAC/RCC Up !")

    def test_progress_reaches_the_end_of_flash(self):
        rig = Rig()
        rig.identify()
        with tempfile.TemporaryDirectory() as tmp:
            cal = L.load_calibration(make_cal(tmp), L.NAC_KEY)
        rig.engine.start_calibration(cal)
        rig.pump()
        self.assertIn("Flash autocontrol OK", "".join(rig.logs))


# ---------------------------------------------------------------------------
# Serial reader (pyserial replaced by a scripted fake)
# ---------------------------------------------------------------------------

class SerialLinkTests(unittest.TestCase):
    def setUp(self):
        class SerialException(Exception):
            pass
        script = [b"00", b"00\r\n62F0", b"FE123456\r\n\r\n", b""]
        outer = self

        class FakeSerial:
            def __init__(self):
                self.is_open = False
                self.written = []
                self.script = deque(script)
                self.in_waiting = 0

            def open(self):
                self.is_open = True

            def close(self):
                self.is_open = False

            def read(self, n):
                if self.script:
                    return self.script.popleft()
                time.sleep(0.01)
                raise SerialException("device unplugged")

            def write(self, data):
                self.written.append(data)

        fake = types.ModuleType("serial")
        fake.Serial = FakeSerial
        fake.SerialException = SerialException
        fake.EIGHTBITS, fake.PARITY_NONE, fake.STOPBITS_ONE = 8, "N", 1
        self._saved = sys.modules.get("serial")
        sys.modules["serial"] = fake
        outer.fake = fake

    def tearDown(self):
        if self._saved is None:
            sys.modules.pop("serial", None)
        else:
            sys.modules["serial"] = self._saved

    def test_lines_are_reassembled_and_errors_reported(self):
        link = L.SerialLink("COM9")
        link.open()
        events = []
        deadline = time.time() + 2
        while time.time() < deadline and not any(k == "error" for k, _ in events):
            try:
                events.append(link.events.get(timeout=0.1))
            except Exception:
                pass
        link.write_line("22F0FE")
        link.close()
        self.assertEqual(events[0], ("line", "0000\r"))
        self.assertEqual(events[1], ("line", "62F0FE123456\r"))
        self.assertEqual(events[2], ("line", "\r"))
        self.assertEqual(events[-1][0], "error")
        self.assertEqual(link._serial.written, [b"22F0FE\n"])


if __name__ == "__main__":
    unittest.main()

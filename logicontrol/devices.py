"""High level wrappers for HID++ features used by Logi Control."""
import struct
from .hidpp import HIDPPError, u16, s16

# ReprogControls V4 flag bits
F_MSE, F_FNTOG, F_HOTKEY, F_FKEY, F_REPROG, F_DIVERT, F_PDIVERT, F_VIRTUAL = (1 << i for i in range(8))
AF_RAWXY = 0x01

MOUSE_CONTROLS = {
    0x0050: "לחצן שמאלי", 0x0051: "לחצן ימני", 0x0052: "לחצן אמצעי (גלגלת)",
    0x0053: "אחורה", 0x0056: "קדימה", 0x00C3: "לחצן מחוות (אגודל)",
    0x00C4: "לחצן מתחת לגלגלת (SmartShift)", 0x01A0: "משטח האגודל (Haptic Sense)",
    0x00D7: "לחצן וירטואלי",
}
KEYBOARD_CONTROLS = {
    0x00C7: "F1 · בהירות מסך −", 0x00C8: "F2 · בהירות מסך +", 0x00E2: "F3", 0x00E3: "F4",
    0x0103: "F5", 0x0108: "F6", 0x011C: "F7", 0x00E4: "F8 · שיר קודם", 0x00E5: "F9 · נגן/השהה",
    0x00E6: "F10 · שיר הבא", 0x00E7: "F11 · השתק", 0x00E8: "F12 · עוצמה −", 0x00E9: "עוצמה +",
    0x000A: "מחשבון", 0x010A: "מקש מיוחד (0x10A)", 0x00EA: "מקש מיוחד (0xEA)", 0x006F: "נעילת מסך",
    0x00D1: "Easy-Switch 1", 0x00D2: "Easy-Switch 2", 0x00D3: "Easy-Switch 3", 0x00DE: "מקש 0xDE",
}
DISABLE_KEY_BITS = [(0x01, "Caps Lock"), (0x02, "Num Lock"), (0x04, "Scroll Lock"),
                    (0x08, "Insert"), (0x10, "מקש Windows / Super")]


class LogiDevice:
    """Wraps a hidpp.Device and caches capabilities."""

    def __init__(self, dev, name, pid):
        self.dev = dev
        self.name = name
        self.pid = pid
        self.dev.enumerate_features()
        self.kind = "mouse" if dev.has(0x2201) else ("keyboard" if dev.has(0x4521) or dev.has(0x40A3) else "other")
        self.caps = {}
        self.controls = []
        self._probe()

    # ---------------- capability probing ----------------
    def _probe(self):
        d = self.dev
        c = self.caps
        if d.has(0x2201):
            r = d.call(0x2201, 1, 0)
            vals, i, step = [], 1, None
            while i + 1 < len(r):
                v = u16(r, i)
                if v == 0:
                    break
                if v >> 13 == 0b111:
                    step = v & 0x1FFF
                else:
                    vals.append(v)
                i += 2
            if step and len(vals) >= 2:
                c["dpi"] = {"min": vals[0], "max": vals[-1], "step": step}
            else:
                c["dpi"] = {"list": vals, "min": min(vals), "max": max(vals), "step": 50}
            r = d.call(0x2201, 2, 0)
            c["dpi"]["default"] = u16(r, 3) or u16(r, 1)
        if d.has(0x2111):
            r = d.call(0x2111, 0)
            c["smartshift"] = {"enhanced": True, "torque": bool(r[0] & 1),
                               "default_threshold": r[1], "default_torque": r[2]}
        elif d.has(0x2110):
            c["smartshift"] = {"enhanced": False, "torque": False, "default_threshold": 10, "default_torque": 0}
        if d.has(0x2121):
            r = d.call(0x2121, 0)
            c["hires"] = {"multiplier": r[0], "invert": bool(r[1] & 0x04) or True}
        if d.has(0x2150):
            r = d.call(0x2150, 0)
            c["thumbwheel"] = {"native_res": u16(r, 0), "diverted_res": u16(r, 2)}
        if d.has(0x19B0):
            c["haptic"] = {}
        if d.has(0x19C0):
            r = d.call(0x19C0, 1, 0)
            c["force"] = {"default": u16(r, 2), "max": u16(r, 4), "min": u16(r, 6)}
        if d.has(0x1004) or d.has(0x1000):
            c["battery"] = True
        if d.has(0x1814):
            r = d.call(0x1814, 0)
            c["hosts"] = {"count": r[0], "current": r[1]}
        if d.has(0x1982):
            r = d.call(0x1982, 0)
            r2 = d.call(0x1982, 2)
            c["backlight"] = {"supported": r[2], "levels": r2[0] or 8}
        if d.has(0x40A3) or d.has(0x40A0):
            c["fn_inversion"] = True
        if d.has(0x4521):
            mask = d.call(0x4521, 0)[0]
            c["disable_keys"] = [{"bit": b, "name": n} for b, n in DISABLE_KEY_BITS if mask & b]
        if d.has(0x1B04):
            names = MOUSE_CONTROLS if self.kind == "mouse" else KEYBOARD_CONTROLS
            n = d.call(0x1B04, 0)[0]
            for i in range(n):
                r = d.call(0x1B04, 1, i)
                cid = u16(r)
                flags, addf = r[4], r[8]
                self.controls.append({
                    "cid": cid, "tid": u16(r, 2), "flags": flags, "aflags": addf,
                    "divertable": bool(flags & F_DIVERT), "rawxy": bool(addf & AF_RAWXY),
                    "name": names.get(cid, f"מקש 0x{cid:04X}"),
                })

    # ---------------- reading state ----------------
    def battery(self):
        d = self.dev
        try:
            if d.has(0x1004):
                r = d.call(0x1004, 1)
                return {"percent": r[0], "level": r[1], "charging": r[2] in (1, 2, 3), "full": r[2] == 3}
            if d.has(0x1000):
                r = d.call(0x1000, 0)
                return {"percent": r[0], "level": 0, "charging": r[2] in (1, 2, 3), "full": r[2] == 3}
        except HIDPPError:
            pass
        return None

    def read_state(self):
        """Current hardware values (used to seed the GUI)."""
        d, s = self.dev, {}
        try:
            if d.has(0x2201):
                s["dpi"] = u16(d.call(0x2201, 2, 0), 1)
            if d.has(0x2111):
                r = d.call(0x2111, 1)
                s["smartshift"] = {"wheel": r[0], "threshold": r[1], "torque": r[2]}
            elif d.has(0x2110):
                r = d.call(0x2110, 0)
                s["smartshift"] = {"wheel": r[0], "threshold": r[1], "torque": 0}
            if d.has(0x2121):
                m = d.call(0x2121, 1)[0]
                s["hires"] = bool(m & 2)
                s["invert"] = bool(m & 4)
            if d.has(0x2150):
                r = d.call(0x2150, 1)
                s["thumb_invert"] = bool(r[1])
            if d.has(0x19B0):
                r = d.call(0x19B0, 1)
                s["haptic"] = {"enabled": bool(r[0]), "level": r[1]}
            if d.has(0x19C0):
                s["force"] = u16(d.call(0x19C0, 2, 0))
            if d.has(0x1814):
                s["host"] = d.call(0x1814, 0)[1]
            if d.has(0x1982):
                r = d.call(0x1982, 0)
                en, opt, sup, eff, lvl, dho, dhi, dpow = struct.unpack("<BBBHBHHH", r[:12])
                s["backlight"] = {"enabled": bool(en), "mode": (opt >> 3) & 3, "level": lvl,
                                  "hands_out": dho, "hands_in": dhi, "powered": dpow}
            if d.has(0x40A3):
                s["fn_inversion"] = bool(d.call(0x40A3, 0, 0xFF)[1])
            elif d.has(0x40A0):
                s["fn_inversion"] = bool(d.call(0x40A0, 0)[0] & 1)
            if d.has(0x4521):
                mask = d.call(0x4521, 1)[0]
                s["disabled_keys"] = [b for b, _ in DISABLE_KEY_BITS if mask & b]
        except HIDPPError as e:
            s["error"] = str(e)
        return s

    # ---------------- writing ----------------
    def set_dpi(self, dpi):
        dpi = int(dpi)
        self.dev.call(0x2201, 3, 0, dpi >> 8, dpi & 0xFF)

    def set_smartshift(self, mode, threshold=None, torque=None):
        """mode: 'auto' (ratchet that disengages on fast spin), 'ratchet', 'free'."""
        thr = max(1, min(50, int(threshold or 10)))
        tq = max(1, min(100, int(torque or 0))) if torque else 0
        if mode == "free":
            wheel, auto = 1, 0
        elif mode == "ratchet":
            wheel, auto = 2, 0xFF
        else:
            wheel, auto = 2, thr
        if self.dev.has(0x2111):
            self.dev.call(0x2111, 2, wheel, auto, tq if self.caps["smartshift"]["torque"] else 0)
        else:
            self.dev.call(0x2110, 1, wheel, auto, 0)

    def toggle_ratchet(self):
        """Flip between free-spin and ratchet (like the hardware button)."""
        fid = 0x2111 if self.dev.has(0x2111) else 0x2110
        cur = self.dev.call(fid, 1 if fid == 0x2111 else 0)[0]
        new = 1 if cur == 2 else 2
        self.dev.call(fid, 2 if fid == 0x2111 else 1, new, 0, 0)

    def set_wheel_mode(self, divert, hires, invert):
        m = (1 if divert else 0) | (2 if hires else 0) | (4 if invert else 0)
        self.dev.call(0x2121, 2, m)

    def set_thumbwheel(self, divert, invert):
        self.dev.call(0x2150, 2, 1 if divert else 0, 1 if invert else 0)

    def set_haptic(self, enabled, level):
        self.dev.call(0x19B0, 2, 1 if enabled else 0, max(0, min(100, int(level))))

    def play_haptic(self, waveform):
        self.dev.call(0x19B0, 4, int(waveform) & 0xFF)

    def set_force(self, value):
        v = int(value)
        self.dev.call(0x19C0, 3, 0, v >> 8, v & 0xFF)

    def set_host(self, host):
        # device will disconnect; no reply expected
        idx = self.dev.feature_index(0x1814)
        self.dev._write(idx, 1, [host])

    def set_backlight(self, enabled, mode, level, hands_out, hands_in, powered):
        r = self.dev.call(0x1982, 0)
        opt = r[1]
        opt = (opt & 0x07) | ((int(mode) & 3) << 3)
        data = struct.pack("<BBBBHHH", 1 if enabled else 0, opt, 0xFF, int(level) if int(mode) == 3 else 0,
                           int(hands_out), int(hands_in), int(powered))
        self.dev.call(0x1982, 1, *data)

    def set_fn_inversion(self, on):
        if self.dev.has(0x40A3):
            self.dev.call(0x40A3, 1, 0xFF, 1 if on else 0)
        else:
            self.dev.call(0x40A0, 1, 1 if on else 0)

    def set_disabled_keys(self, bits):
        mask = 0
        for b in bits:
            mask |= int(b)
        self.dev.call(0x4521, 2, mask)

    def set_divert(self, cid, divert, rawxy=False):
        flags = 0x02 | (0x01 if divert else 0)
        ctrl = next((c for c in self.controls if c["cid"] == cid), None)
        if ctrl and ctrl["rawxy"]:
            flags |= 0x20 | (0x10 if (divert and rawxy) else 0)
        self.dev.call(0x1B04, 3, cid >> 8, cid & 0xFF, flags, 0, 0)

    def info(self):
        return {"name": self.name, "kind": self.kind, "pid": f"{self.pid:04x}", "path": self.dev.path,
                "caps": self.caps, "controls": self.controls}

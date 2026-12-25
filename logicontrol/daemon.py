"""Logi Control daemon: owns the HID++ devices, applies settings, executes button actions."""
import json
import os
import queue
import signal
import socket
import sys
import threading
import time
import traceback

from . import config as C
from .actions import VirtualInput, key_code, run_command
from .devices import LogiDevice
from .hidpp import Device, HIDPPError, find_logitech_hidraw, s16, u16

from evdev import ecodes as e


# Custom haptic patterns built from device waveforms (device supports 0-14).
# Steps: ("p", waveform) play, ("w", seconds) wait, ("cut",) stop whatever is playing.
# Idea: one single "tap" of the sharp pattern + ONE long "zzzz" of the ringing pattern;
# the variants differ in where the patterns are cut off.
HAPTIC_COMBOS = {
    # "sharp collision" tap + a single "zzzz" from the ringing pattern (cut before its second part)
    17: [("p", 2), ("w", 0.06), ("cut",), ("p", 14), ("w", 0.25), ("cut",)],  # C (chosen)
    15: [("p", 2), ("w", 0.06), ("cut",), ("p", 14), ("w", 0.18), ("cut",)],  # C - shorter zzz
    16: [("p", 2), ("w", 0.06), ("cut",), ("p", 14), ("w", 0.35), ("cut",)],  # C - longer zzz
}


def play_waveform(ld, wave, level=60):
    steps = HAPTIC_COMBOS.get(wave)
    if not steps:
        ld.play_haptic(wave)
        return
    try:
        for st in steps:
            if st[0] == "p":
                ld.play_haptic(st[1])
            elif st[0] == "w":
                time.sleep(st[1])
            elif st[0] == "cut":
                ld.set_haptic(False, level)
                ld.set_haptic(True, level)
    finally:
        ld.set_haptic(True, level)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


class Handler:
    """Runtime state for one connected device."""

    def __init__(self, mgr, ld):
        self.mgr = mgr
        self.ld = ld
        self.dev = ld.dev
        self.cfg = {}
        self.pressed = set()
        self.held = {}  # cid -> action being held (keys/mouse)
        self.gest = {}  # cid -> {"dx","dy","fired"}
        self.diverted = set()
        self.wheel_diverted = False
        self.thumb_diverted = False
        self.wheel_rem = 0.0
        self.thumb_rem = 0.0
        self.thumb_acc = 0.0
        self.learn = False
        self.dpi_cycle_idx = 0
        self.battery = None
        self.battery_ts = 0
        self._buzz_busy = False
        self._buzz_last = 0.0
        self.thumb_override = None  # runtime mode set by the toggle button (survives GUI saves)
        self.thumb_cfg_action = None
        self.dev.event_handler = self.on_event

    @property
    def name(self):
        return self.ld.name

    # ---------------- applying configuration ----------------
    def apply(self, cfg):
        self.cfg = cfg or {}
        c, ld, caps = self.cfg, self.ld, self.ld.caps
        errors = []

        def attempt(label, fn, *a):
            try:
                fn(*a)
            except Exception as ex:
                errors.append(f"{label}: {ex}")

        if "dpi" in caps and "dpi" in c:
            attempt("dpi", ld.set_dpi, c["dpi"])
        if "smartshift" in caps and "smartshift" in c:
            ss = c["smartshift"]
            attempt("smartshift", ld.set_smartshift, ss.get("mode", "auto"), ss.get("threshold", 10), ss.get("torque"))
        if "hires" in caps and any(k in c for k in ("hires", "invert", "scroll_speed")):
            speed = float(c.get("scroll_speed", 1.0))
            self.wheel_diverted = abs(speed - 1.0) > 0.01
            hires = c.get("hires", True)
            invert = c.get("invert", False)
            attempt("wheel", ld.set_wheel_mode, self.wheel_diverted, hires, invert and not self.wheel_diverted)
        if "thumbwheel" in caps and "thumbwheel" in c:
            tw = c.get("thumbwheel", {})
            cfg_action = tw.get("action", "hscroll")
            if cfg_action != self.thumb_cfg_action:
                self.thumb_override = None  # action was changed in the GUI -> that wins
            self.thumb_cfg_action = cfg_action
            action = self.thumb_override or cfg_action
            self.thumb_diverted = action != "hscroll" or abs(float(tw.get("speed", 1.0)) - 1.0) > 0.01
            attempt("thumbwheel", ld.set_thumbwheel, self.thumb_diverted, tw.get("invert", False) and not self.thumb_diverted)
        if "haptic" in caps and "haptic" in c:
            attempt("haptic", ld.set_haptic, c["haptic"].get("enabled", True), c["haptic"].get("level", 60))
        if "force" in caps and "force" in c:
            attempt("force", ld.set_force, c["force"])
        if "backlight" in caps and "backlight" in c:
            b = c["backlight"]
            attempt("backlight", ld.set_backlight, b.get("enabled", True), b.get("mode", 1), b.get("level", 4),
                    b.get("hands_out", 6), b.get("hands_in", 6), b.get("powered", 60))
        if "fn_inversion" in caps and "fn_inversion" in c:
            attempt("fn", ld.set_fn_inversion, c["fn_inversion"])
        if "disable_keys" in caps and "disabled_keys" in c:
            attempt("disable_keys", ld.set_disabled_keys, c["disabled_keys"])
        self.apply_diversion(errors)
        if errors:
            log(self.name, "apply errors:", errors)
        else:
            log(self.name, "settings applied")
        return errors

    def button_action(self, cid):
        return (self.cfg.get("buttons") or {}).get(C.cid_key(cid))

    def apply_diversion(self, errors=None):
        self.release_all()
        want = {}
        for ctrl in self.ld.controls:
            if not ctrl["divertable"]:
                continue
            cid = ctrl["cid"]
            if self.learn:
                want[cid] = (True, False)
                continue
            act = self.button_action(cid)
            t = (act or {}).get("type", "default")
            if t == "default":
                want[cid] = (False, False)
            else:
                want[cid] = (True, t == "gestures")
        for cid, (div, raw) in want.items():
            if div or cid in self.diverted:
                try:
                    self.ld.set_divert(cid, div, raw)
                    if div:
                        self.diverted.add(cid)
                    else:
                        self.diverted.discard(cid)
                except Exception as ex:
                    if errors is not None:
                        errors.append(f"divert 0x{cid:x}: {ex}")

    def restore(self):
        """Undo all diversions (used when daemon exits)."""
        self.release_all()
        for cid in list(self.diverted):
            try:
                self.ld.set_divert(cid, False)
            except Exception:
                pass
        try:
            if self.wheel_diverted:
                self.ld.set_wheel_mode(False, self.cfg.get("hires", True), self.cfg.get("invert", False))
            if self.thumb_diverted:
                self.ld.set_thumbwheel(False, self.cfg.get("thumbwheel", {}).get("invert", False))
        except Exception:
            pass

    def release_all(self):
        vin = self.mgr.vin
        for cid, act in list(self.held.items()):
            self._release_action(act)
        self.held.clear()
        self.pressed.clear()
        self.gest.clear()

    # ---------------- event handling (reader thread) ----------------
    def on_event(self, fid, ev, data):
        if fid == 0x1B04 and ev == 0:
            now = {u16(data, i) for i in range(0, 8, 2)} - {0}
            for cid in now - self.pressed:
                self.on_press(cid)
            for cid in self.pressed - now:
                self.on_release(cid)
            self.pressed = now
        elif fid == 0x1B04 and ev == 1:
            self.on_rawxy(s16(data, 0), s16(data, 2))
        elif fid == 0x2121 and ev == 0 and self.wheel_diverted:
            self.on_wheel(data)
        elif fid == 0x2150 and ev == 0 and self.thumb_diverted:
            self.on_thumb(s16(data, 0))
        elif fid == 0x1D4B and ev == 0:
            log(self.name, "wireless status event", data[:3].hex(), "-> reapply")
            self.mgr.work(lambda: (time.sleep(0.5), self.apply(self.mgr.device_cfg(self.name))))
        elif fid == 0x2111 and ev == 0:
            pass

    def on_press(self, cid):
        log(self.name, f"press 0x{cid:04x}")
        self.mgr.broadcast({"event": "press", "device": self.name, "cid": cid})
        if self.learn:
            return
        act = self.button_action(cid) or {}
        t = act.get("type")
        if cid == 0x01A0 and t not in (None, "default"):
            self.buzz("panel")  # haptic "click" feel for the Haptic Sense panel
        elif t not in (None, "gestures", "none", "default"):
            self.buzz("buttons")
        if t == "gestures":
            self.gest[cid] = {"dx": 0, "dy": 0, "fired": False}
        elif t in ("keys", "mouse"):
            self._press_action(act)
            self.held[cid] = act
        elif t == "command":
            run_command(act.get("command", ""))
        elif t == "internal":
            self.internal(act.get("name"), True)
            if act.get("name") == "sniper":
                self.held[cid] = act

    def on_release(self, cid):
        log(self.name, f"release 0x{cid:04x}")
        self.mgr.broadcast({"event": "release", "device": self.name, "cid": cid})
        if self.learn:
            return
        if cid in self.held:
            self._release_action(self.held.pop(cid))
        g = self.gest.pop(cid, None)
        if g is not None and not g["fired"]:
            act = self.button_action(cid) or {}
            thr = int(act.get("threshold", 50))
            dx, dy = g["dx"], g["dy"]
            if max(abs(dx), abs(dy)) < thr:
                d = "click"
            elif abs(dx) > abs(dy):
                d = "right" if dx > 0 else "left"
            else:
                d = "down" if dy > 0 else "up"
            strict = int((act.get("thresholds") or {}).get(d, 0) or 0)
            if d == "click" and strict and max(abs(dx), abs(dy)) > strict:
                log(self.name, f"click with movement ({max(abs(dx), abs(dy))} > {strict}) - ignored")
                return
            if d != "click" and strict and max(abs(dx), abs(dy)) < strict:
                log(self.name, f"gesture {d} too weak ({max(abs(dx), abs(dy))} < {strict}) - ignored")
                return
            log(self.name, f"gesture {d} dx={dx} dy={dy}")
            ga = (act.get("gestures") or {}).get(d)
            if ga and ga.get("type") not in (None, "none"):
                self.buzz("gestures")
            self.tap_action(ga)

    def buzz(self, kind):
        """Haptic pulse (MX Master 4). kind: 'gestures' or 'buttons'."""
        if "haptic" not in self.ld.caps:
            return
        h = self.cfg.get("haptic", {})
        if not h.get("enabled", True):
            return
        if not self.cfg.get("haptic_on_" + kind, kind in ("gestures", "panel", "toggle")):
            return
        # never queue up pulses: at most one in flight, and a minimum gap between them
        now = time.time()
        if self._buzz_busy or now - self._buzz_last < 0.35:
            return
        self._buzz_busy = True
        self._buzz_last = now
        wave = int(self.cfg.get("haptic_waveform", 0))

        def job():
            try:
                play_waveform(self.ld, wave, int(h.get("level", 60)))
            finally:
                self._buzz_busy = False
        self.mgr.work(job)

    def on_rawxy(self, dx, dy):
        for cid, g in self.gest.items():
            g["dx"] += dx
            g["dy"] += dy
            act = self.button_action(cid) or {}
            repeat = set(act.get("repeat") or [])
            if not repeat:
                continue
            thr = int(act.get("threshold", 50))
            gestures = act.get("gestures") or {}
            # continuous gestures fire every `thr` units along the dominant axis
            while True:
                ax, ay = abs(g["dx"]), abs(g["dy"])
                if max(ax, ay) < thr:
                    break
                if ax > ay:
                    d = "right" if g["dx"] > 0 else "left"
                    g["dx"] -= thr if g["dx"] > 0 else -thr
                else:
                    d = "down" if g["dy"] > 0 else "up"
                    g["dy"] -= thr if g["dy"] > 0 else -thr
                if d in repeat:
                    if not g["fired"]:
                        self.buzz("gestures")  # one pulse per gesture, not per step
                    self.tap_action(gestures.get(d))
                    g["fired"] = True
                elif not g["fired"]:
                    # non-repeating direction: leave accumulation for release decision
                    if ax > ay:
                        g["dx"] += thr if d == "right" else -thr
                    else:
                        g["dy"] += thr if d == "down" else -thr
                    break

    def on_wheel(self, data):
        flags = data[0]
        delta = s16(data, 1)
        mult = self.ld.caps["hires"]["multiplier"] or 15
        hires_mode = bool(flags & 0x10) or self.cfg.get("hires", True)
        units = delta * (120.0 / mult if hires_mode else 120.0)
        speed = float(self.cfg.get("scroll_speed", 1.0))
        if self.cfg.get("invert"):
            units = -units
        val = units * speed + self.wheel_rem
        out = int(val)
        self.wheel_rem = val - out
        if out:
            self.mgr.vin.scroll(hires_v=out)

    def on_thumb(self, rotation):
        tw = self.cfg.get("thumbwheel", {})
        if tw.get("invert"):
            rotation = -rotation
        speed = float(tw.get("speed", 1.0))
        action = self.thumb_override or tw.get("action", "hscroll")
        native = self.ld.caps["thumbwheel"]["native_res"] or 20
        div = self.ld.caps["thumbwheel"]["diverted_res"] or 120
        if action == "hscroll":
            val = rotation * (120.0 * native / div) * speed + self.thumb_rem
            out = int(val)
            self.thumb_rem = val - out
            if out:
                self.mgr.vin.scroll(hires_h=out)
            return
        if action == "none":
            return
        step = div / (6.0 if action == "tabs" else 10.0)  # steps per full rotation at speed 1
        self.thumb_acc += rotation * speed
        while abs(self.thumb_acc) >= step:
            pos = self.thumb_acc > 0
            self.thumb_acc -= step if pos else -step
            vin = self.mgr.vin
            if action == "volume":
                vin.tap(["KEY_VOLUMEUP" if pos else "KEY_VOLUMEDOWN"])
            elif action == "brightness":
                vin.tap(["KEY_BRIGHTNESSUP" if pos else "KEY_BRIGHTNESSDOWN"])
            elif action == "tabs":
                vin.tap(["KEY_LEFTCTRL", "KEY_PAGEDOWN" if pos else "KEY_PAGEUP"])
            elif action == "workspaces":
                vin.tap(["KEY_LEFTCTRL", "KEY_LEFTALT", "KEY_RIGHT" if pos else "KEY_LEFT"])
            elif action == "zoom":
                vin.keys_down(["KEY_LEFTCTRL"])
                vin.scroll(hires_v=120 if pos else -120)
                vin.keys_up(["KEY_LEFTCTRL"])

    # ---------------- action execution ----------------
    def _press_action(self, act):
        vin = self.mgr.vin
        if act.get("type") == "keys":
            vin.keys_down(act.get("keys") or [])
        elif act.get("type") == "mouse":
            c = key_code(act.get("button", "BTN_LEFT"))
            if c is not None:
                vin.key(c, 1)

    def _release_action(self, act):
        vin = self.mgr.vin
        t = act.get("type")
        if t == "keys":
            vin.keys_up(act.get("keys") or [])
        elif t == "mouse":
            c = key_code(act.get("button", "BTN_LEFT"))
            if c is not None:
                vin.key(c, 0)
        elif t == "internal" and act.get("name") == "sniper":
            self.internal("sniper", False)

    def tap_action(self, act):
        if not act:
            return
        t = act.get("type")
        if t in ("keys", "mouse"):
            self._press_action(act)
            self._release_action(act)
        elif t == "command":
            run_command(act.get("command", ""))
        elif t == "internal":
            self.internal(act.get("name"), True)

    def internal(self, name, down):
        ld = self.ld

        def job():
            try:
                if name == "toggle_ratchet" and down:
                    ld.toggle_ratchet()
                elif name == "toggle_thumb" and down:
                    tw = self.cfg.get("thumbwheel", {})
                    cur = self.thumb_override or tw.get("action", "hscroll")
                    new = "hscroll" if cur == "tabs" else "tabs"
                    self.thumb_override = new
                    self.thumb_acc = 0.0
                    self.thumb_diverted = new != "hscroll" or abs(float(tw.get("speed", 1.0)) - 1.0) > 0.01
                    ld.set_thumbwheel(self.thumb_diverted, tw.get("invert", False) and not self.thumb_diverted)
                    log(self.name, "thumbwheel mode ->", new)
                    self.buzz("toggle")
                elif name == "cycle_dpi" and down:
                    cyc = self.cfg.get("dpi_cycle") or [800, 1600, 3200]
                    self.dpi_cycle_idx = (self.dpi_cycle_idx + 1) % len(cyc)
                    ld.set_dpi(cyc[self.dpi_cycle_idx])
                elif name == "sniper":
                    ld.set_dpi(self.cfg.get("sniper_dpi", 400) if down else self.cfg.get("dpi", 1000))
            except HIDPPError as ex:
                log("internal action failed:", ex)
        self.mgr.work(job)

    # ---------------- status ----------------
    def get_battery(self):
        if time.time() - self.battery_ts > 30:
            self.battery = self.ld.battery()
            self.battery_ts = time.time()
        return self.battery

    def status(self):
        d = self.ld.info()
        d["battery"] = self.get_battery()
        d["state"] = self.ld.read_state()
        d["learn"] = self.learn
        return d


class Manager:
    def __init__(self):
        self.vin = VirtualInput()
        self.handlers = {}  # path -> Handler
        self.cfg = C.load()
        self.cfg_mtime = self._mtime()
        self.jobs = queue.Queue()
        self.subscribers = []
        self.sub_lock = threading.Lock()
        self.failed = {}  # path -> last attempt time
        self.running = True

    def _mtime(self):
        try:
            return os.stat(C.CONFIG_PATH).st_mtime
        except OSError:
            return 0

    def persist(self):
        """Save runtime config changes (e.g. toggles) without triggering a reload."""
        C.save(self.cfg)
        self.cfg_mtime = self._mtime()

    def device_cfg(self, name):
        return self.cfg.get("devices", {}).get(name, {})

    def work(self, fn):
        self.jobs.put(fn)

    def worker(self):
        while self.running:
            fn = self.jobs.get()
            try:
                fn()
            except Exception:
                traceback.print_exc()

    def broadcast(self, msg):
        data = (json.dumps(msg) + "\n").encode()
        with self.sub_lock:
            for s in list(self.subscribers):
                try:
                    s.sendall(data)
                except OSError:
                    self.subscribers.remove(s)

    # ---------------- device discovery ----------------
    def scan(self):
        present = {p: (n, pid) for p, n, pid in find_logitech_hidraw()}
        for path, h in list(self.handlers.items()):
            if path not in present or h.dev.closed:
                log("device removed:", h.name, path)
                h.dev.close()
                del self.handlers[path]
        for path, (hname, pid) in present.items():
            if path in self.handlers:
                continue
            if time.time() - self.failed.get(path, 0) < 5:
                continue
            dev = None
            try:
                dev = Device(path)
                dev.ping()
                name = dev.name()
                ld = LogiDevice(dev, name, pid)
                h = Handler(self, ld)
                dev.start_reader()
                self.handlers[path] = h
                log("device added:", name, ld.kind, path)
                h.apply(self.device_cfg(name))
                self.failed.pop(path, None)
            except Exception as ex:
                log("cannot open", path, hname, ex)
                self.failed[path] = time.time()
                if dev:
                    dev.close()

    def reload(self):
        self.cfg = C.load()
        self.cfg_mtime = self._mtime()
        res = {}
        for h in list(self.handlers.values()):
            res[h.name] = h.apply(self.device_cfg(h.name))
        return res

    def find(self, name):
        for h in self.handlers.values():
            if h.name == name:
                return h
        return None

    # ---------------- socket API ----------------
    def handle_client(self, conn):
        f = conn.makefile("rb")
        try:
            for line in f:
                try:
                    req = json.loads(line)
                except ValueError:
                    continue
                cmd = req.get("cmd")
                resp = {"ok": True}
                try:
                    if cmd == "status":
                        resp["devices"] = [h.status() for h in list(self.handlers.values())]
                    elif cmd == "reload":
                        resp["errors"] = self.reload()
                    elif cmd == "subscribe":
                        with self.sub_lock:
                            self.subscribers.append(conn)
                    elif cmd == "learn":
                        h = self.find(req["device"])
                        if h:
                            h.learn = bool(req.get("on"))
                            h.apply_diversion()
                    elif cmd == "haptic_test":
                        h = self.find(req["device"])
                        if h:
                            play_waveform(h.ld, int(req.get("waveform", 0)),
                                          int(h.cfg.get("haptic", {}).get("level", 60)))
                    elif cmd == "set_host":
                        h = self.find(req["device"])
                        if h:
                            h.ld.set_host(int(req["host"]))
                    else:
                        resp = {"ok": False, "error": f"unknown command {cmd}"}
                except Exception as ex:
                    resp = {"ok": False, "error": str(ex)}
                conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode())
        except OSError:
            pass
        finally:
            with self.sub_lock:
                if conn in self.subscribers:
                    self.subscribers.remove(conn)
            # leaving learn mode if GUI vanished is handled by GUI explicitly; be safe:
            try:
                conn.close()
            except OSError:
                pass

    def serve(self):
        try:
            os.unlink(C.SOCKET_PATH)
        except OSError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(C.SOCKET_PATH)
        os.chmod(C.SOCKET_PATH, 0o600)
        srv.listen(8)
        while self.running:
            conn, _ = srv.accept()
            threading.Thread(target=self.handle_client, args=(conn,), daemon=True).start()

    def shutdown(self, signum=None, frame=None):
        log("shutting down (signal %s), restoring devices" % signum)
        self.running = False
        for h in list(self.handlers.values()):
            h.restore()
            h.dev.close()
        self.vin.close()
        try:
            os.unlink(C.SOCKET_PATH)
        except OSError:
            pass
        os._exit(0)

    def run(self):
        signal.signal(signal.SIGTERM, self.shutdown)
        signal.signal(signal.SIGINT, self.shutdown)
        threading.Thread(target=self.worker, daemon=True).start()
        threading.Thread(target=self.serve, daemon=True).start()
        log("Logi Control daemon started")
        while self.running:
            try:
                self.scan()
                if self._mtime() != self.cfg_mtime:
                    log("config changed on disk -> reload")
                    self.reload()
            except Exception:
                traceback.print_exc()
            time.sleep(2)


def main():
    Manager().run()


if __name__ == "__main__":
    main()

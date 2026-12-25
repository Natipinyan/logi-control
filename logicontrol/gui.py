"""Logi Control GUI (GTK4 / libadwaita)."""
import copy
import json
import socket
import subprocess
import sys
import threading

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

from evdev import ecodes as e  # noqa: E402

from . import config as C  # noqa: E402
from .actions import GESTURE_DIRS, PRESET_BY_ID, PRESETS, THUMB_ACTIONS, preset_id_for  # noqa: E402

APP_ID = "io.github.logicontrol.LogiControl"

MOD_NAMES = {"KEY_LEFTCTRL": "Ctrl", "KEY_RIGHTCTRL": "Ctrl", "KEY_LEFTALT": "Alt", "KEY_RIGHTALT": "AltGr",
             "KEY_LEFTSHIFT": "Shift", "KEY_RIGHTSHIFT": "Shift", "KEY_LEFTMETA": "Super", "KEY_RIGHTMETA": "Super"}
TOKEN_TO_KEY = {"ctrl": "KEY_LEFTCTRL", "control": "KEY_LEFTCTRL", "alt": "KEY_LEFTALT", "altgr": "KEY_RIGHTALT",
                "shift": "KEY_LEFTSHIFT", "super": "KEY_LEFTMETA", "win": "KEY_LEFTMETA", "meta": "KEY_LEFTMETA",
                "esc": "KEY_ESC", "enter": "KEY_ENTER", "del": "KEY_DELETE", "pgup": "KEY_PAGEUP",
                "pgdn": "KEY_PAGEDOWN", "print": "KEY_SYSRQ", "+": "KEY_EQUAL", "=": "KEY_EQUAL", "-": "KEY_MINUS"}


def keys_to_text(keys):
    out = []
    for k in keys or []:
        if k in MOD_NAMES:
            out.append(MOD_NAMES[k])
        else:
            out.append(k[4:].title() if k.startswith("KEY_") else k)
    return "+".join(out)


def text_to_keys(text):
    keys = []
    for tok in [t.strip() for t in text.replace(" ", "").split("+") if t.strip()]:
        low = tok.lower()
        if low in TOKEN_TO_KEY:
            keys.append(TOKEN_TO_KEY[low])
        elif tok.upper().startswith("KEY_") and tok.upper() in e.ecodes:
            keys.append(tok.upper())
        elif "KEY_" + tok.upper() in e.ecodes:
            keys.append("KEY_" + tok.upper())
        elif tok.upper().startswith("BTN_") and tok.upper() in e.ecodes:
            keys.append(tok.upper())
    return keys


def action_summary(act):
    pid = preset_id_for(act)
    if pid == "custom_keys":
        return keys_to_text(act.get("keys")) or "צירוף מקשים (ריק)"
    if pid == "command":
        return "פקודה: " + (act.get("command") or "(ריקה)")
    return PRESET_BY_ID[pid][1]


# ---------------------------------------------------------------- daemon client
class Daemon:
    def request(self, msg, timeout=8):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(C.SOCKET_PATH)
            s.sendall((json.dumps(msg) + "\n").encode())
            line = s.makefile("rb").readline()
            return json.loads(line) if line else {"ok": False, "error": "no reply"}
        finally:
            s.close()

    def subscribe(self, callback):
        def loop():
            while True:
                try:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.connect(C.SOCKET_PATH)
                    s.sendall(b'{"cmd":"subscribe"}\n')
                    for line in s.makefile("rb"):
                        try:
                            msg = json.loads(line)
                        except ValueError:
                            continue
                        if "event" in msg:
                            GLib.idle_add(callback, msg)
                except OSError:
                    pass
                import time
                time.sleep(3)
        threading.Thread(target=loop, daemon=True).start()


# ---------------------------------------------------------------- key recorder dialog
class KeyRecorder(Adw.Dialog):
    def __init__(self, on_done):
        super().__init__(title="הקלטת צירוף מקשים", content_width=420, content_height=220)
        self.on_done = on_done
        self.mods = []
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_top=24, margin_bottom=24,
                      margin_start=24, margin_end=24)
        self.label = Gtk.Label(label="לחץ על צירוף המקשים הרצוי…", css_classes=["title-2"])
        box.append(self.label)
        box.append(Gtk.Label(label="מקשי Ctrl / Alt / Shift / Super נאספים, המקש הרגיל מסיים את ההקלטה.",
                             css_classes=["dim-label"], wrap=True))
        tv.set_content(box)
        self.set_child(tv)
        ctl = Gtk.EventControllerKey()
        ctl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        ctl.connect("key-pressed", self.on_key)
        self.add_controller(ctl)

    def on_key(self, ctl, keyval, keycode, state):
        code = keycode - 8
        name = e.KEY.get(code)
        if isinstance(name, list):
            name = name[0]
        if not name:
            return True
        if name in MOD_NAMES:
            if name not in self.mods:
                self.mods.append(name)
            self.label.set_label(keys_to_text(self.mods) + "+…")
            return True
        if name == "KEY_ESC" and not self.mods:
            self.close()
            return True
        keys = self.mods + [name]
        self.on_done(keys)
        self.close()
        return True


# ---------------------------------------------------------------- action editor
class ActionEditor:
    """Builds rows for editing one action into an Adw.ExpanderRow."""

    def __init__(self, win, expander, get_act, set_act, allow_gestures=True, allow_default=True, sub=False):
        self.win = win
        self.exp = expander
        self.get_act = get_act
        self.set_act = set_act
        self.rows = []
        ids = [p[0] for p in PRESETS]
        if not allow_gestures:
            ids.remove("gestures")
        if not allow_default:
            ids.remove("default")
        self.ids = ids
        self.combo = Adw.ComboRow(title="פעולה")
        self.combo.set_model(Gtk.StringList.new([PRESET_BY_ID[i][1] for i in ids]))
        self.combo.set_enable_search(True)
        self.combo.set_expression(Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))
        self.combo.connect("notify::selected", self.on_combo)
        if sub:
            self.root = expander  # caller places combo
        else:
            expander.add_row(self.combo)
        self.refresh(initial=True)

    def current(self):
        return self.get_act() or {"type": "default"}

    def refresh(self, initial=False):
        act = self.current()
        pid = preset_id_for(act)
        if pid not in self.ids:
            pid = self.ids[0]
        self._block = True
        self.combo.set_selected(self.ids.index(pid))
        self._block = False
        self.build_extra(pid)
        self.update_subtitle()

    def update_subtitle(self):
        if isinstance(self.exp, Adw.ExpanderRow):
            self.exp.set_subtitle(action_summary(self.current()))

    def on_combo(self, *_):
        if getattr(self, "_block", False):
            return
        pid = self.ids[self.combo.get_selected()]
        act = copy.deepcopy(PRESET_BY_ID[pid][2])
        old = self.current()
        if pid == "gestures":
            act = {"type": "gestures", "threshold": old.get("threshold", 50),
                   "gestures": old.get("gestures") or {"click": {"type": "keys", "keys": ["KEY_LEFTMETA"]}},
                   "repeat": old.get("repeat", [])}
        elif pid == "custom_keys" and old.get("type") == "keys":
            act["keys"] = old.get("keys", [])
        elif pid == "command" and old.get("type") == "command":
            act["command"] = old.get("command", "")
        self.set_act(act)
        self.build_extra(pid)
        self.update_subtitle()

    def clear_extra(self):
        for r in self.rows:
            self.exp.remove(r)
        self.rows = []

    def add(self, row):
        self.exp.add_row(row)
        self.rows.append(row)

    def build_extra(self, pid):
        self.clear_extra()
        act = self.current()
        if pid == "custom_keys":
            entry = Adw.EntryRow(title="מקשים (למשל Ctrl+Shift+T)", show_apply_button=True)
            entry.set_text(keys_to_text(act.get("keys")))

            def apply_text(row):
                a = self.current()
                a["keys"] = text_to_keys(row.get_text())
                self.set_act(a)
                row.set_text(keys_to_text(a["keys"]))
                self.update_subtitle()
            entry.connect("apply", apply_text)
            rec = Gtk.Button(icon_name="media-record-symbolic", valign=Gtk.Align.CENTER, tooltip_text="הקלט",
                             css_classes=["flat"])

            def record(_b):
                def done(keys):
                    a = self.current()
                    a["keys"] = keys
                    self.set_act(a)
                    entry.set_text(keys_to_text(keys))
                    self.update_subtitle()
                KeyRecorder(done).present(self.win)
            rec.connect("clicked", record)
            entry.add_suffix(rec)
            self.add(entry)
        elif pid == "command":
            entry = Adw.EntryRow(title="פקודה (למשל gnome-terminal)", show_apply_button=True)
            entry.set_text(act.get("command", ""))

            def apply_cmd(row):
                a = self.current()
                a["command"] = row.get_text()
                self.set_act(a)
                self.update_subtitle()
            entry.connect("apply", apply_cmd)
            self.add(entry)
        elif pid == "gestures":
            thr = Adw.SpinRow.new_with_range(10, 400, 5)
            thr.set_title("רגישות מחווה")
            thr.set_subtitle("כמה צריך להזיז את העכבר כדי שזה ייחשב מחווה (קטן = רגיש)")
            thr.set_value(act.get("threshold", 50))

            def thr_changed(r, _p):
                a = self.current()
                a["threshold"] = int(r.get_value())
                self.set_act(a)
            thr.connect("notify::value", thr_changed)
            self.add(thr)
            for d, label in GESTURE_DIRS:
                self.add(GestureRow(self, d, label))


class GestureRow(Adw.ExpanderRow):
    def __init__(self, parent, direction, label):
        super().__init__(title=f"מחווה: {label}")
        self.parent = parent
        self.d = direction

        def get():
            return (parent.current().get("gestures") or {}).get(direction) or {"type": "none"}

        def set_(a):
            g = parent.current()
            g.setdefault("gestures", {})[direction] = a
            parent.set_act(g)
            parent.update_subtitle()
        self.editor = ActionEditor(parent.win, self, get, set_, allow_gestures=False, allow_default=False)
        if direction != "click":
            sw = Adw.SwitchRow(title="חזרה רציפה בזמן תזוזה",
                               subtitle="מתאים לעוצמת שמע / זום – הפעולה חוזרת כל עוד מזיזים")
            sw.set_active(direction in (parent.current().get("repeat") or []))

            def toggled(r, _p):
                g = parent.current()
                rep = set(g.get("repeat") or [])
                rep.add(direction) if r.get_active() else rep.discard(direction)
                g["repeat"] = sorted(rep)
                parent.set_act(g)
            sw.connect("notify::active", toggled)
            self.add_row(sw)
            st = Adw.SpinRow.new_with_range(0, 2000, 10)
            st.set_title("עוצמת תנועה נדרשת")
            st.set_subtitle("0 = כמו הרגישות הכללית. גבוה = רק תנועה חדה וארוכה תפעיל")
            st.set_value(int((parent.current().get("thresholds") or {}).get(direction, 0)))

            def strict_changed(r, _p):
                g = parent.current()
                g.setdefault("thresholds", {})[direction] = int(r.get_value())
                parent.set_act(g)
            st.connect("notify::value", strict_changed)
            self.add_row(st)


# ---------------------------------------------------------------- helpers to build rows
def scale_row(title, subtitle, lo, hi, step, value, on_change, digits=0, marks=()):
    row = Adw.ActionRow(title=title, subtitle=subtitle or "")
    sc = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, lo, hi, step)
    sc.set_hexpand(True)
    sc.set_size_request(260, -1)
    sc.set_digits(digits)
    sc.set_draw_value(True)
    sc.set_value_pos(Gtk.PositionType.LEFT)
    sc.set_value(value)
    for m in marks:
        sc.add_mark(m, Gtk.PositionType.BOTTOM, None)
    sc.connect("value-changed", lambda s: on_change(s.get_value()))
    row.add_suffix(sc)
    return row, sc


def battery_text(b):
    if not b:
        return "לא ידוע"
    t = f"{b['percent']}%"
    if b.get("charging"):
        t += " · בטעינה ⚡"
    elif b.get("level", 0) & 0x03 or b["percent"] <= 20:
        t += " · נמוכה"
    return t


def battery_icon(b):
    if not b:
        return "battery-missing-symbolic"
    p = b["percent"]
    lvl = "full" if p > 80 else "good" if p > 40 else "low" if p > 15 else "caution"
    return f"battery-{lvl}{'-charging' if b.get('charging') else ''}-symbolic"


# ---------------------------------------------------------------- main window
class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Logi Control", default_width=820, default_height=860)
        self.daemon = Daemon()
        self.cfg = C.load()
        self.devices = []
        self.cid_rows = {}  # (device, cid) -> row
        self._save_src = None

        self.toast = Adw.ToastOverlay()
        self.tv = Adw.ToolbarView()
        self.header = Adw.HeaderBar()
        self.stack = Adw.ViewStack()
        self.switcher = Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        self.header.set_title_widget(self.switcher)
        refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="רענן")
        refresh.connect("clicked", lambda *_: self.load())
        self.header.pack_end(refresh)
        self.tv.add_top_bar(self.header)
        self.bottom = Adw.ViewSwitcherBar(stack=self.stack)
        self.tv.add_bottom_bar(self.bottom)
        self.toast.set_child(self.tv)
        self.set_content(self.toast)
        self.show_loading()
        self.load()
        self.daemon.subscribe(self.on_daemon_event)

    # ------------- loading -------------
    def show_loading(self):
        sp = Adw.StatusPage(title="מתחבר להתקנים…")
        sp.set_child(Adw.Spinner(width_request=48, height_request=48, halign=Gtk.Align.CENTER))
        self.tv.set_content(sp)

    def load(self):
        def work():
            try:
                r = self.daemon.request({"cmd": "status"})
            except OSError as ex:
                r = {"ok": False, "error": str(ex), "nodaemon": True}
            GLib.idle_add(self.on_status, r)
        threading.Thread(target=work, daemon=True).start()

    def on_status(self, r):
        if not r.get("ok"):
            sp = Adw.StatusPage(title="שירות הרקע לא פועל", icon_name="dialog-warning-symbolic",
                                description="Logi Control צריך את שירות הרקע (logi-control.service) כדי לדבר עם העכבר והמקלדת.")
            b = Gtk.Button(label="הפעל שירות", halign=Gtk.Align.CENTER, css_classes=["pill", "suggested-action"])

            def start(_b):
                subprocess.run(["systemctl", "--user", "start", "logi-control.service"])
                self.show_loading()
                GLib.timeout_add_seconds(12, lambda: (self.load(), False)[1])
            b.connect("clicked", start)
            sp.set_child(b)
            self.tv.set_content(sp)
            return
        self.devices = r["devices"]
        if not self.devices:
            self.tv.set_content(Adw.StatusPage(title="לא נמצאו התקני Logitech", icon_name="input-mouse-symbolic",
                                               description="ודא שהעכבר והמקלדת דולקים ומחוברים ב-Bluetooth, ולחץ רענן."))
            return
        # rebuild stack
        while (child := self.stack.get_first_child()) is not None:
            self.stack.remove(child)
        self.cid_rows = {}
        for d in sorted(self.devices, key=lambda d: d["kind"] != "mouse"):
            dc = self.dev_cfg(d["name"])
            self.seed(d, dc)
            if d["kind"] == "mouse":
                self.stack.add_titled_with_icon(self.mouse_page(d, dc), "mouse", "עכבר", "input-mouse-symbolic")
                self.stack.add_titled_with_icon(self.buttons_page(d, dc, mouse=True), "mbuttons", "כפתורי עכבר",
                                                "input-gaming-symbolic")
            elif d["kind"] == "keyboard":
                self.stack.add_titled_with_icon(self.keyboard_page(d, dc), "keyboard", "מקלדת",
                                                "input-keyboard-symbolic")
                self.stack.add_titled_with_icon(self.buttons_page(d, dc, mouse=False), "kkeys", "מקשי מקלדת",
                                                "preferences-desktop-keyboard-shortcuts-symbolic")
        self.tv.set_content(self.stack)

    # ------------- config helpers -------------
    def dev_cfg(self, name):
        return self.cfg.setdefault("devices", {}).setdefault(name, {})

    def seed(self, d, dc):
        """Fill missing config values from current hardware state."""
        s, caps = d.get("state", {}), d["caps"]
        if "dpi" in caps:
            dc.setdefault("dpi", s.get("dpi", caps["dpi"].get("default", 1000)))
            dc.setdefault("sniper_dpi", 400)
            dc.setdefault("dpi_cycle", [800, 1600, 3200])
        if "smartshift" in caps and "smartshift" not in dc:
            ss = s.get("smartshift", {})
            thr = ss.get("threshold", 10)
            mode = "free" if ss.get("wheel") == 1 else ("ratchet" if thr == 255 else "auto")
            dc["smartshift"] = {"mode": mode, "threshold": thr if 0 < thr <= 50 else caps["smartshift"]["default_threshold"],
                                "torque": ss.get("torque") or caps["smartshift"]["default_torque"]}
        if "hires" in caps:
            dc.setdefault("hires", s.get("hires", True))
            dc.setdefault("invert", s.get("invert", False))
            dc.setdefault("scroll_speed", 1.0)
        if "thumbwheel" in caps:
            dc.setdefault("thumbwheel", {"action": "hscroll", "speed": 1.0, "invert": s.get("thumb_invert", False)})
        if "haptic" in caps:
            dc.setdefault("haptic", s.get("haptic", {"enabled": True, "level": 60}))
        if "force" in caps:
            dc.setdefault("force", s.get("force", caps["force"]["default"]))
        if "backlight" in caps:
            dc.setdefault("backlight", s.get("backlight", {"enabled": True, "mode": 1, "level": 4,
                                                           "hands_out": 6, "hands_in": 6, "powered": 60}))
        if "fn_inversion" in caps:
            dc.setdefault("fn_inversion", s.get("fn_inversion", False))
        if "disable_keys" in caps:
            dc.setdefault("disabled_keys", s.get("disabled_keys", []))
        dc.setdefault("buttons", {})

    def changed(self):
        if self._save_src:
            GLib.source_remove(self._save_src)
        self._save_src = GLib.timeout_add(350, self.save_now)

    def save_now(self):
        self._save_src = None
        C.save(self.cfg)

        def work():
            try:
                r = self.daemon.request({"cmd": "reload"})
                errs = [f"{k}: {x}" for k, v in (r.get("errors") or {}).items() for x in v]
                if errs:
                    GLib.idle_add(self.notify, "שגיאה: " + "; ".join(errs)[:200])
            except OSError:
                GLib.idle_add(self.notify, "שירות הרקע לא זמין – ההגדרות נשמרו ויוחלו כשיעלה")
        threading.Thread(target=work, daemon=True).start()
        return False

    def notify(self, text):
        self.toast.add_toast(Adw.Toast(title=text, timeout=4))

    # ------------- shared groups -------------
    def status_group(self, d):
        g = Adw.PreferencesGroup(title=d["name"])
        b = d.get("battery")
        row = Adw.ActionRow(title="סוללה", subtitle=battery_text(b))
        row.add_prefix(Gtk.Image(icon_name=battery_icon(b)))
        if b:
            lvl = Gtk.LevelBar(min_value=0, max_value=100, value=b["percent"], valign=Gtk.Align.CENTER)
            lvl.set_size_request(160, -1)
            row.add_suffix(lvl)
        g.add(row)
        hosts = d["caps"].get("hosts")
        if hosts:
            cur = d.get("state", {}).get("host", hosts["current"])
            hr = Adw.ActionRow(title="Easy-Switch", subtitle=f"ערוץ פעיל: {cur + 1} מתוך {hosts['count']}")
            box = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER, css_classes=["linked"])
            for i in range(hosts["count"]):
                btn = Gtk.ToggleButton(label=str(i + 1), active=(i == cur))
                btn.set_tooltip_text("מעבר לערוץ זה (ההתקן יתנתק מהמחשב הזה)" if i != cur else "הערוץ הנוכחי")

                def sw(button, host=i, name=d["name"], current=cur):
                    if host == current:
                        button.set_active(True)
                        return
                    self.confirm(f"להעביר את {name} לערוץ {host + 1}? הוא יתנתק מהמחשב הזה.",
                                 lambda: self.daemon.request({"cmd": "set_host", "device": name, "host": host}),
                                 on_cancel=lambda: button.set_active(False))
                btn.connect("clicked", sw)
                box.append(btn)
            hr.add_suffix(box)
            g.add(hr)
        return g

    def confirm(self, text, on_ok, on_cancel=None):
        dlg = Adw.AlertDialog(heading="אישור", body=text)
        dlg.add_response("cancel", "ביטול")
        dlg.add_response("ok", "המשך")
        dlg.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)

        def resp(_d, r):
            if r == "ok":
                threading.Thread(target=on_ok, daemon=True).start()
            elif on_cancel:
                on_cancel()
        dlg.connect("response", resp)
        dlg.present(self)

    # ------------- mouse page -------------
    def mouse_page(self, d, dc):
        caps = d["caps"]
        page = Adw.PreferencesPage()
        page.add(self.status_group(d))

        if "dpi" in caps:
            g = Adw.PreferencesGroup(title="מהירות סמן", description="DPI – כמה הסמן זז ביחס לתנועת העכבר")
            dp = caps["dpi"]
            row, sc = scale_row("DPI", f"{dp['min']}–{dp['max']}", dp["min"], dp["max"], dp["step"], dc["dpi"],
                                lambda v: (dc.__setitem__("dpi", int(round(v / dp["step"]) * dp["step"])), self.changed()),
                                marks=(800, 1600, 3200, 4000))
            g.add(row)
            for v in (800, 1000, 1600, 2400, 3200):
                pass
            quick = Adw.ActionRow(title="ערכים מהירים")
            qb = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER, css_classes=["linked"])
            for v in (400, 800, 1000, 1600, 2400, 3200, 4000):
                b = Gtk.Button(label=str(v))
                b.connect("clicked", lambda _b, v=v: sc.set_value(v))
                qb.append(b)
            quick.add_suffix(qb)
            g.add(quick)
            sn = Adw.SpinRow.new_with_range(dp["min"], dp["max"], dp["step"])
            sn.set_title("DPI במצב Sniper")
            sn.set_subtitle("ה-DPI בזמן שמחזיקים כפתור שמוגדר כ-Sniper")
            sn.set_value(dc.get("sniper_dpi", 400))
            sn.connect("notify::value", lambda r, _p: (dc.__setitem__("sniper_dpi", int(r.get_value())), self.changed()))
            g.add(sn)
            cyc = Adw.EntryRow(title="ערכי מחזור DPI (מופרדים בפסיק)", show_apply_button=True)
            cyc.set_text(", ".join(str(x) for x in dc.get("dpi_cycle", [])))

            def cyc_apply(r):
                try:
                    vals = [int(x) for x in r.get_text().replace(" ", "").split(",") if x]
                    dc["dpi_cycle"] = [max(dp["min"], min(dp["max"], v)) for v in vals] or [800, 1600, 3200]
                    self.changed()
                except ValueError:
                    self.notify("ערכים לא תקינים")
            cyc.connect("apply", cyc_apply)
            g.add(cyc)
            page.add(g)

        if "smartshift" in caps or "hires" in caps:
            g = Adw.PreferencesGroup(title="גלגלת ראשית")
            if "smartshift" in caps:
                ss = dc["smartshift"]
                modes = [("auto", "SmartShift – אוטומטי (קליקים, ומסתובבת חופשי כשמגלגלים מהר)"),
                         ("ratchet", "קליקים תמיד"), ("free", "גלילה חופשית תמיד")]
                mrow = Adw.ComboRow(title="מצב גלגלת")
                mrow.set_model(Gtk.StringList.new([m[1] for m in modes]))
                mrow.set_selected([m[0] for m in modes].index(ss.get("mode", "auto")))
                g.add(mrow)
                thr, _ = scale_row("רגישות SmartShift", "כמה מהר צריך לגלגל כדי לעבור לגלילה חופשית (נמוך = קל יותר)",
                                   1, 50, 1, ss.get("threshold", 10),
                                   lambda v: (ss.__setitem__("threshold", int(v)), self.changed()))
                g.add(thr)
                thr.set_sensitive(ss.get("mode") == "auto")

                def mode_changed(r, _p):
                    ss["mode"] = modes[r.get_selected()][0]
                    thr.set_sensitive(ss["mode"] == "auto")
                    self.changed()
                mrow.connect("notify::selected", mode_changed)
                if caps["smartshift"].get("torque"):
                    tq, _ = scale_row("כוח הקליקים", "כמה \"כבדים\" הקליקים של הגלגלת", 1, 100, 1, ss.get("torque", 75),
                                      lambda v: (ss.__setitem__("torque", int(v)), self.changed()))
                    g.add(tq)
            if "hires" in caps:
                sp, _ = scale_row("מהירות גלילה", "1.0 = רגיל. מעל 1 = מהיר יותר", 0.25, 6.0, 0.05,
                                  dc.get("scroll_speed", 1.0),
                                  lambda v: (dc.__setitem__("scroll_speed", round(v, 2)), self.changed()),
                                  digits=2, marks=(1.0, 2.0, 3.0, 4.0, 5.0))
                g.add(sp)
                hr = Adw.SwitchRow(title="גלילה ברזולוציה גבוהה (חלקה)",
                                   subtitle="גלילה חלקה בפיקסלים במקום קפיצות של שורות")
                hr.set_active(dc.get("hires", True))
                hr.connect("notify::active", lambda r, _p: (dc.__setitem__("hires", r.get_active()), self.changed()))
                g.add(hr)
                inv = Adw.SwitchRow(title="היפוך כיוון גלילה (Natural scrolling)")
                inv.set_active(dc.get("invert", False))
                inv.connect("notify::active", lambda r, _p: (dc.__setitem__("invert", r.get_active()), self.changed()))
                g.add(inv)
            page.add(g)

        if "thumbwheel" in caps:
            tw = dc["thumbwheel"]
            g = Adw.PreferencesGroup(title="גלגלת אגודל")
            arow = Adw.ComboRow(title="פעולה")
            arow.set_model(Gtk.StringList.new([a[1] for a in THUMB_ACTIONS]))
            ids = [a[0] for a in THUMB_ACTIONS]
            arow.set_selected(ids.index(tw.get("action", "hscroll")) if tw.get("action", "hscroll") in ids else 0)
            arow.connect("notify::selected", lambda r, _p: (tw.__setitem__("action", ids[r.get_selected()]), self.changed()))
            g.add(arow)
            sp, _ = scale_row("מהירות", "1.0 = רגיל", 0.25, 6.0, 0.05, tw.get("speed", 1.0),
                              lambda v: (tw.__setitem__("speed", round(v, 2)), self.changed()), digits=2, marks=(1.0, 2.0, 3.0))
            g.add(sp)
            inv = Adw.SwitchRow(title="היפוך כיוון")
            inv.set_active(tw.get("invert", False))
            inv.connect("notify::active", lambda r, _p: (tw.__setitem__("invert", r.get_active()), self.changed()))
            g.add(inv)
            page.add(g)

        if "haptic" in caps or "force" in caps:
            g = Adw.PreferencesGroup(title="משוב הפטי ומשטח האגודל")
            if "haptic" in caps:
                h = dc["haptic"]
                en = Adw.SwitchRow(title="משוב הפטי (רטט)")
                en.set_active(h.get("enabled", True))
                g.add(en)
                lv, lsc = scale_row("עוצמת רטט", None, 0, 100, 1, h.get("level", 60),
                                    lambda v: (h.__setitem__("level", int(v)), self.changed()), marks=(25, 50, 75))
                lv.set_sensitive(h.get("enabled", True))
                g.add(lv)

                def en_changed(r, _p):
                    h["enabled"] = r.get_active()
                    lv.set_sensitive(h["enabled"])
                    self.changed()
                en.connect("notify::active", en_changed)
                waves = ["חד", "רך", "התנגשות חדה", "התנגשות רכה", "עדין", "לחישה", "התראה שמחה", "התראה כועסת",
                         "הושלם", "ריבוע", "גל", "זיקוקים", "עצבני", "דפיקה", "צלצול", "טאפ + זזז (קצר יותר)", "טאפ + זזז (ארוך יותר)", "טאפ + זזז ✓"]
                wrow = Adw.ComboRow(title="דפוס רטט")
                wrow.set_model(Gtk.StringList.new([f"{i + 1}. {w}" for i, w in enumerate(waves)]))
                wrow.set_selected(min(int(dc.get("haptic_waveform", 0)), len(waves) - 1))
                test = Gtk.Button(icon_name="media-playback-start-symbolic", valign=Gtk.Align.CENTER,
                                  tooltip_text="נסה", css_classes=["flat"])

                def play(*_):
                    w = wrow.get_selected()
                    threading.Thread(target=lambda: self.daemon.request(
                        {"cmd": "haptic_test", "device": d["name"], "waveform": w}), daemon=True).start()
                test.connect("clicked", play)
                wrow.add_suffix(test)

                def wave_changed(r, _p):
                    dc["haptic_waveform"] = r.get_selected()
                    self.changed()
                    play()
                wrow.connect("notify::selected", wave_changed)
                g.add(wrow)
                for key, title, default in (("haptic_on_gestures", "רטט כשמחווה מזוהה", True),
                                            ("haptic_on_buttons", "רטט בכל לחיצה על כפתור ממופה", False)):
                    sr = Adw.SwitchRow(title=title)
                    sr.set_active(dc.get(key, default))
                    sr.connect("notify::active", lambda r, _p, k=key: (dc.__setitem__(k, r.get_active()), self.changed()))
                    g.add(sr)
            if "force" in caps:
                f = caps["force"]
                lo, hi = f["min"], f["max"]
                # show as percent of sensitivity: low force = high sensitivity
                pct = round(100 * (hi - dc["force"]) / (hi - lo))
                fr, _ = scale_row("רגישות משטח האגודל", "כמה חזק צריך ללחוץ (גבוה = לחיצה קלה יותר)", 0, 100, 1, pct,
                                  lambda v: (dc.__setitem__("force", int(hi - (hi - lo) * v / 100)), self.changed()),
                                  marks=(round(100 * (hi - f["default"]) / (hi - lo)),))
                g.add(fr)
            page.add(g)
        return page

    # ------------- keyboard page -------------
    def keyboard_page(self, d, dc):
        caps = d["caps"]
        page = Adw.PreferencesPage()
        page.add(self.status_group(d))

        if "fn_inversion" in caps:
            g = Adw.PreferencesGroup(title="מקשי F")
            fr = Adw.SwitchRow(title="פעולות מיוחדות כברירת מחדל",
                               subtitle="פועל: F1–F12 מפעילים מדיה/בהירות, ו-Fn+F למקשי F רגילים. כבוי: להפך.")
            fr.set_active(dc.get("fn_inversion", False))
            fr.connect("notify::active", lambda r, _p: (dc.__setitem__("fn_inversion", r.get_active()), self.changed()))
            g.add(fr)
            page.add(g)

        if "backlight" in caps:
            b = dc["backlight"]
            g = Adw.PreferencesGroup(title="תאורת מקלדת")
            en = Adw.SwitchRow(title="תאורה")
            en.set_active(b.get("enabled", True))
            g.add(en)
            modes = [(1, "אוטומטית לפי אור החדר"), (3, "ידנית")]
            mrow = Adw.ComboRow(title="מצב")
            mrow.set_model(Gtk.StringList.new([m[1] for m in modes]))
            mrow.set_selected(1 if b.get("mode") == 3 else 0)
            g.add(mrow)
            levels = caps["backlight"].get("levels", 8)
            lv, _ = scale_row("עוצמה", "במצב ידני", 0, levels - 1, 1, b.get("level", 4),
                              lambda v: (b.__setitem__("level", int(v)), self.changed()))
            g.add(lv)
            timeouts = []
            for key, title, sub in (("hands_out", "כיבוי כשהידיים רחוקות", "שניות עד שהתאורה דועכת כשאין ידיים מעל המקלדת"),
                                    ("hands_in", "כיבוי כשהידיים מעל המקלדת", "שניות ללא הקלדה כשהידיים קרובות"),
                                    ("powered", "כיבוי בזמן טעינה", "שניות עד כיבוי כשהמקלדת מחוברת לחשמל")):
                sr = Adw.SpinRow.new_with_range(5, 3600, 5)
                sr.set_title(title)
                sr.set_subtitle(sub)
                sr.set_value(b.get(key, 6) * 5)
                sr.connect("notify::value", lambda r, _p, k=key: (b.__setitem__(k, int(r.get_value() // 5)), self.changed()))
                g.add(sr)
                timeouts.append(sr)

            def sens():
                on = b.get("enabled", True)
                mrow.set_sensitive(on)
                lv.set_sensitive(on and b.get("mode") == 3)
                for t in timeouts:
                    t.set_sensitive(on)

            def en_changed(r, _p):
                b["enabled"] = r.get_active()
                sens()
                self.changed()

            def mode_changed(r, _p):
                b["mode"] = modes[r.get_selected()][0]
                sens()
                self.changed()
            en.connect("notify::active", en_changed)
            mrow.connect("notify::selected", mode_changed)
            sens()
            page.add(g)

        if "disable_keys" in caps:
            g = Adw.PreferencesGroup(title="נטרול מקשים", description="מקשים שמסומנים כאן לא יעבדו בכלל")
            for k in caps["disable_keys"]:
                sr = Adw.SwitchRow(title=k["name"])
                sr.set_active(k["bit"] in dc.get("disabled_keys", []))

                def t(r, _p, bit=k["bit"]):
                    s = set(dc.get("disabled_keys", []))
                    s.add(bit) if r.get_active() else s.discard(bit)
                    dc["disabled_keys"] = sorted(s)
                    self.changed()
                sr.connect("notify::active", t)
                g.add(sr)
            page.add(g)
        return page

    # ------------- buttons / keys page -------------
    def buttons_page(self, d, dc, mouse):
        page = Adw.PreferencesPage()
        btns = dc.setdefault("buttons", {})
        ctrls = [c for c in d["controls"] if c["divertable"] and c["cid"] not in (0x0050, 0x00D7)]
        g = Adw.PreferencesGroup(
            title="כפתורים" if mouse else "מקשים",
            description=("בחר מה כל כפתור עושה. כפתורים עם ‎\"מחוות\"‎: מחזיקים ומזיזים את העכבר לכיוון."
                         if mouse else "מיפוי מחדש של מקשי הפונקציה והמדיה. השמות של חלק מהמקשים משוערים – "
                                       "הפעל \"זיהוי מקשים\" ולחץ על מקש כדי לראות איזו שורה מסומנת."))
        if not mouse:
            learn = Gtk.ToggleButton(label="זיהוי מקשים", valign=Gtk.Align.CENTER)

            def toggle_learn(b):
                on = b.get_active()
                threading.Thread(target=lambda: self.daemon.request({"cmd": "learn", "device": d["name"], "on": on}),
                                 daemon=True).start()
                if on:
                    self.notify("מצב זיהוי: המקשים לא מבצעים פעולה עד שתכבה את המצב")
            learn.connect("toggled", toggle_learn)
            self.connect("close-request", lambda *_: (learn.get_active() and self.daemon.request(
                {"cmd": "learn", "device": d["name"], "on": False}), False)[1])
            g.set_header_suffix(learn)
        for c in ctrls:
            key = C.cid_key(c["cid"])
            exp = Adw.ExpanderRow(title=c["name"])
            exp.add_prefix(Gtk.Image(icon_name="input-mouse-symbolic" if mouse else "input-keyboard-symbolic"))

            def get(k=key):
                return btns.get(k)

            def set_(a, k=key):
                btns[k] = a
                self.changed()
            ActionEditor(self, exp, get, set_, allow_gestures=mouse and c["rawxy"])
            self.cid_rows[(d["name"], c["cid"])] = exp
            g.add(exp)
        page.add(g)
        if mouse:
            tip = Adw.PreferencesGroup()
            tip.add(Adw.ActionRow(title="הלחצן השמאלי לא ניתן לשינוי כדי שלא תינעל מחוץ למחשב.",
                                  css_classes=["dim-label"]))
            page.add(tip)
        return page

    def on_daemon_event(self, msg):
        row = self.cid_rows.get((msg.get("device"), msg.get("cid")))
        if row is None:
            return False
        if msg["event"] == "press":
            row.add_css_class("pressed-flash")
        else:
            GLib.timeout_add(250, lambda: (row.remove_css_class("pressed-flash"), False)[1])
        return False


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)

    def do_activate(self):
        win = self.props.active_window
        if not win:
            css = Gtk.CssProvider()
            css.load_from_string(".pressed-flash { background-color: alpha(@accent_bg_color, 0.35); }")
            Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css,
                                                      Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            win = Window(self)
        win.present()


def main():
    Gtk.Widget.set_default_direction(Gtk.TextDirection.RTL)
    App().run(sys.argv)


if __name__ == "__main__":
    main()

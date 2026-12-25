"""Action definitions + virtual input output via uinput."""
import os
import shlex
import subprocess
import threading

from evdev import UInput, ecodes as e

# ---- presets shown in the GUI: id -> (label, action) ----
PRESETS = [
    ("default", "ברירת מחדל (התנהגות מקורית)", {"type": "default"}),
    ("none", "ללא (מנוטרל)", {"type": "none"}),
    ("gestures", "מחוות (החזק והזז)", {"type": "gestures"}),
    ("left", "קליק שמאלי", {"type": "mouse", "button": "BTN_LEFT"}),
    ("right", "קליק ימני", {"type": "mouse", "button": "BTN_RIGHT"}),
    ("middle", "קליק אמצעי", {"type": "mouse", "button": "BTN_MIDDLE"}),
    ("back", "אחורה", {"type": "mouse", "button": "BTN_SIDE"}),
    ("forward", "קדימה", {"type": "mouse", "button": "BTN_EXTRA"}),
    ("overview", "תצוגת חלונות (Overview)", {"type": "keys", "keys": ["KEY_LEFTMETA"]}),
    ("appgrid", "רשת אפליקציות", {"type": "keys", "keys": ["KEY_LEFTMETA", "KEY_A"]}),
    ("ws_left", "שולחן עבודה שמאלה", {"type": "keys", "keys": ["KEY_LEFTCTRL", "KEY_LEFTALT", "KEY_LEFT"]}),
    ("ws_right", "שולחן עבודה ימינה", {"type": "keys", "keys": ["KEY_LEFTCTRL", "KEY_LEFTALT", "KEY_RIGHT"]}),
    ("show_desktop", "הצג שולחן עבודה", {"type": "keys", "keys": ["KEY_LEFTMETA", "KEY_D"]}),
    ("notifications", "מרכז התראות", {"type": "keys", "keys": ["KEY_LEFTMETA", "KEY_V"]}),
    ("lock", "נעילת מסך", {"type": "keys", "keys": ["KEY_LEFTMETA", "KEY_L"]}),
    ("close_window", "סגירת חלון", {"type": "keys", "keys": ["KEY_LEFTALT", "KEY_F4"]}),
    ("maximize", "הגדלת חלון", {"type": "keys", "keys": ["KEY_LEFTMETA", "KEY_UP"]}),
    ("minimize", "מזעור חלון", {"type": "keys", "keys": ["KEY_LEFTMETA", "KEY_H"]}),
    ("screenshot", "צילום מסך", {"type": "keys", "keys": ["KEY_SYSRQ"]}),
    ("copy", "העתק", {"type": "keys", "keys": ["KEY_LEFTCTRL", "KEY_C"]}),
    ("paste", "הדבק", {"type": "keys", "keys": ["KEY_LEFTCTRL", "KEY_V"]}),
    ("cut", "גזור", {"type": "keys", "keys": ["KEY_LEFTCTRL", "KEY_X"]}),
    ("undo", "בטל", {"type": "keys", "keys": ["KEY_LEFTCTRL", "KEY_Z"]}),
    ("redo", "בצע שוב", {"type": "keys", "keys": ["KEY_LEFTCTRL", "KEY_LEFTSHIFT", "KEY_Z"]}),
    ("tab_next", "לשונית הבאה", {"type": "keys", "keys": ["KEY_LEFTCTRL", "KEY_PAGEDOWN"]}),
    ("tab_prev", "לשונית קודמת", {"type": "keys", "keys": ["KEY_LEFTCTRL", "KEY_PAGEUP"]}),
    ("tab_close", "סגירת לשונית", {"type": "keys", "keys": ["KEY_LEFTCTRL", "KEY_W"]}),
    ("zoom_in", "הגדלה (זום +)", {"type": "keys", "keys": ["KEY_LEFTCTRL", "KEY_EQUAL"]}),
    ("zoom_out", "הקטנה (זום −)", {"type": "keys", "keys": ["KEY_LEFTCTRL", "KEY_MINUS"]}),
    ("vol_up", "הגברת עוצמה", {"type": "keys", "keys": ["KEY_VOLUMEUP"]}),
    ("vol_down", "הנמכת עוצמה", {"type": "keys", "keys": ["KEY_VOLUMEDOWN"]}),
    ("mute", "השתקה", {"type": "keys", "keys": ["KEY_MUTE"]}),
    ("mic_mute", "השתקת מיקרופון", {"type": "keys", "keys": ["KEY_MICMUTE"]}),
    ("play", "נגן / השהה", {"type": "keys", "keys": ["KEY_PLAYPAUSE"]}),
    ("next", "שיר הבא", {"type": "keys", "keys": ["KEY_NEXTSONG"]}),
    ("prev", "שיר קודם", {"type": "keys", "keys": ["KEY_PREVIOUSSONG"]}),
    ("bright_up", "בהירות מסך +", {"type": "keys", "keys": ["KEY_BRIGHTNESSUP"]}),
    ("bright_down", "בהירות מסך −", {"type": "keys", "keys": ["KEY_BRIGHTNESSDOWN"]}),
    ("calculator", "מחשבון", {"type": "keys", "keys": ["KEY_CALC"]}),
    ("emoji", "בוחר אימוג'י", {"type": "keys", "keys": ["KEY_LEFTCTRL", "KEY_DOT"]}),
    ("toggle_ratchet", "החלף גלגלת: קליקים ↔ חופשית", {"type": "internal", "name": "toggle_ratchet"}),
    ("toggle_thumb", "החלף גלגלת אגודל: גלילה אופקית ↔ לשוניות", {"type": "internal", "name": "toggle_thumb"}),
    ("cycle_dpi", "מחזור DPI", {"type": "internal", "name": "cycle_dpi"}),
    ("sniper", "DPI איטי בזמן לחיצה (Sniper)", {"type": "internal", "name": "sniper"}),
    ("custom_keys", "צירוף מקשים מותאם…", {"type": "keys", "keys": []}),
    ("command", "הרצת פקודה…", {"type": "command", "command": ""}),
]
PRESET_BY_ID = {p[0]: p for p in PRESETS}
GESTURE_DIRS = [("click", "לחיצה בלי תזוזה"), ("up", "למעלה"), ("down", "למטה"),
                ("left", "שמאלה"), ("right", "ימינה")]
THUMB_ACTIONS = [("hscroll", "גלילה אופקית"), ("volume", "עוצמת שמע"), ("zoom", "זום (Ctrl+גלילה)"),
                 ("tabs", "מעבר בין לשוניות"), ("workspaces", "מעבר בין שולחנות עבודה"),
                 ("brightness", "בהירות מסך"), ("none", "מנוטרל")]


def preset_id_for(action):
    """Find which preset an action dict corresponds to."""
    if not action:
        return "default"
    t = action.get("type", "default")
    if t in ("default", "none", "gestures"):
        return t
    if t == "command":
        return "command"
    if t == "internal":
        return {"toggle_ratchet": "toggle_ratchet", "toggle_thumb": "toggle_thumb", "cycle_dpi": "cycle_dpi", "sniper": "sniper"}.get(action.get("name"), "default")
    for pid, _, a in PRESETS:
        if a.get("type") == t and t == "mouse" and a.get("button") == action.get("button"):
            return pid
        if a.get("type") == t and t == "keys" and a.get("keys") and a.get("keys") == action.get("keys"):
            return pid
    return "custom_keys" if t == "keys" else "default"


def key_code(name):
    if isinstance(name, int):
        return name
    v = e.ecodes.get(name)
    if v is None:
        v = e.ecodes.get("KEY_" + name.upper())
    return v


class VirtualInput:
    """Two uinput devices: a keyboard and a pointer (wheel / buttons)."""

    def __init__(self):
        keys = [v for k, v in e.ecodes.items() if k.startswith("KEY_") and isinstance(v, int) and v < 0x2ff]
        self.kbd = UInput({e.EV_KEY: sorted(set(keys))}, name="Logi Control Keyboard", vendor=0x046D, product=0xC0DE)
        self.ptr = UInput({
            e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE, e.BTN_SIDE, e.BTN_EXTRA, e.BTN_FORWARD, e.BTN_BACK],
            e.EV_REL: [e.REL_X, e.REL_Y, e.REL_WHEEL, e.REL_HWHEEL, e.REL_WHEEL_HI_RES, e.REL_HWHEEL_HI_RES],
        }, name="Logi Control Pointer", vendor=0x046D, product=0xC0DF)
        self.lock = threading.Lock()
        self._v_acc = 0
        self._h_acc = 0

    def close(self):
        for u in (self.kbd, self.ptr):
            try:
                u.close()
            except Exception:
                pass

    def key(self, code, value):
        with self.lock:
            if code in (e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE, e.BTN_SIDE, e.BTN_EXTRA, e.BTN_FORWARD, e.BTN_BACK):
                self.ptr.write(e.EV_KEY, code, value)
                self.ptr.syn()
            else:
                self.kbd.write(e.EV_KEY, code, value)
                self.kbd.syn()

    def keys_down(self, names):
        for n in names:
            c = key_code(n)
            if c is not None:
                self.key(c, 1)

    def keys_up(self, names):
        for n in reversed(names):
            c = key_code(n)
            if c is not None:
                self.key(c, 0)

    def tap(self, names):
        self.keys_down(names)
        self.keys_up(names)

    def scroll(self, hires_v=0, hires_h=0):
        """Emit hi-res scroll (120 units = one notch) plus legacy notches."""
        with self.lock:
            if hires_v:
                self.ptr.write(e.EV_REL, e.REL_WHEEL_HI_RES, int(hires_v))
                self._v_acc += hires_v
                notches = int(self._v_acc / 120)
                if notches:
                    self.ptr.write(e.EV_REL, e.REL_WHEEL, notches)
                    self._v_acc -= notches * 120
            if hires_h:
                self.ptr.write(e.EV_REL, e.REL_HWHEEL_HI_RES, int(hires_h))
                self._h_acc += hires_h
                notches = int(self._h_acc / 120)
                if notches:
                    self.ptr.write(e.EV_REL, e.REL_HWHEEL, notches)
                    self._h_acc -= notches * 120
            self.ptr.syn()


def run_command(cmd):
    if not cmd:
        return
    try:
        subprocess.Popen(cmd, shell=True, start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as ex:
        print("command failed:", ex)

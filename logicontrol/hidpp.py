"""Minimal HID++ 2.0 implementation over Linux hidraw (Bluetooth / direct devices)."""
import os
import select
import struct
import threading
import time
import glob

SHORT, LONG = 0x10, 0x11
SW_ID = 0x0A  # our software id (low nibble of function byte)

FEATURE_NAMES = {
    0x0000: "Root", 0x0001: "FeatureSet", 0x0002: "FeatureInfo", 0x0003: "FirmwareInfo",
    0x0005: "DeviceName", 0x0007: "DeviceFriendlyName", 0x0008: "KeepAlive",
    0x0020: "ConfigChange", 0x0021: "UniqueId", 0x00C2: "DFUControl", 0x00D0: "DFU",
    0x1000: "BatteryStatus", 0x1001: "BatteryVoltage", 0x1004: "UnifiedBattery",
    0x1500: "ForceSensingButton", 0x1602: "PasswordAuth", 0x1802: "DeviceReset", 0x1803: "GPIOAccess",
    0x1806: "ConfigurableDeviceProps", 0x1814: "ChangeHost", 0x1815: "HostsInfo",
    0x1817: "LightspeedPrepairing", 0x181B: "DisplayInfo",
    0x1981: "Backlight1", 0x1982: "Backlight2", 0x1983: "Backlight3", 0x1990: "Illumination",
    0x19B0: "HapticFeedback", 0x19C0: "ForceSensing",
    0x1A20: "ProximitySensor", 0x1B00: "ReprogControls", 0x1B04: "ReprogControlsV4",
    0x1BC0: "PersistentRemappableAction", 0x1C00: "PersistentRemappableActionV2",
    0x1D4B: "WirelessDeviceStatus", 0x1DF3: "EquadDJDebug", 0x1E00: "EnableHiddenFeatures",
    0x1E02: "ManageDeactivatableFeatures", 0x1E22: "SPIDirectAccess",
    0x1EB0: "TDETestOnly", 0x1F20: "ADCMeasurement",
    0x2001: "SwapLeftRightButton", 0x2005: "ButtonSwapCancel", 0x2006: "PointerAxisOrientation",
    0x2100: "VerticalScrolling", 0x2110: "SmartShift", 0x2111: "SmartShiftEnhanced",
    0x2120: "HiResScrolling", 0x2121: "HiResWheel", 0x2130: "LowResWheel", 0x2150: "Thumbwheel",
    0x2200: "MousePointer", 0x2201: "AdjustableDPI", 0x2202: "ExtendedAdjustableDPI",
    0x2205: "PointerMotionScaling", 0x2230: "SensorAngleSnapping", 0x2240: "SurfaceTuning",
    0x2250: "XYStats", 0x2251: "WheelStats",
    0x40A0: "FnInversion", 0x40A2: "FnInversionDefault", 0x40A3: "FnInversionMultiHost",
    0x4100: "Encryption", 0x4220: "LockKeyState", 0x4301: "SolarDashboard",
    0x4520: "KeyboardLayout", 0x4521: "DisableKeys", 0x4522: "DisableKeysByUsage",
    0x4530: "DualPlatform", 0x4531: "MultiPlatform", 0x4540: "KeyboardInternationalLayouts",
    0x4600: "Crown", 0x6010: "TouchpadFWItems", 0x6100: "TouchpadRawXY",
    0x8010: "GKey", 0x8020: "MKey", 0x8030: "MR", 0x8040: "BrightnessControl",
    0x8060: "ReportRate", 0x8061: "ExtendedReportRate", 0x8070: "ColorLEDEffects",
    0x8071: "RGBEffects", 0x8080: "PerKeyLighting", 0x8081: "PerKeyLightingV2",
    0x8100: "OnboardProfiles", 0x8110: "MouseButtonSpy",
}


class HIDPPError(Exception):
    pass


def find_logitech_hidraw():
    """Return list of (path, name, pid) for Logitech hidraw nodes we can open."""
    out = []
    for node in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            with open(os.path.join(node, "device", "uevent")) as f:
                ue = dict(l.strip().split("=", 1) for l in f if "=" in l)
        except OSError:
            continue
        hid_id = ue.get("HID_ID", "")
        parts = hid_id.split(":")
        if len(parts) != 3 or parts[1].upper().lstrip("0") != "46D":
            continue
        # make sure this node supports HID++ long reports
        try:
            with open(os.path.join(node, "device", "report_descriptor"), "rb") as f:
                rd = f.read()
        except OSError:
            rd = b""
        if b"\x85\x11" not in rd:  # Report ID 0x11
            continue
        path = "/dev/" + os.path.basename(node)
        out.append((path, ue.get("HID_NAME", "?"), int(parts[2], 16)))
    return out


class Device:
    """A HID++ 2.0 device reachable directly via a hidraw node (devnum 0xFF)."""

    def __init__(self, path, devnum=0xFF):
        self.path = path
        self.devnum = devnum
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        self.lock = threading.Lock()
        self.features = {}  # feature id -> index
        self.index_to_feature = {}
        self.event_handler = None  # callback(feature_id, event_no, data)
        self._pending = None  # (index, func) awaited
        self._reply = None
        self._cv = threading.Condition()
        self._reader = None
        self._stop = False
        self.closed = False

    # ---------- low level ----------
    def _write(self, index, func, params):
        payload = bytes(params)[:16].ljust(16, b"\0")
        pkt = bytes([LONG, self.devnum, index, (func << 4) | SW_ID]) + payload
        os.write(self.fd, pkt)

    def _read_raw(self, timeout):
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return None
        try:
            return os.read(self.fd, 64)
        except BlockingIOError:
            return None

    def start_reader(self):
        """Start background thread: handles replies + dispatches events."""
        if self._reader:
            return
        self._reader = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader.start()

    def _reader_loop(self):
        while not self._stop:
            try:
                pkt = self._read_raw(0.5)
            except OSError:
                self.closed = True
                with self._cv:
                    self._cv.notify_all()
                return
            if pkt:
                self._handle_packet(pkt)

    def _handle_packet(self, pkt):
        if len(pkt) < 4 or pkt[0] not in (SHORT, LONG) or pkt[1] != self.devnum:
            return False
        idx, fb = pkt[2], pkt[3]
        with self._cv:
            if self._pending is not None:
                pidx, pfunc = self._pending
                if idx == 0xFF and len(pkt) >= 6 and pkt[3] == pidx and (pkt[4] >> 4) == pfunc:
                    self._reply = HIDPPError(f"HID++ error 0x{pkt[5]:02x} (feature idx {pidx} func {pfunc})")
                    self._cv.notify_all()
                    return True
                if idx == pidx and fb == ((pfunc << 4) | SW_ID):
                    self._reply = bytes(pkt[4:])
                    self._cv.notify_all()
                    return True
        # an event (sw id 0)
        if (fb & 0x0F) == 0 and self.event_handler:
            fid = self.index_to_feature.get(idx)
            try:
                self.event_handler(fid, fb >> 4, bytes(pkt[4:]))
            except Exception as e:  # never kill the reader
                print("event handler error:", e)
        return True

    def request(self, index, func, *params, timeout=2.0, retries=2):
        with self.lock:
            for attempt in range(retries + 1):
                if self._reader:
                    with self._cv:
                        self._pending = (index, func)
                        self._reply = None
                        self._write(index, func, params)
                        end = time.time() + timeout
                        while self._reply is None and not self.closed:
                            left = end - time.time()
                            if left <= 0:
                                break
                            self._cv.wait(left)
                        rep, self._pending = self._reply, None
                else:
                    self._pending = (index, func)
                    self._reply = None
                    self._write(index, func, params)
                    end = time.time() + timeout
                    while self._reply is None:
                        left = end - time.time()
                        if left <= 0:
                            break
                        pkt = self._read_raw(left)
                        if pkt:
                            self._handle_packet(pkt)
                    rep, self._pending = self._reply, None
                if isinstance(rep, HIDPPError):
                    raise rep
                if rep is not None:
                    return rep
                if self.closed:
                    raise HIDPPError("device closed")
            raise HIDPPError(f"timeout (idx {index} func {func})")

    def close(self):
        self._stop = True
        try:
            os.close(self.fd)
        except OSError:
            pass
        self.closed = True

    # ---------- feature helpers ----------
    def feature_index(self, fid):
        if fid in self.features:
            return self.features[fid]
        rep = self.request(0x00, 0, fid >> 8, fid & 0xFF)
        idx = rep[0]
        self.features[fid] = idx if idx else None
        if idx:
            self.index_to_feature[idx] = fid
        return self.features[fid]

    def has(self, fid):
        return self.feature_index(fid) is not None

    def call(self, fid, func, *params, **kw):
        idx = self.feature_index(fid)
        if idx is None:
            raise HIDPPError(f"feature 0x{fid:04x} not supported")
        return self.request(idx, func, *params, **kw)

    def ping(self):
        rep = self.request(0x00, 1, 0, 0, 0x5A, timeout=1.0, retries=1)
        return rep[0] + rep[1] / 10.0

    def enumerate_features(self):
        fs = self.feature_index(0x0001)
        count = self.request(fs, 0)[0]
        res = []
        for i in range(1, count + 1):
            rep = self.request(fs, 1, i)
            fid = (rep[0] << 8) | rep[1]
            self.features[fid] = i
            self.index_to_feature[i] = fid
            res.append((i, fid, rep[2], rep[3] if len(rep) > 3 else 0))
        return res

    def name(self):
        cnt = self.call(0x0005, 0)[0]
        s = b""
        while len(s) < cnt:
            s += self.call(0x0005, 1, len(s))
        return s[:cnt].decode(errors="replace").rstrip("\0")


def s16(b, o=0):
    return struct.unpack_from(">h", b, o)[0]


def u16(b, o=0):
    return struct.unpack_from(">H", b, o)[0]

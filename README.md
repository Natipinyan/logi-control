# Logi Control

Configure Logitech MX mice and keyboards on Linux: a background daemon plus a GTK 4 settings app, as an alternative to Logi Options+.

Logi Control talks to the devices directly over HID++ 2.0 and does not need Logitech software. It was built for the **MX Master 4** and **MX Keys S**, connected over Bluetooth. Features are detected at runtime, so other HID++ 2.0 devices may work, but they have not been tested.

## Features

**Mouse**
- Pointer speed (DPI), a DPI cycle and a "sniper" button that lowers DPI while held
- SmartShift, ratchet or free-spin wheel mode, with adjustable sensitivity and click force
- Scroll speed, high-resolution scrolling and inverted direction
- Thumb wheel actions: horizontal scroll, volume, zoom, tabs, workspaces or screen brightness
- Button remapping to key combinations, mouse buttons, shell commands or built-in actions
- Gestures: hold a button and move the mouse up, down, left or right
- Haptic feedback strength and patterns, and thumb panel sensitivity

**Keyboard**
- Remapping of function and media keys, with an identify mode that highlights the key you press
- Backlight mode, level and timeouts
- Fn key inversion
- Disabling individual keys such as Caps Lock or Insert

**Both**
- Battery status and Easy-Switch host selection
- Settings are reapplied when a device reconnects

The interface is in Hebrew and laid out right to left.

## Requirements

- Linux with systemd and udev
- Python 3 with `evdev` and PyGObject
- GTK 4 and libadwaita 1.6 or later
- Devices connected directly over Bluetooth; USB receivers (Bolt, Unifying) are not supported

On Fedora:

```bash
sudo dnf install python3-evdev python3-gobject gtk4 libadwaita
```

## Installation

1. Run the one-time system setup:

   ```bash
   sudo ./setup-root.sh
   ```

   This installs a udev rule giving the logged-in user access to Logitech `hidraw` devices and `uinput`, and loads the `uinput` module at boot. It also **disables `logid` and `input-remapper`** if they are installed, because they conflict with Logi Control.

2. Install for the current user:

   ```bash
   ./install.sh
   ```

   This links the commands into `~/.local/bin`, adds the app menu entry, and enables and starts the `logi-control` user service.

The links point to the project folder. If you move it, run `./install.sh` again from the new location.

## Usage

Open **Logi Control** from the app menu or run `logi-control`. Changes are saved and applied immediately.

```bash
systemctl --user status logi-control     # service state
systemctl --user restart logi-control    # restart after code changes
journalctl --user -u logi-control -f     # follow the log
```

After a restart, the daemon can take several seconds to detect and configure the devices.

## Configuration

Settings are stored per device name in `~/.config/logi-control/config.json`. The daemon reloads the file when it changes. Close the settings app before editing by hand, because it overwrites the file when it saves.

```json
{
  "devices": {
    "MX Master 4": {
      "dpi": 1600,
      "scroll_speed": 1.5,
      "thumbwheel": { "action": "hscroll", "speed": 1.0, "invert": false },
      "buttons": {
        "0x0053": { "type": "mouse", "button": "BTN_SIDE" },
        "0x0056": { "type": "keys", "keys": ["KEY_LEFTCTRL", "KEY_C"] },
        "0x00c4": { "type": "internal", "name": "toggle_thumb" },
        "0x01a0": {
          "type": "gestures",
          "threshold": 50,
          "gestures": {
            "click": { "type": "keys", "keys": ["KEY_LEFTMETA"] },
            "up": { "type": "command", "command": "firefox --new-window" }
          }
        }
      }
    }
  }
}
```

Buttons are keyed by their HID++ control ID. The log prints the ID of a remapped button whenever it is pressed.

| Action type | Fields | Effect |
| --- | --- | --- |
| `default` | | Original device behavior |
| `none` | | Disabled |
| `keys` | `keys` | Key combination, using Linux `KEY_*` names |
| `mouse` | `button` | Mouse button, using Linux `BTN_*` names |
| `command` | `command` | Shell command, run as your user |
| `internal` | `name` | `toggle_ratchet`, `toggle_thumb`, `cycle_dpi` or `sniper` |
| `gestures` | `gestures`, `threshold`, `thresholds`, `repeat` | A separate action for `click`, `up`, `down`, `left` and `right` |

## Architecture

```
GUI (logi-control)  --- Unix socket --->  daemon  --- HID++ over hidraw --->  devices
                                            |
                                            +--- uinput --->  virtual keyboard and pointer
```

The daemon owns the devices. It applies the configuration, takes over the remapped controls and emits the resulting input through virtual `uinput` devices, so remapping works on both Wayland and X11. When it stops, it returns the controls it took over to their normal behavior.

### Socket API

The daemon listens on `$XDG_RUNTIME_DIR/logi-control.sock` and exchanges one JSON object per line.

| Command | Parameters | Purpose |
| --- | --- | --- |
| `status` | | Devices, capabilities, battery and current state |
| `reload` | | Read and apply the configuration again |
| `subscribe` | | Stream button press and release events |
| `learn` | `device`, `on` | Report key presses without performing actions |
| `haptic_test` | `device`, `waveform` | Play a haptic pattern |
| `set_host` | `device`, `host` | Switch the Easy-Switch channel, counted from 0 |

## Project layout

```
bin/                    Command entry points
data/                   udev rule, systemd user service, desktop entry
logicontrol/
  hidpp.py              HID++ 2.0 protocol over hidraw
  devices.py            Device features and capability detection
  actions.py            Action presets and virtual input
  config.py             Configuration and socket paths
  daemon.py             Background service
  gui.py                GTK 4 / libadwaita settings app
install.sh              Per-user installation
setup-root.sh           One-time system setup
```

## Disclaimer

This is an independent project, not affiliated with or endorsed by Logitech. Logitech, MX Master, MX Keys and Logi Options+ are trademarks of their respective owner.

## License

Released under the [MIT License](LICENSE).

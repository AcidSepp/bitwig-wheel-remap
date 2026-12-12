#!/usr/bin/python3
"""
bitwig-wheel-remap: rewrite mouse-wheel modifiers while Bitwig Studio is focused.

Target setup: Ubuntu GNOME on Wayland. Bitwig runs under XWayland, so focus is
read from the XWayland root window (_NET_ACTIVE_WINDOW via `xprop -spy`).

Firefox-style mapping (only while a Bitwig window has focus):
    wheel          ->  wheel                     (vertical scroll, unchanged)
    Shift + wheel  ->  Alt + wheel               (horizontal scroll)
    Ctrl  + wheel  ->  Shift + Alt + Ctrl + wheel (zoom)
Edit RULES below to change it.

Modifiers here mean what a key PRODUCES after your XKB layout options, not the
label on the key: with `ctrl:swap_lalt_lctl` (detected from gsettings) the
physical left-Alt key is Ctrl and the physical left-Ctrl key is Alt.

How it works: on GNOME/Wayland a modifier held on the physical keyboard cannot
be "released" from a second virtual device. So the keyboard(s) and wheel mice
are grabbed exclusively, and everything goes back out through ONE virtual
uinput device. Before each wheel event the virtual modifier state is rewritten,
and it is restored as soon as you press a key or button.

Requirements: python3-evdev, xprop (x11-utils), membership in group `input`.
Stop with Ctrl+C; the grabs are released automatically when the process exits.
"""

import os
import re
import selectors
import signal
import subprocess
import sys
import threading
import time

import evdev
from evdev import InputDevice, UInput
from evdev import ecodes as e

# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------

# WM_CLASS of the focused window must match this for the remap to apply.
WINDOW_CLASS_PATTERN = re.compile(r"bitwig", re.IGNORECASE)

ALT, CTRL, SHIFT, SUPER = "alt", "ctrl", "shift", "super"

# exact set of held modifiers  ->  modifiers Bitwig should see
# (plain wheel has no rule, so it passes through unchanged)
RULES = {
    frozenset({SHIFT}): frozenset({ALT}),              # horizontal scroll
    frozenset({CTRL}): frozenset({SHIFT, ALT, CTRL}),  # zoom
}


def xkb_options():
    try:
        out = subprocess.run(
            ["gsettings", "get", "org.gnome.desktop.input-sources", "xkb-options"],
            capture_output=True, text=True, timeout=3).stdout
        return set(re.findall(r"'([^']+)'", out))
    except Exception:
        return set()


# Which evdev keys produce which modifier. The first key of a group is the
# one sent when a modifier has to be synthesised.
# Right Alt is left out on purpose: it is AltGr on German/European layouts.
if "ctrl:swap_lalt_lctl" in xkb_options():
    MOD_GROUPS = {
        ALT: (e.KEY_LEFTCTRL,),                 # physical left Ctrl key -> Alt
        CTRL: (e.KEY_LEFTALT, e.KEY_RIGHTCTRL), # physical left Alt key  -> Ctrl
        SHIFT: (e.KEY_LEFTSHIFT, e.KEY_RIGHTSHIFT),
        SUPER: (e.KEY_LEFTMETA, e.KEY_RIGHTMETA),
    }
else:
    MOD_GROUPS = {
        ALT: (e.KEY_LEFTALT,),
        CTRL: (e.KEY_LEFTCTRL, e.KEY_RIGHTCTRL),
        SHIFT: (e.KEY_LEFTSHIFT, e.KEY_RIGHTSHIFT),
        SUPER: (e.KEY_LEFTMETA, e.KEY_RIGHTMETA),
    }

VIRTUAL_NAME = "bitwig-wheel-remap virtual input"
RESCAN_INTERVAL = 3.0  # seconds, for hot-plugged devices
DEBUG = "-v" in sys.argv

# ----------------------------------------------------------------------------

KEY_TO_GROUP = {k: g for g, keys in MOD_GROUPS.items() for k in keys}
WHEEL_CODES = {e.REL_WHEEL, e.REL_WHEEL_HI_RES}
REL_CODES = [e.REL_X, e.REL_Y, e.REL_HWHEEL, e.REL_WHEEL,
             e.REL_WHEEL_HI_RES, e.REL_HWHEEL_HI_RES]
LED_CODES = [e.LED_NUML, e.LED_CAPSL, e.LED_SCROLLL]


def log(*a):
    print("[bitwig-wheel-remap]", *a, flush=True)


def dbg(*a):
    if DEBUG:
        log(*a)


# ----------------------------------------------------------------------------
# Focus tracking (XWayland)
# ----------------------------------------------------------------------------

class FocusWatcher(threading.Thread):
    """Sets self.bitwig_focused while the active X window's WM_CLASS matches.

    With a Wayland-native window focused, mutter points _NET_ACTIVE_WINDOW at
    an internal window without WM_CLASS, which correctly counts as "not Bitwig".
    """

    def __init__(self):
        super().__init__(daemon=True)
        self.bitwig_focused = False

    def run(self):
        while True:
            try:
                proc = subprocess.Popen(
                    ["xprop", "-root", "-spy", "_NET_ACTIVE_WINDOW"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                for line in proc.stdout:
                    m = re.search(r"window id # (0x[0-9a-fA-F]+)", line)
                    self._update(m.group(1) if m else None)
                proc.wait()
            except FileNotFoundError:
                log("xprop not found: install x11-utils")
                return
            except Exception as ex:
                log("focus watcher error:", ex)
            self.bitwig_focused = False
            time.sleep(2)  # XWayland not up yet / restarted: retry

    def _update(self, wid):
        cls = ""
        if wid and int(wid, 16) != 0:
            try:
                cls = subprocess.run(["xprop", "-id", wid, "WM_CLASS"],
                                     capture_output=True, text=True,
                                     timeout=2).stdout
            except Exception:
                pass
        focused = bool(WINDOW_CLASS_PATTERN.search(cls))
        if focused != self.bitwig_focused:
            dbg("bitwig focused:", focused, cls.strip())
        self.bitwig_focused = focused


# ----------------------------------------------------------------------------
# Remapper
# ----------------------------------------------------------------------------

def is_keyboard(caps):
    keys = caps.get(e.EV_KEY, [])
    return e.KEY_A in keys and e.KEY_Z in keys and e.KEY_LEFTALT in keys


def is_wheel_mouse(caps):
    return e.REL_WHEEL in caps.get(e.EV_REL, [])


def allowed_key(code):
    # Leave out joystick/gamepad/tablet/dpad buttons, so libinput doesn't
    # mistake the virtual device for a joystick or tablet.
    return not (0x120 <= code <= 0x14F or 0x220 <= code <= 0x223 or code >= 0x2C0)


class Remapper:
    def __init__(self, focus):
        self.focus = focus
        self.sel = selectors.DefaultSelector()
        self.devices = {}      # path -> InputDevice (grabbed)
        self.phys_mods = {}    # path -> set of modifier keycodes held on that device
        self.virt_mods = set() # modifier keycodes held on the virtual device
        self.frames = {}       # path -> pending (non-SYN) events of a mouse frame
        self.last_leds = set()

        key_caps = set(range(1, 249)) | set(range(e.BTN_LEFT, e.BTN_TASK + 1))
        for dev in self._candidates():
            key_caps |= {k for k in dev.capabilities().get(e.EV_KEY, []) if allowed_key(k)}
            dev.close()
        self.valid_keys = key_caps
        self.ui = UInput({e.EV_KEY: sorted(key_caps), e.EV_REL: REL_CODES,
                          e.EV_LED: LED_CODES}, name=VIRTUAL_NAME)
        time.sleep(0.3)  # give the compositor a moment to pick up the new device

    # --- device management ----------------------------------------------------

    def _candidates(self):
        for path in evdev.list_devices():
            try:
                dev = InputDevice(path)
            except OSError:
                continue
            caps = dev.capabilities()
            if dev.name != VIRTUAL_NAME and (is_keyboard(caps) or is_wheel_mouse(caps)):
                yield dev
            else:
                dev.close()

    def rescan(self):
        for dev in self._candidates():
            if dev.path in self.devices:
                dev.close()
                continue
            if any(dev.active_keys()):
                # Don't grab while keys are held (e.g. Enter from starting the
                # script): the release would get lost. Try again next rescan.
                dev.close()
                continue
            try:
                dev.grab()
            except OSError as ex:
                log(f"cannot grab {dev.name} ({dev.path}): {ex}")
                dev.close()
                continue
            log(f"grabbed {dev.name} ({dev.path})")
            self.devices[dev.path] = dev
            self.phys_mods[dev.path] = set()
            self.sel.register(dev, selectors.EVENT_READ)

    def drop(self, path):
        dev = self.devices.pop(path, None)
        if dev is None:
            return
        log(f"lost {dev.name} ({path})")
        try:
            self.sel.unregister(dev)
        except Exception:
            pass
        try:
            dev.close()
        except Exception:
            pass
        self.phys_mods.pop(path, None)
        self.frames.pop(path, None)
        self.sync(self.physical())

    # --- modifier state -------------------------------------------------------

    def physical(self):
        held = set()
        for mods in self.phys_mods.values():
            held |= mods
        return held

    def wheel_target(self):
        """Modifier keycodes to send with a wheel event, or None if no rule applies."""
        if not self.focus.bitwig_focused:
            return None
        held = self.physical()
        groups = frozenset(KEY_TO_GROUP[k] for k in held)
        if groups not in RULES:
            return None
        target = set()
        for g in RULES[groups]:
            same = [k for k in held if KEY_TO_GROUP[k] == g]
            target |= set(same) if same else {MOD_GROUPS[g][0]}
        return target

    def sync(self, desired):
        """Press/release virtual modifiers so that exactly `desired` is held."""
        changed = False
        for k in sorted(self.virt_mods - desired):
            self.ui.write(e.EV_KEY, k, 0)
            changed = True
        for k in sorted(desired - self.virt_mods):
            self.ui.write(e.EV_KEY, k, 1)
            changed = True
        if changed:
            self.ui.syn()
            self.virt_mods = set(desired)

    # --- event handling -------------------------------------------------------

    def handle(self, path, ev):
        if ev.type == e.EV_KEY:
            self.handle_key(path, ev)
        elif ev.type == e.EV_REL:
            self.frames.setdefault(path, []).append(ev)
        elif ev.type == e.EV_SYN and ev.code == e.SYN_REPORT:
            self.flush_frame(path)
        # EV_MSC (scan codes) and the rest are dropped; the compositor doesn't need them.

    def handle_key(self, path, ev):
        if ev.code in KEY_TO_GROUP:
            if ev.value == 2:      # autorepeat of a modifier: ignore
                return
            mods = self.phys_mods.setdefault(path, set())
            (mods.add if ev.value else mods.discard)(ev.code)
            self.flush_frame(path)
            self.sync(self.physical())
            return
        if ev.code not in self.valid_keys:
            return
        # Any real key or mouse button: restore the true modifier state first.
        self.flush_frame(path)
        self.sync(self.physical())
        self.ui.write(e.EV_KEY, ev.code, ev.value)
        self.ui.syn()
        if ev.code < 0x100:
            self.mirror_leds()

    def flush_frame(self, path):
        frame = self.frames.pop(path, None)
        if not frame:
            return
        if any(ev.code in WHEEL_CODES for ev in frame):
            target = self.wheel_target()
            self.sync(target if target is not None else self.physical())
        # Pure pointer motion leaves the modifier state alone (no flicker
        # while scrolling and moving at the same time).
        for ev in frame:
            self.ui.write(e.EV_REL, ev.code, ev.value)
        self.ui.syn()

    def mirror_leds(self):
        """Mirror Caps/Num Lock LEDs the compositor sets on the virtual device."""
        try:
            leds = set(self.ui.device.leds())
        except Exception:
            return
        if leds == self.last_leds:
            return
        for dev in self.devices.values():
            for code in LED_CODES:
                if code in dev.capabilities().get(e.EV_LED, []):
                    try:
                        dev.set_led(code, 1 if code in leds else 0)
                    except OSError:
                        pass
        self.last_leds = leds

    # --- main loop ------------------------------------------------------------

    def run(self):
        self.rescan()
        next_scan = time.monotonic() + RESCAN_INTERVAL
        while True:
            timeout = max(0.0, next_scan - time.monotonic())
            for key, _ in self.sel.select(timeout):
                dev = key.fileobj
                try:
                    for ev in dev.read():
                        self.handle(dev.path, ev)
                except BlockingIOError:
                    pass
                except OSError:
                    self.drop(dev.path)
            if time.monotonic() >= next_scan:
                self.rescan()
                self.mirror_leds()
                next_scan = time.monotonic() + RESCAN_INTERVAL

    def close(self):
        try:
            self.sync(set())
        except Exception:
            pass
        for dev in list(self.devices.values()):
            try:
                dev.ungrab()
                dev.close()
            except Exception:
                pass
        self.ui.close()


def _on_term(signum, frame):
    raise KeyboardInterrupt


def main():
    signal.signal(signal.SIGTERM, _on_term)
    focus = FocusWatcher()
    focus.start()
    remapper = Remapper(focus)
    swapped = MOD_GROUPS[CTRL][0] == e.KEY_LEFTALT
    log("left Ctrl/Alt swap (ctrl:swap_lalt_lctl):", "yes" if swapped else "no")
    log("running; rules apply while a window matching "
        f"/{WINDOW_CLASS_PATTERN.pattern}/ is focused")
    try:
        remapper.run()
    except KeyboardInterrupt:
        pass
    finally:
        remapper.close()
        log("stopped")


if __name__ == "__main__":
    main()

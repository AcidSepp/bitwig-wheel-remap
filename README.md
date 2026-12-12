# bitwig-wheel-remap

Firefox-style mouse wheel shortcuts for Bitwig Studio on Linux (GNOME on Wayland).

Bitwig's default wheel modifiers are hard to remember: Alt + wheel scrolls
horizontally, and zoom needs Shift + Alt + Ctrl + wheel. This script translates
the shortcuts you already know from Firefox into Bitwig's, and only while a
Bitwig window has focus. Every other app gets your input unchanged.

| You press      | Bitwig sees                 | Result                         |
|----------------|-----------------------------|--------------------------------|
| wheel          | wheel                       | vertical scroll (unchanged)    |
| Shift + wheel  | Alt + wheel                 | horizontal scroll              |
| Ctrl + wheel   | Shift + Alt + Ctrl + wheel  | zoom                           |

## How it works

Bitwig's extension API can't see mouse or keyboard input, so this works at the
Linux input level instead (evdev/uinput), with no changes to Bitwig itself.

- **Takes over the keyboard and wheel mice.** On Wayland, a second device
  can't release a modifier you're holding on the real keyboard. So the script
  grabs the keyboard(s) and any mouse with a scroll wheel, and sends all their
  input back out through one virtual device.
- **Rewrites modifiers only for wheel events.** Before a wheel event, it
  changes which modifiers Bitwig sees. As soon as you press any key or mouse
  button, your real modifiers are restored. Pointer movement passes through
  untouched.
- **Detects Bitwig by its window.** Bitwig runs under XWayland. The script
  watches the active X window (`xprop -root -spy _NET_ACTIVE_WINDOW`) and
  applies the rules only when its `WM_CLASS` matches `bitwig`. Native Wayland
  windows never match.
- **Follows your keyboard layout options.** Modifiers mean the modifier a key
  produces, not the label on it. See
  [Keyboard layout options](#keyboard-layout-options) for what is detected.
- **Keeps keyboard lights working.** Caps Lock and Num Lock lights are copied
  back to the real keyboard.
- **Picks up devices plugged in later.** It checks for new keyboards and mice
  every 3 seconds.

## Requirements

- Linux with GNOME on Wayland (X11 should work too, since focus detection goes
  through X)
- `python3-evdev` (`sudo apt install python3-evdev`)
- `xprop` (`sudo apt install x11-utils`)
- Your user in the `input` group, so the script can read `/dev/input/*` and
  write `/dev/uinput`

## Usage

Run it in a terminal (`-v` prints focus changes, useful for checking):

```sh
/usr/bin/python3 bitwig-wheel-remap.py -v
```

Click into Bitwig. The log should show `bitwig focused: True`. Stop the script
with Ctrl+C.

### Start automatically at login

```sh
cp bitwig-wheel-remap.desktop ~/.config/autostart/
```

The `Exec=` line in the `.desktop` file has the script's absolute path. If you
move the folder, update that path.

## Keyboard layout options

The script reads raw evdev events, which carry physical key codes
(`KEY_LEFTALT`, `KEY_LEFTCTRL`, ...) from below the XKB layout. XKB options
can change which modifier a physical key produces, so the script has to know
about them to read your input correctly and to send the right keys back.

The `MOD_GROUPS` table in the script lists which physical keys count as which
modifier. When the script needs to add a modifier, it sends the first key of
that modifier's group, and XKB turns it into the intended modifier.

At startup the script runs:

```sh
gsettings get org.gnome.desktop.input-sources xkb-options
```

If the output contains `ctrl:swap_lalt_lctl` (swap left Alt and left Ctrl), the
script swaps those two keys in `MOD_GROUPS`. Otherwise it uses the standard
mapping. The startup log says which one it picked.

Detection is limited at the moment:

- **GNOME only.** Settings made elsewhere aren't read: KDE (`~/.config/kxkbrc`),
  plain X11 (`setxkbmap -query`), Sway/Hyprland configs, or system-wide
  settings (`/etc/default/keyboard`, `localectl`).
- **One option only.** Other options that move modifiers aren't handled, for
  example `ctrl:swap_lwin_lctl`, `altwin:swap_lalt_lwin`, `altwin:ctrl_alt_win`,
  `ctrl:swap_ralt_rctl`, `ctrl:nocaps`, `ctrl:swapcaps` or
  `caps:ctrl_modifier`.
- **No override.** There is no command-line flag or config file yet.

If your setup isn't detected, edit `MOD_GROUPS` by hand (see below).
Contributions that add more detection sources or options are welcome.

## Customizing the remapping

All settings are in the *Configuration* block at the top of
`bitwig-wheel-remap.py`. Restart the script after editing, and run it with `-v`
to check the result.

### Change which modifiers are rewritten: `RULES`

`RULES` maps the **exact** set of modifiers you hold while turning the wheel to
the set Bitwig should see instead. The available modifiers are `SHIFT`, `CTRL`,
`ALT` and `SUPER`.

```python
RULES = {
    frozenset({SHIFT}): frozenset({ALT}),              # horizontal scroll
    frozenset({CTRL}): frozenset({SHIFT, ALT, CTRL}),  # zoom
}
```

How rules are matched:

- **Exact matches only.** A rule for `{CTRL}` doesn't fire for Ctrl + Shift +
  wheel. Give each combination its own rule.
- **Unmatched combinations pass through unchanged.** Bitwig still gets its
  default behavior for them.
- **An empty set means the plain wheel.** For example, `frozenset(): frozenset({ALT})`
  would make the plain wheel scroll horizontally.
- **Only the vertical wheel is remapped.** Horizontal wheel events (tilt
  wheels, side wheels) always pass through.
- **Left/right keys are kept where possible.** If the target set contains a
  modifier you're already holding, the key you actually pressed is kept.
  Missing modifiers are added using the first key in `MOD_GROUPS`.

Some examples:

```python
RULES = {
    # Firefox-style defaults
    frozenset({SHIFT}): frozenset({ALT}),
    frozenset({CTRL}): frozenset({SHIFT, ALT, CTRL}),

    # Alt + wheel zooms as well
    frozenset({ALT}): frozenset({SHIFT, ALT, CTRL}),

    # Super + wheel sends plain wheel to Bitwig
    frozenset({SUPER}): frozenset(),
}
```

Note that Super + wheel may be taken by the desktop before it reaches the
script's output, depending on your desktop's shortcuts.

### Change which keys count as which modifier: `MOD_GROUPS`

`MOD_GROUPS` is built from the layout option detection described above. To
force your own mapping, replace the whole `if ... else ...` block with a
single dictionary. Key names come from `evdev.ecodes` (run `evtest` to see what
your keys send). The first key of each group is the one the script sends when
it has to add that modifier.

```python
MOD_GROUPS = {
    ALT: (e.KEY_LEFTALT,),
    CTRL: (e.KEY_LEFTCTRL, e.KEY_RIGHTCTRL, e.KEY_CAPSLOCK),  # Caps Lock as Ctrl
    SHIFT: (e.KEY_LEFTSHIFT, e.KEY_RIGHTSHIFT),
    SUPER: (e.KEY_LEFTMETA, e.KEY_RIGHTMETA),
}
```

Only list keys that really produce that modifier in your layout. Otherwise the
script and the desktop will disagree about which modifiers are held. Right Alt
is left out by default because it is AltGr on many European layouts. If it is
a normal Alt key for you, add `e.KEY_RIGHTALT` to the `ALT` group.

### Use it with another application: `WINDOW_CLASS_PATTERN`

`WINDOW_CLASS_PATTERN` is the regex the focused window's `WM_CLASS` must match.
It defaults to `bitwig`, which also matches Bitwig's plugin windows. To find
another program's class, run `xprop WM_CLASS` and click its window. This only
works for X11/XWayland windows. Native Wayland windows never match.

## Limitations

- **Touchpad and TrackPoint scrolling aren't remapped.** Those scroll events are
  created by libinput after this script's place in the input stack. Only
  physical scroll wheels are affected.
- **Only left Alt counts as Alt**, because right Alt is AltGr on German and
  other European layouts.
- **Layout options are read once at startup.** If you change your XKB options,
  restart the script.
- **Only GNOME's `ctrl:swap_lalt_lctl` layout option is detected.** See
  [Keyboard layout options](#keyboard-layout-options).
- **Recovery after a crash.** If the script stops, the kernel releases the grabs
  and your keyboard and mouse work normally again straight away. The touchpad
  and TrackPoint are never grabbed.

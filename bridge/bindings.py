"""Deskflow inputs and the fixed set of actions Glassflow can send."""

# Input name: (Deskflow KeyID from KeyTypes.h, default action).
KEYS = {
    "escape": (0xEF1B, "back"),
    "browserback": (0xE0A6, "back"),
    "enter": (0xEF0D, "ok"),
    "tab": (0xEF09, "tab"),
    "shift+tab": (0xEE20, "shifttab"),  # LeftTab can arrive separately.
    "home": (0xEF50, "home"),
    "left": (0xEF51, "left"),
    "right": (0xEF53, "right"),
    "up": (0xEF52, "up"),
    "down": (0xEF54, "down"),
    "pageup": (0xEF55, "pageup"),
    "pagedown": (0xEF56, "pagedown"),
    "backspace": (0xEF08, "backspace"),
    "delete": (0xEFFF, "delete"),
    "f1": (0xEFBE, "red"),
    "f2": (0xEFBF, "green"),
    "f3": (0xEFC0, "yellow"),
    "f4": (0xEFC1, "blue"),
    "f5": (0xEFC2, "input"),
    **{f"f{i + 6}": (0xEFC3 + i, "none") for i in range(7)},
    "mute": (0xE0AD, "mute"),
    "volumedown": (0xE0AE, "volumedown"),
    "volumeup": (0xE0AF, "volumeup"),
    "next": (0xE0B0, "next"),
    "previous": (0xE0B1, "previous"),
    "stop": (0xE0B2, "stop"),
    "playpause": (0xE0B3, "playpause"),
}
MOUSE = {
    "mouse1": (b"\x01", "click"),
    "mouse2": (b"\x02", "none"),
    "mouse3": (b"\x03", "none"),
    "mouse4": (b"\x04", "back"),
    "mouse5": (b"\x05", "none"),
}
MOUSE_NAMES = {code: name for name, (code, _) in MOUSE.items()}
KEY_NAMES = {code: name for name, (code, _) in KEYS.items()}
DEFAULT_BINDINGS = {name: action for name, (_, action) in (MOUSE | KEYS).items()}

MEDIA = {"mute", "next", "previous", "stop", "playpause"}
VOLUME_STEPS = {"volumedown": -1, "volumeup": 1}
NAVIGATION = {"left", "right", "up", "down", "pageup", "pagedown", "tab", "shifttab", "ok"}
REPEATABLE = NAVIGATION | {"delete", "backspace", *VOLUME_STEPS}
REMOTE_BUTTONS = {"back", "home", "red", "green", "yellow", "blue", "input"}
ACTIONS = REPEATABLE | MEDIA | REMOTE_BUTTONS | {"none", "click"}


def can_repeat(name, action):
    # Escape has always repeated; other Back shortcuts fire once per press.
    return action in REPEATABLE or (name == "escape" and action == "back")


def resolve_bindings(overrides):
    if not isinstance(overrides, dict):
        raise ValueError("bindings must be a JSON object")
    for name, action in overrides.items():
        if name not in DEFAULT_BINDINGS:
            raise ValueError(f"Unknown input {name!a}; run 'glassflow bindings --all'")
        if not isinstance(action, str) or action not in ACTIONS:
            raise ValueError(f"Invalid action for {name}; run 'glassflow bindings --actions'")
    return DEFAULT_BINDINGS | overrides

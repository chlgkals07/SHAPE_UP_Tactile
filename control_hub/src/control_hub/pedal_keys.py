"""Linux evdev key-code lookup and parsing for USB foot pedals (stdlib only)."""

from __future__ import annotations

DEFAULT_PEDAL_DEVICE = "/dev/input/by-id/usb-PCsensor_FootSwitch-event-kbd"
DEFAULT_PEDAL_KEYS: dict[str, int] = {"left": 30, "middle": 48, "right": 46}  # A, B, C
DEFAULT_PEDAL_KEY_NAMES: dict[str, str] = {"left": "KEY_A", "middle": "KEY_B", "right": "KEY_C"}

# Standard Linux input-event-codes.h key codes.
KEY_CODES: dict[str, int] = {
    "KEY_ESC": 1, "KEY_1": 2, "KEY_2": 3, "KEY_3": 4, "KEY_4": 5, "KEY_5": 6,
    "KEY_6": 7, "KEY_7": 8, "KEY_8": 9, "KEY_9": 10, "KEY_0": 11,
    "KEY_MINUS": 12, "KEY_EQUAL": 13, "KEY_BACKSPACE": 14, "KEY_TAB": 15,
    "KEY_Q": 16, "KEY_W": 17, "KEY_E": 18, "KEY_R": 19, "KEY_T": 20, "KEY_Y": 21,
    "KEY_U": 22, "KEY_I": 23, "KEY_O": 24, "KEY_P": 25, "KEY_LEFTBRACE": 26,
    "KEY_RIGHTBRACE": 27, "KEY_ENTER": 28, "KEY_LEFTCTRL": 29,
    "KEY_A": 30, "KEY_S": 31, "KEY_D": 32, "KEY_F": 33, "KEY_G": 34, "KEY_H": 35,
    "KEY_J": 36, "KEY_K": 37, "KEY_L": 38, "KEY_SEMICOLON": 39, "KEY_APOSTROPHE": 40,
    "KEY_GRAVE": 41, "KEY_LEFTSHIFT": 42, "KEY_BACKSLASH": 43,
    "KEY_Z": 44, "KEY_X": 45, "KEY_C": 46, "KEY_V": 47, "KEY_B": 48, "KEY_N": 49,
    "KEY_M": 50, "KEY_COMMA": 51, "KEY_DOT": 52, "KEY_SLASH": 53, "KEY_RIGHTSHIFT": 54,
    "KEY_LEFTALT": 56, "KEY_SPACE": 57, "KEY_CAPSLOCK": 58,
    "KEY_F1": 59, "KEY_F2": 60, "KEY_F3": 61, "KEY_F4": 62, "KEY_F5": 63, "KEY_F6": 64,
    "KEY_F7": 65, "KEY_F8": 66, "KEY_F9": 67, "KEY_F10": 68, "KEY_F11": 87, "KEY_F12": 88,
    "KEY_F13": 183, "KEY_F14": 184, "KEY_F15": 185, "KEY_F16": 186, "KEY_F17": 187,
    "KEY_F18": 188, "KEY_F19": 189, "KEY_F20": 190, "KEY_F21": 191, "KEY_F22": 192,
    "KEY_F23": 193, "KEY_F24": 194,
    "KEY_RIGHTCTRL": 97, "KEY_RIGHTALT": 100, "KEY_HOME": 102, "KEY_UP": 103,
    "KEY_PAGEUP": 104, "KEY_LEFT": 105, "KEY_RIGHT": 106, "KEY_END": 107,
    "KEY_DOWN": 108, "KEY_PAGEDOWN": 109, "KEY_INSERT": 110, "KEY_DELETE": 111,
    "KEY_KP0": 82, "KEY_KP1": 79, "KEY_KP2": 80, "KEY_KP3": 81, "KEY_KP4": 75,
    "KEY_KP5": 76, "KEY_KP6": 77, "KEY_KP7": 71, "KEY_KP8": 72, "KEY_KP9": 73,
    "KEY_KPENTER": 96,
    "BTN_LEFT": 272, "BTN_RIGHT": 273, "BTN_MIDDLE": 274,
}
CODE_TO_NAME: dict[int, str] = {code: name for name, code in KEY_CODES.items()}

KEY_ALIASES: dict[str, str] = {
    "ESC": "KEY_ESC", "ESCAPE": "KEY_ESC", "ENTER": "KEY_ENTER", "RETURN": "KEY_ENTER",
    "SPACE": "KEY_SPACE", "TAB": "KEY_TAB", "BACKSPACE": "KEY_BACKSPACE",
    "CTRL": "KEY_LEFTCTRL", "SHIFT": "KEY_LEFTSHIFT", "ALT": "KEY_LEFTALT",
    "UP": "KEY_UP", "DOWN": "KEY_DOWN", "LEFT": "KEY_LEFT", "RIGHT": "KEY_RIGHT",
    "PGUP": "KEY_PAGEUP", "PGDN": "KEY_PAGEDOWN", "DEL": "KEY_DELETE",
}


def parse_key_code(value: int | str) -> tuple[int, str]:
    """Accept an evdev integer code, ``KEY_A``, or short name ``a`` / ``space`` / ``f13``."""
    if isinstance(value, bool):
        raise ValueError(f"키 코드가 아닙니다: {value!r}")
    if isinstance(value, int):
        if value < 0 or value > 767:
            raise ValueError(f"evdev 키 코드 범위(0~767)를 벗어났습니다: {value}")
        return value, CODE_TO_NAME.get(value, f"KEY_{value}")
    if isinstance(value, str):
        raw = value.strip().upper().replace("-", "_")
        if not raw:
            raise ValueError("키 이름이 비어 있습니다")
        if raw.isdigit():
            return parse_key_code(int(raw))
        canonical = KEY_ALIASES.get(raw, raw)
        if canonical in KEY_CODES:
            return KEY_CODES[canonical], canonical
        prefixed = f"KEY_{canonical}"
        if prefixed in KEY_CODES:
            return KEY_CODES[prefixed], prefixed
        raise ValueError(
            f"알 수 없는 키 이름 '{value}' (예: a, b, c, KEY_F13, space, 또는 숫자 코드)"
        )
    raise ValueError(f"키 이름은 문자열 또는 숫자여야 합니다: {value!r}")


def key_name(code: int) -> str:
    return CODE_TO_NAME.get(code, f"KEY_{code}")


def short_key_label(name: str) -> str:
    return name.removeprefix("KEY_")

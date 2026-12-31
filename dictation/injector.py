import ctypes
import struct
import sys
import time
from ctypes import wintypes

import pyperclip
from pynput import keyboard

from dictation.config import AppConfig

_DEFAULT_CONFIG = AppConfig()
UNICODE_INJECT_MAX_CHARS = 300


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]


class TextInjector:
    """Inietta il testo sincronizzando il rilascio fisico dei tasti ed evitando di sporcare gli appunti su frasi brevi."""

    def __init__(self, restore_clipboard: bool = _DEFAULT_CONFIG.restore_clipboard):
        self.restore_clipboard = restore_clipboard
        self._kb = keyboard.Controller()

    def _wait_for_physical_release(self, max_wait_sec: float = 0.25) -> None:
        if sys.platform != "win32":
            return
        # VK_MENU (Alt) = 0x12, VK_A = 0x41, VK_Q = 0x51, VK_L = 0x4C; evita caratteri orfani durante l'incolla rapido
        t0 = time.time()
        waited = False
        while time.time() - t0 < max_wait_sec:
            alt_held = bool(ctypes.windll.user32.GetAsyncKeyState(0x12) & 0x8000)
            a_held = bool(ctypes.windll.user32.GetAsyncKeyState(0x41) & 0x8000)
            q_held = bool(ctypes.windll.user32.GetAsyncKeyState(0x51) & 0x8000)
            l_held = bool(ctypes.windll.user32.GetAsyncKeyState(0x4C) & 0x8000)
            if not alt_held and not a_held and not q_held and not l_held:
                break
            waited = True
            time.sleep(0.005)
        if waited:
            time.sleep(0.003)

    def _send_unicode_text(self, text: str) -> bool:
        if sys.platform != "win32":
            return False
        encoded = text.encode("utf-16-le")
        code_units = struct.unpack(f"<{len(encoded) // 2}H", encoded)
        if not code_units:
            return True

        KEYEVENTF_KEYUP = 0x0002
        KEYEVENTF_UNICODE = 0x0004
        INPUT_KEYBOARD = 1
        inputs = (_INPUT * (2 * len(code_units)))()

        for idx, unit in enumerate(code_units):
            down = inputs[2 * idx]
            down.type = INPUT_KEYBOARD
            down.union.ki.wScan = unit
            down.union.ki.dwFlags = KEYEVENTF_UNICODE

            up = inputs[2 * idx + 1]
            up.type = INPUT_KEYBOARD
            up.union.ki.wScan = unit
            up.union.ki.dwFlags = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP

        sent = ctypes.windll.user32.SendInput(len(inputs), ctypes.byref(inputs), ctypes.sizeof(_INPUT))
        return sent == len(inputs)

    def inject(self, text: str, erase_ghost_char: bool = False) -> None:
        if not text:
            return

        self._wait_for_physical_release()

        if sys.platform == "win32":
            # Rilascio esplicito di VK_MENU (Alt) a livello Win32 per evitare combinazioni spurie
            ctypes.windll.user32.keybd_event(0x12, 0, 2, 0)
            time.sleep(0.005)

            if erase_ghost_char:
                ctypes.windll.user32.keybd_event(0x08, 0, 0, 0)
                ctypes.windll.user32.keybd_event(0x08, 0, 2, 0)
                time.sleep(0.01)

        stripped = text.strip(" \t")
        if not stripped:
            return
        text_to_paste = stripped if stripped.endswith("\n") else stripped + " "

        # SendInput Unicode su riga singola breve preserva immagini/file negli appunti;
        # testi lunghi o multilinea usano Ctrl+V perché \n via Invio spedirebbe messaggi nelle chat.
        if "\n" not in text_to_paste and len(text_to_paste) <= UNICODE_INJECT_MAX_CHARS:
            if self._send_unicode_text(text_to_paste):
                return

        CF_UNICODETEXT = 13
        if sys.platform == "win32":
            had_text = bool(ctypes.windll.user32.IsClipboardFormatAvailable(CF_UNICODETEXT))
        else:
            had_text = True
        previous_clipboard = ""
        restorable = False
        if self.restore_clipboard and had_text:
            try:
                previous_clipboard = pyperclip.paste()
                restorable = True
            except Exception:
                restorable = False

        try:
            pyperclip.copy(text_to_paste)
            time.sleep(0.01)
            with self._kb.pressed(keyboard.Key.ctrl):
                self._kb.press("v")
                self._kb.release("v")
            # Margine compatibile con app Electron/Chromium prima di ripristinare gli appunti
            time.sleep(0.08)
        finally:
            if restorable:
                try:
                    pyperclip.copy(previous_clipboard)
                except Exception:
                    pass

import ctypes
import logging
import queue
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

import numpy as np
from pynput import keyboard

from dictation.audio import AudioStreamRecorder, _normalize_audio_chunk
from dictation.config import (
    LANG_TOGGLE_CHORDS,
    LANG_TOGGLE_LABEL,
    LOG_PATH,
    LONG_CHORDS,
    LONG_LABEL,
    SHORT_CHORD,
    SHORT_LABEL,
    VOCAB_PATH,
    AppConfig,
    _log,
    play_soft_sound,
)
from dictation.injector import TextInjector
from dictation.tray import TrayIndicator
from dictation.worker import InferenceWorker

_DEFAULT_CONFIG = AppConfig()


class WhisperDictationDaemon:
    def __init__(self, config: AppConfig = _DEFAULT_CONFIG):
        self.config = config
        self.stop_event = threading.Event()
        self.audio_queue: queue.Queue[Any] = queue.Queue()
        self.injector = TextInjector(restore_clipboard=config.restore_clipboard)
        self.recorder = AudioStreamRecorder(
            sample_rate=config.sample_rate,
            device_pattern=config.mic_device_pattern,
            min_audio_duration_sec=config.min_audio_duration_sec,
        )
        self.current_language = config.language
        self.tray = TrayIndicator(
            SHORT_LABEL,
            LONG_LABEL,
            LANG_TOGGLE_LABEL,
            on_exit_callback=self.stop,
            mic_name=self.recorder.device_name,
            initial_lang=self.current_language,
            config=config,
        )

        self.worker = InferenceWorker(self.audio_queue, self.injector, self.tray, config=config)
        self.worker.start()
        self._state_lock = threading.Lock()
        self.active_mode: Optional[str] = None
        self.pressed_keys: set[str] = set()
        self.toggle_latched = False
        self.lang_latched = False
        self.alt_released_before_key = False
        self._toggle_session_id = 0
        self._active_toggle_sid: Optional[int] = None
        self._exec_toggle_sid: Optional[int] = None
        self._toggle_buffer: list[np.ndarray] = []
        self._flush_pending = threading.Event()
        # Executor a singolo thread per eseguire start/stop audio in FIFO senza bloccare WH_KEYBOARD_LL
        self._audio_exec = ThreadPoolExecutor(max_workers=1, thread_name_prefix="audio-ctrl")
        self._listener: Optional[keyboard.Listener] = None

    def _normalize_key(self, key) -> str:
        # Esclude alt_gr da "alt" per evitare collisioni con simboli italiani (€, @, #, [, ])
        if key == keyboard.Key.alt_gr:
            return "alt_gr"
        if key in (keyboard.Key.alt, keyboard.Key.alt_l, keyboard.Key.alt_r):
            return "alt"
        if key in (keyboard.Key.ctrl, keyboard.Key.ctrl_l, keyboard.Key.ctrl_r):
            return "ctrl"
        if key in (keyboard.Key.shift, keyboard.Key.shift_l, keyboard.Key.shift_r):
            return "shift"
        if key == keyboard.Key.space:
            return "space"
        vk = getattr(key, "vk", None)
        if vk == 65:
            return "a"
        if vk == 81:
            return "q"
        if vk == 76:
            return "l"
        if hasattr(key, "char") and key.char:
            return key.char.lower()
        return str(key).lower()

    def toggle_language(self) -> None:
        with self._state_lock:
            self.current_language = "en" if self.current_language == "it" else "it"
            lang = self.current_language
        play_soft_sound("start" if lang == "it" else "stop", self.config.sound_theme)
        self.tray.set_language(lang)
        _log(f"[*] Active language switched to: [{lang.upper()}] ({'Italian' if lang == 'it' else 'English'})")

    def _prune_stale_modifiers(self, just_pressed: str) -> None:
        if sys.platform != "win32":
            return
        # Scarta modificatori rimasti nel set dopo Alt+Tab o perdita di focus finestra
        for mod_name, vk_code in (("alt", 0x12), ("ctrl", 0x11), ("shift", 0x10)):
            if mod_name in self.pressed_keys and mod_name != just_pressed:
                if not (ctypes.windll.user32.GetAsyncKeyState(vk_code) & 0x8000):
                    self.pressed_keys.discard(mod_name)

    def _begin_recording(self, tray_label: str, log_msg: str, toggle_sid: Optional[int] = None) -> None:
        try:
            self._toggle_buffer.clear()
            self._exec_toggle_sid = toggle_sid
            self.recorder.start()
            self.worker.ensure_model_async()
            play_soft_sound("start", self.config.sound_theme)
            self.tray.set_state("recording", tray_label)
            _log(log_msg)
        except Exception as exc:
            _log(f"[!] Microphone start error: {exc}", logging.ERROR)
            with self._state_lock:
                self.active_mode = None
                self._active_toggle_sid = None
            self._exec_toggle_sid = None
            self.tray.set_state("idle")

    def _maybe_flush_toggle_chunk(self, sid: int) -> None:
        """Pre-trascrive i segmenti completati sulle pause lunghe di ALT+Q mentre si continua a parlare."""
        try:
            if self._exec_toggle_sid != sid or not self.recorder._recording.is_set():
                return
            chunk = self.recorder.drain_frames()
            if chunk is not None:
                self._toggle_buffer.append(chunk)
            if not self._toggle_buffer:
                return

            total_samples = sum(len(c) for c in self._toggle_buffer)
            if total_samples < int(12.0 * self.config.sample_rate):
                return

            buf = np.concatenate(self._toggle_buffer)
            tail_samples = int(0.85 * self.config.sample_rate)
            keep_samples = int(0.25 * self.config.sample_rate)
            head = buf[:-tail_samples]
            tail = buf[-tail_samples:]

            head_rms = float(np.sqrt(np.mean(head[::8] * head[::8])))
            tail_rms = float(np.sqrt(np.mean(tail[::4] * tail[::4])))
            tail_max = float(np.max(np.abs(tail)))

            if head_rms > 0.006 and tail_rms < max(0.006, 0.18 * head_rms) and tail_max < 0.035:
                commit = buf[:-keep_samples]
                self._toggle_buffer = [buf[-keep_samples:]]
                with self._state_lock:
                    lang = self.current_language
                self.audio_queue.put((_normalize_audio_chunk(commit), False, lang, sid, False))
        finally:
            self._flush_pending.clear()

    def _end_recording(
        self,
        erase_ghost: bool,
        log_msg: str,
        toggle_sid: Optional[int] = None,
        lang: Optional[str] = None,
    ) -> None:
        play_soft_sound("stop", self.config.sound_theme)
        self.tray.set_state("transcribing")
        _log(log_msg)
        if lang is None:
            with self._state_lock:
                lang = self.current_language

        if toggle_sid is not None and self._exec_toggle_sid == toggle_sid:
            self._exec_toggle_sid = None
            tail_raw = self.recorder.stop(normalize=False)
            parts = list(self._toggle_buffer)
            self._toggle_buffer.clear()
            if tail_raw is not None:
                parts.append(tail_raw)
            if parts:
                combined = np.concatenate(parts)
                final_audio = (
                    _normalize_audio_chunk(combined)
                    if len(combined) / self.config.sample_rate >= self.config.min_audio_duration_sec
                    else None
                )
            else:
                final_audio = None
            self.audio_queue.put((final_audio, erase_ghost, lang, toggle_sid, True))
            return

        audio = self.recorder.stop()
        if audio is not None:
            self.audio_queue.put((audio, erase_ghost, lang, None, True))
        else:
            self.tray.set_state("idle")

    def on_press(self, raw_key):
        norm_key = self._normalize_key(raw_key)
        self._prune_stale_modifiers(norm_key)
        self.pressed_keys.add(norm_key)

        if any(chord.issubset(self.pressed_keys) for chord in LANG_TOGGLE_CHORDS):
            if not self.lang_latched:
                self.lang_latched = True
                self.toggle_language()
            return

        if any(chord.issubset(self.pressed_keys) for chord in LONG_CHORDS):
            if not self.toggle_latched:
                self.toggle_latched = True
                with self._state_lock:
                    lang = self.current_language
                    if self.active_mode == "TOGGLE":
                        self.active_mode = None
                        sid = self._active_toggle_sid
                        self._active_toggle_sid = None
                        action = "end"
                    elif self.active_mode is None:
                        self.active_mode = "TOGGLE"
                        self._toggle_session_id += 1
                        sid = self._toggle_session_id
                        self._active_toggle_sid = sid
                        action = "begin"
                    else:
                        action = None
                        sid = None
                if action == "end":
                    self._audio_exec.submit(
                        self._end_recording,
                        False,
                        f"[* TOGGLE OFF (ALT+Q) [{lang.upper()}]: Transcribing...]",
                        sid,
                        lang,
                    )
                elif action == "begin":
                    self._audio_exec.submit(
                        self._begin_recording,
                        f"Toggle ALT+Q [{lang.upper()}]",
                        f"[* TOGGLE ON (ALT+Q) [{lang.upper()}]: Recording started...]",
                        sid,
                    )
            return

        if SHORT_CHORD.issubset(self.pressed_keys):
            with self._state_lock:
                should_begin = self.active_mode is None
                if should_begin:
                    self.active_mode = "HOLD"
                    self.alt_released_before_key = False
                    lang = self.current_language
            if should_begin:
                self._audio_exec.submit(
                    self._begin_recording,
                    f"Hold ALT+A [{lang.upper()}]",
                    f"[* HOLD ON (ALT+A) [{lang.upper()}]: Recording (hold key)...]",
                    None,
                )

    def on_release(self, raw_key):
        norm_key = self._normalize_key(raw_key)

        with self._state_lock:
            if self.active_mode == "HOLD":
                if norm_key == "alt" and "a" in self.pressed_keys:
                    self.alt_released_before_key = True

        self.pressed_keys.discard(norm_key)

        if not any(chord.issubset(self.pressed_keys) for chord in LANG_TOGGLE_CHORDS):
            self.lang_latched = False

        if not any(chord.issubset(self.pressed_keys) for chord in LONG_CHORDS):
            self.toggle_latched = False

        with self._state_lock:
            should_end = self.active_mode == "HOLD" and not SHORT_CHORD.issubset(self.pressed_keys)
            if should_end:
                self.active_mode = None
                erase_ghost = self.alt_released_before_key
                lang = self.current_language
        if should_end:
            self._audio_exec.submit(
                self._end_recording,
                erase_ghost,
                f"[* HOLD RELEASE (ALT+A) [{lang.upper()}]: Transcribing...]",
                None,
                lang,
            )

    def stop(self) -> None:
        if self.stop_event.is_set():
            return
        _log("\n[!] Shutdown signal received...")
        self.stop_event.set()
        if self._listener:
            self._listener.stop()
        self.tray.stop()

    def run(self) -> None:
        _log("=" * 70)
        _log(" WHISPER DICTATION DAEMON (ALT+A & ALT+Q & ALT+L | Bilingual IT/EN)")
        _log(f" 1. Quick Hold (Push-to-Talk)        : [{SHORT_LABEL}]")
        _log(f" 2. Hands-Free (Toggle On/Off)       : [{LONG_LABEL}]")
        _log(f" 3. Language Switch (Toggle IT <-> EN): [{LANG_TOGGLE_LABEL}] (Green=IT, Blue=EN)")
        _log(f" Startup language: [{self.current_language.upper()}]")
        _log(f" Custom vocabulary: {VOCAB_PATH.name} ({len(self.worker.vocab_mapping)} entries)")
        _log(" Punctuation: Smart + Voice Commands (IT/EN)")
        _log(f" Microphone: [{self.recorder.device_index}] {self.recorder.device_name}")
        _log(f" Model: [{self.config.model_size}] ({self.config.device} {self.config.compute_type}) | Audio: [{self.config.sound_theme}]")
        _log(f" Diagnostic log: {LOG_PATH.name}")
        _log(" Visual indicator active in the Windows System Tray.")
        _log(" Press Ctrl+C in console or right-click the tray icon to exit.")
        _log("=" * 70)

        self.tray.start()

        self._listener = keyboard.Listener(on_press=self.on_press, on_release=self.on_release)
        self._listener.start()

        try:
            while not self.stop_event.wait(0.2):
                with self._state_lock:
                    mode = self.active_mode
                    sid = self._active_toggle_sid
                if mode == "TOGGLE" and sid is not None and not self._flush_pending.is_set():
                    self._flush_pending.set()
                    self._audio_exec.submit(self._maybe_flush_toggle_chunk, sid)
        except KeyboardInterrupt:
            _log("\nConsole interrupt (Ctrl+C)...")
        finally:
            self.stop()
            self._audio_exec.shutdown(wait=True)
            self.recorder.close()
            self.audio_queue.put(None)
            self.worker.join()
            _log("[OK] Daemon shut down cleanly.")

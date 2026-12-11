import json
import queue
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
from pynput import keyboard

from dictation.config import AppConfig, load_config
from dictation.daemon import WhisperDictationDaemon
from dictation.injector import TextInjector
from dictation.text_processing import (
    _strip_hallucinations,
    format_punctuation_and_vocabulary,
    load_vocabulary,
)
from dictation.tray import TrayIndicator
from dictation.worker import InferenceWorker


def test_load_config_defaults_and_override(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    example_path = tmp_path / "config.example.json"
    example_path.write_text(json.dumps({"model_size": "medium", "log_transcriptions": True}), encoding="utf-8")

    cfg = load_config(config_path=cfg_path, example_path=example_path)
    assert cfg_path.exists()
    assert cfg.model_size == "medium"
    assert cfg.log_transcriptions is True
    assert cfg.language == "it"


def test_load_config_malformed_fallback(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text("{not valid json", encoding="utf-8")
    cfg = load_config(config_path=cfg_path, example_path=tmp_path / "missing.json")
    assert cfg == AppConfig()


def test_load_vocabulary_validates_types(tmp_path: Path) -> None:
    vocab_path = tmp_path / "vocabulary.json"
    vocab_path.write_text(
        json.dumps({"dictionary": "bad", "initial_prompt_keywords": [123, "FastAPI"]}),
        encoding="utf-8",
    )
    mapping, keywords = load_vocabulary(vocab_path=vocab_path, example_path=tmp_path / "missing.json")
    assert mapping == {}
    assert keywords == ["FastAPI"]


def test_punctuation_and_hallucinations() -> None:
    assert _strip_hallucinations("Sottotitoli creati dalla comunità Amara.org") == ""
    assert _strip_hallucinations("Testo valido. Subtitles by Amara.org") == "Testo valido."

    out_it = format_punctuation_and_vocabulary("a questo punto valutiamo i dati punto", {})
    assert out_it == "A questo punto valutiamo i dati."

    out_en = format_punctuation_and_vocabulary("could you check the dataset question mark", {}, language="en")
    assert out_en == "Could you check the dataset?"


def test_injector_unicode_short_and_clipboard_failure_safety() -> None:
    injector = TextInjector(restore_clipboard=True)
    with (
        patch.object(injector, "_wait_for_physical_release"),
        patch.object(injector, "_send_unicode_text", return_value=True) as mock_unicode,
        patch("dictation.injector.ctypes.windll.user32.keybd_event"),
    ):
        injector.inject("ciao mondo")
        mock_unicode.assert_called_once_with("ciao mondo ")

    long_text = "a" * 350
    with (
        patch.object(injector, "_wait_for_physical_release"),
        patch("dictation.injector.ctypes.windll.user32.keybd_event"),
        patch("dictation.injector.ctypes.windll.user32.IsClipboardFormatAvailable", return_value=1),
        patch("dictation.injector.pyperclip.paste", side_effect=RuntimeError("clipboard locked")),
        patch("dictation.injector.pyperclip.copy") as mock_copy,
        patch.object(injector._kb, "pressed"),
        patch.object(injector._kb, "press"),
        patch.object(injector._kb, "release"),
    ):
        injector.inject(long_text)
        # Copy called only once for pasting; failed paste() must not restore ""
        mock_copy.assert_called_once_with(long_text + " ")


def test_worker_idle_ttl_and_privacy_logging() -> None:
    audio_q: queue.Queue = queue.Queue()
    injector = MagicMock(spec=TextInjector)
    cfg = AppConfig(log_transcriptions=False, model_idle_ttl_sec=60.0)

    worker = InferenceWorker(audio_q, injector, tray=None, config=cfg)
    worker.model = MagicMock()
    worker.batched_model = MagicMock()
    worker._last_used_at = time.monotonic()

    # Recent use prevents idle unload
    worker._unload_model(force=False)
    assert worker.model is not None

    # Expired TTL triggers unload
    worker._last_used_at = time.monotonic() - 120.0
    worker._unload_model(force=False)
    assert worker.model is None


def test_worker_privacy_log_redaction() -> None:
    audio_q: queue.Queue = queue.Queue()
    injector = MagicMock(spec=TextInjector)
    cfg = AppConfig(log_transcriptions=False, min_audio_duration_sec=0.1)
    worker = InferenceWorker(audio_q, injector, tray=None, config=cfg)
    worker.model = MagicMock()
    worker.batched_model = MagicMock()

    with (
        patch.object(worker, "_transcribe_chunk", return_value="segreto aziendale"),
        patch("dictation.worker._log") as mock_log,
    ):
        audio = np.ones(3200, dtype=np.float32)
        audio_q.put((audio, False, "it", None, True))
        audio_q.put(None)
        worker.run()

        logged_messages = " ".join(str(call.args[0]) for call in mock_log.call_args_list if call.args)
        assert "segreto aziendale" not in logged_messages
        assert "chars injected." in logged_messages
        injector.inject.assert_called_once()


def test_tray_icon_cache_reuse() -> None:
    tray = TrayIndicator("A", "Q", "L", lambda: None, config=AppConfig(show_tray_icon=True))
    if tray._enabled:
        img1 = tray._get_cached_image(tray.COLOR_IDLE_IT)
        img2 = tray._get_cached_image(tray.COLOR_IDLE_IT)
        assert img1 is img2
        tray.stop()


def test_daemon_hotkeys_and_idempotent_stop() -> None:
    cfg = AppConfig(show_tray_icon=False, sound_theme="mute")
    with (
        patch("dictation.daemon.AudioStreamRecorder") as mock_rec_cls,
        patch("dictation.daemon.InferenceWorker") as mock_worker_cls,
        patch(
            "dictation.daemon.ctypes.windll.user32.GetAsyncKeyState",
            side_effect=lambda vk: 0x8000 if vk == 0x12 else 0,
        ),
    ):
        mock_rec_cls.return_value.device_name = "MockMic"
        mock_rec_cls.return_value.device_index = 0
        mock_worker_cls.return_value.vocab_mapping = {}

        daemon = WhisperDictationDaemon(config=cfg)
        try:
            # ALT + L switches language
            daemon.on_press(keyboard.Key.alt_l)
            daemon.on_press(keyboard.KeyCode.from_vk(76))
            assert daemon.current_language == "en"
            daemon.on_release(keyboard.KeyCode.from_vk(76))

            # ALT + A hold mode
            daemon.on_press(keyboard.KeyCode.from_vk(65))
            assert daemon.active_mode == "HOLD"
            daemon.on_release(keyboard.KeyCode.from_vk(65))
            assert daemon.active_mode is None

            # ALT + Q toggle mode
            daemon.on_press(keyboard.KeyCode.from_vk(81))
            assert daemon.active_mode == "TOGGLE"
            daemon.on_release(keyboard.KeyCode.from_vk(81))
            daemon.on_press(keyboard.KeyCode.from_vk(81))
            assert daemon.active_mode is None

            # stop() is idempotent
            daemon.stop()
            daemon.stop()
            assert daemon.stop_event.is_set()
        finally:
            daemon._audio_exec.shutdown(wait=True)

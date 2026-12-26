import json
import queue
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from pynput import keyboard

from dictation.audio import AudioStreamRecorder, _normalize_audio_chunk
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
    assert _strip_hallucinations("Grazie per aver guardato.") == ""
    assert _strip_hallucinations("Frase dettata. Thank you for watching!") == "Frase dettata."
    assert _strip_hallucinations("Trascrizione in italiano con punteggiatura corretta, maiuscole dopo il punto e termini tecnici. Ciao") == "Ciao"

    out_it = format_punctuation_and_vocabulary("a questo punto valutiamo i dati punto", {})
    assert out_it == "A questo punto valutiamo i dati."

    out_en = format_punctuation_and_vocabulary("could you check the dataset question mark", {}, language="en")
    assert out_en == "Could you check the dataset?"

    assert format_punctuation_and_vocabulary("ma ma non possiamo cambiarlo", {}) == "Ma non possiamo cambiarlo."
    assert format_punctuation_and_vocabulary("risultato molto molto buono", {}) == "Risultato molto molto buono."
    assert format_punctuation_and_vocabulary("aggiorna il readmedia senza pusciare", {"readmedia": "README", "pusciare": "pushare"}) == "Aggiorna il README senza pushare."


def test_audio_normalization_noise_floor_and_gain_cap() -> None:
    low_noise = np.full(1600, 0.02, dtype=np.float32)
    np.testing.assert_array_equal(_normalize_audio_chunk(low_noise), low_noise)

    quiet_speech = np.full(1600, 0.05, dtype=np.float32)
    normalized = _normalize_audio_chunk(quiet_speech)
    assert np.allclose(normalized, 0.40, atol=1e-5)


def test_worker_anti_hallucination_transcribe_params() -> None:
    audio_q: queue.Queue = queue.Queue()
    injector = MagicMock(spec=TextInjector)
    worker = InferenceWorker(audio_q, injector, tray=None, config=AppConfig())
    mock_model = MagicMock()
    mock_model.transcribe.return_value = ([], None)
    worker.model = mock_model

    audio = np.ones(16000, dtype=np.float32) * 0.2
    worker._transcribe_chunk(audio, "it", context_tail="allucinazione precedente")

    _, kwargs = mock_model.transcribe.call_args
    assert kwargs["beam_size"] == 5
    assert kwargs["without_timestamps"] is False
    assert kwargs["hallucination_silence_threshold"] == 0.8
    assert kwargs["compression_ratio_threshold"] == 2.4
    assert kwargs["log_prob_threshold"] == -1.0
    assert kwargs["no_speech_threshold"] == 0.5
    assert kwargs["hotwords"] is None
    assert kwargs["vad_parameters"]["threshold"] == 0.35
    assert kwargs["vad_parameters"]["min_speech_duration_ms"] == 120
    assert kwargs["vad_parameters"]["speech_pad_ms"] == 350
    assert "allucinazione precedente" not in kwargs["initial_prompt"]


def test_worker_max_new_tokens_respects_whisper_context_limit() -> None:
    audio_q: queue.Queue = queue.Queue()
    injector = MagicMock(spec=TextInjector)
    worker = InferenceWorker(audio_q, injector, tray=None, config=AppConfig())

    fake_tokenizer = MagicMock()
    fake_tokenizer.encode.return_value = MagicMock(ids=[0] * 32)
    mock_model = MagicMock()
    mock_model.max_length = 448
    mock_model.hf_tokenizer = fake_tokenizer
    mock_model.transcribe.return_value = ([], None)
    mock_batched = MagicMock()
    mock_batched.transcribe.return_value = ([], None)
    worker.model = mock_model
    worker.batched_model = mock_batched

    # Audio da 25s (sopra la vecchia soglia di crash ~19s)
    audio_25s = np.ones(16000 * 25, dtype=np.float32) * 0.2
    worker._transcribe_chunk(audio_25s, "it")
    _, kwargs_25s = mock_model.transcribe.call_args
    assert kwargs_25s["max_new_tokens"] == 408
    assert kwargs_25s["max_new_tokens"] + 36 <= 448

    # Audio da 40s (batched) con prompt eccezionalmente lungo (viene troncato da faster-whisper a 223 token)
    fake_tokenizer.encode.return_value = MagicMock(ids=[0] * 300)
    audio_40s = np.ones(16000 * 40, dtype=np.float32) * 0.2
    worker._transcribe_chunk(audio_40s, "it")
    _, kwargs_40s = mock_batched.transcribe.call_args
    assert kwargs_40s["max_new_tokens"] == 217
    assert kwargs_40s["max_new_tokens"] + 223 <= 448

    # Fallback senza hf_tokenizer esposto
    mock_model.hf_tokenizer = None
    worker._transcribe_chunk(audio_25s, "it")
    _, kwargs_fallback = mock_model.transcribe.call_args
    assert kwargs_fallback["max_new_tokens"] < 412


def test_audio_recorder_stop_tail_grace() -> None:
    with patch("dictation.audio.resolve_audio_device", return_value=(0, "MockMic")):
        recorder = AudioStreamRecorder()
    recorder._recording.set()
    with patch("dictation.audio.time.sleep") as mock_sleep:
        out = recorder.stop()
    assert out is None
    mock_sleep.assert_called_once_with(0.15)


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 SendInput and clipboard APIs")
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


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 GetAsyncKeyState modifier pruning")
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

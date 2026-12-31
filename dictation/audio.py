import logging
import queue
import threading
import time
from typing import Optional

import numpy as np

try:
    import sounddevice as sd
except Exception:
    sd = None

from dictation.config import AppConfig, _log

_DEFAULT_CONFIG = AppConfig()


def resolve_audio_device(
    pattern_or_id: Optional[str | int] = _DEFAULT_CONFIG.mic_device_pattern,
    target_sample_rate: int = _DEFAULT_CONFIG.sample_rate,
) -> tuple[Optional[int], str]:
    """Resolve virtual or hardware microphone interfaces compatible with Whisper's 16kHz mono input."""
    if sd is None:
        return None, "Audio Unavailable"
    if pattern_or_id is None:
        try:
            default_idx = sd.default.device[0]
            name = sd.query_devices(default_idx)["name"]
            return default_idx, f"Default ({name})"
        except Exception:
            return None, "System Default"

    if isinstance(pattern_or_id, int):
        try:
            name = sd.query_devices(pattern_or_id)["name"]
            return pattern_or_id, name
        except Exception:
            return None, "Default (indice non valido)"

    devices = sd.query_devices()
    matches = []
    for idx, d in enumerate(devices):
        if d["max_input_channels"] > 0 and pattern_or_id.lower() in d["name"].lower():
            try:
                sd.check_input_settings(device=idx, samplerate=target_sample_rate, channels=1)
                matches.append((idx, d["name"]))
            except Exception:
                pass

    if matches:
        selected_idx, selected_name = matches[0]
        return selected_idx, selected_name

    try:
        default_idx = sd.default.device[0]
        name = sd.query_devices(default_idx)["name"]
        return default_idx, f"Default Fallback ({name})"
    except Exception:
        return None, "Default di sistema"


def _normalize_audio_chunk(audio_data: np.ndarray) -> np.ndarray:
    """Normalizza l'ampiezza sul 99.5° percentile strided con tetto al guadagno per evitare amplificazione del rumore."""
    if audio_data.size == 0:
        return audio_data
    sample_view = audio_data[::8] if len(audio_data) >= 8192 else audio_data
    ref_amp = float(np.percentile(np.abs(sample_view), 99.5))
    if ref_amp > 0.035:
        gain = min(8.0, 0.90 / ref_amp)
        return np.clip(audio_data * gain, -0.98, 0.98)
    return audio_data


class AudioStreamRecorder:
    def __init__(
        self,
        sample_rate: int = _DEFAULT_CONFIG.sample_rate,
        device_pattern: Optional[str | int] = _DEFAULT_CONFIG.mic_device_pattern,
        min_audio_duration_sec: float = _DEFAULT_CONFIG.min_audio_duration_sec,
    ):
        self.sample_rate = sample_rate
        self.device_pattern = device_pattern
        self.min_audio_duration_sec = min_audio_duration_sec
        self._recording = threading.Event()
        self._first_frame_event = threading.Event()
        self._frame_queue: queue.SimpleQueue[np.ndarray] = queue.SimpleQueue()
        self.device_index, self.device_name = resolve_audio_device(device_pattern, self.sample_rate)
        self.stream: Optional[sd.InputStream] = None

    def _audio_callback(self, indata: np.ndarray, frames_count: int, time_info, status) -> None:
        # SimpleQueue evita lock nel thread audio real-time riducendo il rischio di buffer drop
        if self._recording.is_set():
            self._frame_queue.put(indata.copy())
            self._first_frame_event.set()

    def _open_stream(self) -> None:
        if sd is None:
            raise RuntimeError("Audio backend (sounddevice/PortAudio) is unavailable.")
        for attempt in range(2):
            try:
                self.stream = sd.InputStream(
                    device=self.device_index,
                    samplerate=self.sample_rate,
                    channels=1,
                    dtype="float32",
                    callback=self._audio_callback,
                )
                self.stream.start()
                return
            except Exception as exc:
                self._close_stream()
                if attempt == 0:
                    # Dopo standby o cambio cuffie l'indice precedente può risultare invalido
                    self.device_index, self.device_name = resolve_audio_device(
                        self.device_pattern, self.sample_rate
                    )
                else:
                    _log(f"[!] Impossibile avviare lo stream audio ({exc}).", logging.ERROR)
                    raise

    def _close_stream(self) -> None:
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None

    def drain_frames(self) -> Optional[np.ndarray]:
        """Estrae i frame accumulati finora senza interrompere lo stream attivo."""
        frames: list[np.ndarray] = []
        while not self._frame_queue.empty():
            try:
                frames.append(self._frame_queue.get_nowait())
            except queue.Empty:
                break
        if not frames:
            return None
        return np.concatenate(frames, axis=0).flatten()

    def start(self) -> None:
        self.drain_frames()
        self._first_frame_event.clear()
        if self.stream is None or not self.stream.active:
            self._open_stream()
        self._recording.set()
        # Attende il primo frame reale dal driver prima di restituire il controllo al daemon (che suona "start")
        self._first_frame_event.wait(timeout=0.15)

    def stop(self, normalize: bool = True) -> Optional[np.ndarray]:
        if self._recording.is_set():
            # Coda di 150ms per catturare le ultime sillabe ancora nel buffer hardware/DSP
            time.sleep(0.15)
        self._recording.clear()
        self._close_stream()

        audio_data = self.drain_frames()
        if audio_data is None:
            return None

        if not normalize:
            return audio_data

        duration = len(audio_data) / self.sample_rate
        if duration < self.min_audio_duration_sec:
            return None

        return _normalize_audio_chunk(audio_data)

    def close(self) -> None:
        self._recording.clear()
        self._close_stream()

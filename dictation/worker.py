import gc
import logging
import queue
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Optional

import numpy as np
from faster_whisper import BatchedInferencePipeline, WhisperModel

from dictation.config import VOCAB_EXAMPLE_PATH, VOCAB_PATH, AppConfig, _log
from dictation.injector import TextInjector
from dictation.text_processing import (
    CompiledVocab,
    _compile_vocab_matcher,
    _strip_hallucinations,
    format_punctuation_and_vocabulary,
    load_vocabulary,
)
from dictation.tray import TrayIndicator

_DEFAULT_CONFIG = AppConfig()


class InferenceWorker(threading.Thread):
    def __init__(
        self,
        audio_queue: queue.Queue,
        injector: TextInjector,
        tray: Optional[TrayIndicator] = None,
        config: AppConfig = _DEFAULT_CONFIG,
    ):
        super().__init__(daemon=True)
        self.audio_queue = audio_queue
        self.injector = injector
        self.tray = tray
        self.config = config
        self.model: Optional[WhisperModel] = None
        self.batched_model: Optional[BatchedInferencePipeline] = None
        self.vocab_mapping: dict[str, str] = {}
        self._compiled_vocab: Optional[CompiledVocab] = None
        self._vocab_mtime_ns: Optional[int] = None
        self._keywords: list[str] = []
        self.initial_prompt_it: str = ""
        self.initial_prompt_en: str = ""
        self.hotwords: str = ""
        self._session_chunks: dict[int, list[str]] = {}
        self._session_context: dict[int, str] = {}
        self._model_lock = threading.Lock()
        self._last_used_at: float = 0.0
        self._load_exec = ThreadPoolExecutor(max_workers=1, thread_name_prefix="model_load")
        self._loading_future: Optional[Future[None]] = None
        self._reload_vocabulary()

    def _pack_hotwords(self, keywords: list[str], max_tokens: int = 145) -> str:
        """Alterna testa e coda del lessico per coprire sia business sia dev/AI entro 145 token BPE."""
        if not keywords:
            return ""
        interleaved: list[str] = []
        left, right = 0, len(keywords) - 1
        while left <= right:
            interleaved.append(keywords[left])
            if left != right:
                interleaved.append(keywords[right])
            left += 1
            right -= 1

        tokenizer = getattr(self.model, "hf_tokenizer", None) if self.model is not None else None
        if tokenizer is None:
            return " ".join(interleaved[:45])

        selected: list[str] = []
        used_tokens = 0
        for kw in interleaved:
            tok_count = len(tokenizer.encode(" " + kw, add_special_tokens=False).ids)
            if used_tokens + tok_count > max_tokens:
                continue
            selected.append(kw)
            used_tokens += tok_count
        return " ".join(selected)

    def _reload_vocabulary(self) -> None:
        target = VOCAB_PATH if VOCAB_PATH.exists() else VOCAB_EXAMPLE_PATH
        try:
            current_mtime = target.stat().st_mtime_ns if target.exists() else None
        except OSError:
            current_mtime = None

        if self._compiled_vocab is not None and current_mtime == self._vocab_mtime_ns:
            return

        self.vocab_mapping, self._keywords = load_vocabulary()
        self._compiled_vocab = _compile_vocab_matcher(self.vocab_mapping)
        self._vocab_mtime_ns = current_mtime

        # Prompt stilistici brevi (~18 token) per lasciare ~300 token utili al parlato per chunk
        self.initial_prompt_it = (
            "Trascrizione in italiano con punteggiatura corretta, maiuscole dopo il punto e termini tecnici."
        )
        self.initial_prompt_en = (
            "Transcription in English with accurate punctuation, capitalized sentences, and technical terminology."
        )
        self.hotwords = self._pack_hotwords(self._keywords, max_tokens=145)

    def _load_model(self) -> None:
        device = self.config.device
        compute_type = self.config.compute_type

        try:
            _log(f"[*] Initializing CTranslate2 ({self.config.model_size} on {device} - {compute_type})...")
            self.model = WhisperModel(self.config.model_size, device=device, compute_type=compute_type)
            self.batched_model = BatchedInferencePipeline(self.model)
            dummy = np.zeros(self.config.sample_rate, dtype=np.float32)
            # Include vad_filter in warm-up so Silero VAD ONNX loads before the first dictation
            list(self.model.transcribe(dummy, beam_size=1, vad_filter=True, without_timestamps=True)[0])
            _log("[OK] Model and Silero VAD ready for low-latency dictation.")
        except Exception as exc:
            _log(f"[!] CUDA error ({exc}). Falling back to CPU INT8...", logging.WARNING)
            self.model = WhisperModel(self.config.model_size, device="cpu", compute_type="int8")
            self.batched_model = BatchedInferencePipeline(self.model)
            dummy = np.zeros(self.config.sample_rate, dtype=np.float32)
            list(self.model.transcribe(dummy, beam_size=1, vad_filter=True, without_timestamps=True)[0])
            _log("[OK] CPU model ready.")

        # Re-pack hotwords with the actual BPE tokenizer on the next transcription
        self._vocab_mtime_ns = None
        self._last_used_at = time.monotonic()

    def _ensure_model_loaded(self) -> None:
        with self._model_lock:
            if self.model is None:
                self._load_model()
            self._last_used_at = time.monotonic()

    def ensure_model_async(self) -> None:
        """Warm up the model in parallel while the user is speaking."""
        with self._model_lock:
            if self.model is not None:
                self._last_used_at = time.monotonic()
                return
            if self._loading_future is None or self._loading_future.done():
                self._loading_future = self._load_exec.submit(self._ensure_model_loaded)

    def _unload_model(self, force: bool = False) -> None:
        with self._model_lock:
            if self.model is None:
                return
            if not force and (time.monotonic() - self._last_used_at) < self.config.model_idle_ttl_sec:
                return
            self.batched_model = None
            self.model = None
            gc.collect()
            _log("[*] Model unloaded from VRAM after idle timeout.")

    def _transcribe_chunk(self, audio_data: np.ndarray, active_lang: str, context_tail: str = "") -> str:
        if self.model is None:
            raise RuntimeError("Model is not loaded")

        duration_sec = len(audio_data) / self.config.sample_rate
        base_prompt = self.initial_prompt_en if active_lang == "en" else self.initial_prompt_it
        prompt = f"{base_prompt} {context_tail}".strip() if context_tail else base_prompt

        # Limita i token generabili alla durata reale per stroncare sul nascere eventuali loop del decoder
        max_new_tokens = min(240, max(48, int(duration_sec * 15) + 24))
        transcribe_kwargs: dict[str, Any] = dict(
            beam_size=3,
            language=active_lang,
            temperature=0.0,
            repetition_penalty=1.05,
            compression_ratio_threshold=2.2,
            condition_on_previous_text=False,
            without_timestamps=True,
            vad_filter=True,
            vad_parameters=dict(min_silence_duration_ms=400, speech_pad_ms=250),
            initial_prompt=prompt,
            hotwords=self.hotwords or None,
            max_new_tokens=max_new_tokens,
        )

        if duration_sec >= self.config.batched_audio_threshold_sec and self.batched_model is not None:
            segments, _ = self.batched_model.transcribe(
                audio_data,
                batch_size=self.config.batch_size,
                **transcribe_kwargs,
            )
        else:
            segments, _ = self.model.transcribe(audio_data, **transcribe_kwargs)

        raw_text = "".join(seg.text for seg in segments).strip()
        return _strip_hallucinations(raw_text)

    def run(self) -> None:
        while True:
            try:
                item = self.audio_queue.get(timeout=5.0)
            except queue.Empty:
                self._unload_model(force=False)
                continue

            if item is None:
                self._unload_model(force=True)
                self._load_exec.shutdown(wait=False)
                self.audio_queue.task_done()
                break

            if len(item) == 5:
                audio_data, erase_ghost, req_lang, session_id, is_final = item
            elif len(item) == 3:
                audio_data, erase_ghost, req_lang = item
                session_id, is_final = None, True
            else:
                audio_data, erase_ghost = item
                req_lang, session_id, is_final = self.config.language, None, True

            active_lang = req_lang if req_lang in ("it", "en") else "it"
            t0 = time.perf_counter()
            try:
                if self.tray and is_final:
                    self.tray.set_state("transcribing")

                context_tail = self._session_context.get(session_id, "") if session_id is not None else ""
                chunk_text = ""
                if (
                    audio_data is not None
                    and len(audio_data) / self.config.sample_rate >= self.config.min_audio_duration_sec
                ):
                    self._ensure_model_loaded()
                    self._reload_vocabulary()
                    chunk_text = self._transcribe_chunk(audio_data, active_lang, context_tail=context_tail)
                    self._last_used_at = time.monotonic()
                else:
                    self._reload_vocabulary()

                if not is_final and session_id is not None:
                    if chunk_text:
                        self._session_chunks.setdefault(session_id, []).append(chunk_text)
                        self._session_context[session_id] = chunk_text[-120:]
                    continue

                if session_id is not None:
                    chunks = self._session_chunks.pop(session_id, [])
                    self._session_context.pop(session_id, None)
                    if chunk_text:
                        chunks.append(chunk_text)
                    raw_text = " ".join(chunks).strip()
                else:
                    raw_text = chunk_text

                transcription = format_punctuation_and_vocabulary(
                    raw_text,
                    self.vocab_mapping,
                    compiled_vocab=self._compiled_vocab,
                    language=active_lang,
                )
                latency_ms = (time.perf_counter() - t0) * 1000

                if transcription:
                    if self.config.log_transcriptions:
                        _log(f"[Dettatura ({latency_ms:.1f}ms)]: {transcription}")
                    else:
                        _log(f"[Dettatura ({latency_ms:.1f}ms)]: {len(transcription)} chars injected.")
                    self.injector.inject(transcription, erase_ghost_char=erase_ghost)
                else:
                    _log(f"[-] Nessun parlato rilevato ({latency_ms:.1f}ms).")
            except Exception as e:
                _log(f"[!] Errore durante l'inferenza: {e}", logging.ERROR)
            finally:
                if self.tray and is_final:
                    self.tray.set_state("idle")
                self.audio_queue.task_done()

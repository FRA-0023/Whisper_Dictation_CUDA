import ctypes
import logging
import sys

from dictation.config import (
    AppConfig,
    _log,
    acquire_single_instance_mutex,
    configure_stdio_utf8,
    load_config,
    register_cuda_dlls,
)

register_cuda_dlls()
configure_stdio_utf8()

from dictation.audio import AudioStreamRecorder, _normalize_audio_chunk, resolve_audio_device  # noqa: E402
from dictation.daemon import WhisperDictationDaemon  # noqa: E402
from dictation.injector import TextInjector  # noqa: E402
from dictation.text_processing import (  # noqa: E402
    CompiledVocab,
    _compile_vocab_matcher,
    _strip_hallucinations,
    format_punctuation_and_vocabulary,
    load_vocabulary,
)
from dictation.tray import TrayIndicator  # noqa: E402
from dictation.worker import InferenceWorker  # noqa: E402

__all__ = [
    "AppConfig",
    "AudioStreamRecorder",
    "CompiledVocab",
    "InferenceWorker",
    "TextInjector",
    "TrayIndicator",
    "WhisperDictationDaemon",
    "_compile_vocab_matcher",
    "_normalize_audio_chunk",
    "_strip_hallucinations",
    "format_punctuation_and_vocabulary",
    "load_config",
    "load_vocabulary",
    "resolve_audio_device",
]


def main() -> None:
    mutex = acquire_single_instance_mutex()
    if not mutex:
        _log("[!] Another instance of Whisper Dictation is already running. Exiting.")
        sys.exit(0)
    try:
        config = load_config()
        daemon = WhisperDictationDaemon(config=config)
        daemon.run()
    except Exception as exc:
        _log(f"[!] Fatal daemon error: {exc}", logging.ERROR)
        raise
    finally:
        if mutex and sys.platform == "win32":
            try:
                ctypes.windll.kernel32.ReleaseMutex(mutex)
                ctypes.windll.kernel32.CloseHandle(mutex)
            except Exception:
                pass


if __name__ == "__main__":
    main()

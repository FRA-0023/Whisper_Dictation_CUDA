import ctypes
import json
import logging
import math
import os
import shutil
import sys
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
LOG_PATH = BASE_DIR / "whisper_dictation.log"
VOCAB_PATH = BASE_DIR / "vocabulary.json"
VOCAB_EXAMPLE_PATH = BASE_DIR / "vocabulary.example.json"
CONFIG_PATH = BASE_DIR / "config.json"
CONFIG_EXAMPLE_PATH = BASE_DIR / "config.example.json"

MUTEX_NAME = "Local\\WhisperDictationDaemon_SingleInstanceMutex"

SHORT_LABEL = "ALT + A"
SHORT_CHORD = {"alt", "a"}

LONG_LABEL = "ALT + Q"
LONG_CHORDS = [{"alt", "q"}]

LANG_TOGGLE_LABEL = "ALT + L"
LANG_TOGGLE_CHORDS = [{"alt", "l"}]

SOUND_PROFILES: dict[str, dict[str, str]]
if sys.platform == "win32":
    MEDIA_DIR = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Media"
    SOUND_PROFILES = {
        "speech": {
            "start": str(MEDIA_DIR / "Speech On.wav"),
            "stop": str(MEDIA_DIR / "Speech Off.wav"),
        },
        "subtle": {
            "start": str(MEDIA_DIR / "Windows Navigation Start.wav"),
            "stop": str(MEDIA_DIR / "Windows Pop-up Blocked.wav"),
        },
    }
else:
    SOUND_PROFILES = {}


@dataclass(frozen=True)
class AppConfig:
    model_size: str = "small"
    device: str = "cuda"
    compute_type: str = "float16"
    language: str = "it"
    sample_rate: int = 16000
    min_audio_duration_sec: float = 0.35
    batched_audio_threshold_sec: float = 28.0
    batch_size: int = 4
    model_idle_ttl_sec: float = 180.0
    mic_device_pattern: Optional[str | int] = "AI Noise-cancelling"
    sound_theme: str = "speech"
    restore_clipboard: bool = True
    show_tray_icon: bool = True
    log_transcriptions: bool = False


_logger = logging.getLogger("whisper_dictation")
_logger.setLevel(logging.INFO)
if not _logger.handlers:
    try:
        _fh = RotatingFileHandler(LOG_PATH, maxBytes=1_048_576, backupCount=2, encoding="utf-8")
        _fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        _logger.addHandler(_fh)
    except OSError:
        pass


def _log(msg: str, level: int = logging.INFO) -> None:
    """Write logs to disk even when running headlessly under pythonw.exe."""
    _logger.log(level, msg)
    if sys.stdout is not None:
        try:
            print(msg, flush=True)
        except Exception:
            pass


def register_cuda_dlls() -> None:
    """Resolve CUDA runtime binaries from isolated pip wheels inside the venv."""
    if sys.platform != "win32":
        return
    site_packages = Path(sys.prefix) / "Lib" / "site-packages"
    for bin_dir in site_packages.glob("nvidia/*/bin"):
        if bin_dir.is_dir():
            try:
                os.add_dll_directory(str(bin_dir))
                os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
            except Exception:
                pass


def configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfig = getattr(stream, "reconfigure", None)
        if callable(reconfig):
            try:
                reconfig(encoding="utf-8")
            except Exception:
                pass


def acquire_single_instance_mutex():
    if sys.platform != "win32":
        return True
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    mutex = kernel32.CreateMutexW(None, True, MUTEX_NAME)
    last_error = kernel32.GetLastError()
    ERROR_ALREADY_EXISTS = 183
    if last_error == ERROR_ALREADY_EXISTS or not mutex:
        if mutex:
            kernel32.CloseHandle(mutex)
        return None
    return mutex


def play_soft_sound(action: str, sound_theme: str = "speech") -> None:
    if sys.platform != "win32":
        return
    import winsound

    if sound_theme in SOUND_PROFILES:
        path = SOUND_PROFILES[sound_theme].get(action)
        if path and os.path.exists(path):
            try:
                winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC)
            except Exception:
                pass


def _coerce_int(value: Any, default: int, minimum: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= minimum else default


def _coerce_float(value: Any, default: float, minimum: float, inclusive: bool = True) -> float:
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    if inclusive:
        return parsed if parsed >= minimum else default
    return parsed if parsed > minimum else default


def load_config(
    config_path: Path = CONFIG_PATH,
    example_path: Path = CONFIG_EXAMPLE_PATH,
) -> AppConfig:
    """Load runtime config from config.json, bootstrapping from config.example.json on first run."""
    if not config_path.exists() and example_path.exists():
        try:
            shutil.copyfile(example_path, config_path)
        except OSError:
            pass

    target = config_path if config_path.exists() else example_path
    if not target.exists():
        return AppConfig()

    try:
        with open(target, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return AppConfig()
    except Exception as exc:
        _log(f"[!] Errore nel caricamento di config.json: {exc}", logging.WARNING)
        return AppConfig()

    defaults = AppConfig()
    lang = raw.get("language", defaults.language)
    if lang not in ("it", "en"):
        lang = defaults.language

    mic_pattern = raw.get("mic_device_pattern", defaults.mic_device_pattern)
    if mic_pattern is not None and (isinstance(mic_pattern, bool) or not isinstance(mic_pattern, (str, int))):
        mic_pattern = defaults.mic_device_pattern

    return AppConfig(
        model_size=str(raw.get("model_size", defaults.model_size)),
        device=str(raw.get("device", defaults.device)),
        compute_type=str(raw.get("compute_type", defaults.compute_type)),
        language=lang,
        sample_rate=_coerce_int(raw.get("sample_rate", defaults.sample_rate), defaults.sample_rate, minimum=8000),
        min_audio_duration_sec=_coerce_float(
            raw.get("min_audio_duration_sec", defaults.min_audio_duration_sec),
            defaults.min_audio_duration_sec,
            minimum=0.0,
        ),
        batched_audio_threshold_sec=_coerce_float(
            raw.get("batched_audio_threshold_sec", defaults.batched_audio_threshold_sec),
            defaults.batched_audio_threshold_sec,
            minimum=0.0,
            inclusive=False,
        ),
        batch_size=_coerce_int(raw.get("batch_size", defaults.batch_size), defaults.batch_size, minimum=1),
        model_idle_ttl_sec=_coerce_float(
            raw.get("model_idle_ttl_sec", defaults.model_idle_ttl_sec),
            defaults.model_idle_ttl_sec,
            minimum=0.0,
        ),
        mic_device_pattern=mic_pattern,
        sound_theme=str(raw.get("sound_theme", defaults.sound_theme)),
        restore_clipboard=bool(raw.get("restore_clipboard", defaults.restore_clipboard)),
        show_tray_icon=bool(raw.get("show_tray_icon", defaults.show_tray_icon)),
        log_transcriptions=bool(raw.get("log_transcriptions", defaults.log_transcriptions)),
    )

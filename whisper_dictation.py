import os
import sys
import re
import json
import time
import queue
import ctypes
import logging
import winsound
import threading
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

# ARCHITETTURA: Risoluzione dinamica dei binari runtime CUDA (cuBLAS, cuDNN) distribuiti
# tramite wheels pip isolate all'interno del virtual environment.
# Consente l'esecuzione di CTranslate2 su GPU NVIDIA (WDDM/Windows) senza richiedere
# l'installazione globale del CUDA Toolkit o privilegi di amministratore.
def _register_cuda_dlls() -> None:
    site_packages = Path(sys.prefix) / "Lib" / "site-packages"
    for bin_dir in site_packages.glob("nvidia/*/bin"):
        if bin_dir.is_dir():
            try:
                os.add_dll_directory(str(bin_dir))
                os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
            except Exception:
                pass

_register_cuda_dlls()

# PERFORMANCE: Garanzia encoding standard UTF-8 su console Windows cp1252/cp437
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

LOG_PATH = Path(__file__).parent / "whisper_dictation.log"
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
    """Registra su file anche quando il demone gira senza console sotto pythonw.exe."""
    _logger.log(level, msg)
    if sys.stdout is not None:
        try:
            print(msg, flush=True)
        except Exception:
            pass

import numpy as np
import sounddevice as sd
import pyperclip
from pynput import keyboard
from faster_whisper import BatchedInferencePipeline, WhisperModel

# Gestore opzionale Tray Icon visiva Windows
try:
    import pystray
    from PIL import Image, ImageDraw
    HAS_TRAY = True
except ImportError:
    HAS_TRAY = False

# ARCHITETTURA: Single-instance lock via Win32 Named Mutex (kernel32).
# Previene l'esecuzione accidentale di istanze multiple concorrenti che causerebbero
# conflitti sul microfono, race condition sui global key listener e sovrascritture di clipboard.
MUTEX_NAME = "Local\\WhisperDictationDaemon_SingleInstanceMutex"

def _acquire_single_instance_mutex():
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

# ==============================================================================
# CONFIGURAZIONE RUNTIME
# ==============================================================================
MODEL_SIZE = "small"            # "small" (~244M param, ~940MB VRAM, ~168ms) - Alta precisione italiano e parlato rapido
DEVICE = "cuda"                 # "cuda" (fallback automatico su "cpu" in caso di anomalie)
COMPUTE_TYPE = "float16"        # "float16" su CUDA per massima throughput; "int8" su CPU
LANGUAGE = "it"                 # "it" per lingua italiana esplicita; None per auto-detection
SAMPLE_RATE = 16000             # Standard nativo per modelli Whisper (16kHz mono)
MIN_AUDIO_DURATION_SEC = 0.35   # Filtro passa-alto temporale: sopprime falsi positivi/micro-click
BATCHED_AUDIO_THRESHOLD_SEC = 28.0  # Sopra ~28s i chunk VAD vengono eseguiti in batch su GPU
BATCH_SIZE = 4                  # Batch ridotto per accelerare dettature lunghe senza picchi VRAM

# ==============================================================================
# CONFIGURAZIONE AUDIO INPUT & MICROFONO (AI Noise-cancelling)
# ==============================================================================
# Filtro di ricerca per la periferica microfonica:
# - None: utilizza il microfono predefinito di Windows
# - str: ricerca testuale (es. "AI Noise-cancelling") agganciando la prima interfaccia
#        compatibile a 16kHz (es. ASUS AI Noise-cancelling, NVIDIA Broadcast, Realtek)
# - int: indice hardware specifico da sounddevice
MIC_DEVICE_PATTERN = "AI Noise-cancelling"

def resolve_audio_device(pattern_or_id: Optional[str | int] = MIC_DEVICE_PATTERN, target_sample_rate: int = SAMPLE_RATE) -> tuple[Optional[int], str]:
    """
    # ARCHITETTURA: Risoluzione dinamica della periferica microfonica.
    # Consente di agganciare periferiche virtuali avanzate con cancellazione rumore
    # (es. ASUS AI Noise-cancelling, NVIDIA Broadcast, Realtek AI) selezionando
    # l'interfaccia host compatibile con il sample rate nativo di Whisper (16kHz mono).
    """
    if pattern_or_id is None:
        try:
            default_idx = sd.default.device[0]
            name = sd.query_devices(default_idx)["name"]
            return default_idx, f"Default ({name})"
        except Exception:
            return None, "Default di sistema"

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

# Combinazioni tasti: ALT + A (Breve), ALT + Q (Lungo) e ALT + L (Toggle lingua IT/EN)
SHORT_LABEL = "ALT + A"
SHORT_CHORD = {"alt", "a"}

LONG_LABEL = "ALT + Q"
LONG_CHORDS = [{"alt", "q"}]

LANG_TOGGLE_LABEL = "ALT + L"
LANG_TOGGLE_CHORDS = [{"alt", "l"}]

# ==============================================================================
# PROFILO FEEDBACK ACUSTICO SOFT & CHILL (Zero Beep Robotici)
# ==============================================================================
SOUND_THEME = "speech"          # "speech" (chime vellutato Windows), "subtle", o "mute"
RESTORE_CLIPBOARD = True        # Ripristina gli appunti originali dopo l'iniezione del testo
SHOW_TRAY_ICON = True           # Mostra icona visiva dinamica nell'area notifiche (System Tray)

MEDIA_DIR = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Media"
SOUND_PROFILES = {
    "speech": {
        "start": str(MEDIA_DIR / "Speech On.wav"),
        "stop": str(MEDIA_DIR / "Speech Off.wav"),
    },
    "subtle": {
        "start": str(MEDIA_DIR / "Windows Navigation Start.wav"),
        "stop": str(MEDIA_DIR / "Windows Pop-up Blocked.wav"),
    }
}

def _play_soft_sound(action: str) -> None:
    if SOUND_THEME in SOUND_PROFILES:
        path = SOUND_PROFILES[SOUND_THEME].get(action)
        if path and os.path.exists(path):
            try:
                winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC)
            except Exception:
                pass

# ==============================================================================
# GESTIONE VOCABOLARIO ESTERNO & DOMAIN BIASING (vocabulary.json)
# ==============================================================================
VOCAB_PATH = Path(__file__).parent / "vocabulary.json"
VOCAB_EXAMPLE_PATH = Path(__file__).parent / "vocabulary.example.json"

def load_vocabulary() -> tuple[dict[str, str], list[str]]:
    """
    # ARCHITETTURA: Carica dinamicamente il vocabolario personalizzato da vocabulary.json.
    # Se il file locale privato vocabulary.json non esiste (es. clone pulito da GitHub),
    # effettua il bootstrap automatico copiando vocabulary.example.json.
    """
    import shutil
    if not VOCAB_PATH.exists() and VOCAB_EXAMPLE_PATH.exists():
        try:
            shutil.copyfile(VOCAB_EXAMPLE_PATH, VOCAB_PATH)
        except Exception:
            pass

    target = VOCAB_PATH if VOCAB_PATH.exists() else VOCAB_EXAMPLE_PATH
    if not target.exists():
        return {}, []
    try:
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data.get("dictionary", {}), data.get("initial_prompt_keywords", [])
    except Exception as e:
        print(f"[!] Errore nel caricamento del vocabolario: {e}")
        return {}, []

# Motore di punteggiatura e vocabolario pre-compilato
CompiledVocab = tuple[Optional[re.Pattern], dict[str, str], list[tuple[re.Pattern, str]]]

_MULTI_WORD_COMMANDS = [
    (re.compile(r'\bpunto\s+e\s+a\s+capo\b', re.IGNORECASE), '.\n'),
    (re.compile(r'\bpunto\s+e\s+virgola\b', re.IGNORECASE), ';'),
    (re.compile(r'\bdue\s+punti\b', re.IGNORECASE), ':'),
    (re.compile(r'\bpunto\s+interrogativo\b', re.IGNORECASE), '?'),
    (re.compile(r'\bpunto\s+esclamativo\b', re.IGNORECASE), '!'),
    (re.compile(r'\bnuova\s+riga\b', re.IGNORECASE), '\n'),
    (re.compile(r'\ba\s+capo\b', re.IGNORECASE), '\n'),
    (re.compile(r'\baperte\s+virgolette\b', re.IGNORECASE), '"'),
    (re.compile(r'\bchiuse\s+virgolette\b', re.IGNORECASE), '"'),
    (re.compile(r'\bvirgolette\b', re.IGNORECASE), '"'),
    (re.compile(r'\btrattino\b', re.IGNORECASE), '-'),
]

_PUNTO_IDIOMS = [
    (re.compile(r'\b(a\s+questo)\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\b(in\s+questo)\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\b(in\s+quel)\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\b(a\s+tal)\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\b(fino\s+a\s+(?:questo|tal))\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\b(dal|da\s+un|d\'un)\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\b(il|un|del|al|nel|sul)\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\b(questo|quel|nessun|alcun|ogni|ciascun|mio|tuo|suo|nostro|vostro|primo|secondo|terzo|quarto|quinto|ultimo|penultimo|prossimo|singolo|bel|buon)\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\b(due|tre|quattro|cinque|sei|sette|otto|nove|dieci|\d+)\s+punti\b', re.IGNORECASE), r'\1 __PUNTI_NOUN__'),
    (re.compile(r'\b(fare\s+il|facciamo\s+il|fatto\s+il)\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\bpunto\s+(di\s+vista|di\s+partenza|di\s+arrivo|di\s+svolta|di\s+riferimento|di\s+forza|debole|focale|critico|cruciale|chiave|fermo|vendita|centrale|cardine|d\'incontro|d\'appoggio|luce|percentuale|percentuali)\b', re.IGNORECASE), r'__PUNTO_NOUN__ \1'),
]

_VIRGOLA_MOBILE_RE = re.compile(r'\bvirgola\s+mobile\b', re.IGNORECASE)
_SENZA_VIRGOLA_RE = re.compile(r'\b(senza\s+(?:cambiare|toccare)\s+una)\s+virgola\b', re.IGNORECASE)
_NEMMENO_VIRGOLA_RE = re.compile(r'\b(nemmeno\s+una)\s+virgola\b', re.IGNORECASE)
_PUNTO_RE = re.compile(r'\bpunto\b', re.IGNORECASE)
_VIRGOLA_RE = re.compile(r'\bvirgola\b', re.IGNORECASE)

_ELISION_FIXES = [
    (re.compile(r'\bc\s+è\b', re.IGNORECASE), "c'è"),
    (re.compile(r'\bc\s+era\b', re.IGNORECASE), "c'era"),
    (re.compile(r'\bc\s+erano\b', re.IGNORECASE), "c'erano"),
    (re.compile(r'\bd\s+accordo\b', re.IGNORECASE), "d'accordo"),
    (re.compile(r'\bun\s+altra\b', re.IGNORECASE), "un'altra"),
    (re.compile(r'\bqual\s*[\'’]\s*è\b', re.IGNORECASE), "qual è"),
]

_MULTI_WORD_COMMANDS_EN = [
    (re.compile(r'\bnew\s+line\b', re.IGNORECASE), '\n'),
    (re.compile(r'\bnew\s+paragraph\b', re.IGNORECASE), '.\n'),
    (re.compile(r'\bsemicolon\b', re.IGNORECASE), ';'),
    (re.compile(r'\bquestion\s+mark\b', re.IGNORECASE), '?'),
    (re.compile(r'\bexclamation\s+mark\b|\bexclamation\s+point\b', re.IGNORECASE), '!'),
    (re.compile(r'\bopen\s+quotes\b|\bopen\s+quote\b', re.IGNORECASE), '"'),
    (re.compile(r'\bclose\s+quotes\b|\bclose\s+quote\b', re.IGNORECASE), '"'),
]

_SINGLE_WORD_COMMANDS_EN = [
    (re.compile(r'\bperiod\b', re.IGNORECASE), '.'),
    (re.compile(r'\bcomma\b', re.IGNORECASE), ','),
    (re.compile(r'\bcolon\b', re.IGNORECASE), ':'),
    (re.compile(r'\bhyphen\b', re.IGNORECASE), '-'),
]

_DEDUP_BEFORE_STRONG_RE = re.compile(r'[,;:]+\s*([.?!])')
_DEDUP_DOTS_RE = re.compile(r'\.{2,}')
_DEDUP_COMMAS_RE = re.compile(r',{2,}')
_PROTECTED_URL_EMAIL_RE = re.compile(
    r'https?://\S+|'
    r'\b[\w.+-]+@[\w-]+\.[\w.-]+\b'
)
_PROTECTED_DOTTED_RE = re.compile(
    r'(?<!\w)\.[a-z0-9_]+\b|'
    r'\b[A-Za-z0-9_]+(?:\.[a-z0-9_]+)+\b'
)
_SPACE_BEFORE_PUNCT_RE = re.compile(r'\s+([.,;:?!])')
_SPACE_AFTER_PUNCT_RE = re.compile(r'([,;?!])([A-Za-zÀ-ÿ])|:(?!//)([A-Za-zÀ-ÿ])|\.([A-ZÀ-Ý])')
_NEWLINE_TRAILING_SPACE_RE = re.compile(r'[ \t]+\n')
_NEWLINE_INDENT_RE = re.compile(r'\n[ \t]+')
_CAP_AFTER_STRONG_RE = re.compile(r'([.?!]\s+)([a-zà-ÿ])')
_CAP_AFTER_NEWLINE_RE = re.compile(r'(\n\s*)([a-zà-ÿ])')
_WORD_BOUNDARY_KEY_RE = re.compile(r'^\w.*\w$|^\w$')
_HALLUCINATION_ARTIFACT_RE = re.compile(
    r'(?:^|\s)(?:'
    r'sottotitoli\s+(?:creati|generati|a\s+cura|e\s+revisione\s+a\s+cura|di|fatti)\b[^\n]*?(?:\.(?=\s|$)|[!?]|$)|'
    r'subtitles\s+(?:by|created\s+by|provided\s+by)\b[^\n]*?(?:\.(?=\s|$)|[!?]|$)|'
    r'\S*amara\.org\S*'
    r')',
    re.IGNORECASE,
)


def _strip_hallucinations(text: str) -> str:
    """Rimuove artefatti tipici dei sottotitoli YouTube emessi da Whisper su pause o fruscii."""
    if not text:
        return ""
    cleaned = _HALLUCINATION_ARTIFACT_RE.sub(" ", text).strip()
    return re.sub(r'\s{2,}', ' ', cleaned).strip()


def _compile_vocab_matcher(custom_vocab: dict[str, str]) -> CompiledVocab:
    """Compila il vocabolario in una singola regex ad alternanza ordinata per lunghezza."""
    if not custom_vocab:
        return None, {}, []

    # L'ordine decrescente garantisce priorità alle locuzioni composte nell'alternanza regex
    sorted_vocab = sorted(custom_vocab.items(), key=lambda item: len(item[0]), reverse=True)
    lookup: dict[str, str] = {}
    boundary_keys: list[str] = []
    fallback_patterns: list[tuple[re.Pattern, str]] = []

    for wrong, right in sorted_vocab:
        low = wrong.lower()
        if low in lookup:
            continue
        lookup[low] = right
        if _WORD_BOUNDARY_KEY_RE.match(wrong):
            boundary_keys.append(re.escape(wrong))
        else:
            fallback_patterns.append((re.compile(r'\b' + re.escape(wrong) + r'\b', re.IGNORECASE), right))

    combined = (
        re.compile(r'\b(?:' + '|'.join(boundary_keys) + r')\b', re.IGNORECASE)
        if boundary_keys
        else None
    )
    return combined, lookup, fallback_patterns


def format_punctuation_and_vocabulary(
    text: str,
    custom_vocab: dict[str, str],
    compiled_vocab: Optional[CompiledVocab] = None,
    language: str = "it",
) -> str:
    """Normalizza vocabolario tecnico, comandi vocali italiani o inglesi, spaziatura e capitalizzazione."""
    if not text:
        return ""

    text = text.strip()

    # Protegge URL ed email prima del vocabolario per evitare alterazioni di maiuscole nei domini
    protected_tokens: list[str] = []

    def _stash_tech(match: re.Match) -> str:
        idx = len(protected_tokens)
        protected_tokens.append(match.group(0))
        return f"__TECH_TOKEN_{idx}__"

    text = _PROTECTED_URL_EMAIL_RE.sub(_stash_tech, text)

    # Sostituzioni vocabolario tecnico in un solo passaggio per evitare thrashing della cache regex
    combined_re, lookup, fallback_patterns = (
        compiled_vocab if compiled_vocab is not None else _compile_vocab_matcher(custom_vocab)
    )
    if combined_re is not None:
        text = combined_re.sub(lambda m: lookup[m.group(0).lower()], text)
    for pattern, right in fallback_patterns:
        text = pattern.sub(right, text)

    # Comandi vocali in lingua inglese se la modalità è attiva
    if language == "en":
        for pattern, rep in _MULTI_WORD_COMMANDS_EN:
            text = pattern.sub(rep, text)
        for pattern, rep in _SINGLE_WORD_COMMANDS_EN:
            text = pattern.sub(rep, text)

    for pattern, rep in _MULTI_WORD_COMMANDS:
        text = pattern.sub(rep, text)

    # Token temporanei proteggono le locuzioni naturali prima di convertire "punto" e "virgola"
    for pattern, rep in _PUNTO_IDIOMS:
        text = pattern.sub(rep, text)

    text = _VIRGOLA_MOBILE_RE.sub('__VIRGOLA_MOBILE__', text)
    text = _SENZA_VIRGOLA_RE.sub(r'\1 __VIRGOLA_NOUN__', text)
    text = _NEMMENO_VIRGOLA_RE.sub(r'\1 __VIRGOLA_NOUN__', text)

    text = _PUNTO_RE.sub('.', text)
    text = _VIRGOLA_RE.sub(',', text)

    text = text.replace('__PUNTO_NOUN__', 'punto')
    text = text.replace('__PUNTI_NOUN__', 'punti')
    text = text.replace('__VIRGOLA_NOUN__', 'virgola')
    text = text.replace('__VIRGOLA_MOBILE__', 'virgola mobile')

    if language == "it":
        for pattern, rep in _ELISION_FIXES:
            text = pattern.sub(rep, text)

    text = _DEDUP_BEFORE_STRONG_RE.sub(r'\1', text)
    text = _DEDUP_DOTS_RE.sub('.', text)
    text = _DEDUP_COMMAS_RE.sub(',', text)

    # Protegge dotfile (.gitignore) e identificatori puntati (data.table, file.py) dalla spaziatura
    text = _PROTECTED_DOTTED_RE.sub(_stash_tech, text)

    text = _SPACE_BEFORE_PUNCT_RE.sub(r'\1', text)
    text = _SPACE_AFTER_PUNCT_RE.sub(
        lambda m: f"{m.group(1)} {m.group(2)}"
        if m.group(1) is not None
        else (f": {m.group(3)}" if m.group(3) is not None else f". {m.group(4)}"),
        text,
    )
    text = _NEWLINE_TRAILING_SPACE_RE.sub('\n', text)
    text = _NEWLINE_INDENT_RE.sub('\n', text)

    if len(text) > 0 and text[0].isalpha():
        text = text[0].upper() + text[1:]
    text = _CAP_AFTER_STRONG_RE.sub(lambda m: m.group(1) + m.group(2).upper(), text)
    text = _CAP_AFTER_NEWLINE_RE.sub(lambda m: m.group(1) + m.group(2).upper(), text)

    for idx, token in enumerate(protected_tokens):
        text = text.replace(f"__TECH_TOKEN_{idx}__", token)

    words = text.split()
    if len(words) >= 4 and text[-1] not in ('.', '?', '!', ':', ';', ',', '\n', ')', ']', '}', '"', "'", '`', '>'):
        text = text + '.'

    return text

# ==============================================================================
# TRAY ICON MANAGER (Indicatore Visivo OS-Wide con Badge Lingua IT / EN)
# ==============================================================================
class TrayIndicator:
    COLOR_IDLE_IT = "#22c55e"     # Verde smeraldo: Pronto in ascolto [IT]
    COLOR_IDLE_EN = "#2563eb"     # Blu cobalto vivo: Pronto in ascolto [EN]
    COLOR_RECORDING = "#ef4444"   # Rosso vivido: Registrazione attiva
    COLOR_TRANSCRIBING = "#f59e0b"# Giallo ambra: Calcolo GPU in corso

    def __init__(
        self,
        short_label: str,
        long_label: str,
        lang_label: str,
        on_exit_callback,
        mic_name: str = "",
        initial_lang: str = "it",
    ):
        self.short_label = short_label
        self.long_label = long_label
        self.lang_label = lang_label
        self.on_exit_callback = on_exit_callback
        self.mic_name = mic_name
        self.language = initial_lang.lower()
        self.current_state = "idle"
        self.icon: Optional["pystray.Icon"] = None
        self._enabled = HAS_TRAY and SHOW_TRAY_ICON

        if self._enabled:
            self._init_icon()

    def _create_image(self, color: str) -> "Image.Image":
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.ellipse((6, 6, 58, 58), fill=color, outline="#ffffff", width=4)
        return img

    def _get_idle_color(self) -> str:
        return self.COLOR_IDLE_EN if self.language == "en" else self.COLOR_IDLE_IT

    def _init_icon(self) -> None:
        initial_img = self._create_image(self._get_idle_color())
        menu_items = [
            pystray.MenuItem(f"Whisper Dictation: In ascolto [{self.language.upper()}]", None, enabled=False),
            pystray.MenuItem(f"Rapido (Hold): [{self.short_label}]", None, enabled=False),
            pystray.MenuItem(f"No-Press (Toggle): [{self.long_label}]", None, enabled=False),
            pystray.MenuItem(f"Cambio Lingua IT/EN: [{self.lang_label}]", None, enabled=False),
            pystray.MenuItem(f"Hardware: {MODEL_SIZE} ({DEVICE} {COMPUTE_TYPE})", None, enabled=False),
        ]
        if self.mic_name:
            menu_items.append(pystray.MenuItem(f"Mic: {self.mic_name}", None, enabled=False))
        menu_items.extend([
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Esci", self._on_menu_exit)
        ])
        menu = pystray.Menu(*menu_items)
        self.icon = pystray.Icon(
            "whisper_dictation",
            initial_img,
            f"Whisper Dictation [{self.language.upper()}]: In ascolto [{self.short_label}] / [{self.long_label}]",
            menu
        )

    def _on_menu_exit(self, icon, item) -> None:
        if self.on_exit_callback:
            self.on_exit_callback()

    def start(self) -> None:
        if self._enabled and self.icon:
            threading.Thread(target=self.icon.run, daemon=True).start()

    def set_language(self, language: str) -> None:
        self.language = language.lower()
        if self.current_state == "idle":
            self.set_state("idle")

    def set_state(self, state: str, detail: str = "") -> None:
        if not self._enabled or not self.icon:
            return
        self.current_state = state
        try:
            lang_tag = self.language.upper()
            if state == "recording":
                self.icon.icon = self._create_image(self.COLOR_RECORDING)
                self.icon.title = f"Whisper Dictation [{lang_tag}]: REGISTRAZIONE ({detail})..."
            elif state == "transcribing":
                self.icon.icon = self._create_image(self.COLOR_TRANSCRIBING)
                self.icon.title = f"Whisper Dictation [{lang_tag}]: Trascrizione su GPU..."
            else:
                self.icon.icon = self._create_image(self._get_idle_color())
                self.icon.title = f"Whisper Dictation [{lang_tag}]: In ascolto [{self.short_label}] / [{self.long_label}]"
        except Exception:
            pass

    def stop(self) -> None:
        if self._enabled and self.icon:
            try:
                self.icon.stop()
            except Exception:
                pass

# ==============================================================================
# AUDIO WORKER (Cattura a streaming zero-allocazioni)
# ==============================================================================
def _normalize_audio_chunk(audio_data: np.ndarray) -> np.ndarray:
    """Normalizza l'ampiezza sul 99.5° percentile strided, lasciando intatto il silenzio puro per il VAD."""
    sample_view = audio_data[::8] if len(audio_data) >= 8192 else audio_data
    ref_amp = float(np.percentile(np.abs(sample_view), 99.5))
    if ref_amp > 0.015:
        return np.clip((audio_data / ref_amp) * 0.90, -0.98, 0.98)
    return audio_data


class AudioStreamRecorder:
    def __init__(self, sample_rate: int = SAMPLE_RATE, device_pattern: Optional[str | int] = MIC_DEVICE_PATTERN):
        self.sample_rate = sample_rate
        self.device_pattern = device_pattern
        self._recording = threading.Event()
        self._frame_queue: queue.SimpleQueue = queue.SimpleQueue()
        self.device_index, self.device_name = resolve_audio_device(device_pattern, self.sample_rate)
        self.stream: Optional[sd.InputStream] = None

    def _audio_callback(self, indata: np.ndarray, frames_count: int, time_info, status) -> None:
        # SimpleQueue evita lock nel thread audio real-time riducendo il rischio di buffer drop
        if self._recording.is_set():
            self._frame_queue.put(indata.copy())

    def _open_stream(self) -> None:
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
                    self.device_index, self.device_name = resolve_audio_device(self.device_pattern, self.sample_rate)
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
        if self.stream is None or not self.stream.active:
            self._open_stream()
        self._recording.set()

    def stop(self, normalize: bool = True) -> Optional[np.ndarray]:
        self._recording.clear()
        self._close_stream()

        audio_data = self.drain_frames()
        if audio_data is None:
            return None

        if not normalize:
            return audio_data

        duration = len(audio_data) / self.sample_rate
        if duration < MIN_AUDIO_DURATION_SEC:
            return None

        return _normalize_audio_chunk(audio_data)

    def close(self) -> None:
        self._recording.clear()
        self._close_stream()

# ==============================================================================
# TEXT INJECTOR (Iniezione istantanea con Anti-Ghosting Hardware)
# ==============================================================================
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


UNICODE_INJECT_MAX_CHARS = 300


class TextInjector:
    """Inietta il testo sincronizzando il rilascio fisico dei tasti ed evitando di sporcare gli appunti su frasi brevi."""

    def __init__(self, restore_clipboard: bool = RESTORE_CLIPBOARD):
        self.restore_clipboard = restore_clipboard
        self._kb = keyboard.Controller()

    def _wait_for_physical_release(self, max_wait_sec: float = 0.25) -> None:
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
        import struct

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

        # Rilascio esplicito di VK_MENU (Alt) a livello Win32 per evitare combinazioni spurie
        ctypes.windll.user32.keybd_event(0x12, 0, 2, 0)
        time.sleep(0.005)

        if erase_ghost_char:
            ctypes.windll.user32.keybd_event(0x08, 0, 0, 0)
            ctypes.windll.user32.keybd_event(0x08, 0, 2, 0)
            time.sleep(0.01)

        text_to_paste = text.strip() + " "

        # SendInput Unicode su riga singola breve preserva immagini/file negli appunti;
        # testi lunghi o multilinea usano Ctrl+V perché \n via Invio spedirebbe messaggi nelle chat.
        if "\n" not in text_to_paste and len(text_to_paste) <= UNICODE_INJECT_MAX_CHARS:
            if self._send_unicode_text(text_to_paste):
                return

        CF_UNICODETEXT = 13
        had_text = bool(ctypes.windll.user32.IsClipboardFormatAvailable(CF_UNICODETEXT))
        previous_clipboard = ""
        if self.restore_clipboard and had_text:
            try:
                previous_clipboard = pyperclip.paste()
            except Exception:
                previous_clipboard = ""

        try:
            pyperclip.copy(text_to_paste)
            time.sleep(0.01)
            with self._kb.pressed(keyboard.Key.ctrl):
                self._kb.press('v')
                self._kb.release('v')
            # Margine compatibile con app Electron/Chromium prima di ripristinare gli appunti
            time.sleep(0.08)
        finally:
            if self.restore_clipboard and had_text:
                try:
                    pyperclip.copy(previous_clipboard)
                except Exception:
                    pass

# ==============================================================================
# INFERENCE WORKER (Consumatore asincrono modello)
# ==============================================================================
class InferenceWorker(threading.Thread):
    def __init__(self, audio_queue: queue.Queue, injector: TextInjector, tray: Optional[TrayIndicator] = None):
        super().__init__(daemon=True)
        self.audio_queue = audio_queue
        self.injector = injector
        self.tray = tray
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
        self._load_model()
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
        device = DEVICE
        compute_type = COMPUTE_TYPE

        try:
            _log(f"[*] Inizializzazione CTranslate2 ({MODEL_SIZE} su {device} - {compute_type})...")
            self.model = WhisperModel(MODEL_SIZE, device=device, compute_type=compute_type)
            self.batched_model = BatchedInferencePipeline(self.model)
            dummy = np.zeros(SAMPLE_RATE, dtype=np.float32)
            # Includere vad_filter nel warm-up pre-carica Silero VAD ONNX prima della prima dettatura
            list(self.model.transcribe(dummy, beam_size=1, vad_filter=True, without_timestamps=True)[0])
            _log("[OK] Modello e Silero VAD pronti per dettatura a latenza minima.")
        except Exception as exc:
            _log(f"[!] Errore CUDA ({exc}). Attivazione fallback su CPU INT8...", logging.WARNING)
            self.model = WhisperModel(MODEL_SIZE, device="cpu", compute_type="int8")
            self.batched_model = BatchedInferencePipeline(self.model)
            dummy = np.zeros(SAMPLE_RATE, dtype=np.float32)
            list(self.model.transcribe(dummy, beam_size=1, vad_filter=True, without_timestamps=True)[0])
            _log("[OK] Modello CPU pronto.")

    def _transcribe_chunk(self, audio_data: np.ndarray, active_lang: str, context_tail: str = "") -> str:
        duration_sec = len(audio_data) / SAMPLE_RATE
        base_prompt = self.initial_prompt_en if active_lang == "en" else self.initial_prompt_it
        prompt = f"{base_prompt} {context_tail}".strip() if context_tail else base_prompt

        # Limita i token generabili alla durata reale per stroncare sul nascere eventuali loop del decoder
        max_new_tokens = min(240, max(48, int(duration_sec * 15) + 24))
        transcribe_kwargs = dict(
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

        if duration_sec >= BATCHED_AUDIO_THRESHOLD_SEC and self.batched_model is not None:
            segments, _ = self.batched_model.transcribe(
                audio_data,
                batch_size=BATCH_SIZE,
                **transcribe_kwargs,
            )
        else:
            segments, _ = self.model.transcribe(audio_data, **transcribe_kwargs)

        raw_text = "".join(seg.text for seg in segments).strip()
        return _strip_hallucinations(raw_text)

    def run(self) -> None:
        while True:
            item = self.audio_queue.get()
            if item is None:
                break

            if len(item) == 5:
                audio_data, erase_ghost, req_lang, session_id, is_final = item
            elif len(item) == 3:
                audio_data, erase_ghost, req_lang = item
                session_id, is_final = None, True
            else:
                audio_data, erase_ghost = item
                req_lang, session_id, is_final = LANGUAGE, None, True

            active_lang = req_lang if req_lang in ("it", "en") else "it"
            t0 = time.perf_counter()
            try:
                if self.tray and is_final:
                    self.tray.set_state("transcribing")

                self._reload_vocabulary()

                context_tail = self._session_context.get(session_id, "") if session_id is not None else ""
                chunk_text = ""
                if audio_data is not None and len(audio_data) / SAMPLE_RATE >= MIN_AUDIO_DURATION_SEC:
                    chunk_text = self._transcribe_chunk(audio_data, active_lang, context_tail=context_tail)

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
                    _log(f"[Dettatura ({latency_ms:.1f}ms)]: {transcription}")
                    self.injector.inject(transcription, erase_ghost_char=erase_ghost)
                else:
                    _log(f"[-] Nessun parlato rilevato ({latency_ms:.1f}ms).")
            except Exception as e:
                _log(f"[!] Errore durante l'inferenza: {e}", logging.ERROR)
            finally:
                if self.tray and is_final:
                    self.tray.set_state("idle")
                self.audio_queue.task_done()

# Controller principale: ALT + A (Hold breve), ALT + Q (Toggle lungo) e ALT + L (Toggle lingua)
class WhisperDictationDaemon:
    def __init__(self):
        self.stop_event = threading.Event()
        self.audio_queue = queue.Queue()
        self.injector = TextInjector()
        self.recorder = AudioStreamRecorder()
        self.current_language = LANGUAGE
        self.tray = TrayIndicator(
            SHORT_LABEL,
            LONG_LABEL,
            LANG_TOGGLE_LABEL,
            on_exit_callback=self.stop,
            mic_name=self.recorder.device_name,
            initial_lang=self.current_language,
        )

        self.worker = InferenceWorker(self.audio_queue, self.injector, self.tray)
        self.worker.start()
        self.active_mode: Optional[str] = None
        self.pressed_keys: set = set()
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
        self.current_language = "en" if self.current_language == "it" else "it"
        _play_soft_sound("start" if self.current_language == "it" else "stop")
        self.tray.set_language(self.current_language)
        _log(f"[*] Lingua attiva commutata su: [{self.current_language.upper()}] ({'Italiano' if self.current_language == 'it' else 'English'})")

    def _prune_stale_modifiers(self, just_pressed: str) -> None:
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
            _play_soft_sound("start")
            self.tray.set_state("recording", tray_label)
            _log(log_msg)
        except Exception as exc:
            _log(f"[!] Errore avvio microfono: {exc}", logging.ERROR)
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
            if total_samples < int(5.5 * SAMPLE_RATE):
                return

            buf = np.concatenate(self._toggle_buffer)
            tail_samples = int(0.75 * SAMPLE_RATE)
            keep_samples = int(0.35 * SAMPLE_RATE)
            head = buf[:-tail_samples]
            tail = buf[-tail_samples:]

            head_rms = float(np.sqrt(np.mean(head[::8] * head[::8])))
            tail_rms = float(np.sqrt(np.mean(tail[::4] * tail[::4])))
            tail_max = float(np.max(np.abs(tail)))

            if head_rms > 0.006 and tail_rms < max(0.006, 0.18 * head_rms) and tail_max < 0.035:
                commit = buf[:-keep_samples]
                self._toggle_buffer = [buf[-keep_samples:]]
                self.audio_queue.put((_normalize_audio_chunk(commit), False, self.current_language, sid, False))
        finally:
            self._flush_pending.clear()

    def _end_recording(self, erase_ghost: bool, log_msg: str, toggle_sid: Optional[int] = None) -> None:
        _play_soft_sound("stop")
        self.tray.set_state("transcribing")
        _log(log_msg)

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
                    if len(combined) / SAMPLE_RATE >= MIN_AUDIO_DURATION_SEC
                    else None
                )
            else:
                final_audio = None
            self.audio_queue.put((final_audio, erase_ghost, self.current_language, toggle_sid, True))
            return

        audio = self.recorder.stop()
        if audio is not None:
            self.audio_queue.put((audio, erase_ghost, self.current_language, None, True))
        else:
            self.tray.set_state("idle")

    def on_press(self, raw_key):
        norm_key = self._normalize_key(raw_key)
        self._prune_stale_modifiers(norm_key)
        self.pressed_keys.add(norm_key)

        # Toggle lingua IT/EN (ALT + L)
        if any(chord.issubset(self.pressed_keys) for chord in LANG_TOGGLE_CHORDS):
            if not self.lang_latched:
                self.lang_latched = True
                self.toggle_language()
            return

        if any(chord.issubset(self.pressed_keys) for chord in LONG_CHORDS):
            if not self.toggle_latched:
                self.toggle_latched = True
                if self.active_mode == "TOGGLE":
                    self.active_mode = None
                    sid = self._active_toggle_sid
                    self._active_toggle_sid = None
                    self._audio_exec.submit(
                        self._end_recording,
                        False,
                        f"[* LUNGO OFF (ALT+Q) [{self.current_language.upper()}]: Trascrizione in corso...]",
                        sid,
                    )
                elif self.active_mode is None:
                    self.active_mode = "TOGGLE"
                    self._toggle_session_id += 1
                    sid = self._toggle_session_id
                    self._active_toggle_sid = sid
                    self._audio_exec.submit(
                        self._begin_recording,
                        f"Lungo ALT+Q [{self.current_language.upper()}]",
                        f"[* LUNGO ON (ALT+Q) [{self.current_language.upper()}]: Registrazione avviata...]",
                        sid,
                    )
            return

        if SHORT_CHORD.issubset(self.pressed_keys):
            if self.active_mode is None:
                self.active_mode = "HOLD"
                self.alt_released_before_key = False
                self._audio_exec.submit(
                    self._begin_recording,
                    f"Breve ALT+A [{self.current_language.upper()}]",
                    f"[* BREVE ON (ALT+A) [{self.current_language.upper()}]: Registrazione in corso (tieni premuto)...]",
                    None,
                )

    def on_release(self, raw_key):
        norm_key = self._normalize_key(raw_key)

        if self.active_mode == "HOLD":
            if norm_key == "alt" and "a" in self.pressed_keys:
                self.alt_released_before_key = True

        self.pressed_keys.discard(norm_key)

        if not any(chord.issubset(self.pressed_keys) for chord in LANG_TOGGLE_CHORDS):
            self.lang_latched = False

        if not any(chord.issubset(self.pressed_keys) for chord in LONG_CHORDS):
            self.toggle_latched = False

        if self.active_mode == "HOLD" and not SHORT_CHORD.issubset(self.pressed_keys):
            self.active_mode = None
            erase_ghost = self.alt_released_before_key
            self._audio_exec.submit(
                self._end_recording,
                erase_ghost,
                f"[* BREVE RILASCIO (ALT+A) [{self.current_language.upper()}]: Trascrizione in corso...]",
                None,
            )

    def stop(self):
        _log("\n[!] Ricevuto comando di arresto...")
        self.stop_event.set()
        if self._listener:
            self._listener.stop()
        self.tray.stop()

    def run(self):
        _log("=" * 70)
        _log(" WHISPER DICTATION DAEMON (ALT+A & ALT+Q & ALT+L | Bilingue IT/EN)")
        _log(f" 1. Avvio Rapido BREVE (Tieni premuto) : [{SHORT_LABEL}]")
        _log(f" 2. Avvio LUNGO (No-press / Toggle)     : [{LONG_LABEL}] (premi on/off)")
        _log(f" 3. Cambio Lingua (Toggle IT ⇄ EN)     : [{LANG_TOGGLE_LABEL}] (Verde=IT, Blu=EN)")
        _log(f" Lingua attiva all'avvio: [{self.current_language.upper()}]")
        _log(f" Vocabolario personalizzato: {VOCAB_PATH.name} ({len(self.worker.vocab_mapping)} termini)")
        _log(" Punteggiatura: Intelligente + Vocale IT/EN")
        _log(f" Microfono: [{self.recorder.device_index}] {self.recorder.device_name}")
        _log(f" Modello: [{MODEL_SIZE}] ({DEVICE} {COMPUTE_TYPE}) | Audio: [{SOUND_THEME}]")
        _log(f" Log diagnostico: {LOG_PATH.name}")
        _log(" Icona visuale attiva nell'area di notifica (System Tray).")
        _log(" Premi Ctrl+C nella console o clicca destro sull'icona per uscire.")
        _log("=" * 70)

        self.tray.start()

        self._listener = keyboard.Listener(on_press=self.on_press, on_release=self.on_release)
        self._listener.start()

        try:
            while not self.stop_event.is_set():
                time.sleep(0.2)
                sid = self._active_toggle_sid
                if self.active_mode == "TOGGLE" and sid is not None and not self._flush_pending.is_set():
                    self._flush_pending.set()
                    self._audio_exec.submit(self._maybe_flush_toggle_chunk, sid)
        except KeyboardInterrupt:
            _log("\nArresto da console (Ctrl+C)...")
        finally:
            self.stop()
            self._audio_exec.shutdown(wait=True)
            self.recorder.close()
            self.audio_queue.put(None)
            self.worker.join()
            _log("[OK] Demone terminato pulitamente.")


if __name__ == "__main__":
    mutex = _acquire_single_instance_mutex()
    if not mutex:
        _log("[!] Un'altra istanza di Whisper Dictation è già attiva in background. Chiusura preventiva.")
        sys.exit(0)
    try:
        daemon = WhisperDictationDaemon()
        daemon.run()
    except Exception as exc:
        _log(f"[!] Errore fatale nel demone: {exc}", logging.ERROR)
        raise
    finally:
        if mutex:
            try:
                ctypes.windll.kernel32.ReleaseMutex(mutex)
                ctypes.windll.kernel32.CloseHandle(mutex)
            except Exception:
                pass

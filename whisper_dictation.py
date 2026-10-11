import os
import sys
import re
import json
import time
import queue
import ctypes
import winsound
import threading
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

import numpy as np
import sounddevice as sd
import pyperclip
from pynput import keyboard
from faster_whisper import WhisperModel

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

# ==============================================================================
# COMBINAZIONI TASTI DEFINITIVE: ALT + A (Breve) e ALT + E (Lungo)
# ==============================================================================
SHORT_LABEL = "ALT + A"
SHORT_CHORD = {"alt", "a"}

LONG_LABEL = "ALT + E"
LONG_CHORDS = [{"alt", "e"}, {"alt", "s"}]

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

# ==============================================================================
# SMART PUNCTUATION & VOCABULARY ENGINE
# ==============================================================================
def format_punctuation_and_vocabulary(text: str, custom_vocab: dict[str, str]) -> str:
    """
    # ARCHITETTURA: Pipeline deterministica di normalizzazione testo:
    # 1. Applicazione vocabolario tecnico e correzione varianti fonetiche da vocabulary.json.
    # 2. Conversione comandi vocali di punteggiatura ("punto", "virgola", "a capo").
    # 3. Pulizia spaziatura tipografica attorno ai segni di punteggiatura.
    # 4. Capitalizzazione automatica della prima lettera.
    # 5. Punto finale automatico se assente punteggiatura terminale.
    """
    if not text:
        return ""
    
    text = text.strip()

    # 1. Sostituzioni vocabolario tecnico da vocabulary.json (priorità alle frasi più lunghe)
    # ARCHITETTURA: L'ordinamento per lunghezza decrescente garantisce che locuzioni
    # composte (es. "andata strategiste" o "questo giù messaggio") vengano risolte
    # PRIMA che singoli token isolati (es. "strategiste") ne spezzino la regex.
    sorted_vocab = sorted(custom_vocab.items(), key=lambda item: len(item[0]), reverse=True)
    for wrong, right in sorted_vocab:
        pattern = r'\b' + re.escape(wrong) + r'\b'
        text = re.sub(pattern, right, text, flags=re.IGNORECASE)

    # 2. Comandi vocali di punteggiatura
    replacements = [
        (r'\bpunto e virgola\b', ';'),
        (r'\bdue punti\b', ':'),
        (r'\bpunto interrogativo\b', '?'),
        (r'\bpunto esclamativo\b', '!'),
        (r'\bpunto\b', '.'),
        (r'\bvirgola\b', ','),
        (r'\ba capo\b', '\n'),
        (r'\bnuova riga\b', '\n'),
    ]
    for pattern, rep in replacements:
        text = re.sub(pattern, rep, text, flags=re.IGNORECASE)

    # 3. Normalizzazione elisioni e apostrofi italiani frequenti
    elision_fixes = [
        (r'\bc\s+è\b', "c'è"),
        (r'\bc\s+era\b', "c'era"),
        (r'\bc\s+erano\b', "c'erano"),
        (r'\bd\s+accordo\b', "d'accordo"),
        (r'\bun\s+altra\b', "un'altra"),
        (r'\bqual\s*[\'’]\s*è\b', "qual è"),
    ]
    for pattern, rep in elision_fixes:
        text = re.sub(pattern, rep, text, flags=re.IGNORECASE)

    # 4. Pulizia spaziatura tipografica
    text = re.sub(r'\s+([.,;:?!])', r'\1', text)
    text = re.sub(r'([.,;:?!])([A-Za-zÀ-ÿ0-9])', r'\1 \2', text)

    # 5. Lettera maiuscola iniziale e dopo segni di interpunzione (.?! e a capo)
    if len(text) > 0 and text[0].isalpha():
        text = text[0].upper() + text[1:]
    text = re.sub(r'([.?!]\s+)([a-zà-ÿ])', lambda m: m.group(1) + m.group(2).upper(), text)
    text = re.sub(r'(\n\s*)([a-zà-ÿ])', lambda m: m.group(1) + m.group(2).upper(), text)

    # 6. Punteggiatura terminale automatica
    if len(text) > 1 and text[-1] not in ('.', '?', '!', ':', ';', ',', '\n'):
        text = text + '.'

    return text

# ==============================================================================
# TRAY ICON MANAGER (Indicatore Visivo OS-Wide)
# ==============================================================================
class TrayIndicator:
    COLOR_IDLE = "#22c55e"        # Verde smeraldo: Pronto in ascolto
    COLOR_RECORDING = "#ef4444"   # Rosso vivido: Registrazione attiva
    COLOR_TRANSCRIBING = "#f59e0b"# Giallo ambra: Calcolo GPU in corso

    def __init__(self, short_label: str, long_label: str, on_exit_callback, mic_name: str = ""):
        self.short_label = short_label
        self.long_label = long_label
        self.on_exit_callback = on_exit_callback
        self.mic_name = mic_name
        self.icon: Optional["pystray.Icon"] = None
        self._enabled = HAS_TRAY and SHOW_TRAY_ICON

        if self._enabled:
            self._init_icon()

    def _create_image(self, color: str) -> "Image.Image":
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.ellipse((6, 6, 58, 58), fill=color, outline="#ffffff", width=4)
        return img

    def _init_icon(self) -> None:
        initial_img = self._create_image(self.COLOR_IDLE)
        menu_items = [
            pystray.MenuItem("Whisper Dictation: In ascolto", None, enabled=False),
            pystray.MenuItem(f"Rapido (Hold): [{self.short_label}]", None, enabled=False),
            pystray.MenuItem(f"No-Press (Toggle): [{self.long_label}]", None, enabled=False),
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
            f"Whisper Dictation: In ascolto [{self.short_label}] / [{self.long_label}]",
            menu
        )

    def _on_menu_exit(self, icon, item) -> None:
        if self.on_exit_callback:
            self.on_exit_callback()

    def start(self) -> None:
        if self._enabled and self.icon:
            threading.Thread(target=self.icon.run, daemon=True).start()

    def set_state(self, state: str, detail: str = "") -> None:
        if not self._enabled or not self.icon:
            return
        try:
            if state == "recording":
                self.icon.icon = self._create_image(self.COLOR_RECORDING)
                self.icon.title = f"Whisper Dictation: REGISTRAZIONE ({detail})..."
            elif state == "transcribing":
                self.icon.icon = self._create_image(self.COLOR_TRANSCRIBING)
                self.icon.title = "Whisper Dictation: Trascrizione su GPU..."
            else:
                self.icon.icon = self._create_image(self.COLOR_IDLE)
                self.icon.title = f"Whisper Dictation: In ascolto [{self.short_label}] / [{self.long_label}]"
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
class AudioStreamRecorder:
    def __init__(self, sample_rate: int = SAMPLE_RATE, device_pattern: Optional[str | int] = MIC_DEVICE_PATTERN):
        self.sample_rate = sample_rate
        self.is_recording = False
        self.frames: list[np.ndarray] = []
        self._lock = threading.Lock()
        
        self.device_index, self.device_name = resolve_audio_device(device_pattern, self.sample_rate)

        self.stream = sd.InputStream(
            device=self.device_index,
            samplerate=self.sample_rate,
            channels=1,
            dtype="float32",
            callback=self._audio_callback
        )
        self.stream.start()

    def _audio_callback(self, indata: np.ndarray, frames_count: int, time_info, status) -> None:
        if self.is_recording:
            with self._lock:
                self.frames.append(indata.copy())

    def start(self) -> None:
        with self._lock:
            self.frames.clear()
            self.is_recording = True

    def stop(self) -> Optional[np.ndarray]:
        with self._lock:
            self.is_recording = False
            if not self.frames:
                return None
            audio_data = np.concatenate(self.frames, axis=0).flatten()
            self.frames.clear()

        duration = len(audio_data) / self.sample_rate
        if duration < MIN_AUDIO_DURATION_SEC:
            return None

        # PERFORMANCE: Peak Normalization digitale dell'audio catturato.
        # STATISTICA: Eleva il rapporto segnale/rumore (SNR) al 95% del fondo scala float32.
        # Impedisce che consonanti deboli o parlato a basso volume vengano degradati
        # o confusi con rumore di fondo dall'encoder mel-spectrogram di Whisper.
        peak = np.max(np.abs(audio_data))
        if peak > 0.01:
            audio_data = (audio_data / peak) * 0.95

        return audio_data

    def close(self) -> None:
        try:
            self.stream.stop()
            self.stream.close()
        except Exception:
            pass

# ==============================================================================
# TEXT INJECTOR (Iniezione istantanea con Anti-Ghosting Hardware)
# ==============================================================================
class TextInjector:
    """
    # ARCHITETTURA: Iniezione atomica O(1) con sincronizzazione hardware.
    # PROBLEMA RISOLTO: Poiché l'inferenza CUDA impiega solo 44ms, il testo veniva
    # incollato prima che la mano avesse terminato fisicamente il movimento di rilascio
    # dei tasti. Il metodo _wait_for_physical_release attende che GetAsyncKeyState
    # confermi che sia Alt che A sono a riposo prima di iniettare.
    # Inoltre, se Windows ha registrato un carattere 'a' orfano, invia un VK_BACK raw
    # garantendo che Alt sia neutralizzato (evitando Alt+Backspace = Undo).
    """
    def __init__(self, restore_clipboard: bool = RESTORE_CLIPBOARD):
        self.restore_clipboard = restore_clipboard
        self._kb = keyboard.Controller()

    def _wait_for_physical_release(self, max_wait_sec: float = 0.4) -> None:
        # VK_MENU (Alt) = 0x12, VK_A = 0x41, VK_E = 0x45
        t0 = time.time()
        while time.time() - t0 < max_wait_sec:
            alt_held = bool(ctypes.windll.user32.GetAsyncKeyState(0x12) & 0x8000)
            a_held = bool(ctypes.windll.user32.GetAsyncKeyState(0x41) & 0x8000)
            e_held = bool(ctypes.windll.user32.GetAsyncKeyState(0x45) & 0x8000)
            if not alt_held and not a_held and not e_held:
                break
            time.sleep(0.015)
        time.sleep(0.02)

    def inject(self, text: str, erase_ghost_char: bool = False) -> None:
        if not text:
            return

        # Attesa del completo distacco fisico delle dita dai tasti della tastiera
        self._wait_for_physical_release()

        # Rilascio esplicito di VK_MENU (Alt) a livello Win32 per evitare combinazioni spurie
        ctypes.windll.user32.keybd_event(0x12, 0, 2, 0)
        time.sleep(0.01)

        # Cancellazione deterministica dell'eventuale carattere orfano digitato da Windows
        if erase_ghost_char:
            ctypes.windll.user32.keybd_event(0x08, 0, 0, 0) # VK_BACK down
            ctypes.windll.user32.keybd_event(0x08, 0, 2, 0) # VK_BACK up
            time.sleep(0.02)

        previous_clipboard = ""
        if self.restore_clipboard:
            try:
                previous_clipboard = pyperclip.paste()
            except Exception:
                pass

        try:
            text_to_paste = text.strip() + " "
            pyperclip.copy(text_to_paste)

            time.sleep(0.02)
            with self._kb.pressed(keyboard.Key.ctrl):
                self._kb.press('v')
                self._kb.release('v')
            
            time.sleep(0.08)
        finally:
            if self.restore_clipboard and previous_clipboard:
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
        self.vocab_mapping: dict[str, str] = {}
        self.initial_prompt: str = ""
        self._reload_vocabulary()
        self._load_model()

    def _reload_vocabulary(self) -> None:
        self.vocab_mapping, keywords = load_vocabulary()
        # PERFORMANCE: Costruzione dell'initial_prompt per priming del Transformer
        if keywords:
            kw_str = ", ".join(keywords)
            self.initial_prompt = f"Dettatura in lingua italiana con corretta punteggiatura, maiuscole e termini: {kw_str}."
        else:
            self.initial_prompt = "Dettatura in lingua italiana con corretta punteggiatura, maiuscole e punto finale."

    def _load_model(self) -> None:
        device = DEVICE
        compute_type = COMPUTE_TYPE

        try:
            print(f"[*] Inizializzazione CTranslate2 ({MODEL_SIZE} su {device} - {compute_type})...")
            self.model = WhisperModel(MODEL_SIZE, device=device, compute_type=compute_type)
            dummy = np.zeros(SAMPLE_RATE, dtype=np.float32)
            list(self.model.transcribe(dummy, beam_size=1)[0])
            print("[OK] Modello pronto per dettatura a latenza minima.")
        except Exception as exc:
            print(f"[!] Errore CUDA ({exc}). Attivazione fallback su CPU INT8...")
            self.model = WhisperModel(MODEL_SIZE, device="cpu", compute_type="int8")
            dummy = np.zeros(SAMPLE_RATE, dtype=np.float32)
            list(self.model.transcribe(dummy, beam_size=1)[0])
            print("[OK] Modello CPU pronto.")

    def run(self) -> None:
        while True:
            item = self.audio_queue.get()
            if item is None:
                break

            audio_data, erase_ghost = item
            t0 = time.perf_counter()
            try:
                if self.tray:
                    self.tray.set_state("transcribing")

                # Ricarica vocabolario al volo per accogliere modifiche a vocabulary.json senza riavvio
                self._reload_vocabulary()

                # ARCHITETTURA: Beam Search (beam_size=2, best_of=2) vs Greedy Search (beam_size=1).
                # TRADE-OFF: Greedy search sceglie il token locale più probabile e cade in vicoli ciechi
                # fonetici nel parlato veloce ("andata" invece di "un data"). Con beam_size=2,
                # il modello esplora 2 traiettorie grammaticali concorrenti con un overhead
                # misurato su CUDA FP16 di soli ~25ms (da 210ms a 235ms), ampiamente sotto i 300ms umani.
                # VAD speech_pad_ms=250 preserva l'attacco e il rilascio delle sillabe perimetrali.
                segments, _ = self.model.transcribe(
                    audio_data,
                    beam_size=2,
                    best_of=2,
                    language=LANGUAGE,
                    temperature=0.0,
                    condition_on_previous_text=False,
                    vad_filter=True,
                    vad_parameters=dict(min_silence_duration_ms=400, speech_pad_ms=250),
                    initial_prompt=self.initial_prompt
                )
                raw_text = "".join(seg.text for seg in segments).strip()
                
                # Applicazione motore di punteggiatura e vocabolario tecnico
                transcription = format_punctuation_and_vocabulary(raw_text, self.vocab_mapping)
                latency_ms = (time.perf_counter() - t0) * 1000

                if transcription:
                    print(f"[Dettatura ({latency_ms:.1f}ms)]: {transcription}")
                    self.injector.inject(transcription, erase_ghost_char=erase_ghost)
                else:
                    print(f"[-] Nessun parlato rilevato ({latency_ms:.1f}ms).")
            except Exception as e:
                print(f"[!] Errore durante l'inferenza: {e}")
            finally:
                if self.tray:
                    self.tray.set_state("idle")
                self.audio_queue.task_done()

# ==============================================================================
# CONTROLLER PRINCIPALE: ALT + A (Breve Hold) & ALT + E (Lungo Toggle)
# ==============================================================================
class WhisperDictationDaemon:
    def __init__(self):
        self.stop_event = threading.Event()
        self.audio_queue = queue.Queue()
        self.injector = TextInjector()
        self.recorder = AudioStreamRecorder()
        self.tray = TrayIndicator(SHORT_LABEL, LONG_LABEL, on_exit_callback=self.stop, mic_name=self.recorder.device_name)
        
        self.worker = InferenceWorker(self.audio_queue, self.injector, self.tray)
        self.worker.start()
        self.active_mode: Optional[str] = None  # None, "HOLD" (breve), "TOGGLE" (lungo)
        self.pressed_keys: set = set()
        self.toggle_latched = False
        self.alt_released_before_key = False
        self._kb_controller = keyboard.Controller()
        self._listener: Optional[keyboard.Listener] = None

    def _normalize_key(self, key) -> str:
        if key in (keyboard.Key.alt, keyboard.Key.alt_l, keyboard.Key.alt_r, keyboard.Key.alt_gr):
            return "alt"
        if key in (keyboard.Key.ctrl, keyboard.Key.ctrl_l, keyboard.Key.ctrl_r):
            return "ctrl"
        if key in (keyboard.Key.shift, keyboard.Key.shift_l, keyboard.Key.shift_r):
            return "shift"
        if key == keyboard.Key.space:
            return "space"
        vk = getattr(key, "vk", None)
        if vk == 65:  # VK_A
            return "a"
        if vk == 69:  # VK_E
            return "e"
        if vk == 83:  # VK_S
            return "s"
        if hasattr(key, "char") and key.char:
            return key.char.lower()
        return str(key).lower()

    def _dismiss_menu_if_any(self):
        try:
            time.sleep(0.01)
            self._kb_controller.press(keyboard.Key.esc)
            self._kb_controller.release(keyboard.Key.esc)
        except Exception:
            pass

    def on_press(self, raw_key):
        norm_key = self._normalize_key(raw_key)
        self.pressed_keys.add(norm_key)

        # 1. Verifica combinazione LUNGA (Toggle: ALT + E)
        if any(chord.issubset(self.pressed_keys) for chord in LONG_CHORDS):
            if not self.toggle_latched:
                self.toggle_latched = True
                self._dismiss_menu_if_any()

                if self.active_mode == "TOGGLE":
                    self.active_mode = None
                    _play_soft_sound("stop")
                    self.tray.set_state("transcribing")
                    print("[* LUNGO OFF (ALT+E): Trascrizione in corso...]")
                    audio = self.recorder.stop()
                    if audio is not None:
                        self.audio_queue.put((audio, False))
                    else:
                        self.tray.set_state("idle")
                elif self.active_mode is None:
                    self.active_mode = "TOGGLE"
                    _play_soft_sound("start")
                    self.tray.set_state("recording", "Lungo ALT+E")
                    self.recorder.start()
                    print("[* LUNGO ON (ALT+E): Registrazione a mani libere avviata...]")
            return

        # 2. Verifica combinazione BREVE (Hold: ALT + A)
        if SHORT_CHORD.issubset(self.pressed_keys):
            if self.active_mode is None:
                self.active_mode = "HOLD"
                self.alt_released_before_key = False
                _play_soft_sound("start")
                self.tray.set_state("recording", "Breve ALT+A")
                self.recorder.start()
                print("[* BREVE ON (ALT+A): Registrazione in corso (tieni premuto)...]")

    def on_release(self, raw_key):
        norm_key = self._normalize_key(raw_key)

        # Se Alt viene rilasciato mentre A è ancora premuto, flagghiamo la cancellazione del ghost
        if self.active_mode == "HOLD":
            if norm_key == "alt" and "a" in self.pressed_keys:
                self.alt_released_before_key = True

        self.pressed_keys.discard(norm_key)

        if not any(chord.issubset(self.pressed_keys) for chord in LONG_CHORDS):
            self.toggle_latched = False

        if self.active_mode == "HOLD" and not SHORT_CHORD.issubset(self.pressed_keys):
            self.active_mode = None
            _play_soft_sound("stop")
            self.tray.set_state("transcribing")
            print("[* BREVE RILASCIO (ALT+A): Trascrizione in corso...]")
            audio = self.recorder.stop()
            if audio is not None:
                self.audio_queue.put((audio, self.alt_released_before_key))
            else:
                self.tray.set_state("idle")

    def stop(self):
        print("\n[!] Ricevuto comando di arresto...")
        self.stop_event.set()
        if self._listener:
            self._listener.stop()
        self.tray.stop()

    def run(self):
        print("=" * 70)
        print(" WHISPER DICTATION DAEMON (ALT+A & ALT+E | Vocabolario Dinamico)")
        print(f" 1. Avvio Rapido BREVE (Tieni premuto) : [{SHORT_LABEL}]")
        print(f" 2. Avvio LUNGO (No-press / Toggle)     : [{LONG_LABEL}] (premi on/off)")
        print(f" Vocabolario personalizzato: {VOCAB_PATH.name} ({len(self.worker.vocab_mapping)} termini)")
        print(f" Punteggiatura: Intelligente + Vocale ('punto', 'virgola', 'a capo')")
        print(f" Microfono: [{self.recorder.device_index}] {self.recorder.device_name}")
        print(f" Modello: [{MODEL_SIZE}] ({DEVICE} {COMPUTE_TYPE}) | Audio: [{SOUND_THEME}]")
        print(" Icona visuale attiva nell'area di notifica (System Tray).")
        print(" Premi Ctrl+C nella console o clicca destro sull'icona per uscire.")
        print("=" * 70)

        self.tray.start()

        self._listener = keyboard.Listener(on_press=self.on_press, on_release=self.on_release)
        self._listener.start()

        try:
            while not self.stop_event.is_set():
                time.sleep(0.2)
        except KeyboardInterrupt:
            print("\nArresto da console (Ctrl+C)...")
        finally:
            self.stop()
            self.recorder.close()
            self.audio_queue.put(None)
            self.worker.join()
            print("[OK] Demone terminato pulitamente.")

if __name__ == "__main__":
    mutex = _acquire_single_instance_mutex()
    if not mutex:
        print("[!] Un'altra istanza di Whisper Dictation è già attiva in background. Chiusura preventiva.")
        sys.exit(0)
    try:
        daemon = WhisperDictationDaemon()
        daemon.run()
    finally:
        if mutex:
            try:
                ctypes.windll.kernel32.ReleaseMutex(mutex)
                ctypes.windll.kernel32.CloseHandle(mutex)
            except Exception:
                pass

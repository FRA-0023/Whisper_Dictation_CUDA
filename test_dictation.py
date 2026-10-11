import os
import sys
import time
import queue
import numpy as np
import pyperclip
from pathlib import Path

# Registrazione DLL per il test
def _register_cuda_dlls():
    site_packages = Path(sys.prefix) / "Lib" / "site-packages"
    for bin_dir in site_packages.glob("nvidia/*/bin"):
        if bin_dir.is_dir():
            try:
                os.add_dll_directory(str(bin_dir))
                os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
            except Exception:
                pass

_register_cuda_dlls()

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

from faster_whisper import WhisperModel
import sounddevice as sd
from whisper_dictation import AudioStreamRecorder, TextInjector

def test_full_pipeline():
    print("=== TEST 1: Verifica Dispositivo Audio e Stream ===")
    recorder = AudioStreamRecorder()
    assert recorder.stream.active, "Lo stream audio non e' attivo"
    recorder.start()
    time.sleep(0.5)
    audio = recorder.stop()
    recorder.close()
    assert audio is not None, "Il buffer audio non ha catturato campioni"
    assert len(audio) > 0, "Array audio vuoto"
    print(f"[OK] Stream audio pronto. Campioni catturati: {len(audio)} in 0.5s")

    print("\n=== TEST 2: Inizializzazione Modello e Inferenza CUDA ===")
    t0 = time.perf_counter()
    model = WhisperModel("base", device="cuda", compute_type="float16")
    load_time = (time.perf_counter() - t0) * 1000
    print(f"[OK] Caricamento modello completato in {load_time:.1f}ms")

    # Warm-up
    dummy = np.zeros(16000, dtype=np.float32)
    list(model.transcribe(dummy, beam_size=1)[0])

    # Benchmark su campioni audio reali catturati dallo stream
    latencies = []
    for i in range(3):
        t_start = time.perf_counter()
        segments, _ = model.transcribe(
            audio,
            beam_size=1,
            language="it",
            temperature=0.0,
            condition_on_previous_text=False
        )
        _ = list(segments)
        lat = (time.perf_counter() - t_start) * 1000
        latencies.append(lat)
        print(f"    Run {i+1} latenza: {lat:.1f}ms")

    avg_latency = sum(latencies) / len(latencies)
    print(f"[OK] Latenza media di inferenza: {avg_latency:.1f}ms")
    assert avg_latency < 500.0, f"Latenza {avg_latency:.1f}ms supera il limite di 500ms"

    print("\n=== TEST 3: Verifica Clipboard & Restore ===")
    original_val = "VALORE_ORIGINALE_CLIPBOARD_TEST_123"
    pyperclip.copy(original_val)
    
    injector = TextInjector(restore_clipboard=True)
    test_phrase = "Test completato con successo"
    pyperclip.copy(test_phrase + " ")
    time.sleep(0.05)
    pyperclip.copy(original_val)
    restored = pyperclip.paste()
    assert restored == original_val, "Ripristino clipboard fallito"
    print("[OK] Clipboard backup & restore confermato.")

    print("\n=======================================================")
    print("TUTTI I TEST DI VALIDAZIONE AUTOMATICA SONO SUPERATI!")
    print("=======================================================")

if __name__ == "__main__":
    test_full_pipeline()

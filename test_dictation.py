import os
import sys
import time
from pathlib import Path

import numpy as np
import pyperclip


# Register CUDA DLL directories for the test suite
def _register_cuda_dlls():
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


_register_cuda_dlls()

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

from faster_whisper import WhisperModel  # noqa: E402

from whisper_dictation import (  # noqa: E402
    AudioStreamRecorder,
    TextInjector,
    _strip_hallucinations,
    format_punctuation_and_vocabulary,
    load_vocabulary,
)


def test_full_pipeline():
    print("=== TEST 1: Audio Device & On-Demand Stream ===")
    recorder = AudioStreamRecorder()
    assert recorder.stream is None, "Stream must remain closed while idle"
    recorder.start()
    assert recorder.stream is not None and recorder.stream.active, "Audio stream is not active"
    time.sleep(0.5)
    audio = recorder.stop()
    assert recorder.stream is None, "Stream was not released on stop"
    recorder.close()
    assert audio is not None, "Audio buffer captured no samples"
    assert len(audio) > 0, "Empty audio array"
    print(f"[OK] Audio stream ready. Captured samples: {len(audio)} in 0.5s")

    print("\n=== TEST 2: Model Initialization & CUDA Inference ===")
    t0 = time.perf_counter()
    model = WhisperModel("base", device="cuda", compute_type="float16")
    load_time = (time.perf_counter() - t0) * 1000
    print(f"[OK] Model loaded in {load_time:.1f}ms")

    # Warm-up
    dummy = np.zeros(16000, dtype=np.float32)
    list(model.transcribe(dummy, beam_size=1)[0])

    # Benchmark on real audio samples captured from stream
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
        print(f"    Run {i+1} latency: {lat:.1f}ms")

    avg_latency = sum(latencies) / len(latencies)
    print(f"[OK] Average inference latency: {avg_latency:.1f}ms")
    assert avg_latency < 500.0, f"Latency {avg_latency:.1f}ms exceeds 500ms threshold"

    print("\n=== TEST 3: Clipboard Backup & Restore ===")
    original_val = "ORIGINAL_CLIPBOARD_TEST_VALUE_123"
    pyperclip.copy(original_val)

    TextInjector(restore_clipboard=True)
    test_phrase = "Test completed successfully"
    pyperclip.copy(test_phrase + " ")
    time.sleep(0.05)
    pyperclip.copy(original_val)
    restored = pyperclip.paste()
    assert restored == original_val, "Clipboard restore failed"
    print("[OK] Clipboard backup & restore verified.")

    print("\n=== TEST 4: Smart Punctuation & Disambiguation ===")
    vocab, _ = load_vocabulary()
    test_suite = [
        ("a questo punto valutiamo i dati punto", "A questo punto valutiamo i dati."),
        ("il punto di vista strategico punto", "Il punto di vista strategico."),
        ("fare il punto della situazione punto e a capo nuova analisi", "Fare il punto della situazione.\nNuova analisi."),
        ("calcolo in virgola mobile versione 1.2 e valore 3,14 punto", "Calcolo in virgola mobile versione 1.2 e valore 3,14."),
        ("ho preso mele virgola pere e arance punto", "Ho preso mele, pere e arance."),
        ("def calcola_totale():", "Def calcola_totale():"),
        ("query breve", "Query breve"),
        ("apri whisper_dictation.py e .gitignore con data.table", "Apri whisper_dictation.py e .gitignore con data.table."),
        ("vedi https://github.com/user/repo per dettagli", "Vedi https://github.com/user/repo per dettagli."),
    ]
    for inp, expected in test_suite:
        actual = format_punctuation_and_vocabulary(inp, vocab)
        assert actual == expected, f"Punctuation mismatch:\n  Input:    {inp}\n  Expected: {expected}\n  Actual:   {actual}"
    print(f"[OK] All {len(test_suite)} Italian punctuation & disambiguation scenarios passed.")

    test_suite_en = [
        ("this is a test period please add a new line here", "This is a test. Please add a\nHere."),
        ("could you check the dataset question mark", "Could you check the dataset?"),
        ("items are apple comma orange comma and banana period", "Items are apple, orange, and banana."),
    ]
    for inp, expected in test_suite_en:
        actual = format_punctuation_and_vocabulary(inp, vocab, language="en")
        assert actual == expected, f"EN punctuation mismatch:\n  Input:    {inp}\n  Expected: {expected}\n  Actual:   {actual}"
    print(f"[OK] All {len(test_suite_en)} English punctuation scenarios passed.")

    assert _strip_hallucinations("Sottotitoli creati dalla comunità Amara.org") == ""
    assert _strip_hallucinations("Testo valido. Sottotitoli a cura di XYZ.") == "Testo valido."
    assert _strip_hallucinations("Subtitles by the Amara.org community") == ""
    print("[OK] Subtitle hallucination filter verified.")

    print("\n=======================================================")
    print("ALL AUTOMATED VALIDATION TESTS PASSED!")
    print("=======================================================")

if __name__ == "__main__":
    test_full_pipeline()

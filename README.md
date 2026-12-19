# 🎙️ Whisper Dictation CUDA Daemon

[![Language-Python](https://img.shields.io/badge/Language-Python%203.11-3776AB?style=flat&logo=python&logoColor=white)](https://www.python.org/)
[![Engine-faster--whisper](https://img.shields.io/badge/Engine-faster--whisper%20(CTranslate2)-FF6F00?style=flat)](https://github.com/SYSTRAN/faster-whisper)
[![Hardware-CUDA%20FP16](https://img.shields.io/badge/Compute-NVIDIA%20CUDA%20FP16-76B900?style=flat&logo=nvidia&logoColor=white)](https://developer.nvidia.com/cuda-zone)
[![Platform-Windows](https://img.shields.io/badge/Platform-Windows%2011%20%7C%2010-0078D4?style=flat&logo=windows&logoColor=white)](https://www.microsoft.com/)
[![License-MIT](https://img.shields.io/badge/License-MIT-green.svg?style=flat)](LICENSE)

---

## 1. Executive Summary

Commercial cloud speech-to-text clients (such as Wispr Flow) introduce recurring subscription costs, vendor lock-in, latency jitter (300ms–1500ms), and enterprise privacy vulnerabilities by exfiltrating user audio over the internet. 

**Whisper Dictation CUDA Daemon** is a production-grade, zero-cost, strictly offline continuous dictation and push-to-talk system designed for Windows. Operating natively on dedicated **NVIDIA CUDA hardware**, it delivers **real-time inference latency (<170ms on small, <50ms on base)** with a constrained **VRAM footprint (<1 GB)**, keeping the vast majority of GPU resources free for multitasking.

---

## 2. Key Capabilities & Engineering Highlights

- **Ultra-Low Latency Inference**: Powered by CTranslate2 FP16 execution on CUDA, delivering greedy decoding in real time on standard speech utterances.
- **Tri-Mode Ergonomic Home-Row Shortcuts**:
  - `ALT + A`: **Push-to-Talk (Hold)** for short phrases (left thumb on `ALT`, pinky on `A`).
  - `ALT + Q`: **Hands-Free (Toggle)** for long dictation without continuous holding.
  - `ALT + L`: **Language Switcher (Toggle IT ⇄ EN)** with visual color state in the System Tray (Emerald Green = Italian, Cobalt Blue = English).
- **Hardware-Synchronized Anti-Ghosting**: Eliminates keyup race conditions (e.g. thumb releasing Alt slightly before the finger releases A) via `GetAsyncKeyState` detachment gating and Win32 `VK_BACK` injection.
- **Smart Punctuation & Vocal Commands**: Automatic sentence capitalization, terminal period insertion, typographic space stripping, and voice-command recognition (`"punto"`, `"virgola"`, `"a capo"`).
- **Domain-Biased Vocabulary (`vocabulary.json`)**: Solves out-of-vocabulary technical jargon ("NVIDIA", "GitHub", "README", "Python", "CUDA", "Pull Request", "Docker") via transformer prompt seeding and real-time regex normalization without model re-training.
- **Chill Studio Chimes**: Asynchronous, soft stereo chimes (`Speech On.wav` and `Speech Off.wav`) via the Windows Core Audio mixer, eliminating harsh motherboard buzzers.
- **Zero-Console Background Execution**: 100% silent execution via `pythonw.exe` and VBScript with a dynamic Windows System Tray indicator.

---

## 3. System Architecture

```
                                  +-------------------------------+
                                  | Windows Keyboard Events (OS)  |
                                  +---------------+---------------+
                                                  |
                                (ALT+A: Hold PTT / ALT+Q: Toggle)
                                                  v
                                    +----------------------------+
                                    |  Hotkey Listener (pynput)  |
                                    +--------------+-------------+
                                                   |
                         +-------------------------+-------------------------+
                         | (Start/Stop events)                               | (Hardware release sync)
                         v                                                   v
       +------------------------------------+               +---------------------------------+
       | AudioStreamRecorder (sounddevice)  |               | Anti-Ghosting Hardware Gate     |
       | 16kHz mono WASAPI persistent RAM   |               | Polls GetAsyncKeyState physical |
       +-----------------+------------------+               | release & cleans orphan keys    |
                         | (float32 PCM)                    +----------------+----------------+
                         v                                                   |
               +-------------------+                                         |
               |  Inference Queue  |                                         |
               +---------+---------+                                         |
                         |                                                   |
                         v                                                   |
           +-----------------------------+                                   |
           | InferenceWorker Thread      |                                   |
           | faster-whisper (CTranslate2)|                                   |
           | CUDA FP16, beam_size=1      |                                   |
           | Dynamic vocabulary prompt   |                                   |
           +-------------+---------------+                                   |
                         |                                                   |
                         v                                                   |
           +-----------------------------+                                   |
           | Smart Punctuation Engine    |                                   |
           | Vocal commands & casing     |                                   |
           | vocabulary.json mapping     |                                   |
           +-------------+---------------+                                   |
                         | (Formatted Text)                                  |
                         v                                                   v
           +-----------------------------------------------------------------+
           |                   TextInjector (Clipboard)                      |
           |      Atomic O(1) WM_PASTE / Ctrl+V + State Restoration          |
           +-----------------------------------------------------------------+
```

---

## 4. Hardware Benchmarks

Evaluated under real-world conditions on Windows 11 with dedicated mobile GPU hardware:

| Metric | Measured Value (`small`) | Measured Value (`base`) | Target Constraint | Result |
|---|---|---|---|---|
| **GPU Architecture** | Dedicated NVIDIA Mobile GPU | Dedicated NVIDIA Mobile GPU | CUDA Enabled | Validated |
| **VRAM Consumption** | **~940 MiB** | **~305 MiB** | < 1024 MiB | **Passed** |
| **Inference Latency (2s audio)** | **~168 ms** | **~44.7 ms** | < 500 ms | **Passed (Real-Time)** |
| **Total End-to-End Latency** | **~210 ms** | **~95 ms** | < 500 ms | **Passed** |
| **Host System RAM** | **~240 MB** | **~230 MB** | Minimal | **Passed** |
| **Idle CPU Load** | **0.0% – 0.1%** | **0.0% – 0.1%** | Negligible | **Passed** |
| **Network Traffic** | **0 KB** | **0 KB** | 100% Offline | **Passed (Zero Cloud)** |

---

## 5. Custom Vocabulary & Audio Configuration

### Private Vocabulary (`vocabulary.json`)
Personal domain terms, acronyms, and phonetic corrections are kept **strictly private** and excluded from Git tracking via `.gitignore`. 
On first run or fresh clone, the system automatically bootstraps `vocabulary.json` from [`vocabulary.example.json`](vocabulary.example.json). Any local modifications take effect dynamically in real time without restarting:

```json
{
  "dictionary": {
    "inviglia": "NVIDIA",
    "ridmini": "README",
    "git hub": "GitHub",
    "gitignore": ".gitignore",
    "ai noise": "AI Noise"
  },
  "initial_prompt_keywords": [
    "Data Strategist",
    "Econometria",
    "Time Series",
    "GitHub",
    ".gitignore",
    "AI Noise Cancellation"
  ]
}
```

### Dedicated AI Noise Cancellation Input
The daemon discovers audio input devices dynamically via `config.json` (bootstrapped on first run from [`config.example.json`](config.example.json)). Set `"mic_device_pattern"` to a substring matching a virtual filter (for example `"AI Noise-cancelling"` or `"NVIDIA Broadcast"`) or keep `null` to bind directly to the system default microphone.

---

## 6. Quickstart & Deployment

### Prerequisites
- Python 3.11+
- Windows 10/11 64-bit for full Win32 hotkeys, `SendInput` injection, and tray chimes
- Dedicated NVIDIA GPU with CUDA support for GPU FP16 inference (automatic CPU INT8 fallback when CUDA is unavailable)

### Installation (Cross-Platform)

**Linux / macOS (tests, linting, and static checks):**
```bash
git clone https://github.com/FRA-0023/Whisper_Dictation_CUDA.git
cd Whisper_Dictation_CUDA
python3.11 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements-ci.txt -r requirements-dev.txt
```

**Windows (full CUDA runtime):**
```powershell
git clone https://github.com/FRA-0023/Whisper_Dictation_CUDA.git
cd Whisper_Dictation_CUDA
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt
```

Copy `config.example.json` to `config.json` and, if needed, `.env.template` to `.env` for local environment overrides.

### Verification Suite (12 Unit Tests)
```bash
python -m compileall -q dictation tests whisper_dictation.py test_dictation.py
python -m ruff check .
python -m mypy --platform linux dictation whisper_dictation.py tests
python -m mypy --platform win32 dictation whisper_dictation.py tests
python -m pytest -q --tb=short
```

### Execution (Windows)
- **Silent Background Launch**: Double-click `Invisible_run_dictation.vbs`.
- **Windows Autostart**: Double-click `enable_autostart.bat` once to register into `shell:startup` (or `disable_autostart.bat` to remove it).
- **Exit**: Right-click the tray icon near the Windows taskbar clock and select **"Exit"**.

---

## 7. Author

**Francesco Colombini**  
- **GitHub**: [@FRA-0023](https://github.com/FRA-0023)  
- **LinkedIn**: [francescocolombini](https://www.linkedin.com/in/francescocolombini/)

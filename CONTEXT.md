# CONTEXT.md — Whisper Dictation CUDA Engine

## 1. Executive Summary & Problem Framing
The objective of this project is to build an autonomous, zero-cost, privacy-first, offline continuous dictation and push-to-talk daemon for Windows. It is specifically calibrated for an **ASUS TUF Dash F15** laptop equipped with an **NVIDIA GeForce RTX 3050 Laptop GPU (4GB VRAM)**, 16GB RAM, and Windows 11.

Commercial cloud-based dictation services (e.g., Wispr Flow) introduce recurring subscription fees, internet dependency, latency jitter (300ms–1500ms), and corporate privacy leaks. This solution achieves:
- **Sub-50ms inference latency** (average 44.7ms on CUDA FP16).
- **VRAM footprint under 310 MB** (leaving >3.7GB VRAM available for other workloads).
- **Zero network calls**: 100% offline, local compute.

---

## 2. System Architecture & Component Mapping

```
                                      +-------------------------------+
                                      | Windows Keyboard Events (OS)  |
                                      +---------------+---------------+
                                                      |
                                    (ALT+A: Hold PTT / ALT+E: Toggle)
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
           | 16kHz mono WASAPI persistent RAM   |               | Ensures physical key release    |
           +-----------------+------------------+               | & VK_BACK stroke if Alt lifts   |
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
               | Vocal replacements & casing |                                   |
               | vocabulary.json mapping     |                                   |
               +-------------+---------------+                                   |
                             | (Pruned Text)                                     |
                             v                                                   v
               +-----------------------------------------------------------------+
               |                   TextInjector (Clipboard)                      |
               |      Atomic O(1) WM_PASTE / Ctrl+V + State Restoration          |
               +-----------------------------------------------------------------+
```

---

## 3. Key Design Decisions & Trade-Offs

### A. Model Selection: `whisper-base` vs `whisper-small`
- **Empirical Finding**: `whisper-small` on RTX 3050 takes ~3115 ms and ~944 MB VRAM. `whisper-base` takes **44.7 ms** and **305 MB VRAM**.
- **Architectural Decision**: Keep `whisper-base` for sub-50ms real-time responsiveness, but eliminate its vocabulary blind spots via **Dual-Layer Vocabulary Biasing**:
  1. **Transformer Prompt Conditioning**: `initial_prompt` seeded with technical keywords from `vocabulary.json`.
  2. **Deterministic Post-Processing Normalizer**: Instant (<0.1ms) regex replacement mapping spoken / phonetic variants (`ridmini` -> `README`, `git hub` -> `GitHub`).

### B. Hardware Key-Up Race Condition (Ghost Characters)
- **Problem**: When a user releases `ALT + A`, the human thumb releases `ALT` 10–20ms before the finger releases `A`. Windows sees `A` held without `ALT` and types an `a` into the active application.
- **Root Cause Exacerbation**: Because CUDA inference runs in 44ms, the text was pasted *before* the human hand physically lifted off the keyboard switches.
- **Solution**:
  1. `_wait_for_keys_released()` polls `GetAsyncKeyState(0x12)` and `GetAsyncKeyState(0x41)` to guarantee physical detachment before injection.
  2. Direct Win32 `keybd_event(0x08)` (`VK_BACK`) erases any orphan character before triggering atomic `Ctrl+V`.

### C. Audio Feedback Design
- **Elimination of `winsound.Beep`**: Motherboard square-wave buzzer produced harsh 8-bit artifacts.
- **Adoption of Studio Chimes**: Asynchronous playback of `C:\Windows\Media\Speech On.wav` and `Speech Off.wav` through the Windows Core Audio mixer.

---

## 4. Hardware Verification Benchmarks

| Metric | Measured Value | Constraint | Status |
|---|---|---|---|
| **GPU Model** | NVIDIA GeForce RTX 3050 Laptop | 4GB VRAM | Pass |
| **VRAM Footprint** | 305 MiB | < 1024 MiB | Pass (30% of budget) |
| **Warm Inference Latency** | 44.7 ms (2s audio) | < 500 ms | Pass (11x faster) |
| **Total End-to-End Latency** | ~95 ms | < 500 ms | Pass |
| **System RAM Usage** | ~230 MB | < 16 GB | Pass (1.4% of system) |
| **CPU Usage (Idle)** | 0.0% – 0.1% | Minimal | Pass |
| **Network Traffic** | 0 KB | 100% Offline | Pass |

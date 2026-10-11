# CONTEXT.md — Whisper Dictation CUDA Engine

## 1. Executive Summary & Problem Framing
The objective of this project is to build an autonomous, zero-cost, privacy-first, offline continuous dictation and push-to-talk daemon for Windows. It is specifically calibrated for a Windows workstation equipped with a dedicated mobile NVIDIA GPU (<1GB VRAM footprint constraint) and 16GB system RAM.

Commercial cloud-based dictation services (e.g., Wispr Flow) introduce recurring subscription fees, internet dependency, latency jitter (300ms–1500ms), and corporate privacy leaks. This solution achieves:
- **Real-time inference latency** (~168ms on `small`, ~44.7ms on `base` with CUDA FP16).
- **VRAM footprint under 950 MB on `small` and under 310 MB on `base`**.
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

### A. Model Selection: `whisper-small` vs `whisper-base`
- **Empirical Benchmark**:
  - `whisper-small`: 244M parameters, ~168 ms latency on CUDA FP16, ~940 MB VRAM footprint. Drastic drop in Word Error Rate (WER) on fast conversational Italian and technical terminology.
  - `whisper-base`: 74M parameters, ~44.7 ms latency, ~305 MB VRAM footprint. Very fast, but more prone to phonetic confusion on fast speech.
- **Architectural Solution**: Default to `whisper-small` for production acoustic discrimination while preserving <200ms latency and <1GB VRAM, augmented by **Dual-Layer Vocabulary Biasing**:
  1. **Transformer Prompt Conditioning**: `initial_prompt` seeded with technical keywords from `vocabulary.json`.
  2. **Deterministic Post-Processing Normalizer**: Instant (<0.1ms) regex replacement mapping spoken / phonetic variants (`ridmini` -> `README`, `git hub` -> `GitHub`, `inviglia` -> `NVIDIA`).

### B. Hardware Key-Up Race Condition (Ghost Characters)
- **Problem**: When a user releases `ALT + A`, the human thumb releases `ALT` 10–20ms before the finger releases `A`. Windows sees `A` held without `ALT` and types an `a` into the active application.
- **Root Cause Exacerbation**: Because CUDA inference runs in ~45-170ms, the text was pasted *before* the human hand physically lifted off the keyboard switches.
- **Solution**:
  1. `_wait_for_physical_release()` polls `GetAsyncKeyState(0x12)` and `GetAsyncKeyState(0x41)` to guarantee physical detachment before injection.
  2. Direct Win32 `keybd_event(0x08)` (`VK_BACK`) erases any orphan character before triggering atomic `Ctrl+V`.

### C. Audio Feedback Design
- **Elimination of `winsound.Beep`**: Motherboard square-wave buzzer produced harsh 8-bit artifacts.
- **Adoption of Studio Chimes**: Asynchronous playback of `C:\Windows\Media\Speech On.wav` and `Speech Off.wav` through the Windows Core Audio mixer.

---

## 4. Hardware Verification Benchmarks

| Metric | Measured Value (`small`) | Measured Value (`base`) | Constraint | Status |
|---|---|---|---|---|
| **GPU Architecture** | Dedicated NVIDIA Mobile GPU | Dedicated NVIDIA Mobile GPU | CUDA Enabled | Pass |
| **VRAM Footprint** | ~940 MiB | 305 MiB | < 1024 MiB | Pass |
| **Warm Inference Latency** | ~168 ms (2s audio) | 44.7 ms (2s audio) | < 500 ms | Pass (Real-Time) |
| **Total End-to-End Latency** | ~210 ms | ~95 ms | < 500 ms | Pass |
| **System RAM Usage** | ~240 MB | ~230 MB | Minimal | Pass |
| **CPU Usage (Idle)** | 0.0% – 0.1% | 0.0% – 0.1% | Minimal | Pass |
| **Network Traffic** | 0 KB | 0 KB | 100% Offline | Pass |

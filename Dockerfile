FROM python:3.11-slim AS builder

ENV PIP_NO_CACHE_DIR=1

# pynput pulls evdev on Linux, which compiles against kernel headers when no wheel matches
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential linux-libc-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements-ci.txt ./
RUN pip install --upgrade pip \
    && pip install --prefix=/install -r requirements-ci.txt

FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends libportaudio2 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/bash appuser

COPY --from=builder /install /usr/local

WORKDIR /app

COPY --chown=appuser:appuser dictation ./dictation
COPY --chown=appuser:appuser whisper_dictation.py config.example.json vocabulary.example.json ./

USER appuser

CMD ["python", "-c", "import dictation; print('Whisper Dictation package ready (CUDA desktop daemon targets Windows).')"]

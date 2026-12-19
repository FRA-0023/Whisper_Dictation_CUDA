FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends libportaudio2 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/bash appuser

WORKDIR /app

COPY requirements-ci.txt ./
RUN pip install --upgrade pip \
    && pip install -r requirements-ci.txt

COPY --chown=appuser:appuser dictation ./dictation
COPY --chown=appuser:appuser whisper_dictation.py config.example.json vocabulary.example.json ./

USER appuser

CMD ["python", "-c", "import dictation; print('Whisper Dictation package ready (CUDA desktop daemon targets Windows).')"]

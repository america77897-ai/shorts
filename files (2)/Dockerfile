FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg fonts-dejavu-core ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    HF_HOME=/app/models \
    OMP_NUM_THREADS=2

WORKDIR /app

RUN pip install --no-cache-dir flask gunicorn requests yt-dlp faster-whisper

# Модель распознавания речи скачивается один раз при сборке
RUN python -c "from faster_whisper import WhisperModel; WhisperModel('tiny', device='cpu', compute_type='int8')"

COPY server.py index.html ./

EXPOSE 8080
CMD gunicorn -w 1 --threads 8 -b 0.0.0.0:${PORT:-8080} --timeout 900 server:app

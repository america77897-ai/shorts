FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core nodejs ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir flask "yt-dlp[default]"
WORKDIR /app
COPY server.py index.html ./
EXPOSE 8080
CMD ["python", "server.py"]

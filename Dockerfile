FROM python:3.11-slim
WORKDIR /app

# yt-dlp needs ca-certificates for HTTPS metadata/thumbnail fetches
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app/server.py /app/server.py
COPY app/probe.py /app/probe.py
COPY app/transcript.py /app/transcript.py
COPY assets/test-frame.png /app/assets/test-frame.png

ENV GATEWAY_LISTEN_HOST=0.0.0.0
ENV GATEWAY_LISTEN_PORT=8887
ENV STATE_DIR=/data
ENV ASSETS_DIR=/app/assets
EXPOSE 8887
CMD ["python", "-u", "/app/server.py"]

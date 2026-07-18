FROM python:3.11-slim
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app/server.py /app/server.py
COPY app/probe.py /app/probe.py
COPY app/transcript.py /app/transcript.py
COPY app/jobs.py /app/jobs.py
COPY app/frames.py /app/frames.py
COPY app/worker.py /app/worker.py
COPY app/manifest.py /app/manifest.py
COPY app/timeline.py /app/timeline.py
COPY assets/test-frame.png /app/assets/test-frame.png

ENV GATEWAY_LISTEN_HOST=0.0.0.0
ENV GATEWAY_LISTEN_PORT=8887
ENV STATE_DIR=/data
ENV ASSETS_DIR=/app/assets
ENV JOB_STORAGE_LIMIT_BYTES=2147483648
ENV TRANSCRIPT_JOB_TTL_SECONDS=7200
EXPOSE 8887
CMD ["python", "-u", "/app/server.py"]

FROM python:3.14-slim

# Runtime defaults; override with -e. /config, /data, /logs and /media must be
# mounted at runtime (the image intentionally ships no config.json).
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai \
    SCHEDULE=03:30

# ffmpeg/ffprobe: HLS remux + media validation
# openssl:        AES-128 HLS segment decryption
# tzdata:         local time for logs and the daily schedule
# git:            for manual use on mounted or cloned repositories
RUN set -eux; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ffmpeg \
        ca-certificates \
        openssl \
        tzdata \
        git; \
    rm -rf /var/lib/apt/lists/*; \
    ln -snf "/usr/share/zoneinfo/${TZ}" /etc/localtime; \
    echo "${TZ}" > /etc/timezone

WORKDIR /app

# Install dependencies first so editing the source does not invalidate this layer.
COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY HGXZ ./HGXZ

# Pre-create the mount points used by config.example.json and the Unraid
# template. config.json is not baked in, so a /config mount is required.
RUN mkdir -p /config /data /logs /media

EXPOSE 8099

ENTRYPOINT ["python", "-m", "HGXZ.cli"]
CMD ["--daemon"]

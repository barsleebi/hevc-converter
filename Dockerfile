# ============================================================
# FFmpeg VAAPI HEVC Conversion Service — Intel Arc GPU
# ============================================================
# Requires: /dev/dri/renderD128 (or configured device) passed
# through via --device or devices: in docker-compose.yml.
#
# Build:  docker build -t hevc-converter .
# Run:    see docker-compose.yml
# ============================================================

FROM ubuntu:24.04

ARG DEBIAN_FRONTEND=noninteractive

# ---------- Runtime dependencies ----------
# intel-media-va-driver provides the open-source iHD VA-API driver for
# Intel Arc / Xe / Iris GPUs — available in Ubuntu 24.04 universe repo.
# No external Intel repository needed.
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        # iHD VA-API driver for Intel Arc / Xe / iGPU (open-source)
        intel-media-va-driver \
        # VA-API runtime libraries
        libva-drm2 \
        libva-x11-2 \
        # ffmpeg with VAAPI support
        ffmpeg \
        # Python 3.12
        python3 \
        # Diagnostics
        vainfo \
    && rm -rf /var/lib/apt/lists/*

# ---------- Environment defaults ----------
# All values can be overridden at runtime via -e / deploy.env
ENV CONVERTER_DB_PATH=/data/conversion.db \
    CONVERTER_LOG_FILE=/data/conversion.log \
    CONVERTER_SETTINGS_PATH=/data/conversion-settings.json \
    CONVERTER_VAAPI_DEVICE=/dev/dri/renderD128 \
    CONVERTER_FFMPEG=/usr/bin/ffmpeg \
    CONVERTER_FFPROBE=/usr/bin/ffprobe \
    CONVERTER_VIDEO_PRESET=originalHEVC \
    CONVERTER_AUDIO_PRESET=passthrough \
    CONVERTER_POLL_INTERVAL=60 \
    CONVERTER_STABLE_WINDOW=30 \
    CONVERTER_MAX_RETRIES=3 \
    CONVERTER_API_HOST=0.0.0.0 \
    CONVERTER_API_PORT=8787

# ---------- Application code ----------
WORKDIR /app
COPY handbrake-converter.py conversion-api.py update-dashboard.py library-watcher.py ./
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# ---------- Data volume ----------
# Mount a persistent volume here to retain the SQLite DB, logs,
# and settings across container restarts.
VOLUME ["/data"]

# ---------- API port ----------
EXPOSE 8787

ENTRYPOINT ["/entrypoint.sh"]

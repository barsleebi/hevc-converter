#!/usr/bin/env bash
# =============================================================
# HEVC Converter container entrypoint
# Starts the API server in the background, then runs the
# converter in watch mode in the foreground (PID 1 → SIGTERM
# flows to the converter, which finishes the current encode
# before exiting; the API is then cleaned up via EXIT trap).
# =============================================================
set -euo pipefail

# Ensure the data directory exists
mkdir -p "$(dirname "${CONVERTER_DB_PATH:-/data/conversion.db}")"
mkdir -p "$(dirname "${CONVERTER_LOG_FILE:-/data/conversion.log}")"

# ----- Optional startup diagnostics -----
if command -v vainfo >/dev/null 2>&1; then
    echo "[entrypoint] VA-API device: ${CONVERTER_VAAPI_DEVICE:-/dev/dri/renderD128}"
    vainfo --display drm --device "${CONVERTER_VAAPI_DEVICE:-/dev/dri/renderD128}" 2>&1 \
        | grep -E "VA-API|vainfo|H265|HEVC|profile" || true
fi

# ----- Start API server (background) -----
python3 /app/conversion-api.py \
    --host  "${CONVERTER_API_HOST:-0.0.0.0}" \
    --port  "${CONVERTER_API_PORT:-8787}" \
    --db-path      "${CONVERTER_DB_PATH:-/data/conversion.db}" \
    --settings-path "${CONVERTER_SETTINGS_PATH:-/data/conversion-settings.json}" \
    &

API_PID=$!
echo "[entrypoint] API server started (PID $API_PID) on port ${CONVERTER_API_PORT:-8787}"

# Kill the API when this script exits for any reason
cleanup() {
    echo "[entrypoint] Stopping API server (PID $API_PID)"
    kill "$API_PID" 2>/dev/null || true
}
trap cleanup EXIT

# ----- Build converter arguments from environment -----
CONVERTER_ARGS=(
    --watch
    --poll-interval  "${CONVERTER_POLL_INTERVAL:-60}"
    --stable-window  "${CONVERTER_STABLE_WINDOW:-30}"
    --db-path        "${CONVERTER_DB_PATH:-/data/conversion.db}"
    --log-file       "${CONVERTER_LOG_FILE:-/data/conversion.log}"
    --video-preset   "${CONVERTER_VIDEO_PRESET:-originalHEVC}"
    --audio-preset   "${CONVERTER_AUDIO_PRESET:-passthrough}"
)

# Source directories from CONVERTER_SOURCE_DIRS (colon-separated)
if [[ -n "${CONVERTER_SOURCE_DIRS:-}" ]]; then
    IFS=':' read -ra SRCDIRS <<< "$CONVERTER_SOURCE_DIRS"
    for sdir in "${SRCDIRS[@]}"; do
        CONVERTER_ARGS+=(--source-dir "$sdir")
    done
fi

# Archive mappings from CONVERTER_ARCHIVE_MAP (semicolon-separated src=archive pairs)
if [[ -n "${CONVERTER_ARCHIVE_MAP:-}" ]]; then
    IFS=';' read -ra ARCHIVE_PAIRS <<< "$CONVERTER_ARCHIVE_MAP"
    for pair in "${ARCHIVE_PAIRS[@]}"; do
        CONVERTER_ARGS+=(--archive-map "$pair")
    done
fi

# Target mappings from CONVERTER_TARGET_MAP (semicolon-separated src=target pairs)
if [[ -n "${CONVERTER_TARGET_MAP:-}" ]]; then
    IFS=';' read -ra TARGET_PAIRS <<< "$CONVERTER_TARGET_MAP"
    for pair in "${TARGET_PAIRS[@]}"; do
        CONVERTER_ARGS+=(--target-map "$pair")
    done
fi

# Optional config file override
if [[ -n "${CONVERTER_CONFIG:-}" ]]; then
    CONVERTER_ARGS+=(--config "$CONVERTER_CONFIG")
fi

echo "[entrypoint] Starting converter in watch mode"
echo "[entrypoint] Args: ${CONVERTER_ARGS[*]}"

# exec replaces this script as PID 1 so SIGTERM/SIGINT go directly
# to the Python converter process, which handles them gracefully.
exec python3 /app/handbrake-converter.py "${CONVERTER_ARGS[@]}"

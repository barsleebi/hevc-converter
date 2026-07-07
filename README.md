# HEVC Conversion Service

Batch and continuous video conversion to HEVC with automatic GPU detection and CPU fallback. Supports Intel VAAPI (Linux), NVIDIA NVENC, Intel QSV, AMD AMF, Apple VideoToolbox, and software encoding via libx265. Tracks state in SQLite, exposes a JSON API for live stats and quality settings management, and generates a static HTML dashboard.

**Supported platforms:** Linux, macOS, Windows

## Files

| File | Purpose |
|---|---|
| `handbrake-converter.py` | Main conversion engine — detects GPU, scans sources, runs ffmpeg, updates DB |
| `conversion-api.py` | HTTP API server on port 8787 — stats and settings |
| `library-watcher.py` | Lightweight scanner — pre-populates the pending queue from any platform |
| `update-dashboard.py` | Generates a static HTML dashboard from SQLite |
| `Dockerfile` | Ubuntu 24.04 + Intel iHD VA-API driver + ffmpeg (Linux container) |
| `docker-compose.yml` | Production Compose config with Intel GPU passthrough |
| `entrypoint.sh` | Container entrypoint — starts API then converter in watch mode |

---

## Deployment Guide

### Prerequisites

| Platform | Requirement |
|---|---|
| All | Python 3.9+ |
| All | ffmpeg + ffprobe (auto-installed by the script if missing on Windows/macOS/Linux) |
| Linux VAAPI | `/dev/dri/renderD128` device + Intel iHD or Mesa VA driver |
| Linux NVENC | NVIDIA driver + `nvidia-container-toolkit` (Docker) or CUDA libraries (bare metal) |
| Windows | ffmpeg on `PATH` or installed via winget/choco/scoop (auto-detected) |
| macOS | ffmpeg via Homebrew (`brew install ffmpeg`) |

---

### Docker on Linux (recommended)

Docker is the recommended deployment for Linux hosts. The image bundles the Intel iHD VA-API driver and the correct ffmpeg build. For other GPUs, the GPU detection logic at startup selects the right encoder automatically.

#### Step 1 — Clone and configure

```bash
git clone <repo> && cd scripts/ffmpeg

# Edit volume paths in docker-compose.yml to point to your media library
# Replace /path/to/your/media with your actual media directory paths
```

#### Step 2 — Start the service

```bash
docker compose up -d --build
docker compose logs -f          # watch startup GPU detection
curl http://localhost:8787/api/health
```

#### Step 3 — Point to the right GPU

**Intel GPU (VAAPI) — default in docker-compose.yml:**
```yaml
devices:
  - /dev/dri/renderD128:/dev/dri/renderD128
group_add:
  - "26"    # video GID  — verify with: getent group video
  - "303"   # render GID — verify with: getent group render
environment:
  CONVERTER_VAAPI_DEVICE: /dev/dri/renderD128
```
Find your render node: `ls /dev/dri/` — use `renderD128`, `renderD129`, etc.

**NVIDIA GPU (NVENC):**

Install the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) first, then:
```yaml
# Replace the devices/group_add block with:
deploy:
  resources:
    reservations:
      devices:
        - driver: nvidia
          count: 1
          capabilities: [gpu]
# Remove CONVERTER_VAAPI_DEVICE — NVENC is auto-detected
```

**AMD GPU (AMF) or Intel QSV:**
```yaml
# Same as VAAPI — pass the render device:
devices:
  - /dev/dri/renderD128:/dev/dri/renderD128
group_add:
  - "44"    # video GID on most distros
  - "103"   # render GID — verify with: getent group render
# AMF and QSV are auto-detected at startup; no extra env var required
```

**CPU-only (no GPU):**
```yaml
# Remove the devices and group_add sections entirely
# libx265 CPU encoding will be selected automatically
```

#### Step 4 — Verify GPU was selected

```bash
docker compose logs | grep -E "GPU encoder|encoder selected|falling back"
```

Expected output for VAAPI:
```
GPU encoder selected: vaapi (hevc_vaapi) @ /dev/dri/renderD128
```

#### Safe redeploy (preserves DB)

```bash
# Rebuilds image and restarts container; named volume hevc-data is NOT touched
docker compose up -d --build

# ⚠ NEVER use -v — it deletes the volume including your DB and settings
# docker compose down -v   ← DO NOT RUN THIS
```

---

### Linux — Bare Metal / Systemd

Use this if you want to run the converter natively without Docker, or as a systemd service.

#### Step 1 — Install ffmpeg

```bash
# Ubuntu / Debian
sudo apt-get install -y ffmpeg

# Fedora / RHEL
sudo dnf install -y ffmpeg

# NixOS — add to configuration.nix
environment.systemPackages = [ pkgs.ffmpeg ];
```

#### Step 2 — Run once or in watch mode

```bash
# One-shot conversion run
CONVERTER_DB_PATH=/var/lib/hevc/conversion.db \
CONVERTER_LOG_FILE=/var/log/hevc/conversion.log \
CONVERTER_SOURCE_DIRS=/media/movies \
CONVERTER_ARCHIVE_MAP="/media/movies=/media/movies_original" \
python3 handbrake-converter.py

# Continuous watch mode
python3 handbrake-converter.py \
  --source-dir /media/movies \
  --archive-map /media/movies=/media/movies_original \
  --watch --poll-interval 60 --stable-window 30

# Start the API server separately (optional)
CONVERTER_DB_PATH=/var/lib/hevc/conversion.db \
python3 conversion-api.py --host 0.0.0.0 --port 8787
```

#### Step 3 — GPU configuration (bare metal Linux)

**Intel VAAPI:**
```bash
# Verify the render device exists
ls -la /dev/dri/renderD*

# Add your user to the render and video groups
sudo usermod -aG video,render $USER

# Set the device path (default is /dev/dri/renderD128)
export CONVERTER_VAAPI_DEVICE=/dev/dri/renderD128

# Verify VAAPI works
ffmpeg -hide_banner -hwaccel vaapi -hwaccel_device /dev/dri/renderD128 \
  -hwaccel_output_format vaapi -i /dev/null -f null - 2>&1 | head -5
```

**NVIDIA NVENC:**
```bash
# Install NVIDIA drivers and the CUDA toolkit
# ffmpeg must be built with --enable-cuda-nvcc and --enable-libnpp

# Verify NVENC is compiled in
ffmpeg -hide_banner -encoders | grep nvenc

# No env var needed — NVENC is auto-detected at startup
```

**AMD AMF:**
```bash
# Install amdgpu driver with AMF support
# ffmpeg must be built with --enable-amf

ffmpeg -hide_banner -encoders | grep amf
```

#### Step 4 — Systemd service

Create `/etc/systemd/system/hevc-converter.service`:

```ini
[Unit]
Description=HEVC Batch Converter
After=network.target
Wants=network.target

[Service]
Type=simple
User=media
Group=media

# Adjust paths to match your setup
Environment=CONVERTER_DB_PATH=/var/lib/hevc/conversion.db
Environment=CONVERTER_LOG_FILE=/var/log/hevc/conversion.log
Environment=CONVERTER_SOURCE_DIRS=/media/movies
Environment=CONVERTER_ARCHIVE_MAP=/media/movies=/media/movies_original
Environment=CONVERTER_VAAPI_DEVICE=/dev/dri/renderD128

ExecStartPre=/bin/mkdir -p /var/lib/hevc /var/log/hevc
ExecStart=/usr/bin/python3 /opt/hevc-converter/handbrake-converter.py --watch --poll-interval 60
Restart=on-failure
RestartSec=30

# Give the process access to the GPU render device
SupplementaryGroups=video render

[Install]
WantedBy=multi-user.target
```

Enable and start:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now hevc-converter
sudo systemctl status hevc-converter
journalctl -u hevc-converter -f
```

**NixOS (Docker-managed, recommended)** — manage Docker Compose via a systemd unit. Add to your `services.nix`:

```nix
systemd.services."docker-hevc-converter" = {
  description = "HEVC Converter Production Stack (docker compose)";
  after = [ "docker.service" "network-online.target" "your-media-mount.mount" ];
  wants = [ "network-online.target" ];
  requires = [ "your-media-mount.mount" ];
  wantedBy = [ "multi-user.target" ];
  serviceConfig = {
    Type = "simple";
    User = "media";   # replace with the user that owns your media files
    WorkingDirectory = "/path/to/hevc-converter";
    ExecStartPre = "${pkgs.coreutils}/bin/mkdir -p /path/to/your/archive";
    ExecStart = "${pkgs.docker-compose}/bin/docker-compose up --build";
    ExecStop = "${pkgs.docker-compose}/bin/docker-compose down";
    Restart = "on-failure";
    RestartSec = "10s";
    SupplementaryGroups = [ "docker" ];
  };
};
```

Apply with `sudo nixos-rebuild switch`, then verify:

```bash
systemctl status docker-hevc-converter
journalctl -u docker-hevc-converter -f
curl http://localhost:8787/api/health
```

**NixOS (bare metal Python)** — add to `services.nix`:
```nix
systemd.services.hevc-converter = {
  description = "HEVC Batch Converter";
  after = [ "network.target" "your-media-mount.mount" ];
  wantedBy = [ "multi-user.target" ];
  serviceConfig = {
    Type = "simple";
    User = "media";
    SupplementaryGroups = [ "video" "render" ];
    Environment = [
      "CONVERTER_DB_PATH=/var/lib/hevc/conversion.db"
      "CONVERTER_SOURCE_DIRS=/media/movies"
      "CONVERTER_VAAPI_DEVICE=/dev/dri/renderD128"
    ];
    ExecStart = "${pkgs.python3}/bin/python3 /opt/hevc-converter/handbrake-converter.py --watch";
    Restart = "on-failure";
  };
};
```

---

### Windows — Bare Metal

The converter runs natively on Windows using standard Python. NVENC, QSV, and AMF are auto-detected. VAAPI is Linux-only.

#### Step 1 — Install Python and ffmpeg

**Python:** Download from python.org or:
```powershell
winget install Python.Python.3.12
```

**ffmpeg:** The converter will auto-install ffmpeg via winget/choco/scoop if it is not already on your PATH. To install manually:
```powershell
winget install Gyan.FFmpeg      # or: choco install ffmpeg / scoop install ffmpeg
```

Verify:
```powershell
ffmpeg -version
ffprobe -version
```

#### Step 2 — Run the converter

```powershell
# Set environment variables (PowerShell)
$env:CONVERTER_DB_PATH   = "D:\hevc\conversion.db"
$env:CONVERTER_LOG_FILE  = "D:\hevc\conversion.log"
$env:CONVERTER_SOURCE_DIRS = "D:\Media\Movies"
$env:CONVERTER_ARCHIVE_MAP = "D:\Media\Movies=D:\Media\Movies_Original"

# One-shot run
python handbrake-converter.py

# Watch mode (continuous)
python handbrake-converter.py `
  --source-dir "D:\Media\Movies" `
  --archive-map "D:\Media\Movies=D:\Media\Movies_Original" `
  --watch --poll-interval 60 --stable-window 30

# Start the API server in a second terminal
python conversion-api.py --host 127.0.0.1 --port 8787
```

#### Step 3 — GPU configuration (Windows)

GPU detection is automatic — the converter queries `ffmpeg -encoders` at startup and picks the first available from: NVENC → QSV → AMF → CPU.

**NVIDIA NVENC** — verify your ffmpeg build includes it:
```powershell
ffmpeg -hide_banner -encoders | Select-String "nvenc"
# Expected: V..... hevc_nvenc
```
No extra configuration needed. The converter will log:
```
GPU encoder selected: nvenc (hevc_nvenc)
```

**Intel QSV** — requires Intel Media SDK (bundled with Intel graphics drivers):
```powershell
ffmpeg -hide_banner -encoders | Select-String "qsv"
# Expected: V..... hevc_qsv
```

**AMD AMF** — requires AMD driver with AMF support:
```powershell
ffmpeg -hide_banner -encoders | Select-String "amf"
# Expected: V..... hevc_amf
```

**Force a specific encoder** — not normally needed, but you can override by pointing to a custom ffmpeg build:
```powershell
$env:CONVERTER_FFMPEG  = "C:\tools\ffmpeg-nvenc\bin\ffmpeg.exe"
$env:CONVERTER_FFPROBE = "C:\tools\ffmpeg-nvenc\bin\ffprobe.exe"
```

#### Step 4 — Run as a background service (optional)

**Windows Task Scheduler — watch mode:**
```powershell
$action  = New-ScheduledTaskAction -Execute "python" `
             -Argument "D:\hevc-converter\handbrake-converter.py --watch" `
             -WorkingDirectory "D:\hevc-converter"
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "HEVCConverter" -Action $action `
  -Trigger $trigger -Settings $settings -RunLevel Highest
```

**NSSM (Non-Sucking Service Manager)** — install and register as a Windows Service:
```powershell
# Install NSSM
winget install NSSM.NSSM

# Register the converter as a service
nssm install HEVCConverter "python" "D:\hevc-converter\handbrake-converter.py --watch"
nssm set HEVCConverter AppDirectory "D:\hevc-converter"
nssm set HEVCConverter AppEnvironmentExtra `
  "CONVERTER_DB_PATH=D:\hevc\conversion.db" `
  "CONVERTER_SOURCE_DIRS=D:\Media\Movies"
nssm start HEVCConverter
```

---

### macOS — Bare Metal

```bash
# Install ffmpeg with VideoToolbox support (included in the default Homebrew build)
brew install ffmpeg

# Run in watch mode
CONVERTER_DB_PATH=~/Library/Application\ Support/hevc/conversion.db \
CONVERTER_SOURCE_DIRS=~/Movies \
python3 handbrake-converter.py --watch --poll-interval 60

# VideoToolbox is auto-detected — look for this in the startup log:
# GPU encoder selected: videotoolbox (hevc_videotoolbox)
```

---

## GPU & Encoder Detection

At startup the converter runs a preflight check that:

1. Verifies `ffmpeg` and `ffprobe` are installed and executable (auto-installs if missing)
2. Queries `ffmpeg -encoders` to build the list of available video codecs
3. Selects the best available encoder for the current OS (first match wins):

| OS | Priority order |
|---|---|
| Linux | VAAPI → NVENC → QSV → AMF → CPU (libx265) |
| Windows | NVENC → QSV → AMF → CPU (libx265) |
| macOS | VideoToolbox → CPU (libx265) |

For VAAPI, the render device (`CONVERTER_VAAPI_DEVICE`) must also exist on disk. All other GPU encoders require only that the codec is compiled into the ffmpeg binary.

**Startup log example (VAAPI selected):**
```
[INFO] OS: linux
[INFO] Dependency OK: ffmpeg — ffmpeg version 6.x ...
[INFO] Dependency OK: ffprobe — ffprobe version 6.x ...
[INFO] GPU encoder selected: vaapi (hevc_vaapi) @ /dev/dri/renderD128
```

**Startup log example (CPU fallback):**
```
[INFO] OS: linux
[INFO] Dependency OK: ffmpeg — ffmpeg version 6.x ...
[INFO] GPU encoder not available — falling back to libx265 (CPU)
```

The detected encoder is logged at the start of every conversion:
```
[INFO] Running ffmpeg encode [vaapi] -> .converting_Movie_HEVC.mkv
```

**ffmpeg quality flag mapping per encoder:**

| Encoder | Codec | Quality flag | Notes |
|---|---|---|---|
| VAAPI | `hevc_vaapi` | `-global_quality` (CQP) | Linux Intel/AMD GPU |
| NVENC | `hevc_nvenc` | `-cq` | NVIDIA GPU, Linux & Windows |
| QSV | `hevc_qsv` | `-global_quality` | Intel Quick Sync, Linux & Windows |
| AMF | `hevc_amf` | `-qp` | AMD GPU, Linux & Windows |
| VideoToolbox | `hevc_videotoolbox` | `-q:v` | macOS only |
| CPU | `libx265` | `-crf` | Software fallback, all platforms |

---

## Environment Variables

### Converter (`handbrake-converter.py`)

All variables are optional — CLI flags take precedence, then env vars, then the settings JSON file, then built-in defaults.

| Variable | Default | Description |
|---|---|---|
| `CONVERTER_DB_PATH` | `/data/conversion.db` | Path to the SQLite tracking database |
| `CONVERTER_LOG_FILE` | `/data/conversion.log` | Path to the log file |
| `CONVERTER_SETTINGS_PATH` | `/data/conversion-settings.json` | Path to the managed settings JSON file |
| `CONVERTER_SOURCE_DIRS` | `/media/source` | Comma-separated list of source directories to scan. Superseded by `source_directories` in the settings JSON when that key is present. |
| `CONVERTER_ARCHIVE_MAP` | _(none)_ | Semicolon-separated `source=archive` pairs. Originals are moved here after a successful conversion. If not set, originals are deleted (unless a target_path differs from source_path, in which case they are retained). |
| `CONVERTER_TARGET_MAP` | _(none)_ | Semicolon-separated `source=target` pairs. Converted files are written here instead of into the source directory. Source files are retained when target differs from source. |
| `CONVERTER_VIDEO_PRESET` | `originalHEVC` | Named video policy: `originalHEVC`, `downscale1080p`, or `upscale4k` |
| `CONVERTER_AUDIO_PRESET` | `passthrough` | Named audio policy: `passthrough`, `5.1`, or `7.1` |
| `CONVERTER_HEVC_QUALITY` | `25` | Quality value (1–51) passed to the selected encoder (CQP for VAAPI/QSV, CQ for NVENC, CRF for CPU). Lower = higher quality / larger file. 20–28 is the useful range. |
| `CONVERTER_VAAPI_DEVICE` | `/dev/dri/renderD128` | VAAPI render device path — Linux only, used when VAAPI is selected |
| `CONVERTER_FFMPEG` | `ffmpeg` | Path or name of the ffmpeg binary |
| `CONVERTER_FFPROBE` | `ffprobe` | Path or name of the ffprobe binary |
| `CONVERTER_MAX_RETRIES` | `3` | Number of times to retry a failed conversion before marking it as permanently failed |
| `CONVERTER_CONFIG` | _(none)_ | Path to an optional JSON or YAML config file that can set any of the above |

#### Archive vs Target vs In-place behaviour

| Condition | Result |
|---|---|
| `archive_path` set | Original moved to archive directory after successful conversion |
| `target_path` set and differs from source | Converted file written to target; original retained in place |
| Neither set (or target == source) | Original deleted after successful conversion |

#### Multi-Source Libraries

The recommended way to manage multiple source/destination pairs is through the `source_directories` key in `conversion-settings.json`, controlled via the API. This approach also activates **per-source watcher threads** — each directory is polled and converted independently in parallel.

**Config priority (unchanged):** CLI flags > `CONVERTER_SOURCE_DIRS` env var > `source_directories` in settings JSON > built-in default.

##### JSON format

Each entry requires `source`. `target` and `archive` are optional:

```json
{
  "source_directories": [
    {
      "source": "/media/movies",
      "target": "/media/movies",
      "archive": "/media/movies_original"
    },
    {
      "source": "/media/tv",
      "target": "/media/tv_hevc"
    },
    {
      "source": "/media/anime"
    }
  ]
}
```

| Field | Required | Behaviour when omitted |
|---|---|---|
| `source` | Yes | — |
| `target` | No | Defaults to same path as `source` (in-place) |
| `archive` | No | Originals deleted after conversion (no archiving) |

**In-place** — `target` == `source` or `target` omitted: converted file replaces original in the same directory.  
**Copy to target** — `target` differs from `source`: converted file written to `target`; original retained in `source`.  
**Archive** — `archive` set: original moved to `archive` after successful conversion regardless of target.

##### Manage sources via the API

```bash
# View current source_directories
curl http://localhost:8787/api/sources

# Set two source libraries (replaces the entire list)
curl -X PUT http://localhost:8787/api/sources \
  -H 'Content-Type: application/json' \
  -d '[
    {
      "source": "/media/movies",
      "target": "/media/movies",
      "archive": "/media/movies_original"
    },
    {
      "source": "/media/tv",
      "target": "/media/tv_hevc"
    }
  ]'

# Or wrap in an object — both formats are accepted
curl -X PUT http://localhost:8787/api/sources \
  -H 'Content-Type: application/json' \
  -d '{"source_directories": [{"source": "/media/movies"}]}'
```

Restart the converter after updating sources so the new watcher threads are spawned:
```bash
systemctl restart docker-hevc-converter
```

##### Add volumes in docker-compose.yml

Each `source`, `target`, and `archive` path used in the JSON must be mounted into the container. Uncomment and extend the placeholder block in `docker-compose.yml`:

```yaml
volumes:
  - /path/to/your/movies:/media/movies:rw
  - /path/to/your/movies_original:/media/movies_original:rw
  - /path/to/your/tv:/media/tv:rw
  - /path/to/your/tv_hevc:/media/tv_hevc:rw
```

##### Watcher threads

When two or more source directories are configured and the service is in watch mode, a dedicated thread is started for each source. Each thread:
- Creates its own SQLite connection (WAL mode — safe for concurrent writes)
- Runs its own poll loop at the shared `CONVERTER_POLL_INTERVAL`
- Stops cleanly on `SIGTERM` (finishes the current file first)

Single-source deployments use the original sequential loop — no behaviour change.

---

### API Server (`conversion-api.py`)

| Variable | Default | Description |
|---|---|---|
| `CONVERTER_DB_PATH` | `/data/conversion.db` | Path to the SQLite database (read-only access for stats) |
| `CONVERTER_SETTINGS_PATH` | `/data/conversion-settings.json` | Path to the managed settings JSON file (read-write) |
| `CONVERTER_API_HOST` | `127.0.0.1` | Host/IP to bind the HTTP server on. Use `0.0.0.0` for Docker/external access. |
| `CONVERTER_API_PORT` | `8787` | TCP port for the HTTP server |

### Dashboard (`update-dashboard.py`)

| Variable | Default | Description |
|---|---|---|
| `CONVERTER_DB_PATH` | `/data/conversion.db` | Path to the SQLite database |
| `CONVERTER_DASHBOARD_HTML` | `/data/dashboard.html` | Output path for the generated HTML file |

---

## CLI Reference

### `handbrake-converter.py`

```
python3 handbrake-converter.py [OPTIONS]

Options:
  --config PATH             JSON or YAML config file
  --db-path PATH            SQLite database path
  --log-file PATH           Log file path
  --source-dir PATH         Source directory to scan (repeatable)
  --archive-map SRC=ARCH    Move originals to archive after conversion (repeatable)
  --target-map SRC=TARGET   Write converted files to target instead of source (repeatable)
  --video-preset NAME       Video policy preset: originalHEVC | downscale1080p | upscale4k
  --audio-preset NAME       Audio policy preset: passthrough | 5.1 | 7.1
  --hevc-quality N          Quality 1-51 (lower = higher quality; used as CQP/CQ/CRF depending on encoder; default 25)
  --watch                   Run continuously, rescanning on each poll interval
  --poll-interval N         Seconds between scans in watch mode (default: 60)
  --stable-window N         Seconds a file must be unchanged before conversion starts (default: 30)
```

### `conversion-api.py`

```
python3 conversion-api.py [OPTIONS]

Options:
  --host HOST               Bind host (default: 127.0.0.1)
  --port PORT               Bind port (default: 8787)
  --db-path PATH            SQLite database path
  --settings-path PATH      Settings JSON file path
```

### `library-watcher.py`

Scans source directories and registers discovered video files as `pending` in the SQLite database. The converter picks them up on its next poll cycle. Safe to run at any time — uses `INSERT OR IGNORE` so it never overwrites existing records.

Works natively on Linux, macOS, and Windows (stdlib only, no extra packages).

```
python3 library-watcher.py [OPTIONS]

Options:
  --source-dir PATH         Source directory to scan (repeatable; default: /media/source)
  --settings-file PATH      Read source paths from source_directories in this JSON file
                            when no --source-dir is given. Default: /data/conversion-settings.json
                            (or CONVERTER_SETTINGS_PATH env var)
  --db-path PATH            SQLite database path (default: /data/conversion.db)
  --stable-window N         Minimum file age in seconds before registering (default: 30)
  --dry-run                 Print what would be registered without writing to the database
  --force-requeue           Reset permanently-failed entries (status=failed) back to pending
```

Source resolution order: `--source-dir` CLI args → `CONVERTER_SOURCE_DIRS` env var → `source_directories` in settings JSON → `/media/source` fallback.

**Usage examples:**

```bash
# Linux/NixOS — via docker exec (picks up source_directories from settings JSON automatically)
docker exec hevc-converter python3 /app/library-watcher.py

# Explicit source override
docker exec hevc-converter python3 /app/library-watcher.py \
  --source-dir /media/movies --db-path /data/conversion.db

# Windows — native Python against NFS-mounted library
python library-watcher.py \
  --source-dir "\\NAS\plex\movies" --db-path "\\NAS\plex\data\conversion.db"

# Point at a custom settings file (for multi-source auto-discovery)
python3 library-watcher.py --settings-file /path/to/conversion-settings.json

# Dry run to preview what would be queued
python3 library-watcher.py --dry-run

# Re-queue all permanently failed files for another attempt
python3 library-watcher.py --force-requeue

# Cron — every 15 minutes (Linux, auto-reads source_directories from settings)
*/15 * * * * docker exec hevc-converter python3 /app/library-watcher.py >> /var/log/hevc-watcher.log 2>&1
```

---

## Dashboard

The static HTML dashboard (`/data/dashboard.html`) is regenerated every 15 seconds by `update-dashboard.py` (called from the container entrypoint loop) and auto-refreshes in the browser.

### Sections

Each queue is shown as a collapseable section. Active queues (In Progress, Retry, Failed) open by default; Pending, Completed, and Skipped start collapsed.

| Section | Default | Description |
|---|---|---|
| In Progress | Open | Files currently encoding — shows live progress bar, ETA, bitrate |
| Retry Queue | Open | Failed files queued for retry — shows error, retry count |
| Failed | Open | Permanently failed (exhausted retries) — use `--force-requeue` to retry |
| Pending | Collapsed | Files registered but not yet started |
| Completed | Collapsed | Successfully converted files with size and savings |
| Skipped | Collapsed | Files not converted — shows reason (Already HEVC / Unsupported audio) |

### Filter and sort

Each section has a **filter input** (searches filename, path, and all visible columns) and **sortable column headers** (click once for ascending, again for descending).

---

## Retry and failure behaviour

| Scenario | First scan | After max retries |
|---|---|---|
| Probe failure (ffprobe error) | `retry_wait` — retried on next scan | `failed` — skipped until `--force-requeue` |
| ffmpeg encode failure | `retry_wait` — retried on next scan | `failed` — skipped until `--force-requeue` |
| File changes on disk (different hash) | Re-queued automatically regardless of prior status | — |

`--force-requeue` resets all `failed` rows to `pending`:
```bash
docker exec hevc-converter python3 /app/library-watcher.py \
  --source-dir /media/source --force-requeue
```

---

## API Reference

Base URL: `http://<host>:8787`

All responses are `Content-Type: application/json`. All mutation endpoints accept `Content-Type: application/json` bodies. CORS headers are set on every response (`Access-Control-Allow-Origin: *`).

---

### `GET /`

Returns the list of available endpoints.

```json
{
  "service": "conversion-api",
  "endpoints": [
    "/api/health",
    "/api/stats",
    "/api/jobs",
    "/api/settings",
    "/api/settings/schema",
    "/api/settings/defaults",
    "/api/settings/video/<preset>",
    "/api/settings/audio/<preset>",
    "/api/settings/audio-normalization",
    "/api/sources"
  ]
}
```

---

### `GET /api/health`

Liveness check.

```json
{
  "status": "ok",
  "timestamp": "2026-03-16T15:00:00+00:00",
  "db_path": "/data/conversion.db",
  "settings_path": "/data/conversion-settings.json"
}
```

---

### `GET /api/stats[?limit=N]`

Summary counts and recent job rows. `limit` defaults to 50, max 200.

```json
{
  "summary": {
    "avg_progress": 42.5,
    "completed": 300,
    "conv_bytes": 931135488,
    "failed": 2,
    "in_progress": 1,
    "orig_bytes": 4328521728,
    "retry_wait": 0,
    "skipped": 115,
    "total": 418
  },
  "recent": [ /* same shape as /api/jobs */ ]
}
```

---

### `GET /api/jobs[?limit=N]`

Recent conversion records. `limit` defaults to 50, max 200. Ordered by most recently active.

```json
{
  "jobs": [
    {
      "id": 418,
      "source_path": "/media/source/Movie.mkv",
      "dest_path": "/media/source/Movie_HEVC.mkv",
      "status": "in_progress",
      "file_size_original": 4126036182,
      "file_size_converted": null,
      "start_time": "2026-03-16 15:48:59",
      "end_time": null,
      "conversion_percent": 67.3,
      "eta_seconds": 94,
      "fps": 24.6,
      "current_bitrate": "3200.0kbits/s",
      "status_detail": "67.3% @ 2.50x - ETA 01:34",
      "selected_video_policy": "originalHEVC",
      "selected_audio_policy": "passthrough",
      "updated_at": "2026-03-16 15:51:23",
      "last_progress_update": "2026-03-16 15:51:23"
    }
  ]
}
```

**Status values:**

| Status | Meaning |
|---|---|
| `pending` | Queued, not yet started |
| `in_progress` | Currently encoding |
| `retry_wait` | Failed, will be retried on next scan |
| `completed` | Successfully converted |
| `failed` | Exceeded max retries — use `--force-requeue` to retry |
| `skipped_already_hevc` | Source was already HEVC, no conversion needed |
| `skipped_unsupported_audio` | Audio codec not supported in passthrough mode |

---

### `GET /api/settings`

Full settings document.

```json
{
  "active_defaults": {
    "audio_preset": "passthrough",
    "video_preset": "originalHEVC"
  },
  "audio_normalization": {
    "codec": "aac",
    "fallback_bitrate_multichannel_kbps": 256,
    "fallback_bitrate_stereo_kbps": 128
  },
  "audio_policies": {
    "5.1": { "keep_original_if_compatible": false, "mode": "normalize_5_1", "preferred_codec": "aac", "preset_name": "5.1" },
    "7.1": { "keep_original_if_compatible": false, "mode": "normalize_7_1", "preferred_codec": "aac", "preset_name": "7.1" },
    "passthrough": { "keep_original_if_compatible": true, "mode": "passthrough", "preferred_codec": "copy", "preset_name": "passthrough" }
  },
  "updated_at": "2026-03-16T15:00:00+00:00",
  "version": 1,
  "video_policies": {
    "downscale1080p": { "hevc_quality": 28, "hdr_mode": "preserve", "preset_name": "downscale1080p", "quality_profile": "balanced", "scaling_mode": "downscale", "target_height": 1080 },
    "originalHEVC":   { "hevc_quality": 25, "hdr_mode": "preserve", "preset_name": "originalHEVC",   "quality_profile": "balanced", "scaling_mode": "original",   "target_height": null },
    "upscale4k":      { "hevc_quality": 23, "hdr_mode": "preserve", "preset_name": "upscale4k",      "quality_profile": "balanced", "scaling_mode": "upscale",    "target_height": 2160 }
  }
}
```

---

### `GET /api/settings/schema`

Describes which fields are editable and what values are allowed.

---

### `PUT /api/settings/video/<preset>`

Update editable quality fields for a video preset. Only `quality_profile`, `hevc_quality`, and `hdr_mode` are accepted.

```bash
curl -X PUT http://localhost:8787/api/settings/video/downscale1080p \
  -H 'Content-Type: application/json' \
  -d '{"hevc_quality": 24}'
```

**Editable fields:**

| Field | Type | Values | Notes |
|---|---|---|---|
| `hevc_quality` | integer | 1 – 51 | Quality scale (CQP/CQ/CRF depending on encoder). Lower = higher quality, larger file. Typical range 20–30. |
| `quality_profile` | string | `balanced` \| `quality` \| `throughput` | Informational label |
| `hdr_mode` | string | `preserve` \| `disable` | `preserve` keeps HDR metadata and uses 10-bit pipeline |

---

### `PUT /api/settings/audio/<preset>`

Only `keep_original_if_compatible` (boolean) is editable.

```bash
curl -X PUT http://localhost:8787/api/settings/audio/passthrough \
  -H 'Content-Type: application/json' \
  -d '{"keep_original_if_compatible": false}'
```

**Audio preset modes:**

| Preset | Mode | Behaviour |
|---|---|---|
| `passthrough` | `passthrough` | Copies all audio streams unchanged. Requires aac, ac3, eac3, truehd, dts, or flac. |
| `5.1` | `normalize_5_1` | Re-encodes audio to AAC 5.1 (6 channels) |
| `7.1` | `normalize_7_1` | Re-encodes audio to AAC 7.1 (8 channels) |

---

### `PUT /api/settings/audio-normalization`

```bash
curl -X PUT http://localhost:8787/api/settings/audio-normalization \
  -H 'Content-Type: application/json' \
  -d '{"fallback_bitrate_stereo_kbps": 192, "fallback_bitrate_multichannel_kbps": 384}'
```

| Field | Range | Default |
|---|---|---|
| `fallback_bitrate_stereo_kbps` | 32 – 320 | `128` |
| `fallback_bitrate_multichannel_kbps` | 64 – 640 | `256` |

---

### `GET /api/sources`

Returns the current `source_directories` list from the settings file.

```bash
curl http://localhost:8787/api/sources
```

```json
{
  "source_directories": [
    {
      "source": "/media/movies",
      "target": "/media/movies",
      "archive": "/media/movies_original"
    },
    {
      "source": "/media/tv",
      "target": "/media/tv_hevc"
    }
  ]
}
```

---

### `PUT /api/sources`

Replaces the entire `source_directories` list. Accepts either a JSON array directly or a `{"source_directories": [...]}` wrapper object.

```bash
# Array body (direct)
curl -X PUT http://localhost:8787/api/sources \
  -H 'Content-Type: application/json' \
  -d '[
    {
      "source": "/media/movies",
      "target": "/media/movies",
      "archive": "/media/movies_original"
    },
    {
      "source": "/media/tv",
      "target": "/media/tv_hevc"
    },
    {
      "source": "/media/anime"
    }
  ]'

# Object body (equivalent)
curl -X PUT http://localhost:8787/api/sources \
  -H 'Content-Type: application/json' \
  -d '{"source_directories": [{"source": "/media/movies"}]}'
```

| Field | Required | Description |
|---|---|---|
| `source` | Yes | Container path to scan for video files |
| `target` | No | Container path for converted output. Omit or set equal to `source` for in-place. |
| `archive` | No | Container path to move originals after conversion. Omit to delete originals on success. |

Restart the service after updating to spawn new watcher threads:
```bash
systemctl restart docker-hevc-converter
```

---

## Video Presets

| Preset | Resolution | HEVC Quality | Use Case |
|---|---|---|---|
| `originalHEVC` | Unchanged | 25 | Standard conversion — keeps source resolution, converts to HEVC |
| `downscale1080p` | Max 1080p | 28 | Reduce storage for older 4K content |
| `upscale4k` | 2160p | 23 | Upscale 1080p content to 4K |

**Quality guide (applies to all encoders — CQP/CQ/CRF):**

| Range | Quality |
|---|---|
| 15 – 20 | Near-lossless, very large files |
| 20 – 25 | High quality, good compression |
| 25 – 30 | Balanced — recommended default range |
| 30 – 40 | Aggressive compression, visible quality loss |
| 40 – 51 | Low quality |

---

## Docker

The Docker image is built on Ubuntu 24.04 and includes the Intel iHD VA-API driver. It is the recommended deployment on Linux hosts with an Intel GPU. On other hardware the container still works — GPU detection at startup will select NVENC/AMF if available, or fall back to CPU.

### Volume mounts

| Container path | Purpose |
|---|---|
| `/data` | Persistent state: SQLite DB, log, settings JSON |
| `/media/source` | Source media (can be mounted `:ro`) |
| `/media/target` | Converted output (only needed if target differs from source) |
| `/media/archive` | Archive for originals (only needed if using archive mode) |

### Example custom deployment

```yaml
services:
  hevc-converter:
    image: hevc-converter:latest
    devices:
      - /dev/dri/renderD128:/dev/dri/renderD128
    group_add: ["26", "303"]
    volumes:
      - /mnt/nas/movies:/media/source:ro
      - /mnt/nas/movies_hevc:/media/target:rw
      - hevc-data:/data
    ports:
      - "8787:8787"
    environment:
      CONVERTER_SOURCE_DIRS: /media/source
      CONVERTER_TARGET_MAP: /media/source=/media/target
      CONVERTER_VIDEO_PRESET: originalHEVC
      CONVERTER_HEVC_QUALITY: "25"
volumes:
  hevc-data:
```

### Health check

```bash
curl http://localhost:8787/api/health
# or
docker inspect --format='{{.State.Health.Status}}' hevc-converter
```

---

## Database Schema

SQLite database at `$CONVERTER_DB_PATH`. The `_ensure_columns()` migration runs at startup and is safe to run against existing databases — it only adds columns, never drops or modifies them.

**Table: `conversions`**

| Column | Type | Description |
|---|---|---|
| `id` | INTEGER | Auto-increment primary key |
| `source_path` | TEXT UNIQUE | Absolute path to the source file |
| `source_hash` | TEXT | SHA-256 of the first 10 MB of the source file |
| `dest_path` | TEXT | Absolute path to the converted output file |
| `status` | TEXT | See status values table above |
| `retry_count` | INTEGER | Number of failed attempts so far |
| `max_retries` | INTEGER | Retry limit for this record |
| `start_time` | TIMESTAMP | When encoding began |
| `end_time` | TIMESTAMP | When encoding finished (or failed) |
| `file_size_original` | INTEGER | Source file size in bytes |
| `file_size_converted` | INTEGER | Output file size in bytes |
| `duration_seconds` | REAL | Video duration from ffprobe |
| `created_at` | TIMESTAMP | Row creation time |
| `updated_at` | TIMESTAMP | Last update time |
| `conversion_percent` | REAL | Live progress 0–100 |
| `eta_seconds` | INTEGER | Estimated seconds remaining |
| `fps` | REAL | Current encoding frames per second |
| `current_bitrate` | TEXT | Current output bitrate from ffmpeg |
| `status_detail` | TEXT | Human-readable status detail or last error message |
| `selected_video_policy` | TEXT | Video preset name used for this conversion |
| `selected_audio_policy` | TEXT | Audio preset name used for this conversion |
| `last_progress_update` | TIMESTAMP | Time of the last progress write |

---

## Supported Audio Codecs (passthrough mode)

`aac`, `ac3`, `eac3`, `truehd`, `dts`, `flac`

Files with audio codecs not in this list are skipped with status `skipped_unsupported_audio` when using the `passthrough` preset. Use the `5.1` or `7.1` audio presets to re-encode any source audio.

#!/usr/bin/env python3
"""
FFmpeg HEVC Batch Conversion Manager with SQLite tracking.
Converts video files to HEVC using hardware-accelerated encoding (Intel VAAPI,
NVIDIA NVENC, Intel QSV, AMD AMF, Apple VideoToolbox) with automatic GPU
detection and CPU (libx265) fallback. Supports Linux, macOS, and Windows.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import signal
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, replace as dataclass_replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SAFE_IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]*$")

sqlite3.register_adapter(datetime, lambda val: val.isoformat(" "))
sqlite3.register_converter("timestamp", lambda val: datetime.fromisoformat(val.decode()))

STATUS_PENDING = "pending"
STATUS_IN_PROGRESS = "in_progress"
STATUS_RETRY_WAIT = "retry_wait"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_SKIPPED_ALREADY_HEVC = "skipped_already_hevc"
STATUS_SKIPPED_UNSUPPORTED_AUDIO = "skipped_unsupported_audio"

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv", ".m4v"}
PASSTHROUGH_AUDIO_CODECS = {"aac", "ac3", "eac3", "truehd", "dts", "flac"}
# Subtitle codecs that can be directly copied into MKV
MKV_SUBTITLE_CODECS = {"subrip", "srt", "ass", "ssa", "webvtt", "hdmv_pgs_subtitle", "dvd_subtitle"}
# Subtitle codecs that must be transcoded to subrip before muxing into MKV
# mov_text (tx3g, codec_id 94213) is MP4-only and cannot be copied into MKV
MKV_CONVERT_SUBTITLE_CODECS = {"mov_text"}
DEFAULT_DB_PATH = "/data/conversion.db"
DEFAULT_LOG_FILE = "/data/conversion.log"
DEFAULT_VAAPI_DEVICE = "/dev/dri/renderD128"
DEFAULT_FFMPEG = "ffmpeg"   # resolved via PATH; works on NixOS and in Docker
DEFAULT_FFPROBE = "ffprobe"
DEFAULT_SETTINGS_PATH = "/data/conversion-settings.json"
DEFAULT_SOURCE_DIR = "/media/source"
DEFAULT_ARCHIVE_PATH = "/media/archive"

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SourceDirectory:
    path: str
    target_path: str | None = None
    archive_path: str | None = None

    def __post_init__(self) -> None:
        if not self.path:
            raise ValueError("Source path cannot be empty")
        if self.target_path is not None and not self.target_path:
            raise ValueError("target_path cannot be empty")


@dataclass(frozen=True)
class VideoPolicy:
    preset_name: str = "originalHEVC"
    scaling_mode: str = "original"
    target_height: int | None = None
    quality_profile: str = "balanced"
    hevc_quality: int = 25
    hdr_mode: str = "preserve"

    def __post_init__(self) -> None:
        allowed_scaling_modes = {"original", "downscale", "upscale"}
        allowed_hdr_modes = {"preserve", "disable"}
        if self.scaling_mode not in allowed_scaling_modes:
            raise ValueError(f"Unsupported scaling mode: {self.scaling_mode}")
        if self.hdr_mode not in allowed_hdr_modes:
            raise ValueError(f"Unsupported HDR mode: {self.hdr_mode}")
        if not 1 <= self.hevc_quality <= 51:
            raise ValueError("hevc_quality must be between 1 and 51 (lower = higher quality / larger file)")
        if self.scaling_mode == "original" and self.target_height is not None:
            raise ValueError("target_height must be omitted when scaling_mode is original")
        if self.scaling_mode in {"downscale", "upscale"} and self.target_height not in {1080, 2160}:
            raise ValueError("target_height must be 1080 or 2160 for scaling policies")


@dataclass(frozen=True)
class AudioPolicy:
    preset_name: str = "passthrough"
    mode: str = "passthrough"
    preferred_codec: str = "copy"
    keep_original_if_compatible: bool = True

    def __post_init__(self) -> None:
        allowed_modes = {"passthrough", "normalize_5_1", "normalize_7_1"}
        allowed_codecs = {"copy", "aac"}
        if self.mode not in allowed_modes:
            raise ValueError(f"Unsupported audio mode: {self.mode}")
        if self.preferred_codec not in allowed_codecs:
            raise ValueError(f"Unsupported audio codec: {self.preferred_codec}")
        if self.mode == "passthrough" and self.preferred_codec != "copy":
            raise ValueError("Passthrough mode must use the copy codec")
        if self.mode != "passthrough" and self.preferred_codec != "aac":
            raise ValueError("Normalization modes must use AAC")


@dataclass(frozen=True)
class EncoderProfile:
    """Describes the selected hardware or software encoder and its ffmpeg flags."""
    name: str                        # "vaapi" | "nvenc" | "qsv" | "amf" | "videotoolbox" | "cpu"
    codec: str                       # ffmpeg codec name, e.g. "hevc_vaapi", "libx265"
    hwaccel: str | None              # value for -hwaccel, or None for CPU
    hwaccel_device: str | None       # value for -hwaccel_device, or None
    hwaccel_output_format: str | None  # value for -hwaccel_output_format, or None
    use_vaapi_filters: bool          # True → use format=vaapi / scale_vaapi filters
    quality_flag: str                # ffmpeg flag for quality: "-global_quality", "-cq", "-crf", "-qp", "-q:v"


@dataclass(frozen=True)
class RuntimeConfig:
    source_dirs: list[SourceDirectory]
    db_path: str
    log_file: str
    ffmpeg: str
    ffprobe: str
    vaapi_device: str
    video_policy: VideoPolicy
    audio_policy: AudioPolicy
    audio_fallback_stereo_kbps: int = 128
    audio_fallback_multichannel_kbps: int = 256
    max_retries: int = 3
    watch_mode: bool = False
    poll_interval: int = 60
    stable_window: int = 30
    encoder_profile: EncoderProfile | None = None


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Batch-convert media files to HEVC")
    parser.add_argument("--config", help="Path to a JSON or YAML config file")
    parser.add_argument("--db-path", help="Path to the SQLite database")
    parser.add_argument("--log-file", help="Path to the log file")
    parser.add_argument("--source-dir", action="append", help="Source directory to scan; can be repeated")
    parser.add_argument(
        "--archive-map",
        action="append",
        help="Archive mapping in the form /source/path=/archive/path; can be repeated",
    )
    parser.add_argument(
        "--target-map",
        action="append",
        help="Target mapping in the form /source/path=/target/path; can be repeated",
    )
    parser.add_argument("--video-preset", help="Named video policy preset")
    parser.add_argument("--audio-preset", help="Named audio policy preset")
    parser.add_argument("--hevc-quality", type=int, help="HEVC quality 1-51 (lower = higher quality / larger file; used as CQP/CRF/CQ depending on encoder)")
    parser.add_argument("--watch", action="store_true", help="Monitor source directories continuously rather than running once")
    parser.add_argument("--poll-interval", type=int, default=60, help="Seconds between directory scans in watch mode (default: 60)")
    parser.add_argument("--stable-window", type=int, default=30, help="Seconds a file must be unchanged before conversion starts (default: 30)")
    return parser.parse_args()


def load_structured_config(config_path: str | None) -> dict[str, Any]:
    if not config_path:
        return {}

    config_file = Path(config_path)
    if not config_file.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    raw_text = config_file.read_text(encoding="utf-8")
    suffix = config_file.suffix.lower()

    if suffix == ".json":
        return json.loads(raw_text)

    if suffix in {".yaml", ".yml"}:
        try:
            import yaml  # type: ignore
        except ImportError as exc:
            raise RuntimeError("YAML config requested but PyYAML is not installed") from exc
        loaded = yaml.safe_load(raw_text)
        return loaded or {}

    raise ValueError("Config file must use a .json, .yaml, or .yml extension")


def _norm(path: str) -> str:
    """Normalise a filesystem path to the OS-native separator."""
    return os.path.normpath(path.strip()) if path.strip() else path


def parse_archive_map(raw_value: str | None) -> dict[str, str]:
    if not raw_value:
        return {}

    mapping: dict[str, str] = {}
    for item in raw_value.split(";"):
        entry = item.strip()
        if not entry:
            continue
        if "=" not in entry:
            raise ValueError(f"Invalid archive mapping: {entry}")
        source_path, archive_path = entry.split("=", 1)
        mapping[_norm(source_path)] = _norm(archive_path)
    return mapping


def parse_cli_archive_map(entries: list[str] | None) -> dict[str, str]:
    if not entries:
        return {}

    mapping: dict[str, str] = {}
    for entry in entries:
        if "=" not in entry:
            raise ValueError(f"Invalid archive mapping: {entry}")
        source_path, archive_path = entry.split("=", 1)
        mapping[_norm(source_path)] = _norm(archive_path)
    return mapping


def parse_target_map(raw_value: str | None) -> dict[str, str]:
    if not raw_value:
        return {}

    mapping: dict[str, str] = {}
    for item in raw_value.split(";"):
        entry = item.strip()
        if not entry:
            continue
        if "=" not in entry:
            raise ValueError(f"Invalid target mapping: {entry}")
        source_path, target_path = entry.split("=", 1)
        mapping[_norm(source_path)] = _norm(target_path)
    return mapping


def parse_cli_target_map(entries: list[str] | None) -> dict[str, str]:
    if not entries:
        return {}

    mapping: dict[str, str] = {}
    for entry in entries:
        if "=" not in entry:
            raise ValueError(f"Invalid target mapping: {entry}")
        source_path, target_path = entry.split("=", 1)
        mapping[_norm(source_path)] = _norm(target_path)
    return mapping


def normalize_sources(
    raw_sources: Any,
    archive_map: dict[str, str],
    target_map: dict[str, str],
) -> list[SourceDirectory]:
    normalized: list[SourceDirectory] = []
    if isinstance(raw_sources, list):
        for item in raw_sources:
            if isinstance(item, dict):
                # Accept both new keys (source/target/archive) and old keys (path/target_path/archive_path)
                path = _norm(str(item.get("source") or item.get("path", "")))
                target_path = item.get("target") or item.get("target_path")
                archive_path = item.get("archive") or item.get("archive_path")
                if not path:
                    continue
                normalized.append(
                    SourceDirectory(
                        path=path,
                        target_path=_norm(target_path) if target_path else target_map.get(path),
                        archive_path=_norm(archive_path) if archive_path else archive_map.get(path),
                    )
                )
            else:
                path = _norm(str(item))
                normalized.append(
                    SourceDirectory(
                        path=path,
                        target_path=target_map.get(path),
                        archive_path=archive_map.get(path),
                    )
                )
    elif isinstance(raw_sources, str):
        for item in raw_sources.split(","):
            path = _norm(item)
            if path:
                normalized.append(
                    SourceDirectory(
                        path=path,
                        target_path=target_map.get(path),
                        archive_path=archive_map.get(path),
                    )
                )

    if not normalized:
        normalized.append(
            SourceDirectory(
                path=DEFAULT_SOURCE_DIR,
                target_path=DEFAULT_SOURCE_DIR,
                archive_path=DEFAULT_ARCHIVE_PATH,
            )
        )

    return normalized


def make_video_policy(preset_name: str, overrides: dict[str, Any] | None = None) -> VideoPolicy:
    presets: dict[str, dict[str, Any]] = {
        "originalHEVC": {
            "preset_name": "originalHEVC",
            "scaling_mode": "original",
            "target_height": None,
            "quality_profile": "balanced",
            "hevc_quality": 25,
            "hdr_mode": "preserve",
        },
        "downscale1080p": {
            "preset_name": "downscale1080p",
            "scaling_mode": "downscale",
            "target_height": 1080,
            "quality_profile": "balanced",
            "hevc_quality": 28,
            "hdr_mode": "preserve",
        },
        "upscale4k": {
            "preset_name": "upscale4k",
            "scaling_mode": "upscale",
            "target_height": 2160,
            "quality_profile": "balanced",
            "hevc_quality": 23,
            "hdr_mode": "preserve",
        },
    }

    if preset_name not in presets:
        raise ValueError(f"Unsupported video preset: {preset_name}")

    payload = dict(presets[preset_name])
    if overrides:
        payload.update({key: value for key, value in overrides.items() if value is not None})
    return VideoPolicy(**payload)


def make_audio_policy(preset_name: str, overrides: dict[str, Any] | None = None) -> AudioPolicy:
    presets: dict[str, dict[str, Any]] = {
        "passthrough": {
            "preset_name": "passthrough",
            "mode": "passthrough",
            "preferred_codec": "copy",
            "keep_original_if_compatible": True,
        },
        "5.1": {
            "preset_name": "5.1",
            "mode": "normalize_5_1",
            "preferred_codec": "aac",
            "keep_original_if_compatible": False,
        },
        "7.1": {
            "preset_name": "7.1",
            "mode": "normalize_7_1",
            "preferred_codec": "aac",
            "keep_original_if_compatible": False,
        },
    }

    if preset_name not in presets:
        raise ValueError(f"Unsupported audio preset: {preset_name}")

    payload = dict(presets[preset_name])
    if overrides:
        payload.update({key: value for key, value in overrides.items() if value is not None})
    return AudioPolicy(**payload)


def load_config(args: argparse.Namespace) -> RuntimeConfig:
    config_path = args.config or os.environ.get("CONVERTER_CONFIG")
    if not config_path and os.path.exists(DEFAULT_SETTINGS_PATH):
        config_path = DEFAULT_SETTINGS_PATH

    file_config = load_structured_config(config_path)
    archive_map = parse_archive_map(os.environ.get("CONVERTER_ARCHIVE_MAP"))
    archive_map.update(parse_archive_map(file_config.get("archive_map")))
    archive_map.update(parse_cli_archive_map(args.archive_map))
    target_map = parse_target_map(os.environ.get("CONVERTER_TARGET_MAP"))
    target_map.update(parse_target_map(file_config.get("target_map")))
    target_map.update(parse_cli_target_map(args.target_map))

    sources = normalize_sources(
        args.source_dir
        or os.environ.get("CONVERTER_SOURCE_DIRS")
        or file_config.get("source_directories")  # managed by API (new)
        or file_config.get("sources"),             # legacy key (backwards compat)
        archive_map,
        target_map,
    )

    active_defaults = file_config.get("active_defaults", {})
    video_policies = file_config.get("video_policies", {})
    audio_policies = file_config.get("audio_policies", {})
    audio_normalization = file_config.get("audio_normalization", {})

    video_preset = (
        args.video_preset
        or os.environ.get("CONVERTER_VIDEO_PRESET")
        or active_defaults.get("video_preset")
        or file_config.get("video_policy", {}).get("preset_name")
        or "originalHEVC"
    )
    audio_preset = (
        args.audio_preset
        or os.environ.get("CONVERTER_AUDIO_PRESET")
        or active_defaults.get("audio_preset")
        or file_config.get("audio_policy", {}).get("preset_name")
        or "passthrough"
    )

    video_overrides = dict(video_policies.get(video_preset, {}))
    video_overrides.update(file_config.get("video_policy", {}))
    if args.hevc_quality is not None:
        video_overrides["hevc_quality"] = args.hevc_quality

    env_quality = os.environ.get("CONVERTER_HEVC_QUALITY")
    if env_quality is not None and args.hevc_quality is None:
        video_overrides["hevc_quality"] = int(env_quality)

    return RuntimeConfig(
        source_dirs=sources,
        db_path=args.db_path or os.environ.get("CONVERTER_DB_PATH") or file_config.get("db_path") or DEFAULT_DB_PATH,
        log_file=args.log_file or os.environ.get("CONVERTER_LOG_FILE") or file_config.get("log_file") or DEFAULT_LOG_FILE,
        ffmpeg=os.environ.get("CONVERTER_FFMPEG") or file_config.get("ffmpeg") or DEFAULT_FFMPEG,
        ffprobe=os.environ.get("CONVERTER_FFPROBE") or file_config.get("ffprobe") or DEFAULT_FFPROBE,
        vaapi_device=os.environ.get("CONVERTER_VAAPI_DEVICE") or file_config.get("vaapi_device") or DEFAULT_VAAPI_DEVICE,
        video_policy=make_video_policy(video_preset, overrides=video_overrides),
        audio_policy=make_audio_policy(
            audio_preset,
            overrides=dict(audio_policies.get(audio_preset, {})) | dict(file_config.get("audio_policy", {})),
        ),
        audio_fallback_stereo_kbps=int(audio_normalization.get("fallback_bitrate_stereo_kbps") or 128),
        audio_fallback_multichannel_kbps=int(audio_normalization.get("fallback_bitrate_multichannel_kbps") or 256),
        max_retries=int(os.environ.get("CONVERTER_MAX_RETRIES") or file_config.get("max_retries") or 3),
        watch_mode=args.watch,
        poll_interval=args.poll_interval,
        stable_window=args.stable_window,
    )


def configure_logging(log_file: str) -> None:
    os.makedirs(os.path.dirname(log_file), exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s: %(message)s",
        handlers=[logging.FileHandler(log_file), logging.StreamHandler()],
        force=True,
    )


# ---------------------------------------------------------------------------
# Preflight: OS detection, dependency checks, GPU/encoder detection
# ---------------------------------------------------------------------------

# Base encoder profiles. hwaccel_device is filled in dynamically for vaapi.
_ENCODER_PROFILES: dict[str, EncoderProfile] = {
    "vaapi": EncoderProfile(
        name="vaapi", codec="hevc_vaapi",
        hwaccel="vaapi", hwaccel_device=None,
        hwaccel_output_format="vaapi",
        use_vaapi_filters=True, quality_flag="-global_quality",
    ),
    "nvenc": EncoderProfile(
        name="nvenc", codec="hevc_nvenc",
        hwaccel="cuda", hwaccel_device=None,
        # No hwaccel_output_format: decoded frames stay in system memory so that
        # CPU filters (format=yuv420p, scale) work without CUDA filter support.
        hwaccel_output_format=None,
        use_vaapi_filters=False, quality_flag="-cq",
    ),
    "qsv": EncoderProfile(
        name="qsv", codec="hevc_qsv",
        hwaccel="qsv", hwaccel_device=None,
        hwaccel_output_format="qsv",
        use_vaapi_filters=False, quality_flag="-global_quality",
    ),
    "amf": EncoderProfile(
        name="amf", codec="hevc_amf",
        hwaccel=None, hwaccel_device=None,
        hwaccel_output_format=None,
        use_vaapi_filters=False, quality_flag="-qp",
    ),
    "videotoolbox": EncoderProfile(
        name="videotoolbox", codec="hevc_videotoolbox",
        hwaccel="videotoolbox", hwaccel_device=None,
        hwaccel_output_format="videotoolbox",
        use_vaapi_filters=False, quality_flag="-q:v",
    ),
    "cpu": EncoderProfile(
        name="cpu", codec="libx265",
        hwaccel=None, hwaccel_device=None,
        hwaccel_output_format=None,
        use_vaapi_filters=False, quality_flag="-crf",
    ),
}

# Per-OS ordered list of encoders to try (first match wins).
_OS_ENCODER_PRIORITY: dict[str, list[str]] = {
    "linux":   ["vaapi", "nvenc", "qsv", "amf", "cpu"],
    "windows": ["nvenc", "qsv", "amf", "cpu"],
    "macos":   ["videotoolbox", "cpu"],
}


def detect_os() -> str:
    """Return 'linux', 'windows', or 'macos'."""
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _try_install_ffmpeg(os_type: str) -> str | None:
    """
    Attempt to install ffmpeg using the platform package manager.
    Returns the resolved ffmpeg binary path on success, or None if all attempts fail.
    """
    _PM_COMMANDS: dict[str, list[list[str]]] = {
        "windows": [
            ["winget", "install", "--id", "Gyan.FFmpeg", "-e", "--silent"],
            ["choco", "install", "ffmpeg", "-y"],
            ["scoop", "install", "ffmpeg"],
        ],
        "macos": [
            ["brew", "install", "ffmpeg"],
        ],
        "linux": [
            ["apt-get", "install", "-y", "ffmpeg"],
            ["dnf", "install", "-y", "ffmpeg"],
            ["apk", "add", "ffmpeg"],
        ],
    }

    candidates = _PM_COMMANDS.get(os_type, [])
    for cmd in candidates:
        pm = cmd[0]
        if shutil.which(pm) is None:
            logger.debug("Package manager not found: %s", pm)
            continue
        logger.info("ffmpeg not found — attempting install via %s ...", pm)
        try:
            result = subprocess.run(
                cmd, capture_output=True, timeout=300, check=False,
                encoding="utf-8", errors="replace",
            )
        except Exception as exc:
            logger.warning("%s install failed: %s", pm, exc)
            continue
        # Treat "already installed" exit codes as success for locating purposes.
        # winget: 0x8A150103 (2316632107) = already installed.
        _ALREADY_INSTALLED = {2316632107}
        success = result.returncode == 0 or result.returncode in _ALREADY_INSTALLED
        if success:
            resolved = shutil.which("ffmpeg")
            if not resolved:
                resolved = _find_installed_ffmpeg(os_type)
            if resolved:
                _add_to_path_permanently(str(Path(resolved).parent), os_type)
                logger.info("ffmpeg located via %s: %s", pm, resolved)
                return resolved
            logger.warning("%s succeeded but ffmpeg could not be located", pm)
        else:
            logger.warning("%s exited %d: %s", pm, result.returncode,
                           (result.stderr or result.stdout).splitlines()[:3])

    return None


def _find_installed_ffmpeg(os_type: str) -> str | None:
    """Search well-known install locations for an ffmpeg binary not yet on PATH."""
    candidates: list[Path] = []

    if os_type == "windows":
        local_app = Path(os.environ.get("LOCALAPPDATA", ""))
        program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        winget_pkg_root = local_app / "Microsoft" / "WinGet" / "Packages"
        if winget_pkg_root.is_dir():
            for entry in winget_pkg_root.iterdir():
                if "ffmpeg" in entry.name.lower() or "Gyan" in entry.name:
                    for exe in entry.rglob("ffmpeg.exe"):
                        candidates.append(exe)
        candidates += [
            Path(r"C:\ProgramData\chocolatey\bin\ffmpeg.exe"),
            Path(r"C:\tools\ffmpeg\bin\ffmpeg.exe"),
            program_files / "ffmpeg" / "bin" / "ffmpeg.exe",
        ]
    elif os_type == "macos":
        candidates = [
            Path("/usr/local/bin/ffmpeg"),
            Path("/opt/homebrew/bin/ffmpeg"),
        ]
    else:
        candidates = [
            Path("/usr/bin/ffmpeg"),
            Path("/usr/local/bin/ffmpeg"),
        ]

    for path in candidates:
        if path.is_file() and os.access(str(path), os.X_OK):
            return str(path)
    return None


def _add_to_path_permanently(bin_dir: str, os_type: str) -> None:
    """
    Add bin_dir to PATH permanently and inject into the current process immediately.
    Windows: writes to HKCU\\Environment via winreg.
    Linux/macOS: appends an export line to ~/.profile and ~/.bashrc.
    """
    sep = os.pathsep
    current = os.environ.get("PATH", "")
    if bin_dir not in current.split(sep):
        os.environ["PATH"] = bin_dir + sep + current
        logger.info("Injected into current-process PATH: %s", bin_dir)

    if os_type == "windows":
        try:
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Environment",
                0,
                winreg.KEY_READ | winreg.KEY_SET_VALUE,
            )
            try:
                existing, _ = winreg.QueryValueEx(key, "PATH")
            except FileNotFoundError:
                existing = ""
            if bin_dir not in existing.split(sep):
                new_value = (existing + sep + bin_dir).lstrip(sep)
                winreg.SetValueEx(key, "PATH", 0, winreg.REG_EXPAND_SZ, new_value)
                logger.info("Added to HKCU\\Environment PATH permanently: %s", bin_dir)
            winreg.CloseKey(key)
            # Broadcast so Explorer / new terminals pick up the change without a reboot
            try:
                import ctypes
                ctypes.windll.user32.SendMessageTimeoutW(  # type: ignore[attr-defined]
                    0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, None
                )
            except Exception:
                pass
        except Exception as exc:
            logger.warning("Could not update Windows registry PATH: %s", exc)
    else:
        profiles = [Path.home() / ".profile", Path.home() / ".bashrc"]
        export_line = f'\nexport PATH="{bin_dir}:$PATH"\n'
        for profile in profiles:
            try:
                text = profile.read_text(encoding="utf-8") if profile.exists() else ""
                if bin_dir in text:
                    logger.debug("PATH entry already present in %s", profile)
                    continue
                with profile.open("a", encoding="utf-8") as fh:
                    fh.write(export_line)
                logger.info("Appended PATH export to %s", profile)
            except Exception as exc:
                logger.warning("Could not write to %s: %s", profile, exc)


def check_dependencies(ffmpeg: str, ffprobe: str) -> tuple[str, str]:
    """
    Verify ffmpeg and ffprobe are present and executable.
    If ffmpeg is not found, attempts auto-install via the platform package manager.
    Returns (resolved_ffmpeg, resolved_ffprobe). Raises RuntimeError on failure.
    """
    os_type = detect_os()

    # Resolve ffmpeg — its location also tells us where ffprobe lives.
    ffmpeg_path = shutil.which(ffmpeg)
    if ffmpeg_path is None:
        # Not on PATH — check well-known install locations (e.g. winget package dir)
        ffmpeg_path = _find_installed_ffmpeg(os_type)
        if ffmpeg_path is not None:
            _add_to_path_permanently(str(Path(ffmpeg_path).parent), os_type)
    if ffmpeg_path is None:
        # Still nothing — attempt a fresh install
        ffmpeg_path = _try_install_ffmpeg(os_type)
    if ffmpeg_path is None:
        raise RuntimeError(
            f"ffmpeg binary not found: {ffmpeg!r} — install ffmpeg or set "
            "CONVERTER_FFMPEG to the correct path"
        )

    # Resolve ffprobe — prefer PATH, then the same directory as ffmpeg.
    ffprobe_path = shutil.which(ffprobe)
    if ffprobe_path is None:
        ffprobe_name = os.path.basename(ffprobe) or "ffprobe"
        sibling = Path(ffmpeg_path).parent / ffprobe_name
        if sibling.is_file() and os.access(str(sibling), os.X_OK):
            ffprobe_path = str(sibling)
    if ffprobe_path is None:
        raise RuntimeError(
            f"ffprobe binary not found: {ffprobe!r} — install ffmpeg or set "
            "CONVERTER_FFPROBE to the correct path"
        )

    for name, path in (("ffmpeg", ffmpeg_path), ("ffprobe", ffprobe_path)):
        try:
            result = subprocess.run(
                [path, "-version"],
                capture_output=True, timeout=10, check=False,
                encoding="utf-8", errors="replace",
            )
        except Exception as exc:
            raise RuntimeError(f"{name} failed to execute ({path!r}): {exc}") from exc
        if result.returncode != 0:
            raise RuntimeError(
                f"{name} exited with code {result.returncode}: "
                f"{result.stderr.splitlines()[:3]}"
            )
        version_line = (result.stdout or result.stderr).splitlines()[0]
        logger.info("Dependency OK: %s — %s", name, version_line)

    return ffmpeg_path, ffprobe_path


def get_available_encoders(ffmpeg: str) -> set[str]:
    """Return the set of video encoder codec names reported by ffmpeg -encoders."""
    try:
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"],
            capture_output=True, timeout=15, check=False,
            encoding="utf-8", errors="replace",
        )
        # Each codec line looks like: " V..... hevc_vaapi           H.265/HEVC (VAAPI)"
        encoder_re = re.compile(r"^\s+V\S{5}\s+(\S+)")
        return {m.group(1) for line in result.stdout.splitlines() if (m := encoder_re.match(line))}
    except Exception as exc:
        logger.warning("Could not query available encoders: %s", exc)
        return set()


def detect_gpu_encoder(os_type: str, vaapi_device: str, available_encoders: set[str]) -> EncoderProfile:
    """
    Probe for the best available HEVC encoder for the current OS and hardware.
    Returns the first working EncoderProfile from the OS priority list, falling
    back to libx265 (CPU). Raises RuntimeError if no usable encoder is found.
    """
    priority = _OS_ENCODER_PRIORITY.get(os_type, _OS_ENCODER_PRIORITY["linux"])

    for encoder_name in priority:
        profile = _ENCODER_PROFILES[encoder_name]

        if encoder_name == "vaapi":
            # VAAPI requires the DRM render device to be present on disk.
            if not os.path.exists(vaapi_device):
                logger.debug("vaapi: device not found: %s", vaapi_device)
                continue
            if profile.codec not in available_encoders:
                logger.debug("vaapi: codec %s not in ffmpeg build", profile.codec)
                continue
            # Bind the actual device path into the profile.
            return dataclass_replace(profile, hwaccel_device=vaapi_device)

        if encoder_name == "cpu":
            if profile.codec not in available_encoders:
                raise RuntimeError(
                    f"No usable HEVC encoder found. Tried: {priority}. "
                    f"Install ffmpeg with libx265 support or a supported GPU encoder."
                )
            return profile

        # All other GPU encoders: just check the codec is compiled in.
        if profile.codec in available_encoders:
            return profile

        logger.debug("%s: codec %s not in ffmpeg build", encoder_name, profile.codec)

    raise RuntimeError(
        f"No usable HEVC encoder found. Tried: {priority}. "
        f"Install ffmpeg with libx265 support or a supported GPU encoder."
    )


def run_preflight(config: RuntimeConfig) -> tuple[EncoderProfile, RuntimeConfig]:
    """
    Run all startup checks: dependency validation, encoder detection.
    Returns (EncoderProfile, updated RuntimeConfig) — the config may differ from
    the input if auto-install resolved ffmpeg/ffprobe to new paths.
    Raises RuntimeError on any unrecoverable failure.
    """
    os_type = detect_os()
    logger.info("OS: %s", os_type)

    resolved_ffmpeg, resolved_ffprobe = check_dependencies(config.ffmpeg, config.ffprobe)

    # Propagate resolved paths back into config (no-op if paths didn't change)
    if resolved_ffmpeg != config.ffmpeg or resolved_ffprobe != config.ffprobe:
        config = dataclass_replace(config, ffmpeg=resolved_ffmpeg, ffprobe=resolved_ffprobe)

    available = get_available_encoders(resolved_ffmpeg)
    logger.debug("Available video encoders: %s", sorted(available))

    profile = detect_gpu_encoder(os_type, config.vaapi_device, available)

    if profile.name == "cpu":
        logger.info("GPU encoder not available — falling back to libx265 (CPU)")
    elif profile.hwaccel_device:
        logger.info(
            "GPU encoder selected: %s (%s) @ %s",
            profile.name, profile.codec, profile.hwaccel_device,
        )
    else:
        logger.info("GPU encoder selected: %s (%s)", profile.name, profile.codec)

    return profile, config


class ConversionDatabase:
    """SQLite database for tracking conversions."""

    def __init__(self, db_path: str, max_retries: int):
        self.db_path = db_path
        self.max_retries = max_retries
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self.init_db()

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, detect_types=sqlite3.PARSE_DECLTYPES)

    def init_db(self) -> None:
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_path TEXT UNIQUE NOT NULL,
                    source_hash TEXT NOT NULL,
                    dest_path TEXT NOT NULL DEFAULT '',
                    status TEXT DEFAULT 'pending',
                    retry_count INTEGER DEFAULT 0,
                    max_retries INTEGER DEFAULT 3,
                    start_time TIMESTAMP,
                    end_time TIMESTAMP,
                    file_size_original INTEGER,
                    file_size_converted INTEGER,
                    duration_seconds REAL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            self._ensure_columns(
                conn,
                {
                    "conversion_percent": "REAL DEFAULT 0",
                    "eta_seconds": "INTEGER",
                    "fps": "REAL",
                    "current_bitrate": "TEXT DEFAULT ''",
                    "status_detail": "TEXT DEFAULT ''",
                    "selected_video_policy": "TEXT DEFAULT ''",
                    "selected_audio_policy": "TEXT DEFAULT ''",
                    "last_progress_update": "TIMESTAMP",
                    "encoder_name": "TEXT DEFAULT ''",
                },
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_conversions_status ON conversions(status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_conversions_updated_at ON conversions(updated_at)")
            conn.commit()

    def _ensure_columns(self, conn: sqlite3.Connection, column_definitions: dict[str, str]) -> None:
        existing_columns = {row[1] for row in conn.execute("PRAGMA table_info(conversions)").fetchall()}
        for column_name, column_type in column_definitions.items():
            if not _SAFE_IDENTIFIER_RE.match(column_name):
                raise ValueError(f"Invalid column name: {column_name}")
            if column_name not in existing_columns:
                conn.execute(f"ALTER TABLE conversions ADD COLUMN {column_name} {column_type}")

    def get_file_hash(self, filepath: str, chunk_size: int = 65536) -> str:
        sha256_hash = hashlib.sha256()
        bytes_read = 0
        max_bytes = 10 * 1024 * 1024
        with open(filepath, "rb") as file_handle:
            for byte_block in iter(lambda: file_handle.read(chunk_size), b""):
                sha256_hash.update(byte_block)
                bytes_read += len(byte_block)
                if bytes_read >= max_bytes:
                    break
        return sha256_hash.hexdigest()

    def file_exists_and_valid(self, source_path: str, source_hash: str) -> bool:
        with self.connect() as conn:
            cursor = conn.execute(
                "SELECT dest_path, status FROM conversions WHERE source_path = ? AND source_hash = ?",
                (source_path, source_hash),
            )
            result = cursor.fetchone()
            if result:
                dest_path, status = result
                if status == STATUS_COMPLETED and dest_path and os.path.exists(dest_path):
                    return True
                if status == STATUS_COMPLETED and dest_path and not os.path.exists(dest_path):
                    logger.warning("Converted file missing, requeuing: %s", source_path)
                    conn.execute(
                        "UPDATE conversions SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE source_path = ?",
                        (STATUS_PENDING, source_path),
                    )
                    conn.commit()
                elif status in {STATUS_SKIPPED_ALREADY_HEVC, STATUS_SKIPPED_UNSUPPORTED_AUDIO}:
                    return True
                elif status == STATUS_FAILED:
                    # Permanently failed (exhausted retries) — skip until file changes or --force-requeue is used
                    return True

            # Secondary: hash-only match — same physical file stored under a different path
            # (e.g. Linux mount path rows vs Windows UNC paths after a path migration).
            result2 = conn.execute(
                "SELECT source_path, dest_path, status FROM conversions WHERE source_hash = ?",
                (source_hash,),
            ).fetchone()
            if result2:
                _old_path, _dest_path, _status = result2
                if _status in {
                    STATUS_COMPLETED,
                    STATUS_SKIPPED_ALREADY_HEVC,
                    STATUS_SKIPPED_UNSUPPORTED_AUDIO,
                    STATUS_FAILED,
                }:
                    # Only rewrite the path if the new path isn't already a separate row —
                    # otherwise the UPDATE would hit the UNIQUE constraint on source_path.
                    path_already_exists = conn.execute(
                        "SELECT 1 FROM conversions WHERE source_path = ?",
                        (source_path,),
                    ).fetchone()
                    if not path_already_exists:
                        logger.debug(
                            "Hash match on different path — updating path from %r to %r",
                            _old_path,
                            source_path,
                        )
                        conn.execute(
                            "UPDATE conversions SET source_path = ?, updated_at = CURRENT_TIMESTAMP "
                            "WHERE source_hash = ?",
                            (source_path, source_hash),
                        )
                        conn.commit()
                    return True
        return False

    def is_in_progress(self, source_path: str) -> bool:
        with self.connect() as conn:
            cursor = conn.execute(
                "SELECT id FROM conversions WHERE source_path = ? AND status = ?",
                (source_path, STATUS_IN_PROGRESS),
            )
            return cursor.fetchone() is not None

    def cleanup_incomplete_conversions(self) -> None:
        logger.info("Checking for incomplete conversions...")
        cleaned_count = 0
        with self.connect() as conn:
            cursor = conn.execute(
                "SELECT source_path, dest_path FROM conversions WHERE status IN (?, ?)",
                (STATUS_IN_PROGRESS, STATUS_RETRY_WAIT),
            )
            incomplete = cursor.fetchall()

        for source_path, dest_path in incomplete:
            if dest_path and os.path.exists(dest_path):
                try:
                    os.remove(dest_path)
                    logger.info("Removed incomplete file: %s", dest_path)
                except OSError as exc:
                    logger.error("Failed to clean %s: %s", dest_path, exc)

            logger.info("Requeuing incomplete entry: %s", source_path)
            with self.connect() as conn:
                conn.execute(
                    """
                    UPDATE conversions
                    SET status = ?, retry_count = 0, conversion_percent = 0, eta_seconds = NULL,
                        fps = NULL, current_bitrate = '', status_detail = '', updated_at = CURRENT_TIMESTAMP
                    WHERE source_path = ?
                    """,
                    (STATUS_PENDING, source_path),
                )
                conn.commit()
            cleaned_count += 1

        if cleaned_count > 0:
            logger.info("Cleanup complete: %s files requeued", cleaned_count)

    def add_conversion(
        self,
        source_path: str,
        source_hash: str,
        dest_path: str,
        duration_seconds: float | None,
        video_policy: VideoPolicy,
        audio_policy: AudioPolicy,
        encoder_name: str = "",
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO conversions (
                    source_path, source_hash, dest_path, status, start_time, retry_count,
                    max_retries, duration_seconds, conversion_percent, eta_seconds, fps,
                    current_bitrate, status_detail, selected_video_policy, selected_audio_policy,
                    encoder_name, updated_at
                ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, 0, NULL, NULL, '', '', ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(source_path) DO UPDATE SET
                    source_hash = excluded.source_hash,
                    dest_path = excluded.dest_path,
                    status = excluded.status,
                    start_time = excluded.start_time,
                    retry_count = 0,
                    max_retries = excluded.max_retries,
                    duration_seconds = excluded.duration_seconds,
                    conversion_percent = 0,
                    eta_seconds = NULL,
                    fps = NULL,
                    current_bitrate = '',
                    status_detail = '',
                    selected_video_policy = excluded.selected_video_policy,
                    selected_audio_policy = excluded.selected_audio_policy,
                    encoder_name = excluded.encoder_name,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    source_path,
                    source_hash,
                    dest_path,
                    STATUS_IN_PROGRESS,
                    datetime.now(timezone.utc),
                    self.max_retries,
                    duration_seconds,
                    video_policy.preset_name,
                    audio_policy.preset_name,
                    encoder_name,
                ),
            )
            conn.commit()

    def update_progress(
        self,
        source_path: str,
        percent: float,
        eta_seconds: int | None,
        fps: float | None,
        current_bitrate: str,
        status_detail: str,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE conversions
                SET conversion_percent = ?, eta_seconds = ?, fps = ?, current_bitrate = ?,
                    status_detail = ?, last_progress_update = ?, updated_at = CURRENT_TIMESTAMP
                WHERE source_path = ?
                """,
                (
                    round(percent, 2),
                    eta_seconds,
                    fps,
                    current_bitrate,
                    status_detail,
                    datetime.now(timezone.utc),
                    source_path,
                ),
            )
            conn.commit()

    def mark_completed(self, source_path: str, final_path: str, original_size: int, converted_size: int) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE conversions
                SET status = ?, end_time = ?, file_size_original = ?, file_size_converted = ?,
                    dest_path = ?, conversion_percent = 100, eta_seconds = 0, status_detail = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE source_path = ?
                """,
                (
                    STATUS_COMPLETED,
                    datetime.now(timezone.utc),
                    original_size,
                    converted_size,
                    final_path,
                    "Completed",
                    source_path,
                ),
            )
            conn.commit()

    def mark_skipped(self, source_path: str, source_hash: str, status: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO conversions (source_path, source_hash, dest_path, status, end_time, updated_at)
                VALUES (?, ?, '', ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(source_path) DO UPDATE SET
                    source_hash = excluded.source_hash,
                    status = excluded.status,
                    end_time = excluded.end_time,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (source_path, source_hash or "unknown", status, datetime.now(timezone.utc)),
            )
            conn.commit()
        logger.info("Skipped %s: %s", source_path, status)

    def mark_failed(self, source_path: str, error_msg: str, source_hash: str = "unknown") -> None:
        with self.connect() as conn:
            cursor = conn.execute(
                "SELECT retry_count, max_retries FROM conversions WHERE source_path = ?",
                (source_path,),
            )
            result = cursor.fetchone()
            if result:
                retry_count, max_retries = result
                retry_count += 1
                if retry_count < max_retries:
                    status = STATUS_RETRY_WAIT
                    logger.warning("Requeuing %s (attempt %s/%s)", source_path, retry_count, max_retries)
                else:
                    status = STATUS_FAILED
                    logger.error("Max retries exceeded for %s", source_path)

                conn.execute(
                    """
                    UPDATE conversions
                    SET status = ?, end_time = ?, retry_count = ?, status_detail = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE source_path = ?
                    """,
                    (status, datetime.now(timezone.utc), retry_count, error_msg[:500], source_path),
                )
            else:
                # First failure for this path — store real hash so retry counter works correctly
                initial_status = STATUS_RETRY_WAIT if 1 < self.max_retries else STATUS_FAILED
                conn.execute(
                    """
                    INSERT INTO conversions (
                        source_path, source_hash, dest_path, status, end_time, retry_count,
                        max_retries, status_detail, updated_at
                    ) VALUES (?, ?, '', ?, ?, 1, ?, ?, CURRENT_TIMESTAMP)
                    """,
                    (source_path, source_hash, initial_status, datetime.now(timezone.utc), self.max_retries, error_msg[:500]),
                )
            conn.commit()
        logger.error("Conversion failed for %s: %s", source_path, error_msg)


def get_video_info(source_path: str, config: RuntimeConfig) -> tuple[dict[str, Any] | None, str]:
    """Run ffprobe on source_path. Returns (info_dict, error_msg). error_msg is empty on success."""
    try:
        cmd = [
            config.ffprobe,
            "-v", "quiet",
            "-print_format", "json",
            "-show_streams",
            "-show_format",
            source_path,
        ]
        result = subprocess.run(
            cmd, capture_output=True, timeout=60, check=False,
            encoding="utf-8", errors="replace",
        )
        if result.returncode == 0:
            return json.loads(result.stdout), ""
        stderr_lines = result.stderr.strip().splitlines()
        stderr_summary = " | ".join(stderr_lines[-5:]) if stderr_lines else "no stderr output"
        error_msg = f"ffprobe exit {result.returncode}: {stderr_summary}"
        logger.error("ffprobe failed for %s: %s", source_path, stderr_summary)
        return None, error_msg
    except subprocess.TimeoutExpired:
        error_msg = "ffprobe timed out (>60s)"
        logger.error("%s for %s", error_msg, source_path)
        return None, error_msg
    except Exception as exc:
        error_msg = f"probe exception: {exc}"
        logger.warning("Failed to probe %s: %s", source_path, exc)
        return None, error_msg


def get_duration_seconds(info: dict[str, Any] | None) -> float | None:
    if not info:
        return None
    duration_value = info.get("format", {}).get("duration")
    if not duration_value:
        return None
    try:
        return float(duration_value)
    except (TypeError, ValueError):
        return None


def is_already_hevc(info: dict[str, Any]) -> bool:
    for stream in info.get("streams", []):
        if stream.get("codec_type") == "video":
            codec = stream.get("codec_name", "").lower()
            if codec in {"hevc", "h265"}:
                return True
    return False


def get_audio_streams(info: dict[str, Any]) -> list[dict[str, Any]]:
    return [stream for stream in info.get("streams", []) if stream.get("codec_type") == "audio"]


def get_compatible_subtitle_streams(info: dict[str, Any], source_path: str) -> list[tuple[int, str]]:
    """Return (stream_index, target_codec) for each subtitle track MKV can contain.

    - Codecs in MKV_SUBTITLE_CODECS are copied directly.
    - Codecs in MKV_CONVERT_SUBTITLE_CODECS (e.g. mov_text/tx3g) are transcoded
      to subrip — mov_text cannot be muxed into MKV with -c:s copy (codec_id 94213).
    - Everything else is dropped with a log warning.
    """
    result: list[tuple[int, str]] = []
    dropped: list[str] = []
    for stream in info.get("streams", []):
        if stream.get("codec_type") != "subtitle":
            continue
        codec = stream.get("codec_name", "").lower()
        idx = stream["index"]
        if codec in MKV_SUBTITLE_CODECS:
            result.append((idx, "copy"))
        elif codec in MKV_CONVERT_SUBTITLE_CODECS:
            logger.info("Converting subtitle stream %d (%s → subrip) in %s", idx, codec, Path(source_path).name)
            result.append((idx, "subrip"))
        else:
            dropped.append(f"stream {idx} ({codec or 'unknown'})")
    if dropped:
        logger.info("Dropping %d unsupported subtitle stream(s) from %s: %s",
                    len(dropped), Path(source_path).name, ", ".join(dropped))
    return result


def audio_is_supported(info: dict[str, Any], source_path: str, audio_policy: AudioPolicy) -> bool:
    audio_streams = get_audio_streams(info)
    if not audio_streams:
        logger.warning("No audio tracks detected in %s", source_path)
        return True
    if audio_policy.mode != "passthrough":
        return True

    codecs = [stream.get("codec_name", "unknown").lower() for stream in audio_streams]
    supported = [codec for codec in codecs if codec in PASSTHROUGH_AUDIO_CODECS]
    if not supported:
        logger.warning("Unsupported audio codecs in %s: %s", source_path, codecs)
        return False

    logger.info("Supported audio found in %s: %s", source_path, supported)
    return True


def is_hdr(info: dict[str, Any], video_policy: VideoPolicy) -> bool:
    if video_policy.hdr_mode == "disable":
        return False
    for stream in info.get("streams", []):
        if stream.get("codec_type") != "video":
            continue
        color_transfer = stream.get("color_transfer", "").lower()
        pixel_format = stream.get("pix_fmt", "").lower()
        if color_transfer in {"smpte2084", "arib-std-b67"}:
            return True
        if "10le" in pixel_format or "10be" in pixel_format:
            return True
    return False


def get_converted_filename(source_path: str) -> str:
    return f"{Path(source_path).stem}_HEVC.mkv"


def get_video_filter(video_policy: VideoPolicy, hdr: bool, encoder_profile: EncoderProfile,
                     vaapi_hwdec: bool = True) -> str:
    if encoder_profile.use_vaapi_filters:
        pixel_format = "p010" if hdr else "nv12"
        if vaapi_hwdec:
            # Frames already arrive as VAAPI surfaces from -hwaccel_output_format vaapi.
            # Do NOT prepend format=vaapi — it causes ffmpeg to insert auto_scale_0 during
            # filter renegotiation, which then fails with "Function not implemented".
            # scale_vaapi accepts VAAPI-format input directly.
            if video_policy.scaling_mode == "original":
                return f"scale_vaapi=format={pixel_format}"
            return f"scale_vaapi=w=-2:h={video_policy.target_height}:format={pixel_format}"
        else:
            # Software-decoded frames: convert to the target pixel format on the CPU
            # first, then hwupload. Using hwupload,scale_vaapi causes VAAPI surface
            # pool exhaustion (ENOMEM) at end-of-stream flush. Doing the format
            # conversion on CPU (scale + format) before upload uses only one VAAPI
            # surface per frame and is handled cleanly by hevc_vaapi directly.
            cpu_fmt = "p010le" if hdr else "nv12"
            if video_policy.scaling_mode == "original":
                return f"format={cpu_fmt},hwupload"
            return f"scale=-2:{video_policy.target_height},format={cpu_fmt},hwupload"
    else:
        # CPU or non-VAAPI GPU path
        cpu_fmt = "yuv420p10le" if hdr else "yuv420p"
        if video_policy.scaling_mode == "original":
            return f"format={cpu_fmt}"
        return f"scale=-2:{video_policy.target_height},format={cpu_fmt}"


def get_target_audio_channels(stream: dict[str, Any], audio_policy: AudioPolicy) -> int:
    if audio_policy.mode == "normalize_5_1":
        return 6
    if audio_policy.mode == "normalize_7_1":
        return 8
    try:
        return int(stream.get("channels") or 2)
    except (TypeError, ValueError):
        return 2


def get_audio_bitrate_kbps(stream: dict[str, Any], audio_policy: AudioPolicy, config: RuntimeConfig) -> int:
    bit_rate = stream.get("bit_rate")
    if bit_rate:
        try:
            return max(1, int(int(bit_rate) / 1000))
        except (TypeError, ValueError):
            pass

    target_channels = get_target_audio_channels(stream, audio_policy)
    if target_channels <= 2:
        return config.audio_fallback_stereo_kbps
    return config.audio_fallback_multichannel_kbps


def build_ffmpeg_command(source_path: str, temp_path: str, info: dict[str, Any], config: RuntimeConfig) -> list[str]:
    encoder = config.encoder_profile
    if encoder is None:
        raise RuntimeError("encoder_profile is not set — run_preflight() must be called before conversion")

    hdr = is_hdr(info, config.video_policy)

    # Codecs that can be hardware-decoded by VAAPI on this setup.
    # AV1 VAAPI decode is not available in this ffmpeg build; others decode fine.
    # H.264 VAAPI decode is excluded: the VAAPI H.264 decoder can reinitialize its
    # output surface pool mid-stream (triggered by SEI overread or IDR parameter changes
    # in remux files), which causes auto_scale_0 insertion and exit 218. Software decode
    # + hwupload is safer and fast enough for 1080p H.264.
    VAAPI_DECODABLE = {"hevc", "vp8", "vp9", "mpeg2video", "vc1"}
    src_codec = next(
        (s.get("codec_name", "") for s in info.get("streams", []) if s.get("codec_type") == "video"),
        ""
    )
    vaapi_hwdec = encoder.name != "vaapi" or src_codec in VAAPI_DECODABLE

    filter_chain = get_video_filter(config.video_policy, hdr, encoder, vaapi_hwdec=vaapi_hwdec)

    cmd = [config.ffmpeg, "-y", "-progress", "pipe:1", "-nostats"]

    # Hardware acceleration flags (omitted for CPU)
    if encoder.hwaccel:
        if encoder.name == "vaapi":
            if vaapi_hwdec:
                # VAAPI hwdec path: the hwaccel context implicitly provides the device to
                # scale_vaapi. Do NOT also add -init_hw_device/-filter_hw_device — two
                # concurrent VAAPI contexts cause ffmpeg to insert auto_scale_0 during filter
                # renegotiation, which then fails with exit 218 "Function not implemented".
                cmd += ["-hwaccel", encoder.hwaccel]
                if encoder.hwaccel_device:
                    cmd += ["-hwaccel_device", encoder.hwaccel_device]
                if encoder.hwaccel_output_format:
                    cmd += ["-hwaccel_output_format", encoder.hwaccel_output_format]
            else:
                # Software decode + hwupload: no hwaccel context; need an explicit named
                # device so hwupload knows which VAAPI device to target.
                logger.info("Source codec %r not VAAPI-decodable; using software decode + hwupload", src_codec)
                if encoder.hwaccel_device:
                    cmd += ["-init_hw_device", f"vaapi=vaapi:{encoder.hwaccel_device}",
                            "-filter_hw_device", "vaapi"]
        else:
            # NVENC / QSV / AMF / VideoToolbox
            cmd += ["-hwaccel", encoder.hwaccel]
            if encoder.hwaccel_device:
                cmd += ["-hwaccel_device", encoder.hwaccel_device]
            if encoder.hwaccel_output_format:
                cmd += ["-hwaccel_output_format", encoder.hwaccel_output_format]

    cmd += ["-i", source_path, "-vf", filter_chain, "-c:v", encoder.codec]

    # Rate-control: VAAPI uses -rc_mode CQP before the quality flag; others use the flag directly.
    if encoder.name == "vaapi":
        cmd += ["-rc_mode", "CQP"]
    if encoder.name == "nvenc":
        cmd += ["-preset", "p4"]
    if encoder.name == "cpu":
        cmd += ["-preset", "medium"]

    cmd += [encoder.quality_flag, str(config.video_policy.hevc_quality)]

    if hdr:
        logger.info("HDR content detected; using 10-bit pipeline")
        for stream in info.get("streams", []):
            if stream.get("codec_type") != "video":
                continue
            if stream.get("color_primaries"):
                cmd += ["-color_primaries", stream["color_primaries"]]
            if stream.get("color_transfer"):
                cmd += ["-color_trc", stream["color_transfer"]]
            if stream.get("color_space"):
                cmd += ["-colorspace", stream["color_space"]]
            break
        cmd += ["-profile:v", "main10"]

    audio_streams = get_audio_streams(info)
    if config.audio_policy.mode == "passthrough":
        cmd += ["-c:a", "copy"]
    else:
        cmd += ["-c:a", "aac"]
        for output_index, stream in enumerate(audio_streams):
            bitrate_kbps = get_audio_bitrate_kbps(stream, config.audio_policy, config)
            target_channels = get_target_audio_channels(stream, config.audio_policy)
            cmd += [f"-b:a:{output_index}", f"{bitrate_kbps}k"]
            cmd += [f"-ac:a:{output_index}", str(target_channels)]

    # Output option: prevent muxer queue overflow on files with large inter-stream buffering gaps
    cmd += ["-max_muxing_queue_size", "9999"]
    # Use uppercase 0:V (excludes attached pictures/cover art) to avoid piping
    # MJPEG/PNG cover art through the VAAPI filter chain, which fails for non-YUV formats.
    # Map only MKV-compatible subtitle streams by index — using 0:s? maps all subtitle
    # streams including unsupported codecs (e.g. mov_text/codec_id 94213) which causes
    # 'Subtitle codec not supported / Could not write header' and FFmpeg exit -11.
    # mov_text streams are transcoded to subrip; others are copied or dropped.
    sub_streams = get_compatible_subtitle_streams(info, source_path)
    cmd += ["-map", "0:V", "-map", "0:a?"]
    for out_idx, (stream_idx, target_codec) in enumerate(sub_streams):
        cmd += ["-map", f"0:{stream_idx}", f"-c:s:{out_idx}", target_codec]
    cmd += ["-f", "matroska", temp_path]
    return cmd


def parse_speed(speed_value: str | None) -> float | None:
    if not speed_value or speed_value == "N/A":
        return None
    try:
        return float(speed_value.rstrip("x"))
    except ValueError:
        return None


def get_eta_seconds(duration_seconds: float | None, out_time_seconds: float, speed: float | None) -> int | None:
    if not duration_seconds or speed in {None, 0}:
        return None
    remaining_seconds = max(duration_seconds - out_time_seconds, 0)
    return int(remaining_seconds / speed) if speed else None


def format_eta(eta_seconds: int | None) -> str:
    if eta_seconds is None:
        return "ETA unavailable"
    minutes, seconds = divmod(max(eta_seconds, 0), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"ETA {hours:d}:{minutes:02d}:{seconds:02d}"
    return f"ETA {minutes:02d}:{seconds:02d}"


def get_source_directory(config: RuntimeConfig, source_path: str) -> SourceDirectory:
    source_path_obj = Path(source_path).resolve()
    matching_sources: list[SourceDirectory] = []
    for source_dir in config.source_dirs:
        try:
            source_path_obj.relative_to(Path(source_dir.path).resolve())
            matching_sources.append(source_dir)
        except ValueError:
            continue

    if not matching_sources:
        raise ValueError(f"No configured source directory matches {source_path}")
    return max(matching_sources, key=lambda item: len(item.path))


def move_completed_files(source_path: str, temp_path: str, source_dir: SourceDirectory) -> tuple[str, int, int]:
    original_size = os.path.getsize(source_path) if os.path.exists(source_path) else 0
    converted_size = os.path.getsize(temp_path) if os.path.exists(temp_path) else 0
    converted_name = get_converted_filename(source_path)
    relative_parent = os.path.relpath(os.path.dirname(source_path), source_dir.path)
    if relative_parent == ".":
        relative_parent = ""

    final_base = source_dir.target_path or source_dir.path
    final_dir = os.path.join(final_base, relative_parent)
    os.makedirs(final_dir, exist_ok=True)
    final_path = os.path.join(final_dir, converted_name)

    if source_dir.archive_path:
        archive_dir = os.path.join(source_dir.archive_path, relative_parent)
        os.makedirs(archive_dir, exist_ok=True)
        archive_path = os.path.join(archive_dir, os.path.basename(source_path))
        shutil.move(source_path, archive_path)
        logger.info("Moved original to archive: %s", archive_path)
    elif os.path.abspath(final_base) == os.path.abspath(source_dir.path):
        os.remove(source_path)
        logger.info("Removed original after validation: %s", source_path)
    else:
        logger.info("Retained original file in source path: %s", source_path)

    shutil.move(temp_path, final_path)
    logger.info("Moved converted file to: %s", final_path)
    return final_path, original_size, converted_size


def convert_video(
    db: ConversionDatabase,
    source_path: str,
    temp_path: str,
    info: dict[str, Any],
    config: RuntimeConfig,
) -> bool:
    logger.info("Starting conversion: %s", source_path)
    start_time = datetime.now(timezone.utc)
    duration_seconds = get_duration_seconds(info)

    try:
        cmd = build_ffmpeg_command(source_path, temp_path, info, config)
        encoder_label = config.encoder_profile.name if config.encoder_profile else "unknown"
        logger.info("Running ffmpeg encode [%s] -> %s", encoder_label, Path(temp_path).name)

        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8", errors="replace",
            bufsize=1,
        )

        progress_payload: dict[str, str] = {}
        if process.stdout is None:
            raise RuntimeError("ffmpeg process has no stdout pipe")

        # Read stdout in a daemon thread so a broken pipe or container-restart
        # SIGTERM can never leave this loop blocked forever.
        def _read_stdout() -> None:
            for raw_line in process.stdout:  # type: ignore[union-attr]
                line = raw_line.strip()
                if not line or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                progress_payload[key] = value
                if key != "progress":
                    continue

                try:
                    _raw_us = (
                        progress_payload.get("out_time_us")
                        or progress_payload.get("out_time_ms")
                        or "0"
                    )
                    out_time_seconds = int(_raw_us) / 1_000_000
                except (ValueError, TypeError):
                    out_time_seconds = 0.0
                _pct = 0.0
                if duration_seconds:
                    _pct = min((out_time_seconds / duration_seconds) * 100, 99.9)
                fps_value = progress_payload.get("fps")
                fps = float(fps_value) if fps_value and fps_value != "N/A" else None
                speed = parse_speed(progress_payload.get("speed"))
                eta_seconds = get_eta_seconds(duration_seconds, out_time_seconds, speed)
                current_bitrate = progress_payload.get("bitrate", "")
                status_detail = f"{_pct:.1f}% @ {progress_payload.get('speed', 'N/A')} - {format_eta(eta_seconds)}"
                db.update_progress(source_path, _pct, eta_seconds, fps, current_bitrate, status_detail)

        # Drain stderr concurrently — ffmpeg fills the stderr pipe buffer on long
        # encodes, which blocks it from writing to stdout (progress), causing a deadlock
        # if we wait for stdout EOF before reading stderr.
        stderr_chunks: list[str] = []
        def _drain_stderr() -> None:
            if process.stderr:
                stderr_chunks.append(process.stderr.read())
        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        stdout_thread = threading.Thread(target=_read_stdout, daemon=True)
        stdout_thread.start()
        stdout_thread.join()  # wait for EOF (process finished or pipe closed)
        stderr_thread.join(timeout=30)
        stderr_output = stderr_chunks[0] if stderr_chunks else ""
        return_code = process.wait()
        elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()

        if return_code == 0 and os.path.exists(temp_path):
            temp_size = os.path.getsize(temp_path)
            if temp_size < 1048576:
                cleanup_temp(temp_path)
                db.mark_failed(source_path, f"Output file too small ({temp_size} bytes)")
                return False

            source_dir = get_source_directory(config, source_path)
            final_path, original_size, converted_size = move_completed_files(source_path, temp_path, source_dir)
            db.mark_completed(source_path, final_path, original_size, converted_size)

            if original_size > 0:
                savings = (1 - converted_size / original_size) * 100
                logger.info(
                    "Space savings: %.1f%% (%sMB -> %sMB)",
                    savings,
                    original_size // (1024 * 1024),
                    converted_size // (1024 * 1024),
                )
            logger.info("Encoding completed in %.1f minutes", elapsed / 60)
            logger.info("Completed: %s", Path(source_path).name)
            return True

        stderr_lines = stderr_output.strip().splitlines()[-10:]
        cleanup_temp(temp_path)
        db.mark_failed(source_path, f"FFmpeg exit code {return_code}: {' '.join(stderr_lines)}")
        return False
    except Exception as exc:
        cleanup_temp(temp_path)
        db.mark_failed(source_path, str(exc))
        return False


def cleanup_temp(temp_path: str) -> None:
    if temp_path and os.path.exists(temp_path):
        try:
            os.remove(temp_path)
        except OSError as exc:
            logger.warning("Failed to remove temp file %s: %s", temp_path, exc)


def process_videos(db: ConversionDatabase, source_dir: SourceDirectory, config: RuntimeConfig) -> tuple[int, int, int]:
    converted = 0
    skipped = 0
    failed = 0
    for root, _dirs, files in os.walk(source_dir.path):
        for file_name in sorted(files):
            if Path(file_name).suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            if "_HEVC." in file_name or "_converted." in file_name or file_name.startswith(".converting_"):
                continue

            source_path = os.path.normpath(os.path.join(root, file_name))
            if db.is_in_progress(source_path):
                logger.info("Skipping in-progress file: %s", file_name)
                continue

            # Stable-file guard: skip recently written files to avoid converting partial downloads.
            # A negative age means the NFS server clock is ahead of ours (clock skew) — treat
            # as stable since the file is clearly already fully present.
            try:
                age_seconds = time.time() - os.path.getmtime(source_path)
                if 0 <= age_seconds < config.stable_window:
                    logger.debug("Skipping unstable file (age %.0fs < window %ds): %s", age_seconds, config.stable_window, file_name)
                    continue
            except OSError:
                continue

            try:
                source_hash = db.get_file_hash(source_path)
            except OSError as exc:
                logger.error("Failed to hash %s: %s", source_path, exc)
                continue

            if db.file_exists_and_valid(source_path, source_hash):
                continue

            info, probe_error = get_video_info(source_path, config)
            if not info:
                db.mark_failed(source_path, probe_error or "Failed to probe file", source_hash=source_hash)
                failed += 1
                continue

            if is_already_hevc(info):
                logger.info("Already HEVC, skipping: %s", file_name)
                db.mark_skipped(source_path, source_hash, STATUS_SKIPPED_ALREADY_HEVC)
                skipped += 1
                continue

            if not audio_is_supported(info, source_path, config.audio_policy):
                db.mark_skipped(source_path, source_hash, STATUS_SKIPPED_UNSUPPORTED_AUDIO)
                skipped += 1
                continue

            converted_name = get_converted_filename(source_path)
            temp_path = os.path.normpath(os.path.join(root, f".converting_{converted_name}"))
            db.add_conversion(
                source_path,
                source_hash,
                temp_path,
                get_duration_seconds(info),
                config.video_policy,
                config.audio_policy,
                encoder_name=config.encoder_profile.name if config.encoder_profile else "",
            )
            success = convert_video(db, source_path, temp_path, info, config)
            if success:
                converted += 1
            else:
                failed += 1

    return converted, skipped, failed


def _watch_source_thread(
    source_dir: SourceDirectory,
    config: RuntimeConfig,
    shutdown_event: threading.Event,
) -> None:
    """Per-source watcher thread — polls and converts files from one source directory."""
    label = Path(source_dir.path).name
    db = ConversionDatabase(config.db_path, max_retries=config.max_retries)
    logger.info("[%s] Watcher thread started (target=%s)", label, source_dir.target_path or source_dir.path)
    try:
        while not shutdown_event.is_set():
            logger.info("[%s] Processing source: %s", label, source_dir.path)
            converted, skipped, failed = process_videos(db, source_dir, config)
            logger.info("[%s] Batch: %d converted, %d skipped, %d failed", label, converted, skipped, failed)
            if not config.watch_mode:
                break
            deadline = time.monotonic() + config.poll_interval
            while time.monotonic() < deadline and not shutdown_event.is_set():
                time.sleep(1)
            if not shutdown_event.is_set():
                logger.info("[%s] Next scan in %ds", label, config.poll_interval)
    except Exception as exc:
        logger.error("[%s] Watcher thread error: %s", label, exc)
    finally:
        logger.info("[%s] Watcher thread stopped", label)


def main() -> int:
    args = parse_arguments()
    config = load_config(args)
    configure_logging(config.log_file)

    logger.info("=" * 60)
    logger.info("Starting HEVC Batch Conversion Manager")
    logger.info("Video policy: %s", config.video_policy.preset_name)
    logger.info("Audio policy: %s", config.audio_policy.preset_name)
    if config.watch_mode:
        logger.info("Watch mode: poll every %ds, stable window %ds", config.poll_interval, config.stable_window)
    logger.info("=" * 60)

    try:
        encoder_profile, config = run_preflight(config)
    except RuntimeError as exc:
        logger.error("Preflight failed: %s", exc)
        return 1

    config = dataclass_replace(config, encoder_profile=encoder_profile)

    shutdown_event = threading.Event()

    def _handle_signal(signum: int, frame: object) -> None:
        logger.info("Signal %s received — finishing current scan then exiting", signum)
        shutdown_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    try:
        signal.signal(signal.SIGTERM, _handle_signal)
    except (OSError, ValueError):
        pass  # SIGTERM not supported on this platform (Windows)

    db = ConversionDatabase(config.db_path, max_retries=config.max_retries)

    # Incomplete-conversion cleanup always runs once before any processing starts.
    db.cleanup_incomplete_conversions()

    try:
        if config.watch_mode and len(config.source_dirs) > 1:
            # Multi-source watch: spin one thread per source directory so each polls
            # and converts independently without blocking the others.
            logger.info(
                "Multi-source watch mode: starting %d watcher threads", len(config.source_dirs)
            )
            threads = [
                threading.Thread(
                    target=_watch_source_thread,
                    args=(sd, config, shutdown_event),
                    name=f"watcher:{Path(sd.path).name}",
                    daemon=True,
                )
                for sd in config.source_dirs
            ]
            for t in threads:
                t.start()
            # Main thread waits for shutdown signal then joins workers.
            while not shutdown_event.is_set():
                time.sleep(1)
            for t in threads:
                t.join(timeout=30)
        else:
            # Single-source or one-shot: original sequential loop (unchanged behaviour).
            first_scan = True
            while True:
                if first_scan:
                    first_scan = False

                converted_total = 0
                skipped_total = 0
                failed_total = 0

                for source_dir in config.source_dirs:
                    logger.info("Processing source: %s", source_dir.path)
                    converted, skipped, failed = process_videos(db, source_dir, config)
                    converted_total += converted
                    skipped_total += skipped
                    failed_total += failed

                logger.info("=" * 60)
                logger.info(
                    "Batch completed: %s converted, %s skipped, %s failed",
                    converted_total,
                    skipped_total,
                    failed_total,
                )
                logger.info("=" * 60)

                if not config.watch_mode or shutdown_event.is_set():
                    break

                logger.info("Next scan in %ds (send SIGTERM or Ctrl+C to stop)", config.poll_interval)
                deadline = time.monotonic() + config.poll_interval
                while time.monotonic() < deadline and not shutdown_event.is_set():
                    time.sleep(1)

        return 0
    except Exception as exc:
        logger.error("Fatal error: %s", exc)
        logger.error("=" * 60)
        return 1


if __name__ == "__main__":
    sys.exit(main())

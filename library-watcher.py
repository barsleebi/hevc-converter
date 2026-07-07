#!/usr/bin/env python3
"""
Library Watcher — pre-populate the HEVC conversion pending queue.

Scans one or more source directories and registers discovered video files as
'pending' in the converter's SQLite database. The converter service then picks
them up on its next poll cycle.

Works on Linux, macOS, and Windows. Uses only Python stdlib — no extra packages.

Usage (Linux / container):
    python3 library-watcher.py --source-dir /media/source --db-path /data/conversion.db

Usage (Windows, native Python):
    python library-watcher.py --source-dir "D:\\Media\\Movies" --db-path "D:\\data\\conversion.db"

Usage (docker exec — container must be running):
    docker exec hevc-converter-test python3 /app/library-watcher.py

Cron example (runs every 15 minutes):
    */15 * * * * docker exec hevc-converter-test python3 /app/library-watcher.py >> /var/log/hevc-watcher.log 2>&1

NixOS systemd timer: see README or CLAUDE.md for the nix snippet.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv", ".m4v"}
DEFAULT_DB_PATH = "/data/conversion.db"
DEFAULT_SOURCE_DIR = "/media/source"
DEFAULT_SETTINGS_PATH = "/data/conversion-settings.json"
DEFAULT_STABLE_WINDOW = 30
BATCH_SIZE = 100


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Pre-populate HEVC conversion queue by scanning source directories",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--source-dir",
        action="append",
        dest="source_dirs",
        metavar="PATH",
        help="Source directory to scan (repeatable). Default: /media/source",
    )
    parser.add_argument(
        "--settings-file",
        default=os.environ.get("CONVERTER_SETTINGS_PATH", DEFAULT_SETTINGS_PATH),
        metavar="PATH",
        help=(
            "Path to conversion-settings.json. When no --source-dir is given, "
            "source paths are read from source_directories in this file. "
            f"Default: {DEFAULT_SETTINGS_PATH} (or CONVERTER_SETTINGS_PATH env var)"
        ),
    )
    parser.add_argument(
        "--db-path",
        default=DEFAULT_DB_PATH,
        help=f"Path to the SQLite database. Default: {DEFAULT_DB_PATH}",
    )
    parser.add_argument(
        "--stable-window",
        type=int,
        default=DEFAULT_STABLE_WINDOW,
        help=f"Minimum file age in seconds before registering (mirrors converter). Default: {DEFAULT_STABLE_WINDOW}",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be registered without writing to the database",
    )
    parser.add_argument(
        "--force-requeue",
        action="store_true",
        help="Reset permanently-failed entries (status='failed') back to pending for retry",
    )
    return parser.parse_args()


def open_db(db_path: str) -> sqlite3.Connection | None:
    """Open and initialise the SQLite DB. Returns None on unrecoverable error."""
    try:
        conn = sqlite3.connect(db_path, timeout=10.0)
    except sqlite3.OperationalError as exc:
        print(f"[watcher] ERROR: Cannot open database at {db_path!r}: {exc}")
        return None

    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        # Minimal table guard — the converter's init_db() will add missing columns
        # via ALTER TABLE on next startup. We only need source_path and status here.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS conversions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_path TEXT UNIQUE NOT NULL,
                source_hash TEXT NOT NULL DEFAULT '',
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
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_conversions_status ON conversions(status)"
        )
        conn.commit()
    except sqlite3.OperationalError as exc:
        print(f"[watcher] ERROR: Failed to initialise database schema: {exc}")
        conn.close()
        return None

    return conn


def is_eligible(file_path: Path, stable_window: int) -> tuple[bool, str]:
    """
    Return (True, '') if the file should be queued, (False, reason) otherwise.
    Mirrors the eligibility checks in handbrake-converter.py process_videos().
    """
    name = file_path.name

    if file_path.suffix.lower() not in VIDEO_EXTENSIONS:
        return False, "extension"

    # Same skip patterns as the converter (cross-platform: operates on file name only)
    if "_HEVC." in name or "_converted." in name or name.startswith(".converting_"):
        return False, "name_filter"

    if stable_window > 0:
        try:
            age = time.time() - os.path.getmtime(file_path)
            # Negative age = NFS/SMB clock skew; treat as stable (matches converter)
            if 0 <= age < stable_window:
                return False, "too_new"
        except OSError:
            return False, "stat_error"

    return True, ""


def register_file(conn: sqlite3.Connection, source_path: str) -> bool:
    """
    INSERT OR IGNORE the file as 'pending'. Never overwrites existing rows.
    Returns True if a new row was inserted, False if the path was already tracked.
    Does NOT commit — caller handles batch commits.
    """
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO conversions
            (source_path, source_hash, dest_path, status, created_at, updated_at)
        VALUES
            (?, '', '', 'pending', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """,
        (source_path,),
    )
    return cursor.rowcount == 1


def scan_directory(
    source_dir: str,
    conn: sqlite3.Connection,
    stable_window: int,
    dry_run: bool,
) -> dict[str, int]:
    """Walk source_dir and register eligible video files. Returns counters."""
    counters: dict[str, int] = {
        "found": 0,
        "registered": 0,
        "already_tracked": 0,
        "skipped_age": 0,
        "skipped_name": 0,
        "skipped_ext": 0,
        "skipped_stat": 0,
    }

    source_path = Path(source_dir)
    if not source_path.exists():
        print(f"[watcher] WARNING: Source directory does not exist: {source_dir!r}")
        return counters
    if not source_path.is_dir():
        print(f"[watcher] WARNING: Source path is not a directory: {source_dir!r}")
        return counters

    batch_count = 0
    for root, dirs, files in os.walk(source_dir):
        dirs.sort()  # deterministic traversal order
        for file_name in sorted(files):
            file_path = Path(root) / file_name
            eligible, reason = is_eligible(file_path, stable_window)

            if not eligible:
                counters["found"] += 1
                reason_key = {
                    "extension": "skipped_ext",
                    "name_filter": "skipped_name",
                    "too_new": "skipped_age",
                    "stat_error": "skipped_stat",
                }.get(reason, "skipped_ext")
                counters[reason_key] += 1
                continue

            counters["found"] += 1

            if dry_run:
                print(f"[watcher]   would register: {file_path}")
                counters["registered"] += 1
                continue

            try:
                inserted = register_file(conn, str(file_path))
            except sqlite3.OperationalError as exc:
                print(f"[watcher] WARNING: DB error registering {file_path.name!r}: {exc}")
                continue

            if inserted:
                counters["registered"] += 1
                batch_count += 1
                if batch_count % BATCH_SIZE == 0:
                    try:
                        conn.commit()
                    except sqlite3.OperationalError as exc:
                        print(f"[watcher] WARNING: Batch commit failed: {exc}")
            else:
                counters["already_tracked"] += 1

    if not dry_run and batch_count % BATCH_SIZE != 0:
        try:
            conn.commit()
        except sqlite3.OperationalError as exc:
            print(f"[watcher] WARNING: Final commit failed: {exc}")

    return counters


def requeue_failed(conn: sqlite3.Connection) -> int:
    """Reset all permanently-failed entries back to pending. Returns count updated."""
    try:
        cursor = conn.execute(
            """
            UPDATE conversions
            SET status = 'pending',
                retry_count = 0,
                status_detail = 'requeued by library-watcher',
                updated_at = CURRENT_TIMESTAMP
            WHERE status = 'failed'
            """
        )
        conn.commit()
        return cursor.rowcount
    except sqlite3.OperationalError as exc:
        print(f"[watcher] WARNING: force-requeue failed: {exc}")
        return 0


def print_summary(source_dir: str, counters: dict[str, int], elapsed: float) -> None:
    skipped_name = counters["skipped_name"]
    skipped_age = counters["skipped_age"]
    registered = counters["registered"]
    already = counters["already_tracked"]
    found = counters["found"]

    print(f"[watcher]   source:          {source_dir}")
    print(f"[watcher]   scanned:         {found:>6} video files")
    print(f"[watcher]   registered:      {registered:>6} new (pending)")
    print(f"[watcher]   already tracked: {already:>6} (untouched)")
    if skipped_age:
        print(f"[watcher]   skipped (age):   {skipped_age:>6} (modified < {DEFAULT_STABLE_WINDOW}s ago)")
    if skipped_name:
        print(f"[watcher]   skipped (name):  {skipped_name:>6} (_HEVC / .converting_ / _converted)")
    print(f"[watcher]   elapsed:         {elapsed:.2f}s")


def load_sources_from_settings(settings_path: str) -> list[str]:
    """Read source paths from conversion-settings.json source_directories array."""
    try:
        data = json.loads(Path(settings_path).read_text(encoding="utf-8"))
        entries = data.get("source_directories", [])
        return [e["source"] for e in entries if isinstance(e, dict) and e.get("source")]
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        return []


def main() -> int:
    args = parse_arguments()

    # Source dir resolution: CLI > env var CONVERTER_SOURCE_DIRS > settings JSON > fallback default
    source_dirs: list[str] = args.source_dirs or []
    if not source_dirs:
        env_dirs = os.environ.get("CONVERTER_SOURCE_DIRS", "")
        if env_dirs:
            source_dirs = [p.strip() for p in env_dirs.split(",") if p.strip()]
    if not source_dirs:
        source_dirs = load_sources_from_settings(args.settings_file)
        if source_dirs:
            print(f"[watcher] Using {len(source_dirs)} source(s) from {args.settings_file}")
    if not source_dirs:
        source_dirs = [DEFAULT_SOURCE_DIR]

    print(f"[watcher] {utc_now()} starting scan")
    if args.dry_run:
        print("[watcher] DRY RUN — no database writes")

    conn: sqlite3.Connection | None = None
    if not args.dry_run:
        conn = open_db(args.db_path)
        if conn is None:
            # Error already printed; exit 0 so cron does not send spurious alerts
            return 0

    total_registered = 0
    for source_dir in source_dirs:
        t0 = time.monotonic()
        counters = scan_directory(
            source_dir,
            conn,  # type: ignore[arg-type]
            stable_window=args.stable_window,
            dry_run=args.dry_run,
        )
        elapsed = time.monotonic() - t0
        print_summary(source_dir, counters, elapsed)
        total_registered += counters["registered"]

    if args.force_requeue and conn is not None:
        requeued = requeue_failed(conn)
        print(f"[watcher] force-requeue: {requeued} failed entries reset to pending")

    if conn is not None:
        conn.close()

    action = "would register" if args.dry_run else "registered"
    print(f"[watcher] done — {action} {total_registered} file(s)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 — cron must never crash with non-zero exit
        print(f"[watcher] FATAL: {exc}")
        sys.exit(0)

#!/usr/bin/env python3
"""Re-encode archived MP3 recordings to a target bitrate.

Supports two workflows:
1. Preview / listening test: run with ``--dry-run`` or ``--output-dir <DIR>``
   (optionally with ``--limit``, ``--date``, or ``--station``) to test quality
   and space savings without modifying originals.
2. Full archive conversion: run with ``--in-place`` to atomically replace
   originals after probing and verifying each transcoded output.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

TEMP_SUFFIX = ".reencode.tmp.mp3"
DEFAULT_BITRATE = "64k"
DEFAULT_TOLERANCE_KBPS = 8
DEFAULT_DURATION_TOLERANCE_SEC = 2.0
DEFAULT_IN_PLACE_MIN_AGE_SECONDS = 120
MIN_MP3_KBPS = 8
MAX_MP3_KBPS = 320

BITRATE_PATTERN = re.compile(r"^(?P<value>\d+)(?P<unit>[kK])?$")


@dataclass(frozen=True)
class AudioInfo:
    """Audio stream metadata reported by ffprobe."""

    bitrate_kbps: Optional[float]
    duration_sec: Optional[float]
    codec_name: Optional[str]


@dataclass(frozen=True)
class FileResult:
    """Outcome of processing a single MP3 file."""

    source: Path
    destination: Optional[Path]
    status: str  # converted | would_convert | skipped | failed
    reason: str
    source_bytes: int
    output_bytes: int
    source_bitrate_kbps: Optional[float] = None
    output_bitrate_kbps: Optional[float] = None


@dataclass
class FolderStats:
    """Aggregated conversion counts and byte savings for a folder."""

    folder: str
    converted: int = 0
    skipped: int = 0
    failed: int = 0
    source_bytes: int = 0
    output_bytes: int = 0

    @property
    def saved_bytes(self) -> int:
        return self.source_bytes - self.output_bytes

    @property
    def saved_pct(self) -> float:
        return (self.saved_bytes / self.source_bytes * 100.0) if self.source_bytes > 0 else 0.0


def parse_bitrate_kbps(value: str) -> tuple[str, int]:
    """Validate and normalize an MP3 bitrate string such as '64k' or '96'."""
    match = BITRATE_PATTERN.fullmatch(value.strip())
    if not match:
        raise ValueError(
            f"Invalid bitrate '{value}'. Expected values like '64k', '80k', or '96k'."
        )
    kbps = int(match.group("value"))
    if kbps < MIN_MP3_KBPS or kbps > MAX_MP3_KBPS:
        raise ValueError(
            f"Bitrate '{value}' out of supported MP3 range "
            f"({MIN_MP3_KBPS}k-{MAX_MP3_KBPS}k)."
        )
    return f"{kbps}k", kbps


def format_bytes(num_bytes: int) -> str:
    """Format a byte count into a human-readable string."""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(size) < 1024.0 or unit == "TB":
            return f"{size:.2f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{num_bytes} B"


def _parse_optional_float(raw: object) -> Optional[float]:
    if raw is None:
        return None
    try:
        parsed = float(raw)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def probe_audio(ffprobe_bin: str, path: Path) -> AudioInfo:
    """Inspect an audio file with ffprobe and return its bitrate, duration, and codec."""
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-select_streams",
        "a:0",
        "-show_entries",
        "stream=bit_rate,duration,codec_name:format=bit_rate,duration",
        "-of",
        "json",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"exit code {proc.returncode}"
        raise RuntimeError(f"ffprobe failed for '{path}': {detail}")

    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid ffprobe JSON output for '{path}': {exc}") from exc

    streams = payload.get("streams") or []
    stream = streams[0] if streams else {}
    fmt = payload.get("format") or {}

    raw_bitrate = _parse_optional_float(stream.get("bit_rate"))
    if raw_bitrate is None:
        raw_bitrate = _parse_optional_float(fmt.get("bit_rate"))
    bitrate_kbps = raw_bitrate / 1000.0 if raw_bitrate is not None else None

    duration_sec = _parse_optional_float(fmt.get("duration"))
    if duration_sec is None:
        duration_sec = _parse_optional_float(stream.get("duration"))

    codec_name = stream.get("codec_name")
    return AudioInfo(
        bitrate_kbps=bitrate_kbps,
        duration_sec=duration_sec,
        codec_name=str(codec_name) if codec_name else None,
    )


def discover_mp3_files(
    source: Path,
    dates: Optional[Iterable[str]] = None,
    stations: Optional[Iterable[str]] = None,
    limit: Optional[int] = None,
) -> list[Path]:
    """Find candidate MP3 files under a file or directory, applying optional filters."""
    if not source.exists():
        raise FileNotFoundError(f"Source path does not exist: {source}")

    if source.is_file():
        if source.suffix.lower() != ".mp3" or source.name.endswith(TEMP_SUFFIX):
            raise ValueError(f"Source file must be an .mp3 file: {source}")
        files = [source]
    elif source.is_dir():
        files = sorted(
            path
            for path in source.rglob("*")
            if path.is_file()
            and path.suffix.lower() == ".mp3"
            and not path.name.endswith(TEMP_SUFFIX)
        )
    else:
        raise ValueError(f"Unsupported source path: {source}")

    date_filter = {d.strip() for d in (dates or []) if d.strip()}
    station_filter = {s.strip().lower() for s in (stations or []) if s.strip()}

    filtered: list[Path] = []
    for path in files:
        parent_parts = path.parent.parts
        if date_filter and not any(part in date_filter for part in parent_parts):
            continue
        if station_filter and not any(part.lower() in station_filter for part in parent_parts):
            continue
        filtered.append(path)

    if limit is not None:
        filtered = filtered[:limit]
    return filtered


def resolve_destination(
    source_root: Path,
    file_path: Path,
    output_dir: Optional[Path],
    in_place: bool,
) -> Optional[Path]:
    """Determine the target output path for a given source MP3."""
    if in_place:
        return file_path
    if output_dir is None:
        return None
    if source_root.is_file():
        return output_dir / file_path.name
    return output_dir / file_path.relative_to(source_root)


def estimate_output_bytes(
    source_bytes: int,
    info: AudioInfo,
    target_kbps: int,
) -> int:
    """Estimate output file size in bytes for dry-run reporting."""
    if info.duration_sec is not None:
        return max(1, int(info.duration_sec * target_kbps * 1000 / 8))
    if info.bitrate_kbps is not None and info.bitrate_kbps > 0:
        return max(1, int(source_bytes * (target_kbps / info.bitrate_kbps)))
    return source_bytes


def build_ffmpeg_command(
    ffmpeg_bin: str,
    source_file: Path,
    temp_file: Path,
    bitrate_arg: str,
) -> list[str]:
    """Build the FFmpeg command to re-encode an MP3 while preserving ID3 metadata."""
    return [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source_file),
        "-map",
        "0:a:0",
        "-map_metadata",
        "0",
        "-id3v2_version",
        "3",
        "-c:a",
        "libmp3lame",
        "-b:a",
        bitrate_arg,
        str(temp_file),
    ]


def process_single_file(
    source_file: Path,
    destination: Optional[Path],
    *,
    ffmpeg_bin: str,
    ffprobe_bin: str,
    bitrate_arg: str,
    target_kbps: int,
    tolerance_kbps: int,
    min_age_seconds: int,
    duration_tolerance_sec: float,
    in_place: bool,
    dry_run: bool,
    force: bool,
    now_ts: Optional[float] = None,
) -> FileResult:
    """Inspect and optionally re-encode a single MP3 file."""
    src_stat = source_file.stat()
    src_bytes = src_stat.st_size
    current_time = time.time() if now_ts is None else now_ts

    if min_age_seconds > 0 and (current_time - src_stat.st_mtime) < min_age_seconds:
        return FileResult(
            source=source_file,
            destination=destination,
            status="skipped",
            reason=f"modified within {min_age_seconds}s",
            source_bytes=src_bytes,
            output_bytes=src_bytes,
        )

    if not in_place and not dry_run and destination is not None:
        if destination.resolve() == source_file.resolve():
            return FileResult(
                source=source_file,
                destination=destination,
                status="failed",
                reason="destination resolves to source file; pass --in-place explicitly",
                source_bytes=src_bytes,
                output_bytes=src_bytes,
            )
        if destination.exists() and not force:
            return FileResult(
                source=source_file,
                destination=destination,
                status="skipped",
                reason="output already exists",
                source_bytes=src_bytes,
                output_bytes=destination.stat().st_size,
            )

    try:
        src_info = probe_audio(ffprobe_bin, source_file)
    except RuntimeError as exc:
        return FileResult(
            source=source_file,
            destination=destination,
            status="failed",
            reason=str(exc),
            source_bytes=src_bytes,
            output_bytes=src_bytes,
        )

    if (
        not force
        and src_info.bitrate_kbps is not None
        and src_info.bitrate_kbps <= (target_kbps + tolerance_kbps)
    ):
        return FileResult(
            source=source_file,
            destination=destination,
            status="skipped",
            reason=f"already {src_info.bitrate_kbps:.0f}k (<= {target_kbps + tolerance_kbps}k)",
            source_bytes=src_bytes,
            output_bytes=src_bytes,
            source_bitrate_kbps=src_info.bitrate_kbps,
            output_bitrate_kbps=src_info.bitrate_kbps,
        )

    if dry_run:
        est_bytes = estimate_output_bytes(src_bytes, src_info, target_kbps)
        return FileResult(
            source=source_file,
            destination=destination,
            status="would_convert",
            reason=f"dry-run ({bitrate_arg})",
            source_bytes=src_bytes,
            output_bytes=est_bytes,
            source_bitrate_kbps=src_info.bitrate_kbps,
            output_bitrate_kbps=float(target_kbps),
        )

    if destination is None:
        return FileResult(
            source=source_file,
            destination=None,
            status="failed",
            reason="no destination path specified",
            source_bytes=src_bytes,
            output_bytes=src_bytes,
            source_bitrate_kbps=src_info.bitrate_kbps,
        )

    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_file = destination.with_name(f"{destination.stem}.{os.getpid()}{TEMP_SUFFIX}")

    try:
        cmd = build_ffmpeg_command(ffmpeg_bin, source_file, temp_file, bitrate_arg)
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            detail = proc.stderr.strip() or f"exit code {proc.returncode}"
            raise RuntimeError(f"ffmpeg failed: {detail}")

        if not temp_file.exists() or temp_file.stat().st_size == 0:
            raise RuntimeError("ffmpeg produced an empty output file")

        out_info = probe_audio(ffprobe_bin, temp_file)
        if (
            src_info.duration_sec is not None
            and out_info.duration_sec is not None
            and abs(out_info.duration_sec - src_info.duration_sec) > duration_tolerance_sec
        ):
            raise RuntimeError(
                f"duration mismatch: source={src_info.duration_sec:.2f}s "
                f"output={out_info.duration_sec:.2f}s"
            )

        out_bytes = temp_file.stat().st_size
        os.utime(temp_file, (src_stat.st_atime, src_stat.st_mtime))
        os.replace(temp_file, destination)

        return FileResult(
            source=source_file,
            destination=destination,
            status="converted",
            reason="ok",
            source_bytes=src_bytes,
            output_bytes=out_bytes,
            source_bitrate_kbps=src_info.bitrate_kbps,
            output_bitrate_kbps=out_info.bitrate_kbps,
        )
    except (OSError, RuntimeError) as exc:
        return FileResult(
            source=source_file,
            destination=destination,
            status="failed",
            reason=str(exc),
            source_bytes=src_bytes,
            output_bytes=src_bytes,
            source_bitrate_kbps=src_info.bitrate_kbps,
        )
    finally:
        if temp_file.exists():
            try:
                temp_file.unlink()
            except OSError:
                pass


def build_parser() -> argparse.ArgumentParser:
    """Create the command-line argument parser."""
    default_workers = min(4, os.cpu_count() or 1)
    parser = argparse.ArgumentParser(
        description=(
            "Re-encode already-recorded archive MP3 files to a target bitrate. "
            "Use --dry-run or --output-dir first to inspect quality and savings, "
            "then --in-place to convert the archive."
        )
    )
    parser.add_argument(
        "source",
        type=Path,
        help="Path to an archive directory or a single .mp3 file.",
    )
    parser.add_argument(
        "--bitrate",
        default=DEFAULT_BITRATE,
        help=f"Target MP3 audio bitrate (default: {DEFAULT_BITRATE}).",
    )

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--output-dir",
        type=Path,
        help="Write re-encoded MP3s into this directory (preserves relative paths).",
    )
    mode.add_argument(
        "--in-place",
        action="store_true",
        help="Atomically replace original MP3 files after duration verification.",
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Probe matching files and report planned conversions and estimated savings.",
    )
    parser.add_argument(
        "--date",
        action="append",
        dest="dates",
        metavar="DDMMYY",
        help="Filter to specific archive date folder(s). Can be repeated.",
    )
    parser.add_argument(
        "--station",
        action="append",
        dest="stations",
        metavar="NAME",
        help="Filter to specific station folder(s). Can be repeated.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="Process at most N matching MP3 files (useful for sample listening tests).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=default_workers,
        help=f"Number of parallel FFmpeg workers (default: {default_workers}).",
    )
    parser.add_argument(
        "--tolerance-kbps",
        type=int,
        default=DEFAULT_TOLERANCE_KBPS,
        help=(
            "Skip files whose probed bitrate is already <= target + tolerance "
            f"(default: {DEFAULT_TOLERANCE_KBPS})."
        ),
    )
    parser.add_argument(
        "--min-age-seconds",
        type=int,
        default=None,
        help=(
            "Skip files modified within this many seconds to avoid active recordings "
            f"(default: {DEFAULT_IN_PLACE_MIN_AGE_SECONDS} for --in-place, 0 otherwise)."
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-encode even if source bitrate is already near/below target or output exists.",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        help="Optional path to also write progress and summary logs.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show per-file progress lines (including skipped files) while traversing directories.",
    )
    return parser


def configure_logging(verbose: bool, log_file: Optional[Path]) -> logging.Logger:
    """Configure clean console logging and timestamped optional file logging."""
    logger = logging.getLogger("reencode-archive")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.handlers.clear()
    logger.propagate = False

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(stream_handler)

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        )
        logger.addHandler(file_handler)

    return logger


def get_folder_key(file_path: Path, source_root: Path, *, top_level: bool = False) -> str:
    """Return a clean relative folder label for a file under source_root."""
    if source_root.is_dir():
        try:
            rel_parent = file_path.parent.relative_to(source_root)
        except ValueError:
            rel_parent = file_path.parent
        if rel_parent == Path("."):
            return "."
        if top_level:
            return rel_parent.parts[0]
        return rel_parent.as_posix()
    return file_path.parent.name or "."


def group_files_by_directory(
    files: list[Path],
    source_root: Path,
) -> list[tuple[str, list[Path]]]:
    """Group MP3 files by parent directory in sorted directory order."""
    grouped: dict[str, list[Path]] = {}
    for file_path in files:
        key = get_folder_key(file_path, source_root, top_level=False)
        grouped.setdefault(key, []).append(file_path)
    return [(key, grouped[key]) for key in sorted(grouped)]


def format_result_line(result: FileResult, index: int, total: int, source_root: Path) -> str:
    """Format a concise per-file status line."""
    try:
        label = (
            str(result.source.relative_to(source_root))
            if source_root.is_dir()
            else result.source.name
        )
    except ValueError:
        label = str(result.source)

    prefix = f"[{index}/{total}]"
    if result.status in ("converted", "would_convert"):
        src_rate = (
            f"{result.source_bitrate_kbps:.0f}k"
            if result.source_bitrate_kbps is not None
            else "?k"
        )
        dst_rate = (
            f"{result.output_bitrate_kbps:.0f}k"
            if result.output_bitrate_kbps is not None
            else "?k"
        )
        saved_bytes = result.source_bytes - result.output_bytes
        saved_pct = (
            (saved_bytes / result.source_bytes) * 100.0 if result.source_bytes > 0 else 0.0
        )
        verb = "WOULD CONVERT" if result.status == "would_convert" else "CONVERTED"
        return (
            f"{prefix} {verb} {label}: {src_rate} -> {dst_rate} | "
            f"{format_bytes(result.source_bytes)} -> {format_bytes(result.output_bytes)} "
            f"(saved {format_bytes(saved_bytes)} / {saved_pct:.1f}%)"
        )
    if result.status == "skipped":
        return f"{prefix} SKIPPED {label}: {result.reason}"
    return f"{prefix} FAILED {label}: {result.reason}"


def summarize_by_folder(
    results: list[FileResult],
    source_root: Path,
    *,
    top_level: bool = False,
) -> list[FolderStats]:
    """Aggregate per-file results by folder relative to source_root."""
    buckets: dict[str, FolderStats] = {}

    for res in results:
        folder_key = get_folder_key(res.source, source_root, top_level=top_level)
        stats = buckets.get(folder_key)
        if stats is None:
            stats = FolderStats(folder=folder_key)
            buckets[folder_key] = stats

        if res.status in ("converted", "would_convert"):
            stats.converted += 1
        elif res.status == "skipped":
            stats.skipped += 1
        else:
            stats.failed += 1

        stats.source_bytes += res.source_bytes
        stats.output_bytes += res.output_bytes

    return [buckets[key] for key in sorted(buckets)]


def format_folder_table(
    title: str,
    stats_list: list[FolderStats],
    *,
    dry_run: bool,
) -> list[str]:
    """Render an aligned text table summarizing per-folder savings."""
    if not stats_list:
        return []

    folder_width = max(len("Folder"), max(len(item.folder) for item in stats_list))
    conv_header = "Plan" if dry_run else "Conv"
    lines = [
        title,
        (
            f"  {'Folder':<{folder_width}}  {conv_header:>5}  {'Skip':>5}  {'Fail':>5}  "
            f"{'Before':>10}  {'After':>10}  {'Saved':>10}  {'Saved%':>6}"
        ),
        (
            f"  {'-' * folder_width}  {'-' * 5}  {'-' * 5}  {'-' * 5}  "
            f"{'-' * 10}  {'-' * 10}  {'-' * 10}  {'-' * 6}"
        ),
    ]
    for item in stats_list:
        lines.append(
            f"  {item.folder:<{folder_width}}  {item.converted:>5}  {item.skipped:>5}  "
            f"{item.failed:>5}  {format_bytes(item.source_bytes):>10}  "
            f"{format_bytes(item.output_bytes):>10}  {format_bytes(item.saved_bytes):>10}  "
            f"{item.saved_pct:>5.1f}%"
        )
    return lines


def format_directory_table_header(
    folder_width: int,
    progress_width: int,
    *,
    dry_run: bool,
) -> list[str]:
    """Render the header for live per-directory progress rows."""
    conv_header = "Plan" if dry_run else "Conv"
    return [
        (
            f"{'Dir':<{progress_width}}  {'Folder':<{folder_width}}  {conv_header:>5}  "
            f"{'Skip':>5}  {'Fail':>5}  {'Before':>10}  {'After':>10}  "
            f"{'Saved':>10}  {'Saved%':>6}"
        ),
        (
            f"{'-' * progress_width}  {'-' * folder_width}  {'-' * 5}  "
            f"{'-' * 5}  {'-' * 5}  {'-' * 10}  {'-' * 10}  {'-' * 10}  {'-' * 6}"
        ),
    ]


def format_directory_row(
    index: int,
    total_dirs: int,
    stats: FolderStats,
    folder_width: int,
    progress_width: int,
) -> str:
    """Render one aligned live summary row for a completed directory."""
    progress = f"[{index}/{total_dirs}]"
    return (
        f"{progress:<{progress_width}}  {stats.folder:<{folder_width}}  {stats.converted:>5}  "
        f"{stats.skipped:>5}  {stats.failed:>5}  {format_bytes(stats.source_bytes):>10}  "
        f"{format_bytes(stats.output_bytes):>10}  {format_bytes(stats.saved_bytes):>10}  "
        f"{stats.saved_pct:>5.1f}%"
    )


def format_live_progress(
    completed_dirs: int,
    total_dirs: int,
    active_folders: list[str],
    done_files: int,
    total_files: int,
    saved_bytes: int,
    folder_width: int,
    progress_width: int,
) -> str:
    """Render an in-place live progress bar across active directories."""
    display_dir = min(completed_dirs + 1, total_dirs)
    progress = f"[{display_dir}/{total_dirs}]"
    if active_folders:
        lead = active_folders[0]
        extra = len(active_folders) - 1
        label = f"{lead} (+{extra})" if extra > 0 else lead
    else:
        label = "..."

    pct = (done_files / total_files * 100.0) if total_files > 0 else 0.0
    bar_width = 16
    filled = int(bar_width * done_files / total_files) if total_files > 0 else 0
    bar = "#" * filled + "-" * (bar_width - filled)
    return (
        f"{progress:<{progress_width}}  {label:<{folder_width}}  "
        f"[{bar}] {done_files}/{total_files} ({pct:3.0f}%) | "
        f"saved {format_bytes(saved_bytes)}"
    )


class LiveLine:
    """Update a single terminal status line in place when writing to a TTY."""

    def __init__(self, stream: Optional[object] = None, enabled: Optional[bool] = None) -> None:
        self.stream = sys.stdout if stream is None else stream
        if enabled is None:
            isatty = getattr(self.stream, "isatty", None)
            self.enabled = bool(isatty()) if callable(isatty) else False
        else:
            self.enabled = enabled
        self._active = False

    def update(self, text: str) -> None:
        """Overwrite the current terminal line with text, clipped to terminal width."""
        if not self.enabled:
            return
        width = shutil.get_terminal_size((120, 24)).columns
        clipped = text if len(text) < width else text[: max(1, width - 1)]
        self.stream.write(f"\r\x1b[K{clipped}")
        self.stream.flush()
        self._active = True

    def clear(self) -> None:
        """Clear the active live status line before printing normal output."""
        if not self.enabled or not self._active:
            return
        self.stream.write("\r\x1b[K")
        self.stream.flush()
        self._active = False


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.dry_run and not args.in_place and args.output_dir is None:
        parser.error("Specify --output-dir <DIR>, --in-place, or --dry-run.")
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be a positive integer.")
    if args.workers <= 0:
        parser.error("--workers must be a positive integer.")
    if args.tolerance_kbps < 0:
        parser.error("--tolerance-kbps must be >= 0.")
    if args.min_age_seconds is not None and args.min_age_seconds < 0:
        parser.error("--min-age-seconds must be >= 0.")

    try:
        bitrate_arg, target_kbps = parse_bitrate_kbps(args.bitrate)
    except ValueError as exc:
        parser.error(str(exc))

    ffmpeg_bin = shutil.which("ffmpeg")
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin or (not args.dry_run and not ffmpeg_bin):
        missing = [
            name
            for name, found in (("ffmpeg", ffmpeg_bin), ("ffprobe", ffprobe_bin))
            if not found and (name == "ffprobe" or not args.dry_run)
        ]
        print(f"Error: required tool(s) not found on PATH: {', '.join(missing)}", file=sys.stderr)
        return 1

    logger = configure_logging(args.verbose, args.log_file)
    source_root = args.source.expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve() if args.output_dir else None

    if output_dir is not None and source_root.is_dir() and output_dir == source_root:
        logger.error("--output-dir cannot be the same as source directory; use --in-place instead.")
        return 1

    min_age_seconds = (
        args.min_age_seconds
        if args.min_age_seconds is not None
        else (DEFAULT_IN_PLACE_MIN_AGE_SECONDS if args.in_place else 0)
    )

    try:
        files = discover_mp3_files(
            source_root,
            dates=args.dates,
            stations=args.stations,
            limit=args.limit,
        )
    except (FileNotFoundError, ValueError) as exc:
        logger.error("%s", exc)
        return 1

    if not files:
        logger.info("No matching .mp3 files found under %s", source_root)
        return 0

    is_dir_run = source_root.is_dir()
    dir_groups = group_files_by_directory(files, source_root)
    total_dirs = len(dir_groups)

    mode_label = "dry-run" if args.dry_run else ("in-place" if args.in_place else str(output_dir))
    dir_part = f" across {total_dirs} dir(s)" if is_dir_run else ""
    logger.info(
        "Archive Re-encode (%s) | Target: %s | %d file(s)%s | Workers: %d",
        mode_label,
        bitrate_arg,
        len(files),
        dir_part,
        args.workers,
    )
    logger.info("Source: %s", source_root)
    if min_age_seconds > 0:
        logger.info("Active-file guard: skipping files modified within %ds", min_age_seconds)

    started_at = time.monotonic()
    stop_event = threading.Event()
    results: list[FileResult] = []
    interrupted = False

    def _run_one(file_path: Path) -> Optional[FileResult]:
        if stop_event.is_set():
            return None
        dest = resolve_destination(source_root, file_path, output_dir, args.in_place)
        return process_single_file(
            file_path,
            dest,
            ffmpeg_bin=ffmpeg_bin or "ffmpeg",
            ffprobe_bin=ffprobe_bin,
            bitrate_arg=bitrate_arg,
            target_kbps=target_kbps,
            tolerance_kbps=args.tolerance_kbps,
            min_age_seconds=min_age_seconds,
            duration_tolerance_sec=DEFAULT_DURATION_TOLERANCE_SEC,
            in_place=args.in_place,
            dry_run=args.dry_run,
            force=args.force,
        )

    folder_width = max(len("Folder"), max(len(folder) for folder, _ in dir_groups))
    progress_width = max(len("Dir"), len(f"[{total_dirs}/{total_dirs}]"))
    live = LiveLine(enabled=None if (is_dir_run and not args.verbose) else False)

    work_items: list[tuple[str, Path]] = [
        (folder_key, file_path)
        for folder_key, group_files in dir_groups
        for file_path in group_files
    ]
    total_files = len(work_items)
    dir_remaining: dict[str, int] = {
        folder_key: len(group_files) for folder_key, group_files in dir_groups
    }
    dir_stats_map: dict[str, FolderStats] = {
        folder_key: FolderStats(folder=folder_key) for folder_key, _ in dir_groups
    }
    active_dir_counts: dict[str, int] = {}
    completed_dirs = 0
    completed_files = 0
    total_saved_bytes = 0

    def _accumulate_stats(stats: FolderStats, res: FileResult) -> None:
        if res.status in ("converted", "would_convert"):
            stats.converted += 1
        elif res.status == "skipped":
            stats.skipped += 1
        else:
            stats.failed += 1
        stats.source_bytes += res.source_bytes
        stats.output_bytes += res.output_bytes

    def _update_live_line() -> None:
        if not (is_dir_run and not args.verbose):
            return
        live.update(
            format_live_progress(
                completed_dirs,
                total_dirs,
                list(active_dir_counts.keys()),
                completed_files,
                total_files,
                total_saved_bytes,
                folder_width,
                progress_width,
            )
        )

    def _handle_result(folder_key: str, res: FileResult) -> None:
        nonlocal completed_dirs, completed_files, total_saved_bytes
        results.append(res)
        completed_files += 1
        dir_stats = dir_stats_map[folder_key]
        _accumulate_stats(dir_stats, res)
        total_saved_bytes += res.source_bytes - res.output_bytes
        dir_remaining[folder_key] -= 1

        if not is_dir_run or args.verbose:
            line = format_result_line(res, completed_files, total_files, source_root)
            indent = "  " if is_dir_run else ""
            if res.status == "failed":
                logger.error("%s%s", indent, line)
            else:
                logger.info("%s%s", indent, line)
        elif res.status == "failed":
            live.clear()
            try:
                err_label = str(res.source.relative_to(source_root))
            except ValueError:
                err_label = res.source.name
            logger.error("  ERROR %s: %s", err_label, res.reason)

        if is_dir_run and dir_remaining[folder_key] == 0:
            completed_dirs += 1
            if args.verbose:
                verb = "planned" if args.dry_run else "converted"
                logger.info(
                    "  Summary [%s]: %d %s, %d skipped, %d failed | %s -> %s (saved %s / %.1f%%)",
                    folder_key,
                    dir_stats.converted,
                    verb,
                    dir_stats.skipped,
                    dir_stats.failed,
                    format_bytes(dir_stats.source_bytes),
                    format_bytes(dir_stats.output_bytes),
                    format_bytes(dir_stats.saved_bytes),
                    dir_stats.saved_pct,
                )
            else:
                live.clear()
                logger.info(
                    "%s",
                    format_directory_row(
                        completed_dirs,
                        total_dirs,
                        dir_stats,
                        folder_width,
                        progress_width,
                    ),
                )

    if is_dir_run and not args.verbose:
        logger.info("")
        for header_line in format_directory_table_header(
            folder_width, progress_width, dry_run=args.dry_run
        ):
            logger.info("%s", header_line)

    executor: Optional[ThreadPoolExecutor] = (
        ThreadPoolExecutor(max_workers=args.workers) if args.workers > 1 else None
    )
    try:
        if executor is None:
            for folder_key, file_path in work_items:
                if stop_event.is_set():
                    break
                active_dir_counts[folder_key] = 1
                _update_live_line()
                res = _run_one(file_path)
                active_dir_counts.pop(folder_key, None)
                if res is None:
                    break
                _handle_result(folder_key, res)
        else:
            item_iter = iter(work_items)
            in_flight: dict[Future[Optional[FileResult]], str] = {}

            def _submit_available() -> None:
                while not stop_event.is_set() and len(in_flight) < args.workers:
                    try:
                        next_folder, next_file = next(item_iter)
                    except StopIteration:
                        break
                    fut = executor.submit(_run_one, next_file)
                    in_flight[fut] = next_folder
                    active_dir_counts[next_folder] = active_dir_counts.get(next_folder, 0) + 1

            _submit_available()
            if in_flight:
                _update_live_line()

            while in_flight:
                done_futures, _ = wait(in_flight, return_when=FIRST_COMPLETED)
                for fut in done_futures:
                    folder_key = in_flight.pop(fut)
                    remaining_active = active_dir_counts.get(folder_key, 1) - 1
                    if remaining_active <= 0:
                        active_dir_counts.pop(folder_key, None)
                    else:
                        active_dir_counts[folder_key] = remaining_active

                    _submit_available()

                    res = fut.result()
                    if res is None:
                        continue
                    _handle_result(folder_key, res)

                if in_flight:
                    _update_live_line()
    except KeyboardInterrupt:
        interrupted = True
        stop_event.set()
        live.clear()
        logger.warning("\nInterrupted by user; stopping remaining tasks.")
    finally:
        live.clear()
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)

    elapsed = time.monotonic() - started_at
    converted = [r for r in results if r.status in ("converted", "would_convert")]
    skipped = [r for r in results if r.status == "skipped"]
    failed = [r for r in results if r.status == "failed"]

    folder_stats = summarize_by_folder(results, source_root, top_level=False)
    if is_dir_run and any("/" in item.folder for item in folder_stats):
        top_stats = summarize_by_folder(results, source_root, top_level=True)
        logger.info("")
        for table_line in format_folder_table(
            "Daily / Top-Level Summary", top_stats, dry_run=args.dry_run
        ):
            logger.info("%s", table_line)

    src_conv_bytes = sum(r.source_bytes for r in converted)
    out_conv_bytes = sum(r.output_bytes for r in converted)
    saved_conv_bytes = src_conv_bytes - out_conv_bytes
    saved_conv_pct = (saved_conv_bytes / src_conv_bytes * 100.0) if src_conv_bytes > 0 else 0.0

    src_all_bytes = sum(r.source_bytes for r in results)
    out_all_bytes = sum(r.output_bytes for r in results)
    saved_all_bytes = src_all_bytes - out_all_bytes
    saved_all_pct = (saved_all_bytes / src_all_bytes * 100.0) if src_all_bytes > 0 else 0.0

    action_label = "planned" if args.dry_run else "converted"
    size_label = "Estimated" if args.dry_run else "Converted"
    logger.info("")
    logger.info("Final Summary")
    logger.info(
        "  %-10s: %d %s, %d skipped, %d failed (elapsed %.1fs)",
        "Files",
        len(converted),
        action_label,
        len(skipped),
        len(failed),
        elapsed,
    )
    if converted:
        logger.info(
            "  %-10s: %s -> %s (saved %s / %.1f%%)",
            size_label,
            format_bytes(src_conv_bytes),
            format_bytes(out_conv_bytes),
            format_bytes(saved_conv_bytes),
            saved_conv_pct,
        )
    if results and (skipped or failed):
        logger.info(
            "  %-10s: %s -> %s (saved %s / %.1f%%)",
            "Total",
            format_bytes(src_all_bytes),
            format_bytes(out_all_bytes),
            format_bytes(saved_all_bytes),
            saved_all_pct,
        )

    if interrupted:
        return 130
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

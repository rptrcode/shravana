import io
import os
import subprocess
import threading
from pathlib import Path

import pytest

from scripts import reencode_archive as ra


def test_parse_bitrate_kbps_valid_and_invalid():
    assert ra.parse_bitrate_kbps("64k") == ("64k", 64)
    assert ra.parse_bitrate_kbps("96K") == ("96k", 96)
    assert ra.parse_bitrate_kbps("80") == ("80k", 80)

    for bad in ("", "0k", "4k", "512k", "abc", "64kbps", "-64k"):
        with pytest.raises(ValueError):
            ra.parse_bitrate_kbps(bad)


def test_discover_mp3_files_filters_and_limit(tmp_path):
    f1 = tmp_path / "131226" / "AIR_Mysuru" / "0600_131226.mp3"
    f2 = tmp_path / "131226" / "VB_Kannada" / "0615_131226.mp3"
    f3 = tmp_path / "141226" / "AIR_Mysuru" / "0600_141226.mp3"
    tmp_leftover = tmp_path / "141226" / "AIR_Mysuru" / "0600_141226.123.reencode.tmp.mp3"
    non_mp3 = tmp_path / "141226" / "AIR_Mysuru" / "notes.txt"

    for path in (f1, f2, f3, tmp_leftover, non_mp3):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"data")

    assert ra.discover_mp3_files(tmp_path) == [f1, f2, f3]
    assert ra.discover_mp3_files(tmp_path, dates=["141226"]) == [f3]
    assert ra.discover_mp3_files(tmp_path, stations=["air_mysuru"]) == [f1, f3]
    assert ra.discover_mp3_files(tmp_path, stations=["AIR_Mysuru"], limit=1) == [f1]
    assert ra.discover_mp3_files(f2) == [f2]


def test_resolve_destination(tmp_path):
    src_dir = tmp_path / "archive"
    mp3 = src_dir / "141226" / "AIR_Mysuru" / "0600_141226.mp3"
    mp3.parent.mkdir(parents=True)
    mp3.write_bytes(b"abc")
    out_dir = tmp_path / "out"

    assert ra.resolve_destination(src_dir, mp3, out_dir, in_place=False) == (
        out_dir / "141226" / "AIR_Mysuru" / "0600_141226.mp3"
    )
    assert ra.resolve_destination(mp3, mp3, out_dir, in_place=False) == out_dir / mp3.name
    assert ra.resolve_destination(src_dir, mp3, None, in_place=True) == mp3


def test_process_single_file_skips_already_optimized_and_recent(tmp_path, monkeypatch):
    mp3 = tmp_path / "clip.mp3"
    mp3.write_bytes(b"x" * 1000)

    # Too recent
    res_recent = ra.process_single_file(
        mp3,
        mp3,
        ffmpeg_bin="ffmpeg",
        ffprobe_bin="ffprobe",
        bitrate_arg="64k",
        target_kbps=64,
        tolerance_kbps=8,
        min_age_seconds=120,
        duration_tolerance_sec=2.0,
        in_place=True,
        dry_run=False,
        force=False,
        now_ts=mp3.stat().st_mtime + 10,
    )
    assert res_recent.status == "skipped"
    assert "modified within" in res_recent.reason

    # Already <= 64 + 8 kbps
    monkeypatch.setattr(
        ra,
        "probe_audio",
        lambda _bin, _path: ra.AudioInfo(bitrate_kbps=68.0, duration_sec=60.0, codec_name="mp3"),
    )
    res_low = ra.process_single_file(
        mp3,
        mp3,
        ffmpeg_bin="ffmpeg",
        ffprobe_bin="ffprobe",
        bitrate_arg="64k",
        target_kbps=64,
        tolerance_kbps=8,
        min_age_seconds=0,
        duration_tolerance_sec=2.0,
        in_place=True,
        dry_run=False,
        force=False,
    )
    assert res_low.status == "skipped"
    assert "already 68k" in res_low.reason


def test_process_single_file_dry_run_estimates_savings(tmp_path, monkeypatch):
    mp3 = tmp_path / "clip.mp3"
    mp3.write_bytes(b"x" * 2_400_000)

    monkeypatch.setattr(
        ra,
        "probe_audio",
        lambda _bin, _path: ra.AudioInfo(bitrate_kbps=192.0, duration_sec=100.0, codec_name="mp3"),
    )
    res = ra.process_single_file(
        mp3,
        None,
        ffmpeg_bin="ffmpeg",
        ffprobe_bin="ffprobe",
        bitrate_arg="64k",
        target_kbps=64,
        tolerance_kbps=8,
        min_age_seconds=0,
        duration_tolerance_sec=2.0,
        in_place=False,
        dry_run=True,
        force=False,
    )
    assert res.status == "would_convert"
    assert res.source_bytes == 2_400_000
    assert res.output_bytes == 800_000


def test_process_single_file_in_place_replaces_and_preserves_mtime(tmp_path, monkeypatch):
    mp3 = tmp_path / "0600_141226.mp3"
    mp3.write_bytes(b"A" * 3000)
    original_mtime = 1_700_000_000.0
    os.utime(mp3, (original_mtime, original_mtime))

    def fake_probe(_bin, path):
        if path == mp3:
            return ra.AudioInfo(bitrate_kbps=192.0, duration_sec=900.0, codec_name="mp3")
        return ra.AudioInfo(bitrate_kbps=64.0, duration_sec=899.8, codec_name="mp3")

    def fake_run(cmd, **_kwargs):
        out_path = Path(cmd[-1])
        out_path.write_bytes(b"B" * 1000)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ra, "probe_audio", fake_probe)
    monkeypatch.setattr(ra.subprocess, "run", fake_run)

    res = ra.process_single_file(
        mp3,
        mp3,
        ffmpeg_bin="ffmpeg",
        ffprobe_bin="ffprobe",
        bitrate_arg="64k",
        target_kbps=64,
        tolerance_kbps=8,
        min_age_seconds=120,
        duration_tolerance_sec=2.0,
        in_place=True,
        dry_run=False,
        force=False,
        now_ts=original_mtime + 500,
    )
    assert res.status == "converted"
    assert res.source_bytes == 3000
    assert res.output_bytes == 1000
    assert mp3.read_bytes() == b"B" * 1000
    assert int(mp3.stat().st_mtime) == int(original_mtime)
    assert list(tmp_path.glob(f"*{ra.TEMP_SUFFIX}")) == []


def test_process_single_file_rolls_back_on_duration_mismatch(tmp_path, monkeypatch):
    mp3 = tmp_path / "0600_141226.mp3"
    mp3.write_bytes(b"ORIGINAL")

    def fake_probe(_bin, path):
        if path == mp3:
            return ra.AudioInfo(bitrate_kbps=192.0, duration_sec=900.0, codec_name="mp3")
        return ra.AudioInfo(bitrate_kbps=64.0, duration_sec=120.0, codec_name="mp3")

    def fake_run(cmd, **_kwargs):
        Path(cmd[-1]).write_bytes(b"TRUNCATED")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ra, "probe_audio", fake_probe)
    monkeypatch.setattr(ra.subprocess, "run", fake_run)

    res = ra.process_single_file(
        mp3,
        mp3,
        ffmpeg_bin="ffmpeg",
        ffprobe_bin="ffprobe",
        bitrate_arg="64k",
        target_kbps=64,
        tolerance_kbps=8,
        min_age_seconds=0,
        duration_tolerance_sec=2.0,
        in_place=True,
        dry_run=False,
        force=False,
    )
    assert res.status == "failed"
    assert "duration mismatch" in res.reason
    assert mp3.read_bytes() == b"ORIGINAL"
    assert list(tmp_path.glob(f"*{ra.TEMP_SUFFIX}")) == []


def test_process_single_file_output_dir_leaves_original_and_skips_existing(tmp_path, monkeypatch):
    src = tmp_path / "src" / "clip.mp3"
    dst = tmp_path / "out" / "clip.mp3"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"SOURCE_DATA")

    monkeypatch.setattr(
        ra,
        "probe_audio",
        lambda _bin, path: ra.AudioInfo(
            bitrate_kbps=192.0 if path == src else 64.0,
            duration_sec=60.0,
            codec_name="mp3",
        ),
    )

    def fake_run(cmd, **_kwargs):
        Path(cmd[-1]).write_bytes(b"SMALL")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ra.subprocess, "run", fake_run)

    res1 = ra.process_single_file(
        src,
        dst,
        ffmpeg_bin="ffmpeg",
        ffprobe_bin="ffprobe",
        bitrate_arg="64k",
        target_kbps=64,
        tolerance_kbps=8,
        min_age_seconds=0,
        duration_tolerance_sec=2.0,
        in_place=False,
        dry_run=False,
        force=False,
    )
    assert res1.status == "converted"
    assert src.read_bytes() == b"SOURCE_DATA"
    assert dst.read_bytes() == b"SMALL"

    res2 = ra.process_single_file(
        src,
        dst,
        ffmpeg_bin="ffmpeg",
        ffprobe_bin="ffprobe",
        bitrate_arg="64k",
        target_kbps=64,
        tolerance_kbps=8,
        min_age_seconds=0,
        duration_tolerance_sec=2.0,
        in_place=False,
        dry_run=False,
        force=False,
    )
    assert res2.status == "skipped"
    assert res2.reason == "output already exists"


def test_main_requires_mode_and_runs_dry_run(tmp_path, monkeypatch):
    mp3 = tmp_path / "141226" / "AIR_Mysuru" / "0600_141226.mp3"
    mp3.parent.mkdir(parents=True)
    mp3.write_bytes(b"0" * 1000)

    with pytest.raises(SystemExit) as exc:
        ra.main([str(tmp_path)])
    assert exc.value.code == 2

    monkeypatch.setattr(ra.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        ra,
        "probe_audio",
        lambda _bin, _path: ra.AudioInfo(bitrate_kbps=192.0, duration_sec=60.0, codec_name="mp3"),
    )
    assert ra.main([str(tmp_path), "--dry-run", "--bitrate", "64k", "--workers", "1"]) == 0
    assert ra.main([str(tmp_path), "--output-dir", str(tmp_path)]) == 1


def test_summarize_by_folder_and_top_level_rollup(tmp_path):
    f1 = tmp_path / "131226" / "AIR_Mysuru" / "0600_131226.mp3"
    f2 = tmp_path / "131226" / "AIR_Mysuru" / "0615_131226.mp3"
    f3 = tmp_path / "131226" / "VB_Kannada" / "0600_131226.mp3"
    f4 = tmp_path / "141226" / "AIR_Mysuru" / "0600_141226.mp3"

    results = [
        ra.FileResult(f1, f1, "converted", "ok", 3000, 1000, 192.0, 64.0),
        ra.FileResult(f2, f2, "skipped", "already 64k", 1000, 1000, 64.0, 64.0),
        ra.FileResult(f3, f3, "converted", "ok", 6000, 2000, 192.0, 64.0),
        ra.FileResult(f4, f4, "failed", "ffmpeg failed", 2000, 2000, 192.0, None),
    ]

    per_folder = ra.summarize_by_folder(results, tmp_path, top_level=False)
    assert [s.folder for s in per_folder] == [
        "131226/AIR_Mysuru",
        "131226/VB_Kannada",
        "141226/AIR_Mysuru",
    ]
    assert per_folder[0].converted == 1
    assert per_folder[0].skipped == 1
    assert per_folder[0].source_bytes == 4000
    assert per_folder[0].output_bytes == 2000
    assert per_folder[0].saved_bytes == 2000
    assert per_folder[0].saved_pct == pytest.approx(50.0)

    top_level = ra.summarize_by_folder(results, tmp_path, top_level=True)
    assert [s.folder for s in top_level] == ["131226", "141226"]
    assert top_level[0].converted == 2
    assert top_level[0].skipped == 1
    assert top_level[0].saved_bytes == 6000
    assert top_level[1].failed == 1
    assert top_level[1].saved_bytes == 0

    table = ra.format_folder_table("Per-folder summary", per_folder, dry_run=False)
    assert table[0] == "Per-folder summary"
    assert "Conv" in table[1]
    assert any("131226/AIR_Mysuru" in line for line in table)


def test_group_files_by_directory_orders_directories(tmp_path):
    f1 = tmp_path / "141226" / "VB_Kannada" / "0600_141226.mp3"
    f2 = tmp_path / "131226" / "AIR_Mysuru" / "0600_131226.mp3"
    f3 = tmp_path / "131226" / "AIR_Mysuru" / "0615_131226.mp3"
    for path in (f1, f2, f3):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"0")

    grouped = ra.group_files_by_directory([f1, f2, f3], tmp_path)
    assert [key for key, _ in grouped] == ["131226/AIR_Mysuru", "141226/VB_Kannada"]
    assert grouped[0][1] == [f2, f3]
    assert grouped[1][1] == [f1]


def test_main_prints_clean_directory_summaries_without_per_file_spam(tmp_path, monkeypatch, capsys):
    f1 = tmp_path / "131226" / "AIR_Mysuru" / "0600_131226.mp3"
    f2 = tmp_path / "131226" / "AIR_Mysuru" / "0615_131226.mp3"
    f3 = tmp_path / "131226" / "VB_Kannada" / "0600_131226.mp3"
    for path in (f1, f2, f3):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"0" * 3_000_000)

    monkeypatch.setattr(ra.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        ra,
        "probe_audio",
        lambda _bin, _path: ra.AudioInfo(bitrate_kbps=192.0, duration_sec=125.0, codec_name="mp3"),
    )

    rc = ra.main([str(tmp_path), "--dry-run", "--bitrate", "64k", "--workers", "1"])
    assert rc == 0
    out = capsys.readouterr().out
    # Per-file names are omitted in default directory mode
    assert "0600_131226.mp3" not in out
    assert "0615_131226.mp3" not in out
    # Per-directory rows appear in order before Daily/Top-Level and Final Summary
    idx_dir1 = out.index("131226/AIR_Mysuru")
    idx_dir2 = out.index("131226/VB_Kannada")
    idx_daily = out.index("Daily / Top-Level Summary")
    idx_final = out.index("Final Summary")
    assert idx_dir1 < idx_dir2 < idx_daily < idx_final


def test_main_verbose_shows_per_file_lines_and_directory_summary(tmp_path, monkeypatch, capsys):
    f1 = tmp_path / "131226" / "AIR_Mysuru" / "0600_131226.mp3"
    f1.parent.mkdir(parents=True)
    f1.write_bytes(b"0" * 3_000_000)

    monkeypatch.setattr(ra.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        ra,
        "probe_audio",
        lambda _bin, _path: ra.AudioInfo(bitrate_kbps=192.0, duration_sec=125.0, codec_name="mp3"),
    )

    rc = ra.main([str(tmp_path), "--dry-run", "--bitrate", "64k", "--workers", "1", "-v"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "0600_131226.mp3" in out
    assert "Summary [131226/AIR_Mysuru]:" in out
    assert "Final Summary" in out


def test_live_line_tty_updates_clips_and_clears(monkeypatch):
    buf = io.StringIO()
    live = ra.LiveLine(stream=buf, enabled=True)
    monkeypatch.setattr(ra.shutil, "get_terminal_size", lambda _fallback: os.terminal_size((20, 24)))

    live.update("1234567890123456789012345")
    live.clear()
    live.clear()  # second clear is a no-op

    written = buf.getvalue()
    assert written == "\r\x1b[K1234567890123456789\r\x1b[K"

    buf_off = io.StringIO()
    live_off = ra.LiveLine(stream=buf_off, enabled=False)
    live_off.update("ignored")
    live_off.clear()
    assert buf_off.getvalue() == ""


def test_main_in_place_tty_progress_and_clean_log_file(tmp_path, monkeypatch):
    f1 = tmp_path / "131226" / "AIR_Mysuru" / "0600_131226.mp3"
    f2 = tmp_path / "131226" / "AIR_Mysuru" / "0615_131226.mp3"
    for path in (f1, f2):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"0" * 3_000_000)

    log_file = tmp_path / "run.log"

    class FakeTTY(io.StringIO):
        def isatty(self):
            return True

    fake_stdout = FakeTTY()
    monkeypatch.setattr(ra.sys, "stdout", fake_stdout)
    monkeypatch.setattr(ra.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        ra,
        "probe_audio",
        lambda _bin, _path: ra.AudioInfo(bitrate_kbps=192.0, duration_sec=125.0, codec_name="mp3"),
    )

    rc = ra.main(
        [
            str(tmp_path),
            "--dry-run",
            "--bitrate",
            "64k",
            "--workers",
            "1",
            "--log-file",
            str(log_file),
        ]
    )
    assert rc == 0

    tty_out = fake_stdout.getvalue()
    assert "\r\x1b[K" in tty_out
    assert "1/2 ( 50%)" in tty_out
    assert "131226/AIR_Mysuru" in tty_out

    log_text = log_file.read_text(encoding="utf-8")
    assert "\x1b" not in log_text
    assert "\r" not in log_text
    assert "131226/AIR_Mysuru" in log_text
    assert "Final Summary" in log_text


def test_workers_run_continuously_across_directories(tmp_path, monkeypatch, capsys):
    files = [
        tmp_path / "131226" / "AIR_Mysuru" / "0600_131226.mp3",
        tmp_path / "131226" / "AIR_Mysuru" / "0615_131226.mp3",
        tmp_path / "131226" / "VB_Kannada" / "0600_131226.mp3",
        tmp_path / "131226" / "VB_Kannada" / "0615_131226.mp3",
    ]
    for path in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"0" * 3_000_000)

    # All 4 files (2 from each folder) must run concurrently to pass this barrier
    barrier = threading.Barrier(4, timeout=5.0)

    def barrier_probe(_bin, _path):
        barrier.wait()
        return ra.AudioInfo(bitrate_kbps=192.0, duration_sec=125.0, codec_name="mp3")

    monkeypatch.setattr(ra.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(ra, "probe_audio", barrier_probe)

    rc = ra.main([str(tmp_path), "--dry-run", "--bitrate", "64k", "--workers", "4"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "131226/AIR_Mysuru" in out
    assert "131226/VB_Kannada" in out
    assert "Daily / Top-Level Summary" in out
    assert "Final Summary" in out

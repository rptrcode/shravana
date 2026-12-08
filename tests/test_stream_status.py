from types import SimpleNamespace

from shravana_service import (
    count_recorded_files,
    initialize_recording_file_count,
    print_stream_status,
)


def test_count_recorded_files_counts_only_files_added_during_run(tmp_path):
    (tmp_path / "281126" / "StationA").mkdir(parents=True)
    (tmp_path / "291126" / "StationA").mkdir(parents=True)
    (tmp_path / "291126" / "StationB").mkdir(parents=True)
    (tmp_path / "281126" / "StationA" / "2300_281126.mp3").touch()
    (tmp_path / "291126" / "StationA" / "0000_291126.mp3").touch()
    (tmp_path / "291126" / "StationA" / "notes.txt").touch()
    (tmp_path / "291126" / "StationB" / "0000_291126.mp3").touch()
    (tmp_path / "unrelated.mp3").touch()

    status = {}
    initialize_recording_file_count("StationA", status, tmp_path)
    assert count_recorded_files("StationA", status, tmp_path) == 0

    new_file = tmp_path / "291126" / "StationA" / "0015_291126.mp3"
    new_file.touch()
    assert count_recorded_files("StationA", status, tmp_path) == 1

    new_file.unlink()
    assert count_recorded_files("StationA", status, tmp_path) == 1


def test_count_recorded_files_returns_zero_for_missing_output_dir(tmp_path):
    status = {}
    missing_dir = tmp_path / "missing"
    initialize_recording_file_count("StationA", status, missing_dir)
    assert count_recorded_files("StationA", status, missing_dir) == 0


def test_status_line_includes_per_stream_file_count(tmp_path, monkeypatch, capsys):
    (tmp_path / "281126" / "StationA").mkdir(parents=True)
    (tmp_path / "281126" / "StationA" / "2300_281126.mp3").touch()
    (tmp_path / "281126" / "StationA" / "2315_281126.mp3").touch()
    monkeypatch.setattr("shravana_service.BASE_OUTPUT_DIR", str(tmp_path), raising=False)
    status = {
        "process": None,
        "url": "OK",
        "next_time": None,
        "next_action": "paused",
        "stopped_reason": "Configured pause",
    }
    initialize_recording_file_count("StationA", status)
    monkeypatch.setattr("shravana_service.STREAM_STATUS", {"StationA": status})
    print_stream_status()

    output = capsys.readouterr().out
    assert "Files" in output
    assert "StationA" in output
    assert "StationA      0  OK" in output


def test_status_counts_currently_open_segment_file(tmp_path, monkeypatch, capsys):
    stream_dir = tmp_path / "281126" / "StationA"
    stream_dir.mkdir(parents=True)
    monkeypatch.setattr("shravana_service.BASE_OUTPUT_DIR", str(tmp_path), raising=False)
    status = {
        "process": SimpleNamespace(poll=lambda: None, pid=123),
        "url": "OK",
        "next_time": None,
        "next_action": "url_capture",
        "stopped_reason": "",
    }
    initialize_recording_file_count("StationA", status)
    monkeypatch.setattr("shravana_service.STREAM_STATUS", {"StationA": status})
    active_segment = stream_dir / "2315_281126.mp3"
    active_segment.touch()
    print_stream_status()

    output = capsys.readouterr().out
    assert "StationA      1  OK         ACTIVE" in output

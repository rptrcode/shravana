from datetime import datetime

import pytest

from shravana_service import get_current_pause_state, parse_pause_intervals


def test_parse_pause_intervals():
    intervals = parse_pause_intervals(["0800:0830", "2315:0550"])

    assert intervals == [
        ((8, 0), (8, 30), "0800:0830"),
        ((23, 15), (5, 50), "2315:0550"),
    ]


def test_invalid_pause_interval_exits_with_error(capsys):
    with pytest.raises(SystemExit):
        parse_pause_intervals(["2560:2700"], "Example")

    assert "Invalid pause_time" in capsys.readouterr().out


def test_same_day_pause_includes_start_and_excludes_end():
    interval = parse_pause_intervals(["0800:0830"])

    at_start = get_current_pause_state(datetime(2026, 1, 2, 8, 0), interval)
    at_end = get_current_pause_state(datetime(2026, 1, 2, 8, 30), interval)

    assert at_start[0] is True
    assert at_start[2] == "0800:0830"
    assert at_start[3] == datetime(2026, 1, 2, 8, 30)
    assert at_end == (False, 0.0, None, None)


@pytest.mark.parametrize(
    ("now", "expected_end"),
    [
        (datetime(2026, 1, 2, 23, 30), datetime(2026, 1, 3, 5, 50)),
        (datetime(2026, 1, 3, 5, 30), datetime(2026, 1, 3, 5, 50)),
    ],
)
def test_overnight_pause(now, expected_end):
    interval = parse_pause_intervals(["2315:0550"])

    is_paused, _, raw_interval, end_time = get_current_pause_state(now, interval)

    assert is_paused is True
    assert raw_interval == "2315:0550"
    assert end_time == expected_end


def test_overnight_pause_excludes_end_time():
    interval = parse_pause_intervals(["2315:0550"])

    state = get_current_pause_state(datetime(2026, 1, 3, 5, 50), interval)

    assert state == (False, 0.0, None, None)

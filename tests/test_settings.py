import json
from pathlib import Path

import pytest

from settings import ConfigurationError, load_config, validate_config

ROOT = Path(__file__).resolve().parents[1]


def example_config():
    return json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))


def test_example_config_is_valid():
    config = load_config(ROOT / "config.example.json")

    assert config["capture_interval_minutes"] == 15
    assert config["url_refresh_interval_hours"] == 3
    assert config["url_capture_gap_seconds"] == 120
    assert "audio_bitrate" not in config
    assert config["streams"]


def test_optional_settings_use_defaults():
    config = example_config()
    del config["url_refresh_interval_hours"]
    del config["url_capture_gap_seconds"]

    validated = validate_config(config)

    assert validated["url_refresh_interval_hours"] == 3
    assert validated["url_capture_gap_seconds"] == 120


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("capture_interval_minutes", 7, "must be a positive integer that divides 60"),
        ("segment_time_seconds", 60, "must equal 'capture_interval_minutes'"),
        ("capture_retries", -1, "must be a non-negative integer"),
        ("url_capture_gap_seconds", 0, "must be a positive integer"),
        ("streams", {}, "must be a list"),
        ("streams", [], "must contain at least one stream"),
    ],
)
def test_invalid_settings_are_rejected(key, value, message):
    config = example_config()
    config[key] = value

    with pytest.raises(ConfigurationError, match=message):
        validate_config(config)


def test_missing_required_setting_is_reported():
    config = example_config()
    del config["cdp_url"]

    with pytest.raises(ConfigurationError, match="cdp_url"):
        validate_config(config)


def test_non_object_settings_are_rejected():
    with pytest.raises(ConfigurationError, match="must contain a JSON object"):
        validate_config([])


def test_invalid_json_file_is_reported(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text("{", encoding="utf-8")

    with pytest.raises(ConfigurationError, match="Failed to parse"):
        load_config(config_path)


def test_missing_config_file_is_reported(tmp_path):
    with pytest.raises(ConfigurationError, match="Could not read configuration"):
        load_config(tmp_path / "missing.json")

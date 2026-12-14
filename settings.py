"""Load and validate scraper settings from JSON files."""

import json


class ConfigurationError(ValueError):
    """Raised when a settings file is missing, invalid, or incomplete."""


REQUIRED_KEYS = {
    "cdp_url",
    "output_dir",
    "segment_time_seconds",
    "capture_interval_minutes",
    "capture_retries",
    "capture_retry_delay_seconds",
    "page_navigation_timeout_ms",
    "play_button_timeout_ms",
    "status_refresh_seconds",
    "loglevel",
    "capture_timeout",
    "streams",
}


def load_config(path):
    """Read a JSON settings file, apply optional defaults, and validate its values."""
    try:
        with open(path, "r", encoding="utf-8") as settings_file:
            config = json.load(settings_file)
    except OSError as error:
        raise ConfigurationError(
            f"Could not read configuration file '{path}': {error}"
        ) from error
    except json.JSONDecodeError as error:
        raise ConfigurationError(
            f"Failed to parse '{path}': {error}"
        ) from error

    return validate_config(config, path)


def validate_config(config, source="configuration"):
    """Validate required settings and return them with optional defaults applied."""
    if not isinstance(config, dict):
        raise ConfigurationError(f"'{source}' must contain a JSON object.")

    missing_keys = sorted(REQUIRED_KEYS - config.keys())
    if missing_keys:
        raise ConfigurationError(
            f"Missing required configuration keys in '{source}': "
            f"{', '.join(missing_keys)}."
        )

    normalized = dict(config)
    normalized.setdefault("url_refresh_interval_hours", 3)
    normalized.setdefault("url_capture_gap_seconds", 120)

    capture_interval = normalized["capture_interval_minutes"]
    if (
        type(capture_interval) is not int
        or capture_interval <= 0
        or 60 % capture_interval != 0
    ):
        raise ConfigurationError(
            "'capture_interval_minutes' must be a positive integer that divides 60."
        )

    segment_time = normalized["segment_time_seconds"]
    if type(segment_time) is not int or segment_time <= 0:
        raise ConfigurationError(
            "'segment_time_seconds' must be a positive integer."
        )
    if segment_time != capture_interval * 60:
        raise ConfigurationError(
            "'segment_time_seconds' must equal 'capture_interval_minutes' "
            "multiplied by 60."
        )

    retries = normalized["capture_retries"]
    if type(retries) is not int or retries < 0:
        raise ConfigurationError("'capture_retries' must be a non-negative integer.")

    for key in (
        "capture_retry_delay_seconds",
        "page_navigation_timeout_ms",
        "play_button_timeout_ms",
        "status_refresh_seconds",
        "url_refresh_interval_hours",
        "url_capture_gap_seconds",
    ):
        value = normalized[key]
        if type(value) is not int or value <= 0:
            raise ConfigurationError(f"'{key}' must be a positive integer.")

    if not isinstance(normalized["streams"], list):
        raise ConfigurationError("'streams' must be a list.")
    if not normalized["streams"]:
        raise ConfigurationError("'streams' must contain at least one stream.")

    return normalized

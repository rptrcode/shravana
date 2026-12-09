# ಶ್ರವಣ (Shravana)

Capture radio stream URLs from station web pages and record the streams as
wall-clock-aligned MP3 segments using FFmpeg.

## Table of contents

- [Features](#features)
- [Screenshots](#screenshots)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Recording and recovery behavior](#recording-and-recovery-behavior)
- [Console status and logs](#console-status-and-logs)
- [Shutdown and service management](#shutdown-and-service-management)
- [Development checks](#development-checks)
- [Code flow](#code-flow)
- [Implementation reference](#implementation-reference)
- [Enhancement roadmap](./ENHANCEMENTS.md)

## Features

- Captures each stream URL in a dedicated browser tab through Chromium's
  Chrome DevTools Protocol (CDP) endpoint.
- Starts recording after a stream's first URL is captured. URL captures are
  serialized across all streams, with a configurable delay after each capture
  finishes before another begins.
- Refreshes each stream URL on its own schedule. A successful capture schedules
  that stream's next refresh relative to the capture time.
- Compares the complete URLs, including query strings. If a refreshed URL is
  unchanged, its current FFmpeg process continues. If it differs, the old
  process is stopped and recording switches to the new URL immediately.
- Keeps an active FFmpeg process running if a scheduled URL refresh fails.
  Failed captures are retried; an unexpected FFmpeg exit triggers a fresh URL
  capture and recovery attempt.
- Supports per-stream daily pause windows, including windows crossing
  midnight. Recording and URL capture pause during the configured window; a
  fresh URL is captured before recording resumes.
- Splits output at local wall-clock interval boundaries. With the example
  configuration, segments align to `:00`, `:15`, `:30`, and `:45`.
- Checks for a same-name output file before starting a recording. If that
  minute's file already exists, it waits until the next minute and checks
  again. This avoids overwriting existing output; it does not add a delay when
  there is no collision.
- Prints a status table at startup and at the configured interval, including
  URL state, FFmpeg state and PID, next scheduled action/time, and stopped
  reason.
- Runs FFmpeg with terminal input disabled so it cannot change console echo or
  consume keystrokes intended for the shell.
- Emits lifecycle events such as `url_capture`, `stream_record_started`, and
  `stream_recording_stopped`. Captured stream URLs are not printed.
- Runs the scraper and Chromium as separate systemd services, with CDP bound
  to the local machine.
- Stops worker tasks and their FFmpeg processes on systemd service stop or
  system shutdown.

Recording starts, URL switches, pauses, shutdowns, and process failures can
produce a shorter segment than the configured interval. FFmpeg segments remain
aligned to local clock boundaries.

## Screenshots

The status table shows recording streams and the number of MP3 files created
during the current service run:

![Active stream status table](docs/images/stream-status-active.png)

Streams inside configured pause windows show as waiting, with FFmpeg stopped
and the pause reason displayed:

![Paused stream status table](docs/images/stream-status-paused.png)

## Requirements

- Linux with systemd. The installer supports Ubuntu x86-64 and ARM64 (Ampere);
  Oracle Linux on OCI Ampere can be used when a compatible Chromium binary is
  available.
- Python 3.9 or later.
- The `playwright` Python package.
- Chrome or Chromium installed on the host. The installer checks for an
  executable but does not install browser packages.
- `ffmpeg` (with the `libmp3lame` encoder) available on `PATH`.
- A station page with a visible player control matching `#play_pause_button`
  that causes an `.m3u8` request when clicked.

## Installation

Create a local configuration from the tracked example and install the scraper
dependencies:

```bash
cp config.example.json config.json
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Edit `config.json` for the local CDP endpoint, output location, station pages,
and pause schedules. The installer starts a Chromium service itself, so no
separately managed CDP process is required. Install Chrome or Chromium first;
if its executable is not on `PATH`, provide its path with `--browser-binary`.

The application reads `config.json` from its current working directory.
`config.json` is intentionally ignored by Git. Keep private station lists,
local schedules, credentials, and temporary authorization tokens in the local
file; do not commit them.

### Install Chromium

The service installer uses an existing Chrome or Chromium executable; it does
not install browser packages. The browser service binds its CDP endpoint to
loopback, so do not expose the CDP port publicly.

#### Oracle Linux on OCI Ampere

Confirm the VM architecture and check the enabled DNF repositories for an
ARM64 Chromium package:

```bash
uname -m
sudo dnf makecache
dnf search chromium
```

Package availability and names vary by Oracle Linux release and enabled
repositories. If a trusted repository provides Chromium, install the package
name shown by `dnf search`; do not install Google Chrome's x86-64 RPM on an
Ampere VM. Verify the installed executable:

```bash
CHROMIUM_BIN="$(command -v chromium || command -v chromium-browser)"
"$CHROMIUM_BIN" --version
```

If the installer does not find it automatically, pass its path with
`--browser-binary "$CHROMIUM_BIN"` when running the installer. If no compatible
package is available from a trusted source, Oracle Linux is not listed as a
Playwright-supported Linux distribution; a Playwright-downloaded browser there
may require additional system libraries and is not guaranteed to work.

#### Ubuntu ARM64

Ubuntu's `chromium-browser` package on current releases is a transition to the
Snap-packaged Chromium. Install it through Ubuntu's configured repositories
and verify the executable:

```bash
sudo apt update
sudo apt install -y chromium-browser
CHROMIUM_BIN="$(command -v chromium || command -v chromium-browser)"
"$CHROMIUM_BIN" --version
```

Alternatively, Playwright supports Linux ARM64 on Debian and Ubuntu and can
install its Chromium build into the current user's cache:

```bash
.venv/bin/python -m playwright install chromium
CHROMIUM_BIN="$(
  .venv/bin/python -c 'from playwright.sync_api import sync_playwright; p = sync_playwright().start(); print(p.chromium.executable_path); p.stop()'
)"
"$CHROMIUM_BIN" --version
```

Use the same account to install the browser and run the services so that the
service account can access the downloaded browser.

### Install the systemd services

Run the installer without options to validate the setup:

```bash
python3 scripts/install_service.py
```

Validation checks the Linux account, configuration, virtual environment,
Chrome/Chromium executable, and service templates without installing or
starting anything. To make system changes, choose an explicit action:

```bash
python3 scripts/install_service.py --install
python3 scripts/install_service.py --enable
python3 scripts/install_service.py --start
```

- `--install` installs both system units without enabling or starting them.
- `--enable` installs both units and enables them at boot, without starting
  them now.
- `--start` installs and enables both units, starts Chromium first, then starts
  the scraper.

The browser service uses the port from `cdp_url`, binds CDP to `127.0.0.1`,
and stores its profile under the service account's
`~/.cache/shravana/chromium-profile`. When using this installer, `cdp_url`
must be an HTTP endpoint on `localhost` or `127.0.0.1` with an explicit port.

The installer uses `sudo` to install system units. The service account
defaults to the current account; use `--user ACCOUNT` to select another account
and `--project-dir PATH` to select the checkout. The selected account must be
able to read the checkout, `.venv`, and `config.json`, and write to the
configured recording directory. The installer's `--force` option replaces
existing scraper and browser unit templates.

To stop and remove the services for the current account, run:

```bash
python3 scripts/install_service.py --uninstall
```

This stops and disables both services, removes both installed system-wide unit
templates, and reloads systemd. It does not delete the checkout, virtual
environment, configuration, browser profile, or recordings. Run it from any
copy of the repository that contains the installer; it does not require the
project config or Chrome/Chromium to still exist. This removes the shared unit
templates, so use it when removing the scraper service from the host, not when
other accounts still depend on them.

## Configuration

The values below describe the settings in `config.example.json`. The values in
your local `config.json` take effect at startup.

| Setting | Description |
| --- | --- |
| `cdp_url` | Local Chromium CDP endpoint. When installed by the script, this must be an HTTP endpoint on `localhost` or `127.0.0.1` with an explicit port. |
| `output_dir` | Base recording directory. Relative paths are resolved from the working directory. |
| `segment_time_seconds` | FFmpeg segment duration in seconds. Must equal `capture_interval_minutes` × 60. |
| `capture_interval_minutes` | Wall-clock segment interval in minutes. Must be a positive divisor of 60. |
| `status_refresh_seconds` | Time between console status table updates. The example uses 300 seconds (5 minutes); must be a positive integer. |
| `url_refresh_interval_hours` | Time between successful URL captures for each stream. The example uses 3 hours. |
| `url_capture_gap_seconds` | Minimum delay from the end of one URL capture to the start of the next capture across all streams. The example uses 120 seconds. |
| `capture_retries` | Retry-count threshold for logging that capture retries will continue. This does not cap or disable retries. |
| `capture_retry_delay_seconds` | Minimum delay before retrying a failed URL capture. The shared URL-capture gap may make the actual delay longer. |
| `page_navigation_timeout_ms` | Maximum page navigation wait in milliseconds. |
| `play_button_timeout_ms` | Maximum wait for the player button to become visible, in milliseconds. |
| `capture_timeout` | Maximum time, in seconds, to wait for an `.m3u8` request after starting playback. |
| `audio_bitrate` | MP3 audio bitrate passed to FFmpeg. |
| `loglevel` | FFmpeg log level. |
| `streams` | Stream definitions. Each entry requires `name` and `page_url`; `pause_time` is optional. |

`capture_interval_minutes` must divide 60, and `segment_time_seconds` must be
exactly that interval in seconds. For example, 15 minutes requires
`segment_time_seconds: 900`.

Each stream's `pause_time` is a list of `HHMM:HHMM` intervals in local time.
Intervals can cross midnight; for example, `2315:0550` pauses from 23:15 until
05:50. Use an empty list when a stream has no pause windows.

## Recording and recovery behavior

Recordings are stored under:

```text
<output_dir>/<DDMMYY>/<stream_name>/<HHMM>_<DDMMYY>.mp3
```

For example, `./recordings/251126/Example_Station/1439_251126.mp3`.
Filenames do not include a per-run session ID. If the file for the current
minute already exists, the worker waits until the next minute boundary and
checks the candidate filename again. Otherwise it starts recording without
waiting for a minute or segment boundary.

URL captures run one at a time across streams. The configured capture gap is
measured from the completion of one capture to the start of the next. A
successful capture schedules the next refresh for that stream relative to the
success time.

The full captured URL is compared exactly, including its query string. A
matching URL leaves a healthy FFmpeg process untouched. A changed URL stops
the current process and switches to the new URL immediately. A failed refresh
does not stop an otherwise healthy recording; the worker retries the capture.
If FFmpeg exits unexpectedly, the worker requests a fresh URL and attempts to
restart recording as soon as the shared capture scheduler allows.

During a configured pause, any running FFmpeg process is stopped and pending
URL capture operations are suspended or cancelled. When the pause ends, the
worker captures a fresh URL before restarting FFmpeg.

## Console status and logs

The status table prints once at startup and then every `status_refresh_seconds`
(300 seconds with the example configuration). It includes each stream's
captured-URL state, whether FFmpeg is active, its PID when active, the next
scheduled action and time, and the reason recording is stopped when
applicable. The `Files` column counts `.mp3` files created for each stream
during the current service run, including a segment FFmpeg is actively writing.
Files already present when the service starts are excluded; the count resets
when the service starts again.

Lifecycle log events include URL capture started/succeeded/failed, recording
started/stopped, delayed recording start due to a filename collision, and
worker errors. Captured `.m3u8` URLs are not written to the console logs.

## Shutdown and service management

The service instance name includes the Linux account. For example, when run as
`ubuntu`, manage it with:

```bash
sudo systemctl status shravana@"$USER".service
sudo systemctl restart shravana@"$USER".service
sudo systemctl stop shravana@"$USER".service
sudo journalctl -u shravana@"$USER".service -f
sudo systemctl status shravana-chromium@"$USER".service
sudo journalctl -u shravana-chromium@"$USER".service -f
```

The scraper runs continuously under systemd and restarts whenever it exits,
including after an otherwise clean exit. An explicit `systemctl stop` still
leaves it stopped. systemd's start-rate limit prevents an unlimited rapid
restart loop. It does not have an application-level daily stop. Stream workers
wait during their configured pause periods; browser URL capture happens only
at startup, on the configured refresh schedule, or when recovery requires a
fresh URL.

The service sends SIGTERM on stop; the scraper handles it by cancelling
workers and allowing FFmpeg cleanup to complete. systemd waits up to the
configured timeout. FFmpeg is started with terminal input disabled. The
service stays running across the day; configured per-stream pause windows stop
recording and URL capture without stopping the service.

Both Python entry points reject launches outside the matching systemd service.
This is a safeguard against accidental direct launches, not a security
boundary against root or administrators who can alter the unit.

## Development checks

GitHub Actions runs compilation, example-configuration validation, lint checks,
and tests on pushes to `main` and on pull requests. The test suite uses the
example configuration and mocked or pure-Python checks; it does not connect to
a live station, CDP browser, or FFmpeg process.

To run the same checks locally, install the development dependencies and run:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m compileall -q shravana.py shravana_service.py systemd_guard.py settings.py scripts systemd tests
.venv/bin/python -c "from settings import load_config; load_config('config.example.json')"
.venv/bin/ruff check .
.venv/bin/pytest -q
```

The `.venv` folder is local and ignored by Git. Reuse it for later checks; after
changing dependencies, run `.venv/bin/python -m pip install -r
requirements-dev.txt` again. GitHub Actions creates a fresh environment for
each run and uses pip caching to reduce download time.

## Code flow

The supported entry point is `shravana_service.py`; it runs the recording
workflow and accepts starts only from an `shravana@<user>.service` systemd
unit. `shravana.py` is retained as a fallback copy and also rejects launches
outside that service.

1. The systemd-only entry point `shravana_service.py` loads `config.json`,
   validates required settings and stream definitions, and resolves optional
   URL-refresh and capture-gap settings.
2. `main()` parses `--capture-now` and `--start-at`, rejects overlapping
   startup options or invalid times, and checks that configured streams are
   available.
3. `main()` initializes shared stream status, creates one URL-capture
   coordinator, and starts one `record_stream_worker()` task per stream.
4. Each worker waits for configured pause windows to end, requests a stream
   URL from the coordinator, and schedules URL refreshes independently.
5. `UrlCaptureCoordinator.capture()` grants one browser capture at a time,
   waits out pauses and the shared capture gap, and calls
   `capture_m3u8_for_stream()`.
6. The capture function connects through Chromium CDP, opens an isolated
   browser context, navigates to the station page, clicks
   `#play_pause_button`, and records the first `.m3u8` network request.
7. The worker compares the complete captured URL with the URL currently used
   for recording. An unchanged URL keeps FFmpeg running; a changed URL stops
   the old process and starts a new one.
8. `start_ffmpeg_recording()` launches FFmpeg with wall-clock-aligned MP3
   segments. Recording and URL state continue independently until a pause,
   process failure, or systemd stopping the service ends the run.
9. Cleanup cancels worker and status tasks, stops FFmpeg processes gracefully,
   and rejects any pending URL captures.

## Implementation reference

| Function or class | Purpose |
| --- | --- |
| `log()` | Prints timestamped, optionally stream-tagged output and flushes stdout. |
| `update_stream_status()` | Updates one stream's shared status fields. |
| `log_lifecycle_event()` | Writes structured key/value lifecycle events. |
| `print_stream_status()` | Renders the console status table once. |
| `print_stream_status_periodically()` | Reprints status at the configured refresh interval. |
| `log_ffmpeg_output()` | Forwards FFmpeg stderr lines to the stream log. |
| `UrlCaptureCoordinator` | Serializes browser captures and enforces pauses and the shared gap. |
| `capture()` | Acquires the shared capture slot and runs one coordinated URL capture. |
| `stop_accepting()` | Stops the coordinator from accepting future URL captures. |
| `get_current_hourly_dir()` | Creates and returns today's `<output_dir>/<DDMMYY>/<stream>` directory. |
| `parse_pause_intervals()` | Converts `HHMM:HHMM` strings into validated pause tuples. |
| `get_current_pause_state()` | Determines whether a time is paused and when that pause ends. |
| `wait_until_unpaused()` | Waits through one or more adjacent pause windows. |
| `await_unless_paused()` | Runs a browser operation and cancels it if a pause begins. |
| `capture_m3u8_for_stream()` | Discovers one M3U8 URL through Chromium CDP and cleans up its context. |
| `stop_ffmpeg_recording()` | Stops one FFmpeg process, drains stderr logging, and records the reason. |
| `start_ffmpeg_recording()` | Starts segmented MP3 recording for a captured M3U8 URL. |
| `record_stream_worker()` | Owns one stream's URL refresh, retry, pause, recording, and recovery loop. |
| `report_unexpected_exit()` | Handles an exited FFmpeg process and schedules URL re-capture. |
| `launch_recording()` | Checks duplicate output names and starts FFmpeg when ready. |
| `stop_for_pause()` | Stops recording and clears URL state during a pause. |
| `main()` | Initializes all tasks and services, runs them, and cleans up on exit. |

## Enhancement roadmap

Proposed future work, including a brief implementation approach for each item,
is documented in [ENHANCEMENTS.md](./ENHANCEMENTS.md).

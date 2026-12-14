"""Systemd-only entry point for recording configured radio streams with FFmpeg.

Top-level flow:
1. Load and validate config.json, including stream names, page URLs, timing, pause windows,
   and output settings.
2. Start main(), which initializes status, URL-capture serialization, stream worker tasks,
   and status printing.
3. Each record_stream_worker() independently refreshes its stream URL, observes pause
   intervals, starts or restarts FFmpeg, detects unexpected exits, and cleans up on shutdown.
4. UrlCaptureCoordinator.capture() serializes browser-based URL discovery across streams and
   applies the configured gap and pause checks.
5. capture_m3u8_for_stream() opens an isolated browser context, clicks the play control, watches
   network requests for an M3U8 URL, and closes the page/context.
6. start_ffmpeg_recording()/stop_ffmpeg_recording() manage segmented M4A recording and process logs.
"""

import argparse
import asyncio
import os
import signal
import subprocess
import sys
from datetime import datetime, timedelta

from settings import ConfigurationError, load_config
from systemd_guard import require_systemd_service

STREAM_STATUS = {}


def log(msg, stream=None, **kwargs):
    """Print a timestamped, optionally stream-tagged message and flush stdout."""
    prefix = ""
    if isinstance(msg, str) and msg.startswith("\n"):
        prefix = "\n"
        msg = msg.lstrip("\n")
    timestamp = datetime.now().strftime("%H:%M:%S")
    stream_tag = f"[{stream}] " if stream else ""
    print(f"{prefix}[{timestamp}] {stream_tag}{msg}", flush=True, **kwargs)


def update_stream_status(stream_name, **updates):
    """Merge status fields for a stream into the shared STREAM_STATUS entry."""
    STREAM_STATUS[stream_name].update(updates)


def log_lifecycle_event(event, stream_name, **fields):
    """Write a key=value lifecycle event to the central stream log."""
    details = " ".join(f"{key}={value}" for key, value in fields.items())
    log(f"event={event}" + (f" {details}" if details else ""), stream=stream_name)


def get_recorded_file_paths(stream_name, output_dir=None):
    """Return M4A file paths for one stream across all date folders."""
    output_root = os.fspath(output_dir if output_dir is not None else BASE_OUTPUT_DIR)
    if not os.path.isdir(output_root):
        return set()

    files = set()
    with os.scandir(output_root) as date_entries:
        for date_entry in date_entries:
            if not date_entry.is_dir(follow_symlinks=False):
                continue
            stream_dir = os.path.join(date_entry.path, stream_name)
            if not os.path.isdir(stream_dir):
                continue
            with os.scandir(stream_dir) as stream_entries:
                files.update(
                    entry.path
                    for entry in stream_entries
                    if entry.is_file(follow_symlinks=False)
                    and entry.name.endswith(".m4a")
                )
    return files


def initialize_recording_file_count(stream_name, status, output_dir=None):
    """Record existing files as a baseline and start this run's count at zero."""
    status["files_at_start"] = get_recorded_file_paths(stream_name, output_dir)
    status["files_recorded_this_run"] = set()


def count_recorded_files(stream_name, status, output_dir=None):
    """Track newly created M4A files and return this run's cumulative file count."""
    new_files = get_recorded_file_paths(stream_name, output_dir) - status["files_at_start"]
    status["files_recorded_this_run"].update(new_files)
    return len(status["files_recorded_this_run"])


def print_stream_status():
    """Render a snapshot table of URL capture and FFmpeg state for every stream."""
    now = datetime.now()
    stream_width = max(len("Stream"), *(len(name) for name in STREAM_STATUS))
    file_counts = {
        name: count_recorded_files(name, status)
        for name, status in STREAM_STATUS.items()
    }
    file_count_width = max(
        len("Files"),
        *(len(str(count)) for count in file_counts.values()),
    )
    reason_width = max(
        len("Stopped reason"),
        *(len(status["stopped_reason"]) for status in STREAM_STATUS.values()),
    )
    rows = []
    for stream_name, status in STREAM_STATUS.items():
        process = status["process"]
        ffmpeg_active = process is not None and process.poll() is None
        ffmpeg = "ACTIVE" if ffmpeg_active else "STOPPED"
        pid = str(process.pid) if ffmpeg_active else "-"
        next_time = status["next_time"]
        if next_time is None:
            scheduled_boundary = "-"
        else:
            if next_time <= now:
                when = "now"
            elif next_time.date() != now.date():
                when = next_time.strftime("%d %H:%M")
            else:
                when = next_time.strftime("%H:%M")
            scheduled_boundary = when

        stopped_reason = "-" if ffmpeg_active else status["stopped_reason"]
        rows.append(
            f"{stream_name:<{stream_width}}  "
            f"{file_counts[stream_name]:>{file_count_width}}  "
            f"{status['url']:<9}  {ffmpeg:<7}  {pid:<7}  "
            f"{scheduled_boundary:<17}  {status['next_action']:<13}  "
            f"{stopped_reason:<{reason_width}}"
        )

    print(
        f"\n[{now.strftime('%H:%M:%S')}] STREAM STATUS\n"
        f"{'Stream':<{stream_width}}  {'Files':>{file_count_width}}  "
        f"{'URL':<9}  {'FFmpeg':<7}  {'PID':<7}  "
        f"{'Next URL capture':<17}  {'Next action':<13}  Stopped reason\n"
        f"{'-' * stream_width}  {'-' * file_count_width}  "
        f"{'-' * 9}  {'-' * 7}  {'-' * 7}  "
        f"{'-' * 17}  {'-' * 13}  {'-' * reason_width}\n"
        + "\n".join(rows),
        flush=True,
    )


async def print_stream_status_periodically():
    """Refresh the stream status table at the configured interval until cancelled."""
    while True:
        print_stream_status()
        await asyncio.sleep(STATUS_REFRESH_SECONDS)


def log_ffmpeg_output(stderr, stream_name):
    """Forward each line from an FFmpeg stderr pipe into the stream log."""
    for line in stderr:
        log(line.rstrip("\r\n"), stream=stream_name)


class UrlCaptureCoordinator:
    def __init__(self, gap_seconds):
        """Initialize the shared capture lock and minimum gap between captures."""
        self._gap = timedelta(seconds=gap_seconds)
        self._lock = asyncio.Lock()
        self._last_capture_finished = None
        self._capture_in_progress = False
        self._accepting = True

    def stop_accepting(self):
        """Prevent future captures, allowing active callers to observe shutdown."""
        self._accepting = False

    def _waiting_reason(self, stream_name):
        """Build a status reason that identifies this stream as waiting for a capture slot."""
        reason = STREAM_STATUS[stream_name]["stopped_reason"]
        if reason and "waiting for shared capture slot" not in reason:
            return f"{reason}; waiting for shared capture slot"
        if reason:
            return reason
        return "Waiting for shared capture slot"

    async def capture(self, stream_name, page_url, parsed_pauses, on_wait=None):
        """Serialize browser capture, enforce pauses and gaps, then return the stream URL."""
        if not self._accepting:
            raise asyncio.CancelledError
        acquire_task = asyncio.create_task(self._lock.acquire())
        acquired = False
        try:
            while not acquire_task.done():
                if not self._accepting:
                    acquire_task.cancel()
                    await asyncio.gather(acquire_task, return_exceptions=True)
                    raise asyncio.CancelledError
                if get_current_pause_state(datetime.now(), parsed_pauses)[0]:
                    acquire_task.cancel()
                    await asyncio.gather(acquire_task, return_exceptions=True)
                    return None, True
                available_at = (
                    self._last_capture_finished + self._gap
                    if self._last_capture_finished and not self._capture_in_progress
                    else None
                )
                update_stream_status(
                    stream_name,
                    next_time=available_at,
                    next_action="url_capture",
                    stopped_reason=self._waiting_reason(stream_name),
                )
                if on_wait:
                    await on_wait()
                await asyncio.wait({acquire_task}, timeout=1)
            await acquire_task
            acquired = True
            if not self._accepting:
                raise asyncio.CancelledError

            while self._last_capture_finished is not None:
                if not self._accepting:
                    raise asyncio.CancelledError
                next_allowed = self._last_capture_finished + self._gap
                remaining = (next_allowed - datetime.now()).total_seconds()
                if remaining <= 0:
                    break

                if get_current_pause_state(datetime.now(), parsed_pauses)[0]:
                    return None, True

                update_stream_status(
                    stream_name,
                    next_time=next_allowed,
                    next_action="url_capture",
                    stopped_reason=self._waiting_reason(stream_name),
                )
                if on_wait:
                    await on_wait()
                await asyncio.sleep(min(1, remaining))

            if not self._accepting:
                raise asyncio.CancelledError
            if get_current_pause_state(datetime.now(), parsed_pauses)[0]:
                return None, True

            current_reason = STREAM_STATUS[stream_name]["stopped_reason"]
            if (
                current_reason.startswith("FFmpeg exited unexpectedly")
                or current_reason.startswith("FFmpeg launch failed")
            ):
                capture_reason = f"{current_reason}; URL capture in progress"
            else:
                capture_reason = "URL capture in progress"
            update_stream_status(
                stream_name,
                url="CAPTURING",
                next_action="url_capture",
                stopped_reason=capture_reason,
            )
            log_lifecycle_event("url_capture", stream_name, status="started")
            self._capture_in_progress = True
            try:
                return await capture_m3u8_for_stream(
                    stream_name, page_url, parsed_pauses
                )
            finally:
                self._last_capture_finished = datetime.now()
                self._capture_in_progress = False
        finally:
            if not acquire_task.done():
                acquire_task.cancel()
                await asyncio.gather(acquire_task, return_exceptions=True)
            if acquired:
                self._lock.release()


CONFIG_FILE = "config.json"


def get_current_hourly_dir(stream_name):
    """Create and return today's output directory as BASE_OUTPUT_DIR/DDMMYY/stream_name."""
    now = datetime.now()
    date_str = now.strftime("%d%m%y")

    hourly_dir = os.path.join(BASE_OUTPUT_DIR, date_str, stream_name)
    os.makedirs(hourly_dir, exist_ok=True)
    return hourly_dir


def parse_pause_intervals(raw_intervals, stream_name=""):
    """Parse HHMM:HHMM strings into start/end tuples and exit on invalid configuration."""
    parsed = []
    for item in raw_intervals:
        try:
            start_str, end_str = item.split(":")
            sh, sm = int(start_str[:2]), int(start_str[2:])
            eh, em = int(end_str[:2]), int(end_str[2:])
            if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
                raise ValueError("Hour or minute out of valid 24h range (00-23 / 00-59)")
            parsed.append(((sh, sm), (eh, em), item.strip()))
        except Exception as e:
            log(f"[-] Error: Invalid pause_time '{item}' for stream '{stream_name}': {e}. Expected 'HHMM:HHMM'.")
            sys.exit(1)
    return parsed


def get_current_pause_state(now, parsed_intervals):
    """Return pause status, remaining seconds, source text, and end time for a given moment."""
    now_minutes = now.hour * 60 + now.minute

    for (sh, sm), (eh, em), raw in parsed_intervals:
        start_min = sh * 60 + sm
        end_min = eh * 60 + em

        is_paused = False
        if start_min < end_min:
            # Same-day interval (e.g., 0800:0830)
            if start_min <= now_minutes < end_min:
                is_paused = True
                end_dt = now.replace(hour=eh, minute=em, second=0, microsecond=0)
        else:
            # Crosses midnight (e.g., 2315:0550)
            if now_minutes >= start_min:
                is_paused = True
                end_dt = (now + timedelta(days=1)).replace(hour=eh, minute=em, second=0, microsecond=0)
            elif now_minutes < end_min:
                is_paused = True
                end_dt = now.replace(hour=eh, minute=em, second=0, microsecond=0)

        if is_paused:
            remaining = max(0.0, (end_dt - now).total_seconds())
            return True, remaining, raw, end_dt

    return False, 0.0, None, None


async def wait_until_unpaused(stream_name, parsed_pauses):
    """Wait through active pause windows and report whether the stream resumed from a pause."""
    was_paused = False
    while True:
        is_paused, wait_secs, raw_pause, end_dt = get_current_pause_state(datetime.now(), parsed_pauses)
        if not is_paused:
            if was_paused:
                log("[+] Pause window ended. Resuming stream...", stream=stream_name)
            return was_paused

        if not was_paused:
            log(
                f"[!] Stream in pause window ({raw_pause}). Pausing until "
                f"{end_dt.strftime('%H:%M:%S')} ({int(wait_secs)}s remaining)...",
                stream=stream_name,
            )
        was_paused = True
        await asyncio.sleep(wait_secs)


async def await_unless_paused(operation, stream_name, parsed_pauses):
    """Run one async browser operation while cancelling it immediately if a pause begins."""
    task = asyncio.create_task(operation())
    try:
        while True:
            is_paused, _, raw_pause, _ = get_current_pause_state(datetime.now(), parsed_pauses)
            if is_paused:
                log(f"[!] Pause window reached ({raw_pause}); cancelling pending browser operation.", stream=stream_name)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                return False, None
            if task.done():
                return True, task.result()
            await asyncio.wait({task}, timeout=1)
    except BaseException:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        raise


async def capture_m3u8_for_stream(stream_name, page_url, parsed_pauses):
    """Discover one stream M3U8 URL through CDP and close only its isolated browser context."""
    from playwright.async_api import async_playwright

    captured_m3u8 = []
    browser = None
    context = None
    page = None
    pause_interrupted = False
    async with async_playwright() as p:
        try:
            completed, browser = await await_unless_paused(
                lambda: p.chromium.connect_over_cdp(CDP_URL), stream_name, parsed_pauses
            )
            if not completed:
                pause_interrupted = True
            else:
                completed, context = await await_unless_paused(
                    browser.new_context, stream_name, parsed_pauses
                )
                if not completed:
                    pause_interrupted = True
            if not pause_interrupted:
                completed, page = await await_unless_paused(
                    context.new_page, stream_name, parsed_pauses
                )
                if not completed:
                    pause_interrupted = True
        except Exception as e:
            log(f"[-] Failed to connect via CDP: {e}", stream=stream_name)
            if context:
                await context.close()
            return None, False

        if pause_interrupted:
            if context:
                await context.close()
            return None, True

        def handle_request(request):
            """Record the first new M3U8 request seen for this stream page."""
            if ".m3u8" in request.url and request.url not in captured_m3u8:
                captured_m3u8.append(request.url)
                log_lifecycle_event("url_capture", stream_name, status="url_found")

        page.on("request", handle_request)

        try:
            log(f"Navigating to {page_url}...", stream=stream_name)
            completed, _ = await await_unless_paused(
                lambda: page.goto(
                    page_url,
                    timeout=PAGE_NAVIGATION_TIMEOUT_MS,
                    wait_until="domcontentloaded",
                ),
                stream_name,
                parsed_pauses,
            )
            if not completed:
                pause_interrupted = True
                return None, True

            play_button = page.locator("#play_pause_button")
            completed, _ = await await_unless_paused(
                lambda: play_button.wait_for(state="visible", timeout=PLAY_BUTTON_TIMEOUT_MS),
                stream_name,
                parsed_pauses,
            )
            if not completed:
                pause_interrupted = True
                return None, True
            completed, _ = await await_unless_paused(
                play_button.click, stream_name, parsed_pauses
            )
            if not completed:
                pause_interrupted = True
                return None, True
            log("Clicked #play_pause_button successfully!", stream=stream_name)

            elapsed = 0
            while not captured_m3u8 and elapsed < CAPTURE_TIMEOUT:
                completed, _ = await await_unless_paused(
                    lambda: asyncio.sleep(1), stream_name, parsed_pauses
                )
                if not completed:
                    pause_interrupted = True
                    return None, True
                elapsed += 1

        except Exception as e:
            log(f"[-] Error during interaction: {e}", stream=stream_name)
        finally:
            try:
                if page:
                    await page.close()
            finally:
                if context:
                    await context.close()

    if pause_interrupted:
        return None, True
    if captured_m3u8:
        return captured_m3u8[0], False
    return None, False


async def stop_ffmpeg_recording(stream_name, process, log_task, reason):
    """Gracefully stop FFmpeg, drain stderr logging, and update lifecycle/status state."""
    if process.poll() is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.to_thread(process.wait, timeout=10)
        except subprocess.TimeoutExpired:
            log("FFmpeg did not stop gracefully; forcing it to exit.", stream=stream_name)
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await asyncio.to_thread(process.wait)
    if log_task:
        await log_task
    log_lifecycle_event(
        "stream_recording_stopped",
        stream_name,
        pid=process.pid,
        reason=reason,
    )
    update_stream_status(stream_name, process=None, stopped_reason=reason)


def build_ffmpeg_command(m3u8_url, output_pattern, log_level, segment_time):
    """Build the FFmpeg command to remux an HLS AAC stream into segmented M4A files."""
    return [
        "ffmpeg",
        "-nostdin",
        "-loglevel", log_level,
        "-hide_banner",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-i", m3u8_url,
        "-vn",
        "-c:a", "copy",
        "-bsf:a", "aac_adtstoasc",
        "-f", "segment",
        "-segment_time", str(segment_time),
        "-segment_atclocktime", "1",
        "-strftime", "1",
        "-reset_timestamps", "1",
        "-segment_format", "mp4",
        "-segment_format_options", "movflags=+faststart",
        output_pattern,
    ]


def start_ffmpeg_recording(stream_name, m3u8_url):
    """Spawn FFmpeg for an M3U8 URL, segment M4A output, and its stderr logging task."""
    current_output_dir = get_current_hourly_dir(stream_name)
    output_pattern = os.path.join(
        current_output_dir,
        "%H%M_%d%m%y.m4a",
    )
    cmd = build_ffmpeg_command(m3u8_url, output_pattern, LOG_LEVEL, SEGMENT_TIME)
    process = subprocess.Popen(
        cmd,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    log_task = asyncio.create_task(
        asyncio.to_thread(log_ffmpeg_output, process.stderr, stream_name)
    )
    update_stream_status(
        stream_name,
        process=process,
        stopped_reason="",
        next_action="url_capture",
    )
    log_lifecycle_event(
        "stream_record_started",
        stream_name,
        pid=process.pid,
    )
    return process, log_task


async def record_stream_worker(
    stream_config,
    capture_coordinator,
    requested_start_time=None,
):
    """Own one stream's capture, pause, retry, recording, and shutdown lifecycle."""
    stream_name = stream_config.get("name")
    page_url = stream_config.get("page_url")
    raw_pauses = stream_config.get("pause_time", [])
    parsed_pauses = parse_pause_intervals(raw_pauses, stream_name)

    if not stream_name or not page_url:
        log(f"[-] Error: Stream entry must contain both 'name' and 'page_url': {stream_config}")
        return

    process = None
    ffmpeg_log_task = None
    current_url = None
    next_capture_time = datetime.now()
    retry_count = 0

    async def report_unexpected_exit():
        """Detect and report an exited FFmpeg process, then schedule URL re-capture."""
        nonlocal process, ffmpeg_log_task, current_url, next_capture_time
        if process is None or process.poll() is None:
            return
        exit_code = process.returncode
        await stop_ffmpeg_recording(
            stream_name,
            process,
            ffmpeg_log_task,
            f"unexpected FFmpeg exit (code {exit_code})",
        )
        process = None
        ffmpeg_log_task = None
        current_url = None
        next_capture_time = datetime.now()
        update_stream_status(
            stream_name,
            url="WAITING",
            next_time=next_capture_time,
            next_action="url_capture",
            stopped_reason=f"FFmpeg exited unexpectedly (code {exit_code})",
        )

    async def launch_recording():
        """Avoid duplicate output files and launch FFmpeg when the stream is ready to record."""
        nonlocal process, ffmpeg_log_task, current_url, next_capture_time
        is_paused, _, raw_pause, _ = get_current_pause_state(
            datetime.now(), parsed_pauses
        )
        if is_paused:
            update_stream_status(
                stream_name,
                url="WAITING",
                next_time=None,
                next_action="paused",
                stopped_reason=f"Configured pause ({raw_pause})",
            )
            return False

        while True:
            now = datetime.now()
            output_dir = get_current_hourly_dir(stream_name)
            output_name = now.strftime("%H%M_%d%m%y.m4a")
            output_path = os.path.join(output_dir, output_name)
            if not os.path.exists(output_path):
                break

            next_minute = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
            update_stream_status(
                stream_name,
                next_time=next_minute,
                next_action="stream_record_start",
                stopped_reason=f"Waiting: output file {output_name} already exists",
            )
            log_lifecycle_event(
                "stream_record_start_delayed",
                stream_name,
                reason="output_file_exists",
                next_attempt=next_minute.strftime("%Y-%m-%dT%H:%M:%S"),
            )
            while datetime.now() < next_minute:
                is_paused, _, raw_pause, _ = get_current_pause_state(
                    datetime.now(), parsed_pauses
                )
                if is_paused:
                    update_stream_status(
                        stream_name,
                        url="WAITING",
                        next_time=None,
                        next_action="paused",
                        stopped_reason=f"Configured pause ({raw_pause})",
                    )
                    return False
                remaining = (next_minute - datetime.now()).total_seconds()
                await asyncio.sleep(min(1, max(0, remaining)))

        try:
            process, ffmpeg_log_task = start_ffmpeg_recording(
                stream_name,
                current_url,
            )
        except OSError as error:
            current_url = None
            next_capture_time = datetime.now()
            update_stream_status(
                stream_name,
                process=None,
                next_time=next_capture_time,
                next_action="url_capture",
                stopped_reason=f"FFmpeg launch failed: {error}",
            )
            log_lifecycle_event(
                "stream_record_start_failed",
                stream_name,
                status="failed",
                reason=error,
            )
            return False

        update_stream_status(
            stream_name,
            next_time=next_capture_time,
            next_action="url_capture",
            stopped_reason="",
        )
        return True

    async def stop_for_pause(reason):
        """Stop recording and clear active URL state when a pause or pause interruption occurs."""
        nonlocal process, ffmpeg_log_task, current_url, next_capture_time
        if process is not None:
            await stop_ffmpeg_recording(
                stream_name,
                process,
                ffmpeg_log_task,
                reason,
            )
            process = None
            ffmpeg_log_task = None
        current_url = None
        next_capture_time = datetime.now()

    try:
        while True:
            is_paused, _, raw_pause, _ = get_current_pause_state(
                datetime.now(), parsed_pauses
            )
            if is_paused:
                await stop_for_pause(f"pause ({raw_pause})")
                update_stream_status(
                    stream_name,
                    url="WAITING",
                    next_time=None,
                    next_action="paused",
                    stopped_reason=f"Configured pause ({raw_pause})",
                )
                await wait_until_unpaused(stream_name, parsed_pauses)
                next_capture_time = datetime.now()
                continue

            await report_unexpected_exit()

            if datetime.now() >= next_capture_time:
                update_stream_status(
                    stream_name,
                    next_time=next_capture_time,
                    next_action="url_capture",
                    stopped_reason=(
                        "URL capture pending"
                        if process is None
                        else STREAM_STATUS[stream_name]["stopped_reason"]
                    ),
                )
                m3u8_url, pause_interrupted = await capture_coordinator.capture(
                    stream_name,
                    page_url,
                    parsed_pauses,
                    on_wait=report_unexpected_exit,
                )
                if pause_interrupted:
                    await stop_for_pause("URL capture interrupted by configured pause")
                    update_stream_status(
                        stream_name,
                        url="WAITING",
                        next_time=next_capture_time,
                        next_action="url_capture",
                        stopped_reason="Fresh URL capture required after pause",
                    )
                    continue
                if not m3u8_url:
                    retry_count += 1
                    next_capture_time = datetime.now() + timedelta(
                        seconds=CAPTURE_RETRY_DELAY_SECONDS
                    )
                    display_retry_count = retry_count
                    if retry_count > CAPTURE_RETRIES:
                        log_lifecycle_event(
                            "url_capture",
                            stream_name,
                            status="retry_budget_exhausted",
                            continuing_retries="true",
                        )
                        retry_count = 0
                    stopped_reason = (
                        f"URL capture failed; retry {display_retry_count} scheduled"
                        if process is None
                        else ""
                    )
                    update_stream_status(
                        stream_name,
                        url="FAILED",
                        next_time=next_capture_time,
                        next_action="retry",
                        stopped_reason=stopped_reason,
                    )
                    log_lifecycle_event(
                        "url_capture",
                        stream_name,
                        status="failed",
                        retry=display_retry_count,
                    )
                    continue

                is_paused, _, raw_pause, _ = get_current_pause_state(
                    datetime.now(), parsed_pauses
                )
                if is_paused:
                    await stop_for_pause(f"pause ({raw_pause})")
                    update_stream_status(
                        stream_name,
                        url="WAITING",
                        next_time=None,
                        next_action="paused",
                        stopped_reason=f"Configured pause ({raw_pause})",
                    )
                    continue

                retry_count = 0
                captured_at = datetime.now()
                next_capture_time = captured_at + timedelta(
                    hours=URL_REFRESH_INTERVAL_HOURS
                )
                update_stream_status(
                    stream_name,
                    url="OK",
                    next_time=next_capture_time,
                    next_action="url_capture",
                    stopped_reason="",
                )
                log_lifecycle_event(
                    "url_capture",
                    stream_name,
                    status="succeeded",
                    next_refresh=next_capture_time.strftime("%Y-%m-%dT%H:%M:%S"),
                )

                process_is_running = process is not None and process.poll() is None
                if process_is_running and m3u8_url == current_url:
                    log_lifecycle_event(
                        "url_capture",
                        stream_name,
                        status="unchanged",
                        ffmpeg="kept_running",
                    )
                    continue

                if process is not None:
                    reason = (
                        "URL changed"
                        if m3u8_url != current_url
                        else "FFmpeg process was not running"
                    )
                    await stop_ffmpeg_recording(
                        stream_name,
                        process,
                        ffmpeg_log_task,
                        reason,
                    )
                    process = None
                    ffmpeg_log_task = None

                current_url = m3u8_url
                if requested_start_time and datetime.now() < requested_start_time:
                    update_stream_status(
                        stream_name,
                        next_time=requested_start_time,
                        next_action="stream_record_start",
                        stopped_reason="Waiting for requested start time",
                    )

            if (
                process is None
                and current_url is not None
                and (
                    requested_start_time is None
                    or datetime.now() >= requested_start_time
                )
            ):
                requested_start_time = None
                await launch_recording()

            await asyncio.sleep(1)
    except asyncio.CancelledError:
        if process is not None:
            await stop_ffmpeg_recording(
                stream_name,
                process,
                ffmpeg_log_task,
                "shutdown",
            )
            process = None
        update_stream_status(
            stream_name,
            next_time=None,
            next_action="stopped",
            stopped_reason="Application shutdown",
        )
        raise
    except Exception as error:
        update_stream_status(
            stream_name,
            next_time=None,
            next_action="error",
            stopped_reason=f"Stream worker error: {error}",
        )
        log_lifecycle_event(
            "stream_worker_failed",
            stream_name,
            error=error,
        )
        if process is not None:
            await stop_ffmpeg_recording(
                stream_name,
                process,
                ffmpeg_log_task,
                "stream worker error",
            )
        raise


async def main():
    """Parse CLI options, initialize shared services, run workers, and perform final cleanup."""
    global CDP_URL
    global BASE_OUTPUT_DIR
    global SEGMENT_TIME
    global CAPTURE_INTERVAL_MINUTES
    global CAPTURE_RETRIES
    global CAPTURE_RETRY_DELAY_SECONDS
    global PAGE_NAVIGATION_TIMEOUT_MS
    global PLAY_BUTTON_TIMEOUT_MS
    global STATUS_REFRESH_SECONDS
    global URL_REFRESH_INTERVAL_HOURS
    global URL_CAPTURE_GAP_SECONDS
    global LOG_LEVEL
    global CAPTURE_TIMEOUT
    global STREAMS

    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    if main_task is None:
        raise RuntimeError("Scraper main task is not available.")
    loop.add_signal_handler(signal.SIGTERM, main_task.cancel)

    try:
        config = load_config(CONFIG_FILE)
    except ConfigurationError as error:
        log(f"[-] Error: {error} Exiting...")
        raise SystemExit(1) from error

    CDP_URL = config["cdp_url"]
    BASE_OUTPUT_DIR = config["output_dir"]
    SEGMENT_TIME = str(config["segment_time_seconds"])
    CAPTURE_INTERVAL_MINUTES = config["capture_interval_minutes"]
    CAPTURE_RETRIES = config["capture_retries"]
    CAPTURE_RETRY_DELAY_SECONDS = config["capture_retry_delay_seconds"]
    PAGE_NAVIGATION_TIMEOUT_MS = config["page_navigation_timeout_ms"]
    PLAY_BUTTON_TIMEOUT_MS = config["play_button_timeout_ms"]
    STATUS_REFRESH_SECONDS = config["status_refresh_seconds"]
    URL_REFRESH_INTERVAL_HOURS = config["url_refresh_interval_hours"]
    URL_CAPTURE_GAP_SECONDS = config["url_capture_gap_seconds"]
    LOG_LEVEL = config["loglevel"]
    CAPTURE_TIMEOUT = config["capture_timeout"]
    STREAMS = config["streams"]

    parser = argparse.ArgumentParser(description="Capture and record configured radio streams.")
    startup_options = parser.add_mutually_exclusive_group()
    startup_options.add_argument(
        "--capture-now",
        action="store_true",
        help="Accepted for compatibility; stream URL capture starts immediately by default.",
    )
    startup_options.add_argument(
        "--start-at",
        metavar="HHMM",
        help="Capture streams at startup and start the first recording at the next occurrence of this local time.",
    )
    args = parser.parse_args()

    requested_start_time = None
    if args.start_at:
        try:
            parsed_start_time = datetime.strptime(args.start_at, "%H%M")
        except ValueError:
            parser.error("--start-at must be a valid time in HHMM format (for example, 1500).")
        if parsed_start_time.strftime("%H%M") != args.start_at:
            parser.error("--start-at must be a valid time in HHMM format (for example, 1500).")
        if parsed_start_time.minute % CAPTURE_INTERVAL_MINUTES:
            parser.error(
                f"--start-at must be on a {CAPTURE_INTERVAL_MINUTES}-minute interval boundary."
            )
        now = datetime.now()
        requested_start_time = now.replace(
            hour=parsed_start_time.hour,
            minute=parsed_start_time.minute,
            second=0,
            microsecond=0,
        )
        if requested_start_time <= now:
            requested_start_time += timedelta(days=1)

    if not STREAMS:
        log("[-] Error: No streams defined in config.json.")
        return

    # Validate all streams and pause configurations upfront
    for stream in STREAMS:
        name = stream.get("name", "unknown")
        raw_pauses = stream.get("pause_time", [])
        parse_pause_intervals(raw_pauses, name)

    if requested_start_time:
        startup_mode = (
            f"capturing URLs immediately, with recording scheduled for "
            f"{requested_start_time.strftime('%d %H:%M')}"
        )
    else:
        startup_mode = (
            f"capturing URLs immediately, refreshing every "
            f"{URL_REFRESH_INTERVAL_HOURS} hour(s)"
        )
    log(
        f"[+] Starting {len(STREAMS)} stream(s), {startup_mode}. "
        f"Captures are serialized with a {URL_CAPTURE_GAP_SECONDS}s gap. "
        "Stop the systemd service to stop all."
    )

    status_start_time = datetime.now()
    STREAM_STATUS.clear()
    for stream in STREAMS:
        stream_name = stream.get("name")
        if not stream_name or not stream.get("page_url"):
            continue
        STREAM_STATUS[stream_name] = {
            "url": "WAITING",
            "process": None,
            "next_time": status_start_time,
            "next_action": "url_capture",
            "stopped_reason": "Initial URL capture pending",
        }
        initialize_recording_file_count(stream_name, STREAM_STATUS[stream_name])

    capture_coordinator = UrlCaptureCoordinator(URL_CAPTURE_GAP_SECONDS)
    worker_tasks = [
        asyncio.create_task(
            record_stream_worker(
                stream,
                capture_coordinator,
                requested_start_time,
            )
        )
        for stream in STREAMS
    ]
    status_task = asyncio.create_task(print_stream_status_periodically())


    try:
        await asyncio.gather(*worker_tasks)
    except asyncio.CancelledError:
        pass
    finally:
        capture_coordinator.stop_accepting()
        for task in worker_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*worker_tasks, return_exceptions=True)
        status_task.cancel()
        await asyncio.gather(status_task, return_exceptions=True)
        log("\n[!] All streams and subprocesses have been stopped safely.")


if __name__ == "__main__":
    try:
        require_systemd_service()
    except RuntimeError as error:
        log(f"[-] Error: {error}")
        raise SystemExit(1) from error
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log("\n[!] Application interrupted. Exiting...")
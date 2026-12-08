#!/usr/bin/env python3
"""Validate or install the Shravana systemd service for a Linux account."""

import argparse
import getpass
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[1]
UNIT_TEMPLATE = PROJECT_ROOT / "systemd" / "shravana@.service"
BROWSER_UNIT_TEMPLATE = PROJECT_ROOT / "systemd" / "shravana-chromium@.service"
SYSTEM_UNIT_DIR = Path("/etc/systemd/system")
UNIT_NAME = "shravana@.service"
BROWSER_UNIT_NAME = "shravana-chromium@.service"
INSTANCE_PREFIX = "shravana@"
BROWSER_INSTANCE_PREFIX = "shravana-chromium@"

sys.path.insert(0, str(PROJECT_ROOT))

from settings import ConfigurationError, load_config  # noqa: E402


def resolve_chromium_binary(browser_binary=None):
    """Find an executable Chrome/Chromium binary or report how to install one."""
    candidates = (
        (browser_binary,)
        if browser_binary
        else ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable")
    )
    for candidate in candidates:
        found = shutil.which(str(candidate))
        if found and os.access(found, os.X_OK):
            return Path(found).resolve()
        candidate_path = Path(candidate).expanduser()
        if candidate_path.is_file() and os.access(candidate_path, os.X_OK):
            return candidate_path.resolve()

    requested = f" '{browser_binary}'" if browser_binary else ""
    raise ValueError(
        f"Could not find an executable Chrome/Chromium binary{requested}. "
        "Install Chrome or Chromium before running this installer, or provide "
        "its path with --browser-binary."
    )


def get_cdp_port(config):
    """Return the port for a loopback CDP URL, rejecting unsafe remote endpoints."""
    try:
        endpoint = urlsplit(config["cdp_url"])
        hostname = endpoint.hostname
        port = endpoint.port
    except (TypeError, ValueError) as error:
        raise ValueError(f"Invalid CDP endpoint: {error}") from error

    is_loopback = hostname in ("localhost", "127.0.0.1")
    if endpoint.scheme != "http" or not is_loopback:
        raise ValueError(
            "'cdp_url' must use http and localhost or 127.0.0.1 when installing "
            "the local Chromium CDP service."
        )
    if port is None or not 1 <= port <= 65535:
        raise ValueError("'cdp_url' must include a valid explicit port.")
    if endpoint.username or endpoint.password:
        raise ValueError("'cdp_url' must not contain credentials.")
    return port


def validate_service_setup(project_dir, service_user, browser_binary=None):
    """Check user, project files, browser, config, virtualenv, and unit templates."""
    project_dir = Path(project_dir).expanduser().resolve()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", service_user):
        raise ValueError(f"Invalid Linux service account name: {service_user!r}")
    try:
        pwd.getpwnam(service_user)
    except KeyError as error:
        raise ValueError(f"Linux service account does not exist: {service_user}") from error

    required_paths = (
        project_dir / "shravana_service.py",
        project_dir / ".venv" / "bin" / "python",
        project_dir / "config.json",
        UNIT_TEMPLATE,
        BROWSER_UNIT_TEMPLATE,
    )
    for path in required_paths:
        if not path.is_file():
            raise ValueError(f"Required file is missing: {path}")
    if not os.access(project_dir / ".venv" / "bin" / "python", os.X_OK):
        raise ValueError(
            "Virtual environment Python is not executable: "
            f"{project_dir / '.venv/bin/python'}"
        )

    config = load_config(project_dir / "config.json")
    resolve_chromium_binary(browser_binary)
    get_cdp_port(config)
    return project_dir


def render_unit(project_dir):
    """Render the checked-in unit template with the selected project path."""
    template = UNIT_TEMPLATE.read_text(encoding="utf-8")
    project_dir = str(Path(project_dir).expanduser().resolve())
    rendered = template.replace("%h/shravana", project_dir)
    if "%h/shravana" in rendered:
        raise ValueError("Could not replace the project path in the systemd template.")
    return rendered


def render_browser_unit(browser_binary, cdp_port, service_home):
    """Render the browser unit with explicit executable, home, and CDP settings."""
    template = BROWSER_UNIT_TEMPLATE.read_text(encoding="utf-8")

    def quote_argument(value):
        escaped = str(value).replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'

    binary = quote_argument(Path(browser_binary).resolve())
    service_home = Path(service_home).resolve()
    substitutions = {
        "@CHROMIUM_BINARY@": binary,
        "@CDP_PORT@": str(cdp_port),
        "@SERVICE_HOME@": quote_argument(service_home),
        "@CACHE_DIR@": quote_argument(service_home / ".cache/shravana"),
        "@PROFILE_DIR@": quote_argument(
            service_home / ".cache/shravana/chromium-profile"
        ),
    }
    rendered = template
    for placeholder, value in substitutions.items():
        rendered = rendered.replace(placeholder, value)
    if any(placeholder in rendered for placeholder in substitutions):
        raise ValueError("Could not render the Chromium systemd unit.")
    return rendered


def run_command(command):
    """Run one systemd installation command and raise a clear error on failure."""
    subprocess.run(command, check=True)


def install_service(
    project_dir,
    service_user,
    action,
    force=False,
    browser_binary=None,
    runner=run_command,
):
    """Install scraper and browser units, then perform the requested systemd action."""
    destinations = (
        SYSTEM_UNIT_DIR / UNIT_NAME,
        SYSTEM_UNIT_DIR / BROWSER_UNIT_NAME,
    )
    existing = [path for path in destinations if path.exists()]
    if existing and not force:
        names = ", ".join(str(path) for path in existing)
        raise ValueError(
            f"{names} already exist; inspect them or rerun with --force to replace them."
        )

    config = load_config(Path(project_dir) / "config.json")
    binary_path = resolve_chromium_binary(browser_binary)
    browser_port = get_cdp_port(config)
    try:
        service_home = Path(pwd.getpwnam(service_user).pw_dir)
    except KeyError as error:
        raise ValueError(f"Linux service account does not exist: {service_user}") from error
    unit_contents = (
        render_unit(project_dir),
        render_browser_unit(binary_path, browser_port, service_home),
    )
    temporary_paths = []
    try:
        for content in unit_contents:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix="shravana-",
                suffix=".service",
                delete=False,
            ) as unit_file:
                unit_file.write(content)
                temporary_paths.append(Path(unit_file.name))
        for temporary_path, destination in zip(temporary_paths, destinations):
            runner(
                [
                    "sudo",
                    "install",
                    "-m",
                    "0644",
                    str(temporary_path),
                    str(destination),
                ]
            )
    finally:
        for temporary_path in temporary_paths:
            temporary_path.unlink(missing_ok=True)

    runner(["sudo", "systemctl", "daemon-reload"])
    instance_name = f"{INSTANCE_PREFIX}{service_user}.service"
    browser_instance_name = f"{BROWSER_INSTANCE_PREFIX}{service_user}.service"
    if action in ("enable", "start"):
        runner(
            [
                "sudo",
                "systemctl",
                "enable",
                browser_instance_name,
                instance_name,
            ]
        )
    if action == "start":
        runner(
            [
                "sudo",
                "systemctl",
                "start",
                browser_instance_name,
                instance_name,
            ]
        )
    return instance_name


def uninstall_service(service_user, runner=run_command):
    """Stop, disable, and remove the installed scraper service template."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", service_user):
        raise ValueError(f"Invalid Linux service account name: {service_user!r}")

    destinations = (
        SYSTEM_UNIT_DIR / UNIT_NAME,
        SYSTEM_UNIT_DIR / BROWSER_UNIT_NAME,
    )
    installed_destinations = [path for path in destinations if path.is_file()]
    if not installed_destinations:
        raise ValueError("No installed FM Streamer service units were found.")

    instance_names = []
    if destinations[0] in installed_destinations:
        instance_names.append(f"{INSTANCE_PREFIX}{service_user}.service")
    if destinations[1] in installed_destinations:
        instance_names.append(f"{BROWSER_INSTANCE_PREFIX}{service_user}.service")
    runner(
        [
            "sudo",
            "systemctl",
            "disable",
            "--now",
            *instance_names,
        ]
    )
    for destination in installed_destinations:
        runner(["sudo", "rm", "--", str(destination)])
    runner(["sudo", "systemctl", "daemon-reload"])
    return instance_names


def parse_args(argv=None):
    """Parse installer options; no flags means safe validation only."""
    parser = argparse.ArgumentParser(
        description="Validate or install the FM Streamer systemd service."
    )
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        "--install",
        action="store_const",
        const="install",
        dest="action",
        help="Install both systemd units without enabling or starting them.",
    )
    actions.add_argument(
        "--enable",
        action="store_const",
        const="enable",
        dest="action",
        help="Install both units and enable them at boot, but do not start them now.",
    )
    actions.add_argument(
        "--start",
        action="store_const",
        const="start",
        dest="action",
        help="Install both units, enable them at boot, then start Chromium and the scraper.",
    )
    actions.add_argument(
        "--uninstall",
        action="store_const",
        const="uninstall",
        dest="action",
        help="Stop and disable both services, then remove their unit templates.",
    )
    parser.set_defaults(action="validate")
    parser.add_argument(
        "--project-dir",
        type=Path,
        default=PROJECT_ROOT,
        help="Scraper checkout path (defaults to this repository).",
    )
    parser.add_argument(
        "--user",
        default=getpass.getuser(),
        help="Linux account that will run the service (defaults to current user).",
    )
    parser.add_argument(
        "--browser-binary",
        help="Path or command name for the installed Chrome/Chromium executable.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Replace an existing systemd unit file when installing.",
    )
    return parser.parse_args(argv)


def main(argv=None):
    """Validate setup or perform an explicit systemd install/removal action."""
    args = parse_args(argv)
    if args.force and args.action not in ("install", "enable", "start"):
        raise ValueError("--force only applies with --install, --enable, or --start.")

    if args.action == "uninstall":
        try:
            pwd.getpwnam(args.user)
        except KeyError as error:
            raise ValueError(
                f"Linux service account does not exist: {args.user}"
            ) from error
        instance_names = uninstall_service(args.user, runner=run_command)
        print(f"Stopped and disabled {', '.join(instance_names)}.")
        print("Removed both unit templates; systemd has been reloaded.")
        return

    project_dir = validate_service_setup(
        args.project_dir,
        args.user,
        browser_binary=args.browser_binary,
    )
    instance_name = f"{INSTANCE_PREFIX}{args.user}.service"
    if args.action == "validate":
        print(f"Validation passed for {instance_name}.")
        print(f"Project directory: {project_dir}")
        print("No files were installed and no service was started.")
        print("Use --install, --enable, or --start to install the two systemd services.")
        return

    instance_name = install_service(
        project_dir,
        args.user,
        args.action,
        force=args.force,
        browser_binary=args.browser_binary,
        runner=run_command,
    )
    print(f"Installed {UNIT_NAME} and {BROWSER_UNIT_NAME} for {args.user}.")
    if args.action in ("enable", "start"):
        print(f"Enabled {BROWSER_INSTANCE_PREFIX}{args.user}.service and {instance_name} at boot.")
    if args.action == "start":
        print(f"Started Chromium, then {instance_name}.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, ConfigurationError, subprocess.CalledProcessError) as error:
        print(f"Service setup failed: {error}", file=sys.stderr)
        raise SystemExit(1) from error

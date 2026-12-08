"""Check whether the scraper is running inside its designated systemd service."""

from pathlib import Path, PurePosixPath

SYSTEMD_SERVICE_UNIT_PREFIX = "shravana@"
SYSTEMD_SERVICE_NAME = "shravana@<user>.service"
SYSTEMD_CGROUP_PATH = Path("/proc/self/cgroup")


def is_running_in_systemd_service(
    cgroup_contents,
    unit_prefix=SYSTEMD_SERVICE_UNIT_PREFIX,
):
    """Return whether Linux cgroup data places this process in a matching systemd unit."""
    for line in cgroup_contents.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        for component in PurePosixPath(parts[2]).parts:
            if (
                component.startswith(unit_prefix)
                and component.endswith(".service")
                and component[len(unit_prefix) : -len(".service")]
            ):
                return True
    return False


def require_systemd_service(cgroup_path=SYSTEMD_CGROUP_PATH):
    """Reject startup unless this process belongs to the expected systemd service."""
    try:
        cgroup_contents = cgroup_path.read_text(encoding="utf-8")
    except OSError as error:
        raise RuntimeError(
            f"Cannot verify systemd service membership from '{cgroup_path}': {error}"
        ) from error
    if not is_running_in_systemd_service(cgroup_contents):
        raise RuntimeError(
            f"This entry point can only run inside {SYSTEMD_SERVICE_NAME}; "
            "start or manage it with systemctl."
        )

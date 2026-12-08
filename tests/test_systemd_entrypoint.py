import subprocess
import sys
from pathlib import Path

import pytest

from shravana_service import (
    require_systemd_service,
)
from systemd_guard import SYSTEMD_SERVICE_NAME, is_running_in_systemd_service

ROOT = Path(__file__).resolve().parents[1]


def test_systemd_unit_cgroup_is_recognized():
    assert (
        is_running_in_systemd_service("0::/system.slice/shravana@ubuntu.service\n")
        is True
    )


def test_shell_and_other_service_cgroups_are_not_recognized():
    assert is_running_in_systemd_service("0::/user.slice/session-1.scope\n") is False
    assert is_running_in_systemd_service("0::/system.slice/other.service\n") is False


def test_require_systemd_service_reads_cgroup_file(tmp_path):
    cgroup_path = tmp_path / "cgroup"
    cgroup_path.write_text(
        "0::/system.slice/shravana@ubuntu.service\n",
        encoding="utf-8",
    )

    require_systemd_service(cgroup_path)


@pytest.mark.parametrize(
    "contents",
    [
        "0::/user.slice/user-1000.slice/session-1.scope\n",
        "0::/system.slice/other.service\n",
        "0::/system.slice/not-shravana@ubuntu.service\n",
        "0::/system.slice/shravana@.service\n",
        "0::/system.slice/shravana-ubuntu.service\n",
        "malformed cgroup data\n",
        "",
    ],
)
def test_other_or_invalid_cgroup_is_rejected(tmp_path, contents):
    cgroup_path = tmp_path / "cgroup"
    cgroup_path.write_text(contents, encoding="utf-8")

    with pytest.raises(RuntimeError, match=SYSTEMD_SERVICE_NAME):
        require_systemd_service(cgroup_path)


def test_require_systemd_service_rejects_non_service_cgroup(tmp_path):
    cgroup_path = tmp_path / "cgroup"
    cgroup_path.write_text("0::/user.slice/session-1.scope\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match=SYSTEMD_SERVICE_NAME):
        require_systemd_service(cgroup_path)


def test_require_systemd_service_reports_unreadable_cgroup(tmp_path):
    with pytest.raises(RuntimeError, match="Cannot verify systemd service membership"):
        require_systemd_service(tmp_path / "missing-cgroup")


@pytest.mark.parametrize("script_name", ["shravana.py", "shravana_service.py"])
def test_script_rejects_direct_launch(script_name):
    script_path = ROOT / script_name
    result = subprocess.run(
        [sys.executable, str(script_path), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert SYSTEMD_SERVICE_NAME in result.stdout
    assert "systemctl" in result.stdout


def test_systemd_template_uses_portable_paths_and_graceful_restart_policy():
    unit = (ROOT / "systemd" / "shravana@.service").read_text(encoding="utf-8")

    assert "User=%i" in unit
    assert "WorkingDirectory=%h/shravana" in unit
    assert (
        "ExecStart=%h/shravana/.venv/bin/python "
        "%h/shravana/shravana_service.py"
    ) in unit
    assert "Restart=always" in unit
    assert "RestartSec=10s" in unit
    assert "KillMode=mixed" in unit
    assert "KillSignal=SIGTERM" in unit
    assert "TimeoutStopSec=90s" in unit
    assert "Wants=network-online.target shravana-chromium@%i.service" in unit
    assert "After=network-online.target shravana-chromium@%i.service" in unit


def test_chromium_template_binds_cdp_to_loopback_and_restarts():
    unit = (
        ROOT / "systemd" / "shravana-chromium@.service"
    ).read_text(encoding="utf-8")

    assert "User=%i" in unit
    assert "--remote-debugging-address=127.0.0.1" in unit
    assert "--remote-debugging-port=@CDP_PORT@" in unit
    assert "Environment=HOME=@SERVICE_HOME@" in unit
    assert "ExecStartPre=/usr/bin/mkdir -p @CACHE_DIR@" in unit
    assert "--user-data-dir=@PROFILE_DIR@" in unit
    assert "Restart=always" in unit

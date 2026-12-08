import getpass
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import install_service

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def valid_project(tmp_path, monkeypatch):
    shutil.copyfile(ROOT / "config.example.json", tmp_path / "config.json")
    (tmp_path / "shravana_service.py").write_text("", encoding="utf-8")
    python_path = tmp_path / ".venv" / "bin" / "python"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("#!/bin/sh\n", encoding="utf-8")
    python_path.chmod(0o755)
    chromium_path = tmp_path / "chromium"
    chromium_path.write_text("#!/bin/sh\n", encoding="utf-8")
    chromium_path.chmod(0o755)
    monkeypatch.setattr(
        install_service.shutil,
        "which",
        lambda candidate: str(chromium_path) if candidate == "chromium" else None,
    )
    return tmp_path


def test_validate_service_setup_accepts_valid_project(valid_project):
    result = install_service.validate_service_setup(valid_project, getpass.getuser())

    assert result == valid_project.resolve()


def test_validate_service_setup_requires_installed_chromium(valid_project, monkeypatch):
    monkeypatch.setattr(install_service.shutil, "which", lambda candidate: None)

    with pytest.raises(ValueError, match="Install Chrome or Chromium before"):
        install_service.validate_service_setup(valid_project, getpass.getuser())


def test_validate_service_setup_rejects_missing_virtualenv(valid_project):
    (valid_project / ".venv" / "bin" / "python").unlink()

    with pytest.raises(ValueError, match="Required file is missing"):
        install_service.validate_service_setup(valid_project, getpass.getuser())


def test_validate_service_setup_rejects_non_executable_python(valid_project):
    python_path = valid_project / ".venv" / "bin" / "python"
    python_path.chmod(0o644)

    with pytest.raises(ValueError, match="not executable"):
        install_service.validate_service_setup(valid_project, getpass.getuser())


def test_validate_service_setup_validates_json_config(valid_project):
    (valid_project / "config.json").write_text("{", encoding="utf-8")

    with pytest.raises(install_service.ConfigurationError, match="Failed to parse"):
        install_service.validate_service_setup(valid_project, getpass.getuser())


def test_validate_service_setup_rejects_unknown_user(valid_project):
    with pytest.raises(ValueError, match="does not exist"):
        install_service.validate_service_setup(valid_project, "no-such-shravana-user")


def test_validate_service_setup_rejects_invalid_user_name(valid_project):
    with pytest.raises(ValueError, match="Invalid Linux service account"):
        install_service.validate_service_setup(valid_project, "../root")


def test_render_unit_uses_selected_project_path(valid_project):
    rendered = install_service.render_unit(valid_project)

    assert f"WorkingDirectory={valid_project.resolve()}" in rendered
    assert (
        f"ExecStart={valid_project.resolve()}/.venv/bin/python "
        f"{valid_project.resolve()}/shravana_service.py"
    ) in rendered
    assert "%h/shravana" not in rendered


def test_render_browser_unit_binds_configured_port_to_loopback(valid_project):
    rendered = install_service.render_browser_unit(
        valid_project / "chromium",
        9222,
        "/home/opc",
    )

    assert f'ExecStart="{valid_project.resolve()}/chromium"' in rendered
    assert "--remote-debugging-address=127.0.0.1" in rendered
    assert "--remote-debugging-port=9222" in rendered
    assert 'Environment=HOME="/home/opc"' in rendered
    assert 'ExecStartPre=/usr/bin/mkdir -p "/home/opc/.cache/shravana"' in rendered
    assert (
        '--user-data-dir="/home/opc/.cache/shravana/chromium-profile"'
        in rendered
    )
    assert "%h" not in rendered


def test_render_browser_unit_quotes_home_directory_with_spaces(valid_project):
    rendered = install_service.render_browser_unit(
        valid_project / "chromium",
        9222,
        "/home/service account",
    )

    assert 'Environment=HOME="/home/service account"' in rendered
    assert (
        '--user-data-dir="/home/service account/.cache/shravana/chromium-profile"'
        in rendered
    )


def test_cdp_port_rejects_remote_endpoint():
    with pytest.raises(ValueError, match="localhost or 127.0.0.1"):
        install_service.get_cdp_port({"cdp_url": "http://192.0.2.1:9222"})


def test_default_cli_validates_only_without_system_changes(valid_project):
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "install_service.py"),
            "--project-dir",
            str(valid_project),
            "--user",
            getpass.getuser(),
            "--browser-binary",
            str(valid_project / "chromium"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert "Validation passed" in result.stdout
    assert "No files were installed and no service was started" in result.stdout


def test_install_action_writes_unit_and_reloads_systemd(valid_project, tmp_path, monkeypatch):
    destination = tmp_path / "systemd"
    destination.mkdir()
    monkeypatch.setattr(install_service, "SYSTEM_UNIT_DIR", destination)
    calls = []

    def fake_runner(command):
        calls.append(command)
        if command[1] == "install":
            shutil.copyfile(command[-2], command[-1])

    instance = install_service.install_service(
        valid_project,
        getpass.getuser(),
        "install",
        runner=fake_runner,
    )

    assert instance == f"shravana@{getpass.getuser()}.service"
    assert (destination / install_service.UNIT_NAME).is_file()
    assert (destination / install_service.BROWSER_UNIT_NAME).is_file()
    assert calls == [
        [
            "sudo",
            "install",
            "-m",
            "0644",
            calls[0][-2],
            str(destination / install_service.UNIT_NAME),
        ],
        [
            "sudo",
            "install",
            "-m",
            "0644",
            calls[1][-2],
            str(destination / install_service.BROWSER_UNIT_NAME),
        ],
        ["sudo", "systemctl", "daemon-reload"],
    ]


@pytest.mark.parametrize(
    ("action", "expected_systemctl"),
    [
        ("enable", [["sudo", "systemctl", "daemon-reload"], ["sudo", "systemctl", "enable"]]),
        (
            "start",
            [
                ["sudo", "systemctl", "daemon-reload"],
                ["sudo", "systemctl", "enable"],
                ["sudo", "systemctl", "start"],
            ],
        ),
    ],
)
def test_enable_and_start_actions_run_expected_commands(
    valid_project,
    tmp_path,
    monkeypatch,
    action,
    expected_systemctl,
):
    destination = tmp_path / "systemd"
    destination.mkdir()
    monkeypatch.setattr(install_service, "SYSTEM_UNIT_DIR", destination)
    calls = []

    def fake_runner(command):
        calls.append(command)
        if command[1] == "install":
            shutil.copyfile(command[-2], command[-1])

    install_service.install_service(
        valid_project,
        getpass.getuser(),
        action,
        runner=fake_runner,
    )

    systemctl_calls = [call for call in calls if "systemctl" in call]
    assert [call[:3] for call in systemctl_calls] == expected_systemctl
    expected_instances = [
        f"shravana-chromium@{getpass.getuser()}.service",
        f"shravana@{getpass.getuser()}.service",
    ]
    assert systemctl_calls[1][-2:] == expected_instances
    if action == "start":
        assert systemctl_calls[-1][-2:] == expected_instances


def test_existing_unit_is_not_overwritten_without_force(
    valid_project,
    tmp_path,
    monkeypatch,
):
    destination = tmp_path / "systemd"
    destination.mkdir()
    (destination / install_service.UNIT_NAME).write_text("custom", encoding="utf-8")
    monkeypatch.setattr(install_service, "SYSTEM_UNIT_DIR", destination)

    with pytest.raises(ValueError, match="already exist"):
        install_service.install_service(
            valid_project,
            getpass.getuser(),
            "install",
            runner=lambda command: pytest.fail(f"unexpected system command: {command}"),
        )


def test_uninstall_stops_disables_removes_unit_and_reloads_systemd(
    tmp_path,
    monkeypatch,
):
    destination = tmp_path / "systemd"
    destination.mkdir()
    unit_file = destination / install_service.UNIT_NAME
    browser_unit_file = destination / install_service.BROWSER_UNIT_NAME
    unit_file.write_text("[Service]\n", encoding="utf-8")
    browser_unit_file.write_text("[Service]\n", encoding="utf-8")
    monkeypatch.setattr(install_service, "SYSTEM_UNIT_DIR", destination)
    calls = []

    def fake_runner(command):
        calls.append(command)
        if command[1] == "rm":
            Path(command[-1]).unlink()

    instances = install_service.uninstall_service(
        getpass.getuser(),
        runner=fake_runner,
    )

    assert instances == [
        f"shravana@{getpass.getuser()}.service",
        f"shravana-chromium@{getpass.getuser()}.service",
    ]
    assert calls == [
        [
            "sudo",
            "systemctl",
            "disable",
            "--now",
            f"shravana@{getpass.getuser()}.service",
            f"shravana-chromium@{getpass.getuser()}.service",
        ],
        ["sudo", "rm", "--", str(unit_file)],
        ["sudo", "rm", "--", str(browser_unit_file)],
        ["sudo", "systemctl", "daemon-reload"],
    ]
    assert not unit_file.exists()
    assert not browser_unit_file.exists()


def test_uninstall_rejects_missing_unit_without_running_commands(
    tmp_path,
    monkeypatch,
):
    destination = tmp_path / "systemd"
    destination.mkdir()
    monkeypatch.setattr(install_service, "SYSTEM_UNIT_DIR", destination)

    with pytest.raises(ValueError, match="No installed"):
        install_service.uninstall_service(
            getpass.getuser(),
            runner=lambda command: pytest.fail(f"unexpected system command: {command}"),
        )


def test_uninstall_handles_legacy_scraper_only_install(tmp_path, monkeypatch):
    destination = tmp_path / "systemd"
    destination.mkdir()
    unit_file = destination / install_service.UNIT_NAME
    unit_file.write_text("[Service]\n", encoding="utf-8")
    monkeypatch.setattr(install_service, "SYSTEM_UNIT_DIR", destination)
    calls = []

    def fake_runner(command):
        calls.append(command)
        if command[1] == "rm":
            Path(command[-1]).unlink()

    instances = install_service.uninstall_service(
        getpass.getuser(),
        runner=fake_runner,
    )

    assert instances == [f"shravana@{getpass.getuser()}.service"]
    assert calls[0] == [
        "sudo",
        "systemctl",
        "disable",
        "--now",
        f"shravana@{getpass.getuser()}.service",
    ]
    assert not unit_file.exists()


def test_uninstall_does_not_require_project_config(
    tmp_path,
    monkeypatch,
    capsys,
):
    destination = tmp_path / "systemd"
    destination.mkdir()
    (destination / install_service.UNIT_NAME).write_text(
        "[Service]\n",
        encoding="utf-8",
    )
    (destination / install_service.BROWSER_UNIT_NAME).write_text(
        "[Service]\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(install_service, "SYSTEM_UNIT_DIR", destination)
    calls = []

    def fake_runner(command):
        calls.append(command)
        if command[1] == "rm":
            Path(command[-1]).unlink()

    monkeypatch.setattr(install_service, "run_command", fake_runner)
    install_service.main(["--uninstall", "--user", getpass.getuser()])

    assert calls[0][2:4] == ["disable", "--now"]
    assert "Stopped and disabled" in capsys.readouterr().out
    assert not (destination / install_service.UNIT_NAME).exists()
    assert not (destination / install_service.BROWSER_UNIT_NAME).exists()

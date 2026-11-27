"""Contract tests for ``scripts/host-agent.sh`` (``make up``/``make down``).

Every test is offline and side-effect free: no systemd unit, Docker call, curl
probe or agent process is launched. The behavioural tests exercise only
``--dry-run`` and ``ensure-env`` against a throwaway env file, and the Makefile
ordering is checked with ``make -n`` (dry run).
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPOSITORY_ROOT / "scripts" / "host-agent.sh"

SESSION_KEY_PATTERN = re.compile(r"^M24_AGENT_SESSION_KEY=([0-9a-f]{32})$", re.MULTILINE)
ADDED_KEYS = (
    "M24_AGENT_SESSION_KEY",
    "AGENT_SESSIONS_ALLOW_LOCAL_IDENTITY",
    "AUTOWORK_WORKSPACE_SOCKET_DIR",
    "AUTOWORK_CODEX_DEFAULT_MODEL",
    "AUTOWORK_CODEX_REASONING_EFFORT",
)


def _minimal_env(tmp_path: Path, env_file: Path, **overrides: str) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    environment = {
        "HOME": str(home),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "AUTOWORK_ENV_FILE": str(env_file),
        "AUTOWORK_PYTHON": "/usr/bin/python3.12",
    }
    environment.update(overrides)
    return environment


def _run_script(*arguments: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *arguments],
        cwd=REPOSITORY_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _make_dry_run(target: str, tmp_path: Path) -> str:
    home = tmp_path / "make-home"
    home.mkdir(exist_ok=True)
    result = subprocess.run(
        ["make", "-n", target],
        cwd=REPOSITORY_ROOT,
        env={"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_script_is_executable_and_syntactically_valid() -> None:
    assert SCRIPT.is_file()
    assert os.access(SCRIPT, os.X_OK)

    result = subprocess.run(
        ["bash", "-n", str(SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_dry_run_start_prints_the_transient_unit_command(tmp_path: Path) -> None:
    env_file = tmp_path / "agent.env"
    env_file.write_text("AUTOWORK_HOST_AGENT_LOG_LEVEL=DEBUG\n", encoding="utf-8")

    result = _run_script("start", "--dry-run", env=_minimal_env(tmp_path, env_file))

    assert result.returncode == 0, result.stderr
    command = result.stdout
    assert "systemd-run --user" in command
    assert "--unit=autowork-host-agent" in command
    assert "--collect" in command
    assert "--setenv=PATH=" in command
    assert "--setenv=PYTHONPATH=" in command
    assert "--setenv=HOME=" in command
    assert "--working-directory=" in command
    assert "-m sidecars.workspace_agent" in command
    assert "--root " in command
    assert "--socket-dir " in command
    assert "--log-level DEBUG" in command
    assert "--group" not in command


def test_dry_run_nohup_fallback_is_explicit(tmp_path: Path) -> None:
    env_file = tmp_path / "agent.env"
    socket_dir = tmp_path / "run" / "workspace-agent"
    env = _minimal_env(
        tmp_path,
        env_file,
        AUTOWORK_HOST_AGENT_LAUNCHER="nohup",
        AUTOWORK_WORKSPACE_SOCKET_DIR=str(socket_dir),
    )

    result = _run_script("start", "--dry-run", env=env)

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("nohup env ")
    assert "-m sidecars.workspace_agent" in result.stdout
    assert "systemd-run" not in result.stdout
    assert str(socket_dir.parent / "host-agent.pid") in result.stderr
    assert str(socket_dir.parent / "host-agent.log") in result.stderr


def test_disabled_agent_is_a_no_op(tmp_path: Path) -> None:
    env_file = tmp_path / "agent.env"
    env_file.write_text("AUTOWORK_HOST_AGENT_ENABLED=false\n", encoding="utf-8")

    result = _run_script("start", "--dry-run", env=_minimal_env(tmp_path, env_file))

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert "désactivé" in result.stderr
    assert "systemd-run" not in result.stdout + result.stderr


def test_unknown_group_is_omitted_with_a_warning(tmp_path: Path) -> None:
    group = "autowork-test-missing-group-xyz"
    env_file = tmp_path / "agent.env"
    env_file.write_text(f"AUTOWORK_WORKSPACE_GID={group}\n", encoding="utf-8")

    result = _run_script("start", "--dry-run", env=_minimal_env(tmp_path, env_file))

    assert result.returncode == 0, result.stderr
    assert group in result.stderr
    assert "introuvable" in result.stderr
    assert "--group" not in result.stdout


def test_dry_run_never_prints_secret_values(tmp_path: Path) -> None:
    session_key = "0123456789abcdef0123456789abcdef"
    auth_file = "/private/location/codex-auth.json"
    credentials_file = "/private/location/claude-credentials.json"
    env_file = tmp_path / "agent.env"
    env_file.write_text(
        f"M24_AGENT_SESSION_KEY={session_key}\n"
        f"AUTOWORK_CODEX_AUTH_FILE={auth_file}\n"
        f"AUTOWORK_CLAUDE_CREDENTIALS_FILE={credentials_file}\n"
        "AUTOWORK_CODEX_DEFAULT_MODEL=gpt-6-luna\n"
        "OPENAI_BRIDGE_API_KEY=sk-not-for-the-agent\n",
        encoding="utf-8",
    )

    result = _run_script("start", "--dry-run", env=_minimal_env(tmp_path, env_file))

    assert result.returncode == 0, result.stderr
    output = result.stdout + result.stderr
    assert session_key not in output
    assert auth_file not in output
    assert credentials_file not in output
    assert "sk-not-for-the-agent" not in output
    assert "--setenv=AUTOWORK_CODEX_AUTH_FILE=" in result.stdout
    assert "--setenv=AUTOWORK_CLAUDE_CREDENTIALS_FILE=" in result.stdout
    assert "redacted" in result.stdout
    assert "--setenv=AUTOWORK_CODEX_DEFAULT_MODEL=gpt-6-luna" in result.stdout


def test_process_environment_takes_precedence_over_the_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / "agent.env"
    env_file.write_text("AUTOWORK_HOST_AGENT_LOG_LEVEL=DEBUG\n", encoding="utf-8")
    env = _minimal_env(tmp_path, env_file, AUTOWORK_HOST_AGENT_LOG_LEVEL="WARNING")

    result = _run_script("start", "--dry-run", env=env)

    assert result.returncode == 0, result.stderr
    assert "--log-level WARNING" in result.stdout
    assert "DEBUG" not in result.stdout


def test_ensure_env_adds_the_keys_once_and_never_prints_the_key(tmp_path: Path) -> None:
    env_file = tmp_path / "agent.env"
    env = _minimal_env(tmp_path, env_file)

    first = _run_script("ensure-env", env=env)

    assert first.returncode == 0, first.stderr
    text = env_file.read_text(encoding="utf-8")
    for name in ADDED_KEYS:
        assert text.count(f"{name}=") == 1, name
    match = SESSION_KEY_PATTERN.search(text)
    assert match is not None
    key = match.group(1)
    assert key not in first.stdout + first.stderr
    assert "# local single-owner use" in text
    assert "AUTOWORK_CODEX_DEFAULT_MODEL=gpt-6-luna" in text
    assert "AUTOWORK_CODEX_REASONING_EFFORT=xhigh" in text
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600

    second = _run_script("ensure-env", env=env)

    assert second.returncode == 0, second.stderr
    assert env_file.read_text(encoding="utf-8") == text
    assert "ajouté" not in second.stderr


def test_ensure_env_keeps_an_existing_session_key(tmp_path: Path) -> None:
    existing_key = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    env_file = tmp_path / "agent.env"
    env_file.write_text(f"M24_AGENT_SESSION_KEY={existing_key}\n", encoding="utf-8")

    result = _run_script("ensure-env", env=_minimal_env(tmp_path, env_file))

    assert result.returncode == 0, result.stderr
    text = env_file.read_text(encoding="utf-8")
    assert text.count("M24_AGENT_SESSION_KEY=") == 1
    assert existing_key in text
    assert "M24_AGENT_SESSION_KEY" not in result.stderr
    for name in ADDED_KEYS[1:]:
        assert text.count(f"{name}=") == 1, name


def test_makefile_declares_the_host_agent_dependency_before_up() -> None:
    makefile = REPOSITORY_ROOT / "Makefile"
    up_line = re.search(r"^up:.*$", makefile.read_text(encoding="utf-8"), re.MULTILINE)

    assert up_line is not None
    assert "host-agent-up" in up_line.group(0)


def test_stop_never_targets_the_installed_unit() -> None:
    text = SCRIPT.read_text(encoding="utf-8")

    assert "installed_unit=autowork-workspace-agent.service" in text
    assert 'stop "$installed_unit' not in text


def test_make_up_starts_the_agent_before_compose(tmp_path: Path) -> None:
    output = _make_dry_run("up", tmp_path)

    compose_up = output.index("up -d --build --wait")
    assert output.index("scripts/host-agent.sh ensure-env") < compose_up
    assert output.index("scripts/host-agent.sh start") < compose_up


def test_make_down_stops_compose_before_the_agent(tmp_path: Path) -> None:
    output = _make_dry_run("down", tmp_path)
    lines = [line.strip() for line in output.splitlines() if line.strip()]

    compose_down = next(index for index, line in enumerate(lines) if line.endswith(" down"))
    agent_stop = lines.index("scripts/host-agent.sh stop")
    assert compose_down < agent_stop


def test_make_status_reports_the_host_agent(tmp_path: Path) -> None:
    output = _make_dry_run("status", tmp_path)

    assert "scripts/host-agent.sh status" in output
    assert "ps" in output


def test_default_socket_dir_is_short_and_under_the_runtime_directory(tmp_path: Path) -> None:
    runtime = tmp_path / "xdg"
    runtime.mkdir()
    env = _minimal_env(tmp_path, tmp_path / "agent.env", XDG_RUNTIME_DIR=str(runtime))

    result = _run_script("--dry-run", "start", env=env)

    assert result.returncode == 0, result.stderr
    assert f"--socket-dir {runtime}/autowork-workspace" in result.stdout


def test_start_refuses_a_socket_dir_too_long_for_session_sockets(tmp_path: Path) -> None:
    # Every session binds <socket-dir>/sessions/<uuid>/ipc/broker.sock (62 bytes
    # of suffix); the kernel limit is 107, so a 60-byte directory is refused
    # before anything is launched (no systemd unit, no process).
    long_dir = tmp_path / ("s" * 60)
    env = _minimal_env(
        tmp_path, tmp_path / "agent.env", AUTOWORK_WORKSPACE_SOCKET_DIR=str(long_dir)
    )

    result = _run_script("start", env=env)

    assert result.returncode == 1
    assert "trop long" in result.stderr
    assert "secret_unavailable" in result.stderr
    assert not long_dir.exists()


def test_dry_run_only_warns_about_a_long_socket_dir(tmp_path: Path) -> None:
    long_dir = tmp_path / ("s" * 60)
    env = _minimal_env(
        tmp_path, tmp_path / "agent.env", AUTOWORK_WORKSPACE_SOCKET_DIR=str(long_dir)
    )

    result = _run_script("--dry-run", "start", env=env)

    assert result.returncode == 0, result.stderr
    assert "avertissement" in result.stderr
    assert "trop long" in result.stderr

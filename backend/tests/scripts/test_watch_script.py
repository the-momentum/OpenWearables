"""scripts/watch.sh (`make watch`) recreates env_file services when backend/config/.env changes."""

import os
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SERVICES = ["app", "celery-worker", "celery-beat", "flower", "svix-server"]


def _write_stub_docker(bin_dir: Path, log_file: Path, watch_pid_file: Path) -> None:
    stub = bin_dir / "docker"
    stub.write_text(
        "#!/bin/sh\n"
        f'LOG="{log_file}"\n'
        f'WATCH_PID_FILE="{watch_pid_file}"\n'
        'printf "%s\\n" "$*" >> "$LOG"\n'
        'if [ "$1" = "compose" ]; then\n'
        "  shift\n"
        '  for arg in "$@"; do\n'
        '    if [ "$arg" = "watch" ]; then\n'
        '      printf "%s\\n" "$$" > "$WATCH_PID_FILE"\n'
        "      trap 'exit 0' INT TERM\n"
        "      while true; do sleep 1; done\n"
        "    fi\n"
        "  done\n"
        "fi\n"
        "exit 0\n"
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)


def _start_watch(tmp_path: Path) -> tuple[subprocess.Popen[str], Path, Path, Path]:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "backend" / "config").mkdir(parents=True)
    (repo / "backend" / "app").mkdir(parents=True)
    shutil.copy(_REPO_ROOT / "scripts" / "watch.sh", repo / "scripts" / "watch.sh")
    env_file = repo / "backend" / "config" / ".env"
    env_file.write_text("LOG_LEVEL=INFO\n")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "docker.log"
    watch_pid_file = tmp_path / "watch.pid"
    _write_stub_docker(bin_dir, log_file, watch_pid_file)

    proc = subprocess.Popen(
        ["sh", str(repo / "scripts" / "watch.sh")],
        cwd=repo,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return proc, env_file, log_file, watch_pid_file


def _wait_for_log(log_file: Path, needle: str, timeout: float) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        text = log_file.read_text() if log_file.exists() else ""
        if needle in text:
            return text
        time.sleep(0.1)
    raise AssertionError(f"{needle!r} not found in docker log: {log_file.read_text() if log_file.exists() else ''!r}")


def _pid_is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _stop_watch(proc: subprocess.Popen[str], watch_pid_file: Path) -> None:
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    if watch_pid_file.exists():
        watch_pid = int(watch_pid_file.read_text().strip())
        deadline = time.time() + 5
        while time.time() < deadline and _pid_is_running(watch_pid):
            time.sleep(0.1)


def test_recreates_env_services_when_backend_env_changes(tmp_path: Path) -> None:
    proc, env_file, log_file, watch_pid_file = _start_watch(tmp_path)
    try:
        _wait_for_log(log_file, "watch", 5)
        env_file.write_text("LOG_LEVEL=DEBUG\n")
        _wait_for_log(log_file, "--force-recreate", 8)
        log_text = _wait_for_log(log_file, " start ", 8)

        recreate_line = next(line for line in log_text.splitlines() if "--force-recreate" in line)
        assert "--no-deps" in recreate_line
        assert "--no-build" in recreate_line
        assert "--no-start" in recreate_line
        for service in _SERVICES:
            assert service in recreate_line.split()

        start_line = next(line for line in log_text.splitlines() if " start " in f" {line} ")
        for service in _SERVICES:
            assert service in start_line.split()
        assert any(" cp " in f" {line} " for line in log_text.splitlines())
    finally:
        _stop_watch(proc, watch_pid_file)


def test_sigterm_stops_wrapper_and_compose_watch(tmp_path: Path) -> None:
    proc, _env_file, log_file, watch_pid_file = _start_watch(tmp_path)
    try:
        _wait_for_log(log_file, "watch", 5)
        deadline = time.time() + 5
        while time.time() < deadline and not watch_pid_file.exists():
            time.sleep(0.1)
        assert watch_pid_file.exists()
        watch_pid = int(watch_pid_file.read_text().strip())
        assert _pid_is_running(watch_pid)

        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5)

        deadline = time.time() + 5
        while time.time() < deadline and _pid_is_running(watch_pid):
            time.sleep(0.1)
        assert proc.returncode is not None
        assert not _pid_is_running(watch_pid)
    finally:
        _stop_watch(proc, watch_pid_file)

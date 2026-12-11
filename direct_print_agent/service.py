"""Run the agent in the background, started with the computer, without extra libraries.

- Windows: a scheduled task. By default it starts when the user logs on (it then sees the same printers as
  the user, including per-user network printers). With `at_startup` it runs as SYSTEM when Windows starts,
  for computers nobody logs on to; SYSTEM only sees printers installed for the whole machine.
- Linux: a systemd unit that restarts the agent if it stops.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

TASK_NAME = "DirectPrintAgent"
UNIT_NAME = "direct-print-agent.service"
UNIT_PATH = Path("/etc/systemd/system") / UNIT_NAME
LAUNCHER = Path(__file__).resolve().parent.parent / "run_agent.py"
MAX_TASK_COMMAND = 261  # schtasks /TR limit


class ServiceError(Exception):
    pass


def windowless_python(executable: str = sys.executable) -> str:
    """pythonw.exe runs without a console window; fall back to python.exe if it is missing."""
    path = Path(executable)
    candidate = path.with_name("pythonw.exe")
    return str(candidate) if candidate.exists() else str(path)


def task_command(python: str, config: Path, launcher: Path = LAUNCHER) -> str:
    command = f'"{python}" "{launcher}" --service --config "{config}"'
    if len(command) > MAX_TASK_COMMAND:
        raise ServiceError("The agent folder path is too long for a scheduled task: move it to a shorter path")
    return command


def schtasks_create_args(command: str, at_startup: bool = False) -> list[str]:
    args = ["schtasks", "/Create", "/F", "/TN", TASK_NAME, "/TR", command]
    if at_startup:
        args += ["/SC", "ONSTART", "/RU", "SYSTEM"]
    else:
        args += ["/SC", "ONLOGON", "/RL", "LIMITED"]
    return args


def systemd_unit(python: str, config: Path, user: str, launcher: Path = LAUNCHER) -> str:
    return f"""[Unit]
Description=Direct Print agent for Odoo
After=network-online.target cups.service
Wants=network-online.target

[Service]
ExecStart={python} {launcher.as_posix()} --service --config {config.as_posix()}
User={user}
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
"""


def _run(args: list[str]) -> str:
    res = subprocess.run(args, capture_output=True, text=True, check=False)
    if res.returncode:
        raise ServiceError((res.stderr or res.stdout).strip() or f"{args[0]} failed")
    return res.stdout.strip()


def install(config: Path, at_startup: bool = False, user: str = "root") -> str:
    """Install and start the service. Returns a message for the user."""
    config = config.resolve()
    if sys.platform == "win32":
        _run(schtasks_create_args(task_command(windowless_python(), config), at_startup))
        _run(["schtasks", "/Run", "/TN", TASK_NAME])
        when = "when Windows starts (as SYSTEM)" if at_startup else "when you log on"
        return f"Scheduled task {TASK_NAME} installed: the agent starts {when} and is running now."
    UNIT_PATH.write_text(systemd_unit(sys.executable, config, user), encoding="utf-8")
    _run(["systemctl", "daemon-reload"])
    _run(["systemctl", "enable", "--now", UNIT_NAME])
    return f"Service {UNIT_NAME} installed and running (logs: journalctl -u {UNIT_NAME})."


def uninstall() -> str:
    if sys.platform == "win32":
        subprocess.run(["schtasks", "/End", "/TN", TASK_NAME], capture_output=True, check=False)
        _run(["schtasks", "/Delete", "/F", "/TN", TASK_NAME])
        return f"Scheduled task {TASK_NAME} removed."
    _run(["systemctl", "disable", "--now", UNIT_NAME])
    UNIT_PATH.unlink(missing_ok=True)
    _run(["systemctl", "daemon-reload"])
    return f"Service {UNIT_NAME} removed."

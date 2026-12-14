# Copyright 2026 Fernando Magdaleno Delgado
# License MIT (see the LICENSE file).
"""Run the agent in the background, started with the computer, without extra libraries.

- Windows: a scheduled task. By default it starts when the user logs on (it then sees the same printers as
  the user, including per-user network printers). With `at_startup` it runs as SYSTEM when Windows starts,
  for computers nobody logs on to; SYSTEM only sees printers installed for the whole machine.
- Linux: a systemd unit that restarts the agent if it stops.
"""

from __future__ import annotations

import ctypes
import getpass
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from xml.sax.saxutils import escape

TASK_NAME = "DirectPrintAgent"
UNIT_NAME = "direct-print-agent.service"
UNIT_PATH = Path("/etc/systemd/system") / UNIT_NAME
LAUNCHER = Path(__file__).resolve().parent.parent / "run_agent.py"


class ServiceError(Exception):
    pass


def windowless_python(executable: str = sys.executable) -> str:
    """pythonw.exe runs without a console window; fall back to python.exe if it is missing."""
    path = Path(executable)
    candidate = path.with_name("pythonw.exe")
    return str(candidate) if candidate.exists() else str(path)


# --- Windows ---


def current_windows_user() -> str:
    domain = os.environ.get("USERDOMAIN", "")
    return f"{domain}\\{getpass.getuser()}" if domain else getpass.getuser()


def task_xml(python: str, config: Path, at_startup: bool = False, user: str = "", launcher: Path = LAUNCHER) -> str:
    """The scheduled task. Written as XML because `schtasks /Create` cannot change its defaults: Windows would stop
    the agent after 3 days, and would not start it on a laptop running on battery."""
    if at_startup:
        trigger = "<BootTrigger><Enabled>true</Enabled></BootTrigger>"
        principal = "<UserId>S-1-5-18</UserId>"  # SYSTEM, whatever the language of Windows
    else:
        trigger = f"<LogonTrigger><Enabled>true</Enabled><UserId>{escape(user)}</UserId></LogonTrigger>"
        principal = f"<UserId>{escape(user)}</UserId><LogonType>InteractiveToken</LogonType>"
    arguments = escape(f'"{launcher}" --service --config "{config}"')
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Direct Print agent for Odoo</Description></RegistrationInfo>
  <Triggers>{trigger}</Triggers>
  <Principals><Principal id="Agent">{principal}<RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Agent">
    <Exec>
      <Command>{escape(python)}</Command>
      <Arguments>{arguments}</Arguments>
      <WorkingDirectory>{escape(str(launcher.parent))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _is_admin() -> bool:
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def protect_folder_args(folder: Path) -> list[str]:
    """Only SYSTEM and administrators may change the program; everyone else may read it. Accounts by SID, which
    does not depend on the language of Windows."""
    return [
        "icacls",
        str(folder),
        "/inheritance:r",
        "/grant:r",
        "*S-1-5-18:(OI)(CI)F",
        "*S-1-5-32-544:(OI)(CI)F",
        "*S-1-5-32-545:(OI)(CI)RX",
    ]


def _install_windows(config: Path, at_startup: bool) -> str:
    python = windowless_python()
    note = ""
    if at_startup and not _is_admin():  # before touching anything
        raise ServiceError("Starting with Windows needs administrator rights: open the console as administrator")
    if at_startup:
        # SYSTEM runs what is in this folder. A folder created in C:\ can be changed by any user of the computer,
        # who could then run anything as SYSTEM.
        folder = LAUNCHER.parent
        if Path(python).resolve().is_relative_to(folder):
            # The owner could undo it: administrators own it from now on.
            _run(["icacls", str(folder), "/setowner", "*S-1-5-32-544", "/T", "/Q"])
            _run(protect_folder_args(folder))
            # What is inside only has the permissions of the folder, not others it had of its own.
            _run(["icacls", str(folder / "*"), "/reset", "/T", "/Q"])
            note = f"\nFrom now on only administrators can change {folder}."
        else:
            note = f"\nMake sure only administrators can change {folder} and {Path(python).parent}: SYSTEM runs them."
    xml = task_xml(python, config, at_startup, current_windows_user())
    fd, path = tempfile.mkstemp(suffix=".xml", prefix="direct_print_")
    try:
        with os.fdopen(fd, "w", encoding="utf-16") as fh:
            fh.write(xml)
        # An agent already running (maybe an older version) would go on with the old program and a revoked token, and
        # Windows would not start the new one.
        ended = subprocess.run(["schtasks", "/End", "/TN", TASK_NAME], capture_output=True, check=False)
        if not ended.returncode:
            time.sleep(2)
        _run(["schtasks", "/Create", "/F", "/TN", TASK_NAME, "/XML", path])
    finally:
        Path(path).unlink(missing_ok=True)
    _run(["schtasks", "/Run", "/TN", TASK_NAME])
    when = "when Windows starts (as SYSTEM)" if at_startup else "when you log on"
    return f"Scheduled task {TASK_NAME} installed: the agent starts {when} and is running now.{note}"


# --- Linux ---


def systemd_quote(value: str, command: bool = False) -> str:
    """One argument of ExecStart, whatever characters it has (systemd.service(5), «Command lines»)."""
    value = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if not command:  # variables are not replaced in the program itself
        value = value.replace("$", "$$")
    return f'"{value}"'


def systemd_unit(python: str, config: Path, user: str, launcher: Path = LAUNCHER) -> str:
    command = " ".join(
        [
            systemd_quote(python, command=True),
            systemd_quote(launcher.as_posix()),
            "--service",
            "--config",
            systemd_quote(config.as_posix()),
        ]
    )
    return f"""[Unit]
Description=Direct Print agent for Odoo
After=network-online.target cups.service
Wants=network-online.target

[Service]
ExecStart={command}
User={user}
Restart=always
RestartSec=10
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
"""


def install_command(config: Path) -> str:
    return f'sudo "{sys.executable}" "{LAUNCHER}" --install-service --config "{config}"'


def _install_linux(config: Path) -> str:
    # The service runs as the owner of the configuration: the one who can read the token and write the log.
    try:
        user = config.owner()
    except (OSError, KeyError) as exc:
        raise ServiceError(f"Cannot read {config}: pair the agent first") from exc
    try:
        UNIT_PATH.write_text(systemd_unit(sys.executable, config, user), encoding="utf-8")
    except PermissionError as exc:
        raise ServiceError(
            f"Installing the service needs administrator rights. Run:\n  {install_command(config)}"
        ) from exc
    except OSError as exc:
        raise ServiceError(f"Cannot write {UNIT_PATH} (is systemd in use?): {exc}") from exc
    _run(["systemctl", "daemon-reload"])
    _run(["systemctl", "enable", "--now", UNIT_NAME])
    _run(["systemctl", "restart", UNIT_NAME])  # if it was already running, with the new unit
    return f"Service {UNIT_NAME} installed and running as {user} (logs: journalctl -u {UNIT_NAME})."


# --- Both ---


def _run(args: list[str]) -> str:
    try:
        res = subprocess.run(args, capture_output=True, text=True, errors="replace", check=False)
    except OSError as exc:
        raise ServiceError(f"Cannot run {args[0]}: {exc}") from exc
    if res.returncode:
        raise ServiceError((res.stderr or res.stdout).strip() or f"{args[0]} failed")
    return res.stdout.strip()


def install(config: Path, at_startup: bool = False) -> str:
    """Install and start the service. Returns a message for the user."""
    config = config.resolve()
    if sys.platform == "win32":
        return _install_windows(config, at_startup)
    return _install_linux(config)


def uninstall() -> str:
    if sys.platform == "win32":
        subprocess.run(["schtasks", "/End", "/TN", TASK_NAME], capture_output=True, check=False)
        _run(["schtasks", "/Delete", "/F", "/TN", TASK_NAME])
        return f"Scheduled task {TASK_NAME} removed."
    _run(["systemctl", "disable", "--now", UNIT_NAME])
    try:
        UNIT_PATH.unlink(missing_ok=True)
    except OSError as exc:
        raise ServiceError(f"Cannot remove {UNIT_PATH}: {exc}") from exc
    _run(["systemctl", "daemon-reload"])
    return f"Service {UNIT_NAME} removed."

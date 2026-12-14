# Copyright 2026 Fernando Magdaleno Delgado
# License MIT (see the LICENSE file).
"""Printer backends: pure Python, no Odoo.

Two kinds of printers:
- "pdf": a queue of the operating system (CUPS on Linux/macOS, the spooler on Windows).
- "raw": a network label printer that takes raw ZPL on TCP port 9100 (`tcp://host:port`).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

RAW_TIMEOUT = 15  # to connect
RAW_STALLED = 30  # the printer takes nothing more: no paper, paused...
RAW_CHUNK = 16 * 1024
RAW_GOODBYE = 3  # how long to wait for the printer to close the connection after the last byte
PDF_TIMEOUT = 120
PDF_MAX_TIMEOUT = 480
WATCH_SECONDS = 5  # while a program prints, look this often whether the job is still ours
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # Windows: programs would flash a console on the screen


class PrintError(Exception):
    """`uncertain`: it failed once the printer may already have part of the document."""

    def __init__(self, message: str, uncertain: bool = False):
        super().__init__(message)
        self.uncertain = uncertain


@dataclass(frozen=True)
class Printer:
    key: str
    name: str
    kind: str  # "pdf" or "raw"
    status: str = "unknown"  # ready, paused, paper, offline, error, unknown

    def as_dict(self) -> dict:
        return {"key": self.key, "name": self.name, "kind": self.kind, "status": self.status}


# Windows Get-Printer PrinterStatus values -> our statuses
WINDOWS_STATUS = {
    "Normal": "ready",
    "Printing": "ready",
    "Processing": "ready",
    "Busy": "ready",
    "IOActive": "ready",
    "Waiting": "ready",
    "WarmingUp": "ready",
    "PowerSave": "ready",
    "Initialization": "ready",
    "TonerLow": "ready",
    "Paused": "paused",
    "PaperOut": "paper",
    "PaperJam": "paper",
    "PaperProblem": "paper",
    "ManualFeed": "paper",
    "Offline": "offline",
    "NotAvailable": "offline",
    "ServerUnknown": "offline",
}


def raw_status(key: str, timeout: float = 2) -> str:
    """A network label printer is "ready" if its port answers. Connecting without sending prints nothing."""
    try:
        host, port = parse_raw_address(key)
        with socket.create_connection((host, port), timeout=timeout):
            return "ready"
    except (OSError, PrintError):
        return "offline"


def parse_raw_address(key: str) -> tuple[str, int]:
    """`tcp://10.0.0.5:9100` -> ("10.0.0.5", 9100)."""
    if not key.startswith("tcp://"):
        raise PrintError(f"Not a raw printer address: {key}")
    host, _sep, port = key[6:].rpartition(":")
    if not host:
        host, port = key[6:], "9100"
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise PrintError(f"Invalid port in {key}")
    return host.strip("[]"), int(port)


def go_on() -> None:
    """What the backends call while they print. The agent gives one that raises PrintError to stop them."""


def send_raw(
    key: str, data: bytes, timeout: float = RAW_TIMEOUT, copies: int = 1, check: Callable[[], None] = go_on
) -> None:
    host, port = parse_raw_address(key)
    try:
        conn = socket.create_connection((host, port), timeout=timeout)
    except OSError as exc:
        raise PrintError(f"Cannot reach {host}:{port}: {exc}") from exc
    try:
        with conn:
            # In small pieces with a small buffer. Windows would otherwise take the whole document at once and call it
            # sent, and the time limit would be for all of it instead of for a printer that stopped reading.
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, RAW_CHUNK * 4)
            conn.settimeout(max(timeout, RAW_STALLED))
            view = memoryview(data)
            for _copy in range(copies):  # one by one, instead of building all of them in memory
                for start in range(0, len(view), RAW_CHUNK):
                    check()
                    conn.sendall(view[start : start + RAW_CHUNK])
            _say_goodbye(conn)
    except OSError as exc:
        raise PrintError(f"The connection with {host}:{port} was lost while printing: {exc}", uncertain=True) from exc


def _say_goodbye(conn: socket.socket) -> None:
    """Wait a moment for the printer to close: if it breaks the connection instead, the last part did not arrive.

    A printer that says nothing is fine: many only close when the labels are out.
    """
    conn.shutdown(socket.SHUT_WR)
    deadline = time.monotonic() + RAW_GOODBYE
    while (left := deadline - time.monotonic()) > 0:
        conn.settimeout(left)
        try:
            if not conn.recv(4096):
                return
        except TimeoutError:
            return


def list_system_printers() -> list[Printer]:
    """Printers installed in this computer. Raises PrintError if they cannot be read: it is not the same as
    having none."""
    if sys.platform == "win32":
        return _list_windows()
    return _list_cups()


def document_suffix(data: bytes) -> str:
    """File extension from the content: carriers send PDF, but some send PNG or JPEG labels."""
    if data.startswith(b"%PDF"):
        return ".pdf"
    if data.startswith(b"\x89PNG"):
        return ".png"
    if data.startswith(b"\xff\xd8"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    raise PrintError("Unsupported document: not a PDF or an image")


def print_pdf(
    key: str,
    data: bytes,
    title: str = "Odoo",
    settings: str = "noscale",
    copies: int = 1,
    duplex: bool = False,
    paper_bin: str = "",
    check: Callable[[], None] = go_on,
) -> None:
    """Print a PDF (or an image) on a system printer.

    `settings` (Windows/SumatraPDF): "noscale" keeps the real size, right for labels; "fit" shrinks to the paper.
    """
    suffix = document_suffix(data)
    if sys.platform == "win32":
        _print_pdf_windows(key, data, suffix, sumatra_settings(settings, copies, duplex, paper_bin), copies, check)
    else:
        _print_pdf_cups(key, data, title, copies, duplex, paper_bin)


PAPER_BIN_RE = re.compile(r"^[\w .\-]{1,64}$")  # the same rule as Odoo: drivers have names like "Alimentación"


def safe_paper_bin(paper_bin: str) -> str:
    """Odoo validates tray names; check again, since they end up in a command line."""
    paper_bin = (paper_bin or "").strip()
    if paper_bin and not PAPER_BIN_RE.match(paper_bin):
        raise PrintError(f"Invalid paper tray {paper_bin!r}")
    return paper_bin


def sumatra_settings(base: str, copies: int = 1, duplex: bool = False, paper_bin: str = "") -> str:
    parts = [part for part in (base or "").split(",") if part]
    if paper_bin:
        parts.append(f"bin={safe_paper_bin(paper_bin)}")
    if copies > 1:
        parts.append(f"{copies}x")
    if duplex:
        parts.append("duplexlong")
    return ",".join(parts) or "noscale"


def cups_command(key: str, title: str, copies: int = 1, duplex: bool = False, paper_bin: str = "") -> list[str]:
    args = ["lp", "-d", key, "-t", title[:100], "-n", str(copies)]
    if duplex:
        args += ["-o", "sides=two-sided-long-edge"]
    if paper_bin:
        args += ["-o", f"InputSlot={safe_paper_bin(paper_bin)}"]
    return [*args, "-"]


# --- CUPS (Linux / macOS) ---


def _list_cups() -> list[Printer]:
    if not shutil.which("lpstat"):
        # Not the same as having no printers: it may be missing only for the service, or while CUPS is updated.
        raise PrintError("lpstat was not found: install the CUPS client to use the printers of this computer")
    try:
        res = subprocess.run(
            ["lpstat", "-p"], capture_output=True, text=True, timeout=10, check=False, env={**os.environ, "LC_ALL": "C"}
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PrintError(f"CUPS does not answer: {exc}") from exc
    if res.returncode and "No destinations added" not in res.stderr:
        raise PrintError(f"CUPS does not answer: {res.stderr.strip() or res.returncode}")
    return parse_lpstat(res.stdout)


def parse_lpstat(out: str) -> list[Printer]:
    """`lpstat -p` lines: "printer NAME is idle.  enabled since ...", "printer NAME disabled since ..."."""
    result = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[0] != "printer":
            continue
        rest = " ".join(parts[2:])
        status = (
            "paused"
            if rest.startswith("disabled")
            else "ready"
            if ("idle" in rest or "printing" in rest)
            else "unknown"
        )
        result.append(Printer(key=parts[1], name=parts[1], kind="pdf", status=status))
    return result


def _print_pdf_cups(
    key: str, data: bytes, title: str, copies: int = 1, duplex: bool = False, paper_bin: str = ""
) -> None:
    command = cups_command(key, title, copies, duplex, paper_bin)
    try:
        res = subprocess.run(command, input=data, capture_output=True, timeout=60, check=False)
    except subprocess.TimeoutExpired as exc:
        raise PrintError("CUPS did not take the document in 1 minute", uncertain=True) from exc
    if res.returncode:
        raise PrintError(res.stderr.decode(errors="replace").strip() or "lp failed")


# --- Windows ---


def _list_windows() -> list[Printer]:
    # -InputObject, so that no printers is "[]" and an empty answer can only be a failure.
    command = (
        "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; "
        "$p = @(Get-Printer | ForEach-Object { @{n=$_.Name; s=[string]$_.PrinterStatus} }); "
        "ConvertTo-Json -Compress -InputObject $p"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            timeout=30,
            check=False,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PrintError(f"Windows did not list its printers: {exc}") from exc
    if res.returncode:
        detail = res.stderr.decode("utf-8", errors="replace").strip()
        raise PrintError(f"Windows did not list its printers: {detail[:300] or res.returncode}")
    return parse_windows_printers(res.stdout.decode("utf-8", errors="replace"))


def parse_windows_printers(out: str) -> list[Printer]:
    try:
        data = json.loads(out.strip())
    except ValueError as exc:
        raise PrintError("Windows did not list its printers: unexpected answer") from exc
    if isinstance(data, dict):
        data = [data]
    return [
        Printer(key=item["n"], name=item["n"], kind="pdf", status=WINDOWS_STATUS.get(item.get("s"), "error"))
        for item in data
        if isinstance(item, dict) and item.get("n")
    ]


def find_sumatra() -> str | None:
    """SumatraPDF: Windows has no built-in way to print a PDF silently.

    Looked up in SUMATRA_PDF, next to the agent (bin/), in the usual install folders and in PATH.
    """
    agent_dir = Path(__file__).resolve().parent.parent
    candidates = [os.environ.get("SUMATRA_PDF"), agent_dir / "bin" / "SumatraPDF.exe"]
    for var in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
        if os.environ.get(var):
            candidates.append(Path(os.environ[var]) / "SumatraPDF" / "SumatraPDF.exe")
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(candidate)
    return shutil.which("SumatraPDF") or shutil.which("SumatraPDF.exe")


def sumatra_command(sumatra: str, printer: str, path: str, settings: str) -> list[str]:
    return [sumatra, "-print-to", printer, "-print-settings", settings, "-silent", "-exit-on-print", path]


def pdf_timeout(size: int, copies: int = 1) -> int:
    """Long documents take their time, above all with slow drivers: stopping one half way wastes paper."""
    return min(PDF_TIMEOUT + 60 * (size // 1_000_000) + 5 * copies, PDF_MAX_TIMEOUT)


def _run_watched(command: list[str], timeout: float, check: Callable[[], None]) -> int:
    """Run a program to its end and return its exit code. It is stopped if it takes too long or `check` raises."""
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + timeout
    try:
        while True:
            left = deadline - time.monotonic()
            try:
                return process.wait(max(min(left, WATCH_SECONDS), 0))
            except subprocess.TimeoutExpired:
                if left <= WATCH_SECONDS:
                    raise
            check()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def _print_pdf_windows(
    key: str, data: bytes, suffix: str, settings: str, copies: int = 1, check: Callable[[], None] = go_on
) -> None:
    sumatra = find_sumatra()
    if not sumatra:
        raise PrintError("SumatraPDF not found: put SumatraPDF.exe in the agent's bin folder or set SUMATRA_PDF")
    fd, path = tempfile.mkstemp(suffix=suffix, prefix="direct_print_")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        timeout = pdf_timeout(len(data), copies)
        try:
            code = _run_watched(sumatra_command(sumatra, key, path, settings), timeout, check)
        except subprocess.TimeoutExpired as exc:
            raise PrintError(f"SumatraPDF did not finish in {timeout} seconds", uncertain=True) from exc
        if code:
            if not _is_installed(key):
                raise PrintError(f"Printer {key!r} is not installed on this computer (or the agent cannot see it)")
            # It does not say how far it got: some pages may already be on their way to the printer.
            raise PrintError(
                f"SumatraPDF could not print (exit code {code}): check the printer and its driver",
                uncertain=True,
            )
    finally:
        # Windows refuses to delete a file that is still open (e.g. by an antivirus). It has been printed: failing
        # now would print it again.
        with contextlib.suppress(OSError):
            os.unlink(path)


def _is_installed(key: str) -> bool:
    try:
        return key in {p.key for p in _list_windows()}
    except PrintError:
        return True  # unknown: do not blame the name

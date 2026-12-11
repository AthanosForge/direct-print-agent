"""Printer backends: pure Python, no Odoo.

Two kinds of printers:
- "pdf": a queue of the operating system (CUPS on Linux/macOS, the spooler on Windows).
- "raw": a network label printer that takes raw ZPL on TCP port 9100 (`tcp://host:port`).
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

RAW_TIMEOUT = 15


class PrintError(Exception):
    pass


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


def send_raw(key: str, data: bytes, timeout: float = RAW_TIMEOUT) -> None:
    host, port = parse_raw_address(key)
    try:
        with socket.create_connection((host, port), timeout=timeout) as conn:
            conn.sendall(data)
    except OSError as exc:
        raise PrintError(f"Cannot reach {host}:{port}: {exc}") from exc


def list_system_printers() -> list[Printer]:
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
) -> None:
    """Print a PDF (or an image) on a system printer.

    `settings` (Windows/SumatraPDF): "noscale" keeps the real size, right for labels; "fit" shrinks to the paper.
    """
    suffix = document_suffix(data)
    if sys.platform == "win32":
        _print_pdf_windows(key, data, suffix, sumatra_settings(settings, copies, duplex, paper_bin))
    else:
        _print_pdf_cups(key, data, title, copies, duplex, paper_bin)


PAPER_BIN_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 .-_")


def safe_paper_bin(paper_bin: str) -> str:
    """Odoo validates tray names; check again, since they end up in a command line."""
    paper_bin = (paper_bin or "").strip()
    if len(paper_bin) > 64 or not set(paper_bin) <= PAPER_BIN_CHARS:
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
        return []
    out = subprocess.run(
        ["lpstat", "-p"], capture_output=True, text=True, timeout=10, check=False, env={**os.environ, "LC_ALL": "C"}
    ).stdout
    return parse_lpstat(out)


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
    res = subprocess.run(
        cups_command(key, title, copies, duplex, paper_bin), input=data, capture_output=True, timeout=60, check=False
    )
    if res.returncode:
        raise PrintError(res.stderr.decode(errors="replace").strip() or "lp failed")


# --- Windows ---


def _list_windows() -> list[Printer]:
    res = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
            "@(Get-Printer | ForEach-Object { @{n=$_.Name; s=[string]$_.PrinterStatus} }) | ConvertTo-Json -Compress",
        ],
        capture_output=True,
        timeout=30,
        check=False,
    )
    return parse_windows_printers(res.stdout.decode("utf-8", errors="replace"))


def parse_windows_printers(out: str) -> list[Printer]:
    out = out.strip()
    if not out:
        return []
    try:
        data = json.loads(out)
    except ValueError:
        return []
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


def _print_pdf_windows(key: str, data: bytes, suffix: str, settings: str) -> None:
    sumatra = find_sumatra()
    if not sumatra:
        raise PrintError("SumatraPDF not found: put SumatraPDF.exe in the agent's bin folder or set SUMATRA_PDF")
    fd, path = tempfile.mkstemp(suffix=suffix, prefix="direct_print_")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        try:
            res = subprocess.run(
                sumatra_command(sumatra, key, path, settings), capture_output=True, timeout=120, check=False
            )
        except subprocess.TimeoutExpired as exc:
            raise PrintError("SumatraPDF did not finish in 2 minutes") from exc
        if res.returncode:
            if key not in {p.key for p in _list_windows()}:
                raise PrintError(f"Printer {key!r} is not installed on this computer (or the agent cannot see it)")
            raise PrintError(
                f"SumatraPDF could not print (exit code {res.returncode}): check the printer and its driver"
            )
    finally:
        os.unlink(path)

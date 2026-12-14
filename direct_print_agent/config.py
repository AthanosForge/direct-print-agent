# Copyright 2026 Fernando Magdaleno Delgado
# License MIT (see the LICENSE file).
"""The agent's configuration file: server, token and label printers."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Callable
from pathlib import Path

from . import secret
from .agent import Settings
from .client import OdooClient, clean_url
from .printers import Printer

_logger = logging.getLogger(__name__)


def server_of(config: dict) -> dict:
    """The Odoo a configuration points to. A token is only good for the one it was paired with."""
    try:
        url = clean_url(config.get("url") or "")
    except ValueError:
        url = ""
    return {"url": url, "db": config.get("db") or ""}


def load_config(path: Path) -> dict:
    """Raises ValueError if the file is not a configuration. A token that cannot be decrypted (the file comes from
    another computer, or Windows was installed again) is dropped: pairing again is the way out."""
    # utf-8-sig: Notepad and PowerShell may add a mark at the beginning.
    config = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    if not isinstance(config, dict):
        raise ValueError("it is not a configuration")
    raw_printers = config.get("raw_printers") or {}
    if not isinstance(raw_printers, dict) or not all(isinstance(key, str) for key in raw_printers.values()):
        raise ValueError("raw_printers must have the name and the address of each printer")
    for name in ("url", "db", "token", "pdf_settings"):
        if not isinstance(config.get(name) or "", str):
            raise ValueError(f"{name} must be a text")
    if "token_dpapi" in config:
        try:
            config["token"] = secret.unprotect(config.pop("token_dpapi"))
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            _logger.warning("The token in %s is not from this computer (%s): pair the agent again", path, exc)
    if config.get("token"):
        config.setdefault("paired_with", server_of(config))  # configurations from before 0.3.0
    return config


def paired(config: dict) -> bool:
    """Whether the token may be used: it must never be sent to a server it was not created for."""
    return bool(config.get("token")) and config.get("paired_with") == server_of(config)


def save_config(path: Path, config: dict) -> None:
    stored = dict(config)
    if stored.get("token") and secret.available():
        stored["token_dpapi"] = secret.protect(stored.pop("token"))  # never in clear text on Windows
    # In one step, so a running service never reads half a file; private from the start, since it holds the token.
    fd, temporary = tempfile.mkstemp(dir=path.resolve().parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(stored, fh, indent=2)
        if path.exists() and hasattr(os, "chown"):  # keep the owner: the Linux service runs as them
            os.chown(temporary, path.stat().st_uid, path.stat().st_gid)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def settings_from(config: dict) -> Settings:
    return Settings(
        client=OdooClient(config["url"], config.get("token") if paired(config) else None, database=config.get("db")),
        raw_printers=[
            Printer(key=key, name=name, kind="raw") for name, key in (config.get("raw_printers") or {}).items()
        ],
        pdf_settings=config.get("pdf_settings") or "noscale",
    )


def watch(path: Path) -> Callable[[], Settings | None]:
    """A function that returns the new settings when the file changes, and None otherwise.

    Call it before reading the file: a change made in between is then noticed too."""

    def stamp() -> tuple[int, int] | None:
        try:
            stat = path.stat()
        except OSError:
            return None
        return stat.st_mtime_ns, stat.st_size

    last = stamp()

    def reload() -> Settings | None:
        nonlocal last
        now = stamp()
        if now is None or now == last:
            return None
        last = now
        try:
            config = load_config(path)
            return settings_from(config) if paired(config) else None
        except (OSError, ValueError, KeyError):  # edited by hand and not valid yet: keep the current settings
            return None

    return reload

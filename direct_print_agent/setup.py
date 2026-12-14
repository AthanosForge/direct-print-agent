# Copyright 2026 Fernando Magdaleno Delgado
# License MIT (see the LICENSE file).
"""Guided setup for people who do not use a command line: asks, pairs, shows printers, installs the service."""

from __future__ import annotations

import socket
from collections.abc import Callable
from pathlib import Path

from . import __version__, service
from .agent import Agent
from .client import OdooClient, OdooError
from .config import server_of
from .printers import Printer, PrintError, parse_raw_address


def _ask(prompt: str, ask: Callable[[str], str], default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    return ask(f"{prompt}{suffix}: ").strip() or default


def _yes(prompt: str, ask: Callable[[str], str], default: bool = True) -> bool:
    answer = ask(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not answer else answer in ("y", "yes", "s", "si", "sí")


def run(
    config: dict,
    config_path: Path,
    save: Callable[[Path, dict], None],
    ask: Callable[[str], str] = input,
    say: Callable[[str], None] = print,
    install: Callable[..., str] = service.install,
) -> int:
    say(f"Direct Print agent {__version__} - setup")
    say("In Odoo: Direct Print > Agents > New > Generate pairing code.\n")
    while True:
        url = _ask("Odoo address (https://...)", ask, config.get("url", ""))
        db = _ask("Database (leave empty unless the server hosts several)", ask, config.get("db", ""))
        code = _ask("Pairing code", ask)
        try:
            client = OdooClient(url, database=db or None)
            token = client.pair(code, socket.gethostname(), __version__)
            break
        except ValueError as exc:
            say(f"  {exc}")
        except OdooError as exc:
            hint = "the code is wrong or expired" if exc.status == 401 else str(exc)
            say(f"  Could not pair: {hint}. Try again.\n")
    config.update({"url": client.base_url, "token": token})
    if db:
        config["db"] = db
    else:
        config.pop("db", None)
    config["paired_with"] = server_of(config)
    save(config_path, config)  # now: the token of before no longer works, and the window may be closed half way

    while _yes("Add a network label printer (ZPL, port 9100)?", ask, default=False):
        name = _ask("  Name", ask)
        address = _ask("  Address (e.g. 192.168.1.50)", ask)
        key = address if address.startswith("tcp://") else f"tcp://{address}"
        try:
            parse_raw_address(key)
        except PrintError as exc:
            say(f"  {exc}")
            continue
        config.setdefault("raw_printers", {})[name or address] = key
    save(config_path, config)

    raw = [Printer(key=k, name=n, kind="raw") for n, k in config.get("raw_printers", {}).items()]
    agent = Agent(client, raw)
    try:
        printers = agent.printers(check_raw=True)
    except PrintError as exc:
        say(f"\n{exc}")  # the agent keeps trying when it runs
        printers = agent.label_printers()
    if printers:
        say("\nPrinters this agent will offer to Odoo:")
        for printer in printers:
            say(f"  - {printer.name} ({printer.status})")

    if _yes("\nStart the agent automatically with this computer?", ask):
        try:
            say(install(config_path))
        except service.ServiceError as exc:
            say(f"  Could not install the service: {exc}")
            return 1
    else:
        say("Run it whenever you need it with: run_agent.py")
    say("\nDone. The printers appear in Odoo in a few seconds.")
    return 0

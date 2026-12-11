"""python -m direct_print_agent --url https://mycompany.odoo.com --pair 12-AB34CD56
python -m direct_print_agent                      (runs with the saved configuration)
python -m direct_print_agent --install-service    (starts it with the computer)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import __version__, secret, service, setup
from .agent import Agent
from .client import OdooClient
from .printers import Printer, parse_raw_address

DEFAULT_CONFIG = Path(os.environ.get("DIRECT_PRINT_CONFIG", Path.home() / ".direct_print_agent.json"))


_logger = logging.getLogger("direct_print_agent")


def load_config(path: Path) -> dict:
    config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if config.get("token_dpapi"):
        config["token"] = secret.unprotect(config.pop("token_dpapi"))
    return config


def save_config(path: Path, config: dict) -> None:
    stored = dict(config)
    if stored.get("token") and secret.available():
        stored["token_dpapi"] = secret.protect(stored.pop("token"))  # never in clear text on Windows
    path.write_text(json.dumps(stored, indent=2), encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o600)  # it holds the token


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="direct_print_agent")
    parser.add_argument("--url", help="Odoo address, e.g. https://mycompany.odoo.com")
    parser.add_argument("--db", help="database name, only if the server hosts several")
    parser.add_argument("--pair", metavar="CODE", help="pairing code generated in Odoo")
    parser.add_argument(
        "--raw", action="append", default=[], metavar="NAME=tcp://HOST:9100", help="network label printer (repeatable)"
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument(
        "--pdf-settings",
        metavar="SETTINGS",
        help='Windows: SumatraPDF print settings, e.g. "noscale" (default, for labels) or "fit"',
    )
    parser.add_argument("--setup", action="store_true", help="guided setup: pair, add printers, install the service")
    parser.add_argument("--list", action="store_true", help="show the printers found and exit")
    parser.add_argument("--install-service", action="store_true", help="start the agent with the computer")
    parser.add_argument(
        "--at-startup",
        action="store_true",
        help="Windows: run when Windows starts, as SYSTEM, instead of when the user logs on",
    )
    parser.add_argument("--uninstall-service", action="store_true")
    parser.add_argument("--service", action="store_true", help=argparse.SUPPRESS)  # how the service runs it
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    setup_logging(args.config.with_suffix(".log") if args.service else None, args.verbose)

    if args.uninstall_service:
        return _service_action(service.uninstall)

    config = load_config(args.config)
    if args.setup or (not argv_given(argv) and not config and sys.stdin and sys.stdin.isatty()):
        return setup.run(config, args.config, save_config)
    for item in args.raw:
        name, _sep, key = item.partition("=")
        parse_raw_address(key)  # validate early
        config.setdefault("raw_printers", {})[name] = key
    if args.url:
        config["url"] = args.url
    if args.db:
        config["db"] = args.db
    if args.pdf_settings:
        config["pdf_settings"] = args.pdf_settings
    raw = [Printer(key=key, name=name, kind="raw") for name, key in config.get("raw_printers", {}).items()]

    if args.list:
        for p in Agent(OdooClient(config.get("url") or "http://localhost"), raw).printers(check_raw=True):
            print(f"{p.kind:4} {p.status:8} {p.name}  ({p.key})")
        return 0
    if not config.get("url"):
        if args.service:
            _logger.error("No configuration in %s: pair the agent first", args.config)
            return 1
        parser.error("--url is required the first time")
    if args.pair:
        client = OdooClient(config["url"], database=config.get("db"))
        config["token"] = client.pair(args.pair, socket.gethostname(), __version__)
        _logger.info("Paired with %s", config["url"])
    if not args.service:
        save_config(args.config, config)
    if not config.get("token"):
        if args.service:
            _logger.error("Not paired: generate a code in Odoo and run with --pair CODE")
            return 1
        parser.error("not paired yet: generate a code in Odoo and run with --pair CODE")
    if args.install_service:
        return _service_action(service.install, args.config, args.at_startup)

    agent = Agent(
        OdooClient(config["url"], config["token"], database=config.get("db")),
        raw,
        pdf_settings=config.get("pdf_settings") or "noscale",
    )
    _logger.info("Agent %s starting, %s printers", __version__, len(agent.printers()))
    try:
        agent.run_forever(stop_on_unauthorized=not args.service)
    except KeyboardInterrupt:
        return 0
    return 1


def argv_given(argv: list[str] | None) -> bool:
    return bool(sys.argv[1:] if argv is None else argv)


def setup_logging(log_file: Path | None, verbose: bool) -> None:
    """On screen when run by hand; in a rotating file next to the configuration when run as a service."""
    handler = (
        RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        if log_file
        else logging.StreamHandler()
    )
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[handler],
    )


def _service_action(action, *args) -> int:
    try:
        print(action(*args))
    except service.ServiceError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        if sys.platform != "win32":
            print("Run it with sudo.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

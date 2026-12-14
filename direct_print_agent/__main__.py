# Copyright 2026 Fernando Magdaleno Delgado
# License MIT (see the LICENSE file).
"""python -m direct_print_agent --url https://mycompany.odoo.com --pair 12-AB34CD56
python -m direct_print_agent                      (runs with the saved configuration; with other options, it saves
                                                   them and ends, since the agent may already be running)
python -m direct_print_agent --install-service    (starts it with the computer)
"""

from __future__ import annotations

import argparse
import logging
import os
import socket
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import __version__, service, setup
from .agent import Agent
from .client import OdooClient, OdooError
from .config import load_config, paired, save_config, server_of, settings_from, watch
from .printers import PrintError, parse_raw_address

DEFAULT_CONFIG = Path(os.environ.get("DIRECT_PRINT_CONFIG", Path.home() / ".direct_print_agent.json"))


_logger = logging.getLogger("direct_print_agent")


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
    if not args.service:
        return run(parser, args, argv)
    try:
        return run(parser, args, argv)
    except Exception:  # nobody sees the screen of a service
        _logger.exception("The agent stopped")
        return 1


def run(parser: argparse.ArgumentParser, args: argparse.Namespace, argv: list[str] | None) -> int:
    if args.uninstall_service:
        return _service_action(service.uninstall)

    reload = watch(args.config)
    try:
        config = load_config(args.config)
    except ValueError as exc:
        _logger.error("%s cannot be read: %s", args.config, exc)
        if not (args.setup or args.pair):
            _logger.error("Correct it, or pair the agent again")
            return 1
        broken = args.config.with_name(args.config.name + ".broken")
        os.replace(args.config, broken)
        _logger.warning("Starting a new one; the old one is now %s", broken)
        config = {}
    if args.setup or (not argv_given(argv) and not config and sys.stdin and sys.stdin.isatty()):
        return setup.run(config, args.config, save_config)
    for item in args.raw:
        name, _sep, key = item.partition("=")
        try:
            parse_raw_address(key)  # validate early
        except PrintError as exc:
            parser.error(str(exc))
        config.setdefault("raw_printers", {})[name] = key
    if args.url:
        config["url"] = args.url
    if args.db is not None:
        config["db"] = args.db
    if args.pdf_settings:
        config["pdf_settings"] = args.pdf_settings

    if args.list:
        return list_printers(config)
    if not config.get("url"):
        if args.service:
            _logger.error("No configuration in %s: pair the agent first", args.config)
            return 1
        parser.error("--url is required the first time")
    if args.pair:
        try:
            client = OdooClient(config["url"], database=config.get("db"))
            config["token"] = client.pair(args.pair, socket.gethostname(), __version__)
        except (ValueError, OdooError) as exc:
            print(f"Could not pair: {exc}", file=sys.stderr)
            return 1
        config["paired_with"] = server_of(config)
        _logger.info("Paired with %s", client.base_url)
    if not config.get("token"):
        if args.service:
            _logger.error("Not paired: generate a code in Odoo and run with --pair CODE")
            return 1
        parser.error("not paired yet: generate a code in Odoo and run with --pair CODE")
    if not paired(config):
        # Nothing is saved and nothing is sent: the token belongs to the other server.
        message = (
            f"this agent is paired with {config['paired_with'].get('url')}: to use another server or database, "
            "generate a code in that Odoo and run with --url URL --pair CODE"
        )
        if args.service:
            _logger.error("Not starting: %s", message)
            return 1
        parser.error(message)
    changed = bool(args.pair or args.raw or args.pdf_settings or args.url or args.db is not None)
    if changed or args.install_service:
        save_config(args.config, config)
    if args.install_service:
        return _service_action(service.install, args.config, args.at_startup)
    if changed and not args.service:
        # It does not go on running: there may be an agent doing it already, as a service.
        print("Saved. If the agent is running, it takes the change in a few seconds; if not, start it without options.")
        return 0

    settings = settings_from(config)
    agent = Agent(settings.client, settings.raw_printers, pdf_settings=settings.pdf_settings, reload=reload)
    # Without listing the printers here: if that failed, the service would stop before its recovery loop.
    _logger.info("Agent %s starting", __version__)
    try:
        agent.run_forever(stop_on_unauthorized=not args.service)
    except KeyboardInterrupt:
        return 0
    except OdooError:  # already explained in the log
        return 1
    return 1


def list_printers(config: dict) -> int:
    raw = settings_from({**config, "url": "http://localhost"}).raw_printers
    agent = Agent(OdooClient("http://localhost"), raw)
    try:
        printers = agent.printers(check_raw=True)
        code = 0
    except PrintError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        printers, code = agent.label_printers(), 1
    for p in printers:
        print(f"{p.kind:4} {p.status:8} {p.name}  ({p.key})")
    return code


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
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

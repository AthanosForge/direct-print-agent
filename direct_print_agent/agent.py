"""Main loop: report printers, fetch jobs, print them, report the result."""

from __future__ import annotations

import base64
import logging
import time
from collections import OrderedDict
from collections.abc import Callable

from . import __version__
from . import printers as backends
from .client import OdooClient, OdooError

_logger = logging.getLogger(__name__)


def newer_than(version: str, current: str) -> bool:
    """True if version is a later release than current (1.10.0 > 1.9.0)."""

    def parts(value: str) -> tuple[int, ...]:
        return tuple(int(p) if p.isdigit() else 0 for p in value.split(".")[:3])

    return parts(version) > parts(current)


POLL_SECONDS = 3
PRINTERS_EVERY = 300  # re-send the printer list every 5 minutes
MAX_BACKOFF = 60
UNAUTHORIZED_RETRY = 300
REMEMBER_JOBS = 500
MAX_COPIES = 100


class Agent:
    def __init__(
        self,
        client: OdooClient,
        raw_printers: list[backends.Printer] | None = None,
        list_system: Callable[[], list[backends.Printer]] = backends.list_system_printers,
        print_pdf: Callable[..., None] = backends.print_pdf,
        send_raw: Callable[..., None] = backends.send_raw,
        pdf_settings: str = "noscale",
        raw_status: Callable[[str], str] = backends.raw_status,
    ):
        self.client = client
        self.raw_printers = raw_printers or []
        self._list_system = list_system
        self._print_pdf = print_pdf
        self._send_raw = send_raw
        self.pdf_settings = pdf_settings
        self._raw_status = raw_status
        # Jobs already printed: if Odoo hands one out again (e.g. a lost result), it is not printed twice.
        self._done: OrderedDict[int, bool] = OrderedDict()
        self._last_printers: float | None = None  # None: not sent yet
        self._warned_version = ""

    def printers(self, check_raw: bool = False) -> list[backends.Printer]:
        raw = self.raw_printers
        if check_raw:
            raw = [backends.Printer(p.key, p.name, p.kind, self._raw_status(p.key)) for p in raw]
        return [*self._list_system(), *raw]

    def report_printers(self) -> None:
        latest = self.client.send_printers([p.as_dict() for p in self.printers(check_raw=True)], version=__version__)
        self._last_printers = time.monotonic()
        if latest and newer_than(latest, __version__) and latest != self._warned_version:
            self._warned_version = latest
            _logger.warning("A new version of the agent is available (%s, this one is %s).", latest, __version__)

    def process(self, job: dict) -> tuple[bool, str]:
        job_id = int(job["id"])
        if job_id in self._done:
            return True, ""
        try:
            data = base64.b64decode(job.get("content") or "", validate=True)
            copies = min(max(int(job.get("copies") or 1), 1), MAX_COPIES)
            if job.get("format") == "raw":
                self._send_raw(job["printer"], data * copies)  # ZPL: the same labels again, one connection
            elif job.get("format") == "pdf":
                self._print_pdf(
                    job["printer"],
                    data,
                    job.get("name") or "Odoo",
                    settings=self.pdf_settings,
                    copies=copies,
                    duplex=bool(job.get("duplex")),
                    paper_bin=str(job.get("paper_bin") or ""),
                )
            else:
                raise backends.PrintError(f"Unknown format {job.get('format')!r}")
        except (backends.PrintError, ValueError, KeyError) as exc:
            _logger.warning("Job %s failed: %s", job_id, exc)
            return False, str(exc)
        except Exception as exc:  # e.g. a printer driver or the OS failing: report it, never lose the job
            _logger.exception("Job %s failed unexpectedly", job_id)
            return False, f"{type(exc).__name__}: {exc}"
        self._done[job_id] = True
        while len(self._done) > REMEMBER_JOBS:
            self._done.popitem(last=False)
        return True, ""

    def run_once(self) -> int:
        """One poll. Returns how many jobs were handled."""
        if self._last_printers is None or time.monotonic() - self._last_printers > PRINTERS_EVERY:
            self.report_printers()
        jobs = self.client.fetch_jobs()
        for job in jobs:
            ok, error = self.process(job)
            self.client.send_result(job["id"], ok, error)
        return len(jobs)

    def run_forever(self, stop_on_unauthorized: bool = True, sleep: Callable[[float], None] = time.sleep) -> None:
        """Poll until stopped. As a service it never exits: a revoked token is retried every few minutes,
        so pairing the agent again in Odoo (same config file) is enough to bring it back."""
        backoff = POLL_SECONDS
        while True:
            try:
                handled = self.run_once()
                backoff = POLL_SECONDS
                if handled:
                    continue  # there may be more waiting
            except OdooError as exc:
                if exc.status == 401:
                    _logger.error("Odoo rejected the token: generate a pairing code and pair the agent again")
                    if stop_on_unauthorized:
                        raise
                    backoff = UNAUTHORIZED_RETRY
                elif exc.status == 429:
                    backoff = max(exc.retry_after, POLL_SECONDS)
                    _logger.warning("Odoo asked the agent to slow down; waiting %ss", backoff)
                else:
                    _logger.warning("%s; retrying in %ss", exc, backoff)
                    backoff = min(backoff * 2, MAX_BACKOFF)
            except Exception:  # a service must survive anything unexpected (printer drivers, OS errors...)
                _logger.exception("Unexpected error; retrying in %ss", MAX_BACKOFF)
                backoff = MAX_BACKOFF
            sleep(backoff)

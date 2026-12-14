# Copyright 2026 Fernando Magdaleno Delgado
# License MIT (see the LICENSE file).
"""Main loop: report printers, fetch jobs, print them, report the result."""

from __future__ import annotations

import base64
import functools
import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field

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
PRINTERS_RETRY = 60  # sooner if the computer could not list them
MAX_BACKOFF = 60
UNAUTHORIZED_RETRY = 300
CONFIG_CHECK = 5  # while waiting, look this often whether the agent has been paired again
REMEMBER_JOBS = 500
MAX_COPIES = 100
MAX_PENDING = 20  # results Odoo does not take: with more, stop asking for jobs until it does
KEEP_RESULT = 1800  # stop insisting on a result Odoo answers with an error page; it marks the job by itself
LEASE = 480  # without news from Odoo for this long, stop printing: after 10 minutes it takes the jobs as lost
LEASE_TO_START = 360  # the same, to start another one: so that there is time to finish it
RENEW = 60  # while something prints, tell Odoo this often
REFUSED = {400, 404, 409, 410, 413, 422}  # Odoo does not want this result, now or later (e.g. the job was deleted)


def stops_everything(exc: OdooError) -> bool:
    """No connection, asked to wait, token revoked or another address: not a problem of one request."""
    return exc.status is None or exc.status in (401, 429) or 300 <= exc.status < 400


class Moment:
    """When something happened. By both clocks: one may not count the time the computer was asleep, and the other
    may be changed."""

    def __init__(self) -> None:
        self._monotonic, self._wall = time.monotonic(), time.time()

    def age(self) -> float:
        return max(time.monotonic() - self._monotonic, time.time() - self._wall)


@dataclass
class Result:
    ok: bool
    error: str = ""
    uncertain: bool = False  # it failed half way: part of it may be on paper, so it must not be repeated alone


@dataclass
class PendingResult:
    job_id: int
    delivery: str
    result: Result
    since: float = field(default_factory=time.monotonic)
    tries: int = 0
    next_try: float = 0


@dataclass
class Settings:
    """What can change while the agent runs, if it is paired or configured again."""

    client: OdooClient
    raw_printers: list[backends.Printer] = field(default_factory=list)
    pdf_settings: str = "noscale"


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
        reload: Callable[[], Settings | None] | None = None,
    ):
        self.client = client
        self.raw_printers = raw_printers or []
        self._list_system = list_system
        self._print_pdf = print_pdf
        self._send_raw = send_raw
        self.pdf_settings = pdf_settings
        self._raw_status = raw_status
        self._reload = reload  # new settings if the configuration file changed, else None
        # Handovers already printed: if Odoo repeats one (e.g. a lost result), it is not printed twice.
        self._done: OrderedDict[str, bool] = OrderedDict()
        self._outbox: list[PendingResult] = []  # results Odoo has not received yet
        self._system: list[backends.Printer] | None = None  # last list read from this computer
        self._next_report: float = 0
        self._warned_version = ""
        self._list_problem = ""
        self._failures = False  # in the last batch
        self._batch: set[str] = set()  # deliveries of the last batch that Odoo has not taken back
        self._heard = Moment()  # when Odoo last said that the batch is ours
        self._next_renewal: float = 0
        self._revoked = False  # Odoo refused the token while this batch was being printed

    # --- printers ---

    def label_printers(self) -> list[backends.Printer]:
        """The ones set up here, with their status now."""
        return [backends.Printer(p.key, p.name, p.kind, self._raw_status(p.key)) for p in self.raw_printers]

    def printers(self, check_raw: bool = False) -> list[backends.Printer]:
        """Every printer of this computer. Raises PrintError if the system cannot list them."""
        self._system = self._list_system()
        return [*self._system, *(self.label_printers() if check_raw else self.raw_printers)]

    def report_printers(self) -> None:
        complete = True
        try:
            printers = self.printers(check_raw=True)
            self._list_problem = ""
        except Exception as exc:
            # Not the same as having none: Odoo would hide them all. Send what is known, marked as incomplete.
            # Once, not every minute: a computer with only label printers may never have a system to print with.
            level = logging.DEBUG if str(exc) == self._list_problem else logging.WARNING
            _logger.log(level, "Cannot list the printers of this computer: %s", exc)
            self._list_problem = str(exc)
            complete = False
            printers = [*(self._system or []), *self.label_printers()]
        self._next_report = time.monotonic() + (PRINTERS_EVERY if complete else PRINTERS_RETRY)
        # The ones set up here first: if they do not all fit, the last ones are left out.
        printers.sort(key=lambda p: p.kind != "raw")
        try:
            latest = self.client.send_printers([p.as_dict() for p in printers], version=__version__, complete=complete)
        except OdooError as exc:
            self._next_report = 0
            if stops_everything(exc):
                raise
            # Odoo does not take the list, but the printers it already knows can go on working.
            self._next_report = time.monotonic() + PRINTERS_RETRY
            _logger.warning("Odoo did not take the list of printers (%s); trying again later", exc)
            return
        if latest and newer_than(latest, __version__) and latest != self._warned_version:
            self._warned_version = latest
            _logger.warning("A new version of the agent is available (%s, this one is %s).", latest, __version__)

    def _check_destination(self, key: str, kind: str) -> None:
        """Only print where this computer offered to: its own queues and the label printers set up here.

        The address comes from Odoo, so without this anyone able to change it there could send documents, or
        open connections, to any machine of this network.
        """
        if kind == "raw":
            if any(p.key == key and p.kind == kind for p in self.raw_printers):
                return
        elif kind == "pdf":
            if any(p.key == key for p in self._system or []):
                return
            self._system = self._list_system()  # it may have been installed a moment ago
            if any(p.key == key for p in self._system):
                return
        else:
            raise backends.PrintError(f"Unknown format {kind!r}")
        raise backends.PrintError(f"{key!r} is not a {kind} printer of this computer")

    # --- jobs ---

    def process(self, job: dict) -> Result:
        job_id = int(job["id"])
        handover = str(job.get("delivery") or job_id)
        if handover in self._done:
            return Result(True)
        try:
            data = base64.b64decode(job.get("content") or "", validate=True)
            if not data:
                raise backends.PrintError("The document is empty")
            copies = min(max(int(job.get("copies") or 1), 1), MAX_COPIES)
            key, kind = str(job["printer"]), str(job.get("format"))
            check = functools.partial(self._keep, job_id, str(job.get("delivery") or ""))
            self._check_destination(key, kind)
            if kind == "raw":
                self._send_raw(key, data, copies=copies, check=check)  # ZPL: the same labels again, one connection
            else:
                self._print_pdf(
                    key,
                    data,
                    job.get("name") or "Odoo",
                    settings=self.pdf_settings,
                    copies=copies,
                    duplex=bool(job.get("duplex")),
                    paper_bin=str(job.get("paper_bin") or ""),
                    check=check,
                )
        except (backends.PrintError, ValueError, KeyError) as exc:
            _logger.warning("Job %s failed: %s", job_id, exc)
            return Result(False, str(exc), uncertain=getattr(exc, "uncertain", False))
        except Exception as exc:  # e.g. a printer driver or the OS failing: report it, never lose the job
            _logger.exception("Job %s failed unexpectedly", job_id)
            return Result(False, f"{type(exc).__name__}: {exc}", uncertain=True)
        self._done[handover] = True
        while len(self._done) > REMEMBER_JOBS:
            self._done.popitem(last=False)
        return Result(True)

    def _send_results(self) -> None:
        """Tell Odoo what has been printed. What it does not receive stays in the outbox for the next poll."""
        waiting, self._outbox = self._outbox, []
        for index, item in enumerate(waiting):
            result = item.result
            if time.monotonic() < item.next_try:
                self._outbox.append(item)
                continue
            asked = Moment()
            try:
                answer = self.client.send_result(
                    item.job_id, result.ok, result.error, delivery=item.delivery, uncertain=result.uncertain
                )
                self._confirmed(item.delivery, answer or {}, asked)
            except OdooError as exc:
                if exc.status in REFUSED:
                    _logger.warning("Odoo refused the result of job %s (%s)", item.job_id, exc.status)
                elif not stops_everything(exc):
                    # It may be this one job: keep it, but let the others through.
                    if time.monotonic() - item.since < KEEP_RESULT:
                        item.next_try = time.monotonic() + min(POLL_SECONDS * 2**item.tries, MAX_BACKOFF)
                        item.tries += 1
                        self._outbox.append(item)
                    else:
                        _logger.error("Giving up on the result of job %s: %s", item.job_id, exc)
                else:  # the rest would fail too
                    self._outbox += waiting[index:]
                    raise

    def _confirmed(self, delivery: str, answer: dict, asked: Moment) -> None:
        """Odoo has a result of this batch: it says which of the others are still to be printed by this agent."""
        if delivery not in self._batch:
            return
        valid = answer.get("valid")
        if isinstance(valid, list):  # older modules do not say it
            self._batch.intersection_update(str(other) for other in valid)
        if not answer.get("ignored"):
            self._heard = asked

    def _renew(self, job_id: int, delivery: str) -> None:
        """Tell Odoo, now and then, that this batch is still being printed. Without an answer, nothing changes."""
        if self._heard.age() < RENEW or time.monotonic() < self._next_renewal:
            return
        self._next_renewal = time.monotonic() + RENEW
        asked = Moment()
        try:
            answer = self.client.send_progress(job_id, delivery)
        except OdooError as exc:
            if exc.status == 401:  # not a failed connection: nothing else may be printed with this access
                _logger.error("Odoo rejected the token: nothing else of this batch is printed")
                self._revoked = True
                self._batch.clear()
                return
            # No connection, or an older module that does not know this request.
            _logger.debug("Odoo did not hear that job %s is still printing: %s", job_id, exc)
            return
        if isinstance(answer.get("valid"), list):
            self._confirmed(delivery, answer, asked)

    def _keep(self, job_id: int, delivery: str) -> None:
        """Called while a job prints. Raises PrintError if it must stop: Odoo has told the user that it was lost, or is
        about to, and a second copy may come out."""
        if not delivery:
            return
        self._renew(job_id, delivery)
        if self._revoked:
            raise backends.PrintError("Stopped: the access of this agent was revoked", uncertain=True)
        if delivery not in self._batch:
            raise backends.PrintError("Stopped: Odoo had already taken it as lost", uncertain=True)
        if self._heard.age() > LEASE:
            raise backends.PrintError("Stopped: too long without an answer from Odoo", uncertain=True)

    def _still_ours(self, job: dict, delivery: str) -> Result | None:
        """None if it can be printed, else what to tell Odoo. If the batch took too long, Odoo has told the user that
        it was lost and they may have printed it again."""
        if not delivery or delivery in self._done:
            return None
        if delivery in self._batch:
            self._renew(int(job["id"]), delivery)
        if self._revoked:
            return Result(False, "Not printed: the access of this agent was revoked")
        if delivery not in self._batch:
            _logger.warning("Job %s is not printed: Odoo no longer expects it from this delivery", job["id"])
            return Result(False, "Not printed: it was taken as lost before its turn")
        if self._heard.age() > LEASE_TO_START:
            _logger.warning("Job %s is not printed: too long without confirming it with Odoo", job["id"])
            return Result(False, "Not printed: too long without an answer from Odoo")
        return None

    def run_once(self) -> int:
        """One poll. Returns how many jobs were handled."""
        self._send_results()
        if len(self._outbox) >= MAX_PENDING:
            raise OdooError("Odoo does not take the results of the last jobs: waiting before printing more")
        if time.monotonic() >= self._next_report:
            self.report_printers()
        asked = Moment()
        jobs = self.client.fetch_jobs()
        self._heard = asked
        self._batch = {str(job.get("delivery") or "") for job in jobs}
        self._failures = False
        self._revoked = False
        problem = None
        for job in jobs:
            # Odoo has already handed over the whole batch, so it is printed even if Odoo stops answering for a while.
            delivery = str(job.get("delivery") or "")
            result = self._still_ours(job, delivery) or self.process(job)
            self._failures |= not result.ok
            self._outbox.append(PendingResult(int(job["id"]), delivery, result))
            if problem is None:
                try:
                    self._send_results()
                except OdooError as exc:
                    if exc.status == 401:  # access revoked: stop printing at once
                        raise
                    problem = exc
        if problem:
            raise problem
        return len(jobs)

    # --- loop ---

    def apply(self, settings: Settings) -> None:
        if settings.client.identity != self.client.identity:
            # Another Odoo, or another agent: what was printed or pending for the old one means nothing there.
            self._done.clear()
            self._outbox.clear()
        else:
            settings.client.take_over(self.client)
        self.client = settings.client
        self.raw_printers = settings.raw_printers
        self.pdf_settings = settings.pdf_settings
        self._next_report = 0

    def _reloaded(self) -> bool:
        settings = self._reload() if self._reload else None
        if settings:
            _logger.info("The configuration has changed: using the new one")
            self.apply(settings)
        return bool(settings)

    def _wait(self, seconds: float, sleep: Callable[[float], None]) -> None:
        """Sleep, but wake up as soon as the agent is paired again."""
        if not self._reload:
            sleep(seconds)
            return
        while seconds > 0:
            step = min(seconds, CONFIG_CHECK)
            sleep(step)
            seconds -= step
            if self._reloaded():
                return

    def run_forever(self, stop_on_unauthorized: bool = True, sleep: Callable[[float], None] = time.sleep) -> None:
        """Poll until stopped. As a service it never exits: with a revoked token it waits until the agent is
        paired again (the new configuration is picked up by itself) and checks every few minutes."""
        backoff = POLL_SECONDS
        while True:
            try:
                handled = self.run_once()
                backoff = POLL_SECONDS
                if handled and not self._failures:
                    self._reloaded()  # with a queue that never ends there is no waiting to look at it
                    continue  # there may be more waiting; after a failure, give the printer a moment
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
                    self._wait(backoff, sleep)
                    backoff = min(backoff * 2, MAX_BACKOFF)
                    continue
            except Exception:  # a service must survive anything unexpected (printer drivers, OS errors...)
                _logger.exception("Unexpected error; retrying in %ss", MAX_BACKOFF)
                backoff = MAX_BACKOFF
            self._wait(backoff, sleep)
            backoff = POLL_SECONDS

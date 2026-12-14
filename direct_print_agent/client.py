# Copyright 2026 Fernando Magdaleno Delgado
# License MIT (see the LICENSE file).
"""Talks to Odoo. Only outgoing HTTPS requests: nothing to open in the customer's firewall."""

from __future__ import annotations

import http.client
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid

_logger = logging.getLogger(__name__)

TIMEOUT = 30
MAX_BODY = 250_000  # Odoo takes up to 256 KiB
MAX_LOST = 20  # requests without an answer that are remembered
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
ODOO_PAGE = re.compile(r"/(odoo|web)(/.*)?$")  # what people copy from the browser: https://x.odoo.com/odoo/sales


class OdooError(Exception):
    """`status` is the one of the HTTP answer (200 if it made no sense), or None if there was no answer."""

    def __init__(self, message: str, status: int | None = None, retry_after: int = 0):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def encode(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False).encode(errors="replace")


def _is_job(job: object) -> bool:
    if not isinstance(job, dict) or type(job.get("id")) is not int:
        return False
    return isinstance(job.get("delivery"), str) and bool(job["delivery"])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: urllib would send the token to wherever it points."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def clean_url(url: str) -> str:
    """The server address as `scheme://host[:port][/path]`. Raises ValueError if the token is not safe there."""
    parts = urllib.parse.urlsplit((url or "").strip())
    host = parts.hostname
    if ODOO_PAGE.search(parts.path):
        parts = parts._replace(path=ODOO_PAGE.sub("", parts.path), query="", fragment="")
    if not host or parts.username is not None or parts.query or parts.fragment:
        raise ValueError("The Odoo URL must look like https://mycompany.odoo.com")
    if parts.scheme != "https" and not (parts.scheme == "http" and host in LOCAL_HOSTS):
        raise ValueError("The Odoo URL must use https:// (plain http is only allowed for localhost)")
    parts.port  # noqa: B018 - raises ValueError if it is not a valid port
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc.lower(), parts.path.rstrip("/"), "", ""))


class OdooClient:
    def __init__(self, base_url: str, token: str | None = None, opener=None, database: str | None = None):
        self.base_url = clean_url(base_url)
        self.token = token
        # Only needed when the server hosts several databases (sent as X-Odoo-Database, Odoo 17+).
        self.database = database or None
        self._lost: list[str] = []
        if not opener:
            handlers: list = [_NoRedirect]
            if urllib.parse.urlsplit(self.base_url).hostname in LOCAL_HOSTS:
                handlers.append(urllib.request.ProxyHandler({}))  # plain http: never through a proxy
            opener = urllib.request.build_opener(*handlers).open
        self._open = opener

    @property
    def identity(self) -> tuple[str, str | None, str]:
        """Which agent of which Odoo this is: the same one after pairing it again (the token is `<id>.<secret>`)."""
        return self.base_url, self.database, (self.token or "").partition(".")[0]

    def take_over(self, previous: OdooClient) -> None:
        """Continue the work of another client of the same agent (it has been paired again)."""
        self._lost = previous._lost

    def _post(self, path: str, data: dict | None = None) -> dict:
        headers = {"Content-Type": "application/json", "User-Agent": "direct-print-agent"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.database:
            headers["X-Odoo-Database"] = self.database
        # The scheme was checked in __init__ (https, or http only for localhost).
        req = urllib.request.Request(  # noqa: S310
            self.base_url + path,
            data=encode(data or {}),
            headers=headers,
            method="POST",
        )
        try:
            with self._open(req, timeout=TIMEOUT) as res:
                answer = json.loads(res.read() or b"{}")
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                target = urllib.parse.urlsplit((exc.headers.get("Location") or "") if exc.headers else "")
                hint = f" to {target.scheme}://{target.netloc}" if target.netloc else ""
                raise OdooError(f"Odoo redirects{hint}: pair the agent with the final address", exc.code) from exc
            wait = exc.headers.get("Retry-After", "") if exc.headers else ""
            retry_after = min(int(wait), 600) if wait.isdigit() else 0
            raise OdooError(f"Odoo answered {exc.code}", exc.code, retry_after) from exc
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            raise OdooError(f"Cannot reach Odoo: {exc}") from exc
        except ValueError as exc:  # a web page instead of JSON: another server, a proxy or a captive portal
            raise OdooError("The server did not answer like Odoo with Direct Print installed", 200) from exc
        if not isinstance(answer, dict):
            raise OdooError("The server did not answer like Odoo with Direct Print installed", 200)
        return answer

    def pair(self, code: str, hostname: str, version: str) -> str:
        token = self._post(
            "/direct_print/agent/pair", {"code": code.strip().upper(), "hostname": hostname, "version": version}
        ).get("token")
        if not token:
            raise OdooError("The server did not answer like Odoo with Direct Print installed")
        return token

    def send_printers(self, printers: list[dict], version: str = "", complete: bool = True) -> str:
        """Report the printers; returns the latest agent version Odoo knows of ("" if Odoo does not say).

        `complete` is False when some could not be read: Odoo must not take the missing ones as removed.
        """
        data = {"printers": list(printers), "version": version, "complete": complete}
        while len(encode(data)) > MAX_BODY and data["printers"]:
            data["printers"] = data["printers"][: len(data["printers"]) * 9 // 10]
            data["complete"] = False
        if len(data["printers"]) < len(printers):
            _logger.warning(
                "Too many printers for one request: only %s of %s were reported to Odoo",
                len(data["printers"]),
                len(printers),
            )
        answer = self._post("/direct_print/agent/printers", data)
        latest = answer.get("latest_version")
        return latest if isinstance(latest, str) and len(latest) <= 32 else ""

    def fetch_jobs(self) -> list[dict]:
        """Ask for work. If an answer gets lost on the way, the next request says which one, so that Odoo hands
        those jobs over again: it had already marked them as sent."""
        poll = uuid.uuid4().hex
        try:
            jobs = self._post("/direct_print/agent/jobs", {"poll": poll, "lost": self._lost}).get("jobs")
            if not isinstance(jobs, list):  # e.g. an empty answer: it may have had jobs
                raise OdooError("The answer of Odoo is not complete")
            if not all(_is_job(job) for job in jobs):  # e.g. without its delivery, which is needed to confirm it
                raise OdooError("The answer of Odoo has jobs that can't be read")
        except OdooError as exc:
            if exc.status not in (401, 429):  # those are refusals: no job was handed over
                self._lost = [*self._lost, poll][-MAX_LOST:]
            raise
        self._lost = []
        return jobs

    def send_progress(self, job_id: int, delivery: str) -> dict:
        """Tell Odoo that this job is still being printed. "valid" has its delivery if the agent may go on."""
        return self._post(f"/direct_print/agent/jobs/{int(job_id)}/progress", {"delivery": delivery})

    def send_result(self, job_id: int, ok: bool, error: str = "", delivery: str = "", uncertain: bool = False) -> dict:
        """`delivery` is the one that came with the job: Odoo ignores the answer to an older one.

        Returns the answer of Odoo: "valid" has the deliveries of the same batch that may still be printed."""
        data = {"ok": ok, "error": error[:500], "uncertain": uncertain}
        if delivery:
            data["delivery"] = delivery
        answer = self._post(f"/direct_print/agent/jobs/{int(job_id)}/result", data)
        if answer.get("ok") is not True:
            raise OdooError("Odoo did not confirm that it has the result", 200)
        return answer

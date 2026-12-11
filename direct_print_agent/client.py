"""Talks to Odoo. Only outgoing HTTPS requests: nothing to open in the customer's firewall."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

TIMEOUT = 30


class OdooError(Exception):
    def __init__(self, message: str, status: int | None = None, retry_after: int = 0):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class OdooClient:
    def __init__(self, base_url: str, token: str | None = None, opener=None, database: str | None = None):
        if not base_url.startswith("https://") and not base_url.startswith(("http://localhost", "http://127.0.0.1")):
            raise ValueError("The Odoo URL must use https:// (plain http is only allowed for localhost)")
        self.base_url = base_url.rstrip("/")
        self.token = token
        # Only needed when the server hosts several databases (sent as X-Odoo-Database, Odoo 17+).
        self.database = database
        self._open = opener or urllib.request.urlopen

    def _post(self, path: str, data: dict | None = None) -> dict:
        headers = {"Content-Type": "application/json", "User-Agent": "direct-print-agent"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.database:
            headers["X-Odoo-Database"] = self.database
        # The scheme was checked in __init__ (https, or http only for localhost).
        req = urllib.request.Request(  # noqa: S310
            self.base_url + path,
            data=json.dumps(data or {}).encode(),
            headers=headers,
            method="POST",
        )
        try:
            with self._open(req, timeout=TIMEOUT) as res:
                return json.loads(res.read() or b"{}")
        except urllib.error.HTTPError as exc:
            wait = exc.headers.get("Retry-After", "") if exc.headers else ""
            retry_after = min(int(wait), 600) if wait.isdigit() else 0
            raise OdooError(f"Odoo answered {exc.code}", exc.code, retry_after) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise OdooError(f"Cannot reach Odoo: {exc}") from exc

    def pair(self, code: str, hostname: str, version: str) -> str:
        return self._post("/direct_print/agent/pair", {"code": code, "hostname": hostname, "version": version})["token"]

    def send_printers(self, printers: list[dict], version: str = "") -> str:
        """Report the printers; returns the latest agent version Odoo knows of ("" if Odoo does not say)."""
        answer = self._post("/direct_print/agent/printers", {"printers": printers, "version": version})
        latest = answer.get("latest_version") if isinstance(answer, dict) else ""
        return latest if isinstance(latest, str) and len(latest) <= 32 else ""

    def fetch_jobs(self) -> list[dict]:
        return self._post("/direct_print/agent/jobs").get("jobs", [])

    def send_result(self, job_id: int, ok: bool, error: str = "") -> None:
        self._post(f"/direct_print/agent/jobs/{int(job_id)}/result", {"ok": ok, "error": error[:500]})

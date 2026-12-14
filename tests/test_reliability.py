# Copyright 2026 Fernando Magdaleno Delgado
# License MIT (see the LICENSE file).
"""What must hold when something fails: the network, Odoo, the printer, Windows or CUPS, or the settings."""

import base64
import contextlib
import http.client
import http.server
import io
import json
import logging
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from direct_print_agent import printers
from direct_print_agent.__main__ import main
from direct_print_agent.agent import Agent, Settings
from direct_print_agent.client import OdooClient, OdooError, clean_url
from direct_print_agent.config import load_config, paired, save_config, watch

from .test_agent import FakeClient, job

LASER = printers.Printer("laser", "Laser", "pdf")
ZEBRA = printers.Printer("tcp://10.0.0.5:9100", "Zebra", "raw")


class FlakyClient(FakeClient):
    """Fails with the given errors, in order, when a result is sent."""

    def __init__(self, jobs, errors=()):
        super().__init__(jobs)
        self.errors = list(errors)

    def send_result(self, job_id, ok, error="", delivery="", uncertain=False):
        problem = self.errors.pop(0) if self.errors else None
        if problem:
            raise problem
        self.results.append((job_id, ok, delivery, uncertain))


class AgentCase(unittest.TestCase):
    def make(self, client, **kw):
        self.printed = []
        values = {
            "raw_printers": [ZEBRA],
            "list_system": lambda: [LASER],
            "print_pdf": lambda key, data, title, **kw: self.printed.append(title),
            "send_raw": lambda key, data, **kw: self.printed.append(key),
            "raw_status": lambda key: "ready",
        }
        return Agent(client, **{**values, **kw})


def named(job_id, **vals):
    return {**job(job_id), "name": f"doc{job_id}", "delivery": f"d{job_id}", **vals}


class TestResults(AgentCase):
    def test_batch_is_printed_and_confirmed_when_odoo_stops_answering(self):
        client = FlakyClient([named(1), named(2), named(3)], [None, OdooError("down")])
        agent = self.make(client)
        with self.assertRaises(OdooError):
            agent.run_once()
        self.assertEqual(self.printed, ["doc1", "doc2", "doc3"], "Odoo had already handed over the three")
        self.assertEqual([r[0] for r in client.results], [1])
        agent.run_once()
        self.assertEqual([r[0] for r in client.results], [1, 2, 3], "the rest are confirmed as soon as it is back")
        self.assertEqual(len(self.printed), 3)

    def test_results_odoo_does_not_take_are_not_sent_all_the_time(self):
        tries = []

        class Broken(FakeClient):
            def send_result(self, job_id, ok, error="", delivery="", uncertain=False):
                tries.append(job_id)
                raise OdooError("bad gateway", 502)

        client = Broken([])
        agent = self.make(client)
        for number in range(10):
            client.jobs = [named(number)]
            agent.run_once()
        self.assertEqual(tries, list(range(10)), "once each: the next time, in a few seconds")
        for number in range(10, 30):
            client.jobs = [named(number)]
            with contextlib.suppress(OdooError):
                agent.run_once()
        self.assertEqual(len(self.printed), 20, "nothing else is printed until Odoo takes them")

    def test_new_settings_are_used_with_a_queue_that_never_ends(self):
        client, other = FakeClient([]), FakeClient([])
        client.fetch_jobs = lambda: [named(len(self.printed))]

        def fetch():
            raise KeyboardInterrupt

        other.fetch_jobs = fetch
        changes = [None, None, Settings(other)]
        agent = self.make(client, reload=lambda: changes.pop(0))
        with self.assertRaises(KeyboardInterrupt):
            agent.run_forever()
        self.assertEqual(len(self.printed), 3)

    def test_results_go_before_new_jobs(self):
        client = FlakyClient([named(1)], [OdooError("slow", 429, 5), OdooError("slow", 429, 5)])
        agent = self.make(client)
        with self.assertRaises(OdooError):
            agent.run_once()
        client.jobs = [named(2)]
        with self.assertRaises(OdooError):
            agent.run_once()
        self.assertEqual(self.printed, ["doc1"], "no more jobs until Odoo knows about the first")

    def test_refused_result_is_dropped_and_a_broken_one_does_not_block(self):
        client = FlakyClient([named(1), named(2), named(3)], [OdooError("gone", 404), OdooError("bug", 500)])
        agent = self.make(client)
        with self.assertLogs("direct_print_agent.agent", "WARNING"):
            agent.run_once()
        agent.run_once()
        self.assertEqual([r[0] for r in client.results], [3], "not yet: it is tried again in a few seconds")
        with patch("direct_print_agent.agent.time.monotonic", return_value=time.monotonic() + 10):
            agent.run_once()
        self.assertEqual(sorted(r[0] for r in client.results), [2, 3])

    def test_revoked_token_stops_the_batch(self):
        client = FlakyClient([named(1), named(2)], [OdooError("no", 401)])
        with self.assertRaises(OdooError):
            self.make(client).run_once()
        self.assertEqual(self.printed, ["doc1"])

    def test_handover_identifies_what_was_printed(self):
        client = FlakyClient([named(1), named(1)])
        agent = self.make(client)
        agent.run_once()
        self.assertEqual(len(self.printed), 1, "the same handover again is not printed twice")
        client.jobs = [named(1, delivery="other")]  # «Retry» in Odoo is a new handover
        agent.run_once()
        self.assertEqual(len(self.printed), 2)
        self.assertEqual([r[2] for r in client.results], ["d1", "d1", "other"])


class Batches(FlakyClient):
    """Says what may still be printed, like Odoo."""

    valid = None
    ignored = False

    def send_result(self, *args, **kw):
        super().send_result(*args, **kw)
        return {"ok": True, "ignored": self.ignored, "valid": self.valid}


class TestSlowBatch(AgentCase):
    def test_what_odoo_took_as_lost_is_not_printed(self):
        """The first one took so long that the user has already sent the others again."""
        client = Batches([named(1), named(2), named(3)])
        client.valid = ["d3"]
        with self.assertLogs("direct_print_agent.agent", "WARNING"):
            self.make(client).run_once()
        self.assertEqual(self.printed, ["doc1", "doc3"])
        self.assertEqual([r[:2] for r in client.results], [(1, True), (2, False), (3, True)])
        self.assertFalse(client.results[1][3], "nothing came out")

    def test_nothing_is_printed_after_too_long_without_odoo(self):
        for clock in ("monotonic", "time"):
            client = Batches([named(1), named(2), named(3)], [OdooError("down")])
            agent = self.make(client)
            real = getattr(time, clock)
            late = patch(f"direct_print_agent.agent.time.{clock}", lambda real=real: real() + 500)
            self.addCleanup(patch.stopall)

            def slow(key, data, title, late=late, **kw):
                self.printed.append(title)
                if len(self.printed) == 1:
                    late.start()

            agent._print_pdf = slow
            with self.assertLogs("direct_print_agent.agent", "WARNING"), self.assertRaises(OdooError):
                agent.run_once()
            late.stop()
            self.assertEqual(self.printed, ["doc1"], clock)
            self.assertEqual([(p.job_id, p.result.ok) for p in agent._outbox], [(1, True), (2, False), (3, False)])

    def test_a_slow_batch_goes_on_while_odoo_confirms_it(self):
        client = Batches([named(1), named(2), named(3)])
        client.valid = ["d1", "d2", "d3"]
        now = [time.monotonic()]
        agent = self.make(client)

        def slow(key, data, title, **kw):
            self.printed.append(title)
            now[0] += 400

        agent._print_pdf = slow
        with patch("direct_print_agent.agent.time.monotonic", lambda: now[0]):
            agent.run_once()
        self.assertEqual(self.printed, ["doc1", "doc2", "doc3"])

    def test_an_answer_that_makes_no_sense_does_not_stop_the_rest(self):
        """One result that Odoo never confirms: the others, and new jobs, go on."""
        client = FakeClient([named(1)])
        agent = self.make(client)
        bad = OdooClient("https://x.com", "7.a", opener=lambda req, timeout: io.BytesIO(b"{}"))

        def send_result(job_id, ok, error="", delivery="", uncertain=False):
            if job_id == 1:
                bad.send_result(job_id, ok)
            client.results.append(job_id)

        client.send_result = send_result
        agent.run_once()
        client.jobs = [named(2)]
        agent.run_once()
        self.assertEqual((self.printed, client.results), (["doc1", "doc2"], [2]))
        self.assertEqual([p.job_id for p in agent._outbox], [1])
        with (
            patch("direct_print_agent.agent.time.monotonic", return_value=time.monotonic() + 7200),
            self.assertLogs("direct_print_agent.agent", "ERROR"),
        ):
            agent.run_once()
        self.assertEqual((self.printed, agent._outbox), (["doc1", "doc2"], []))


class TestDestinations(AgentCase):
    def test_only_prints_where_it_offered_to(self):
        agent = self.make(None)
        raw = {"format": "raw"}
        for bad in (
            named(1, printer="tcp://10.6.6.6:9100", **raw),
            named(2, printer="tcp://10.0.0.5:22", **raw),
            named(3, printer="laser", **raw),
            named(4, printer="tcp://10.0.0.5:9100"),
            named(5, printer="unknown"),
            named(6, format="exe"),
        ):
            with self.assertLogs("direct_print_agent.agent", "WARNING"):
                result = agent.process(bad)
            self.assertFalse(result.ok, bad)
            self.assertFalse(result.uncertain, bad)
        self.assertEqual(self.printed, [])
        self.assertTrue(agent.process(named(7, printer="tcp://10.0.0.5:9100", **raw)).ok)

    def test_new_printer_is_found_without_waiting(self):
        known = []
        agent = self.make(None, list_system=lambda: list(known))
        self.assertFalse(agent.process(named(1)).ok)
        known.append(LASER)
        self.assertTrue(agent.process(named(2)).ok)

    def test_empty_document_is_an_error(self):
        result = self.make(None).process(named(1, content=""))
        self.assertFalse(result.ok)
        self.assertIn("empty", result.error)
        self.assertEqual(self.printed, [])


class TestInventory(AgentCase):
    def test_failure_to_list_is_not_having_no_printers(self):
        client = FlakyClient([])
        broken = [False]

        def list_system():
            if broken[0]:
                raise printers.PrintError("spooler stopped")
            return [LASER]

        agent = self.make(client, list_system=list_system)
        agent.report_printers()
        self.assertEqual((len(client.printers), client.complete), (2, True))
        broken[0] = True
        with self.assertLogs("direct_print_agent.agent", "WARNING"):
            agent.report_printers()
        self.assertEqual((len(client.printers), client.complete), (2, False))

    def test_windows_and_cups_failures_are_errors(self):
        def result(code, out=b"", err=b""):
            return lambda *a, **k: subprocess.CompletedProcess(a, code, out, err)

        run = patch.object(printers.subprocess, "run", result(1, b"", b"The spooler is stopped"))
        with run, self.assertRaisesRegex(printers.PrintError, "spooler"):
            printers._list_windows()
        run = patch.object(printers.subprocess, "run", side_effect=subprocess.TimeoutExpired("x", 1))
        with run, self.assertRaises(printers.PrintError):
            printers._list_windows()
        with patch.object(printers.shutil, "which", return_value="lpstat"):
            with patch.object(printers.subprocess, "run", result(1, "", "lpstat: No destinations added.\n")):
                self.assertEqual(printers._list_cups(), [])
            run = patch.object(printers.subprocess, "run", result(1, "", "lpstat: Connection refused"))
            with run, self.assertRaises(printers.PrintError):
                printers._list_cups()

    def test_no_lpstat_is_not_having_no_printers(self):
        client = FlakyClient([])
        agent = self.make(client, list_system=printers._list_cups)
        agent._system = [LASER]
        with patch.object(printers.shutil, "which", return_value=None):
            with self.assertLogs("direct_print_agent.agent", "WARNING"):
                agent.report_printers()
            with self.assertNoLogs("direct_print_agent.agent", "WARNING"):
                agent.report_printers()
        self.assertEqual((len(client.printers), client.complete), (2, False))

    def test_a_long_list_fits_in_a_request(self):
        sent = []

        def opener(req, timeout):
            sent.append(req.data)
            return io.BytesIO(b'{"ok": true}')

        client = OdooClient("https://x.com", "7.a", opener=opener)
        accented = [{"key": f"{i}" + "á" * 50, "name": "ñ" * 50, "kind": "pdf"} for i in range(450)]
        client.send_printers(accented)
        self.assertTrue(json.loads(sent[0])["complete"], "accents take two bytes, not six")
        with self.assertLogs("direct_print_agent.client", "WARNING"):
            client.send_printers(accented * 5)
        self.assertLessEqual(len(sent[1]), 256 * 1024)
        self.assertFalse(json.loads(sent[1])["complete"], "Odoo must not hide the rest")

    def test_a_refused_list_does_not_stop_the_jobs(self):
        client = FakeClient([named(1)])
        calls = []

        def send_printers(*args, **kw):
            calls.append(1)
            raise OdooError("too large", 413)

        client.send_printers = send_printers
        agent = self.make(client)
        with self.assertLogs("direct_print_agent.agent", "WARNING"):
            agent.run_once()
        agent.run_once()
        self.assertEqual((self.printed, len(calls)), (["doc1"], 1))


class Odoo(Batches):
    """Takes jobs as lost after 10 minutes without news, like Odoo."""

    def __init__(self, jobs, clock):
        super().__init__(jobs)
        self.clock, self.heard, self.waiting = clock, clock[0], [job["delivery"] for job in jobs]
        self.asked = 0

    def _news(self):
        if self.clock[0] - self.heard > 600:
            self.waiting = []
        self.heard = self.clock[0]

    def send_progress(self, job_id, delivery):
        self.asked += 1
        self._news()
        return {"ok": True, "ignored": delivery not in self.waiting, "valid": list(self.waiting)}

    def send_result(self, job_id, ok, error="", delivery="", uncertain=False):
        self._news()
        ignored = delivery not in self.waiting
        self.waiting = [other for other in self.waiting if other != delivery]
        self.results.append((job_id, ok, uncertain, ignored))
        return {"ok": True, "ignored": ignored, "valid": list(self.waiting)}


class TestLongJob(AgentCase):
    """A printer can take longer than what Odoo waits: both copies would come out if the user prints it again."""

    def setUp(self):
        self.now = [1000.0]
        self.sent = []
        patcher = patch("direct_print_agent.agent.time", monotonic=lambda: self.now[0], time=lambda: self.now[0])
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, client, seconds=16, pieces=48):
        """A label printer that needs `seconds` for each piece of the document."""

        def sendall(chunk):
            self.now[0] += seconds
            self.sent.append(len(chunk))

        content = base64.b64encode(b"x" * printers.RAW_CHUNK * pieces).decode()
        client.jobs[0].update(format="raw", printer=ZEBRA.key, content=content)
        agent = self.make(client, send_raw=printers.send_raw)
        with (
            patch.object(printers.socket, "create_connection") as connect,
            patch.object(printers, "_say_goodbye"),
            contextlib.suppress(OdooError),
        ):
            connect.return_value.__enter__.return_value = connect.return_value
            connect.return_value.sendall.side_effect = sendall
            agent.run_once()
        return agent

    def test_odoo_knows_that_it_goes_on(self):
        client = Odoo([named(1), named(2)], self.now)
        self._run(client)
        self.assertEqual(len(self.sent), 48)
        self.assertEqual(client.results, [(1, True, False, False), (2, True, False, False)])
        self.assertLess(client.asked, 14, "once a minute")

    def test_it_stops_when_odoo_took_it_as_lost(self):
        client = Odoo([named(1)], self.now)
        news = client._news

        def lost():
            news()
            if self.now[0] > 1300:
                client.waiting = []

        client._news = lost
        with self.assertLogs("direct_print_agent.agent", "WARNING"):
            self._run(client)
        self.assertLess(len(self.sent), 24)
        self.assertEqual(client.results, [(1, False, True, True)], "part of it may be on paper")

    def test_nothing_more_is_printed_once_revoked(self):
        for wait, sent in ((70, 0), (0, 4)):  # before it starts, and half way
            self.sent.clear()
            client = Odoo([named(1), named(2)], self.now)
            fetch, refused = client.fetch_jobs, OdooError("Odoo answered 401", 401)

            def slow_answer(fetch=fetch, wait=wait):
                jobs = fetch()
                self.now[0] += wait
                return jobs

            with (
                patch.object(client, "fetch_jobs", slow_answer),
                patch.object(client, "send_progress", side_effect=refused) as asked,
                patch.object(client, "send_result", side_effect=refused),
                self.assertLogs("direct_print_agent.agent", "ERROR"),
            ):
                agent = self._run(client, pieces=10)
            asked.assert_called_once()
            self.assertEqual((len(self.sent), self.printed), (sent, []))
            (pending,) = agent._outbox
            self.assertEqual((pending.result.ok, pending.result.uncertain), (False, bool(sent)))

    def test_revoked_after_the_connection_was_lost(self):
        """The results do not get through either, so it is the next document that finds out."""
        client = Odoo([named(1), named(2), named(3)], self.now)
        agent = self.make(client)

        def slow(key, data, title, **kw):
            self.printed.append(title)
            self.now[0] += 70

        agent._print_pdf = slow
        with (
            patch.object(client, "send_result", side_effect=OdooError("down")),
            patch.object(client, "send_progress", side_effect=OdooError("Odoo answered 401", 401)),
            self.assertLogs("direct_print_agent.agent", "ERROR"),
            self.assertRaises(OdooError),
        ):
            agent.run_once()
        self.assertEqual(self.printed, ["doc1"])
        self.assertEqual([item.result.ok for item in agent._outbox], [True, False, False])

    def test_it_stops_by_itself_without_odoo(self):
        """No connection, or a module that does not answer this."""
        for problem in (OdooError("down"), OdooError("Odoo answered 404", 404), None):
            self.sent.clear()
            client = Odoo([named(1), named(2)], self.now)
            answer = {"side_effect": problem} if problem else {"return_value": {"ok": True}}
            start = self.now[0]
            with (
                patch.object(client, "send_progress", **answer),
                self.assertLogs("direct_print_agent.agent", "WARNING"),
            ):
                self._run(client)
            self.assertLess(self.now[0] - start, 600, "before Odoo says that it was lost")
            self.assertEqual(client.results[0], (1, False, True, False))

    def test_another_one_is_not_started_without_time_to_finish(self):
        client = Odoo([named(1), named(2)], self.now)
        client.send_progress = FakeClient([]).send_progress
        agent = self.make(client)

        def slow(key, data, title, **kw):
            self.printed.append(title)
            self.now[0] += 400

        agent._print_pdf = slow
        client.send_result = lambda *a, **k: (_ for _ in ()).throw(OdooError("down"))
        with self.assertLogs("direct_print_agent.agent", "WARNING"), self.assertRaises(OdooError):
            agent.run_once()
        self.assertEqual(self.printed, ["doc1"])
        self.assertFalse(agent._outbox[1].result.uncertain)


class TestWatched(unittest.TestCase):
    """The program that prints PDF documents."""

    def test_exit_code(self):
        self.assertEqual(printers._run_watched([sys.executable, "-c", "raise SystemExit(3)"], 30, printers.go_on), 3)

    def test_it_is_stopped(self):
        def stop():
            raise printers.PrintError("not ours", uncertain=True)

        forever = [sys.executable, "-c", "import time; time.sleep(60)"]
        started = time.monotonic()
        with patch.object(printers, "WATCH_SECONDS", 0.2):
            with self.assertRaises(printers.PrintError):
                printers._run_watched(forever, 30, stop)
            with self.assertRaises(subprocess.TimeoutExpired):
                printers._run_watched(forever, 0.5, printers.go_on)
        self.assertLess(time.monotonic() - started, 20)


class TestUncertain(unittest.TestCase):
    def test_connection_lost_while_printing(self):
        """Once connected, some labels may be on paper: it must not be repeated by itself."""
        with (
            patch.object(printers.socket, "create_connection") as connect,
            self.assertRaises(printers.PrintError) as ctx,
        ):
            connect.return_value.__enter__.return_value = connect.return_value
            connect.return_value.sendall.side_effect = [None, ConnectionResetError()]
            printers.send_raw("tcp://h:9100", b"x", copies=3)
        self.assertTrue(ctx.exception.uncertain)
        with self.assertRaises(printers.PrintError) as ctx:
            printers.send_raw("tcp://127.0.0.1:1", b"x", timeout=1)
        self.assertFalse(ctx.exception.uncertain)

    def test_copies_go_in_one_connection(self):
        server = socket.create_server(("127.0.0.1", 0))
        received = []

        def accept():
            conn, _ = server.accept()
            with conn:
                while chunk := conn.recv(1024):
                    received.append(chunk)

        thread = threading.Thread(target=accept)
        thread.start()
        printers.send_raw(f"tcp://127.0.0.1:{server.getsockname()[1]}", b"^XA^XZ", copies=3)
        thread.join(5)
        server.close()
        self.assertEqual(b"".join(received), b"^XA^XZ" * 3)

    def _printer(self, behave):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def accept():
            conn, _ = server.accept()
            with conn:
                behave(conn)

        thread = threading.Thread(target=accept, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        return f"tcp://127.0.0.1:{server.getsockname()[1]}"

    def test_printer_that_breaks_the_connection(self):
        def reset(conn):
            conn.recv(1000)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if os.name == "nt" else "ii", 1, 0))

        for size in (100_000, 5_000_000):
            with self.assertRaises(printers.PrintError) as ctx:
                printers.send_raw(self._printer(reset), b"x" * size)
            self.assertTrue(ctx.exception.uncertain)

    def test_printer_that_stops_reading(self):
        free = threading.Event()
        self.addCleanup(free.set)
        with patch.object(printers, "RAW_STALLED", 0.5), self.assertRaises(printers.PrintError) as ctx:
            printers.send_raw(self._printer(lambda conn: free.wait(10)), b"x" * 20_000_000, timeout=0.5)
        self.assertTrue(ctx.exception.uncertain)

    def test_slow_printer_gets_everything(self):
        """The limit is for a printer that stops, not for a long job."""
        received = []

        def slow(conn):
            while chunk := conn.recv(65536):
                received.append(len(chunk))
                time.sleep(0.02)

        with patch.object(printers, "RAW_STALLED", 0.5):
            printers.send_raw(self._printer(slow), b"x" * 5_000_000, timeout=0.5)
        time.sleep(0.5)
        self.assertEqual(sum(received), 5_000_000)

    def test_printer_that_does_not_close_is_fine(self):
        free = threading.Event()
        self.addCleanup(free.set)
        with patch.object(printers, "RAW_GOODBYE", 0.2):
            printers.send_raw(self._printer(lambda conn: free.wait(10)), b"^XA^XZ")


class TestUrl(unittest.TestCase):
    def test_address_copied_from_the_browser(self):
        for pasted in (
            "https://X.odoo.com/odoo",
            "https://x.odoo.com/web/login?db=a#b",
            "https://x.odoo.com/odoo/a/1/",
        ):
            self.assertEqual(clean_url(pasted), "https://x.odoo.com")
        self.assertEqual(clean_url("https://x.com/website"), "https://x.com/website")

    def test_only_safe_addresses(self):
        self.assertEqual(clean_url(" https://Odoo.Example.com/ "), "https://odoo.example.com")
        for good in ("http://localhost:8069", "http://127.0.0.1:8069", "http://[::1]:8069", "https://x.com/erp"):
            self.assertEqual(clean_url(good), good)
        for bad in (
            "http://localhost.evil.com",
            "http://localhost@evil.com",
            "http://127.0.0.1.evil.com",
            "https://user:pass@x.com",
            "https://x.com:99999",
            "https://",
            "x.com",
            "ftp://x.com",
            "",
        ):
            with self.assertRaises(ValueError, msg=bad):
                clean_url(bad)

    def test_the_token_never_follows_a_redirect(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))  # else Windows may reset the connection
                seen.append((self.path, self.headers.get("Authorization")))
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/elsewhere")
                self.end_headers()

            do_GET = do_POST

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with self.assertRaisesRegex(OdooError, "redirects to"):
                OdooClient(f"http://127.0.0.1:{server.server_port}", "7.secret").fetch_jobs()
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual([path for path, _token in seen], ["/direct_print/agent/jobs"])

    def test_lost_answers_are_asked_again(self):
        sent, answers = (
            [],
            [b'{"jobs": [{"id"', http.client.IncompleteRead(b"x", 5), b"", b'{"jobs": [{"id": 1}]}'],
        )
        answers += [b'{"jobs": []}', b'{"jobs": []}']

        def opener(req, timeout):
            sent.append(json.loads(req.data))
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return io.BytesIO(answer)

        client = OdooClient("https://x.com", "7.a", opener=opener)
        for _try in range(4):
            with self.assertRaises(OdooError):
                client.fetch_jobs()
        again = OdooClient("https://x.com", "7.b", opener=opener)
        again.take_over(client)  # paired again meanwhile
        again.fetch_jobs()
        again.fetch_jobs()
        self.assertEqual(sent[4]["lost"], [request["poll"] for request in sent[:4]])
        self.assertEqual(sent[5]["lost"], [])

    def test_a_result_needs_a_confirmation(self):
        client = OdooClient("https://x.com", "7.a", opener=lambda req, timeout: io.BytesIO(b"{}"))
        with self.assertRaises(OdooError):
            client.send_result(1, True)

    def test_other_servers_are_explained(self):
        class Page(io.BytesIO):
            pass

        client = OdooClient("https://x.com", opener=lambda req, timeout: Page(b"<html>login</html>"))
        with self.assertRaisesRegex(OdooError, "did not answer like Odoo"):
            client.pair("1-A", "pc", "1")


class TestConfig(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "agent.json"
        self.addCleanup(self._close_logs)  # runs before the folder is deleted

    def save(self, **vals):
        config = {"url": "https://a.com", "token": "7.secret", "paired_with": {"url": "https://a.com", "db": ""}}
        save_config(self.path, {**config, **vals})

    def run_main(self, *args):
        with contextlib.redirect_stderr(io.StringIO()) as err, patch.object(Agent, "run_forever") as run:
            try:
                code = main(["--config", str(self.path), *args])
            except SystemExit as exc:
                code = exc.code
        return code, err.getvalue(), run

    def test_token_is_not_sent_to_another_server(self):
        self.save()
        for args in (["--url", "https://evil.com"], ["--db", "other"]):
            before = self.path.read_bytes()
            code, err, run = self.run_main(*args)
            self.assertEqual(code, 2)
            self.assertIn("--pair", err)
            run.assert_not_called()
            self.assertEqual(self.path.read_bytes(), before, "and nothing is saved")
        self.assertEqual(self.run_main("--url", "https://a.com/")[0], 0, "the same one is fine")

    def test_edited_file_does_not_send_the_token_either(self):
        self.save(url="https://evil.com")
        config = load_config(self.path)
        self.assertFalse(paired(config))
        code, _err, run = self.run_main("--service")
        self.assertEqual(code, 1)
        run.assert_not_called()

    def _close_logs(self):
        for handler in logging.getLogger().handlers[:]:
            handler.close()
            logging.getLogger().removeHandler(handler)

    def test_older_configuration_still_works(self):
        self.path.write_text(json.dumps({"url": "https://a.com", "token": "7.secret"}), encoding="utf-8")
        self.assertTrue(paired(load_config(self.path)))

    def test_pairing_errors_are_explained(self):
        with patch.object(OdooClient, "pair", side_effect=OdooError("Odoo answered 401", 401)):
            code, err, _run = self.run_main("--url", "https://a.com", "--pair", "1-X")
        self.assertEqual(code, 1)
        self.assertIn("Could not pair", err)
        self.assertFalse(self.path.exists())

    def test_starts_even_if_printers_cannot_be_listed(self):
        self.save()
        with patch.object(printers, "list_system_printers", side_effect=printers.PrintError("no spooler")):
            _code, _err, run = self.run_main()
        run.assert_called_once()

    def test_token_from_another_computer_is_dropped(self):
        stored = {"url": "https://a.com", "token_dpapi": "bm90IG1pbmU=", "raw_printers": {"Z": "tcp://h"}}
        self.path.write_text(json.dumps(stored), encoding="utf-8-sig")
        with self.assertLogs("direct_print_agent.config", "WARNING"):
            config = load_config(self.path)
        self.assertFalse(paired(config))
        self.assertEqual(config["raw_printers"], {"Z": "tcp://h"}, "the rest is kept")

    def test_wrong_types_do_not_stop_a_running_agent(self):
        self.save()
        good = json.loads(self.path.read_text(encoding="utf-8"))
        reload = watch(self.path)
        for wrong in ({"raw_printers": ["tcp://h"]}, {"raw_printers": {"Z": 9100}}, {"url": 5}, {"pdf_settings": [1]}):
            self.path.write_text(json.dumps({**good, **wrong}), encoding="utf-8")
            self.assertIsNone(reload(), wrong)
        self.path.write_text(json.dumps({**good, "raw_printers": {"Zebra 2": "tcp://h"}}), encoding="utf-8")
        self.assertEqual([printer.name for printer in reload().raw_printers], ["Zebra 2"])

    def test_changing_an_option_does_not_start_another_agent(self):
        self.save()
        for args in (["--pdf-settings", "fit"], ["--raw", "Zebra=tcp://10.0.0.5:9100"]):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code, _err, run = self.run_main(*args)
            self.assertEqual(code, 0)
            self.assertIn("Saved", out.getvalue())
            run.assert_not_called()
        config = load_config(self.path)
        self.assertEqual((config["pdf_settings"], config["raw_printers"]), ("fit", {"Zebra": "tcp://10.0.0.5:9100"}))
        before = self.path.read_bytes()
        self.run_main()[2].assert_called_once()
        self.assertEqual(self.path.read_bytes(), before)

    def test_pairing_while_the_service_starts_is_noticed(self):
        self.save()

        def load(path):
            config = load_config(path)
            self.save(token="7.paired-right-after-reading-it")
            return config

        with patch("direct_print_agent.__main__.load_config", load), patch.object(Agent, "__init__") as init:
            init.return_value = None
            self.run_main("--service")
        self.assertEqual(init.call_args.kwargs["reload"]().client.token, "7.paired-right-after-reading-it")

    def test_broken_file_can_be_replaced_by_pairing(self):
        self.path.write_text("{half", encoding="utf-8")
        self.addCleanup(self._close_logs)
        with self.assertLogs("direct_print_agent", "ERROR"):
            self.assertEqual(self.run_main("--service")[0], 1)
        with self.assertLogs("direct_print_agent"), patch.object(OdooClient, "pair", return_value="7.new"):
            self.run_main("--url", "https://a.com", "--pair", "1-x")
        self.assertEqual(load_config(self.path)["token"], "7.new")
        self.assertTrue(self.path.with_name("agent.json.broken").exists())

    def test_file_is_private(self):
        self.save()
        if os.name != "nt":
            self.assertEqual(self.path.stat().st_mode & 0o077, 0)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["agent.json"], "no temporary files left")

    def test_running_service_takes_the_new_pairing(self):
        self.save()
        reload = watch(self.path)
        self.assertIsNone(reload())
        self.save(token="7.new-secret-after-pairing")
        settings = reload()
        self.assertEqual(settings.client.token, "7.new-secret-after-pairing")
        self.assertIsNone(reload())
        self.path.write_text("{half", encoding="utf-8")
        self.assertIsNone(reload(), "a broken file does not stop the agent")


class TestReload(AgentCase):
    def test_printer_gets_a_moment_after_a_failure(self):
        client = FlakyClient([named(1)])
        waited = []

        def broken(key, data, copies=1):
            raise printers.PrintError("off")

        def sleep(seconds):
            waited.append((seconds, len(client.jobs)))
            raise KeyboardInterrupt

        agent = self.make(client)
        agent._send_raw = agent._print_pdf = broken
        with self.assertLogs("direct_print_agent.agent"), self.assertRaises(KeyboardInterrupt):
            agent.run_forever(sleep=sleep)
        self.assertEqual(len(waited), 1)

    def test_revoked_agent_recovers_after_pairing_again(self):
        class Revoked(FlakyClient):
            def fetch_jobs(self):
                raise OdooError("no", 401)

        class Stop(Exception):
            pass

        class Last(FlakyClient):
            def fetch_jobs(self):
                raise Stop

        new = FlakyClient([named(1)])
        replacements = [None, Settings(new), None, None]
        waited = []

        def sleep(seconds):
            waited.append(seconds)
            if len(waited) > 5:
                raise KeyboardInterrupt

        agent = self.make(Revoked([]), reload=lambda: replacements.pop(0) if replacements else None)
        agent._outbox.append("pending")
        with (
            patch.object(agent, "_send_results", wraps=lambda: None),
            self.assertLogs("direct_print_agent.agent"),
            self.assertRaises(KeyboardInterrupt),
        ):
            agent.run_forever(stop_on_unauthorized=False, sleep=sleep)
        self.assertIs(agent.client, new)
        self.assertEqual(self.printed, ["doc1"])
        self.assertEqual(waited[:2], [5, 5], "it does not wait the whole 5 minutes")

    def test_pending_results_only_survive_for_the_same_agent(self):
        agent = self.make(FlakyClient([]))
        agent._done["d1"] = True
        agent.apply(Settings(FlakyClient([])))
        self.assertTrue(agent._done)
        other = FlakyClient([])
        other.identity = ("https://b", None, "1")
        agent.apply(Settings(other))
        self.assertFalse(agent._done)


if __name__ == "__main__":
    unittest.main()

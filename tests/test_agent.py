# Copyright 2026 Fernando Magdaleno Delgado
# License MIT (see the LICENSE file).

import base64
import json
import socket
import threading
import unittest
import urllib.error

from direct_print_agent import printers
from direct_print_agent.agent import Agent, newer_than
from direct_print_agent.client import OdooClient, OdooError


class FakeClient:
    identity = ("https://a", None, "1")

    def take_over(self, previous):
        pass

    def __init__(self, jobs):
        self.jobs = list(jobs)
        self.results = []
        self.printers = None
        self.latest = ""

    def send_printers(self, printers, version="", complete=True):
        self.printers = printers
        self.complete = complete
        self.version = version
        return self.latest

    def fetch_jobs(self):
        jobs, self.jobs = self.jobs, []
        return jobs

    def send_progress(self, job_id, delivery):
        raise OdooError("Odoo answered 404", 404)  # like the modules that do not know it

    def send_result(self, job_id, ok, error="", delivery="", uncertain=False):
        self.results.append((job_id, ok, error))


def job(job_id, fmt="pdf", printer="laser", content=b"%PDF"):
    return {
        "id": job_id,
        "format": fmt,
        "printer": printer,
        "name": "Invoice",
        "content": base64.b64encode(content).decode(),
    }


class TestAgent(unittest.TestCase):
    def make(self, jobs, **kw):
        self.printed = []
        client = FakeClient(jobs)
        agent = Agent(
            client,
            raw_printers=[printers.Printer("tcp://10.0.0.5:9100", "Zebra", "raw")],
            list_system=lambda: [printers.Printer("laser", "Laser", "pdf")],
            print_pdf=lambda key, data, title, **kw: self.printed.append(("pdf", key, data)),
            send_raw=lambda key, data, **kw: self.printed.append(("raw", key, data)),
            raw_status=lambda key: "offline",
            **kw,
        )
        return agent, client

    def test_reports_printers_and_prints(self):
        agent, client = self.make([job(1), job(2, "raw", "tcp://10.0.0.5:9100", b"^XA^XZ")])
        self.assertEqual(agent.run_once(), 2)
        self.assertEqual([(p["kind"], p["status"]) for p in client.printers], [("raw", "offline"), ("pdf", "unknown")])
        self.assertTrue(client.version)
        self.assertEqual(self.printed, [("pdf", "laser", b"%PDF"), ("raw", "tcp://10.0.0.5:9100", b"^XA^XZ")])
        self.assertEqual(client.results, [(1, True, ""), (2, True, "")])

    def test_same_job_is_not_printed_twice(self):
        agent, client = self.make([job(1)])
        agent.run_once()
        client.jobs = [job(1)]
        agent.run_once()
        self.assertEqual(len(self.printed), 1)
        self.assertEqual(client.results, [(1, True, ""), (1, True, "")])

    def test_errors_are_reported_not_raised(self):
        agent, client = self.make([job(1, "exe"), {**job(2), "content": "not base64!"}])

        def broken(key, data, title, **kw):
            raise printers.PrintError("paper jam")

        agent._print_pdf = broken
        client.jobs.append(job(3))
        agent.run_once()
        self.assertEqual([r[1] for r in client.results], [False, False, False])
        self.assertIn("paper jam", client.results[2][2])


class TestRawPrinter(unittest.TestCase):
    def test_parse_address(self):
        self.assertEqual(printers.parse_raw_address("tcp://10.0.0.5:9100"), ("10.0.0.5", 9100))
        self.assertEqual(printers.parse_raw_address("tcp://zebra.local"), ("zebra.local", 9100))
        for bad in ("10.0.0.5:9100", "tcp://host:99999", "tcp://host:abc"):
            with self.assertRaises(printers.PrintError):
                printers.parse_raw_address(bad)

    def test_send_raw_to_fake_printer(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        received = []

        def accept():
            conn, _ = server.accept()
            with conn:
                chunks = []
                while chunk := conn.recv(1024):
                    chunks.append(chunk)
                received.append(b"".join(chunks))

        thread = threading.Thread(target=accept)
        thread.start()
        printers.send_raw(f"tcp://127.0.0.1:{server.getsockname()[1]}", b"^XA^FDHello^FS^XZ")
        thread.join(5)
        server.close()
        self.assertEqual(received, [b"^XA^FDHello^FS^XZ"])

    def test_unreachable_printer(self):
        with self.assertRaises(printers.PrintError):
            printers.send_raw("tcp://127.0.0.1:1", b"x", timeout=1)


class TestUpdateNotice(unittest.TestCase):
    def test_version_comparison(self):
        self.assertTrue(newer_than("0.10.0", "0.9.0"))
        self.assertFalse(newer_than("0.2.0", "0.2.0"))
        self.assertFalse(newer_than("", "0.2.0"))

    def test_warns_once_when_odoo_knows_a_newer_agent(self):
        client = FakeClient([])
        client.latest = "99.0.0"
        agent = Agent(client, list_system=list)
        with self.assertLogs("direct_print_agent.agent", "WARNING") as logs:
            agent.report_printers()
            agent.report_printers()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("99.0.0", logs.output[0])


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestClient(unittest.TestCase):
    def test_requires_https(self):
        with self.assertRaises(ValueError):
            OdooClient("http://mycompany.com")
        OdooClient("http://localhost:8069")

    def test_sends_bearer_token(self):
        seen = []

        def opener(req, timeout):
            seen.append((req.full_url, req.get_header("Authorization"), json.loads(req.data)))
            return FakeResponse(b'{"jobs": []}')

        client = OdooClient("https://odoo.example.com/", "7.secret", opener=opener)
        self.assertEqual(client.fetch_jobs(), [])
        self.assertEqual(seen[0][:2], ("https://odoo.example.com/direct_print/agent/jobs", "Bearer 7.secret"))

    def test_sends_database_header_when_given(self):
        seen = []

        def opener(req, timeout):
            seen.append(req.get_header("X-odoo-database"))
            return FakeResponse(b'{"jobs": []}')

        OdooClient("https://odoo.example.com", "t", opener=opener, database="prod").fetch_jobs()
        OdooClient("https://odoo.example.com", "t", opener=opener).fetch_jobs()
        self.assertEqual(seen, ["prod", None])

    def test_http_errors_become_odoo_error(self):
        def opener(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)

        with self.assertRaises(OdooError) as ctx:
            OdooClient("https://odoo.example.com", "x", opener=opener).fetch_jobs()
        self.assertEqual(ctx.exception.status, 401)


if __name__ == "__main__":
    unittest.main()

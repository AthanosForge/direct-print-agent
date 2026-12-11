import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from direct_print_agent import printers, service
from direct_print_agent.__main__ import main
from direct_print_agent.agent import UNAUTHORIZED_RETRY, Agent
from direct_print_agent.client import OdooError


class Stop(Exception):
    pass


class FailingClient:
    def __init__(self, errors):
        self.errors = list(errors)

    def send_printers(self, printers, version=""):
        pass

    def fetch_jobs(self):
        raise self.errors.pop(0)


class TestRunForever(unittest.TestCase):
    def run_with(self, errors, **kw):
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= len(errors):
                raise Stop

        agent = Agent(FailingClient(errors), list_system=list)
        with self.assertRaises(Stop):
            agent.run_forever(sleep=sleep, **kw)
        return sleeps

    def test_service_survives_revoked_token_and_unexpected_errors(self):
        sleeps = self.run_with(
            [OdooError("no", 401), RuntimeError("boom"), OdooError("down", 502)], stop_on_unauthorized=False
        )
        self.assertEqual(sleeps[0], UNAUTHORIZED_RETRY)
        self.assertEqual(len(sleeps), 3)

    def test_slows_down_when_odoo_asks(self):
        sleeps = self.run_with([OdooError("busy", 429, retry_after=40)])
        self.assertEqual(sleeps, [40])

    def test_by_hand_a_revoked_token_stops(self):
        agent = Agent(FailingClient([OdooError("no", 401)]), list_system=list)
        with self.assertRaises(OdooError):
            agent.run_forever(sleep=lambda s: None)

    def test_printer_crash_is_reported_as_failed_job(self):
        def crash(*args, **kw):
            raise OSError("spooler stopped")

        agent = Agent(None, list_system=list, print_pdf=crash)
        ok, error = agent.process(
            {"id": 1, "format": "pdf", "printer": "x", "content": base64.b64encode(b"%PDF").decode()}
        )
        self.assertFalse(ok)
        self.assertIn("spooler stopped", error)


class TestPdf(unittest.TestCase):
    def test_document_suffix(self):
        self.assertEqual(printers.document_suffix(b"%PDF-1.7"), ".pdf")
        self.assertEqual(printers.document_suffix(b"\x89PNG\r\n"), ".png")
        self.assertEqual(printers.document_suffix(b"\xff\xd8\xff"), ".jpg")
        with self.assertRaises(printers.PrintError):
            printers.document_suffix(b"MZ executable")

    def test_sumatra_command(self):
        self.assertEqual(
            printers.sumatra_command("S.exe", "HP LaserJet", "C:/t/a.pdf", "noscale"),
            [
                "S.exe",
                "-print-to",
                "HP LaserJet",
                "-print-settings",
                "noscale",
                "-silent",
                "-exit-on-print",
                "C:/t/a.pdf",
            ],
        )

    def test_windows_printer_status(self):
        out = (
            '[{"n":"HP","s":"Normal"},{"n":"Zebra","s":"PaperOut"},{"n":"Old","s":"Offline"},{"n":"X","s":"DoorOpen"}]'
        )
        self.assertEqual(
            [(p.name, p.status) for p in printers.parse_windows_printers(out)],
            [("HP", "ready"), ("Zebra", "paper"), ("Old", "offline"), ("X", "error")],
        )
        self.assertEqual(printers.parse_windows_printers('{"n":"Solo","s":"Paused"}')[0].status, "paused")
        self.assertEqual(printers.parse_windows_printers(""), [])

    def test_raw_printer_status(self):
        import socket

        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        try:
            self.assertEqual(printers.raw_status(f"tcp://127.0.0.1:{server.getsockname()[1]}"), "ready")
        finally:
            server.close()
        self.assertEqual(printers.raw_status("tcp://127.0.0.1:1", timeout=1), "offline")

    def test_copies_and_duplex_options(self):
        self.assertEqual(printers.sumatra_settings("noscale"), "noscale")
        self.assertEqual(printers.sumatra_settings("fit", 3, True), "fit,3x,duplexlong")
        self.assertEqual(
            printers.cups_command("HP", "Invoice", 2, True),
            ["lp", "-d", "HP", "-t", "Invoice", "-n", "2", "-o", "sides=two-sided-long-edge", "-"],
        )

    def test_paper_tray_options(self):
        self.assertEqual(printers.sumatra_settings("noscale", paper_bin="Tray 2"), "noscale,bin=Tray 2")
        self.assertIn("InputSlot=Tray2", printers.cups_command("HP", "x", paper_bin="Tray2")[-2])
        with self.assertRaises(printers.PrintError):
            printers.sumatra_settings("noscale", paper_bin="Tray,3x")

    def test_agent_applies_copies(self):
        sent, printed = [], []
        agent = Agent(
            None,
            list_system=list,
            send_raw=lambda key, data: sent.append(data),
            print_pdf=lambda key, data, title, **kw: printed.append(kw),
        )
        agent.process(
            {
                "id": 1,
                "format": "raw",
                "printer": "tcp://x",
                "copies": 3,
                "content": base64.b64encode(b"^XA^XZ").decode(),
            }
        )
        agent.process(
            {
                "id": 2,
                "format": "pdf",
                "printer": "HP",
                "copies": 2,
                "duplex": True,
                "content": base64.b64encode(b"%PDF").decode(),
            }
        )
        self.assertEqual(sent, [b"^XA^XZ" * 3])
        self.assertEqual(printed, [{"settings": "noscale", "copies": 2, "duplex": True, "paper_bin": ""}])

    def test_find_sumatra_from_environment(self):
        with tempfile.NamedTemporaryFile(suffix=".exe", delete=False) as fh:
            path = fh.name
        try:
            with patch.dict(os.environ, {"SUMATRA_PDF": path}):
                self.assertEqual(printers.find_sumatra(), path)
        finally:
            os.unlink(path)

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_windows_print_runs_sumatra_with_a_temp_file(self):
        seen = {}

        def fake_run(args, **kw):
            seen["args"] = args
            seen["content"] = Path(args[-1]).read_bytes()

            class Res:
                returncode = 0

            return Res()

        with (
            patch.object(printers, "find_sumatra", return_value="S.exe"),
            patch.object(printers.subprocess, "run", fake_run),
        ):
            printers.print_pdf("Laser", b"\x89PNG fake", settings="fit")
        self.assertEqual(seen["args"][:6], ["S.exe", "-print-to", "Laser", "-print-settings", "fit", "-silent"])
        self.assertTrue(seen["args"][-1].endswith(".png"))
        self.assertEqual(seen["content"], b"\x89PNG fake")
        self.assertFalse(Path(seen["args"][-1]).exists(), "the temp file is deleted")

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_windows_missing_printer_has_a_clear_error(self):
        class Res:
            returncode = 1

        with (
            patch.object(printers, "find_sumatra", return_value="S.exe"),
            patch.object(printers.subprocess, "run", lambda *a, **k: Res()),
            patch.object(printers, "_list_windows", return_value=[printers.Printer("Laser", "Laser", "pdf")]),
        ):
            with self.assertRaisesRegex(printers.PrintError, "not installed"):
                printers.print_pdf("Gone", b"%PDF")
            with self.assertRaisesRegex(printers.PrintError, "driver"):
                printers.print_pdf("Laser", b"%PDF")


class TestSecret(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_token_is_encrypted_in_the_config_file(self):
        from direct_print_agent.__main__ import load_config, save_config

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "agent.json"
            save_config(path, {"url": "https://x", "token": "7.very-secret"})
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("very-secret", text)
            self.assertIn("token_dpapi", text)
            self.assertEqual(load_config(path)["token"], "7.very-secret")


class TestService(unittest.TestCase):
    def test_task_command_and_modes(self):
        cmd = service.task_command(r"C:\Py\pythonw.exe", Path(r"C:\Users\x\agent.json"), Path(r"C:\a\run_agent.py"))
        self.assertEqual(cmd, r'"C:\Py\pythonw.exe" "C:\a\run_agent.py" --service --config "C:\Users\x\agent.json"')
        logon = service.schtasks_create_args(cmd)
        self.assertEqual(logon[-4:], ["/SC", "ONLOGON", "/RL", "LIMITED"])
        startup = service.schtasks_create_args(cmd, at_startup=True)
        self.assertEqual(startup[-4:], ["/SC", "ONSTART", "/RU", "SYSTEM"])

    def test_task_command_too_long(self):
        with self.assertRaises(service.ServiceError):
            service.task_command("p" * 200, Path("c" * 100))

    def test_systemd_unit(self):
        unit = service.systemd_unit("/usr/bin/python3", Path("/etc/dp.json"), "printer", Path("/opt/a/run_agent.py"))
        self.assertIn("ExecStart=/usr/bin/python3 /opt/a/run_agent.py --service --config /etc/dp.json", unit)
        self.assertIn("Restart=always", unit)
        self.assertIn("User=printer", unit)

    def test_service_mode_without_pairing_logs_and_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "agent.json"
            self.assertEqual(main(["--service", "--config", str(config)]), 1)
            import logging

            logging.shutdown()
            logging.getLogger().handlers.clear()
            self.assertIn("pair the agent first", config.with_suffix(".log").read_text(encoding="utf-8"))
            self.assertFalse(config.exists(), "the service never writes the configuration")


if __name__ == "__main__":
    unittest.main()

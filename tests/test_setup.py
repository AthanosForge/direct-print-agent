# Copyright 2026 Fernando Magdaleno Delgado
# License MIT (see the LICENSE file).

import unittest
from pathlib import Path
from unittest.mock import patch

from direct_print_agent import setup
from direct_print_agent.client import OdooError


class TestSetup(unittest.TestCase):
    def test_guided_setup(self):
        answers = iter(
            [
                "https://odoo.example.com",
                "",
                "1-BAD",  # first try: wrong code
                "https://odoo.example.com",
                "prod",
                "1-GOOD",  # second try
                "y",
                "Zebra",
                "192.168.1.50",  # one label printer
                "n",  # no more
                "y",  # install the service
            ]
        )
        said, saved, installed = [], [], []

        def pair(self, code, hostname, version):
            if code != "1-GOOD":
                raise OdooError("no", 401)
            self.paired_db = self.database
            return "1.token"

        with (
            patch("direct_print_agent.client.OdooClient.pair", pair),
            patch("direct_print_agent.agent.Agent.printers", lambda self, check_raw=False: []),
        ):
            code = setup.run(
                {},
                Path("agent.json"),
                lambda path, config: saved.append(dict(config)),
                ask=lambda prompt: next(answers),
                say=said.append,
                install=lambda path: installed.append(path) or "installed",
            )
        self.assertEqual(code, 0)
        self.assertTrue(any("code is wrong or expired" in line for line in said))
        self.assertEqual(
            saved[-1],
            {
                "url": "https://odoo.example.com",
                "token": "1.token",
                "db": "prod",
                "paired_with": {"url": "https://odoo.example.com", "db": "prod"},
                "raw_printers": {"Zebra": "tcp://192.168.1.50"},
            },
        )
        self.assertEqual(saved[0]["token"], "1.token", "saved as soon as it is paired")
        self.assertNotIn("raw_printers", saved[0])
        self.assertEqual(installed, [Path("agent.json")])


if __name__ == "__main__":
    unittest.main()

# Direct Print agent

The local print agent of **[Direct Print for Odoo](https://athanosforge.com/apps/direct-print)**,
the Odoo app that prints reports and carrier labels straight to the printers of your company.

Odoo usually runs on a server on the internet and can't see the printers of your office. This small program runs on
one computer of that network: every few seconds it asks your Odoo over HTTPS whether there is something to print, and
sends it to the right printer.

- **Only outgoing connections:** no ports to open in your router or firewall.
- **Office printers** (PDF and images): through the Windows spooler with SumatraPDF, or CUPS on Linux.
- **Label printers** (ZPL, Zebra and compatible): straight to port 9100 on the network.
- **Paired once** with a one-time code from Odoo; the token it gets is stored encrypted on Windows, is only sent to
  the Odoo it was paired with, and never follows a redirect.
- **Only prints where it offered to:** the printers of this computer and the label printers you set up here, whatever
  address Odoo asks for.
- **No double prints:** every handover is confirmed by its own number. If the connection with a printer is lost half
  way, the job is marked as failed for you to check the paper, instead of being repeated. If a batch takes so long that
  Odoo has given it up (e.g. the computer was asleep), the rest of it is not printed.
- **Long jobs:** while something prints, the agent tells Odoo every minute. If Odoo had already given it up as lost, or does
  not answer for 8 minutes, the agent stops, as somebody may have printed it again.
- **No dependencies:** Python 3.10+ standard library only.

It works with Direct Print on Odoo 18, 19 and 20. The Odoo module is sold on the Odoo Apps Store; this agent is free
and open source (MIT), so your IT team can check exactly what runs in your network.

## Install

**Windows:** download `direct-print-agent-<version>-win64.zip` from
[Releases](https://github.com/AthanosForge/direct-print-agent/releases/latest). It brings its own Python and
SumatraPDF: nothing else to install.

1. Before unzipping: right-click the zip › **Properties** › tick **Unblock** › OK. The agent is not code-signed, and
   this stops Windows from warning about files downloaded from the internet.
2. Unzip it in a permanent folder, e.g. `C:\DirectPrint`.
3. In Odoo: **Direct Print › Agents › New › Generate pairing code**.
4. Double-click `install.bat` and answer the questions (Odoo address, database if you have several, the code).

**Linux:** Python 3.10+ and CUPS. Clone or download this repository and run `python3 run_agent.py --setup`.

The full user guide, in English and Spanish: [athanosforge.com](https://athanosforge.com/apps/direct-print).

## Commands

| Command | What it does |
| --- | --- |
| `run.bat --list` (`python3 run_agent.py --list`) | Show the printers found and their status |
| `run.bat --setup` | Run the guided setup again |
| `run.bat --pdf-settings fit` | Shrink PDFs to the paper (default `noscale`, right for labels) and end |
| `run.bat --install-service [--at-startup]` | Start with the user's session (or with Windows, as SYSTEM); a `systemd` unit on Linux |
| `run.bat --uninstall-service` | Stop starting automatically |

To pair it again, or with another Odoo or database, generate a new code and run
`run.bat --url https://... --pair CODE` (or `--setup`). It saves the pairing and ends: an
agent that is already running picks up the change by itself; if there is none, start it with `run.bat`. Changing `--url` or `--db` without a code is refused.

With `--at-startup` the agent runs as SYSTEM, so only administrators should be able to change its folder: the Windows
bundle sets those permissions on its own folder when it installs the service.

Its configuration and its log stay in the profile of whoever installs it: do it from an account that only
administrators use.

To update on Windows, stop the agent (`run.bat --uninstall-service`), unzip the new version over the old one and run
`install.bat` again.

On Linux the service runs as the owner of the configuration file. Run the setup as a normal user; if installing the
service needs administrator rights, it shows the `sudo` command to run.

The configuration is kept in `~/.direct_print_agent.json` (`%USERPROFILE%` on Windows) and the log next to it.

## Development

```
python -m unittest discover -s tests -t .
ruff check . && ruff format --check .
python build_windows.py      # -> dist/direct-print-agent-<version>-win64.zip (put SumatraPDF.exe in bin/ first)
```

The build only accepts the exact Python and SumatraPDF files whose SHA-256 is in `build_windows.py`.

## Support

support@athanosforge.com — tell us your Odoo version, your printer model and the agent's log.

## License

MIT, see [LICENSE](LICENSE). Copyright (c) 2026 Fernando Magdaleno Delgado.

The Windows bundle also contains two programs of others, unmodified, with their licenses in its `licenses` folder:

- The embeddable Python from python.org (PSF License).
- SumatraPDF 3.6.1 (GPLv3, with MuPDF under the AGPLv3), which the agent starts as a separate program to print. Its
  licenses and [where to get its source code](third_party/sumatrapdf/README.txt) are in `third_party/sumatrapdf`.

Windows, Zebra and the other names belong to their owners; this project is not affiliated with them.

---

**En español:** agente local de impresión de Direct Print para Odoo. Descarga el zip para Windows en
[Releases](https://github.com/AthanosForge/direct-print-agent/releases/latest); antes de descomprimirlo, clic derecho ›
Propiedades › marca **Desbloquear**. Guía completa en
[español](https://athanosforge.com/apps/direct-print). Licencia MIT.

# Direct Print agent

The local print agent of **[Direct Print for Odoo](https://github.com/AthanosForge/apps-docs/tree/main/direct-print)**,
the Odoo app that prints reports and carrier labels straight to the printers of your company.

Odoo usually runs on a server on the internet and can't see the printers of your office. This small program runs on
one computer of that network: every few seconds it asks your Odoo over HTTPS whether there is something to print, and
sends it to the right printer.

- **Only outgoing connections:** no ports to open in your router or firewall.
- **Office printers** (PDF and images): through the Windows spooler with SumatraPDF, or CUPS on Linux.
- **Label printers** (ZPL, Zebra and compatible): straight to port 9100 on the network.
- **Paired once** with a one-time code from Odoo; the token it gets is stored encrypted on Windows.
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
3. In Odoo: **Settings › Technical › Direct Print › Agents › New › Generate pairing code**.
4. Double-click `install.bat` and answer the questions (Odoo address, database if you have several, the code).

**Linux:** Python 3.10+ and CUPS. Clone or download this repository and run `python3 run_agent.py --setup`.

The full user guide: [English](https://github.com/AthanosForge/apps-docs/blob/main/direct-print/USER_GUIDE.md) ·
[Español](https://github.com/AthanosForge/apps-docs/blob/main/direct-print/MANUAL_USO.md).

## Commands

| Command | What it does |
| --- | --- |
| `run.bat --list` (`python3 run_agent.py --list`) | Show the printers found and their status |
| `run.bat --setup` | Run the guided setup again |
| `run.bat --pdf-settings fit` | Shrink PDFs to the paper (default `noscale`, right for labels) |
| `run.bat --install-service [--at-startup]` | Start with the user's session (or with Windows, as SYSTEM); a `systemd` unit on Linux |
| `run.bat --uninstall-service` | Stop starting automatically |

The configuration is kept in `~/.direct_print_agent.json` (`%USERPROFILE%` on Windows) and the log next to it.

## Development

```
python -m unittest discover -s tests -t .
ruff check . && ruff format --check .
python build_windows.py      # -> dist/direct-print-agent-<version>-win64.zip (put SumatraPDF.exe in bin/ first)
```

## Support

support@athanosforge.com — tell us your Odoo version, your printer model and the agent's log.

## License

MIT, see [LICENSE](LICENSE). The Windows bundle also contains the embeddable Python from python.org
(PSF License) and SumatraPDF (GPLv3, [source](https://github.com/sumatrapdfreader/sumatrapdf)), which runs as a
separate program; their licenses are in the `licenses` folder of the bundle.

---

**En español:** agente local de impresión de Direct Print para Odoo. Descarga el zip para Windows en
[Releases](https://github.com/AthanosForge/direct-print-agent/releases/latest); antes de descomprimirlo, clic derecho ›
Propiedades › marca **Desbloquear**. Guía completa en
[español](https://github.com/AthanosForge/apps-docs/blob/main/direct-print/MANUAL_USO.md). Licencia MIT.

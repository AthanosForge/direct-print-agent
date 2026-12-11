"""Build a ready-to-run Windows bundle of the agent: no Python installation needed on the target PC.

    python build_windows.py            -> dist/direct-print-agent-<version>-win64.zip

The zip holds the official embeddable Python from python.org, the agent, SumatraPDF (from bin/, if present)
and an install.bat that runs the guided setup. It is not code-signed.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PYTHON_VERSION = "3.12.8"
PYTHON_URL = f"https://www.python.org/ftp/python/{PYTHON_VERSION}/python-{PYTHON_VERSION}-embed-amd64.zip"

INSTALL_BAT = r"""@echo off
rem Direct Print agent - guided setup (pairs with Odoo and can start the agent with Windows)
cd /d "%~dp0"
python\python.exe run_agent.py --setup
pause
"""
RUN_BAT = r"""@echo off
cd /d "%~dp0"
python\python.exe run_agent.py %*
"""
README = """Direct Print agent for Odoo
===========================

Before unzipping: right-click the zip > Properties > tick "Unblock" > OK.
Windows then won't warn about files downloaded from the internet (the agent is not code-signed).

1. Unzip this folder somewhere permanent, e.g. C:\\DirectPrint
2. In Odoo: Settings > Technical > Direct Print > Agents > New > Generate pairing code
3. Double-click install.bat and follow the questions.

run.bat --list   shows the printers this computer can offer.
Licenses: the agent is MIT (licenses/direct-print-agent.txt); see the licenses folder.
Source code: https://github.com/AthanosForge/direct-print-agent
"""


def download(url: str, target: Path) -> None:
    if target.exists():
        return
    print(f"Downloading {url}")
    with urllib.request.urlopen(url, timeout=120) as response, target.open("wb") as out:  # noqa: S310 - fixed https URL
        shutil.copyfileobj(response, out)


def build(out_dir: Path, cache: Path) -> Path:
    sys.path.insert(0, str(HERE))
    from direct_print_agent import __version__

    cache.mkdir(parents=True, exist_ok=True)
    python_zip = cache / Path(PYTHON_URL).name
    download(PYTHON_URL, python_zip)
    print(f"python embeddable sha256 {hashlib.sha256(python_zip.read_bytes()).hexdigest()}")

    stage = out_dir / f"direct-print-agent-{__version__}"
    if stage.exists():
        shutil.rmtree(stage)
    (stage / "python").mkdir(parents=True)
    with zipfile.ZipFile(python_zip) as archive:
        archive.extractall(stage / "python")
    # The embeddable Python ignores PYTHONPATH; its ._pth file decides the import path.
    for pth in (stage / "python").glob("python*._pth"):
        pth.write_text(pth.read_text() + "\n..\n", encoding="ascii")

    shutil.copytree(
        HERE / "direct_print_agent", stage / "direct_print_agent", ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
    )
    shutil.copy2(HERE / "run_agent.py", stage / "run_agent.py")
    (stage / "install.bat").write_text(INSTALL_BAT, encoding="ascii")
    (stage / "run.bat").write_text(RUN_BAT, encoding="ascii")
    (stage / "README.txt").write_text(README, encoding="utf-8")
    licenses = stage / "licenses"
    licenses.mkdir()
    shutil.copy2(HERE / "LICENSE", licenses / "direct-print-agent.txt")
    (licenses / "python.txt").write_text(
        "Python is distributed under the PSF License: https://docs.python.org/3/license.html\n", encoding="utf-8"
    )
    sumatra = HERE / "bin" / "SumatraPDF.exe"
    if sumatra.exists():
        (stage / "bin").mkdir()
        shutil.copy2(sumatra, stage / "bin" / "SumatraPDF.exe")
        (licenses / "sumatrapdf.txt").write_text(
            "SumatraPDF is distributed under the GPLv3; source: https://github.com/sumatrapdfreader/sumatrapdf\n"
            "It runs as a separate program; the agent only starts it to print.\n",
            encoding="utf-8",
        )
    else:
        print("warning: bin/SumatraPDF.exe not found, the bundle will not print PDFs")

    zip_path = out_dir / f"{stage.name}-win64.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(stage.rglob("*")):
            archive.write(path, Path(stage.name) / path.relative_to(stage))
    print(f"Built {zip_path} ({zip_path.stat().st_size // 1024} KB)")
    return zip_path


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=HERE / "dist")
    parser.add_argument("--cache", type=Path, default=HERE / "dist" / "cache")
    args = parser.parse_args()
    build(args.out, args.cache)

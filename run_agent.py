# Copyright 2026 Fernando Magdaleno Delgado
# License MIT (see the LICENSE file).
"""Launcher used by the Windows scheduled task and the systemd unit (works without installing the package)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from direct_print_agent.__main__ import main

if __name__ == "__main__":
    sys.exit(main())

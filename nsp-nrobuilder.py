#!/usr/bin/env python3
"""nsp-nrobuilder — запуск из командной строки (CLI) или графического интерфейса.

Примеры:
  py -3.12 nsp-nrobuilder.py                       # графический интерфейс
  py -3.12 nsp-nrobuilder.py scan "C:\\port.zip"
  py -3.12 nsp-nrobuilder.py build "C:\\port.zip" --embed --lz
  py -3.12 nsp-nrobuilder.py mtp list
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nsp_nrobuilder.cli import main

if __name__ == "__main__":
    raise SystemExit(main())

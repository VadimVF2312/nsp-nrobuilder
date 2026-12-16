from __future__ import annotations

from pathlib import Path

# Корень инструмента (папка, где лежат nsp-nrobuilder.py, bin/, assets/ и т.д.)
ROOT = Path(__file__).resolve().parent.parent

ASSETS_DIR = ROOT / "assets"
EXEFS_DIR = ASSETS_DIR / "exefs"
LOADER_NSO = EXEFS_DIR / "main"
LOADER_NPDM = EXEFS_DIR / "main.npdm"

BIN_DIR = ROOT / "bin"
HACBREWPACK = BIN_DIR / "hacbrewpack.exe"

TOOLS_DIR = ROOT / "tools"
NSTOOL = TOOLS_DIR / "nstool.exe"

LICENSES_DIR = ROOT / "licenses"
DEFAULT_OUT_DIR = ROOT / "out"


def find_lz_exe(explicit: Path | str | None = None) -> Path | None:
    """Ищет исполняемый файл HacBrewPackLZ (консольную версию)."""
    import os

    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return p
        if p.is_dir():
            for name in ("hacbrewpacklz.exe", "hacbrewpacklz"):
                q = p / name
                if q.is_file():
                    return q
        return None

    env = os.environ.get("HACBREWPACKLZ")
    if env:
        p = Path(env).expanduser()
        if p.is_file():
            return p
        for name in ("hacbrewpacklz.exe", "hacbrewpacklz"):
            q = p / name
            if q.is_file():
                return q

    for folder in (ROOT, BIN_DIR, TOOLS_DIR):
        for name in ("hacbrewpacklz.exe", "hacbrewpacklz", "HacBrewPackLZ.exe"):
            p = folder / name
            if p.is_file():
                return p
    return None

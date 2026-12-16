from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from .errors import ToolError
from .paths import ROOT

HEADER_KEY = "header_key"
KEY_AREA_KEY = "key_area_key_application_00"
HEX_RE = re.compile(r"^[0-9a-f]+$")


@dataclass
class Keys:
    path: Path
    header_key: str          # 64 hex chars (32 bytes)
    key_area_key: str        # 32 hex chars (16 bytes)
    all_values: dict[str, str]


def parse_keys(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip().lower()
        value = "".join(value.split()).lower()
        if name:
            values[name] = value
    return values


def _candidate_paths() -> list[Path]:
    paths: list[Path] = []
    env = os.environ.get("SWITCH_PROD_KEYS")
    if env:
        paths.append(Path(env).expanduser())
    paths.extend(
        [
            ROOT / "prod.keys",
            ROOT / "keys" / "prod.keys",
            ROOT / "keys.dat",
            Path.home() / ".switch" / "prod.keys",
        ]
    )
    return paths


def keys_not_found_message() -> str:
    return (
        "Не найден файл ключей prod.keys.\n"
        "Он нужен для шифрования NCA (hacbrewpack) и сжатия через HacBrewPackLZ.\n\n"
        "Как получить:\n"
        "  1. Запустите на Switch Lockpick_RCM (payload через RCM).\n"
        "  2. Выберите «Dump from SysNAND» → «Dump prod.keys».\n"
        "  3. Скопируйте prod.keys в папку инструмента nsp-nrobuilder (рядом с nsp-nrobuilder.py)\n"
        "     или укажите путь к нему в поле «prod.keys» / параметром --keys.\n\n"
        "В комплект nsp-nrobuilder ключи не входят."
    )


def find_keys_file(explicit: Path | str | None = None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser()
        return p if p.is_file() else None
    for p in _candidate_paths():
        if p.is_file():
            return p
    return None


def load_keys(explicit: Path | str | None = None) -> Keys:
    path = find_keys_file(explicit)
    if path is None:
        if explicit:
            raise ToolError(f"Файл ключей не найден: {explicit}\n\n" + keys_not_found_message())
        raise ToolError(keys_not_found_message())

    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ToolError(f"Не удалось прочитать файл ключей {path}: {exc}") from exc

    values = parse_keys(text)
    problems = []
    header = values.get(HEADER_KEY, "")
    key_area = values.get(KEY_AREA_KEY, "")
    if not header:
        problems.append(f"нет строки {HEADER_KEY}")
    elif len(header) != 64 or not HEX_RE.match(header):
        problems.append(f"{HEADER_KEY} должна быть 64 hex-символа (32 байта), сейчас {len(header)}")
    if not key_area:
        problems.append(f"нет строки {KEY_AREA_KEY}")
    elif len(key_area) != 32 or not HEX_RE.match(key_area):
        problems.append(f"{KEY_AREA_KEY} должна быть 32 hex-символа (16 байт), сейчас {len(key_area)}")
    if problems:
        raise ToolError(
            f"Файл ключей {path} не подходит:\n  - " + "\n  - ".join(problems) + "\n\n"
            "Нужен полный prod.keys, полученный через Lockpick_RCM (Dump from SysNAND)."
        )

    return Keys(path=path, header_key=header, key_area_key=key_area, all_values=values)


def write_hacbrewpack_keys(keys: Keys, dest: Path) -> Path:
    """Пишет минимальный keys.dat, который понимает hacbrewpack."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(
        f"{HEADER_KEY} = {keys.header_key}\n{KEY_AREA_KEY} = {keys.key_area_key}\n",
        encoding="ascii",
    )
    return dest

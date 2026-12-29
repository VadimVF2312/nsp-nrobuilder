"""Пути на SD-карте Switch: Title ID, switch/<игра>, Atmosphere LayeredFS.

Используются и сборщиком патчей, и MTP-проводником (RomFS Explorer), чтобы
все части программы понимали одинаковые пути:

* данные порта/форвардера:      sdmc:/switch/<папка_игры>/...
* LayeredFS-оверлей NSP:        sdmc:/atmosphere/contents/<TITLEID>/romfs/...
* payload nsp-nrobuilder:       .../romfs/payload/switch/<папка_игры>/...
"""

from __future__ import annotations

import re

from .errors import ToolError
from .util import validate_rel_path

TID_RE = re.compile(r"^[0-9a-f]{16}$")
TID_MIN = 0x0100000000000000
TID_MAX = 0x0FFFFFFFFFFFFFFF

CONTENTS_ROOT = "atmosphere/contents"
SWITCH_ROOT = "switch"


def normalize_title_id(value: str) -> str:
    s = (value or "").strip().lower()
    if s.startswith("0x"):
        s = s[2:]
    s = s.strip()
    if not s:
        raise ToolError("Title ID пустой")
    if not TID_RE.match(s):
        raise ToolError(
            "Title ID должен состоять ровно из 16 hex-символов (0-9, a-f), например: 0100a1b2c3d40000"
        )
    tid = int(s, 16)
    if tid < TID_MIN or tid > TID_MAX:
        raise ToolError(
            "Title ID вне допустимого диапазона 0100000000000000–0fffffffffffffff "
            f"(получено {s})"
        )
    return s


def normalize_switch_target(value: str) -> str:
    """Normalize target path under sdmc:/switch/.

    Accepts forms like "clx", "switch/clx", "/switch/clx", "sdmc:/switch/clx".
    Returns relative path under switch/ (e.g. "clx" or "clx/subdir").
    """
    raw = (value or "").strip().replace("\\", "/")
    while raw.startswith("/"):
        raw = raw[1:]
    low = raw.lower()
    if low.startswith("sdmc:/"):
        raw = raw[6:]
        low = raw.lower()
    if low.startswith("switch/"):
        raw = raw[7:]
    raw = raw.strip("/")
    if not raw:
        raise ToolError("Укажите папку игры в switch/ (например: clx).")
    parts = [p for p in raw.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ToolError("Некорректный путь папки игры.")
    cleaned = "/".join(validate_rel_path(p) for p in parts)
    return cleaned


def normalize_sd_rel_path(value: str, *, allow_empty: bool = False) -> str:
    """Нормализует путь относительно корня SD-карты (sdmc:/)."""
    raw = (value or "").strip().replace("\\", "/")
    low = raw.lower()
    if low.startswith("sdmc:"):
        raw = raw[5:]
    raw = raw.strip("/")
    parts: list[str] = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ToolError(f"Недопустимый путь на SD: {value!r}")
        if ":" in part or "\x00" in part:
            raise ToolError(f"Недопустимый путь на SD: {value!r}")
        parts.append(part)
    if not parts:
        if allow_empty:
            return ""
        raise ToolError(f"Пустой путь на SD: {value!r}")
    for part in parts:
        if part == ".." or ":" in part or "\x00" in part:
            raise ToolError(f"Недопустимый путь на SD: {value!r}")
    return "/".join(parts)


def split_sd_rel_path(value: str) -> tuple[str, str]:
    """Делит путь относительно SD на (папка, имя)."""
    norm = normalize_sd_rel_path(value)
    if "/" in norm:
        parent, name = norm.rsplit("/", 1)
        return parent, name
    return "", norm


def layeredfs_romfs_rel(title_id: str) -> str:
    """Папка romfs для Atmosphere LayeredFS установленного титула.

    Atmosphere форматирует имя папки как lowercase %016lx.
    """
    tid = normalize_title_id(title_id)
    return f"{CONTENTS_ROOT}/{tid}/romfs"


def layeredfs_payload_rel(title_id: str, target: str) -> str:
    """Папка данных nsp-nrobuilder внутри LayeredFS-оверлея."""
    target_rel = normalize_switch_target(target)
    return f"{layeredfs_romfs_rel(title_id)}/payload/switch/{target_rel}"


def switch_game_rel(target: str) -> str:
    """Папка игры (данные форвардера/порта) на SD."""
    target_rel = normalize_switch_target(target)
    return f"{SWITCH_ROOT}/{target_rel}"


def join_sd_path(base: str, *parts: str) -> str:
    """Склеивает относительные пути SD, убирая лишние '/'."""
    pieces: list[str] = []
    for chunk in (base, *parts):
        if not chunk:
            continue
        for part in str(chunk).replace("\\", "/").split("/"):
            if part and part != ".":
                pieces.append(part)
    return "/".join(pieces)

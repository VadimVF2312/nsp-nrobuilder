from __future__ import annotations

import struct
from dataclasses import dataclass

from .errors import ToolError
from . import nacp as nacp_mod

NRO_MAGIC = b"NRO0"
NRO_MAGIC_OFFSET = 0x10
ASET_MAGIC = b"ASET"
ASET_HEADER_SIZE = 0x38


@dataclass
class NroInfo:
    size: int
    has_aset: bool = False
    aset_version: int | None = None
    nacp: bytes | None = None
    icon: bytes | None = None
    name: str = ""
    publisher: str = ""
    version: str = ""

    @property
    def icon_size(self) -> int:
        return len(self.icon) if self.icon else 0


def parse_nro_reader(reader, file_size: int | None = None, label: str = "NRO") -> NroInfo:
    """Читает метаданные NRO (заголовок, ASET, NACP, иконку) из файлового объекта с seek()."""
    try:
        reader.seek(0)
    except Exception as exc:  # pragma: no cover
        raise ToolError(f"{label}: невозможно прочитать файл ({exc})") from exc

    head = reader.read(0x40)
    if len(head) < 0x40 or head[NRO_MAGIC_OFFSET:NRO_MAGIC_OFFSET + 4] != NRO_MAGIC:
        raise ToolError(f"{label}: это не NRO (нет сигнатуры NRO0 в заголовке)")
    nro_size = struct.unpack_from("<I", head, 0x18)[0]
    if nro_size < 0x40:
        raise ToolError(f"{label}: некорректный размер NRO в заголовке ({nro_size})")
    if file_size is not None and nro_size > file_size:
        raise ToolError(
            f"{label}: размер NRO в заголовке ({nro_size}) больше размера файла ({file_size}) — файл повреждён"
        )

    info = NroInfo(size=nro_size)
    if file_size is not None and file_size < nro_size + ASET_HEADER_SIZE:
        return info

    try:
        reader.seek(nro_size)
        aset = reader.read(ASET_HEADER_SIZE)
    except Exception:
        return info
    if len(aset) < ASET_HEADER_SIZE or aset[0:4] != ASET_MAGIC:
        return info

    info.has_aset = True
    info.aset_version = struct.unpack_from("<I", aset, 4)[0]
    icon_off, icon_size, nacp_off, nacp_size, _romfs_off, _romfs_size = struct.unpack_from("<6Q", aset, 8)

    max_end = file_size if file_size is not None else None
    total_limit = nro_size + ASET_HEADER_SIZE

    def read_section(off: int, size: int, cap: int) -> bytes | None:
        if off == 0 or size == 0 or size > cap:
            return None
        start = nro_size + off
        end = start + size
        if start < total_limit:
            return None
        if max_end is not None and end > max_end:
            return None
        try:
            reader.seek(start)
            data = reader.read(size)
        except Exception:
            return None
        return data if len(data) == size else None

    nacp_data = read_section(nacp_off, nacp_size, 0x10000)
    if nacp_data:
        info.nacp = nacp_data[:0x4000].ljust(0x4000, b"\x00")
        info.name, info.publisher, info.version = nacp_mod.fields(info.nacp)

    icon_data = read_section(icon_off, icon_size, 16 * 1024 * 1024)
    if icon_data:
        info.icon = icon_data

    return info


def parse_nro_path(path, label: str | None = None) -> NroInfo:
    from pathlib import Path

    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError as exc:
        raise ToolError(f"Не удалось открыть {p}: {exc}") from exc
    with open(p, "rb") as f:
        return parse_nro_reader(f, size, label or p.name)

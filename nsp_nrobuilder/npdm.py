from __future__ import annotations

import struct

from .errors import ToolError

MAGIC_META = b"META"
MAGIC_ACI0 = b"ACI0"
MAGIC_ACID = b"ACID"


def _u32(data: bytes | bytearray, off: int) -> int:
    if off < 0 or off + 4 > len(data):
        raise ToolError("NPDM повреждён: выход за границы файла")
    return struct.unpack_from("<I", data, off)[0]


def _find_kernel_flags_entry(data: bytearray, start: int, kac_off_field: int, kac_size_field: int, label: str) -> tuple[int, int]:
    kac_off = _u32(data, start + kac_off_field)
    kac_size = _u32(data, start + kac_size_field)
    base = start + kac_off
    if kac_off == 0 or base + kac_size > len(data) or kac_size % 8 != 0:
        raise ToolError(f"NPDM повреждён: неверные KAC в {label}")
    for i in range(0, kac_size, 8):
        # Первые 4 байта дескриптора: младшие 4 бита = тип (7 = kernel flags)
        w0 = struct.unpack_from("<I", data, base + i)[0]
        if (w0 & 0xF) == 7:
            return base + i, w0
    raise ToolError(f"NPDM повреждён: в {label} не найдены kernel flags")


def patch_npdm(data: bytes, tid_hex: str) -> bytes:
    """Готовит main.npdm загрузчика к полноценному режиму приложения:
      * 39-битное адресное пространство (MMU flags bits 1-3 = 3);
      * доступ ко всем 4 ядрам (highest_cpu_id = 3, lowest_cpu_id = 0) в ACI0 и ACID;
      * диапазон Title ID (ACID title_id_range_min/max) и program_id (ACI0).
    Подпись/ключ ACID и подпись NCA дальше подставляет hacbrewpack.
    """
    buf = bytearray(data)
    if len(buf) < 0x80 or bytes(buf[0:4]) != MAGIC_META:
        raise ToolError("Шаблон main.npdm повреждён (нет заголовка META)")

    tid = int(tid_hex, 16)
    aci0_off = _u32(buf, 0x70)
    acid_off = _u32(buf, 0x78)
    if bytes(buf[aci0_off:aci0_off + 4]) != MAGIC_ACI0:
        raise ToolError("Шаблон main.npdm повреждён (нет ACI0)")
    if bytes(buf[acid_off + 0x200:acid_off + 0x204]) != MAGIC_ACID:
        raise ToolError("Шаблон main.npdm повреждён (нет ACID)")

    # 0xC: mmu_flags. bit0 = 64-bit, bits1-3 = address space type (3 = 39-bit)
    buf[0xC] = (buf[0xC] & ~0x0E) | (3 << 1)

    for label, start, off_field, size_field in (
        ("ACI0", aci0_off, 0x30, 0x34),
        ("ACID", acid_off, 0x230, 0x234),
    ):
        entry_pos, w0 = _find_kernel_flags_entry(buf, start, off_field, size_field, label)
        # w0: [type:4][flags:4][lowest_thread_priority:6][highest_thread_priority:6]
        #     [lowest_cpu_id:8][highest_cpu_id:8]
        new_w0 = (w0 & 0x0000FFFF) | (0 << 16) | (3 << 24)
        struct.pack_into("<I", buf, entry_pos, new_w0)

    # ACI0 program_id (hacbrewpack пропатчит его же по --titleid, дублируем для целостности)
    struct.pack_into("<Q", buf, aci0_off + 0x10, tid)
    # ACID title_id_range_min / max
    struct.pack_into("<Q", buf, acid_off + 0x210, tid)
    struct.pack_into("<Q", buf, acid_off + 0x218, tid)
    return bytes(buf)


def inspect_npdm(data: bytes) -> dict:
    """Возвращает ключевые параметры NPDM (для проверок и тестов)."""
    buf = bytearray(data)
    aci0_off = _u32(buf, 0x70)
    acid_off = _u32(buf, 0x78)
    out: dict = {
        "address_space_type": (buf[0xC] >> 1) & 0x7,
        "is_64_bit": bool(buf[0xC] & 1),
        "program_id": struct.unpack_from("<Q", buf, aci0_off + 0x10)[0],
        "title_id_range_min": struct.unpack_from("<Q", buf, acid_off + 0x210)[0],
        "title_id_range_max": struct.unpack_from("<Q", buf, acid_off + 0x218)[0],
    }
    for label, start, off_field, size_field in (
        ("ACI0", aci0_off, 0x30, 0x34),
        ("ACID", acid_off, 0x230, 0x234),
    ):
        entry_pos, w0 = _find_kernel_flags_entry(buf, start, off_field, size_field, label)
        out[f"{label.lower()}_cpus"] = ((w0 >> 16) & 0xFF, (w0 >> 24) & 0xFF)
        out[f"{label.lower()}_priorities"] = ((w0 >> 10) & 0x3F, (w0 >> 4) & 0x3F)
    return out

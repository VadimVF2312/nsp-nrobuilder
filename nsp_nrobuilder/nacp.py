from __future__ import annotations

import struct

from .errors import ToolError

NACP_SIZE = 0x4000
LANG_COUNT = 16
LANG_SLOT_SIZE = 0x300
NAME_SIZE = 0x200
PUBLISHER_SIZE = 0x100

# Смещения полей NACP (см. libnx nacp.h / switchbrew)
OFF_TITLES = 0x0000
OFF_ISBN = 0x3000
OFF_STARTUP_USER_ACCOUNT = 0x3025
OFF_USER_ACCOUNT_SWITCH_LOCK = 0x3026
OFF_ADD_ON_CONTENT_REGISTRATION_TYPE = 0x3027
OFF_ATTRIBUTE_FLAG = 0x3028
OFF_SUPPORTED_LANGUAGE_FLAG = 0x302C
OFF_PARENTAL_CONTROL_FLAG = 0x3030
OFF_SCREENSHOT = 0x3034
OFF_VIDEO_CAPTURE = 0x3035
OFF_DATA_LOSS_CONFIRMATION = 0x3036
OFF_PLAY_LOG_POLICY = 0x3037
OFF_PRESENCE_GROUP_ID = 0x3038
OFF_RATING_AGE = 0x3040
OFF_DISPLAY_VERSION = 0x3060
OFF_ADD_ON_CONTENT_BASE_ID = 0x3070
OFF_SAVE_DATA_OWNER_ID = 0x3078
OFF_SAVE_SIZES_START = 0x3080
OFF_SAVE_SIZES_END = 0x30A8
OFF_LOCAL_COMMUNICATION_ID = 0x30B0
OFF_LOGO_TYPE = 0x30F0
OFF_LOGO_HANDLING = 0x30F1
OFF_MAX_SAVE_SIZES_START = 0x3148
OFF_MAX_SAVE_SIZES_END = 0x3190

# Значения RatingAge из шаблона hptnacp/NTON (CERO/PEGI/USK/...)
DEFAULT_RATING_AGE = bytes.fromhex(
    "0cffff0aff0c0c0c0c0c0d0d" + "ff" * 20
)

MAX_NAME_BYTES = NAME_SIZE - 1
MAX_PUBLISHER_BYTES = PUBLISHER_SIZE - 1
MAX_VERSION_BYTES = 0x10 - 1


def _text_at(data: bytes, off: int, size: int) -> str:
    raw = data[off:off + size]
    if not raw:
        return ""
    raw = raw.split(b"\x00", 1)[0]
    return raw.decode("utf-8", errors="replace").strip()


def get_name(nacp: bytes, slot: int = 0) -> str:
    base = OFF_TITLES + slot * LANG_SLOT_SIZE
    return _text_at(nacp, base, NAME_SIZE)


def get_publisher(nacp: bytes, slot: int = 0) -> str:
    base = OFF_TITLES + slot * LANG_SLOT_SIZE + NAME_SIZE
    return _text_at(nacp, base, PUBLISHER_SIZE)


def get_version(nacp: bytes) -> str:
    return _text_at(nacp, OFF_DISPLAY_VERSION, 0x10)


def fields(nacp: bytes) -> tuple[str, str, str]:
    return get_name(nacp, 0), get_publisher(nacp, 0), get_version(nacp)


def validate_text(label: str, value: str, max_bytes: int) -> bytes:
    if value is None:
        raise ToolError(f"{label}: пустое значение")
    if "\x00" in value:
        raise ToolError(f"{label}: недопустимый символ NUL")
    if not value.strip():
        raise ToolError(f"{label}: значение не может быть пустым")
    raw = value.encode("utf-8")
    if len(raw) > max_bytes:
        raise ToolError(
            f"{label}: слишком длинное ({len(raw)} байт UTF-8, максимум {max_bytes}). "
            "Сократите название/издателя/версию."
        )
    return raw


def _write_lang_field(buf: bytearray, slot: int, name_raw: bytes | None, pub_raw: bytes | None) -> None:
    base = OFF_TITLES + slot * LANG_SLOT_SIZE
    if name_raw is not None:
        buf[base:base + NAME_SIZE] = name_raw.ljust(NAME_SIZE, b"\x00")
    if pub_raw is not None:
        buf[base + NAME_SIZE:base + LANG_SLOT_SIZE] = pub_raw.ljust(PUBLISHER_SIZE, b"\x00")


def _apply_title_id(buf: bytearray, tid: int) -> None:
    struct.pack_into("<Q", buf, OFF_PRESENCE_GROUP_ID, tid)
    struct.pack_into("<Q", buf, OFF_ADD_ON_CONTENT_BASE_ID, (tid + 0x1000) & 0xFFFFFFFFFFFFFFFF)
    struct.pack_into("<Q", buf, OFF_SAVE_DATA_OWNER_ID, tid)
    for i in range(8):
        struct.pack_into("<Q", buf, OFF_LOCAL_COMMUNICATION_ID + i * 8, tid)


def _apply_homebrew_flags(buf: bytearray) -> None:
    buf[OFF_STARTUP_USER_ACCOUNT] = 0          # None
    buf[OFF_SCREENSHOT] = 0                    # Allow (0 = разрешено)
    buf[OFF_VIDEO_CAPTURE] = 0                 # Disabled: не резервируем ~96 МиБ под автозапись
    buf[OFF_LOGO_HANDLING] = 0                 # Auto (hacbrewpack всё равно выставит 0)
    # Никаких выделений под сохранения/кэш: порты пишут свои файлы на SD
    buf[OFF_SAVE_SIZES_START:OFF_SAVE_SIZES_END] = b"\x00" * (OFF_SAVE_SIZES_END - OFF_SAVE_SIZES_START)
    buf[OFF_MAX_SAVE_SIZES_START:OFF_MAX_SAVE_SIZES_END] = b"\x00" * (
        OFF_MAX_SAVE_SIZES_END - OFF_MAX_SAVE_SIZES_START
    )


def make_default_nacp(title: str, publisher: str, version: str, tid_hex: str) -> bytes:
    """Создаёт NACP с нуля (для NRO без встроенного NACP)."""
    name_raw = validate_text("Название", title, MAX_NAME_BYTES)
    pub_raw = validate_text("Издатель", publisher, MAX_PUBLISHER_BYTES)
    ver_raw = validate_text("Версия", version, MAX_VERSION_BYTES)
    tid = int(tid_hex, 16)

    buf = bytearray(NACP_SIZE)
    for slot in range(LANG_COUNT):
        _write_lang_field(buf, slot, name_raw, pub_raw)

    buf[OFF_STARTUP_USER_ACCOUNT] = 0           # None
    buf[OFF_USER_ACCOUNT_SWITCH_LOCK] = 0       # Disable
    buf[OFF_ADD_ON_CONTENT_REGISTRATION_TYPE] = 0  # AllOnLaunch
    struct.pack_into("<I", buf, OFF_ATTRIBUTE_FLAG, 0)
    struct.pack_into("<I", buf, OFF_SUPPORTED_LANGUAGE_FLAG, 0xFFFF)
    struct.pack_into("<I", buf, OFF_PARENTAL_CONTROL_FLAG, 0)
    buf[OFF_SCREENSHOT] = 0
    buf[OFF_VIDEO_CAPTURE] = 0
    buf[OFF_DATA_LOSS_CONFIRMATION] = 1         # Required
    buf[OFF_PLAY_LOG_POLICY] = 0                # All
    _apply_title_id(buf, tid)
    buf[OFF_RATING_AGE:OFF_RATING_AGE + 0x20] = DEFAULT_RATING_AGE
    buf[OFF_DISPLAY_VERSION:OFF_DISPLAY_VERSION + 0x10] = ver_raw.ljust(0x10, b"\x00")
    buf[OFF_LOGO_TYPE] = 2                      # Nintendo
    buf[OFF_LOGO_HANDLING] = 0                  # Auto
    _apply_homebrew_flags(buf)
    return bytes(buf)


def patch_nacp(
    nacp: bytes,
    *,
    title: str | None = None,
    publisher: str | None = None,
    version: str | None = None,
    tid_hex: str | None = None,
    fallback_title: str | None = None,
    fallback_publisher: str | None = None,
) -> bytes:
    """Правит NACP из NRO: локализацию (если заданы переопределения), версию,
    флаги homebrew-запуска и ID. Если в исходном NACP нет названия/издателя,
    подставляет fallback-значения.
    """
    if len(nacp) < NACP_SIZE:
        nacp = nacp + b"\x00" * (NACP_SIZE - len(nacp))
    elif len(nacp) > NACP_SIZE:
        nacp = nacp[:NACP_SIZE]
    buf = bytearray(nacp)

    name_raw: bytes | None = None
    if title is not None and title.strip():
        name_raw = validate_text("Название", title, MAX_NAME_BYTES)
    elif not get_name(bytes(buf), 0) and fallback_title:
        name_raw = validate_text("Название", fallback_title, MAX_NAME_BYTES)

    pub_raw: bytes | None = None
    if publisher is not None and publisher.strip():
        pub_raw = validate_text("Издатель", publisher, MAX_PUBLISHER_BYTES)
    elif not get_publisher(bytes(buf), 0) and fallback_publisher:
        pub_raw = validate_text("Издатель", fallback_publisher, MAX_PUBLISHER_BYTES)

    if name_raw is not None or pub_raw is not None:
        for slot in range(LANG_COUNT):
            _write_lang_field(buf, slot, name_raw, pub_raw)
        # Раз все слоты заполнены — помечаем все языки поддерживаемыми
        struct.pack_into("<I", buf, OFF_SUPPORTED_LANGUAGE_FLAG, 0xFFFF)

    ver_value = version if (version is not None and version.strip()) else get_version(bytes(buf))
    if not ver_value:
        ver_value = "1.0.0"
    ver_raw = validate_text("Версия", ver_value, MAX_VERSION_BYTES)
    buf[OFF_DISPLAY_VERSION:OFF_DISPLAY_VERSION + 0x10] = ver_raw.ljust(0x10, b"\x00")

    _apply_homebrew_flags(buf)
    if tid_hex:
        _apply_title_id(buf, int(tid_hex, 16))
    return bytes(buf)


def describe(nacp: bytes) -> str:
    name, pub, ver = fields(nacp)
    return f"{name!r}, издатель {pub!r}, версия {ver!r}"

from __future__ import annotations

import hashlib
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import nacp as nacp_mod
from .errors import ToolError
from .icon import make_icon
from .keys import Keys, load_keys, write_hacbrewpack_keys
from .npdm import patch_npdm, inspect_npdm
from .paths import DEFAULT_OUT_DIR, HACBREWPACK, LOADER_NPDM, LOADER_NSO, find_lz_exe
from .port import PortInfo, scan_port
from .util import (
    LogFn,
    ProgressFn,
    human_size,
    noop_log,
    noop_progress,
    run_command,
    safe_filename,
)

TID_RE = re.compile(r"^[0-9a-f]{16}$")
TID_MIN = 0x0100000000000000
TID_MAX = 0x0FFFFFFFFFFFFFFF
EMBED_MAX_WARN = 1024 * 1024 * 1024  # 1 ГиБ — предупреждаем о размере
EMBED_FAT32_WARN = 4 * 1024 * 1024 * 1024  # 4 ГиБ — предел одного файла на FAT32


@dataclass
class BuildOptions:
    input_path: Path
    output_dir: Path = DEFAULT_OUT_DIR
    mode: str = "forwarder"            # "forwarder" | "embed"
    title: str | None = None
    publisher: str | None = None
    version: str | None = None
    title_id: str | None = None
    icon_path: Path | None = None
    keys_path: Path | None = None
    main_nro: str | None = None
    copy_sd: bool | None = None        # None => авто (forwarder: да, embed: нет)
    compress_lz: bool = False
    lz_exe: Path | None = None
    keep_plain: bool = False           # оставить несжатый NSP рядом со сжатым
    keep_temp: bool = False


@dataclass
class BuildResult:
    nsp_path: Path                    # основной NSP для Switch (сжатый, если сжатие удалось)
    lz_nsp_path: Path | None          # сжатый HacBrewPackLZ NSP (он же nsp_path)
    plain_nsp_path: Path | None       # несжатый NSP, если он остался в папке результата
    out_dir: Path
    sd_dir: Path | None
    title: str
    publisher: str
    version: str
    title_id: str
    mode: str
    port: PortInfo
    nsp_size: int
    lz_size: int | None
    logs: list[str]


def normalize_title_id(value: str) -> str:
    s = value.strip().lower()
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
    if tid > 0x01FFFFFFFFFFFFFF:
        # hacbrewpack тоже предупреждает, но собрать не мешает
        pass
    return s


def default_title_id(port: PortInfo) -> str:
    """Детерминированный Title ID из идентичности порта: 01 + 11 hex + 000."""
    seed = f"{port.port_name}|{port.nro_rel}".encode("utf-8")
    h = hashlib.sha256(seed).hexdigest()
    tid = "01" + h[:11] + "000"
    return normalize_title_id(tid)


def _validate_metadata(title: str, publisher: str, version: str) -> None:
    nacp_mod.validate_text("Название", title, nacp_mod.MAX_NAME_BYTES)
    nacp_mod.validate_text("Издатель", publisher, nacp_mod.MAX_PUBLISHER_BYTES)
    nacp_mod.validate_text("Версия", version, nacp_mod.MAX_VERSION_BYTES)


def _make_output_dir_name(title: str, tid: str) -> str:
    return safe_filename(f"{title} [{tid.upper()}]", 120)


def _write_install_note(
    path: Path,
    *,
    title: str,
    tid: str,
    mode: str,
    lz_name: str | None,
    plain_kept: bool = False,
) -> None:
    lines = [
        f"nsp-nrobuilder — {title}",
        f"Title ID: {tid.upper()}",
        "",
        "Установка:",
        "  1. Подключите Switch к ПК (или скопируйте файлы на карту памяти).",
        "  2. Установите .nsp через DBI (MTP: «Run MTP responder» → хранилище «SD Card install»",
        "     или скопируйте .nsp в папку и установите из DBI).",
    ]
    if mode == "forwarder":
        lines += [
            "",
            "Этот NSP — ярлык-форвардер (занимает ~0,3 МБ). Данные порта должны лежать на SD:",
            "  скопируйте папку SD/switch в корень карты памяти (sdmc:/), т.е. получится",
            "  sdmc:/switch/<порт>/...   (или отправьте SD/switch на Switch через кнопку MTP).",
            "Без папки switch на SD игра не запустится.",
        ]
    else:
        lines += [
            "",
            "Этот NSP — встроенный (overlay): данные порта лежат внутри NSP (в RomFS).",
            "При запуске загрузчик подключает их напрямую к sdmc:/switch/<порт>/... как",
            "нижний слой поверх SD-карты — без распаковки и без копирования данных на SD:",
            "  • чтение идёт с SD, а если файла там нет — прямо из NSP (в т.ч. из сжатого LZ4);",
            "  • сейвы, настройки, логи и любые новые/изменённые файлы записываются на SD-карту",
            "    в sdmc:/switch/<порт>/... (карта памяти нужна для сохранений);",
            "  • при первой записи в файл из NSP он копируется на SD, дальше используется версия с SD.",
            "Копировать папку switch на SD вручную не нужно — достаточно установить NSP.",
        ]
        if lz_name:
            lines += [
                "",
                f"Сжатый HacBrewPackLZ NSP (устанавливайте именно его): {lz_name}",
                "Он меньше занимает место на консоли; нужны сигпатчи и прошивка 12.0.0+.",
                "Не устанавливайте официальные обновления поверх сжатой игры — она перестанет запускаться.",
            ]
            if plain_kept:
                lines.append(
                    "Рядом оставлен несжатый NSP (запасной вариант). Ставить нужно только один из них."
                )
            else:
                lines.append("Несжатый исходный NSP после сжатия удалён.")
        else:
            lines.append("")
            lines.append("NSP не сжимался (HacBrewPackLZ не применялся) — установите этот файл.")
    lines += [
        "",
        "Важно: для запуска NSP, собранных hacbrewpack, нужны сигпатчи Atmosphère (sigpatches).",
        "Ключи prod.keys в комплект не входят.",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")


def build_nsp(
    opts: BuildOptions,
    log: LogFn | None = None,
    progress: ProgressFn | None = None,
) -> BuildResult:
    log_fn = log or noop_log
    prog_fn = progress or noop_progress
    logs: list[str] = []

    def say(msg: str) -> None:
        logs.append(msg)
        log_fn(msg)

    mode = opts.mode
    if mode not in ("forwarder", "embed"):
        raise ToolError(f"Неизвестный режим сборки: {mode}")

    # ---- проверяем шаблоны и утилиты ----
    for p, what in ((LOADER_NSO, "загрузчик assets/exefs/main"), (LOADER_NPDM, "шаблон assets/exefs/main.npdm")):
        if not p.is_file():
            raise ToolError(f"Отсутствует {what}: {p}\nПереустановите инструмент или соберите loader/ заново.")
    if not HACBREWPACK.is_file():
        raise ToolError(f"Отсутствует hacbrewpack.exe: {HACBREWPACK}")

    # ---- источник и ключи ----
    say(f"Источник: {opts.input_path}")
    port = scan_port(opts.input_path, main_nro=opts.main_nro)
    say(f"Порт: {port.port_name}; главный NRO: {port.nro_rel} ({human_size(port.nro_size)})")
    say(f"Путь на SD: {port.sd_path}")

    keys: Keys = load_keys(opts.keys_path)
    say(f"Ключи: {keys.path}")

    # ---- метаданные ----
    title_is_override = bool(opts.title and opts.title.strip())
    publisher_is_override = bool(opts.publisher and opts.publisher.strip())
    title = (opts.title or "").strip() if title_is_override else (port.nro.name or port.port_name)
    publisher = (opts.publisher or "").strip() if publisher_is_override else (port.nro.publisher or "Homebrew")
    version = (opts.version or "").strip() if (opts.version and opts.version.strip()) else (port.nro.version or "1.0.0")
    title = title.strip()
    publisher = publisher.strip()
    version = version.strip()
    _validate_metadata(title, publisher, version)

    if opts.title_id and opts.title_id.strip():
        tid_hex = normalize_title_id(opts.title_id)
    else:
        tid_hex = default_title_id(port)
    say(f"Название: {title}")
    say(f"Издатель: {publisher}")
    say(f"Версия: {version}")
    say(f"Title ID: {tid_hex.upper()}")

    # ---- NACP ----
    if port.nro.nacp is not None:
        nacp_bytes = nacp_mod.patch_nacp(
            port.nro.nacp,
            title=title if title_is_override else None,
            publisher=publisher if publisher_is_override else None,
            version=version,
            tid_hex=tid_hex,
            fallback_title=title,
            fallback_publisher=publisher,
        )
    else:
        nacp_bytes = nacp_mod.make_default_nacp(title, publisher, version, tid_hex)
        say("В NRO нет NACP — сгенерирован новый NACP")

    # ---- иконка ----
    icon_path = Path(opts.icon_path).expanduser() if opts.icon_path else None
    icon_bytes = make_icon(icon_path, port.nro.icon, title)

    # ---- NPDM ----
    npdm_bytes = patch_npdm(LOADER_NPDM.read_bytes(), tid_hex)
    info = inspect_npdm(npdm_bytes)
    say(
        "NPDM: "
        f"адресное пространство {info['address_space_type']} (39-bit), "
        f"ядра ACI0 {info['aci0_cpus'][0]}–{info['aci0_cpus'][1]}, "
        f"Range {info['title_id_range_min']:016x}–{info['title_id_range_max']:016x}"
    )

    # ---- рабочая папка ----
    tmp_parent = None
    if opts.keep_temp:
        tmp_parent = Path(tempfile.mkdtemp(prefix="nsp-nrobuilder_"))
    else:
        tmp_parent = Path(tempfile.mkdtemp(prefix="nsp-nrobuilder_"))
    work = tmp_parent / "build"
    exefs_dir = work / "exefs"
    control_dir = work / "control"
    romfs_dir = work / "romfs"
    nsp_tmp_dir = work / "_nsp_out"
    exefs_dir.mkdir(parents=True)
    control_dir.mkdir(parents=True)
    romfs_dir.mkdir(parents=True)
    nsp_tmp_dir.mkdir(parents=True)

    try:
        (exefs_dir / "main").write_bytes(LOADER_NSO.read_bytes())
        (exefs_dir / "main.npdm").write_bytes(npdm_bytes)
        (control_dir / "control.nacp").write_bytes(nacp_bytes)
        (control_dir / "icon_AmericanEnglish.dat").write_bytes(icon_bytes)
        # nextNroPath — без кавычек и без перевода строки; nextArgv — как командная строка
        (romfs_dir / "nextNroPath").write_bytes(port.sd_path.encode("utf-8"))
        argv_path = f'"{port.sd_path}"' if (" " in port.sd_path or "\t" in port.sd_path) else port.sd_path
        (romfs_dir / "nextArgv").write_bytes(argv_path.encode("utf-8"))

        if mode == "embed":
            payload_bytes = port.payload_bytes()
            payload_files = port.payload_files()
            say(
                f"Встраивание данных: {len(payload_files)} файлов, {human_size(payload_bytes)}"
            )
            if payload_bytes > EMBED_MAX_WARN:
                say("  Внимание: встроенный NSP получится очень большим; установка займёт время.")
            if payload_bytes > EMBED_FAT32_WARN:
                say(
                    "  Внимание: встроенные данные больше 4 ГиБ. Устанавливайте NSP по MTP или с "
                    "exFAT-карты; без сжатия файл NCA/NSP больше 4 ГиБ не поместится на FAT32 "
                    "(используйте --lz). Временной папке понадобится 2–3 объёма данных."
                )
            payload_dir = romfs_dir / "payload" / "switch"
            prog_fn(0.0, "Подготовка данных для встраивания…")
            port.extract_payload(payload_dir, progress=lambda f, m: prog_fn(f * 0.45, "Встраивание: " + m))
            say(
                "Данные встроены в RomFS (payload/switch/…): читаются загрузчиком через overlay-ФС "
                "напрямую из NSP, на SD не копируются."
            )
        else:
            prog_fn(0.1, "Подготовка файлов…")

        keys_dat = write_hacbrewpack_keys(keys, tmp_parent / "keys.dat")

        say("Запуск hacbrewpack…")
        prog_fn(0.5, "Сборка NSP (hacbrewpack)…")
        proc = run_command(
            [
                HACBREWPACK,
                "--titleid", tid_hex,
                "--nspdir", nsp_tmp_dir,
                "--nologo",
                "--keygeneration", "1",
                "-k", keys_dat,
            ],
            cwd=work,
        )
        if proc.returncode != 0:
            out_tail = "\n".join((proc.stdout or "").strip().splitlines()[-15:])
            raise ToolError(
                "hacbrewpack завершился с ошибкой (код "
                f"{proc.returncode}).\nПроверьте правильность prod.keys (header_key и "
                f"key_area_key_application_00).\n\nВывод hacbrewpack:\n{out_tail}"
            )
        built = nsp_tmp_dir / f"{tid_hex}.nsp"
        if not built.is_file() or built.stat().st_size == 0:
            raise ToolError(
                "hacbrewpack отработал, но файл NSP не появился. Проверьте ключи prod.keys "
                "и свободное место на диске."
            )
        prog_fn(0.6, "NSP собран")

        # ---- выходная папка ----
        out_dir = Path(opts.output_dir).expanduser().resolve()
        folder_name = _make_output_dir_name(title, tid_hex)
        dest_dir = out_dir / folder_name
        dest_dir.mkdir(parents=True, exist_ok=True)
        # Убираем NSP от предыдущих сборок этой же игры (обычный и/или старый LZ4)
        for old_nsp in dest_dir.glob("*.nsp"):
            if old_nsp.is_file():
                try:
                    old_nsp.unlink()
                except OSError:
                    pass
        nsp_name = f"{folder_name}.nsp"
        nsp_dest = dest_dir / nsp_name
        if nsp_dest.exists():
            nsp_dest.unlink()
        shutil.move(str(built), str(nsp_dest))
        nsp_size = nsp_dest.stat().st_size
        say(f"NSP собран: {nsp_dest} ({human_size(nsp_size)})")

        # ---- папка SD ----
        make_sd = opts.copy_sd if opts.copy_sd is not None else (mode == "forwarder")
        sd_dir: Path | None = None
        if make_sd:
            sd_dir = dest_dir / "SD"
            sd_switch = sd_dir / "switch"
            say(f"Подготовка папки SD: {sd_switch}")
            total_files = len(port.files)
            say(f"  файлов: {total_files}, объём: {human_size(port.total_bytes)}")
            port.copy_switch_tree(
                sd_switch,
                progress=lambda f, m: prog_fn(0.6 + f * 0.3, "Копирование на SD: " + m),
            )
        else:
            prog_fn(0.9, "NSP готов")

        # ---- HacBrewPackLZ ----
        # Если сжатие удалось, сжатый NSP становится основным артефактом для Switch,
        # а несжатый исходник удаляется (если не задан --keep-plain).
        lz_result_path: Path | None = None
        lz_size: int | None = None
        plain_nsp_path: Path | None = nsp_dest
        if opts.compress_lz:
            lz_exe = find_lz_exe(opts.lz_exe)
            if lz_exe is None:
                say(
                    "HacBrewPackLZ не найден — сжатие пропущено, оставлен обычный NSP.\n"
                    "  Скачайте hacbrewpacklz.exe (Windows, консоль) со страницы релизов:\n"
                    "  https://gitlab.com/ismaellozanoperezserrano/hacbrewpacklz/-/releases\n"
                    "  и положите его в папку bin/ инструмента (или укажите --lz-exe)."
                )
            elif mode == "forwarder" and nsp_size < 1024 * 1024:
                say(
                    "Режим форвардера: NSP меньше 1 МБ, HacBrewPackLZ не даст выигрыша в размере — "
                    "сжатие пропущено (используйте режим «Встроить данные в NSP»)."
                )
            else:
                from .lz import compress_with_lz
                say(f"Сжатие HacBrewPackLZ: {lz_exe}")
                prog_fn(0.92, "Сжатие NSP через HacBrewPackLZ…")
                try:
                    lz_result_path, lz_size = compress_with_lz(
                        lz_exe, keys.path, nsp_dest, dest_dir, log=say
                    )
                    if lz_result_path is None:
                        say("HacBrewPackLZ не создал сжатый NSP — оставлен обычный.")
                except ToolError as exc:
                    say(f"Не удалось сжать через HacBrewPackLZ: {exc}")
                    say("Обычный (несжатый) NSP готов — его можно использовать как есть.")
                    lz_result_path, lz_size = None, None
                if lz_result_path is not None:
                    say(
                        f"Сжатый NSP для Switch: {lz_result_path} ({human_size(lz_size or 0)}; "
                        f"до сжатия {human_size(nsp_size)})"
                    )
                    if opts.keep_plain:
                        say(f"Несжатый NSP оставлен рядом (--keep-plain): {nsp_dest}")
                    else:
                        try:
                            nsp_dest.unlink()
                            plain_nsp_path = None
                            say("Несжатый NSP удалён — для установки на Switch используется сжатый.")
                        except OSError as exc:
                            say(f"Не удалось удалить несжатый NSP ({exc}) — он оставлен рядом.")
                else:
                    lz_result_path = None
        else:
            if mode == "embed":
                say(
                    "Подсказка: NSP можно уменьшить, включив сжатие HacBrewPackLZ "
                    "(галочка «Сжать через HacBrewPackLZ» или --lz)."
                )

        primary_nsp = lz_result_path if lz_result_path is not None else nsp_dest
        primary_size = (lz_size or 0) if lz_result_path is not None else nsp_size

        _write_install_note(
            dest_dir / "УСТАНОВКА.txt",
            title=title,
            tid=tid_hex,
            mode=mode,
            lz_name=lz_result_path.name if lz_result_path else None,
            plain_kept=plain_nsp_path is not None and lz_result_path is not None,
        )
        prog_fn(1.0, "Готово")
        return BuildResult(
            nsp_path=primary_nsp,
            lz_nsp_path=lz_result_path,
            plain_nsp_path=plain_nsp_path,
            out_dir=dest_dir,
            sd_dir=sd_dir,
            title=title,
            publisher=publisher,
            version=version,
            title_id=tid_hex,
            mode=mode,
            port=port,
            nsp_size=primary_size,
            lz_size=lz_size,
            logs=logs,
        )
    finally:
        if opts.keep_temp:
            say(f"Временная папка сохранена: {tmp_parent}")
        else:
            shutil.rmtree(tmp_parent, ignore_errors=True)

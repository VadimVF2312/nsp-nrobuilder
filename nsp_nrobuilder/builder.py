from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import nacp as nacp_mod
from .errors import ToolError
from .icon import make_icon
from .keys import Keys, load_keys, write_hacbrewpack_keys
from .npdm import patch_npdm, inspect_npdm
from .paths import DEFAULT_OUT_DIR, HACBREWPACK, LOADER_NPDM, LOADER_NSO, find_lz_exe
from .port import PortInfo, scan_port
from .switch_paths import (
    layeredfs_payload_rel,
    layeredfs_romfs_rel,
    normalize_switch_target,
    normalize_title_id,
)
from .util import (
    LogFn,
    ProgressFn,
    human_size,
    is_junk_name,
    noop_log,
    noop_progress,
    run_command,
    safe_filename,
    validate_rel_path,
)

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


def _normalize_patch_target(value: str) -> str:
    """См. switch_paths.normalize_switch_target (оставлено для patch.py)."""
    return normalize_switch_target(value)


def _collect_patch_files(items: list[tuple[Path, str]]) -> list[tuple[Path, str]]:
    """Expand (local_path, target_rel) items into file list.

    target_rel is relative to the target switch folder.
    If local_path is a directory, its contents are copied preserving structure
    under target_rel.
    """
    out: list[tuple[Path, str]] = []
    for local, rel in items:
        local = Path(local)
        rel = (rel or "").replace("\\", "/").strip().strip("/")
        if local.is_file():
            name = local.name
            target = validate_rel_path(rel) if rel else validate_rel_path(name)
            out.append((local, target))
        elif local.is_dir():
            base_rel = rel.strip("/")
            for cur, dirnames, filenames in os.walk(local):
                dirnames[:] = [d for d in sorted(dirnames) if not is_junk_name(d) and not (Path(cur) / d).is_symlink()]
                for fn in sorted(filenames):
                    if is_junk_name(fn):
                        continue
                    fp = Path(cur) / fn
                    if not fp.is_file() or fp.is_symlink():
                        continue
                    inner = fp.relative_to(local).as_posix()
                    target = f"{base_rel}/{inner}" if base_rel else inner
                    out.append((fp, validate_rel_path(target)))
        else:
            raise ToolError(f"Файл/папка не найден: {local}")
    if not out:
        raise ToolError("Не выбрано ни одного файла для патча.")
    # de-duplicate by target path (last wins)
    seen: dict[str, Path] = {}
    order: list[str] = []
    for local, target in out:
        if target not in seen:
            order.append(target)
        seen[target] = local
    return [(seen[t], t) for t in order]


@dataclass
class PatchPackOptions:
    target_switch_dir: str          # folder under sdmc:/switch/, e.g. "clx"
    files: list[tuple[Path, str]]   # (local source file/dir, relative target path inside target_switch_dir; '' means auto)
    output_dir: Path = DEFAULT_OUT_DIR
    title: str | None = None
    publisher: str | None = None
    version: str | None = None
    title_id: str | None = None
    icon_path: Path | None = None
    keys_path: Path | None = None
    next_nro: str | None = None     # sdmc:/switch/... NRO to launch; default guessed from target
    compress_lz: bool = True
    lz_exe: Path | None = None
    keep_plain: bool = False
    keep_temp: bool = False
    apply_mode: str = "layeredfs"   # "layeredfs" | "install_over" | "overlay" | "sd_copy" | "auto"
    base_nsp: Path | None = None    # исходный NSP только для режима install_over


@dataclass
class PatchPackResult:
    nsp_path: Path | None
    lz_nsp_path: Path | None
    plain_nsp_path: Path | None
    out_dir: Path
    title: str
    title_id: str
    version: str
    target_switch_dir: str
    file_count: int
    total_bytes: int
    nsp_size: int
    lz_size: int | None
    logs: list[str]
    apply_mode: str = "overlay"
    replaced: list[str] = field(default_factory=list)
    base_had_payload: bool | None = None
    sd_root: Path | None = None      # готовое дерево для копирования в корень SD (LayeredFS)


def _default_patch_title_id(target_switch_dir: str, title: str) -> str:
    seed = f"patch|{target_switch_dir}|{title}".encode("utf-8", errors="ignore")
    h = hashlib.sha256(seed).hexdigest()
    # Use 01 prefix with distinct suffix to avoid colliding with normal game IDs.
    tid = "01" + h[:11] + "f00"
    return normalize_title_id(tid)


def _build_layeredfs_patch_pack(
    opts: PatchPackOptions,
    *,
    say,
    logs: list[str],
    prog_fn: ProgressFn,
) -> PatchPackResult:
    """Собирает SD-дерево Atmosphere LayeredFS для уже установленного NSP.

    Исходный .nsp не нужен: файлы кладутся в
    SD/atmosphere/contents/<lowercase-tid>/romfs/payload/switch/<target>/...
    плюс маркер overlayFirst. После копирования SD на карту памяти
    Atmosphere подменяет файлы установленного титула.
    """
    tid_raw = (opts.title_id or "").strip()
    if not tid_raw:
        raise ToolError(
            "Для режима LayeredFS укажите Title ID установленной игры "
            "(16 hex, например 0100a1b2c3d40000)."
        )
    tid_hex = normalize_title_id(tid_raw)
    target = _normalize_patch_target(opts.target_switch_dir)

    files = _collect_patch_files(opts.files)
    total_bytes = sum(fp.stat().st_size for fp, _ in files)
    say("Режим: Atmosphere LayeredFS для уже установленного NSP (исходный .nsp не нужен).")
    say(f"Title ID установленной игры: {tid_hex.upper()}")
    say(f"Папка игры на SD: sdmc:/switch/{target}")
    say(f"Файлов в патче: {len(files)} ({human_size(total_bytes)})")
    for fp, rel in files[:30]:
        say(f"  + {rel} <= {fp.name}")
    if len(files) > 30:
        say(f"  ... и ещё {len(files) - 30} файл(ов)")

    out_root = Path(opts.output_dir).expanduser().resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    title = f"{target} LayeredFS"
    dest_dir = out_root / _make_output_dir_name(title, tid_hex)
    dest_dir.mkdir(parents=True, exist_ok=True)
    old_sd = dest_dir / "SD"
    if old_sd.exists():
        shutil.rmtree(old_sd)

    sd_root = dest_dir / "SD"
    romfs_rel = layeredfs_romfs_rel(tid_hex)
    payload_rel = layeredfs_payload_rel(tid_hex, target)
    romfs_root = sd_root / Path(romfs_rel)
    payload_root = sd_root / Path(payload_rel)
    payload_root.mkdir(parents=True, exist_ok=True)
    (romfs_root / "overlayFirst").write_bytes(b"1")
    say(f"SD-дерево LayeredFS: {sd_root}")
    say(f"Внутри карты: sdmc:/{romfs_rel}/...")
    say("Копирование файлов в SD/atmosphere/contents/... (payload/switch/...)...")
    prog_fn(0.05, "Подготовка файлов LayeredFS...")
    copied: list[str] = []
    for i, (src, rel) in enumerate(files, start=1):
        dst = payload_root / Path(rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(f"romfs/payload/switch/{target}/{rel}")
        if i % 20 == 0 or i == len(files):
            prog_fn(0.05 + 0.85 * (i / max(1, len(files))), f"Файлы LayeredFS: {i}/{len(files)}")
    say("Файлы подготовлены. Добавлен маркер overlayFirst (файлы из LayeredFS важнее старых копий на SD).")

    note = [
        f"nsp-nrobuilder — {title}",
        f"Title ID установленного NSP: {tid_hex.upper()}",
        f"Папка игры на SD: sdmc:/switch/{target}",
        "",
        "Патч для УЖЕ УСТАНОВЛЕННОГО NSP через Atmosphere LayeredFS.",
        "Исходный .nsp на компьютере не нужен, пересобирать и переустанавливать NSP не нужно.",
        "",
        "1. Скопируйте содержимое папки SD на корень карты памяти (sdmc:/):",
        f"     {romfs_rel}/...  ->  sdmc:/{romfs_rel}/...",
        "   Можно через MTP (кнопка «Отправить через DBI (MTP)…» / «RomFS Explorer (MTP)…»)",
        "   или вручную через картридер.",
        f"   Файлы лежат в: sdmc:/{payload_rel}/...",
        "2. Полностью закройте и запустите установленную игру (при необходимости перезагрузите консоль).",
        "",
        "Что происходит:",
        f"  - Atmosphere подменяет файлы установленного титула {tid_hex.upper()} из",
        "    atmosphere/contents/<TitleID>/romfs/... без изменения самого NSP;",
        "  - маркер overlayFirst заставляет загрузчик nsp-nrobuilder читать файлы из LayeredFS",
        "    раньше старых копий на SD (sdmc:/switch/...);",
        "  - новые файлы из LayeredFS тоже доступны игре.",
        "",
        "Ограничения:",
        "  - LayeredFS работает только с установленным NSP, собранным nsp-nrobuilder",
        "    (embed или форвардер с загрузчиком, поддерживающим overlay/overlayFirst).",
        "    Для очень старых сборок обновите установленный NSP или используйте режим install-over.",
        "  - Удалить файл, встроенный в сам NSP, через LayeredFS нельзя: можно удалить только",
        "    переопределение в atmosphere/contents/... (тогда вернётся оригинал из NSP).",
        "    Файлы в sdmc:/switch/... удаляются физически (RomFS Explorer).",
        "  - Нужен установленный Atmosphère (LayeredFS входит в Atmosphère).",
        "",
        "Что заменено/добавлено:",
    ]
    for item in copied:
        note.append(f"  - {item}")
    (dest_dir / "УСТАНОВКА_ПАТЧ.txt").write_text("\n".join(note) + "\n", encoding="utf-8-sig")
    prog_fn(1.0, "Готово")
    say("Готово. Скопируйте папку SD на карту памяти и перезапустите установленную игру.")
    return PatchPackResult(
        nsp_path=None,
        lz_nsp_path=None,
        plain_nsp_path=None,
        out_dir=dest_dir,
        title=title,
        title_id=tid_hex,
        version="",
        target_switch_dir=target,
        file_count=len(files),
        total_bytes=total_bytes,
        nsp_size=0,
        lz_size=None,
        logs=logs,
        apply_mode="layeredfs",
        sd_root=sd_root,
    )


def _build_install_over_patch_pack(
    opts: PatchPackOptions,
    *,
    say,
    logs: list[str],
    prog_fn: ProgressFn,
) -> PatchPackResult:
    """Пересобирает исходный NSP с заменой выбранных файлов (тот же Title ID)."""
    base_nsp = Path(opts.base_nsp).expanduser() if opts.base_nsp else None
    if base_nsp is None:
        raise ToolError(
            "Для режима «Установить поверх установленного NSP» нужен исходный NSP. "
            "Укажите его в поле «Исходный NSP» / параметром --base-nsp."
        )
    if not base_nsp.is_file():
        raise ToolError(f"Исходный NSP не найден: {base_nsp}")

    files = _collect_patch_files(opts.files)
    total_bytes = sum(fp.stat().st_size for fp, _ in files)
    say(f"Исходный NSP: {base_nsp} ({human_size(base_nsp.stat().st_size)})")
    say("Режим: установка поверх уже установленного NSP (полная пересборка, Title ID сохраняется).")
    if opts.keep_plain and opts.compress_lz:
        say("Примечание: в режиме установки поверх NSP оставляется только итоговый NSP (keep_plain не применяется).")
    say(f"Файлов для замены: {len(files)} ({human_size(total_bytes)})")
    for fp, rel in files[:30]:
        say(f"  + {rel} <= {fp.name}")
    if len(files) > 30:
        say(f"  ... и ещё {len(files) - 30} файл(ов)")

    # Импорт локальный: patch.py сам импортирует builder (normalize_title_id и др.).
    from .patch import PatchOptions, patch_nsp

    out_root = Path(opts.output_dir).expanduser().resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    target_req = (opts.target_switch_dir or "").strip() or None
    stage_dir = Path(tempfile.mkdtemp(prefix=".install_over_stage_", dir=str(out_root)))
    try:
        patch_opts = PatchOptions(
            nsp_path=base_nsp,
            output_dir=stage_dir,
            keys_path=opts.keys_path,
            title=opts.title if (opts.title and opts.title.strip()) else None,
            publisher=opts.publisher if (opts.publisher and opts.publisher.strip()) else None,
            version=opts.version if (opts.version and opts.version.strip()) else None,
            # Title ID всегда сохраняется от исходного NSP, чтобы установка легла поверх него.
            title_id=None,
            icon_path=Path(opts.icon_path).expanduser() if opts.icon_path else None,
            compress_lz=opts.compress_lz,
            lz_exe=opts.lz_exe,
            keep_temp=opts.keep_temp,
            install_over=True,
            target_switch_dir=target_req,
            target_files=files,
            next_nro=opts.next_nro if (opts.next_nro and opts.next_nro.strip()) else None,
        )
        res = patch_nsp(patch_opts, log=say, progress=prog_fn)
        target = res.target_switch_dir or _normalize_patch_target(target_req or "")
        if res.target_switch_dir is None:
            raise ToolError("Не удалось определить папку игры на SD для патча.")

        # Переносим готовый NSP в отдельную папку результата (как у обычной сборки).
        dest_dir = out_root / _make_output_dir_name(res.title, res.title_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_nsp = dest_dir / res.nsp_path.name
        base_resolved = base_nsp.expanduser().resolve()
        if dest_nsp.resolve() == base_resolved:
            # Не перезаписываем исходный NSP, если он лежит в папке результата.
            dest_nsp = dest_dir / f"{dest_nsp.stem} [patch]{dest_nsp.suffix}"
            idx = 2
            while dest_nsp.exists() and dest_nsp.resolve() != res.nsp_path.resolve():
                dest_nsp = dest_dir / f"{base_resolved.stem} [patch {idx}]{base_resolved.suffix}"
                idx += 1
        if dest_nsp.exists() and dest_nsp.resolve() != res.nsp_path.resolve():
            dest_nsp.unlink()
        if res.nsp_path.resolve() != dest_nsp.resolve():
            shutil.move(str(res.nsp_path), str(dest_nsp))
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)
    nsp_size = dest_nsp.stat().st_size
    say(f"NSP для установки поверх исходного: {dest_nsp} ({human_size(nsp_size)})")

    note = [
        f"nsp-nrobuilder — {res.title}",
        f"Title ID: {res.title_id.upper()} (сохранён от исходного NSP)",
        f"Версия: {res.version}",
        f"Исходный NSP: {base_nsp.name}",
        f"Папка игры на SD: sdmc:/switch/{target}",
        "",
        "Патч полностью пересобран поверх исходного NSP: установите этот .nsp через DBI",
        "поверх уже установленной игры (Title ID тот же, версия содержимого NSP повышена —",
        "консоль/DBI установит его как обновление и заменит установленный титул).",
        "После установки запускайте игру как обычно — файлы внутри NSP уже заменены.",
        "",
    ]
    if res.base_had_payload:
        note += [
            "Исходный NSP был встроенным (embed): остальные файлы игры сохранены внутри нового NSP,",
            "выбранные файлы заменены в RomFS. Добавлен маркер overlayFirst: файлы из NSP читаются",
            "раньше старых копий на SD, поэтому замена применяется сразу после установки.",
            "Новые файлы на SD (которых нет в NSP) по-прежнему доступны игре.",
        ]
    else:
        note += [
            "Исходный NSP был форвардером (данные игры на SD): выбранные файлы добавлены в NSP,",
            "а при каждом запуске игры загрузчик копирует их в sdmc:/switch/<папка>/ поверх старых",
            "(маркер patchApply). Остальные файлы игры по-прежнему читаются с SD.",
        ]
    note += [
        "",
        "Загрузчик внутри пересобранного NSP обновлён до актуальной версии,",
        "поэтому overlayFirst / patchApply работают даже поверх старых сборок nsp-nrobuilder.",
        "",
        "Что заменено:",
    ]
    for item in res.replaced:
        note.append(f"  - {item}")
    note += [
        "",
        "Важно: для запуска NSP, собранных hacbrewpack, нужны сигпатчи Atmosphère (sigpatches).",
    ]
    if res.is_lz:
        note.append("NSP сжат HacBrewPackLZ (LZ4): нужны прошивка 12.0.0+ и сигпатчи.")
    (dest_dir / "УСТАНОВКА_ПАТЧ.txt").write_text("\n".join(note) + "\n", encoding="utf-8-sig")

    prog_fn(1.0, "Готово")
    say("Готово. Установите пересобранный NSP через DBI поверх уже установленного титула — файлы заменятся.")
    return PatchPackResult(
        nsp_path=dest_nsp,
        lz_nsp_path=dest_nsp if res.is_lz else None,
        plain_nsp_path=None if res.is_lz else dest_nsp,
        out_dir=dest_dir,
        title=res.title,
        title_id=res.title_id,
        version=res.version,
        target_switch_dir=target,
        file_count=len(files),
        total_bytes=total_bytes,
        nsp_size=nsp_size,
        lz_size=nsp_size if res.is_lz else None,
        logs=logs,
        apply_mode="install_over",
        replaced=list(res.replaced),
        base_had_payload=res.base_had_payload,
    )


def build_patch_pack_nsp(
    opts: PatchPackOptions,
    log: LogFn | None = None,
    progress: ProgressFn | None = None,
) -> PatchPackResult:
    """Build a patch for an already installed game.

    Modes:
    - layeredfs: NO base NSP required. Writes an SD tree for Atmosphere
      LayeredFS: SD/atmosphere/contents/<lowercase-tid>/romfs/overlayFirst and
      .../payload/switch/<target>/...; the installed NSP is not rebuilt.
    - install_over: optional fallback that rebuilds the original NSP with
      selected files replaced and keeps the original Title ID. Base NSP required.
    - overlay: separate patch title (overlayFirst) with RomFS payload.
    - sd_copy: separate patch title (patchApply) that copies payload to SD on launch.
    """
    log_fn = log or noop_log
    prog_fn = progress or noop_progress
    logs: list[str] = []

    def say(msg: str) -> None:
        logs.append(msg)
        log_fn(msg)

    raw_mode = (opts.apply_mode or "auto").strip().replace("-", "_").lower()
    if raw_mode == "auto":
        # Без исходного NSP основной режим — LayeredFS (исходный NSP не нужен).
        apply_mode = "install_over" if opts.base_nsp else "layeredfs"
    else:
        aliases = {
            "layered": "layeredfs",
            "layered_fs": "layeredfs",
            "layeredfs": "layeredfs",
            "installed": "layeredfs",
            "install_over": "install_over",
            "installover": "install_over",
            "overlay": "overlay",
            "sd_copy": "sd_copy",
            "sdcopy": "sd_copy",
        }
        apply_mode = aliases.get(raw_mode, raw_mode)
    if apply_mode not in ("layeredfs", "install_over", "overlay", "sd_copy"):
        raise ToolError(f"Неизвестный режим применения патча: {opts.apply_mode!r}")

    if apply_mode == "layeredfs":
        return _build_layeredfs_patch_pack(opts, say=say, logs=logs, prog_fn=prog_fn)

    if apply_mode == "install_over":
        return _build_install_over_patch_pack(opts, say=say, logs=logs, prog_fn=prog_fn)

    for pth, what in ((LOADER_NSO, "загрузчик assets/exefs/main"), (LOADER_NPDM, "шаблон assets/exefs/main.npdm")):
        if not pth.is_file():
            raise ToolError(f"Отсутствует {what}: {pth}\nПереустановите инструмент или соберите loader/ заново.")
    if not HACBREWPACK.is_file():
        raise ToolError(f"Отсутствует hacbrewpack.exe: {HACBREWPACK}")

    target = _normalize_patch_target(opts.target_switch_dir)
    say(f"Папка игры на SD: sdmc:/switch/{target}")

    files = _collect_patch_files(opts.files)
    total_bytes = sum(fp.stat().st_size for fp, _ in files)
    say(f"Файлов в патче: {len(files)} ({human_size(total_bytes)})")
    for fp, rel in files[:30]:
        say(f"  + {rel} <= {fp.name}")
    if len(files) > 30:
        say(f"  ... и ещё {len(files) - 30} файл(ов)")

    keys: Keys = load_keys(opts.keys_path)
    say(f"Ключи: {keys.path}")

    title = (opts.title or "").strip() or f"{Path(target).name} Patch"
    publisher = (opts.publisher or "").strip() or "nsp-nrobuilder"
    version = (opts.version or "").strip() or "1.0.0"
    _validate_metadata(title, publisher, version)

    if opts.title_id and opts.title_id.strip():
        tid_hex = normalize_title_id(opts.title_id)
    else:
        tid_hex = _default_patch_title_id(target, title)
    say(f"Название: {title}")
    say(f"Издатель: {publisher}")
    say(f"Версия: {version}")
    say(f"Title ID: {tid_hex.upper()}")

    next_nro = (opts.next_nro or "").strip()
    if not next_nro:
        # Best default for patching an installed game: relaunch that game's main NRO.
        # Forwarder/embed builds use sdmc:/switch/<target>/<main>.nro; if only a folder is
        # known we fall back to hbmenu.
        next_nro = f"sdmc:/switch/{target}/{Path(target).name}.nro"
    if not next_nro.lower().startswith("sdmc:/"):
        nr = next_nro.replace("\\", "/").lstrip("/")
        if nr.lower().startswith("switch/"):
            next_nro = "sdmc:/" + nr
        else:
            next_nro = "sdmc:/switch/" + nr
    say(f"После применения/в RomFS-патче запустится: {next_nro}")

    nacp_bytes = nacp_mod.make_default_nacp(title, publisher, version, tid_hex)
    icon_path = Path(opts.icon_path).expanduser() if opts.icon_path else None
    icon_bytes = make_icon(icon_path, None, title)
    npdm_bytes = patch_npdm(LOADER_NPDM.read_bytes(), tid_hex)

    tmp_parent = Path(tempfile.mkdtemp(prefix="nsp-nrobuilder_patchpack_"))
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

        if apply_mode == "sd_copy":
            # Copy payload files to SD on launch (overwriting), then continue.
            (romfs_dir / "patchApply").write_bytes(b"1")
            say("Режим применения: копирование на SD с заменой (patchApply). Файлы будут записаны в sdmc:/switch/... при запуске патча.")
        else:
            # RomFS overlay patch: loader will prefer files from this NSP's RomFS payload
            # over SD (overlayFirst). Only changed files need to be included.
            (romfs_dir / "overlayFirst").write_bytes(b"1")
            say("Режим применения: RomFS-оверлей (overlayFirst). Файлы подменяются только при запуске этого патча.")

        (romfs_dir / "nextNroPath").write_bytes(next_nro.encode("utf-8"))
        argv_path = f'"{next_nro}"' if (" " in next_nro or "\t" in next_nro) else next_nro
        (romfs_dir / "nextArgv").write_bytes(argv_path.encode("utf-8"))

        payload_root = romfs_dir / "payload" / "switch" / target
        payload_root.mkdir(parents=True, exist_ok=True)
        say("Копирование файлов патча в RomFS...")
        prog_fn(0.05, "Подготовка файлов патча...")
        for i, (src, rel) in enumerate(files, start=1):
            dst = payload_root / Path(rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            if i % 20 == 0 or i == len(files):
                prog_fn(0.05 + 0.45 * (i / max(1, len(files))), f"Файлы патча: {i}/{len(files)}")
        say("Файлы патча помещены в RomFS (payload/switch/...).")
        if apply_mode == "sd_copy":
            say("При запуске патча эти файлы будут скопированы на SD с заменой, затем запустится целевой NRO.")
        else:
            say("При запуске патча эти файлы будут подменяться из RomFS (overlayFirst), остальные файлы будут читаться с SD.")
            say("Важно: это RomFS-патч (запускать его). Он не заменяет уже установленный NSP-файл на SD.")

        keys_dat = write_hacbrewpack_keys(keys, tmp_parent / "keys.dat")

        say("Запуск hacbrewpack...")
        prog_fn(0.55, "Сборка NSP (hacbrewpack)...")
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
            raise ToolError("hacbrewpack отработал, но файл NSP не появился. Проверьте ключи prod.keys и свободное место на диске.")
        prog_fn(0.7, "NSP собран")

        out_dir = Path(opts.output_dir).expanduser().resolve()
        folder_name = _make_output_dir_name(title, tid_hex)
        dest_dir = out_dir / folder_name
        dest_dir.mkdir(parents=True, exist_ok=True)
        for old_nsp in dest_dir.glob("*.nsp"):
            if old_nsp.is_file():
                try:
                    old_nsp.unlink()
                except OSError:
                    pass
        nsp_dest = dest_dir / f"{folder_name}.nsp"
        if nsp_dest.exists():
            nsp_dest.unlink()
        shutil.move(str(built), str(nsp_dest))
        nsp_size = nsp_dest.stat().st_size
        say(f"NSP собран: {nsp_dest} ({human_size(nsp_size)})")

        lz_result_path: Path | None = None
        lz_size: int | None = None
        plain_nsp_path: Path | None = nsp_dest
        if opts.compress_lz:
            lz_exe = find_lz_exe(opts.lz_exe)
            if lz_exe is None:
                say("HacBrewPackLZ не найден — сжатие пропущено, оставлен обычный NSP.")
            else:
                from .lz import compress_with_lz
                say(f"Сжатие HacBrewPackLZ: {lz_exe}")
                prog_fn(0.9, "Сжатие NSP через HacBrewPackLZ…")
                try:
                    lz_result_path, lz_size = compress_with_lz(lz_exe, keys.path, nsp_dest, dest_dir, log=say)
                except ToolError as exc:
                    say(f"Не удалось сжать через HacBrewPackLZ: {exc}")
                    say("Обычный (несжатый) NSP оставлен.")
                    lz_result_path, lz_size = None, None
                if lz_result_path is not None:
                    if opts.keep_plain:
                        say(f"Несжатый NSP оставлен рядом (--keep-plain): {nsp_dest}")
                    else:
                        try:
                            nsp_dest.unlink()
                            plain_nsp_path = None
                            say("Несжатый NSP удалён — для установки используйте сжатый.")
                        except OSError as exc:
                            say(f"Не удалось удалить несжатый NSP ({exc}) — он оставлен рядом.")
        else:
            prog_fn(0.95, "Сжатие пропущено")

        primary_nsp = lz_result_path if lz_result_path is not None else nsp_dest
        primary_size = (lz_size or 0) if lz_result_path is not None else nsp_size

        if apply_mode == "sd_copy":
            note = [
                f"nsp-nrobuilder — {title}",
                f"Title ID: {tid_hex.upper()}",
                f"Патч для: sdmc:/switch/{target}",
                "",
                "Это патч-NSP (только выбранные файлы). Режим: копирование на SD с заменой (patchApply).",
                "Что делает:",
                f"  - содержит {len(files)} файл(ов) для sdmc:/switch/{target}/...",
                "  - при ЗАПУСКЕ этого патча загрузчик скопирует эти файлы в sdmc:/switch/" + target + "/ поверх существующих (с заменой),",
                "    затем запустит: " + next_nro,
                "",
                "Как применить:",
                "  1. Установите этот .nsp через DBI (MTP: «Run MTP responder» -> «SD Card install»).",
                "  2. Запустите титул «" + title + "» один раз на Switch.",
                "  3. После копирования файлов патч-титул можно удалить из Data Management (это отдельный титул).",
                "     (если NRO не найден, откроется hbmenu — значит нужно указать правильный путь NRO при сборке патча).",
                "",
                "Важно:",
                "  - Для запуска NSP, собранных hacbrewpack, нужны сигпатчи Atmosphère (sigpatches).",
                "  - Этот режим реально перезаписывает файлы на SD-карте в папке игры.",
                "  - Исходный установленный NSP-файл на SD при этом не перезаписывается; меняются файлы в sdmc:/switch/<папка>/.",
            ]
        else:
            note = [
                f"nsp-nrobuilder — {title}",
                f"Title ID: {tid_hex.upper()}",
                f"Патч для: sdmc:/switch/{target}",
                "",
                "Это патч-NSP (RomFS-оверлей, только выбранные файлы). Он НЕ заменяет уже установленный NSP-файл на SD.",
                "Что делает:",
                f"  - содержит {len(files)} файл(ов) для sdmc:/switch/{target}/...",
                "  - при ЗАПУСКЕ этого патча загрузчик берёт эти файлы из RomFS патча (overlayFirst),",
                "    а все остальные файлы игры читает с SD как обычно.",
                "  - установленный оригинальный NSP на SD не перезаписывается.",
                "",
                "Как применить:",
                "  1. Установите этот .nsp через DBI (MTP: «Run MTP responder» -> «SD Card install»).",
                "  2. Запускайте титул «" + title + "» когда нужно играть с этими заменёнными файлами.",
                "  3. Патч запустит: " + next_nro,
                "     (если NRO не найден, откроется hbmenu — значит нужно указать правильный путь NRO при сборке патча).",
                "",
                "Важно:",
                "  - Для запуска NSP, собранных hacbrewpack, нужны сигпатчи Atmosphère (sigpatches).",
                "  - Это отдельный титул (свой Title ID). Его можно удалить из Data Management отдельно от основной игры.",
                "  - Если нужно реально заменить файлы на SD, соберите патч в режиме «Скопировать на SD с заменой».",
            ]
        if lz_result_path is not None:
            note += [
                "",
                f"Сжатый HacBrewPackLZ NSP (устанавливайте именно его): {lz_result_path.name}",
                "Нужны сигпатчи и прошивка 12.0.0+.",
            ]
            if plain_nsp_path is not None:
                note.append("Рядом оставлен несжатый NSP (запасной вариант).")
        (dest_dir / "УСТАНОВКА_ПАТЧ.txt").write_text("\n".join(note) + "\n", encoding="utf-8-sig")

        prog_fn(1.0, "Готово")
        if apply_mode == "sd_copy":
            say("Готово. Установите патч-NSP через DBI и запустите его 1 раз — файлы скопируются на SD с заменой, затем запустится игра.")
        else:
            say("Готово. Установите патч-NSP через DBI. Запускайте этот патч-титул — он подменит выбранные файлы через RomFS (overlayFirst) и запустит игру.")
        return PatchPackResult(
            nsp_path=primary_nsp,
            lz_nsp_path=lz_result_path,
            plain_nsp_path=plain_nsp_path,
            out_dir=dest_dir,
            title=title,
            title_id=tid_hex,
            version=version,
            target_switch_dir=target,
            file_count=len(files),
            total_bytes=total_bytes,
            nsp_size=primary_size,
            lz_size=lz_size,
            logs=logs,
            apply_mode=apply_mode,
        )
    finally:
        if opts.keep_temp:
            say(f"Временная папка сохранена: {tmp_parent}")
        else:
            shutil.rmtree(tmp_parent, ignore_errors=True)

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

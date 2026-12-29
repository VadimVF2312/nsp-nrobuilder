from __future__ import annotations

import re
import shutil
import struct
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import nacp as nacp_mod
from .builder import _normalize_patch_target, normalize_title_id
from .errors import ToolError
from .icon import make_icon, normalize_icon_bytes
from .keys import Keys, load_keys, write_hacbrewpack_keys
from .npdm import inspect_npdm, patch_npdm
from .paths import DEFAULT_OUT_DIR, HACBREWPACK, LOADER_NPDM, LOADER_NSO, find_lz_exe
from .util import (
    LogFn,
    ProgressFn,
    human_size,
    noop_log,
    noop_progress,
    run_command,
    safe_filename,
    validate_rel_path,
)

LZ_NAME_RE = re.compile(r"\[LZ4\]", re.IGNORECASE)


@dataclass
class NspInfo:
    path: Path
    extracted_dir: Path
    title_id: str
    title: str
    publisher: str
    version: str
    is_lz: bool
    has_payload: bool
    next_nro_path: str | None      # sdmc:/switch/... value
    main_nro_internal: str | None  # relative to extracted root, e.g. romfs/payload/switch/x/x.nro
    romfs_files: list[str]         # relative to extracted root


@dataclass
class PatchOptions:
    nsp_path: Path
    output_path: Path | None = None
    output_dir: Path | None = None
    keys_path: Path | None = None
    replace_nro: Path | None = None
    replacements: list[tuple[str, Path]] = field(default_factory=list)
    add_files: list[tuple[str, Path]] = field(default_factory=list)
    remove_files: list[str] = field(default_factory=list)
    title: str | None = None
    publisher: str | None = None
    version: str | None = None
    title_id: str | None = None
    icon_path: Path | None = None
    compress_lz: bool | None = None  # None = auto
    lz_exe: Path | None = None
    keep_temp: bool = False
    # "Установить поверх установленного NSP": заменить файлы в RomFS исходного NSP
    # (romfs/payload/switch/<target>/<rel>) и пересобрать полный NSP с тем же Title ID.
    install_over: bool = False
    target_switch_dir: str | None = None
    target_files: list[tuple[Path, str]] = field(default_factory=list)
    next_nro: str | None = None


@dataclass
class PatchResult:
    nsp_path: Path
    out_dir: Path
    title_id: str
    title: str
    version: str
    is_lz: bool
    replaced: list[str]
    logs: list[str]
    target_switch_dir: str | None = None
    base_had_payload: bool | None = None


def _read_text_file(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None


def _find_extracted_root(tmp_out: Path) -> Path:
    # hacbrewpacklz extract creates a named subdir; be tolerant.
    direct = tmp_out
    if (direct / "control").is_dir() or (direct / "romfs").is_dir() or (direct / "exefs").is_dir():
        return direct
    candidates = [p for p in tmp_out.iterdir() if p.is_dir()]
    for c in candidates:
        if (c / "control").is_dir() or (c / "romfs").is_dir() or (c / "exefs").is_dir():
            return c
    if len(candidates) == 1:
        return candidates[0]
    raise ToolError(
        "Не удалось найти распакованное содержимое NSP (ожидались папки control/exefs/romfs)."
    )


def _extracted_title_version(extracted: Path) -> int:
    """Версия содержимого (content meta) из имени папки распаковки hacbrewpacklz: ... [vN]."""
    m = re.search(r"\[v(\d+)\]$", extracted.name)
    return int(m.group(1)) if m else 0


def _detect_main_nro(extracted: Path) -> tuple[str | None, str | None]:
    next_path_file = extracted / "romfs" / "nextNroPath"
    next_nro_path = _read_text_file(next_path_file)
    if next_nro_path is not None:
        next_nro_path = next_nro_path.strip().strip("\x00")
    if not next_nro_path:
        # fallback: look for payload nro
        payload = extracted / "romfs" / "payload" / "switch"
        if payload.is_dir():
            nros = sorted(payload.rglob("*.nro"))
            if len(nros) == 1:
                rel = nros[0].relative_to(extracted).as_posix()
                return None, rel
        return None, None
    # sdmc:/switch/<rel> -> romfs/payload/switch/<rel>
    prefix = "sdmc:/switch/"
    if next_nro_path.lower().startswith(prefix.lower()):
        rel_switch = next_nro_path[len(prefix):].lstrip("/")
        internal = "romfs/payload/switch/" + rel_switch
        if (extracted / Path(internal)).exists():
            return next_nro_path, internal
        # maybe forwarder (no payload) - still return nextNroPath but no internal payload file
        return next_nro_path, None
    # unknown format, try as direct romfs path
    candidate = "romfs/" + next_nro_path.lstrip("/")
    if (extracted / Path(candidate)).exists():
        return next_nro_path, candidate
    return next_nro_path, None


def _read_nsp_meta(extracted: Path, source_nsp: Path) -> tuple[str, str, str, str]:
    # title_id, title, publisher, version
    title = ""
    publisher = ""
    version = ""
    tid = ""
    control_nacp = extracted / "control" / "control.nacp"
    if control_nacp.is_file():
        data = control_nacp.read_bytes()
        title = nacp_mod.get_name(data, 0) or ""
        publisher = nacp_mod.get_publisher(data, 0) or ""
        version = nacp_mod.get_version(data) or ""
        raw_tid = struct.unpack_from("<Q", data, nacp_mod.OFF_SAVE_DATA_OWNER_ID)[0]
        if raw_tid:
            tid = f"{raw_tid:016x}"
    if not tid:
        # try parse from name
        m = re.search(r"\[([0-9A-Fa-f]{16})\]", source_nsp.stem)
        if m:
            tid = m.group(1).lower()
    if not tid:
        # try npdm
        npdm_path = extracted / "exefs" / "main.npdm"
        if npdm_path.is_file():
            try:
                info = inspect_npdm(npdm_path.read_bytes())
                tid = f"{info['title_id_range_min']:016x}"
            except Exception:
                pass
    if not tid:
        raise ToolError("Не удалось определить Title ID NSP (нет control.nacp / main.npdm).")
    return tid, title or "Unknown", publisher or "Unknown", version or "0.0.0"


def inspect_nsp(nsp_path: Path, keys_path: Path | None = None, *, log: LogFn | None = None) -> NspInfo:
    """Распаковывает NSP во временную папку и возвращает информацию о нём.

    ВНИМАНИЕ: вызывающий отвечает за удаление info.extracted_dir.parent (temp root).
    Для одноразового использования предпочтительнее patch_nsp().
    """
    log = log or noop_log
    nsp_path = Path(nsp_path)
    if not nsp_path.is_file():
        raise ToolError(f"NSP не найден: {nsp_path}")
    keys = load_keys(keys_path)
    tmp = Path(tempfile.mkdtemp(prefix="nsp-nrobuilder_inspect_"))
    out = tmp / "out"
    out.mkdir()
    lz_exe = find_lz_exe()
    if lz_exe is None:
        raise ToolError("Для распаковки NSP нужен hacbrewpacklz.exe (bin/hacbrewpacklz.exe).")
    proc = run_command([lz_exe, "extract", "-k", keys.path, "--outdir", out, nsp_path], cwd=tmp)
    if proc.returncode != 0:
        tail = "\n".join((proc.stdout or "").strip().splitlines()[-12:])
        raise ToolError(f"Не удалось распаковать NSP:\n{tail}")
    extracted = _find_extracted_root(out)
    tid, title, publisher, version = _read_nsp_meta(extracted, nsp_path)
    next_nro_path, main_nro_internal = _detect_main_nro(extracted)
    romfs = extracted / "romfs"
    romfs_files: list[str] = []
    if romfs.is_dir():
        for p in sorted(romfs.rglob("*")):
            if p.is_file():
                romfs_files.append(p.relative_to(extracted).as_posix())
    return NspInfo(
        path=nsp_path,
        extracted_dir=extracted,
        title_id=tid,
        title=title,
        publisher=publisher,
        version=version,
        is_lz=bool(LZ_NAME_RE.search(nsp_path.name)),
        has_payload=(extracted / "romfs" / "payload").is_dir(),
        next_nro_path=next_nro_path,
        main_nro_internal=main_nro_internal,
        romfs_files=romfs_files,
    )


def _normalize_internal_path(raw: str) -> str:
    p = raw.replace("\\", "/").strip().lstrip("/")
    if not p:
        raise ToolError("Пустой путь файла внутри NSP.")
    # disallow traversal
    parts = []
    for part in p.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ToolError(f"Недопустимый путь (..): {raw!r}")
        parts.append(part)
    if not parts:
        raise ToolError(f"Недопустимый путь: {raw!r}")
    p = "/".join(parts)
    # convenience: allow payload/... to mean romfs/payload/...
    roots = ("romfs/", "exefs/", "control/", "logo/", "htmlDocument/")
    if not any(p == r.rstrip("/") or p.startswith(r) for r in roots):
        # common case: user means romfs path
        p = "romfs/" + p
    return p


def _normalize_install_rel(raw: str) -> str:
    p = (raw or "").replace("\\", "/").strip()
    while p.startswith("/"):
        p = p[1:]
    if not p:
        raise ToolError("Пустой относительный путь файла внутри папки игры.")
    return validate_rel_path(p)


def _normalize_next_nro(value: str) -> str:
    raw = (value or "").strip().replace("\\", "/")
    if not raw:
        return ""
    if raw.lower().startswith("sdmc:/"):
        return raw
    raw = raw.lstrip("/")
    if raw.lower().startswith("switch/"):
        return "sdmc:/" + raw
    return "sdmc:/switch/" + raw


def _detect_install_target(
    extracted: Path,
    requested_raw: str | None,
    next_nro_path: str | None,
    main_nro_internal: str | None,
) -> tuple[str, bool]:
    """Определяет папку игры (sdmc:/switch/<target>) и есть ли в NSP её payload."""
    payload_switch = extracted / "romfs" / "payload" / "switch"
    top_dirs: list[str] = []
    if payload_switch.is_dir():
        top_dirs = sorted(p.name for p in payload_switch.iterdir() if p.is_dir())

    derived: str | None = None
    if len(top_dirs) == 1:
        derived = top_dirs[0]
    if derived is None and main_nro_internal:
        prefix = "romfs/payload/switch/"
        if main_nro_internal.startswith(prefix):
            parts = main_nro_internal[len(prefix):].split("/")
            if len(parts) >= 2:
                derived = parts[0]
    if derived is None and next_nro_path:
        raw = next_nro_path.strip().replace("\\", "/")
        if raw.lower().startswith("sdmc:/switch/"):
            parts = [p for p in raw[len("sdmc:/switch/"):].strip("/").split("/") if p]
            if len(parts) >= 2:
                derived = parts[0]

    req = _normalize_patch_target(requested_raw) if (requested_raw and requested_raw.strip()) else None
    if req and derived and req != derived:
        req_dir = payload_switch / req
        if payload_switch.is_dir():
            if not req_dir.exists():
                raise ToolError(
                    f"В исходном NSP данные игры находятся в sdmc:/switch/{derived}/, "
                    f"а указана папка sdmc:/switch/{req}/. Укажите правильную папку или оставьте поле пустым."
                )
        elif not req.startswith(derived + "/"):
            raise ToolError(
                f"По данным исходного NSP папка игры на SD: sdmc:/switch/{derived}/. "
                f"Указана другая папка: {req}."
            )

    target = req or derived
    if not target:
        raise ToolError(
            "Не удалось определить папку игры в sdmc:/switch/ из исходного NSP. "
            "Укажите папку игры вручную (например: clx)."
        )
    target = _normalize_patch_target(target)
    had_payload = (payload_switch / target).is_dir()
    return target, had_payload


def _apply_install_target_files(
    extracted: Path,
    target: str,
    files: list[tuple[Path, str]],
    *,
    log: LogFn,
) -> list[str]:
    done: list[str] = []
    for local_path, rel_raw in files:
        src = Path(local_path)
        if not src.is_file():
            raise ToolError(f"Локальный файл для замены не найден: {src}")
        rel = _normalize_install_rel(rel_raw)
        internal = f"romfs/payload/switch/{target}/{rel}"
        dst = extracted / Path(internal)
        if dst.exists() and dst.is_dir():
            raise ToolError(f"В NSP по пути {internal} находится папка, а не файл.")
        existed = dst.exists()
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        verb = "заменён" if existed else "добавлен"
        log(f"  {verb}: {internal}  <=  {src.name} ({human_size(src.stat().st_size)})")
        done.append(internal)
    return done


def _apply_replacements(extracted: Path, replacements: list[tuple[str, Path]], *, log: LogFn) -> list[str]:
    done: list[str] = []
    for internal_raw, local_path in replacements:
        internal = _normalize_internal_path(internal_raw)
        src = Path(local_path)
        if not src.is_file():
            raise ToolError(f"Локальный файл для замены не найден: {src}")
        dst = extracted / Path(internal)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        log(f"  заменён: {internal}  <=  {src.name} ({human_size(src.stat().st_size)})")
        done.append(internal)
    return done


def _apply_additions(extracted: Path, adds: list[tuple[str, Path]], *, log: LogFn) -> list[str]:
    done: list[str] = []
    for internal_raw, local_path in adds:
        internal = _normalize_internal_path(internal_raw)
        src = Path(local_path)
        if not src.is_file():
            raise ToolError(f"Локальный файл для добавления не найден: {src}")
        dst = extracted / Path(internal)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        log(f"  добавлен: {internal}  <=  {src.name} ({human_size(src.stat().st_size)})")
        done.append(internal)
    return done


def _apply_removals(extracted: Path, removals: list[str], *, log: LogFn) -> list[str]:
    done: list[str] = []
    for internal_raw in removals:
        internal = _normalize_internal_path(internal_raw)
        dst = extracted / Path(internal)
        if not dst.exists():
            raise ToolError(f"Файл для удаления не найден внутри NSP: {internal}")
        if dst.is_dir():
            shutil.rmtree(dst)
        else:
            dst.unlink()
        log(f"  удалён: {internal}")
        done.append(internal)
    return done
def _patch_metadata(
    extracted: Path,
    *,
    title: str | None,
    publisher: str | None,
    version: str | None,
    title_id: str | None,
    icon_path: Path | None,
    log: LogFn,
) -> tuple[str, str, str, str]:
    # returns (tid, title, publisher, version) after patch
    control_dir = extracted / "control"
    control_dir.mkdir(parents=True, exist_ok=True)
    nacp_path = control_dir / "control.nacp"
    old_nacp = nacp_path.read_bytes() if nacp_path.is_file() else None

    tid_cur, title_cur, publisher_cur, version_cur = _read_nsp_meta(extracted, extracted)
    tid_new = normalize_title_id(title_id) if (title_id and title_id.strip()) else tid_cur
    title_new = title.strip() if (title and title.strip()) else title_cur
    publisher_new = publisher.strip() if (publisher and publisher.strip()) else publisher_cur
    version_new = version.strip() if (version and version.strip()) else version_cur

    if old_nacp is not None:
        nacp_bytes = nacp_mod.patch_nacp(
            old_nacp,
            title=title if (title and title.strip()) else None,
            publisher=publisher if (publisher and publisher.strip()) else None,
            version=version_new,
            tid_hex=tid_new,
            fallback_title=title_new,
            fallback_publisher=publisher_new,
        )
    else:
        nacp_bytes = nacp_mod.make_default_nacp(title_new, publisher_new, version_new, tid_new)
    nacp_path.write_bytes(nacp_bytes)

    # icon
    if icon_path is not None:
        icon_bytes = make_icon(Path(icon_path), None, title_new)
    else:
        # preserve existing icon if any
        icon_candidates = sorted(control_dir.glob("icon_*.dat"))
        source_icon = icon_candidates[0].read_bytes() if icon_candidates else None
        icon_bytes = make_icon(None, source_icon, title_new)
    # write canonical name used by our builder; keep others? safer to replace all icon_*.dat
    for old_icon in control_dir.glob("icon_*.dat"):
        try:
            old_icon.unlink()
        except OSError:
            pass
    (control_dir / "icon_AmericanEnglish.dat").write_bytes(icon_bytes)

    # npdm
    exefs_dir = extracted / "exefs"
    npdm_path = exefs_dir / "main.npdm"
    if npdm_path.is_file():
        npdm_bytes = patch_npdm(npdm_path.read_bytes(), tid_new)
        npdm_path.write_bytes(npdm_bytes)
        info = inspect_npdm(npdm_bytes)
        log(f"  NPDM: TitleID={tid_new.upper()}, CPU {info['aci0_cpus'][0]}-{info['aci0_cpus'][1]}")
    else:
        log("  Предупреждение: exefs/main.npdm не найден, Title ID в NPDM не обновлён.")

    log(f"  Метаданные: {title_new} / {publisher_new} / {version_new} / {tid_new.upper()}")
    return tid_new, title_new, publisher_new, version_new


def patch_nsp(opts: PatchOptions, *, log: LogFn | None = None, progress: ProgressFn | None = None) -> PatchResult:
    """Распаковывает NSP, применяет замены/добавления/удаления и собирает новый NSP."""
    log_fn = log or noop_log
    prog_fn = progress or noop_progress
    logs: list[str] = []

    def say(msg: str) -> None:
        logs.append(msg)
        log_fn(msg)

    nsp_path = Path(opts.nsp_path)
    if not nsp_path.is_file():
        raise ToolError(f"NSP не найден: {nsp_path}")

    keys = load_keys(opts.keys_path)
    lz_exe = find_lz_exe(opts.lz_exe)

    # resolve output
    out_dir = Path(opts.output_dir).expanduser().resolve() if opts.output_dir else (Path(opts.output_path).parent.resolve() if opts.output_path else DEFAULT_OUT_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)

    compress = opts.compress_lz
    if compress is None:
        compress = bool(LZ_NAME_RE.search(nsp_path.name))
    if compress and lz_exe is None:
        say("HacBrewPackLZ не найден, будет собран обычный NSP.")
        compress = False

    tmp = Path(tempfile.mkdtemp(prefix="nsp-nrobuilder_patch_"))
    try:
        say(f"Распаковка NSP: {nsp_path.name}")
        prog_fn(0.05, "Распаковка NSP...")
        extract_out = tmp / "extract"
        extract_out.mkdir()
        if lz_exe is None:
            raise ToolError("Для распаковки/пересборки NSP нужен hacbrewpacklz.exe (bin/hacbrewpacklz.exe).")
        proc = run_command([lz_exe, "extract", "-k", keys.path, "--outdir", extract_out, nsp_path], cwd=tmp)
        if proc.returncode != 0:
            tail = "\n".join((proc.stdout or "").strip().splitlines()[-15:])
            raise ToolError(f"Не удалось распаковать NSP:\n{tail}")
        extracted = _find_extracted_root(extract_out)
        say(f"Распаковано в: {extracted.name}")

        tid0, title0, publisher0, version0 = _read_nsp_meta(extracted, nsp_path)
        next_nro_path, main_nro_internal = _detect_main_nro(extracted)
        say(f"Title ID: {tid0.upper()}  |  {title0}  |  v{version0}")
        if next_nro_path:
            say(f"nextNroPath: {next_nro_path}")
        if main_nro_internal:
            say(f"Основной NRO в NSP: {main_nro_internal}")
        elif opts.install_over:
            say("Основной NRO внутри RomFS не найден (похоже на форвардер: данные игры лежат на SD).")
        else:
            say("Основной NRO внутри RomFS не найден (возможно форвардер без payload) — замена --replace-nro недоступна.")

        install_target: str | None = None
        base_had_payload: bool | None = None
        new_title_version: int | None = None
        if opts.install_over:
            if not (extracted / "romfs" / "nextNroPath").is_file():
                raise ToolError(
                    "Исходный NSP не содержит romfs/nextNroPath — он не собран nsp-nrobuilder "
                    "(нужен forwarder/embed NSP этого инструмента). Установка поверх такого NSP невозможна."
                )
            install_target, base_had_payload = _detect_install_target(
                extracted, opts.target_switch_dir, next_nro_path, main_nro_internal
            )
            say(f"Папка игры на SD: sdmc:/switch/{install_target}")
            if not opts.target_files:
                raise ToolError("Для установки патча поверх NSP не выбрано ни одного файла для замены.")
            base_tv = _extracted_title_version(extracted)
            if base_tv >= 0xFFFFFFFF:
                raise ToolError("Версия содержимого исходного NSP уже максимальна — увеличить её нельзя.")
            new_title_version = base_tv + 1
            say(
                f"Версия содержимого (content meta): v{base_tv} -> v{new_title_version} — "
                "консоль увидит пересобранный NSP как обновление и заменит установленный титул."
            )
            if base_had_payload:
                say("Исходный NSP содержит встроенные данные игры (embed) — заменяю файлы внутри NSP.")
            else:
                say("Исходный NSP не содержит встроенных данных (форвардер) — выбранные файлы будут скопированы на SD при запуске.")

        prog_fn(0.25, "Применение изменений...")
        replaced: list[str] = []

        # replace main nro
        if opts.replace_nro is not None:
            src_nro = Path(opts.replace_nro)
            if not src_nro.is_file():
                raise ToolError(f"Новый NRO не найден: {src_nro}")
            if not main_nro_internal:
                raise ToolError(
                    "В этом NSP не найден встроенный основной NRO (payload). "
                    "Это похоже на форвардер без встроенных данных: заменять нечего. "
                    "Можно пересобрать NSP из исходников порта или указать путь через --replace-file."
                )
            dst = extracted / Path(main_nro_internal)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_nro, dst)
            say(f"  заменён основной NRO: {main_nro_internal} <= {src_nro.name} ({human_size(src_nro.stat().st_size)})")
            replaced.append(main_nro_internal)

        # explicit replacements/additions/removals
        if opts.replacements:
            replaced += _apply_replacements(extracted, opts.replacements, log=say)
        if opts.add_files:
            replaced += _apply_additions(extracted, opts.add_files, log=say)
        if opts.remove_files:
            replaced += _apply_removals(extracted, opts.remove_files, log=say)

        # install-over patch: replace files inside the target folder of this NSP
        if opts.install_over and install_target:
            prog_fn(0.28, "Замена файлов в NSP...")
            replaced += _apply_install_target_files(extracted, install_target, opts.target_files, log=say)

            if opts.next_nro and opts.next_nro.strip():
                nn = _normalize_next_nro(opts.next_nro)
                if not nn:
                    raise ToolError("Пустой путь NRO для запуска.")
                (extracted / "romfs" / "nextNroPath").write_bytes(nn.encode("utf-8"))
                argv = f'"{nn}"' if (" " in nn or "\t" in nn) else nn
                (extracted / "romfs" / "nextArgv").write_bytes(argv.encode("utf-8"))
                replaced += ["romfs/nextNroPath", "romfs/nextArgv"]
                next_nro_path = nn
                say(f"  запуск после установки: {nn}")

            if not base_had_payload:
                # Исходный NSP — форвардер (данные на SD). Маркер patchApply заставит
                # загрузчик при запуске скопировать эти файлы в sdmc:/switch/... поверх
                # существующих, чтобы старые копии на SD не перекрыли замену.
                (extracted / "romfs" / "patchApply").write_bytes(b"1")
                replaced.append("romfs/patchApply")
                say("Добавлен маркер patchApply: при запуске файлы будут записаны на SD с заменой.")
            else:
                # Встроенный NSP: чтобы заменённые файлы (в т.ч. основной NRO) не перекрылись
                # старыми копиями на SD, включаем режим RomFS-first для чтения payload.
                (extracted / "romfs" / "overlayFirst").write_bytes(b"1")
                replaced.append("romfs/overlayFirst")
                say("Добавлен маркер overlayFirst: заменённые файлы из RomFS имеют приоритет над старыми копиями на SD.")
                say("Файлы заменены внутри RomFS NSP. После установки NSP поверх старого титула они заменят исходные.")

            # Заменяем загрузчик на актуальный: даже если исходный NSP был собран старой
            # версией инструмента, overlayFirst/patchApply точно сработают после установки.
            for pth, what in (
                (LOADER_NSO, "загрузчик assets/exefs/main"),
                (LOADER_NPDM, "шаблон assets/exefs/main.npdm"),
            ):
                if not pth.is_file():
                    raise ToolError(f"Отсутствует {what}: {pth}")
            exefs_dir = extracted / "exefs"
            exefs_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(LOADER_NSO, exefs_dir / "main")
            shutil.copy2(LOADER_NPDM, exefs_dir / "main.npdm")
            replaced += ["exefs/main", "exefs/main.npdm"]
            say("Загрузчик обновлён до актуальной версии (поддержка overlayFirst / patchApply).")

        # metadata/icon
        meta_changed = any([opts.title, opts.publisher, opts.version, opts.title_id, opts.icon_path])
        if (
            meta_changed
            or opts.install_over
            or opts.replace_nro is not None
            or opts.replacements
            or opts.add_files
            or opts.remove_files
        ):
            # always normalize/preserve metadata; apply overrides if provided
            prog_fn(0.35, "Обновление метаданных...")
            tid_new, title_new, publisher_new, version_new = _patch_metadata(
                extracted,
                title=opts.title,
                publisher=opts.publisher,
                version=opts.version,
                title_id=opts.title_id,
                icon_path=opts.icon_path,
                log=say,
            )
        else:
            tid_new, title_new, publisher_new, version_new = tid0, title0, publisher0, version0
            say("Изменения не указаны — NSP будет пересобран без изменений содержимого.")

        # build
        prog_fn(0.45, "Сборка NSP...")
        build_dir = tmp / "build"
        build_dir.mkdir()
        keys_dat = write_hacbrewpack_keys(keys, tmp / "keys.dat")

        def _pick_nsp(folder: Path) -> Path:
            built = sorted(folder.glob("*.nsp"), key=lambda p: p.stat().st_mtime)
            if not built:
                raise ToolError("Пакер не создал NSP-файл.")
            return built[-1]

        tv_args = (
            ["--titleversion", f"{new_title_version:08X}"] if new_title_version is not None else []
        )
        if compress:
            if lz_exe is None:
                raise ToolError("Для сборки сжатого (LZ4) NSP нужен hacbrewpacklz.exe (bin/).")
            nsp_tmp_out = build_dir / "nspout"
            nsp_tmp_out.mkdir()
            say("Сборка hacbrewpacklz (сжатый LZ4 NSP)...")
            proc = run_command(
                [lz_exe, *tv_args, "--titleid", tid_new, "--nspdir", nsp_tmp_out, "--nologo", "--keygeneration", "1", "-k", keys_dat],
                cwd=extracted,
            )
            if proc.returncode != 0:
                tail = "\n".join((proc.stdout or "").strip().splitlines()[-20:])
                raise ToolError(f"Не удалось собрать NSP (код {proc.returncode}):\n{tail}")
            final_nsp = _pick_nsp(nsp_tmp_out)
            final_is_lz = True
            say(f"Готов сжатый NSP: {final_nsp.name} ({human_size(final_nsp.stat().st_size)})")
        else:
            nsp_tmp_out = build_dir / "plainout"
            nsp_tmp_out.mkdir()
            if new_title_version is not None:
                # hacbrewpack не умеет задавать версию содержимого, а hacbrewpacklz
                # с --nocompress собирает обычный несжатый NSP и умеет --titleversion.
                if lz_exe is None:
                    raise ToolError("Для сборки NSP с версией содержимого нужен hacbrewpacklz.exe (bin/).")
                say("Сборка hacbrewpacklz --nocompress (обычный несжатый NSP)...")
                proc = run_command(
                    [lz_exe, "--nocompress", *tv_args, "--titleid", tid_new, "--nspdir", nsp_tmp_out,
                     "--nologo", "--keygeneration", "1", "-k", keys_dat],
                    cwd=extracted,
                )
                if proc.returncode != 0:
                    tail = "\n".join((proc.stdout or "").strip().splitlines()[-20:])
                    raise ToolError(f"Не удалось собрать NSP (код {proc.returncode}):\n{tail}")
                final_nsp = _pick_nsp(nsp_tmp_out)
                final_is_lz = False
                say(f"Готов обычный NSP: {final_nsp.name} ({human_size(final_nsp.stat().st_size)})")
            elif HACBREWPACK.is_file():
                say("Сборка hacbrewpack (обычный несжатый NSP)...")
                proc = run_command(
                    [HACBREWPACK, "--titleid", tid_new, "--nspdir", nsp_tmp_out, "--nologo", "--keygeneration", "1", "-k", keys_dat],
                    cwd=extracted,
                )
                if proc.returncode != 0:
                    tail = "\n".join((proc.stdout or "").strip().splitlines()[-20:])
                    raise ToolError(f"Не удалось собрать NSP (код {proc.returncode}):\n{tail}")
                final_nsp = _pick_nsp(nsp_tmp_out)
                final_is_lz = False
                say(f"Готов обычный NSP: {final_nsp.name} ({human_size(final_nsp.stat().st_size)})")
            else:
                # fallback: build via hacbrewpacklz then warn
                if lz_exe is None:
                    raise ToolError("Не найден ни hacbrewpack.exe, ни hacbrewpacklz.exe для сборки NSP.")
                say("hacbrewpack.exe не найден, собираю через hacbrewpacklz (получится сжатый LZ4-NSP).")
                proc = run_command(
                    [lz_exe, *tv_args, "--titleid", tid_new, "--nspdir", nsp_tmp_out, "--nologo", "--keygeneration", "1", "-k", keys_dat],
                    cwd=extracted,
                )
                if proc.returncode != 0:
                    tail = "\n".join((proc.stdout or "").strip().splitlines()[-20:])
                    raise ToolError(f"Не удалось собрать NSP (код {proc.returncode}):\n{tail}")
                final_nsp = _pick_nsp(nsp_tmp_out)
                final_is_lz = True
                say(f"Готов NSP: {final_nsp.name} ({human_size(final_nsp.stat().st_size)})")

        prog_fn(0.9, "Сохранение результата...")
        # decide destination
        if opts.output_path:
            dest = Path(opts.output_path).expanduser().resolve()
            dest.parent.mkdir(parents=True, exist_ok=True)
        else:
            safe = safe_filename(f"{title_new} [{tid_new.upper()}]", 120)
            if final_is_lz:
                if LZ_NAME_RE.search(final_nsp.name):
                    name = final_nsp.name
                else:
                    tv = new_title_version if new_title_version is not None else 0
                    name = f"{safe} [v{tv}][LZ4].nsp"
            elif new_title_version is not None:
                # install-over без сжатия: осмысленное имя с версией содержимого
                name = f"{safe} [v{new_title_version}].nsp"
            else:
                # preserve actual name (обычно <titleid>.nsp) для прочих патчей
                name = final_nsp.name if final_nsp.name.lower().endswith(".nsp") else (final_nsp.name + ".nsp")
            dest = out_dir / name
        if dest.exists() and dest.resolve() == nsp_path.resolve():
            # avoid overwriting source in place mid-way; we already built to temp
            pass
        if dest.exists():
            dest.unlink()
        shutil.move(str(final_nsp), str(dest))
        say(f"Готово: {dest} ({human_size(dest.stat().st_size)})")
        prog_fn(1.0, "Готово")

        return PatchResult(
            nsp_path=dest,
            out_dir=dest.parent,
            title_id=tid_new,
            title=title_new,
            version=version_new,
            is_lz=final_is_lz,
            replaced=replaced,
            logs=logs,
            target_switch_dir=install_target,
            base_had_payload=base_had_payload,
        )
    finally:
        if opts.keep_temp:
            say(f"Временная папка сохранена: {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)

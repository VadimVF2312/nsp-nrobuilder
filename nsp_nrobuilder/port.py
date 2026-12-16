from __future__ import annotations

import os
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .errors import ToolError
from .nro import NroInfo, parse_nro_path, parse_nro_reader
from .util import (
    LogFn,
    ProgressFn,
    copy_file,
    copy_stream,
    human_size,
    is_junk_name,
    is_junk_rel,
    noop_log,
    noop_progress,
    safe_component,
    validate_rel_path,
)

# Практический предел встраивания. RomFS/NCA/PFS0 хранят смещения и размеры
# 64-битными (жёсткий предел NCA — около 2 ТиБ по media-смещениям), поэтому
# берём большой запас. Реальные ограничения — свободное место на диске
# (нужно ~2–3 объёма данных) и FAT32: файл NCA/NSP больше 4 ГиБ туда не влезет.
MAX_EMBED_BYTES = 64 * 1024**3


@dataclass
class SwitchFile:
    rel: str            # путь относительно switch/ (POSIX), например "clx/clx-vulkan.nro"
    size: int
    origin: object      # Path для папки/NRO, или строка — имя записи в zip


@dataclass
class PortCandidate:
    rel: str
    size: int


@dataclass
class PortInfo:
    input_path: Path
    kind: str                    # "folder" | "zip" | "nro"
    port_name: str
    nro_rel: str                 # путь NRO относительно switch/
    nro_size: int
    nro: NroInfo
    sd_path: str                 # sdmc:/switch/...
    candidates: list[PortCandidate]
    files: list[SwitchFile]
    dirs: list[str]
    zip_path: Path | None = None
    _by_rel: dict[str, SwitchFile] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self._by_rel = {f.rel: f for f in self.files}

    @property
    def total_bytes(self) -> int:
        return sum(f.size for f in self.files)

    def read_nro_info(self, rel: str) -> NroInfo:
        f = self._by_rel.get(rel)
        if f is None:
            raise ToolError(f"В источнике нет файла NRO: {rel}")
        if self.kind == "zip":
            with zipfile.ZipFile(self.zip_path) as zf:  # type: ignore[arg-type]
                with zf.open(f.origin) as stream:  # type: ignore[arg-type]
                    return parse_nro_reader(stream, f.size, rel)
        return parse_nro_path(Path(f.origin), rel)

    def with_main_nro(self, rel: str) -> "PortInfo":
        """Возвращает копию PortInfo с другим главным NRO."""
        info = self.read_nro_info(rel)
        parts = rel.split("/")
        port_name = parts[0] if len(parts) > 1 else Path(rel).stem
        return PortInfo(
            input_path=self.input_path,
            kind=self.kind,
            port_name=port_name,
            nro_rel=rel,
            nro_size=self._by_rel[rel].size,
            nro=info,
            sd_path="sdmc:/switch/" + rel,
            candidates=self.candidates,
            files=self.files,
            dirs=self.dirs,
            zip_path=self.zip_path,
        )

    # ---- payload (встраиваемые данные) ----

    def _payload_top(self) -> tuple[str | None, str]:
        """Возвращает (каталог порта верхнего уровня или None, префикс)."""
        if "/" in self.nro_rel:
            top = self.nro_rel.split("/", 1)[0]
            return top, top + "/"
        return None, ""

    def payload_files(self) -> list[SwitchFile]:
        top, prefix = self._payload_top()
        if top is None:
            return [f for f in self.files if f.rel == self.nro_rel]
        return [f for f in self.files if f.rel.startswith(prefix)]

    def payload_dirs(self) -> list[str]:
        top, prefix = self._payload_top()
        if top is None:
            return []
        return [d for d in self.dirs if d == top or d.startswith(prefix)]

    def payload_bytes(self) -> int:
        return sum(f.size for f in self.payload_files())

    # ---- копирование ----

    def _copy_targets(
        self,
        targets: list[SwitchFile],
        dest_root: Path,
        *,
        dirs: Iterable[str] = (),
        progress: ProgressFn | None = None,
        use_hardlink: bool = False,
        label_prefix: str = "",
    ) -> None:
        progress = progress or noop_progress
        for d in dirs:
            if not d:
                continue
            dest_root.joinpath(*validate_rel_path(d).split("/")).mkdir(parents=True, exist_ok=True)
        total = sum(f.size for f in targets)
        denom = total if total > 0 else 1
        done = 0
        zf = zipfile.ZipFile(self.zip_path) if self.kind == "zip" else None  # type: ignore[arg-type]
        try:
            for f in targets:
                rel = validate_rel_path(f.rel)
                dst = dest_root.joinpath(*rel.split("/"))
                span = f.size / denom
                label = label_prefix + rel
                if self.kind == "zip":
                    assert zf is not None
                    with zf.open(f.origin) as src:  # type: ignore[arg-type]
                        copy_stream(
                            src, dst, f.size,
                            progress=progress, base=done / denom, span=span, label=label,
                        )
                else:
                    copy_file(
                        Path(f.origin), dst,
                        progress=progress, base=done / denom, span=span, label=label,
                        use_hardlink=use_hardlink,
                    )
                done += f.size
        finally:
            if zf is not None:
                zf.close()
        progress(1.0, label_prefix + "готово")

    def copy_switch_tree(self, dest_switch_dir: Path, progress: ProgressFn | None = None) -> None:
        """Копирует всё содержимое switch/ (для папки SD или отправки по MTP)."""
        dest_switch_dir.mkdir(parents=True, exist_ok=True)
        self._copy_targets(self.files, dest_switch_dir, dirs=self.dirs, progress=progress, use_hardlink=False)

    def extract_payload(self, dest_payload_switch_dir: Path, progress: ProgressFn | None = None) -> None:
        """Кладёт данные порта в RomFS будущего NSP (payload/switch/...)."""
        files = self.payload_files()
        dirs = self.payload_dirs()
        total = sum(f.size for f in files)
        if total > MAX_EMBED_BYTES:
            raise ToolError(
                f"Данные порта слишком велики для встраивания: {human_size(total)} "
                f"(предел встраивания — {human_size(MAX_EMBED_BYTES)}).\n"
                "Используйте режим форвардера: NSP-ярлык + папка switch/ на SD."
            )
        dest_payload_switch_dir.mkdir(parents=True, exist_ok=True)
        # для папки на том же диске используем жёсткие ссылки (быстро и без лишнего места)
        self._copy_targets(files, dest_payload_switch_dir, dirs=dirs, progress=progress, use_hardlink=True)


def _pick_best_nro(candidates: list[PortCandidate], override: str | None = None) -> PortCandidate:
    if not candidates:
        raise ToolError("В источнике не найдено ни одного файла .nro")
    if override:
        ov = override.replace("\\", "/").strip().strip("/")
        for c in candidates:
            if c.rel == ov:
                return c
        low = ov.lower()
        for c in candidates:
            if c.rel.lower() == low:
                return c
        for c in candidates:
            if c.rel.lower().endswith("/" + low) or Path(c.rel).name.lower() == Path(ov).name.lower():
                return c
        avail = "\n".join(f"  - {c.rel} ({human_size(c.size)})" for c in candidates)
        raise ToolError(f"Указанный главный NRO не найден: {override}\nДоступные NRO:\n{avail}")

    def score(c: PortCandidate) -> tuple[int, int, int]:
        parts = c.rel.split("/")
        parent = parts[-2] if len(parts) >= 2 else ""
        stem = Path(parts[-1]).stem
        p, s = parent.lower(), stem.lower()
        exact = 1 if (p and p == s) else 0
        prefix = 1 if (p and (s.startswith(p) or p.startswith(s))) else 0
        return (exact, prefix, c.size)

    return max(candidates, key=score)


def _add_parent_dirs(rel: str, dirs: set[str], include_self: bool = False) -> None:
    parts = rel.split("/")
    start = 0 if include_self else 1
    for i in range(start, len(parts)):
        dirs.add("/".join(parts[:i]))


def _find_nro_files_in_tree(root: Path) -> list[Path]:
    found: list[Path] = []
    for cur, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if not is_junk_name(d) and not (Path(cur) / d).is_symlink()]
        for name in filenames:
            if name.lower().endswith(".nro") and not is_junk_name(name):
                found.append(Path(cur) / name)
    return found


def _nro_total_bytes_in_dir(root: Path) -> int:
    total = 0
    for p in _find_nro_files_in_tree(root):
        try:
            total += p.stat().st_size
        except OSError:
            pass
    return total


def _scan_folder(path: Path) -> PortInfo:
    path = path.resolve()

    # 1. Ищем каталог switch/ (сам вход может быть им, лежать внутри или быть обёрткой)
    switch_candidates: list[tuple[int, int, Path]] = []  # (глубина, -сумма_байт_NRO, путь)

    if path.name.lower() == "switch":
        if _find_nro_files_in_tree(path):
            switch_candidates.append((0, -_nro_total_bytes_in_dir(path), path))
    else:
        def look(d: Path, depth: int) -> None:
            if depth > 3:
                return
            try:
                entries = list(d.iterdir())
            except OSError:
                return
            for e in entries:
                if not e.is_dir() or e.is_symlink() or is_junk_name(e.name):
                    continue
                if e.name.lower() == "switch":
                    if _find_nro_files_in_tree(e):
                        switch_candidates.append((depth, -_nro_total_bytes_in_dir(e), e))
                    continue
                look(e, depth + 1)

        look(path, 0)

    if switch_candidates:
        switch_candidates.sort(key=lambda t: (t[0], t[1], str(t[2])))
        switch_dir = switch_candidates[0][2]
        files: list[SwitchFile] = []
        dirs: set[str] = set()
        for cur, dirnames, filenames in os.walk(switch_dir, followlinks=False):
            cur_p = Path(cur)
            # фильтруем мусор и симлинки-каталоги
            keep = []
            for d in dirnames:
                if is_junk_name(d) or (cur_p / d).is_symlink():
                    continue
                keep.append(d)
            dirnames[:] = keep
            for d in dirnames:
                rel_d = (cur_p / d).relative_to(switch_dir).as_posix()
                dirs.add(rel_d)
            for name in filenames:
                if is_junk_name(name):
                    continue
                fp = cur_p / name
                try:
                    size = fp.stat().st_size
                except OSError:
                    continue
                rel = fp.relative_to(switch_dir).as_posix()
                rel = validate_rel_path(rel)
                files.append(SwitchFile(rel=rel, size=size, origin=fp))
                _add_parent_dirs(rel, dirs)
        return _finish_port(path, "folder", files, dirs)

    # 2. Каталога switch нет — считаем, что выбрана папка порта (с .nro внутри)
    nro_paths = _find_nro_files_in_tree(path)
    if not nro_paths:
        raise ToolError(
            f"В папке не найден ни каталог «switch» с NRO, ни файлы .nro:\n  {path}\n\n"
            "Ожидается распакованный порт со структурой switch/<порт>/<файл>.nro "
            "или папка порта с .nro внутри."
        )

    def choose_port_root() -> Path:
        # выбираем NRO-кандидата по тем же правилам, затем берём его родительский каталог
        by_parent: dict[Path, list[Path]] = {}
        for p in nro_paths:
            by_parent.setdefault(p.parent, []).append(p)
        best: tuple[tuple[int, int, int], Path, Path] | None = None
        for parent, lst in by_parent.items():
            for p in lst:
                rel = p.relative_to(parent).as_posix()
                cand = PortCandidate(rel=rel, size=p.stat().st_size)
                sc = _score_candidate(cand)
                key = sc
                if best is None or key > best[0]:
                    best = (key, parent, p)
        assert best is not None
        return best[1]

    port_root = choose_port_root()
    port_dir = safe_component(port_root.name if port_root.name else path.name)
    files = []
    dirs = set()
    for cur, dirnames, filenames in os.walk(port_root, followlinks=False):
        cur_p = Path(cur)
        keep = []
        for d in dirnames:
            if is_junk_name(d) or (cur_p / d).is_symlink():
                continue
            keep.append(d)
        dirnames[:] = keep
        for d in dirnames:
            rel_d = f"{port_dir}/" + (cur_p / d).relative_to(port_root).as_posix()
            dirs.add(rel_d)
        for name in filenames:
            if is_junk_name(name):
                continue
            fp = cur_p / name
            try:
                size = fp.stat().st_size
            except OSError:
                continue
            rel = f"{port_dir}/" + fp.relative_to(port_root).as_posix()
            rel = validate_rel_path(rel)
            files.append(SwitchFile(rel=rel, size=size, origin=fp))
            _add_parent_dirs(rel, dirs)
    return _finish_port(path, "folder", files, dirs)


def _score_candidate(c: PortCandidate) -> tuple[int, int, int]:
    parts = c.rel.split("/")
    parent = parts[-2] if len(parts) >= 2 else ""
    stem = Path(parts[-1]).stem
    p, s = parent.lower(), stem.lower()
    exact = 1 if (p and p == s) else 0
    prefix = 1 if (p and (s.startswith(p) or p.startswith(s))) else 0
    return (exact, prefix, c.size)


def _strip_prefix_ci(name: str, prefix: str) -> str | None:
    if name[:len(prefix)].lower() == prefix.lower():
        return name[len(prefix):]
    return None


def _scan_zip(path: Path) -> PortInfo:
    path = path.resolve()
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ToolError(f"Не удалось открыть ZIP-архив {path.name}: {exc}") from exc

    with zf:
        infos = zf.infolist()
        if not infos:
            raise ToolError(f"ZIP-архив пуст: {path.name}")

        normalized: list[tuple[zipfile.ZipInfo, str]] = []
        for info in infos:
            name = info.filename.replace("\\", "/")
            if not name:
                continue
            normalized.append((info, name))

        # Ищем префиксы, заканчивающиеся на каталог switch/
        prefix_stats: dict[str, dict] = {}
        for info, name in normalized:
            segs = [s for s in name.split("/") if s != ""]
            if not segs:
                continue
            is_dir = info.is_dir() or name.endswith("/")
            dir_segs = segs if is_dir else segs[:-1]
            for idx, seg in enumerate(dir_segs):
                if seg.lower() == "switch":
                    prefix = "/".join(segs[:idx + 1]) + "/"
                    st = prefix_stats.setdefault(prefix, {"nro_count": 0, "nro_bytes": 0})
                    if not is_dir and name.lower().endswith(".nro"):
                        st["nro_count"] += 1
                        st["nro_bytes"] += info.file_size
                    break

        candidates_prefixes = [p for p, st in prefix_stats.items() if st["nro_count"] > 0]
        if candidates_prefixes:
            candidates_prefixes.sort(key=lambda p: (p.count("/"), -prefix_stats[p]["nro_bytes"], len(p)))
            prefix = candidates_prefixes[0]
            files: list[SwitchFile] = []
            dirs: set[str] = set()
            for info, name in normalized:
                rem = _strip_prefix_ci(name, prefix)
                if rem is None:
                    continue
                is_dir = info.is_dir() or name.endswith("/")
                rem = rem.rstrip("/")
                if not rem:
                    continue
                if is_junk_rel(rem):
                    continue
                try:
                    rel = validate_rel_path(rem)
                except ToolError:
                    continue
                if is_dir:
                    dirs.add(rel)
                else:
                    files.append(SwitchFile(rel=rel, size=info.file_size, origin=info.filename))
                    _add_parent_dirs(rel, dirs)
            if not files:
                raise ToolError(f"В архиве {path.name} каталог switch не содержит файлов")
            return _finish_port(path, "zip", files, dirs, zip_path=path)

        # Нет каталога switch/ — пробуем архив с папкой порта (NRO внутри)
        nro_infos: list[tuple[zipfile.ZipInfo, str]] = []
        for info, name in normalized:
            if not info.is_dir() and name.lower().endswith(".nro") and not is_junk_rel(name):
                nro_infos.append((info, name))
        if not nro_infos:
            raise ToolError(
                f"В ZIP-архиве {path.name} не найден каталог switch/ с файлами .nro.\n"
                "Ожидается структура вида switch/<порт>/<файл>.nro (возможна папка-обёртка верхнего уровня)."
            )
        best = None
        for info, name in nro_infos:
            cand = PortCandidate(rel=name, size=info.file_size)
            sc = _score_candidate(cand)
            if best is None or sc > best[0]:
                best = (sc, info, name)
        assert best is not None
        _, main_info, main_name = best
        parent = main_name.rsplit("/", 1)[0] if "/" in main_name else ""
        zone_prefix = (parent + "/") if parent else ""
        raw_port_dir = parent.rsplit("/", 1)[-1] if parent else Path(main_name).stem
        port_dir = safe_component(raw_port_dir)
        files = []
        dirs = set()
        for info, name in normalized:
            rem = _strip_prefix_ci(name, zone_prefix) if zone_prefix else name
            if rem is None or not rem:
                continue
            rem = rem.rstrip("/")
            if not rem or is_junk_rel(rem):
                continue
            is_dir = info.is_dir() or name.endswith("/")
            try:
                rel = validate_rel_path(f"{port_dir}/{rem}")
            except ToolError:
                continue
            if is_dir:
                dirs.add(rel)
            else:
                files.append(SwitchFile(rel=rel, size=info.file_size, origin=info.filename))
                _add_parent_dirs(rel, dirs)
        if not files:
            raise ToolError(f"Не удалось разобрать содержимое архива {path.name}")
        return _finish_port(path, "zip", files, dirs, zip_path=path)


def _finish_port(
    input_path: Path,
    kind: str,
    files: list[SwitchFile],
    dirs: Iterable[str],
    *,
    zip_path: Path | None = None,
    main_override: str | None = None,
) -> PortInfo:
    nro_cands = [PortCandidate(f.rel, f.size) for f in files if f.rel.lower().endswith(".nro")]
    main = _pick_best_nro(nro_cands, main_override)
    dirs_set = set(dirs)
    dirs_list = sorted(dirs_set)
    parts = main.rel.split("/")
    port_name = parts[0] if len(parts) > 1 else Path(main.rel).stem
    info = PortInfo(
        input_path=input_path,
        kind=kind,
        port_name=port_name,
        nro_rel=main.rel,
        nro_size=main.size,
        nro=NroInfo(size=main.size),  # заполним ниже
        sd_path="sdmc:/switch/" + main.rel,
        candidates=sorted(nro_cands, key=lambda c: c.rel.lower()),
        files=sorted(files, key=lambda f: f.rel.lower()),
        dirs=dirs_list,
        zip_path=zip_path,
    )
    info.nro = info.read_nro_info(main.rel)
    return info


def _scan_single_nro(path: Path) -> PortInfo:
    path = path.resolve()
    info = parse_nro_path(path, path.name)
    size = path.stat().st_size
    port_dir = safe_component(path.stem)
    rel = validate_rel_path(f"{port_dir}/{path.name}")
    files = [SwitchFile(rel=rel, size=size, origin=path)]
    dirs = [port_dir]
    return PortInfo(
        input_path=path,
        kind="nro",
        port_name=port_dir,
        nro_rel=rel,
        nro_size=size,
        nro=info,
        sd_path="sdmc:/switch/" + rel,
        candidates=[PortCandidate(rel, size)],
        files=files,
        dirs=dirs,
        zip_path=None,
    )


def scan_port(input_path: Path | str, main_nro: str | None = None) -> PortInfo:
    """Определяет структуру порта во входных данных (папка, ZIP или .nro)."""
    p = Path(input_path).expanduser()
    if not p.exists():
        raise ToolError(f"Источник не найден: {p}")
    p = p.resolve()
    if p.is_file():
        suffix = p.suffix.lower()
        if suffix == ".nro":
            if main_nro:
                raise ToolError("--main-nro нельзя использовать для одиночного .nro")
            return _scan_single_nro(p)
        if suffix == ".zip":
            port = _scan_zip(p)
        else:
            raise ToolError(
                f"Неподдерживаемый файл: {p.name}\n"
                "Укажите папку порта, ZIP-архив или файл .nro."
            )
    else:
        port = _scan_folder(p)

    if main_nro:
        main = _pick_best_nro(port.candidates, main_nro)
        if main.rel != port.nro_rel:
            port = port.with_main_nro(main.rel)
    return port

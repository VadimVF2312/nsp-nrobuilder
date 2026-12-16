from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Iterable, Optional

from .errors import ToolError

LogFn = Callable[[str], None]
ProgressFn = Callable[[float, str], None]

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def noop_log(_msg: str) -> None:
    pass


def noop_progress(_fraction: float, _msg: str) -> None:
    pass


def human_size(n: float) -> str:
    n = float(n)
    units = ["Б", "КБ", "МБ", "ГБ", "ТБ"]
    i = 0
    while n >= 1024 and i < len(units) - 1:
        n /= 1024.0
        i += 1
    if i == 0:
        return f"{int(n)} {units[i]}"
    return f"{n:.1f} {units[i]}".replace(".", ",")


def safe_filename(name: str, max_len: int = 120) -> str:
    """Делает имя файла/папки допустимым для Windows."""
    s = str(name)
    repl = {
        "<": "_",
        ">": "_",
        ":": " -",
        '"': "_",
        "/": "_",
        "\\": "_",
        "|": "_",
        "?": "_",
        "*": "_",
    }
    for a, b in repl.items():
        s = s.replace(a, b)
    s = "".join(ch if (ord(ch) >= 32 and ch != "\x7f") else "_" for ch in s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    if len(s) > max_len:
        s = s[:max_len].rstrip(" .")
    return s or "port"


def safe_component(name: str) -> str:
    """Безопасное имя одного компонента пути на SD (без пробелов и спецсимволов)."""
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", str(name)).strip("._-")
    return s or "port"


def validate_rel_path(rel: str) -> str:
    """Проверяет относительный путь внутри SD/switch и возвращает его в POSIX-виде."""
    p = rel.replace("\\", "/")
    parts = []
    for part in p.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ToolError(f"Небезопасный путь в архиве: {rel!r}")
        if ":" in part or "\x00" in part:
            raise ToolError(f"Недопустимый путь в архиве: {rel!r}")
        parts.append(part)
    if not parts:
        raise ToolError(f"Пустой путь в архиве: {rel!r}")
    return "/".join(parts)


def is_junk_name(name: str) -> bool:
    low = name.lower()
    return (
        low in ("__macosx", ".ds_store", "thumbs.db", "desktop.ini")
        or low.startswith("._")
        or low in (".nspbuilder", ".nsp-nrobuilder")
    )


def is_junk_rel(rel: str) -> bool:
    return any(is_junk_name(part) for part in rel.replace("\\", "/").split("/") if part)


def decode_console_bytes(data: bytes) -> str:
    if not data:
        return ""
    for enc in ("utf-8", "cp866", "mbcs"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def run_command(
    args: Iterable[str | os.PathLike],
    cwd: Path | str | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess:
    cmd = [str(a) for a in args]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
    except FileNotFoundError as exc:
        raise ToolError(f"Не найден исполняемый файл: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ToolError(f"Превышено время ожидания команды: {cmd[0]}") from exc
    text = decode_console_bytes(proc.stdout or b"")
    return subprocess.CompletedProcess(cmd, proc.returncode, text, "")


def copy_stream(
    src,
    dst_path: Path,
    total_size: int,
    *,
    chunk_size: int = 1024 * 1024,
    progress: ProgressFn | None = None,
    base: float = 0.0,
    span: float = 1.0,
    label: str = "",
) -> None:
    """Копирует файловый объект src в dst_path, сообщая прогресс."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    done = 0
    last_frac = -1.0
    with open(dst_path, "wb") as out:
        while True:
            chunk = src.read(chunk_size)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if progress and total_size > 0:
                frac = base + span * min(1.0, done / total_size)
                if frac - last_frac >= 0.001 or done >= total_size:
                    last_frac = frac
                    progress(frac, label)
    if progress:
        progress(base + span, label)


def copy_file(
    src: Path,
    dst_path: Path,
    *,
    progress: ProgressFn | None = None,
    base: float = 0.0,
    span: float = 1.0,
    label: str = "",
    use_hardlink: bool = False,
) -> None:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    size = src.stat().st_size
    if use_hardlink:
        try:
            if dst_path.exists():
                dst_path.unlink()
            os.link(src, dst_path)
            if progress:
                progress(base + span, label)
            return
        except OSError:
            pass
    with open(src, "rb") as f:
        copy_stream(f, dst_path, size, progress=progress, base=base, span=span, label=label)


def open_path_in_explorer(path: Path | str) -> None:
    if os.name == "nt":
        try:
            os.startfile(str(path))  # type: ignore[attr-defined]
            return
        except OSError:
            pass
    try:
        subprocess.Popen(["explorer", str(path)] if os.name == "nt" else ["xdg-open", str(path)])
    except OSError:
        pass


def shorten_middle(text: str, max_len: int = 60) -> str:
    if len(text) <= max_len:
        return text
    keep = max_len - 1
    left = keep // 2
    return text[:left] + "…" + text[-(keep - left):]


def warn(msg: str) -> None:
    print(msg, file=sys.stderr)

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from .errors import ToolError
from .util import LogFn, noop_log, run_command


def compress_with_lz(
    lz_exe: Path,
    keys_path: Path,
    nsp_path: Path,
    dest_dir: Path,
    *,
    log: LogFn | None = None,
) -> tuple[Path | None, int | None]:
    """Сжимает NSP через HacBrewPackLZ (LZ4-слой NCA).

    Возвращает (путь_к_сжатому_NSP_в_dest_dir или None, размер).
    Исходный NSP не изменяется.
    """
    log = log or noop_log
    tmp_out = Path(tempfile.mkdtemp(prefix="nsp-nrobuilder_lz_"))
    try:
        proc = run_command(
            [
                lz_exe,
                "compress",
                "-k", keys_path,
                nsp_path,
                "--nspdir", tmp_out,
            ],
            cwd=tmp_out,
        )
        out_text = (proc.stdout or "").strip()
        created = sorted(
            (p for p in tmp_out.glob("*.nsp") if p.is_file() and p.stat().st_size > 0),
            key=lambda p: p.stat().st_mtime,
        )
        if proc.returncode != 0 or not created:
            tail = "\n".join(out_text.splitlines()[-12:])
            raise ToolError(
                "HacBrewPackLZ не смог сжать NSP"
                + (f" (код {proc.returncode})" if proc.returncode else "")
                + (f":\n{tail}" if tail else ".")
            )

        produced = created[-1]
        # Сообщаем итоговые строки лога HacBrewPackLZ
        for line in out_text.splitlines()[-8:]:
            line = line.strip()
            if line:
                log("  [LZ] " + line)

        dest_path = dest_dir / produced.name
        if dest_path.exists():
            dest_path.unlink()
        shutil.move(str(produced), str(dest_path))
        return dest_path, dest_path.stat().st_size
    finally:
        shutil.rmtree(tmp_out, ignore_errors=True)

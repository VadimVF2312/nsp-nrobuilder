from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import urllib.request
import urllib.error
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import __version__
from .errors import ToolError
from .paths import ROOT
from .util import LogFn, noop_log

GITHUB_REPO = "VadimVF2312/nsp-nrobuilder"
RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
USER_AGENT = f"nsp-nrobuilder/{__version__}"

# Files/dirs that must never be overwritten or deleted by an update.
PRESERVE_TOP = {
    ".git",
    "out",
    "keys",
    "prod.keys",
    "keys.dat",
    "__pycache__",
    ".vscode",
    ".idea",
}
PRESERVE_SUFFIXES = {".pyc", ".pyo"}


@dataclass
class ReleaseAsset:
    name: str
    url: str
    size: int
    digest: str | None = None


@dataclass
class ReleaseInfo:
    tag: str
    name: str
    body: str
    published_at: str
    html_url: str
    assets: list[ReleaseAsset]
    zipball_url: str | None = None

    @property
    def version(self) -> str:
        t = self.tag.strip()
        if t.lower().startswith("v"):
            t = t[1:]
        return t


@dataclass
class UpdatePlan:
    local_version: str
    latest: ReleaseInfo
    update_available: bool
    asset: ReleaseAsset | None


@dataclass
class ApplyResult:
    updated_files: list[str]
    added_files: list[str]
    skipped_files: list[str]
    backup_dir: Path | None
    target_root: Path


def _version_tuple(v: str) -> tuple[int, ...]:
    parts = []
    for piece in v.strip().lstrip("vV").replace("-", ".").split("."):
        num = ""
        for ch in piece:
            if ch.isdigit():
                num += ch
            else:
                break
        if num:
            parts.append(int(num))
        else:
            # non-numeric tail: ignore
            if parts:
                break
    return tuple(parts) or (0,)


def is_newer(latest: str, local: str) -> bool:
    return _version_tuple(latest) > _version_tuple(local)


def _http_get_json(url: str, timeout: float = 15.0) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github+json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        raise ToolError(f"Ошибка запроса обновления ({exc.code}): {body or exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise ToolError(f"Не удалось подключиться к GitHub для проверки обновлений: {exc.reason}") from exc
    except Exception as exc:
        raise ToolError(f"Ошибка проверки обновлений: {exc}") from exc
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except Exception as exc:
        raise ToolError(f"GitHub вернул некорректный ответ: {exc}") from exc


def fetch_latest_release(repo: str = GITHUB_REPO, timeout: float = 15.0) -> ReleaseInfo:
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    data = _http_get_json(url, timeout=timeout)
    assets: list[ReleaseAsset] = []
    for a in data.get("assets") or []:
        assets.append(
            ReleaseAsset(
                name=str(a.get("name") or ""),
                url=str(a.get("browser_download_url") or ""),
                size=int(a.get("size") or 0),
                digest=str(a.get("digest") or "") or None,
            )
        )
    return ReleaseInfo(
        tag=str(data.get("tag_name") or ""),
        name=str(data.get("name") or ""),
        body=str(data.get("body") or ""),
        published_at=str(data.get("published_at") or ""),
        html_url=str(data.get("html_url") or ""),
        assets=assets,
        zipball_url=str(data.get("zipball_url") or "") or None,
    )


def _pick_zip_asset(release: ReleaseInfo, current_version: str = "") -> ReleaseAsset | None:
    zips = [a for a in release.assets if a.name.lower().endswith(".zip") and a.url]
    if not zips:
        return None

    def name(a: ReleaseAsset) -> str:
        return a.name.lower()

    def is_delta(a: ReleaseAsset) -> bool:
        n = name(a)
        return "delta" in n or "patch" in n

    cur = (current_version or "").strip().lstrip("vV").lower()
    # Prefer a delta/patch package when it matches the installed version.
    if cur:
        for a in zips:
            if is_delta(a) and cur in name(a):
                return a

    # Prefer the main full package (not a delta/patch), not source zipball.
    for a in zips:
        n = name(a)
        if "nsp-nrobuilder" in n and "source" not in n and not is_delta(a):
            return a
    for a in zips:
        n = name(a)
        if not is_delta(a):
            return a
    # Fallback: any delta/patch, then anything.
    for a in zips:
        if is_delta(a):
            return a
    return zips[0]


def check_for_updates(repo: str = GITHUB_REPO, timeout: float = 15.0) -> UpdatePlan:
    latest = fetch_latest_release(repo=repo, timeout=timeout)
    local = __version__
    asset = _pick_zip_asset(latest, local)
    return UpdatePlan(
        local_version=local,
        latest=latest,
        update_available=is_newer(latest.version, local),
        asset=asset,
    )
def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _download(url: str, dest: Path, *, log: LogFn = noop_log, timeout: float = 60.0) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            last_pct = -1
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if total > 0:
                    pct = int(done * 100 / total)
                    if pct != last_pct and pct % 10 == 0:
                        last_pct = pct
                        log(f"  загрузка: {pct}% ({done // 1024 // 1024} / {total // 1024 // 1024} МБ)")
            if total <= 0:
                log(f"  загрузка: {done // 1024} КБ")
    except urllib.error.HTTPError as exc:
        raise ToolError(f"Не удалось скачать обновление ({exc.code}): {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise ToolError(f"Не удалось скачать обновление: {exc.reason}") from exc


def _verify_asset_digest(asset: ReleaseAsset, path: Path) -> None:
    digest = (asset.digest or "").strip()
    if not digest:
        return
    if ":" in digest:
        algo, value = digest.split(":", 1)
    else:
        algo, value = "sha256", digest
    if algo.lower() != "sha256":
        return
    actual = _sha256_file(path)
    if actual.lower() != value.lower():
        raise ToolError(
            f"Контрольная сумма обновления не совпадает (SHA256).\n"
            f"Ожидалось: {value.lower()}\nПолучено:  {actual.lower()}"
        )


def _detect_payload_root(extracted: Path) -> Path:
    # Release zips contain a single top-level folder like nsp-nrobuilder-1.0.1/
    entries = [p for p in extracted.iterdir() if p.name not in ("__MACOSX",)]
    dirs = [p for p in entries if p.is_dir()]
    files = [p for p in entries if p.is_file()]
    if len(dirs) == 1 and not files:
        root = dirs[0]
        # sanity check
        if (root / "nsp_nrobuilder").is_dir() or (root / "nsp-nrobuilder.py").is_file():
            return root
    # source zipball style: repo-owner-sha/
    if len(dirs) == 1 and not files:
        return dirs[0]
    return extracted


def _is_preserved(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    if not parts:
        return True
    top = parts[0]
    if top in PRESERVE_TOP:
        return True
    name = parts[-1]
    if name in PRESERVE_TOP:
        return True
    if any(name.endswith(suf) for suf in PRESERVE_SUFFIXES):
        return True
    return False


def _collect_files(root: Path) -> list[Path]:
    out: list[Path] = []
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if _is_preserved(rel):
            continue
        # skip obvious junk
        if "/__pycache__/" in f"/{rel}/" or rel.endswith(".pyc"):
            continue
        out.append(p)
    return out


def apply_release_zip(
    zip_path: Path,
    *,
    target_root: Path | None = None,
    make_backup: bool = True,
    log: LogFn = noop_log,
) -> ApplyResult:
    target_root = Path(target_root or ROOT).resolve()
    zip_path = Path(zip_path)
    if not zip_path.is_file():
        raise ToolError(f"Файл обновления не найден: {zip_path}")

    tmp = Path(tempfile.mkdtemp(prefix="nsp-nrobuilder_update_"))
    try:
        extract_dir = tmp / "extract"
        extract_dir.mkdir()
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(extract_dir)
        payload = _detect_payload_root(extract_dir)
        if not (payload / "nsp_nrobuilder").is_dir():
            raise ToolError("В архиве обновления не найден пакет nsp_nrobuilder/.")

        files = _collect_files(payload)
        if not files:
            raise ToolError("В архиве обновления нет файлов для установки.")

        backup_dir: Path | None = None
        if make_backup:
            backup_dir = target_root / "out" / "_update_backup" / __version__
            backup_dir.mkdir(parents=True, exist_ok=True)

        updated: list[str] = []
        added: list[str] = []
        skipped: list[str] = []

        for src in files:
            rel = src.relative_to(payload).as_posix()
            if _is_preserved(rel):
                skipped.append(rel)
                continue
            dst = target_root / Path(rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                # identical? skip
                try:
                    if dst.stat().st_size == src.stat().st_size and _sha256_file(dst) == _sha256_file(src):
                        skipped.append(rel)
                        continue
                except OSError:
                    pass
                if backup_dir is not None:
                    bdst = backup_dir / Path(rel)
                    bdst.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        shutil.copy2(dst, bdst)
                    except OSError:
                        pass
                shutil.copy2(src, dst)
                updated.append(rel)
                log(f"  обновлён: {rel}")
            else:
                shutil.copy2(src, dst)
                added.append(rel)
                log(f"  добавлен: {rel}")

        # cleanup __pycache__ under nsp_nrobuilder to avoid stale bytecode
        pycache = target_root / "nsp_nrobuilder" / "__pycache__"
        if pycache.is_dir():
            for p in pycache.glob("*.pyc"):
                try:
                    p.unlink()
                except OSError:
                    pass

        return ApplyResult(
            updated_files=updated,
            added_files=added,
            skipped_files=skipped,
            backup_dir=backup_dir,
            target_root=target_root,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def download_and_apply_latest(
    *,
    repo: str = GITHUB_REPO,
    target_root: Path | None = None,
    log: LogFn = noop_log,
    timeout: float = 60.0,
) -> tuple[UpdatePlan, ApplyResult | None]:
    plan = check_for_updates(repo=repo, timeout=min(timeout, 20.0))
    if not plan.update_available:
        log(f"Обновлений нет. Установлена актуальная версия: {plan.local_version}")
        return plan, None
    if plan.asset is None or not plan.asset.url:
        raise ToolError(
            f"Найдена новая версия {plan.latest.version}, но в релизе нет zip-ассета для скачивания.\n"
            f"Откройте страницу релиза вручную: {plan.latest.html_url}"
        )
    log(f"Найдена новая версия: {plan.latest.version} (сейчас {plan.local_version})")
    log(f"Скачивание: {plan.asset.name}")
    tmp = Path(tempfile.mkdtemp(prefix="nsp-nrobuilder_dl_"))
    try:
        archive = tmp / plan.asset.name
        _download(plan.asset.url, archive, log=log, timeout=timeout)
        _verify_asset_digest(plan.asset, archive)
        log("Установка обновления...")
        result = apply_release_zip(archive, target_root=target_root, make_backup=True, log=log)
        return plan, result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

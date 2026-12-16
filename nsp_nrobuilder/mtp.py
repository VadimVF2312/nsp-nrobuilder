"""Передача файлов на Switch через MTP-режим DBI (Windows, pywin32).

Как это работает
----------------
DBI на Switch в режиме «Run MTP responder» показывается в Проводнике Windows
как портативное устройство (MTP). Здесь используется тот же механизм, что и в
Проводнике:

* обнаружение устройства и списки файлов — через `Shell.Application`
  (`NameSpace(0x11)` = «Этот компьютер»);
* копирование — через `IFileOperation.CopyItem` (без диалогов и окон);
* папки создаются через `Folder.NewFolder()` с ожиданием появления;
* копирование всегда пофайловое: копирование папки целиком через MTP
  молча удаляет старые файлы в одноимённой папке назначения.

Хранилища DBI имеют отображаемые имена вида «1: SD Card», «5: SD Card install»,
поэтому они сопоставляются по шаблонам (сначала более специфичные).

Внимание: все COM-объекты живут в потоке, где создана сессия. В GUI сессия
создаётся внутри фонового рабочего потока (см. `MtpSession`).
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

from .errors import ToolError
from .util import LogFn, noop_log

THIS_PC_NAMESPACE = 0x11
COPY_FLAGS = 4 | 16 | 1024  # FOF_SILENT | FOF_NOCONFIRMATION | FOF_NOERRORUI

SIZE_VERIFIABLE_STORAGES = frozenset({"SD_CARD", "NAND_USER", "NAND_SYSTEM", "SAVES", "ALBUM"})
INSTALL_STORAGES = frozenset({"SD_INSTALL", "NAND_INSTALL"})

# Порядок важен: «SD Card install» должен проверяться раньше «SD Card».
STORAGE_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("SD_INSTALL", ("sd card install", "sd install")),
    ("SD_CARD", ("sd card",)),
    ("NAND_INSTALL", ("nand install",)),
    ("NAND_USER", ("nand user",)),
    ("NAND_SYSTEM", ("nand system",)),
    ("SAVES", ("saves",)),
    ("ALBUM", ("album",)),
    ("INSTALLED_GAMES", ("installed games",)),
)

STORAGE_LABELS = {
    "SD_INSTALL": "SD Card install — установка NSP на SD",
    "NAND_INSTALL": "NAND install — установка NSP во внутреннюю память",
    "SD_CARD": "SD Card — файлы на карте памяти",
    "NAND_USER": "NAND User",
    "NAND_SYSTEM": "NAND System",
    "SAVES": "Saves",
    "ALBUM": "Album",
    "INSTALLED_GAMES": "Installed games",
}

VERIFY_TIMEOUT = 60.0
VERIFY_POLL = 0.25
VERIFY_STABLE_READS = 3
INSTALL_VERIFY_TIMEOUT = 2.0
INSTALL_VERIFY_POLL = 0.25
NEWFOLDER_TIMEOUT = 6.0

ProgressCopyFn = Callable[[int, int, str], None]  # (готово файлов, всего файлов, текущее имя)


# --------------------------------------------------------------------------
# Импорт pywin32 с понятной ошибкой
# --------------------------------------------------------------------------

def _com_modules():
    try:
        import pythoncom  # type: ignore
        import win32com.client  # type: ignore
        import win32com.shell.shell as shell_api  # type: ignore
    except ImportError as exc:  # pragma: no cover - зависит от окружения
        raise ToolError(
            "Для передачи через DBI (MTP) нужен пакет pywin32, но он не установлен.\n"
            "Установите его командой:\n"
            "  py -3.12 -m pip install pywin32\n"
            "Либо скопируйте файлы на карту памяти вручную."
        ) from exc
    return pythoncom, win32com.client, shell_api


# --------------------------------------------------------------------------
# Описание устройств и хранилищ
# --------------------------------------------------------------------------

@dataclass
class MtpStorage:
    kind: str            # SD_INSTALL, SD_CARD, NAND_INSTALL, ...
    display_name: str    # как показывает DBI, например «5: SD Card install»
    free_bytes: int | None = None
    total_bytes: int | None = None

    @property
    def label(self) -> str:
        return STORAGE_LABELS.get(self.kind, self.display_name)


@dataclass
class MtpDevice:
    name: str
    device_id: str
    storages: list[MtpStorage]

    @property
    def is_switch_like(self) -> bool:
        low = self.name.lower()
        return "switch" in low or "nintendo" in low

    def storage(self, kind: str) -> MtpStorage | None:
        for s in self.storages:
            if s.kind == kind:
                return s
        return None


def storage_kind(display_name: str) -> str:
    low = (display_name or "").strip().lower()
    for kind, patterns in STORAGE_PATTERNS:
        for pat in patterns:
            if pat in low:
                return kind
    return "OTHER"


def storage_title(kind: str, display_name: str = "") -> str:
    return STORAGE_LABELS.get(kind, display_name or kind)


def _extended_property_int(item, key: str) -> int | None:
    try:
        val = item.ExtendedProperty(key)
    except Exception:
        return None
    if val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _item_size(item) -> int | None:
    size = _extended_property_int(item, "System.Size")
    if size is not None:
        return size
    try:
        size = int(item.Size)
        return size
    except Exception:
        return None


def _strip_ext_hint(item_name: str, full_name: str) -> bool:
    """Проводник может скрывать расширение у известных типов файлов.

    Сравниваем имя элемента с полным именем файла и с именем без расширения.
    """
    a = (item_name or "").lower()
    b = full_name.lower()
    if a == b:
        return True
    dot = b.rfind(".")
    if dot > 0 and a == b[:dot]:
        return True
    return False


def _find_child(folder, name: str):
    lower = name.lower()
    for child in folder.Items():
        cn = child.Name or ""
        if cn.lower() == lower or _strip_ext_hint(cn, name):
            return child
    return None


def _norm_rel_dir(rel_dir: str | None) -> str:
    if not rel_dir:
        return ""
    parts = [p for p in str(rel_dir).replace("\\", "/").split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ToolError(f"Недопустимый путь назначения: {rel_dir!r}")
    return "/".join(parts)


# --------------------------------------------------------------------------
# Сессия
# --------------------------------------------------------------------------

class MtpSession:
    """Сессия работы с MTP. Создавайте и используйте в одном потоке."""

    def __init__(self, log: LogFn | None = None) -> None:
        self._log = log or noop_log
        self._pythoncom = None
        self._shell_api = None
        self._shell = None
        self._com_ok = False
        self._dir_cache: dict[tuple[str, str, str], object] = {}

    def __enter__(self) -> "MtpSession":
        pythoncom, win32com_client, shell_api = _com_modules()
        self._pythoncom = pythoncom
        self._shell_api = shell_api
        try:
            pythoncom.CoInitialize()
            self._com_ok = True
        except Exception:
            # Поток уже инициализирован в другом режиме — работаем как есть.
            self._com_ok = False
        self._shell = win32com_client.Dispatch("Shell.Application")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._dir_cache.clear()
        self._shell = None
        if self._com_ok and self._pythoncom is not None:
            try:
                self._pythoncom.CoUninitialize()
            except Exception:
                pass
        self._com_ok = False

    # ---- устройства и хранилища ----

    def _device_items(self) -> list:
        this_pc = self._shell.NameSpace(THIS_PC_NAMESPACE)
        if this_pc is None:
            return []
        items = []
        for it in this_pc.Items():
            try:
                if not it.IsFolder or it.IsFileSystem:
                    continue
                items.append(it)
            except Exception:
                continue
        return items

    def find_device_item(self, name: str | None = None, device_id: str | None = None):
        items = self._device_items()
        if device_id:
            for it in items:
                try:
                    if it.Path == device_id:
                        return it
                except Exception:
                    pass
        if name:
            for it in items:
                try:
                    if it.Name == name:
                        return it
                except Exception:
                    pass
        low_target = (name or "").lower()
        switch_like = []
        for it in items:
            try:
                n = (it.Name or "").lower()
            except Exception:
                continue
            if "switch" in n or "nintendo" in n or (low_target and low_target in n):
                switch_like.append(it)
        if len(switch_like) == 1:
            return switch_like[0]
        if name and len(switch_like) > 1:
            for it in switch_like:
                try:
                    if it.Name.lower() == low_target:
                        return it
                except Exception:
                    pass
        return None

    def require_device_item(self, name: str | None = None, device_id: str | None = None):
        it = self.find_device_item(name=name, device_id=device_id)
        if it is None:
            raise ToolError(
                "Switch в режиме MTP не найден.\n\n"
                "На Switch запустите DBI → «Run MTP responder» (MTP-режим), "
                "подключите консоль USB-кабелем к ПК и попробуйте снова.\n"
                "Если устройство уже подключено, проверьте, что DBI показывает "
                "«MTP responder» и что Windows видит Switch в Проводнике."
            )
        return it

    def list_devices(self) -> list[MtpDevice]:
        result: list[MtpDevice] = []
        for it in self._device_items():
            try:
                dev_name = it.Name
                dev_id = it.Path
                folder = it.GetFolder
            except Exception:
                continue
            if folder is None:
                continue
            storages: list[MtpStorage] = []
            try:
                children = list(folder.Items())
            except Exception:
                children = []
            for ch in children:
                try:
                    kind = storage_kind(ch.Name)
                    free = _extended_property_int(ch, "System.FreeSpace")
                    total = _extended_property_int(ch, "System.Capacity")
                    storages.append(MtpStorage(kind=kind, display_name=ch.Name, free_bytes=free, total_bytes=total))
                except Exception:
                    continue
            result.append(MtpDevice(name=dev_name, device_id=dev_id, storages=storages))
        # устройства, похожие на Switch, — первыми
        result.sort(key=lambda d: (0 if d.is_switch_like else 1, d.name.lower()))
        return result

    def _storage_item(self, device_item, kind: str):
        wanted = kind
        if wanted == "SD":
            wanted = "SD_CARD"
        elif wanted == "NAND":
            wanted = "NAND_INSTALL"
        try:
            children = list(device_item.GetFolder.Items())
        except Exception as exc:
            raise ToolError(f"Не удалось получить список хранилищ устройства: {exc}") from exc
        for ch in children:
            try:
                if storage_kind(ch.Name) == wanted:
                    return ch
            except Exception:
                continue
        names = ", ".join(repr(ch.Name) for ch in children) or "нет"
        raise ToolError(
            f"На устройстве не найдено хранилище «{storage_title(wanted)}» (ищу тип {wanted}).\n"
            f"Доступные хранилища DBI: {names}\n"
            "Проверьте, что на Switch открыт MTP-режим DBI."
        )

    # ---- навигация по папкам ----

    def _navigate(self, device_item, kind: str, rel_dir: str, *, create: bool = True):
        """Возвращает FolderItem для папки rel_dir внутри хранилища kind.

        Использует кэш в пределах сессии, чтобы не перечислять папки заново
        для каждого файла.
        """
        rel = _norm_rel_dir(rel_dir)
        try:
            dev_key = device_item.Path
        except Exception:
            dev_key = ""
        cache_key = (str(dev_key), kind, rel)
        cached = self._dir_cache.get(cache_key)
        if cached is not None:
            return cached

        storage = self._storage_item(device_item, kind)
        current = storage
        walked: list[str] = []
        for segment in ([s for s in rel.split("/") if s] if rel else []):
            walked.append(segment)
            folder = current.GetFolder
            child = _find_child(folder, segment)
            if child is None:
                if not create:
                    raise ToolError(f"На устройстве нет папки: {'/'.join(walked)}")
                folder.NewFolder(segment)
                child = self._poll_for_child(folder, segment)
                if child is None:
                    raise ToolError(
                        f"Не удалось создать папку «{segment}» на устройстве "
                        f"(путь {'/'.join(walked)})."
                    )
            else:
                try:
                    is_folder = bool(child.IsFolder)
                except Exception:
                    is_folder = True
                if not is_folder:
                    raise ToolError(
                        f"На устройстве «{'/'.join(walked)}» — файл, а не папка."
                    )
            current = child
            sub_rel = "/".join(walked)
            self._dir_cache[(str(dev_key), kind, sub_rel)] = current
        self._dir_cache[cache_key] = current
        return current

    @staticmethod
    def _poll_for_child(folder, name: str, timeout: float = NEWFOLDER_TIMEOUT):
        deadline = time.monotonic() + timeout
        while True:
            child = _find_child(folder, name)
            if child is not None:
                return child
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.25)

    def ensure_dir(self, device_name: str | None, kind: str, rel_dir: str, *, device_id: str | None = None):
        device = self.require_device_item(device_name, device_id)
        return self._navigate(device, kind, rel_dir, create=True)

    # ---- низкоуровневые операции IFileOperation ----

    def _to_ishell_item(self, folder_item):
        pidl = self._shell_api.SHGetIDListFromObject(folder_item)
        return self._shell_api.SHCreateItemFromIDList(pidl, self._shell_api.IID_IShellItem)

    def _new_operation(self):
        pythoncom = self._pythoncom
        return pythoncom.CoCreateInstance(
            self._shell_api.CLSID_FileOperation,
            None,
            pythoncom.CLSCTX_ALL,
            self._shell_api.IID_IFileOperation,
        )

    def _delete_child(self, folder, child) -> None:
        """Удаляет элемент назначения перед перезаписью (ошибки не критичны)."""
        try:
            dest_item = self._to_ishell_item(child)
            op = self._new_operation()
            op.SetOperationFlags(COPY_FLAGS)
            op.DeleteItem(dest_item, None)
            op.PerformOperations()
        except Exception as exc:  # pragma: no cover - зависит от устройства
            self._log(f"  предупреждение: не удалось удалить старый файл: {exc}")

    def _copy_item(self, local: Path, dest_folder_item, name: str) -> None:
        shell_api = self._shell_api
        src_item = shell_api.SHCreateItemFromParsingName(str(local), None, shell_api.IID_IShellItem)
        dest_item = self._to_ishell_item(dest_folder_item)
        op = self._new_operation()
        op.SetOperationFlags(COPY_FLAGS)
        op.CopyItem(src_item, dest_item, name, None)
        op.PerformOperations()
        try:
            aborted = bool(op.GetAnyOperationsAborted())
        except Exception:
            aborted = False
        if aborted:
            raise ToolError(f"Копирование файла «{name}» на устройство было прервано.")

    # ---- проверка результата ----

    def _verify_size(self, dest_folder_item, name: str, expected_size: int, timeout: float = VERIFY_TIMEOUT) -> bool:
        folder = dest_folder_item.GetFolder
        deadline = time.monotonic() + timeout
        stable = 0
        while True:
            child = _find_child(folder, name)
            if child is not None:
                size = _item_size(child)
                if size is not None and size == expected_size:
                    stable += 1
                    if stable >= VERIFY_STABLE_READS:
                        return True
                else:
                    stable = 0
            if time.monotonic() >= deadline:
                return False
            time.sleep(VERIFY_POLL)

    def _verify_install_presence(self, dest_folder_item, name: str, timeout: float = INSTALL_VERIFY_TIMEOUT) -> bool:
        folder = dest_folder_item.GetFolder
        deadline = time.monotonic() + timeout
        seen = 0
        while True:
            if _find_child(folder, name) is not None:
                seen += 1
                if seen >= 2:
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(INSTALL_VERIFY_POLL)

    def existing_size(self, device_name: str | None, kind: str, rel_dir: str, name: str,
                      *, device_id: str | None = None) -> int | None:
        """Размер файла на устройстве (или None, если файла нет / размер неизвестен)."""
        device = self.require_device_item(device_name, device_id)
        parent = self._navigate(device, kind, rel_dir, create=False) if _norm_rel_dir(rel_dir) else self._storage_item(device, kind)
        child = _find_child(parent.GetFolder, name)
        if child is None:
            return None
        return _item_size(child)

    # ---- публичные операции ----

    def send_file(
        self,
        local: Path | str,
        *,
        device_name: str | None = None,
        device_id: str | None = None,
        kind: str,
        rel_dir: str = "",
        name: str | None = None,
        overwrite: bool = True,
        verify: bool = True,
    ) -> tuple[str, str]:
        """Копирует один файл в хранилище kind.

        Возвращает (статус, описание):
          * «verified» — файл появился и его размер стабильно совпал с исходным;
          * «accepted» — для install-хранилищ: DBI принял файл (проверить
            установку можно только по экрану Switch);
          * «transferred» — копирование завершилось без ошибки, но проверка
            размера недоступна/не удалась.
        """
        local = Path(local)
        if not local.is_file():
            raise ToolError(f"Файл для отправки не найден: {local}")
        name = name or local.name
        rel = _norm_rel_dir(rel_dir)
        expected = local.stat().st_size
        device = self.require_device_item(device_name, device_id)
        dest = self._navigate(device, kind, rel, create=True)
        folder = dest.GetFolder

        old = _find_child(folder, name)
        if old is not None:
            if not overwrite:
                old_size = _item_size(old)
                if old_size == expected:
                    return "verified", "файл уже есть (размер совпадает)"
                raise ToolError(f"Файл «{name}» уже существует на устройстве.")
            self._delete_child(folder, old)

        self._copy_item(local, dest, name)

        if kind in INSTALL_STORAGES:
            if verify:
                seen = self._verify_install_presence(dest, name)
                if seen:
                    return "accepted", "DBI принял файл (установка идёт на консоли)"
            return "accepted", "файл передан в DBI (следите за экраном Switch)"

        if verify and kind in SIZE_VERIFIABLE_STORAGES:
            if self._verify_size(dest, name, expected):
                return "verified", "файл на месте, размер совпал"
            return "transferred", "файл отправлен, но размер на устройстве не подтвердился"
        return "transferred", "файл отправлен"

    def install_nsp(
        self,
        nsp_path: Path | str,
        *,
        device_name: str | None = None,
        device_id: str | None = None,
        target: str = "sd",
    ) -> tuple[str, str]:
        """Отправляет NSP в DBI через хранилище установки (SD Card install / NAND install)."""
        kind = {"sd": "SD_INSTALL", "nand": "NAND_INSTALL"}.get(target.lower(), target)
        if kind not in INSTALL_STORAGES:
            raise ToolError(f"Неизвестное хранилище установки: {target}")
        return self.send_file(
            nsp_path, device_name=device_name, device_id=device_id,
            kind=kind, rel_dir="", overwrite=True, verify=True,
        )

    def copy_switch_tree(
        self,
        local_switch_dir: Path | str,
        *,
        device_name: str | None = None,
        device_id: str | None = None,
        remote_prefix: str = "switch",
        skip_same_size: bool = True,
        progress: ProgressCopyFn | None = None,
        log: LogFn | None = None,
    ) -> dict:
        """Копирует содержимое папки switch/ на SD-карту (хранилище SD Card).

        Файлы копируются по одному в remote_prefix/<относительный путь>.
        Если на SD уже есть файл с тем же именем и тем же размером, он
        пропускается (skip_same_size=True) — удобно для докачки.
        """
        log = log or noop_log
        local_root = Path(local_switch_dir)
        if not local_root.is_dir():
            raise ToolError(f"Папка не найдена: {local_root}")
        prefix = _norm_rel_dir(remote_prefix)

        files: list[tuple[Path, str]] = []
        for cur, dirnames, filenames in os.walk(local_root):
            dirnames[:] = sorted(d for d in dirnames if d.lower() not in ("__macosx",))
            for fn in sorted(filenames):
                fp = Path(cur) / fn
                rel = fp.relative_to(local_root).as_posix()
                files.append((fp, rel))
        total = len(files)
        if total == 0:
            raise ToolError(f"В папке {local_root} нет файлов для отправки.")

        device = self.require_device_item(device_name, device_id)
        # Проверяем хранилище сразу, до начала копирования
        self._storage_item(device, "SD_CARD")

        stats = {"total": total, "copied": 0, "skipped": 0, "verified": 0, "transferred": 0, "failed": 0}
        for idx, (fp, rel) in enumerate(files, start=1):
            if progress:
                progress(idx - 1, total, rel)
            remote_rel = f"{prefix}/{rel}" if prefix else rel
            if "/" in remote_rel:
                rel_dir, fname = remote_rel.rsplit("/", 1)
            else:
                rel_dir, fname = "", remote_rel
            size = fp.stat().st_size
            try:
                if skip_same_size:
                    try:
                        ex = self.existing_size(None, "SD_CARD", rel_dir, fname, device_id=device.Path)
                    except ToolError:
                        ex = None
                    if ex is not None and ex == size:
                        stats["skipped"] += 1
                        log(f"[{idx}/{total}] уже на SD: {rel}")
                        continue
                log(f"[{idx}/{total}] {rel} ({size} Б)")
                status, _detail = self.send_file(
                    fp, device_id=device.Path, kind="SD_CARD", rel_dir=rel_dir, name=fname,
                    overwrite=True, verify=True,
                )
                stats["copied"] += 1
                if status == "verified":
                    stats["verified"] += 1
                else:
                    stats["transferred"] += 1
            except ToolError as exc:
                stats["failed"] += 1
                log(f"  Ошибка на файле {rel}: {exc}")
                raise ToolError(
                    f"Передача прервана на файле {rel} (файлов до ошибки: {stats['copied']}).\n{exc}"
                ) from exc
            if progress:
                progress(idx, total, rel)
        return stats


# --------------------------------------------------------------------------
# Удобные обёртки для CLI/GUI (сами создают сессию в текущем потоке)
# --------------------------------------------------------------------------

def list_mtp_devices(log: LogFn | None = None) -> list[MtpDevice]:
    with MtpSession(log=log) as session:
        return session.list_devices()


def pick_device(devices: list[MtpDevice], name: str | None = None) -> MtpDevice | None:
    if not devices:
        return None
    if name:
        low = name.strip().lower()
        for d in devices:
            if d.name.lower() == low or d.device_id == name:
                return d
        for d in devices:
            if low in d.name.lower():
                return d
        return None
    for d in devices:
        if d.is_switch_like:
            return d
    return devices[0]


def install_nsp_mtp(
    nsp_path: Path | str,
    *,
    device_name: str | None = None,
    target: str = "sd",
    log: LogFn | None = None,
) -> tuple[str, str]:
    with MtpSession(log=log) as session:
        return session.install_nsp(nsp_path, device_name=device_name, target=target)


def copy_sd_mtp(
    local_switch_dir: Path | str,
    *,
    device_name: str | None = None,
    remote_prefix: str = "switch",
    skip_same_size: bool = True,
    progress: ProgressCopyFn | None = None,
    log: LogFn | None = None,
) -> dict:
    with MtpSession(log=log) as session:
        return session.copy_switch_tree(
            local_switch_dir, device_name=device_name, remote_prefix=remote_prefix,
            skip_same_size=skip_same_size, progress=progress, log=log,
        )

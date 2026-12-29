"""Графический интерфейс nsp-nrobuilder (tkinter)."""

from __future__ import annotations

import io
import os
import queue
import shutil
import threading
import traceback
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter.scrolledtext import ScrolledText

from PIL import Image, ImageTk

from . import __version__
from . import mtp as mtp_mod
from .builder import BuildOptions, BuildResult, PatchPackOptions, PatchPackResult, build_nsp, build_patch_pack_nsp, default_title_id
from .errors import ToolError
from .icon import normalize_icon_bytes, normalize_icon_file, placeholder_icon
from .keys import find_keys_file
from .patch import PatchOptions, inspect_nsp, patch_nsp
from .paths import DEFAULT_OUT_DIR, find_lz_exe
from .port import PortInfo, scan_port
from .switch_paths import (
    join_sd_path,
    layeredfs_payload_rel,
    layeredfs_romfs_rel,
    normalize_sd_rel_path,
    normalize_switch_target,
    normalize_title_id,
    switch_game_rel,
)
from .updater import ApplyResult, UpdatePlan, check_for_updates, download_and_apply_latest
from .util import human_size, open_path_in_explorer

PREVIEW_SIZE = 128
AUTO_FIELDS = ("title", "publisher", "version", "tid")
MUTED = "#555555"
ACCENT = "#1c4f8a"


def enable_dpi_awareness() -> None:
    """Чёткий интерфейс на мониторах с масштабированием (125%/150%)."""
    if os.name != "nt":
        return
    try:
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # системное DPI-масштабирование
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _preview_photo(jpeg_or_none: bytes | None, title: str = "") -> ImageTk.PhotoImage:
    img = None
    if jpeg_or_none:
        try:
            img = Image.open(io.BytesIO(jpeg_or_none))
            img.load()
        except Exception:
            img = None
    if img is None:
        img = Image.open(io.BytesIO(placeholder_icon(title)))
        img.load()
    img = img.convert("RGB").resize((PREVIEW_SIZE, PREVIEW_SIZE), Image.LANCZOS)
    return ImageTk.PhotoImage(img)


class MainWindow(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(f"nsp-nrobuilder {__version__} — NSP для портов Xbox → Switch")

        self.port: PortInfo | None = None
        self.result: BuildResult | None = None
        self.custom_icon_path: Path | None = None
        self.icon_photo: ImageTk.PhotoImage | None = None
        self._auto: dict[str, str] = {k: "" for k in AUTO_FIELDS}
        self._build_queue: queue.Queue = queue.Queue()
        self._building = False
        self._closing = False
        self._wrap_w = 0

        self._create_vars()
        self._build_ui()
        self._update_mode_hints()
        self._refresh_icon_preview()
        self._poll_build_queue()
        self.bind("<Configure>", self._on_resize)

        # Размер окна — по фактическим размерам содержимого, но в пределах экрана
        self.update_idletasks()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        req_w, req_h = self.winfo_reqwidth(), self.winfo_reqheight()
        w = min(max(req_w + 12, 860), sw - 60)
        h = min(max(req_h + 48, 620), sh - 80)
        x = max(0, (sw - w) // 2 - 20)
        y = max(0, (sh - h) // 2 - 20)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.minsize(min(840, w), min(560, h))

    # ------------------------------------------------------------------ vars

    def _create_vars(self) -> None:
        self.var_source = tk.StringVar()
        self.var_main_nro = tk.StringVar()
        self.var_title = tk.StringVar()
        self.var_publisher = tk.StringVar()
        self.var_version = tk.StringVar()
        self.var_tid = tk.StringVar()
        keys = find_keys_file()
        self.var_keys = tk.StringVar(value=str(keys) if keys else "")
        self.var_mode = tk.StringVar(value="forwarder")
        self.var_lz = tk.BooleanVar(value=False)
        self.var_copy_sd = tk.BooleanVar(value=True)
        self.var_output = tk.StringVar(value=str(DEFAULT_OUT_DIR))
        self.var_progress = tk.DoubleVar(value=0.0)
        self.var_status = tk.StringVar(value="Выберите порт: папку, ZIP-архив или файл .nro")
        self.var_info = tk.StringVar(value="Порт не выбран")
        self.var_icon_source = tk.StringVar(value="Иконка не задана")
        self.lz_exe = find_lz_exe()

    # -------------------------------------------------------------------- ui

    def _build_ui(self) -> None:
        style = ttk.Style(self)
        try:
            if "vista" in style.theme_names():
                style.theme_use("vista")
        except Exception:
            pass

        outer = ttk.Frame(self, padding=(8, 6))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(5, weight=1)

        # --- 1. Источник ---
        src = ttk.LabelFrame(outer, text="1. Порт (источник)", padding=6)
        src.grid(row=0, column=0, sticky="ew")
        src.columnconfigure(0, weight=1)

        row = ttk.Frame(src)
        row.grid(row=0, column=0, sticky="ew")
        row.columnconfigure(0, weight=1)
        self.entry_source = ttk.Entry(row, textvariable=self.var_source)
        self.entry_source.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.entry_source.bind("<Return>", lambda e: self._scan_from_entry())
        ttk.Button(row, text="Папка…", width=9, command=self._browse_folder).grid(row=0, column=1, padx=1)
        ttk.Button(row, text="ZIP…", width=8, command=self._browse_zip).grid(row=0, column=2, padx=1)
        ttk.Button(row, text="NRO…", width=8, command=self._browse_nro).grid(row=0, column=3, padx=(1, 0))

        info_row = ttk.Frame(src)
        info_row.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        info_row.columnconfigure(1, weight=1)
        ttk.Label(info_row, text="Распознано:").grid(row=0, column=0, sticky="nw")
        self.lbl_info = ttk.Label(info_row, textvariable=self.var_info, foreground=ACCENT, wraplength=840, justify="left")
        self.lbl_info.grid(row=0, column=1, sticky="w", padx=(4, 0))

        nro_row = ttk.Frame(src)
        nro_row.grid(row=2, column=0, sticky="ew", pady=(3, 0))
        nro_row.columnconfigure(1, weight=1)
        ttk.Label(nro_row, text="Главный NRO:").grid(row=0, column=0, sticky="w")
        self.cmb_main_nro = ttk.Combobox(nro_row, textvariable=self.var_main_nro, state="disabled")
        self.cmb_main_nro.grid(row=0, column=1, sticky="ew", padx=(4, 0))
        self.cmb_main_nro.bind("<<ComboboxSelected>>", self._on_main_nro_changed)

        # --- 2. Метаданные ---
        meta = ttk.LabelFrame(outer, text="2. Метаданные для консоли", padding=6)
        meta.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        meta.columnconfigure(1, weight=3)
        meta.columnconfigure(3, weight=2)

        ttk.Label(meta, text="Название:").grid(row=0, column=0, sticky="w", pady=2)
        self.entry_title = ttk.Entry(meta, textvariable=self.var_title)
        self.entry_title.grid(row=0, column=1, columnspan=3, sticky="ew", padx=(4, 8), pady=2)
        self.entry_title.bind("<FocusOut>", self._on_title_focus_out)

        ttk.Label(meta, text="Издатель:").grid(row=1, column=0, sticky="w", pady=2)
        ttk.Entry(meta, textvariable=self.var_publisher).grid(row=1, column=1, sticky="ew", padx=(4, 8), pady=2)
        ttk.Label(meta, text="Версия:").grid(row=1, column=2, sticky="w", pady=2)
        ttk.Entry(meta, textvariable=self.var_version).grid(row=1, column=3, sticky="ew", padx=(4, 8), pady=2)

        ttk.Label(meta, text="Title ID:").grid(row=2, column=0, sticky="w", pady=2)
        self.entry_tid = ttk.Entry(meta, textvariable=self.var_tid)
        self.entry_tid.grid(row=2, column=1, columnspan=3, sticky="ew", padx=(4, 8), pady=2)

        # превью иконки 128×128 (column 4), кнопки и подпись (column 5)
        self.lbl_icon = ttk.Label(meta, relief="groove", anchor="center")
        self.lbl_icon.grid(row=0, column=4, rowspan=3, sticky="nw", padx=(2, 8))
        icon_side = ttk.Frame(meta)
        icon_side.grid(row=0, column=5, rowspan=3, sticky="nw")
        ttk.Button(icon_side, text="Своя иконка…", command=self._browse_icon).grid(row=0, column=0, sticky="ew")
        ttk.Button(icon_side, text="Сбросить (из NRO)", command=self._reset_icon).grid(row=1, column=0, sticky="ew", pady=3)
        ttk.Label(icon_side, textvariable=self.var_icon_source, foreground=MUTED, wraplength=165, justify="left").grid(
            row=2, column=0, sticky="w"
        )

        # --- 3. Ключи и режим ---
        mode_frame = ttk.LabelFrame(outer, text="3. Режим NSP, ключи и сжатие", padding=6)
        mode_frame.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        mode_frame.columnconfigure(1, weight=1)

        ttk.Label(mode_frame, text="prod.keys (Lockpick_RCM):").grid(row=0, column=0, sticky="w")
        keys_row = ttk.Frame(mode_frame)
        keys_row.grid(row=0, column=1, sticky="ew", padx=(4, 0))
        keys_row.columnconfigure(0, weight=1)
        ttk.Entry(keys_row, textvariable=self.var_keys).grid(row=0, column=0, sticky="ew")
        ttk.Button(keys_row, text="Обзор…", command=self._browse_keys).grid(row=0, column=1, padx=(4, 0))

        ttk.Label(mode_frame, text="Режим:").grid(row=1, column=0, sticky="nw", pady=(5, 0))
        modes = ttk.Frame(mode_frame)
        modes.grid(row=1, column=1, sticky="ew", padx=(4, 0), pady=(5, 0))
        modes.columnconfigure(0, weight=1)
        ttk.Radiobutton(
            modes, text="Форвардер — NSP-ярлык ~300 КБ (данные лежат в SD/switch)",
            variable=self.var_mode, value="forwarder", command=self._on_mode_changed,
        ).grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(
            modes, text="Встроить данные в NSP — данные внутри NSP (RomFS + overlay), можно сжать LZ4",
            variable=self.var_mode, value="embed", command=self._on_mode_changed,
        ).grid(row=1, column=0, sticky="w")
        self.lbl_mode_hint = ttk.Label(modes, text="", foreground=ACCENT, wraplength=760, justify="left")
        self.lbl_mode_hint.grid(row=2, column=0, sticky="w", pady=(3, 3))

        lz_row = ttk.Frame(modes)
        lz_row.grid(row=3, column=0, sticky="w")
        self.chk_lz = ttk.Checkbutton(
            lz_row, text="Сжать готовый NSP через HacBrewPackLZ (LZ4)", variable=self.var_lz,
        )
        self.chk_lz.grid(row=0, column=0, sticky="w")
        self.lbl_lz_state = ttk.Label(lz_row, text="")
        self.lbl_lz_state.grid(row=0, column=1, sticky="w", padx=(10, 0))

        self.chk_copy_sd = ttk.Checkbutton(
            modes, text="Скопировать SD/switch в папку результата (для ручного переноса на карту памяти)",
            variable=self.var_copy_sd,
        )
        self.chk_copy_sd.grid(row=4, column=0, sticky="w", pady=(2, 0))

        # --- папка вывода ---
        out_frame = ttk.Frame(outer)
        out_frame.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        out_frame.columnconfigure(1, weight=1)
        ttk.Label(out_frame, text="Папка вывода:").grid(row=0, column=0, sticky="w")
        ttk.Entry(out_frame, textvariable=self.var_output).grid(row=0, column=1, sticky="ew", padx=(4, 4))
        ttk.Button(out_frame, text="Обзор…", command=self._browse_output).grid(row=0, column=2)

        # --- 4. Патч для уже установленной игры ---
        patch_sec = ttk.LabelFrame(outer, text="4. Патч (для уже установленной/перекинутой игры)", padding=6)
        patch_sec.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        patch_sec.columnconfigure(1, weight=1)
        ttk.Label(
            patch_sec,
            text=(
                "LayeredFS — обновить файлы уже установленного NSP через SD/atmosphere/contents/<TitleID>/romfs "
                "(исходный .nsp и ключи не нужны, копирование на Switch по MTP через RomFS Explorer). "
                "Запасной вариант — пересобрать исходный NSP (install-over); также доступны отдельные патч-титулы."
            ),
            foreground=MUTED,
            wraplength=860,
            justify="left",
        ).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Button(patch_sec, text="Открыть раздел «Патч»...", command=self._open_patch_pack_dialog).grid(row=1, column=0, sticky="w", pady=(4, 0))

        # --- журнал (растягивается) ---
        log_frame = ttk.LabelFrame(outer, text="Журнал", padding=3)
        log_frame.grid(row=5, column=0, sticky="nsew", pady=(6, 0))
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        self.txt_log = ScrolledText(log_frame, height=5, state="disabled", wrap="word", font=("Consolas", 9))
        self.txt_log.grid(row=0, column=0, sticky="nsew")

        # --- кнопки ---
        btns = ttk.Frame(outer)
        btns.grid(row=6, column=0, sticky="ew", pady=(6, 0))
        btns.columnconfigure(2, weight=1)
        self.btn_build = ttk.Button(btns, text="Собрать NSP", command=self._on_build)
        self.btn_build.grid(row=0, column=0, ipadx=8)
        self.btn_open = ttk.Button(btns, text="Открыть папку", command=self._on_open_folder, state="disabled")
        self.btn_open.grid(row=0, column=1, padx=(6, 0))
        self.btn_mtp = ttk.Button(btns, text="Отправить через DBI (MTP)…", command=self._open_mtp_dialog)
        self.btn_mtp.grid(row=0, column=3, padx=(6, 0))
        self.btn_patch = ttk.Button(btns, text="Изменить NSP...", command=self._open_patch_dialog)
        self.btn_patch.grid(row=0, column=4, padx=(6, 0))
        self.btn_patch_pack = ttk.Button(btns, text="Патч...", command=self._open_patch_pack_dialog)
        self.btn_patch_pack.grid(row=0, column=5, padx=(6, 0))
        self.btn_update = ttk.Button(btns, text="Обновление...", command=self._open_update_dialog)
        self.btn_update.grid(row=0, column=6, padx=(6, 0))

        prog_row = ttk.Frame(outer)
        prog_row.grid(row=7, column=0, sticky="ew", pady=(5, 0))
        prog_row.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(prog_row, variable=self.var_progress, maximum=1.0)
        self.progress.grid(row=0, column=0, sticky="ew")
        ttk.Label(prog_row, textvariable=self.var_status, foreground="#333333").grid(
            row=1, column=0, sticky="w", pady=(2, 0)
        )

        self._log(
            f"nsp-nrobuilder {__version__}. Выберите порт (папку, ZIP или .nro).\n"
            "Форвардер — лёгкий NSP-ярлык, данные на SD. «Встроить данные» + HacBrewPackLZ — "
            "самодостаточный сжатый NSP для установки через DBI."
        )

    # ------------------------------------------------------------- resizing

    def _on_resize(self, event) -> None:
        if event.widget is not self:
            return
        w = int(event.width)
        if abs(w - self._wrap_w) < 16:
            return
        self._wrap_w = w
        try:
            self.lbl_info.configure(wraplength=max(320, w - 120))
            self.lbl_mode_hint.configure(wraplength=max(320, w - 230))
        except tk.TclError:
            pass

    # ---------------------------------------------------------------- logging

    def _log(self, msg: str) -> None:
        if self._closing:
            return
        try:
            self.txt_log.configure(state="normal")
            self.txt_log.insert("end", msg.rstrip() + "\n")
            self.txt_log.see("end")
            self.txt_log.configure(state="disabled")
        except tk.TclError:
            pass

    # ---------------------------------------------------------------- scanning

    def _browse_folder(self) -> None:
        p = filedialog.askdirectory(title="Выберите папку порта (со папкой switch или без)")
        if p:
            self._set_source(Path(p))

    def _browse_zip(self) -> None:
        p = filedialog.askopenfilename(title="Выберите ZIP-архив порта", filetypes=[("ZIP-архив", "*.zip"), ("Все файлы", "*.*")])
        if p:
            self._set_source(Path(p))

    def _browse_nro(self) -> None:
        p = filedialog.askopenfilename(title="Выберите файл .nro", filetypes=[("NRO", "*.nro"), ("Все файлы", "*.*")])
        if p:
            self._set_source(Path(p))

    def _scan_from_entry(self) -> None:
        s = self.var_source.get().strip().strip('"')
        if s:
            self._set_source(Path(s))

    def _set_source(self, path: Path) -> None:
        self.var_source.set(str(path))
        self._scan_source(keep_custom=False)

    def _scan_source(self, keep_custom: bool = False) -> None:
        s = self.var_source.get().strip().strip('"')
        if not s:
            messagebox.showwarning("nsp-nrobuilder", "Сначала выберите папку порта, ZIP-архив или файл .nro.")
            return
        try:
            self.configure(cursor="watch")
            self.update_idletasks()
            port = scan_port(Path(s))
        except ToolError as exc:
            self.configure(cursor="")
            self.port = None
            self.var_info.set("не распознано")
            self.cmb_main_nro.configure(state="disabled", values=[])
            messagebox.showerror("Не удалось распознать порт", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            self.configure(cursor="")
            messagebox.showerror("Ошибка", f"{type(exc).__name__}: {exc}")
            return
        self.configure(cursor="")
        if not keep_custom:
            self.custom_icon_path = None
        self._apply_port(port, update_auto_fields=not keep_custom, previous_auto=None)

    def _apply_port(
        self,
        port: PortInfo,
        *,
        update_auto_fields: bool,
        previous_auto: dict[str, str] | None,
    ) -> None:
        self.port = port
        cand_values = [c.rel for c in port.candidates]
        self.cmb_main_nro.configure(values=cand_values, state="readonly" if len(cand_values) > 1 else "disabled")
        self.var_main_nro.set(port.nro_rel)

        files_n = len(port.files)
        payload_n = len(port.payload_files())
        self.var_info.set(
            f"порт «{port.port_name}» • NRO {port.nro_rel} ({human_size(port.nro_size)}) • "
            f"файлов: {files_n} ({human_size(port.total_bytes)}), для встраивания: {payload_n} "
            f"({human_size(port.payload_bytes())}) • запуск: {port.sd_path}"
        )

        meta = {
            "title": (port.nro.name or port.port_name).strip(),
            "publisher": (port.nro.publisher or "Homebrew").strip(),
            "version": (port.nro.version or "1.0.0").strip(),
            "tid": default_title_id(port).upper(),
        }
        vars_map = {
            "title": self.var_title,
            "publisher": self.var_publisher,
            "version": self.var_version,
            "tid": self.var_tid,
        }
        if update_auto_fields or previous_auto is None:
            for k in AUTO_FIELDS:
                vars_map[k].set(meta[k])
        else:
            # при смене главного NRO сохраняем поля, изменённые пользователем
            for k in AUTO_FIELDS:
                cur = vars_map[k].get().strip()
                if not cur or cur.upper() == previous_auto.get(k, "").strip().upper():
                    vars_map[k].set(meta[k])
                elif k == "tid":
                    pass
        self._auto = meta
        self._update_icon_source()
        self._refresh_icon_preview()
        self._log(
            f"Источник: {port.input_path}\n"
            f"  порт: {port.port_name}; главный NRO: {port.nro_rel} ({human_size(port.nro_size)})\n"
            f"  из NRO: название={port.nro.name!r}, издатель={port.nro.publisher!r}, версия={port.nro.version!r}, "
            f"NACP={'да' if port.nro.nacp else 'нет'}, иконка={port.nro.icon_size} Б\n"
            f"  Title ID по умолчанию: {meta['tid']}"
        )

    def _on_main_nro_changed(self, _event=None) -> None:
        if not self.port:
            return
        rel = self.var_main_nro.get().strip()
        if not rel or rel == self.port.nro_rel:
            return
        prev = dict(self._auto)
        try:
            new_port = scan_port(self.port.input_path, main_nro=rel)
        except ToolError as exc:
            messagebox.showerror("Ошибка", str(exc))
            self.var_main_nro.set(self.port.nro_rel)
            return
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Ошибка", f"{type(exc).__name__}: {exc}")
            self.var_main_nro.set(self.port.nro_rel)
            return
        self._apply_port(new_port, update_auto_fields=False, previous_auto=prev)

    # -------------------------------------------------------------- icon/meta

    def _browse_icon(self) -> None:
        p = filedialog.askopenfilename(
            title="Выберите иконку (будет приведена к 256×256 JPEG)",
            filetypes=[("Изображения", "*.png *.jpg *.jpeg *.bmp *.webp *.gif *.tif *.tiff"), ("Все файлы", "*.*")],
        )
        if not p:
            return
        try:
            raw = normalize_icon_file(p)
        except ToolError as exc:
            messagebox.showerror("Ошибка иконки", str(exc))
            return
        self.custom_icon_path = Path(p)
        self._update_icon_source()
        try:
            self._show_icon_bytes(raw)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Ошибка иконки", str(exc))
        self._log(f"Своя иконка: {p} → 256×256 JPEG, {len(raw)} Б")

    def _reset_icon(self) -> None:
        self.custom_icon_path = None
        self._update_icon_source()
        self._refresh_icon_preview()

    def _update_icon_source(self) -> None:
        if self.custom_icon_path:
            self.var_icon_source.set(f"Своя иконка: {self.custom_icon_path.name} (256×256 JPEG)")
        elif self.port and self.port.nro.icon:
            self.var_icon_source.set("Иконка из NRO (256×256 JPEG)")
        elif self.port:
            self.var_icon_source.set("В NRO нет иконки — заглушка с буквами названия")
        else:
            self.var_icon_source.set("Иконка не задана")

    def _show_icon_bytes(self, raw: bytes) -> None:
        self.icon_photo = _preview_photo(raw, self.var_title.get().strip())
        self.lbl_icon.configure(image=self.icon_photo)

    def _on_title_focus_out(self, _event=None) -> None:
        if self.custom_icon_path:
            return
        if self.port and self.port.nro.icon:
            return
        self._refresh_icon_preview()

    def _refresh_icon_preview(self) -> None:
        raw: bytes | None = None
        if self.custom_icon_path:
            try:
                raw = normalize_icon_file(self.custom_icon_path)
            except ToolError:
                raw = None
        if raw is None and self.port and self.port.nro.icon:
            try:
                raw = normalize_icon_bytes(self.port.nro.icon, label="иконку из NRO")
            except ToolError:
                raw = None
        if raw is None:
            raw = placeholder_icon(self.var_title.get().strip())
        try:
            self._show_icon_bytes(raw)
        except Exception:
            pass

    # ------------------------------------------------------------------- mode

    def _on_mode_changed(self) -> None:
        mode = self.var_mode.get()
        self.var_copy_sd.set(mode == "forwarder")
        self._update_mode_hints()

    def _update_mode_hints(self) -> None:
        mode = self.var_mode.get()
        found = self.lz_exe is not None
        if found:
            self.lbl_lz_state.configure(
                text=f"найден: {self.lz_exe.name}" if mode == "embed" else f"найден: {self.lz_exe.name}",
                foreground="#2e6b2e" if mode == "embed" else MUTED,
            )
        else:
            self.lbl_lz_state.configure(text="не найден — положите hacbrewpacklz.exe в bin/", foreground="#a05a00")

        if mode == "embed":
            self.chk_lz.configure(state="normal")
            self.lbl_mode_hint.configure(
                text=(
                    "Встроенный NSP: данные порта лежат внутри NSP (RomFS) и читаются игрой напрямую "
                    "через overlay-ФС (сначала SD, затем NSP); при первом запуске ничего не копируется. "
                    "На SD записываются только сейвы, настройки, логи и новые файлы. "
                    "LZ4 сжимает и данные порта, уменьшая установленный NSP; нужны сигпатчи и прошивка 12.0.0+. "
                    "Данные свыше 4 ГБ устанавливайте по MTP или с exFAT-карты (на FAT32 файл >4 ГБ не поместится; помогает LZ4)."
                )
            )
        else:
            self.chk_lz.configure(state="disabled")
            self.var_lz.set(False)
            self.lbl_mode_hint.configure(
                text=(
                    "Форвардер — NSP-ярлык (~300 КБ), запускает игру с SD по пути sdmc:/switch/…. "
                    "Папку SD/switch из результата скопируйте в корень карты памяти или отправьте по MTP. "
                    "Для форвардера HacBrewPackLZ не используется."
                )
            )

    # ---------------------------------------------------------------- browse

    def _browse_keys(self) -> None:
        p = filedialog.askopenfilename(title="Выберите prod.keys", filetypes=[("Ключи", "*.keys *.dat *.txt"), ("Все файлы", "*.*")])
        if p:
            self.var_keys.set(p)

    def _browse_output(self) -> None:
        p = filedialog.askdirectory(title="Выберите папку для результатов")
        if p:
            self.var_output.set(p)

    # ------------------------------------------------------------------ build

    def _on_build(self) -> None:
        if self._building:
            return
        src = self.var_source.get().strip().strip('"')
        if not src:
            messagebox.showwarning("Сборка", "Сначала выберите порт: папку, ZIP-архив или файл .nro.")
            return
        if not self.port:
            self._scan_source(keep_custom=bool(self.custom_icon_path))
            if not self.port:
                return
        mode = self.var_mode.get()
        out_dir = self.var_output.get().strip().strip('"') or str(DEFAULT_OUT_DIR)
        keys = self.var_keys.get().strip().strip('"')
        tid = self.var_tid.get().strip()
        opts = BuildOptions(
            input_path=Path(src),
            output_dir=Path(out_dir),
            mode=mode,
            title=self.var_title.get().strip() or None,
            publisher=self.var_publisher.get().strip() or None,
            version=self.var_version.get().strip() or None,
            title_id=tid or None,
            icon_path=self.custom_icon_path,
            keys_path=Path(keys) if keys else None,
            main_nro=self.var_main_nro.get().strip() or None,
            copy_sd=bool(self.var_copy_sd.get()),
            compress_lz=bool(self.var_lz.get()) and mode == "embed",
            lz_exe=self.lz_exe,
            keep_temp=False,
        )
        self._building = True
        self.btn_build.configure(state="disabled")
        self.btn_open.configure(state="disabled")
        self.var_progress.set(0.0)
        self.var_status.set("Сборка…")
        self._log("\n" + "─" * 60)
        self._log(f"Сборка NSP ({'встроенные данные' if mode == 'embed' else 'форвардер'})…")

        def worker() -> None:
            try:
                res = build_nsp(
                    opts,
                    log=lambda m: self._build_queue.put(("log", m)),
                    progress=lambda f, m: self._build_queue.put(("progress", f, m)),
                )
                self._build_queue.put(("done", res))
            except ToolError as exc:
                self._build_queue.put(("error", str(exc)))
            except Exception as exc:  # noqa: BLE001
                self._build_queue.put(("error", f"Непредвиденная ошибка: {type(exc).__name__}: {exc}"))
                self._build_queue.put(("log", traceback.format_exc()))

        threading.Thread(target=worker, name="nsp-nrobuilder-build", daemon=True).start()

    def _poll_build_queue(self) -> None:
        if self._closing:
            return
        try:
            while True:
                item = self._build_queue.get_nowait()
                kind = item[0]
                if kind == "log":
                    self._log(item[1])
                elif kind == "progress":
                    frac, msg = item[1], item[2]
                    try:
                        self.var_progress.set(max(0.0, min(1.0, float(frac))))
                    except Exception:
                        pass
                    self.var_status.set(msg)
                elif kind == "done":
                    self._on_build_done(item[1])
                elif kind == "error":
                    self._on_build_error(item[1])
        except queue.Empty:
            pass
        try:
            self.after(60, self._poll_build_queue)
        except tk.TclError:
            pass

    def _on_build_done(self, res: BuildResult) -> None:
        self._building = False
        self.result = res
        try:
            self.btn_build.configure(state="normal")
            self.btn_open.configure(state="normal")
            self.var_progress.set(1.0)
            self.var_status.set("Готово: " + res.nsp_path.name)
        except tk.TclError:
            return
        self._log("")
        self._log("Готово!")
        self._log(f"  Папка результата: {res.out_dir}")
        lz_note = " (сжатый HacBrewPackLZ / LZ4)" if res.lz_nsp_path else ""
        self._log(f"  NSP для Switch  : {res.nsp_path.name} ({human_size(res.nsp_size)}){lz_note}")
        if res.plain_nsp_path and res.plain_nsp_path != res.nsp_path:
            self._log(f"  Несжатый NSP    : {res.plain_nsp_path.name}")
        if res.sd_dir:
            self._log(f"  Данные на SD    : {res.sd_dir}")
        lines = [
            f"Папка результата:\n{res.out_dir}\n",
            f"NSP для установки: {res.nsp_path.name} ({human_size(res.nsp_size)})",
        ]
        if res.lz_nsp_path:
            lines.append("Сжат через HacBrewPackLZ (LZ4). Нужны сигпатчи и прошивка 12.0.0+.")
        if res.plain_nsp_path and res.plain_nsp_path != res.nsp_path:
            lines.append(f"Несжатый NSP: {res.plain_nsp_path.name}")
        if res.sd_dir:
            lines.append(f"Данные для SD: {res.sd_dir}")
        if res.mode == "embed":
            lines.append("\nДанные порта встроены в NSP и читаются из него напрямую (overlay-ФС: SD + NSP).")
            lines.append("На SD-карту игра запишет только сейвы, настройки, логи и новые файлы.")
            if not res.lz_nsp_path and self.var_lz.get() and self.lz_exe:
                lines.append("Сжатый файл не создан — обычный NSP оставлен, подробности в журнале.")
        else:
            lines.append("\nНе забудьте скопировать папку SD/switch на карту памяти (или отправьте через MTP).")
        messagebox.showinfo("NSP готов", "\n".join(lines))

    def _on_build_error(self, msg: str) -> None:
        self._building = False
        try:
            self.btn_build.configure(state="normal")
            if self.result:
                self.btn_open.configure(state="normal")
            self.var_status.set("Ошибка сборки")
        except tk.TclError:
            return
        self._log("Ошибка: " + msg)
        messagebox.showerror("Ошибка сборки", msg)

    # ------------------------------------------------------------------ open

    def _on_open_folder(self) -> None:
        target: Path | None = None
        if self.result and self.result.out_dir.exists():
            target = self.result.out_dir
        elif self.var_output.get().strip() and Path(self.var_output.get().strip()).is_dir():
            target = Path(self.var_output.get().strip())
        if target:
            open_path_in_explorer(target)

    # ------------------------------------------------------------------- mtp

    def _open_mtp_dialog(self) -> None:
        nsp = None
        switch_dir = None
        hint = ""
        if self.result:
            nsp = self.result.nsp_path
            if self.result.sd_dir and (self.result.sd_dir / "switch").is_dir():
                switch_dir = self.result.sd_dir / "switch"
            elif self.result.mode == "embed":
                hint = (
                    "Данные порта уже внутри NSP и читаются из него напрямую — устанавливать нужно "
                    "только NSP; копировать switch вручную не требуется (на SD пойдут только сейвы и записи игры)."
                )
        explore_tid = self.result.title_id if self.result else self.var_tid.get().strip()
        explore_target = (self.port.port_name or "").strip() if self.port else ""
        MtpDialog(
            self,
            initial_nsp=nsp,
            initial_switch=switch_dir,
            hint=hint,
            explore_title_id=explore_tid,
            explore_target=explore_target,
        )

    def _open_patch_dialog(self) -> None:
        initial_nsp = self.result.nsp_path if self.result else None
        keys = self.var_keys.get().strip() or None
        PatchDialog(self, initial_nsp=initial_nsp, keys_path=keys)

    def _open_patch_pack_dialog(self) -> None:
        keys = self.var_keys.get().strip() or None
        default_target = (self.port.port_name or "").strip() if self.port else ""
        initial_base = self.result.nsp_path if self.result else None
        default_tid = (self.result.title_id if self.result else self.var_tid.get().strip()) or ""
        PatchPackDialog(
            self,
            keys_path=keys,
            default_target=default_target,
            initial_base_nsp=initial_base,
            default_title_id=default_tid,
        )

    def _open_update_dialog(self) -> None:
        UpdateDialog(self)

    def _on_close(self) -> None:
        self._closing = True
        self.destroy()


# ============================================================================
# Диалог отправки через DBI (MTP)
# ============================================================================

class MtpDialog(tk.Toplevel):
    def __init__(
        self,
        parent: MainWindow,
        *,
        initial_nsp: Path | None = None,
        initial_switch: Path | None = None,
        hint: str = "",
        initial_sd_tree: Path | None = None,
        initial_tab: str = "main",
        explore_title_id: str = "",
        explore_target: str = "",
        explore_path: str = "",
    ) -> None:
        super().__init__(parent)
        self.title("Отправка на Switch через DBI (MTP) — RomFS Explorer")
        self.transient(parent)

        self._queue: queue.Queue = queue.Queue()
        self._closing = False
        self._busy = False
        self.devices: list[mtp_mod.MtpDevice] = []
        self.parent_window = parent
        self._explore_entries: list[mtp_mod.MtpEntry] = []
        self._explore_by_iid: dict[str, mtp_mod.MtpEntry] = {}
        self._explore_rel = ""
        self._explore_loaded = False
        self._explore_auto_pending = False
        self._explore_auto_create = bool(explore_title_id.strip())
        self._action_widgets: list[tk.Widget] = []

        self.var_device = tk.StringVar()
        self.var_storages = tk.StringVar(value="Поиск устройств…")
        self.var_nsp = tk.StringVar(value=str(initial_nsp) if initial_nsp else "")
        tree_init = initial_sd_tree or initial_switch
        self.var_tree = tk.StringVar(value=str(tree_init) if tree_init else "")
        self.var_target = tk.StringVar(value="sd")
        self.var_skip = tk.BooleanVar(value=True)
        self.var_progress = tk.DoubleVar(value=0.0)
        self.var_status = tk.StringVar(value="Готово к работе")
        self.var_explore_path = tk.StringVar(value=explore_path or "")
        self.var_explore_tid = tk.StringVar(value=explore_title_id or "")
        self.var_explore_target = tk.StringVar(value=explore_target or "")
        if explore_title_id.strip():
            try:
                self.var_explore_path.set(layeredfs_romfs_rel(explore_title_id.strip()))
            except ToolError:
                pass

        self._build_ui(hint)
        if initial_tab == "explorer":
            self.notebook.select(self.tab_explorer)
            self._explore_auto_pending = True
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.update_idletasks()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w = min(max(self.winfo_reqwidth() + 12, 980), sw - 60)
        h = min(max(self.winfo_reqheight() + 12, 720), sh - 90)
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        x = min(max(0, px + 40), max(0, sw - w - 30))
        y = min(max(0, py + 30), max(0, sh - h - 60))
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.minsize(min(820, w), min(620, h))
        self.after(60, self._poll)
        self._refresh_devices()

    # ---- ui

    def _register_action(self, widget: tk.Widget) -> tk.Widget:
        self._action_widgets.append(widget)
        return widget

    def _build_ui(self, hint: str) -> None:
        outer = ttk.Frame(self, padding=(8, 6))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(2, weight=1)

        ttk.Label(
            outer,
            text=(
                "На Switch запустите DBI → «Run MTP responder» и подключите USB-кабель. "
                "Установка идёт на консоли: следите за экраном Switch и не отключайте кабель до завершения. "
                "Во вкладке RomFS Explorer можно добавлять, заменять и удалять файлы прямо на SD-карте Switch."
            ),
            wraplength=930, foreground=ACCENT, justify="left",
        ).grid(row=0, column=0, sticky="w")

        # устройство
        dev = ttk.LabelFrame(outer, text="Устройство и хранилища DBI", padding=6)
        dev.grid(row=1, column=0, sticky="ew", pady=(5, 0))
        dev.columnconfigure(1, weight=1)
        ttk.Label(dev, text="Устройство:").grid(row=0, column=0, sticky="w")
        self.cmb_device = ttk.Combobox(dev, textvariable=self.var_device, state="readonly")
        self.cmb_device.grid(row=0, column=1, sticky="ew", padx=(4, 4))
        self.cmb_device.bind("<<ComboboxSelected>>", lambda e: self._on_device_selected())
        self.btn_refresh_dev = ttk.Button(dev, text="Обновить", command=self._refresh_devices)
        self.btn_refresh_dev.grid(row=0, column=2)
        ttk.Label(dev, textvariable=self.var_storages, foreground="#444444", wraplength=920, justify="left").grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(4, 0)
        )

        self.notebook = ttk.Notebook(outer)
        self.notebook.grid(row=2, column=0, sticky="nsew", pady=(5, 0))
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)
        self.tab_main = ttk.Frame(self.notebook, padding=6)
        self.tab_explorer = ttk.Frame(self.notebook, padding=6)
        self.notebook.add(self.tab_main, text="Установка NSP и копирование на SD")
        self.notebook.add(self.tab_explorer, text="RomFS Explorer (SD-карта)")
        self._build_main_tab(hint)
        self._build_explorer_tab()

        # прогресс и журнал
        bottom = ttk.Frame(outer)
        bottom.grid(row=3, column=0, sticky="nsew", pady=(5, 0))
        bottom.columnconfigure(0, weight=1)
        bottom.rowconfigure(2, weight=1)
        self.progress = ttk.Progressbar(bottom, variable=self.var_progress, maximum=1.0)
        self.progress.grid(row=0, column=0, sticky="ew")
        ttk.Label(bottom, textvariable=self.var_status).grid(row=1, column=0, sticky="w", pady=(2, 3))
        self.txt_log = ScrolledText(bottom, height=4, state="disabled", wrap="word", font=("Consolas", 9))
        self.txt_log.grid(row=2, column=0, sticky="nsew")

        btns = ttk.Frame(outer)
        btns.grid(row=4, column=0, sticky="e", pady=(5, 0))
        self.btn_close = ttk.Button(btns, text="Закрыть", command=self._on_close)
        self.btn_close.grid(row=0, column=0)
        self._action_widgets.append(self.btn_close)

    def _build_main_tab(self, hint: str) -> None:
        tab = self.tab_main
        tab.columnconfigure(0, weight=1)

        inst = ttk.LabelFrame(tab, text="Установить NSP (файл уйдёт в DBI как задача установки)", padding=6)
        inst.grid(row=0, column=0, sticky="ew")
        inst.columnconfigure(1, weight=1)
        ttk.Label(inst, text="NSP:").grid(row=0, column=0, sticky="w")
        ttk.Entry(inst, textvariable=self.var_nsp).grid(row=0, column=1, sticky="ew", padx=(4, 4))
        ttk.Button(inst, text="Обзор…", command=self._browse_nsp).grid(row=0, column=2)
        tgt = ttk.Frame(inst)
        tgt.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        tgt.columnconfigure(3, weight=1)
        ttk.Label(tgt, text="Куда:").grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(tgt, text="SD Card install (SD)", variable=self.var_target, value="sd").grid(row=0, column=1, padx=(4, 10))
        ttk.Radiobutton(tgt, text="NAND install (внутр. память)", variable=self.var_target, value="nand").grid(row=0, column=2)
        self.btn_install = self._register_action(
            ttk.Button(tgt, text="Установить NSP через DBI", command=self._start_install)
        )
        self.btn_install.grid(row=0, column=3, sticky="e")

        sd = ttk.LabelFrame(
            tab,
            text="Скопировать данные на SD-карту (switch/, SD-дерево LayeredFS или папка результата)",
            padding=6,
        )
        sd.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        sd.columnconfigure(1, weight=1)
        ttk.Label(sd, text="Папка/дерево:").grid(row=0, column=0, sticky="w")
        ttk.Entry(sd, textvariable=self.var_tree).grid(row=0, column=1, sticky="ew", padx=(4, 4))
        ttk.Button(sd, text="Обзор…", command=self._browse_tree).grid(row=0, column=2)
        sd_row = ttk.Frame(sd)
        sd_row.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        sd_row.columnconfigure(2, weight=1)
        self.btn_copy = self._register_action(
            ttk.Button(sd_row, text="Скопировать на SD", command=self._start_copy_sd)
        )
        self.btn_copy.grid(row=0, column=0, sticky="w")
        ttk.Checkbutton(
            sd_row, text="Пропускать файлы, уже лежащие на SD с тем же размером", variable=self.var_skip,
        ).grid(row=0, column=1, sticky="w", padx=(10, 0))
        ttk.Label(
            sd,
            text=(
                "Поддерживается папка switch/, папка SD/ (в том числе результат LayeredFS с "
                "atmosphere/contents/...), папка atmosphere/ или папка результата сборки. "
                "Для LayeredFS-результата содержимое SD копируется в корень карты (sdmc:/)."
            ),
            foreground=MUTED, wraplength=900, justify="left",
        ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(4, 0))
        if hint:
            ttk.Label(sd, text=hint, foreground="#a05a00", wraplength=900, justify="left").grid(
                row=3, column=0, columnspan=3, sticky="w", pady=(4, 0)
            )

    def _build_explorer_tab(self) -> None:
        tab = self.tab_explorer
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(4, weight=1)

        ttk.Label(
            tab,
            text=(
                "Файлы на SD-карте Switch (хранилище DBI «SD Card»). Здесь можно заменять, добавлять и удалять "
                "файлы установленной игры через Atmosphere LayeredFS: atmosphere/contents/<TitleID>/romfs/..."
            ),
            foreground=ACCENT, wraplength=900, justify="left",
        ).grid(row=0, column=0, sticky="w")

        nav = ttk.Frame(tab)
        nav.grid(row=1, column=0, sticky="ew", pady=(5, 0))
        nav.columnconfigure(1, weight=1)
        ttk.Label(nav, text="SD:/").grid(row=0, column=0, sticky="w")
        self.entry_explore_path = ttk.Entry(nav, textvariable=self.var_explore_path)
        self.entry_explore_path.grid(row=0, column=1, sticky="ew", padx=(2, 4))
        self.entry_explore_path.bind("<Return>", lambda e: self._explore_open())
        self._register_action(ttk.Button(nav, text="Открыть", command=self._explore_open)).grid(row=0, column=2, padx=(0, 2))
        self._register_action(ttk.Button(nav, text="Вверх", command=self._explore_up)).grid(row=0, column=3, padx=(0, 2))
        self._register_action(ttk.Button(nav, text="Обновить", command=self._explore_refresh)).grid(row=0, column=4)

        shortcuts = ttk.LabelFrame(tab, text="Быстрый переход", padding=5)
        shortcuts.grid(row=2, column=0, sticky="ew", pady=(5, 0))
        shortcuts.columnconfigure(1, weight=1)
        ttk.Label(shortcuts, text="Title ID установленной игры:").grid(row=0, column=0, sticky="w")
        ttk.Entry(shortcuts, textvariable=self.var_explore_tid, width=24).grid(row=0, column=1, sticky="w", padx=(4, 4))
        self._register_action(
            ttk.Button(shortcuts, text="RomFS LayeredFS →", command=self._explore_goto_layeredfs)
        ).grid(row=0, column=2, sticky="w")
        ttk.Label(shortcuts, text="Папка игры на SD:").grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(shortcuts, textvariable=self.var_explore_target, width=24).grid(
            row=1, column=1, sticky="w", padx=(4, 4), pady=(4, 0)
        )
        self._register_action(
            ttk.Button(shortcuts, text="switch/<игра> →", command=self._explore_goto_switch)
        ).grid(row=1, column=2, sticky="w", pady=(4, 0))
        ttk.Label(
            shortcuts,
            text="Файлы патча для загрузчика nsp-nrobuilder:\n(atmosphere/contents/<TitleID>/romfs/payload/switch/<игра>)",
            foreground=MUTED,
        ).grid(row=2, column=0, sticky="w", pady=(4, 0))
        self._register_action(
            ttk.Button(shortcuts, text="payload/switch/<игра> →", command=self._explore_goto_payload)
        ).grid(row=2, column=1, columnspan=2, sticky="w", padx=(4, 4), pady=(4, 0))

        toolbar = ttk.Frame(tab)
        toolbar.grid(row=3, column=0, sticky="ew", pady=(5, 0))
        self._register_action(
            ttk.Button(toolbar, text="Загрузить файл…", command=self._explore_upload_files)
        ).pack(side="left")
        self._register_action(
            ttk.Button(toolbar, text="Загрузить папку…", command=self._explore_upload_dir)
        ).pack(side="left", padx=(4, 0))
        self._register_action(
            ttk.Button(toolbar, text="Создать папку…", command=self._explore_mkdir)
        ).pack(side="left", padx=(4, 0))
        self._register_action(
            ttk.Button(toolbar, text="Скачать…", command=self._explore_download)
        ).pack(side="left", padx=(4, 0))
        self._register_action(
            ttk.Button(toolbar, text="Удалить", command=self._explore_delete)
        ).pack(side="left", padx=(4, 0))
        ttk.Label(
            toolbar,
            text="Загрузка заменяет файлы с тем же именем. Удаление в atmosphere/contents/… убирает "
                 "переопределение LayeredFS (оригинал из NSP возвращается).",
            foreground="#a05a00", wraplength=360, justify="left",
        ).pack(side="left", padx=(10, 0))

        tree_frame = ttk.Frame(tab)
        tree_frame.grid(row=4, column=0, sticky="nsew", pady=(5, 0))
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)
        cols = ("name", "type", "size")
        self.tree_explore = ttk.Treeview(tree_frame, columns=cols, show="headings", height=11, selectmode="extended")
        self.tree_explore.heading("name", text="Имя")
        self.tree_explore.heading("type", text="Тип")
        self.tree_explore.heading("size", text="Размер")
        self.tree_explore.column("name", width=480, anchor="w")
        self.tree_explore.column("type", width=90, anchor="center")
        self.tree_explore.column("size", width=110, anchor="e")
        ysb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree_explore.yview)
        self.tree_explore.configure(yscrollcommand=ysb.set)
        self.tree_explore.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        self.tree_explore.bind("<Double-1>", self._explore_double_click)

    # ---- log/progress

    def _log(self, msg: str) -> None:
        if self._closing:
            return
        try:
            self.txt_log.configure(state="normal")
            self.txt_log.insert("end", msg.rstrip() + "\n")
            self.txt_log.see("end")
            self.txt_log.configure(state="disabled")
        except tk.TclError:
            pass

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        for w in self._action_widgets:
            try:
                w.configure(state=state)
            except (tk.TclError, AttributeError):
                pass
        try:
            self.configure(cursor="watch" if busy else "")
        except tk.TclError:
            pass

    # ---- devices

    def _refresh_devices(self) -> None:
        if self._busy:
            return
        self.var_storages.set("Поиск MTP-устройств…")
        self._log("Поиск MTP-устройств (DBI → Run MTP responder)…")

        def worker() -> None:
            try:
                devs = mtp_mod.list_mtp_devices()
                self._queue.put(("devices", devs))
            except ToolError as exc:
                self._queue.put(("devices_error", str(exc)))
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("devices_error", f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=worker, name="nsp-nrobuilder-mtp-list", daemon=True).start()

    def _on_devices(self, devs: list[mtp_mod.MtpDevice]) -> None:
        self.devices = devs
        names = [d.name for d in devs]
        self.cmb_device.configure(values=names, state="readonly" if names else "disabled")
        prev = self.var_device.get()
        if names:
            if prev not in names:
                chosen = next((d for d in devs if d.is_switch_like), devs[0])
                self.var_device.set(chosen.name)
            self._update_storage_text()
            self._log("Найдены MTP-устройства: " + ", ".join(names))
            if self._explore_auto_pending:
                self._explore_auto_pending = False
                self._explore_refresh(create_if_missing=self._explore_auto_create)
            elif self.notebook.index(self.notebook.select()) == 1 and not self._explore_loaded:
                self._explore_refresh()
        else:
            self.var_device.set("")
            self.var_storages.set(
                "MTP-устройства не найдены. Запустите на Switch DBI → «Run MTP responder» и подключите USB-кабель."
            )
            self._explore_auto_pending = False
            self._log("MTP-устройства не найдены.")

    def _current_device(self) -> mtp_mod.MtpDevice | None:
        name = self.var_device.get()
        for d in self.devices:
            if d.name == name:
                return d
        return None

    def _on_device_selected(self) -> None:
        self._update_storage_text()
        self._explore_loaded = False

    def _update_storage_text(self) -> None:
        dev = self._current_device()
        if dev is None:
            self.var_storages.set("Устройство не выбрано.")
            return
        if not dev.storages:
            self.var_storages.set(f"{dev.name}: хранилища не видны (проверьте MTP-режим DBI).")
            return
        parts = []
        for s in dev.storages:
            free = f", свободно {human_size(s.free_bytes)}" if s.free_bytes is not None else ""
            parts.append(f"{s.display_name} [{s.kind}{free}]")
        self.var_storages.set(f"{dev.name}: " + "; ".join(parts))

    def _on_tab_changed(self, _event=None) -> None:
        try:
            if self.notebook.index(self.notebook.select()) != 1:
                return
        except tk.TclError:
            return
        if self._busy or self._explore_loaded or not self.var_device.get():
            return
        self._explore_auto_pending = False
        self._explore_refresh()

    def _require_device_for_action(self) -> str | None:
        if not self.var_device.get():
            messagebox.showwarning(
                "MTP",
                "Switch не найден. Запустите на консоли DBI → «Run MTP responder» и нажмите «Обновить».",
                parent=self,
            )
            return None
        return self.var_device.get()

    # ---- browse

    def _browse_nsp(self) -> None:
        init = str(Path(self.var_nsp.get()).parent) if self.var_nsp.get().strip() else str(DEFAULT_OUT_DIR)
        p = filedialog.askopenfilename(
            parent=self, title="Выберите NSP", initialdir=init,
            filetypes=[("NSP", "*.nsp"), ("Все файлы", "*.*")],
        )
        if p:
            self.var_nsp.set(p)

    def _browse_tree(self) -> None:
        init = self.var_tree.get().strip()
        if init and not Path(init).is_dir():
            init = str(Path(init).parent)
        p = filedialog.askdirectory(parent=self, title="Выберите папку switch/ или SD-дерево", initialdir=init or None)
        if p:
            self.var_tree.set(p)

    # ---- install

    def _start_install(self) -> None:
        if self._busy:
            return
        nsp = self.var_nsp.get().strip().strip('"')
        if not nsp:
            messagebox.showwarning("MTP", "Укажите файл NSP для установки.", parent=self)
            return
        if not Path(nsp).is_file():
            messagebox.showerror("MTP", f"Файл NSP не найден:\n{nsp}", parent=self)
            return
        if not self._require_device_for_action():
            return
        device_name = self.var_device.get()
        target = self.var_target.get()
        self._set_busy(True)
        self.var_progress.set(0.0)
        where = "SD Card install" if target == "sd" else "NAND install"
        self.var_status.set(f"Отправка {Path(nsp).name} в DBI ({where})…")
        self._log(f"Отправка {Path(nsp).name} ({human_size(Path(nsp).stat().st_size)}) → {device_name} / {where}")

        def worker() -> None:
            try:
                with mtp_mod.MtpSession(log=lambda m: self._queue.put(("log", m))) as ses:
                    status, detail = ses.install_nsp(nsp, device_name=device_name, target=target)
                self._queue.put(("install_done", status, detail))
            except ToolError as exc:
                self._queue.put(("error", str(exc)))
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("error", f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=worker, name="nsp-nrobuilder-mtp-install", daemon=True).start()

    def _on_install_done(self, status: str, detail: str) -> None:
        self._set_busy(False)
        self.var_progress.set(1.0)
        self.var_status.set("Файл передан в DBI")
        self._log(f"Статус: {status} — {detail}")
        msg = (
            "NSP передан в DBI.\n\n"
            "Установка выполняется на Switch. Следите за экраном консоли и не отключайте кабель "
            "до сообщения об успешной установке.\n\n"
            f"({detail})"
        )
        messagebox.showinfo("Передано в DBI", msg, parent=self)

    # ---- copy SD

    def _start_copy_sd(self) -> None:
        if self._busy:
            return
        raw = self.var_tree.get().strip().strip('"')
        if not raw:
            messagebox.showwarning("MTP", "Укажите папку switch/ или SD-дерево для копирования на SD.", parent=self)
            return
        p = Path(raw)
        if not p.is_dir():
            messagebox.showerror("MTP", f"Папка не найдена:\n{p}", parent=self)
            return
        try:
            local_root, prefix = mtp_mod.resolve_sd_copy_source(p)
        except ToolError as exc:
            messagebox.showerror("MTP", str(exc), parent=self)
            return
        device_name = self._require_device_for_action()
        if not device_name:
            return
        skip = bool(self.var_skip.get())
        where = prefix.strip("/") or "(корень SD)"
        self._set_busy(True)
        self.var_progress.set(0.0)
        self.var_status.set("Копирование данных на SD…")
        self._log(f"Копирование {local_root} → {device_name} / SD Card / {where} (пофайлово)")

        def progress(done: int, total: int, name: str) -> None:
            self._queue.put(("copy_progress", done, total, name))

        def worker() -> None:
            try:
                with mtp_mod.MtpSession(log=lambda m: self._queue.put(("log", m))) as ses:
                    stats = ses.copy_sd_tree(
                        local_root, device_name=device_name, remote_prefix=prefix,
                        skip_same_size=skip, progress=progress,
                    )
                self._queue.put(("copy_done", stats))
            except ToolError as exc:
                self._queue.put(("error", str(exc)))
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("error", f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=worker, name="nsp-nrobuilder-mtp-copy", daemon=True).start()

    def _on_copy_done(self, stats: dict) -> None:
        self._set_busy(False)
        self.var_progress.set(1.0)
        self._explore_loaded = False
        msg = (
            f"Копирование завершено: файлов {stats['total']}, скопировано {stats['copied']}, "
            f"пропущено (уже были с тем же размером) {stats['skipped']}."
        )
        self.var_status.set(msg)
        self._log(msg)
        messagebox.showinfo(
            "Данные на SD",
            msg + "\n\nТеперь можно запустить игру из меню Switch (NSP должен быть установлен).",
            parent=self,
        )
        try:
            on_explorer = self.notebook.index(self.notebook.select()) == 1
        except tk.TclError:
            on_explorer = False
        if on_explorer:
            self._explore_refresh()

    # ---- RomFS Explorer

    def _populate_explorer(self, entries: list[mtp_mod.MtpEntry]) -> None:
        self._explore_entries = list(entries)
        self._explore_by_iid = {}
        try:
            for iid in self.tree_explore.get_children():
                self.tree_explore.delete(iid)
        except tk.TclError:
            return
        for idx, entry in enumerate(entries):
            iid = f"e{idx}"
            self._explore_by_iid[iid] = entry
            size_text = "" if entry.is_dir else (human_size(entry.size) if entry.size is not None else "?")
            name_text = entry.name + ("/" if entry.is_dir else "")
            self.tree_explore.insert(
                "", "end", iid=iid,
                values=(name_text, "папка" if entry.is_dir else "файл", size_text),
            )

    def _explore_selected_entries(self) -> list[mtp_mod.MtpEntry]:
        result: list[mtp_mod.MtpEntry] = []
        for iid in self.tree_explore.selection():
            entry = self._explore_by_iid.get(iid)
            if entry is not None:
                result.append(entry)
        return result

    def _explore_set_and_open(self, path: str, *, create_if_missing: bool = False) -> None:
        try:
            norm = normalize_sd_rel_path(path, allow_empty=True)
        except ToolError as exc:
            messagebox.showerror("RomFS Explorer", str(exc), parent=self)
            return
        self.var_explore_path.set(norm)
        self._explore_refresh(create_if_missing=create_if_missing)

    def _explore_open(self) -> None:
        if self._busy:
            return
        self._explore_set_and_open(self.var_explore_path.get(), create_if_missing=False)

    def _explore_up(self) -> None:
        if self._busy or not self._explore_rel:
            return
        parent = self._explore_rel.rsplit("/", 1)[0] if "/" in self._explore_rel else ""
        self.var_explore_path.set(parent)
        self._explore_refresh()

    def _explore_goto_layeredfs(self) -> None:
        if self._busy:
            return
        try:
            tid = normalize_title_id(self.var_explore_tid.get())
            rel = layeredfs_romfs_rel(tid)
        except ToolError as exc:
            messagebox.showerror("RomFS Explorer", str(exc), parent=self)
            return
        self.var_explore_tid.set(tid)
        self._explore_set_and_open(rel, create_if_missing=True)

    def _explore_goto_switch(self) -> None:
        if self._busy:
            return
        try:
            target = normalize_switch_target(self.var_explore_target.get())
            rel = switch_game_rel(target)
        except ToolError as exc:
            messagebox.showerror("RomFS Explorer", str(exc), parent=self)
            return
        self.var_explore_target.set(target)
        self._explore_set_and_open(rel, create_if_missing=False)

    def _explore_goto_payload(self) -> None:
        if self._busy:
            return
        try:
            tid = normalize_title_id(self.var_explore_tid.get())
            target = normalize_switch_target(self.var_explore_target.get())
            rel = layeredfs_payload_rel(tid, target)
        except ToolError as exc:
            messagebox.showerror(
                "RomFS Explorer",
                str(exc) + "\n\nНужны Title ID установленной игры и папка игры на SD.",
                parent=self,
            )
            return
        self.var_explore_tid.set(tid)
        self.var_explore_target.set(target)
        self._explore_set_and_open(rel, create_if_missing=True)

    def _explore_refresh(self, *, create_if_missing: bool = False) -> None:
        if self._busy:
            return
        try:
            path = normalize_sd_rel_path(self.var_explore_path.get(), allow_empty=True)
        except ToolError as exc:
            messagebox.showerror("RomFS Explorer", str(exc), parent=self)
            return
        device_name = self._require_device_for_action()
        if not device_name:
            return
        self.var_explore_path.set(path)
        self._set_busy(True)
        self.var_progress.set(0.0)
        self.var_status.set(f"Чтение SD:/{path}…")

        def worker() -> None:
            try:
                with mtp_mod.MtpSession(log=lambda m: self._queue.put(("log", m))) as ses:
                    if create_if_missing and path:
                        ses.create_dir(path, exist_ok=True, device_name=device_name)
                    entries = ses.list_dir(path, device_name=device_name)
                self._queue.put(("explore_listed", path, entries, None))
            except ToolError as exc:
                self._queue.put(("error", str(exc)))
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("error", f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=worker, name="nsp-explorer-list", daemon=True).start()

    def _on_explore_listed(self, path: str, entries: list[mtp_mod.MtpEntry], summary: str | None) -> None:
        self._set_busy(False)
        self._explore_rel = path
        self._explore_loaded = True
        self.var_explore_path.set(path)
        self._populate_explorer(entries)
        folders = sum(1 for e in entries if e.is_dir)
        files = len(entries) - folders
        msg = summary or f"SD:/{path}: папок {folders}, файлов {files}"
        self.var_status.set(msg)
        if summary:
            self._log(summary)

    def _explore_double_click(self, _event=None) -> None:
        selection = self.tree_explore.selection()
        if not selection:
            return
        entry = self._explore_by_iid.get(selection[0])
        if entry is not None and entry.is_dir:
            self._explore_set_and_open(entry.rel_path)

    def _explore_upload_files(self) -> None:
        if self._busy:
            return
        if not self._explore_loaded:
            messagebox.showwarning("RomFS Explorer", "Сначала откройте папку на SD-карте.", parent=self)
            return
        paths = filedialog.askopenfilenames(parent=self, title="Выберите файл(ы) для загрузки на Switch")
        if not paths:
            return
        device_name = self._require_device_for_action()
        if not device_name:
            return
        target = self._explore_rel
        files = [Path(p) for p in paths]
        self._set_busy(True)
        self.var_progress.set(0.0)
        self.var_status.set(f"Загрузка файлов в SD:/{target}…")
        self._log(f"Загрузка на SD:/{target}: " + ", ".join(f.name for f in files))

        def worker() -> None:
            try:
                with mtp_mod.MtpSession(log=lambda m: self._queue.put(("log", m))) as ses:
                    for i, fp in enumerate(files, start=1):
                        self._queue.put(("explore_progress", i - 1, len(files), fp.name))
                        status, detail = ses.send_file(
                            fp, device_name=device_name, kind="SD_CARD", rel_dir=target,
                            name=fp.name, overwrite=True, verify=True,
                        )
                        self._queue.put(("log", f"  {fp.name}: {status} ({detail})"))
                        self._queue.put(("explore_progress", i, len(files), fp.name))
                    entries = ses.list_dir(target, device_name=device_name)
                self._queue.put((
                    "explore_listed", target, entries,
                    f"Загружено файлов: {len(files)} → SD:/{target}",
                ))
            except ToolError as exc:
                self._queue.put(("error", str(exc)))
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("error", f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=worker, name="nsp-explorer-upload-files", daemon=True).start()

    def _explore_upload_dir(self) -> None:
        if self._busy:
            return
        if not self._explore_loaded:
            messagebox.showwarning("RomFS Explorer", "Сначала откройте папку на SD-карте.", parent=self)
            return
        src = filedialog.askdirectory(parent=self, title="Выберите локальную папку для загрузки на Switch")
        if not src:
            return
        device_name = self._require_device_for_action()
        if not device_name:
            return
        target = self._explore_rel
        local = Path(src)
        self._set_busy(True)
        self.var_progress.set(0.0)
        self.var_status.set(f"Загрузка папки в SD:/{target}…")
        self._log(f"Загрузка папки {local} → SD:/{target}")

        def progress(done: int, total: int, name: str) -> None:
            self._queue.put(("explore_progress", done, total, name))

        def worker() -> None:
            try:
                with mtp_mod.MtpSession(log=lambda m: self._queue.put(("log", m))) as ses:
                    stats = ses.copy_sd_tree(
                        local, device_name=device_name, remote_prefix=target,
                        skip_same_size=False, progress=progress,
                    )
                    entries = ses.list_dir(target, device_name=device_name)
                summary = f"Загружено файлов: {stats['copied']} → SD:/{target}"
                self._queue.put(("explore_listed", target, entries, summary))
            except ToolError as exc:
                self._queue.put(("error", str(exc)))
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("error", f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=worker, name="nsp-explorer-upload-dir", daemon=True).start()

    def _explore_mkdir(self) -> None:
        if self._busy:
            return
        if not self._explore_loaded:
            messagebox.showwarning("RomFS Explorer", "Сначала откройте папку на SD-карте.", parent=self)
            return
        target = self._explore_rel
        name = simpledialog.askstring(
            "RomFS Explorer",
            f"Имя новой папки внутри SD:/{target}\n(можно указать вложенный путь, например payload/switch/clx):",
            parent=self,
        )
        if not name or not name.strip():
            return
        raw = name.strip()
        try:
            if raw.startswith(("/", "\\")) or raw.lower().startswith("sdmc:"):
                rel = normalize_sd_rel_path(raw)
            else:
                rel = join_sd_path(target, normalize_sd_rel_path(raw))
        except ToolError as exc:
            messagebox.showerror("RomFS Explorer", str(exc), parent=self)
            return
        device_name = self._require_device_for_action()
        if not device_name:
            return
        self._set_busy(True)
        self.var_status.set(f"Создание папки SD:/{rel}…")

        def worker() -> None:
            try:
                with mtp_mod.MtpSession(log=lambda m: self._queue.put(("log", m))) as ses:
                    created = ses.create_dir(rel, exist_ok=False, device_name=device_name)
                    entries = ses.list_dir(target, device_name=device_name)
                self._queue.put(("explore_listed", target, entries, f"Создана папка: SD:/{created}"))
            except ToolError as exc:
                self._queue.put(("error", str(exc)))
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("error", f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=worker, name="nsp-explorer-mkdir", daemon=True).start()

    def _explore_delete(self) -> None:
        if self._busy:
            return
        entries = self._explore_selected_entries()
        if not entries:
            messagebox.showinfo("RomFS Explorer", "Выберите файл или папку в списке.", parent=self)
            return
        device_name = self._require_device_for_action()
        if not device_name:
            return
        target = self._explore_rel
        listing = "\n".join(f"  SD:/{e.rel_path}{'/' if e.is_dir else ''}" for e in entries[:12])
        if len(entries) > 12:
            listing += f"\n  … и ещё {len(entries) - 12}"
        warning = ""
        if any(e.rel_path.lower().startswith("atmosphere/contents/") for e in entries):
            warning = (
                "\n\nВнимание: это область LayeredFS. Удаление убирает переопределение; "
                "если файл встроен в установленный NSP, игра снова увидит оригинал из NSP "
                "(сам файл внутри NSP не удаляется)."
            )
        if not messagebox.askyesno(
            "Удаление на SD",
            "Удалить выбранное?\n\n" + listing + warning + "\n\nПапки удаляются со всем содержимым.",
            parent=self,
            icon="warning",
        ):
            return
        rels = [e.rel_path for e in entries]
        self._set_busy(True)
        self.var_progress.set(0.0)
        self.var_status.set("Удаление на SD…")

        def worker() -> None:
            try:
                with mtp_mod.MtpSession(log=lambda m: self._queue.put(("log", m))) as ses:
                    for i, rel in enumerate(rels, start=1):
                        self._queue.put(("explore_progress", i - 1, len(rels), rel))
                        ses.delete_path(rel, recursive=True, device_name=device_name)
                        self._queue.put(("log", f"Удалено: SD:/{rel}"))
                        self._queue.put(("explore_progress", i, len(rels), rel))
                    entries2 = ses.list_dir(target, device_name=device_name)
                self._queue.put(("explore_listed", target, entries2, f"Удалено элементов: {len(rels)}"))
            except ToolError as exc:
                self._queue.put(("error", str(exc)))
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("error", f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=worker, name="nsp-explorer-delete", daemon=True).start()

    def _explore_download(self) -> None:
        if self._busy:
            return
        selected = self._explore_selected_entries()
        files = [e for e in selected if not e.is_dir]
        if not files:
            messagebox.showinfo(
                "RomFS Explorer",
                "Выберите один или несколько файлов в списке (скачивание папок не поддерживается).",
                parent=self,
            )
            return
        dest_dir = filedialog.askdirectory(parent=self, title="Куда скачать выбранные файлы")
        if not dest_dir:
            return
        device_name = self._require_device_for_action()
        if not device_name:
            return
        self._set_busy(True)
        self.var_progress.set(0.0)
        self.var_status.set("Скачивание файлов с SD…")
        self._log(f"Скачивание с SD: " + ", ".join(e.name for e in files))

        def worker() -> None:
            try:
                with mtp_mod.MtpSession(log=lambda m: self._queue.put(("log", m))) as ses:
                    for i, entry in enumerate(files, start=1):
                        self._queue.put(("explore_progress", i - 1, len(files), entry.name))
                        saved = ses.download_file(entry.rel_path, dest_dir, device_name=device_name)
                        self._queue.put(("log", f"Скачано: SD:/{entry.rel_path} → {saved}"))
                        self._queue.put(("explore_progress", i, len(files), entry.name))
                self._queue.put(("explore_op_done", f"Скачано файлов: {len(files)} → {dest_dir}"))
            except ToolError as exc:
                self._queue.put(("error", str(exc)))
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("error", f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=worker, name="nsp-explorer-download", daemon=True).start()

    def _on_explore_op_done(self, message: str) -> None:
        self._set_busy(False)
        self.var_progress.set(1.0)
        self.var_status.set(message)
        self._log(message)
        messagebox.showinfo("RomFS Explorer", message, parent=self)

    # ---- queue

    def _poll(self) -> None:
        if self._closing:
            return
        try:
            while True:
                item = self._queue.get_nowait()
                kind = item[0]
                if kind == "log":
                    self._log(item[1])
                elif kind == "devices":
                    self._on_devices(item[1])
                elif kind == "devices_error":
                    self.var_device.set("")
                    self.cmb_device.configure(values=[], state="disabled")
                    self.var_storages.set("Не удалось получить список MTP-устройств.")
                    self._log("Ошибка поиска устройств: " + item[1])
                elif kind == "copy_progress":
                    done, total, name = item[1], item[2], item[3]
                    try:
                        self.var_progress.set(done / max(total, 1))
                    except Exception:
                        pass
                    self.var_status.set(f"Копирование на SD: {done}/{total} — {name}")
                elif kind == "explore_progress":
                    done, total, name = item[1], item[2], item[3]
                    try:
                        self.var_progress.set(done / max(total, 1))
                    except Exception:
                        pass
                    self.var_status.set(f"Операция с SD: {done}/{total} — {name}")
                elif kind == "explore_listed":
                    self._on_explore_listed(item[1], item[2], item[3])
                elif kind == "explore_op_done":
                    self._on_explore_op_done(item[1])
                elif kind == "install_done":
                    self._on_install_done(item[1], item[2])
                elif kind == "copy_done":
                    self._on_copy_done(item[1])
                elif kind == "error":
                    self._set_busy(False)
                    self.var_status.set("Ошибка MTP")
                    self._log("Ошибка: " + item[1])
                    messagebox.showerror("Ошибка MTP", item[1], parent=self)
        except queue.Empty:
            pass
        try:
            self.after(60, self._poll)
        except tk.TclError:
            pass

    def _on_close(self) -> None:
        if self._busy:
            if not messagebox.askyesno(
                "MTP", "Передача ещё идёт. Закрыть окно? Прерывать передачу не рекомендуется.", parent=self
            ):
                return
        self._closing = True
        try:
            self.destroy()
        except tk.TclError:
            pass


def main() -> int:
    enable_dpi_awareness()
    try:
        app = MainWindow()
    except tk.TclError as exc:
        raise ToolError(f"Не удалось открыть окно графического интерфейса: {exc}") from exc
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# ============================================================================
# \u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0435 \u0433\u043e\u0442\u043e\u0432\u043e\u0433\u043e NSP
# ============================================================================


class PatchDialog(tk.Toplevel):
    def __init__(self, parent: MainWindow, *, initial_nsp: Path | None = None, keys_path: str | None = None) -> None:
        super().__init__(parent)
        self.title("\u0418\u0437\u043c\u0435\u043d\u0438\u0442\u044c NSP (\u0437\u0430\u043c\u0435\u043d\u0430 NRO / \u0444\u0430\u0439\u043b\u043e\u0432)")
        self.transient(parent)
        self.parent_window = parent
        self._queue: queue.Queue = queue.Queue()
        self._closing = False
        self._busy = False
        self._info = None

        self.var_nsp = tk.StringVar(value=str(initial_nsp) if initial_nsp else "")
        self.var_keys = tk.StringVar(value=keys_path or (str(find_keys_file()) if find_keys_file() else ""))
        self.var_replace_nro = tk.StringVar()
        self.var_title = tk.StringVar()
        self.var_publisher = tk.StringVar()
        self.var_version = tk.StringVar()
        self.var_title_id = tk.StringVar()
        self.var_icon = tk.StringVar()
        self.var_output = tk.StringVar(value=str(DEFAULT_OUT_DIR))
        self.var_status = tk.StringVar(value="\u0412\u044b\u0431\u0435\u0440\u0438\u0442\u0435 NSP \u0438 \u0443\u043a\u0430\u0436\u0438\u0442\u0435, \u0447\u0442\u043e \u0437\u0430\u043c\u0435\u043d\u0438\u0442\u044c.")
        self.var_progress = tk.DoubleVar(value=0.0)
        self.var_keep_format = tk.BooleanVar(value=True)
        self.var_compress = tk.BooleanVar(value=True)

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(60, self._poll)
        self.update_idletasks()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w = min(max(self.winfo_reqwidth() + 20, 860), sw - 60)
        h = min(max(self.winfo_reqheight() + 20, 620), sh - 90)
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        self.geometry(f"{w}x{h}+{min(max(0, px + 30), max(0, sw - w - 20))}+{min(max(0, py + 20), max(0, sh - h - 40))}")
        self.minsize(min(780, w), min(560, h))

    def _build_ui(self) -> None:
        outer = ttk.Frame(self, padding=(8, 6))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(5, weight=1)

        ttk.Label(
            outer,
            text=(
                "\u041e\u0442\u043a\u0440\u043e\u0439\u0442\u0435 \u0433\u043e\u0442\u043e\u0432\u044b\u0439 NSP, \u0437\u0430\u043c\u0435\u043d\u0438\u0442\u0435 \u043e\u0441\u043d\u043e\u0432\u043d\u043e\u0439 NRO (\u0438\u043b\u0438 \u0434\u0440\u0443\u0433\u0438\u0435 \u0444\u0430\u0439\u043b\u044b \u0432\u043d\u0443\u0442\u0440\u0438 RomFS), "
                "\u043f\u0440\u0438 \u043d\u0435\u043e\u0431\u0445\u043e\u0434\u0438\u043c\u043e\u0441\u0442\u0438 \u043e\u0431\u043d\u043e\u0432\u0438\u0442\u0435 \u043d\u0430\u0437\u0432\u0430\u043d\u0438\u0435/\u0432\u0435\u0440\u0441\u0438\u044e/\u0438\u043a\u043e\u043d\u043a\u0443 \u0438 \u043f\u0435\u0440\u0435\u0441\u043e\u0431\u0435\u0440\u0438\u0442\u0435 NSP."
            ),
            wraplength=820, foreground=ACCENT, justify="left",
        ).grid(row=0, column=0, sticky="w")

        src = ttk.LabelFrame(outer, text="\u0418\u0441\u0445\u043e\u0434\u043d\u044b\u0439 NSP", padding=6)
        src.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        src.columnconfigure(1, weight=1)
        ttk.Label(src, text="NSP:").grid(row=0, column=0, sticky="w")
        ttk.Entry(src, textvariable=self.var_nsp).grid(row=0, column=1, sticky="ew", padx=(4, 4))
        ttk.Button(src, text="\u0412\u044b\u0431\u0440\u0430\u0442\u044c...", command=self._browse_nsp).grid(row=0, column=2)
        ttk.Button(src, text="\u041f\u0440\u043e\u0447\u0438\u0442\u0430\u0442\u044c", command=self._inspect).grid(row=0, column=3, padx=(4, 0))

        ttk.Label(src, text="prod.keys:").grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(src, textvariable=self.var_keys).grid(row=1, column=1, sticky="ew", padx=(4, 4), pady=(4, 0))
        ttk.Button(src, text="\u0412\u044b\u0431\u0440\u0430\u0442\u044c...", command=self._browse_keys).grid(row=1, column=2, pady=(4, 0))

        self.lbl_info = ttk.Label(src, text="NSP \u043d\u0435 \u0437\u0430\u0433\u0440\u0443\u0436\u0435\u043d.", foreground=MUTED, justify="left")
        self.lbl_info.grid(row=2, column=0, columnspan=4, sticky="w", pady=(4, 0))

        repl = ttk.LabelFrame(outer, text="\u0427\u0442\u043e \u0437\u0430\u043c\u0435\u043d\u0438\u0442\u044c", padding=6)
        repl.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        repl.columnconfigure(1, weight=1)
        ttk.Label(repl, text="\u041d\u043e\u0432\u044b\u0439 \u043e\u0441\u043d\u043e\u0432\u043d\u043e\u0439 NRO:").grid(row=0, column=0, sticky="w")
        ttk.Entry(repl, textvariable=self.var_replace_nro).grid(row=0, column=1, sticky="ew", padx=(4, 4))
        ttk.Button(repl, text="\u0412\u044b\u0431\u0440\u0430\u0442\u044c...", command=self._browse_nro).grid(row=0, column=2)
        ttk.Label(repl, text="(\u043c\u043e\u0436\u043d\u043e \u043e\u0441\u0442\u0430\u0432\u0438\u0442\u044c \u043f\u0443\u0441\u0442\u044b\u043c, \u0435\u0441\u043b\u0438 \u043c\u0435\u043d\u044f\u0435\u0442\u0435 \u0442\u043e\u043b\u044c\u043a\u043e \u043c\u0435\u0442\u0430\u0434\u0430\u043d\u043d\u044b\u0435/\u0434\u0440\u0443\u0433\u0438\u0435 \u0444\u0430\u0439\u043b\u044b)", foreground=MUTED).grid(row=1, column=0, columnspan=3, sticky="w")

        files = ttk.LabelFrame(outer, text="\u0414\u043e\u043f\u043e\u043b\u043d\u0438\u0442\u0435\u043b\u044c\u043d\u044b\u0435 \u0444\u0430\u0439\u043b\u044b RomFS (\u043d\u0435\u043e\u0431\u044f\u0437\u0430\u0442\u0435\u043b\u044c\u043d\u043e)", padding=6)
        files.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        files.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(files, columns=("internal", "local"), show="headings", height=4)
        self.tree.heading("internal", text="\u041f\u0443\u0442\u044c \u0432\u043d\u0443\u0442\u0440\u0438 NSP")
        self.tree.heading("local", text="\u041b\u043e\u043a\u0430\u043b\u044c\u043d\u044b\u0439 \u0444\u0430\u0439\u043b")
        self.tree.column("internal", width=360)
        self.tree.column("local", width=360)
        self.tree.grid(row=0, column=0, sticky="ew")
        fbtn = ttk.Frame(files)
        fbtn.grid(row=0, column=1, sticky="ns", padx=(6, 0))
        ttk.Button(fbtn, text="\u0414\u043e\u0431\u0430\u0432\u0438\u0442\u044c \u0437\u0430\u043c\u0435\u043d\u0443...", command=self._add_replacement).pack(fill="x")
        ttk.Button(fbtn, text="\u0423\u0434\u0430\u043b\u0438\u0442\u044c \u043f\u0443\u0442\u044c \u0438\u0437 NSP...", command=self._add_removal).pack(fill="x", pady=(4, 0))
        ttk.Button(fbtn, text="\u0423\u0431\u0440\u0430\u0442\u044c \u0432\u044b\u0431\u0440\u0430\u043dное", command=self._remove_replacement).pack(fill="x", pady=(4, 0))
        ttk.Label(files, text="\u041f\u0440имер пути: romfs/payload/switch/app/config.ini (или payload/switch/...). \u0414ля удаления файла из NSP используйте кнопку «Удалить путь из NSP...»", foreground=MUTED).grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))

        meta = ttk.LabelFrame(outer, text="\u041c\u0435\u0442\u0430\u0434\u0430\u043d\u043d\u044b\u0435 (\u043d\u0435\u043e\u0431\u044f\u0437\u0430\u0442\u0435\u043b\u044c\u043d\u043e)", padding=6)
        meta.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        meta.columnconfigure(1, weight=1)
        meta.columnconfigure(3, weight=1)
        ttk.Label(meta, text="\u041d\u0430\u0437\u0432\u0430\u043d\u0438\u0435:").grid(row=0, column=0, sticky="w")
        ttk.Entry(meta, textvariable=self.var_title).grid(row=0, column=1, sticky="ew", padx=(4, 8))
        ttk.Label(meta, text="\u0418\u0437\u0434\u0430\u0442\u0435\u043b\u044c:").grid(row=0, column=2, sticky="w")
        ttk.Entry(meta, textvariable=self.var_publisher).grid(row=0, column=3, sticky="ew", padx=(4, 0))
        ttk.Label(meta, text="\u0412\u0435\u0440\u0441\u0438\u044f:").grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(meta, textvariable=self.var_version).grid(row=1, column=1, sticky="ew", padx=(4, 8), pady=(4, 0))
        ttk.Label(meta, text="Title ID:").grid(row=1, column=2, sticky="w", pady=(4, 0))
        ttk.Entry(meta, textvariable=self.var_title_id).grid(row=1, column=3, sticky="ew", padx=(4, 0), pady=(4, 0))
        ttk.Label(meta, text="\u0418\u043a\u043e\u043d\u043a\u0430:").grid(row=2, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(meta, textvariable=self.var_icon).grid(row=2, column=1, sticky="ew", padx=(4, 4), pady=(4, 0))
        ttk.Button(meta, text="\u0412\u044b\u0431\u0440\u0430\u0442\u044c...", command=self._browse_icon).grid(row=2, column=2, sticky="w", pady=(4, 0))

        out = ttk.LabelFrame(outer, text="\u0420\u0435\u0437\u0443\u043b\u044c\u0442\u0430\u0442", padding=6)
        out.grid(row=5, column=0, sticky="nsew", pady=(6, 0))
        out.columnconfigure(1, weight=1)
        out.rowconfigure(3, weight=1)
        ttk.Label(out, text="\u041f\u0430\u043f\u043a\u0430 \u0432\u044b\u0432\u043e\u0434\u0430:").grid(row=0, column=0, sticky="w")
        ttk.Entry(out, textvariable=self.var_output).grid(row=0, column=1, sticky="ew", padx=(4, 4))
        ttk.Button(out, text="\u0412\u044b\u0431\u0440\u0430\u0442\u044c...", command=self._browse_output).grid(row=0, column=2)

        fmt = ttk.Frame(out)
        fmt.grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Checkbutton(fmt, text="\u0421\u043e\u0445\u0440\u0430\u043d\u0438\u0442\u044c \u0444\u043e\u0440\u043c\u0430\u0442 \u0438\u0441\u0445\u043e\u0434\u043d\u043e\u0433\u043e NSP (\u0441\u0436\u0430\u0442\u044b\u0439/\u043e\u0431\u044b\u0447\u043d\u044b\u0439)", variable=self.var_keep_format, command=self._sync_format).grid(row=0, column=0, sticky="w")
        self.chk_compress = ttk.Checkbutton(fmt, text="\u0421\u0436\u0430\u0442\u044c (LZ4)", variable=self.var_compress)
        self.chk_compress.grid(row=0, column=1, sticky="w", padx=(12, 0))
        self._sync_format()

        self.progress = ttk.Progressbar(out, variable=self.var_progress, maximum=1.0)
        self.progress.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(6, 2))
        ttk.Label(out, textvariable=self.var_status).grid(row=2, column=0, columnspan=3, sticky="w", pady=(22, 0))
        self.txt_log = ScrolledText(out, height=8, state="disabled", wrap="word", font=("Consolas", 9))
        self.txt_log.grid(row=3, column=0, columnspan=3, sticky="nsew", pady=(24, 0))

        btns = ttk.Frame(outer)
        btns.grid(row=6, column=0, sticky="e", pady=(6, 0))
        self.btn_apply = ttk.Button(btns, text="\u0421\u043e\u0431\u0440\u0430\u0442\u044c \u0438\u0437\u043c\u0435\u043d\u0451\u043d\u043d\u044b\u0439 NSP", command=self._start)
        self.btn_apply.grid(row=0, column=0, padx=(0, 6))
        ttk.Button(btns, text="\u0417\u0430\u043a\u0440\u044b\u0442\u044c", command=self._on_close).grid(row=0, column=1)

    def _log(self, msg: str) -> None:
        if self._closing:
            return
        try:
            self.txt_log.configure(state="normal")
            self.txt_log.insert("end", msg.rstrip() + "\n")
            self.txt_log.see("end")
            self.txt_log.configure(state="disabled")
        except tk.TclError:
            pass

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        try:
            self.btn_apply.configure(state="disabled" if busy else "normal")
        except tk.TclError:
            pass

    def _browse_nsp(self) -> None:
        p = filedialog.askopenfilename(parent=self, title="\u0412\u044b\u0431\u0435\u0440\u0438\u0442\u0435 NSP", filetypes=[("NSP", "*.nsp"), ("\u0412\u0441\u0435 \u0444\u0430\u0439\u043b\u044b", "*.*")])
        if p:
            self.var_nsp.set(p)
            # auto-inspect when keys are available
            keys = self.var_keys.get().strip().strip('"')
            if keys and Path(keys).exists():
                self._inspect()

    def _browse_keys(self) -> None:
        p = filedialog.askopenfilename(parent=self, title="\u0412\u044b\u0431\u0435\u0440\u0438\u0442\u0435 prod.keys", filetypes=[("Keys", "*.keys *.dat *.txt"), ("\u0412\u0441\u0435 \u0444\u0430\u0439\u043b\u044b", "*.*")])
        if p:
            self.var_keys.set(p)

    def _browse_nro(self) -> None:
        p = filedialog.askopenfilename(parent=self, title="\u0412\u044b\u0431\u0435\u0440\u0438\u0442\u0435 \u043d\u043e\u0432\u044b\u0439 NRO", filetypes=[("NRO", "*.nro"), ("\u0412\u0441\u0435 \u0444\u0430\u0439\u043b\u044b", "*.*")])
        if p:
            self.var_replace_nro.set(p)

    def _browse_icon(self) -> None:
        p = filedialog.askopenfilename(parent=self, title="\u0412\u044b\u0431\u0435\u0440\u0438\u0442\u0435 \u0438\u043a\u043e\u043d\u043a\u0443", filetypes=[("\u0418\u0437\u043e\u0431\u0440\u0430\u0436\u0435\u043d\u0438\u044f", "*.png *.jpg *.jpeg *.bmp *.webp"), ("\u0412\u0441\u0435 \u0444\u0430\u0439\u043b\u044b", "*.*")])
        if p:
            self.var_icon.set(p)

    def _browse_output(self) -> None:
        p = filedialog.askdirectory(parent=self, title="\u041f\u0430\u043f\u043a\u0430 \u0434\u043b\u044f \u0440\u0435\u0437\u0443\u043b\u044c\u0442\u0430\u0442\u0430")
        if p:
            self.var_output.set(p)

    def _sync_format(self) -> None:
        state = "disabled" if self.var_keep_format.get() else "normal"
        try:
            self.chk_compress.configure(state=state)
        except tk.TclError:
            pass

    def _add_replacement(self) -> None:
        local = filedialog.askopenfilename(parent=self, title="\u041b\u043e\u043a\u0430\u043b\u044c\u043d\u044b\u0439 \u0444\u0430\u0439\u043b \u0434\u043b\u044f \u0437\u0430\u043c\u0435\u043d\u044b/\u0434\u043e\u0431\u0430\u0432\u043b\u0435\u043d\u0438\u044f")
        if not local:
            return
        suggested = "romfs/payload/switch/"
        if self._info and self._info.main_nro_internal:
            suggested = Path(self._info.main_nro_internal).parent.as_posix() + "/"
        internal = simple_prompt(self, "\u041f\u0443\u0442\u044c \u0432\u043d\u0443\u0442\u0440\u0438 NSP", "\u041a\u0443\u0434\u0430 \u043f\u043e\u043b\u043e\u0436\u0438\u0442\u044c \u0444\u0430\u0439\u043b \u0432\u043d\u0443\u0442\u0440\u0438 NSP (\u043e\u0442\u043d\u043e\u0441\u0438\u0442\u0435\u043b\u044c\u043d\u043e \u043a\u043e\u0440\u043d\u044f NSP):", initial=suggested + Path(local).name)
        if not internal:
            return
        self.tree.insert("", "end", values=(internal.strip(), local))

    def _add_removal(self) -> None:
        suggested = "romfs/"
        if self._info and self._info.main_nro_internal:
            suggested = self._info.main_nro_internal
        internal = simple_prompt(
            self,
            "\u0423\u0434\u0430\u043b\u0438\u0442\u044c \u0438\u0437 NSP",
            "\u041f\u0443\u0442\u044c \u0432\u043d\u0443\u0442\u0440\u0438 NSP, \u043a\u043e\u0442\u043e\u0440\u044b\u0439 \u043d\u0443\u0436\u043d\u043e \u0443\u0434\u0430\u043b\u0438\u0442\u044c (\u043e\u0442\u043d\u043e\u0441\u0438\u0442\u0435\u043b\u044c\u043d\u043e \u043a\u043e\u0440\u043d\u044f NSP, \u043d\u0430\u043f\u0440. romfs/payload/switch/app/old.bin):",
            initial=suggested,
        )
        if not internal:
            return
        self.tree.insert("", "end", values=(internal.strip(), "[\u0443\u0434\u0430\u043b\u0438\u0442\u044c]"))

    def _remove_replacement(self) -> None:
        for item in self.tree.selection():
            self.tree.delete(item)

    def _inspect(self) -> None:
        nsp = self.var_nsp.get().strip().strip('"')
        if not nsp:
            messagebox.showwarning("NSP", "\u0412\u044b\u0431\u0435\u0440\u0438\u0442\u0435 NSP.", parent=self)
            return
        keys = self.var_keys.get().strip().strip('"') or None
        self._set_busy(True)
        self.var_status.set("\u0427\u0442\u0435\u043d\u0438\u0435 NSP...")
        self._log(f"\u0427\u0442\u0435\u043d\u0438\u0435: {nsp}")

        def worker() -> None:
            try:
                info = inspect_nsp(Path(nsp), keys_path=Path(keys) if keys else None)
                self._queue.put(("info", info))
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("error", str(exc)))

        threading.Thread(target=worker, name="nsp-nrobuilder-inspect", daemon=True).start()

    def _start(self) -> None:
        if self._busy:
            return
        nsp = self.var_nsp.get().strip().strip('"')
        if not nsp:
            messagebox.showwarning("NSP", "\u0412\u044b\u0431\u0435\u0440\u0438\u0442\u0435 \u0438\u0441\u0445\u043e\u0434\u043d\u044b\u0439 NSP.", parent=self)
            return
        keys = self.var_keys.get().strip().strip('"') or None
        repl_nro = self.var_replace_nro.get().strip().strip('"') or None
        replacements = []
        removals = []
        for item in self.tree.get_children():
            internal, local = self.tree.item(item, "values")
            internal_s = str(internal).strip()
            local_s = str(local).strip()
            if not internal_s:
                continue
            if local_s == "[\u0443\u0434\u0430\u043b\u0438\u0442\u044c]":
                removals.append(internal_s)
            elif local_s:
                replacements.append((internal_s, Path(local_s)))
        if not repl_nro and not replacements and not removals and not any([self.var_title.get().strip(), self.var_publisher.get().strip(), self.var_version.get().strip(), self.var_title_id.get().strip(), self.var_icon.get().strip()]):
            if not messagebox.askyesno("NSP", "\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u044f \u043d\u0435 \u0437\u0430\u0434\u0430\u043d\u044b. \u041f\u0435\u0440\u0435\u0441\u043e\u0431\u0440\u0430\u0442\u044c NSP \u0431\u0435\u0437 \u0438\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0439?", parent=self):
                return
        compress_lz = None
        if not self.var_keep_format.get():
            compress_lz = bool(self.var_compress.get())
        opts = PatchOptions(
            nsp_path=Path(nsp),
            output_dir=Path(self.var_output.get().strip().strip('"') or str(DEFAULT_OUT_DIR)),
            keys_path=Path(keys) if keys else None,
            replace_nro=Path(repl_nro) if repl_nro else None,
            replacements=replacements,
            remove_files=removals,
            title=self.var_title.get().strip() or None,
            publisher=self.var_publisher.get().strip() or None,
            version=self.var_version.get().strip() or None,
            title_id=self.var_title_id.get().strip() or None,
            icon_path=Path(self.var_icon.get().strip().strip('"')) if self.var_icon.get().strip() else None,
            compress_lz=compress_lz,
        )
        self._set_busy(True)
        self.var_progress.set(0.0)
        self.var_status.set("\u041f\u0435\u0440\u0435\u0441\u0431\u043e\u0440\u043a\u0430 NSP...")
        self._log("\n" + "-" * 60)

        def worker() -> None:
            try:
                res = patch_nsp(opts, log=lambda m: self._queue.put(("log", m)), progress=lambda f, m: self._queue.put(("progress", f, m)))
                self._queue.put(("done", res))
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("error", str(exc)))

        threading.Thread(target=worker, name="nsp-nrobuilder-patch", daemon=True).start()

    def _poll(self) -> None:
        if self._closing:
            return
        try:
            while True:
                item = self._queue.get_nowait()
                kind = item[0]
                if kind == "log":
                    self._log(item[1])
                elif kind == "progress":
                    self.var_progress.set(max(0.0, min(1.0, float(item[1]))))
                    self.var_status.set(str(item[2]))
                elif kind == "info":
                    self._on_info(item[1])
                elif kind == "done":
                    self._on_done(item[1])
                elif kind == "error":
                    self._set_busy(False)
                    self.var_status.set("\u041e\u0448\u0438\u0431\u043a\u0430")
                    self._log("\u041e\u0448\u0438\u0431\u043a\u0430: " + str(item[1]))
                    messagebox.showerror("\u041e\u0448\u0438\u0431\u043a\u0430", str(item[1]), parent=self)
        except queue.Empty:
            pass
        try:
            self.after(60, self._poll)
        except tk.TclError:
            pass

    def _on_info(self, info) -> None:
        self._set_busy(False)
        self._info = info
        self.var_status.set("NSP \u043f\u0440\u043e\u0447\u0438\u0442\u0430\u043d.")
        self.var_title.set(info.title or "")
        self.var_publisher.set(info.publisher or "")
        self.var_version.set(info.version or "")
        self.var_title_id.set(info.title_id.upper() or "")
        self.var_compress.set(bool(info.is_lz))
        mode = "\u0441\u0436\u0430\u0442\u044b\u0439 (LZ4)" if info.is_lz else "\u043e\u0431\u044b\u0447\u043d\u044b\u0439"
        payload = "\u0435\u0441\u0442\u044c" if info.has_payload else "\u043d\u0435\u0442 (\u043f\u043e\u0445\u043e\u0436\u0435 \u043d\u0430 \u0444\u043e\u0440\u0432\u0430\u0440\u0434\u0435\u0440)"
        main = info.main_nro_internal or "(\u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d)"
        self.lbl_info.configure(text=f"Title ID: {info.title_id.upper()} | \u0432\u0435\u0440\u0441\u0438\u044f: {info.version} | \u0444\u043e\u0440\u043c\u0430\u0442: {mode} | payload: {payload}\n\u041e\u0441\u043d\u043e\u0432\u043d\u043e\u0439 NRO: {main}", foreground="#333333")
        self._log(f"Title ID: {info.title_id.upper()}")
        self._log(f"\u041d\u0430\u0437\u0432\u0430\u043d\u0438\u0435: {info.title} | \u0438\u0437\u0434\u0430\u0442\u0435\u043b\u044c: {info.publisher} | \u0432\u0435\u0440\u0441\u0438\u044f: {info.version}")
        self._log(f"\u0424\u043e\u0440\u043c\u0430\u0442: {mode}; payload: {payload}")
        self._log(f"\u041e\u0441\u043d\u043e\u0432\u043d\u043e\u0439 NRO \u0432\u043d\u0443\u0442\u0440\u0438 NSP: {main}")
        try:
            shutil.rmtree(info.extracted_dir.parent, ignore_errors=True)
        except Exception:
            pass

    def _on_done(self, res) -> None:
        self._set_busy(False)
        self.var_progress.set(1.0)
        self.var_status.set("\u0413\u043e\u0442\u043e\u0432\u043e: " + res.nsp_path.name)
        self._log(f"\u0413\u043e\u0442\u043e\u0432\u043e: {res.nsp_path}")
        messagebox.showinfo("\u0413\u043e\u0442\u043e\u0432\u043e", f"NSP \u0441\u043e\u0431\u0440\u0430\u043d:\n{res.nsp_path}\n\nTitle ID: {res.title_id.upper()}\n\u0424\u043e\u0440\u043c\u0430\u0442: {'LZ4' if res.is_lz else '\u043e\u0431\u044b\u0447\u043d\u044b\u0439'}", parent=self)

    def _on_close(self) -> None:
        if self._busy:
            if not messagebox.askyesno("NSP", "\u0418\u0434\u0451\u0442 \u043e\u043f\u0435\u0440\u0430\u0446\u0438\u044f. \u0417\u0430\u043a\u0440\u044b\u0442\u044c \u043e\u043a\u043d\u043e?", parent=self):
                return
        self._closing = True
        try:
            self.destroy()
        except tk.TclError:
            pass


def simple_prompt(parent: tk.Toplevel | tk.Tk, title: str, label: str, *, initial: str = "") -> str | None:
    dlg = tk.Toplevel(parent)
    dlg.title(title)
    dlg.transient(parent)
    dlg.grab_set()
    var = tk.StringVar(value=initial)
    out: dict[str, str | None] = {"value": None}

    frm = ttk.Frame(dlg, padding=10)
    frm.pack(fill="both", expand=True)
    ttk.Label(frm, text=label, wraplength=520, justify="left").pack(anchor="w")
    e = ttk.Entry(frm, textvariable=var, width=72)
    e.pack(fill="x", pady=(6, 8))
    e.focus_set()
    e.selection_range(0, "end")

    btns = ttk.Frame(frm)
    btns.pack(anchor="e")

    def ok() -> None:
        out["value"] = var.get().strip()
        dlg.destroy()

    def cancel() -> None:
        out["value"] = None
        dlg.destroy()

    ttk.Button(btns, text="OK", command=ok).pack(side="left")
    ttk.Button(btns, text="\u041e\u0442\u043c\u0435\u043d\u0430", command=cancel).pack(side="left", padx=(6, 0))
    dlg.bind("<Return>", lambda e: ok())
    dlg.bind("<Escape>", lambda e: cancel())
    dlg.update_idletasks()
    x = parent.winfo_rootx() + 60
    y = parent.winfo_rooty() + 60
    dlg.geometry(f"+{x}+{y}")
    parent.wait_window(dlg)
    return out["value"]


# ============================================================================
# \u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0435 \u043f\u0440\u043e\u0433\u0440\u0430\u043c\u043c\u044b
# ============================================================================


class UpdateDialog(tk.Toplevel):
    def __init__(self, parent: MainWindow) -> None:
        super().__init__(parent)
        self.title("\u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0435 nsp-nrobuilder")
        self.transient(parent)
        self.parent_window = parent
        self._queue: queue.Queue = queue.Queue()
        self._closing = False
        self._busy = False
        self._plan: UpdatePlan | None = None

        self.var_status = tk.StringVar(value="\u041f\u0440\u043e\u0432\u0435\u0440\u043a\u0430 \u043e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0439...")
        self.var_progress = tk.DoubleVar(value=0.0)

        outer = ttk.Frame(self, padding=10)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(2, weight=1)

        ttk.Label(outer, text="\u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0435 \u0447\u0435\u0440\u0435\u0437 GitHub Releases (VadimVF2312/nsp-nrobuilder).", foreground=ACCENT).grid(row=0, column=0, sticky="w")
        ttk.Label(outer, textvariable=self.var_status, justify="left", wraplength=700).grid(row=1, column=0, sticky="w", pady=(8, 6))
        self.txt = ScrolledText(outer, height=14, state="disabled", wrap="word", font=("Consolas", 9))
        self.txt.grid(row=2, column=0, sticky="nsew")
        self.progress = ttk.Progressbar(outer, variable=self.var_progress, maximum=1.0)
        self.progress.grid(row=3, column=0, sticky="ew", pady=(8, 0))

        btns = ttk.Frame(outer)
        btns.grid(row=4, column=0, sticky="e", pady=(8, 0))
        self.btn_check = ttk.Button(btns, text="\u041f\u0440\u043e\u0432\u0435\u0440\u0438\u0442\u044c", command=self._check)
        self.btn_check.grid(row=0, column=0)
        self.btn_apply = ttk.Button(btns, text="\u0421\u043a\u0430\u0447\u0430\u0442\u044c \u0438 \u0443\u0441\u0442\u0430\u043d\u043e\u0432\u0438\u0442\u044c", command=self._apply, state="disabled")
        self.btn_apply.grid(row=0, column=1, padx=(6, 0))
        ttk.Button(btns, text="\u0417\u0430\u043a\u0440\u044b\u0442\u044c", command=self._on_close).grid(row=0, column=2, padx=(6, 0))

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(60, self._poll)
        self.update_idletasks()
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        self.geometry(f"760x460+{px + 60}+{py + 60}")
        self.after(100, self._check)

    def _log(self, msg: str) -> None:
        if self._closing:
            return
        try:
            self.txt.configure(state="normal")
            self.txt.insert("end", msg.rstrip() + "\n")
            self.txt.see("end")
            self.txt.configure(state="disabled")
        except tk.TclError:
            pass

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        try:
            self.btn_check.configure(state=state)
            self.btn_apply.configure(state=("disabled" if busy or not (self._plan and self._plan.update_available) else "normal"))
        except tk.TclError:
            pass

    def _check(self) -> None:
        if self._busy:
            return
        self._set_busy(True)
        self.var_status.set("\u041f\u0440\u043e\u0432\u0435\u0440\u043a\u0430 \u043e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0439...")
        self._log("\u041f\u0440\u043e\u0432\u0435\u0440\u043a\u0430 \u043e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0439 \u043d\u0430 GitHub...")

        def worker() -> None:
            try:
                plan = check_for_updates()
                self._queue.put(("plan", plan))
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("error", str(exc)))

        threading.Thread(target=worker, name="nsp-nrobuilder-update-check", daemon=True).start()

    def _apply(self) -> None:
        if self._busy or not self._plan or not self._plan.update_available:
            return
        self._set_busy(True)
        self.var_status.set("\u0421\u043a\u0430\u0447\u0438\u0432\u0430\u043d\u0438\u0435 \u0438 \u0443\u0441\u0442\u0430\u043d\u043e\u0432\u043a\u0430 \u043e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u044f...")
        self.var_progress.set(0.1)

        def worker() -> None:
            try:
                plan, result = download_and_apply_latest(log=lambda m: self._queue.put(("log", m)))
                self._queue.put(("applied", plan, result))
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("error", str(exc)))

        threading.Thread(target=worker, name="nsp-nrobuilder-update-apply", daemon=True).start()

    def _poll(self) -> None:
        if self._closing:
            return
        try:
            while True:
                item = self._queue.get_nowait()
                kind = item[0]
                if kind == "log":
                    self._log(item[1])
                elif kind == "plan":
                    plan: UpdatePlan = item[1]
                    self._plan = plan
                    self._set_busy(False)
                    if plan.update_available:
                        self.var_status.set(f"\u0414\u043e\u0441\u0442\u0443\u043f\u043d\u0430 \u043d\u043e\u0432\u0430\u044f \u0432\u0435\u0440\u0441\u0438\u044f {plan.latest.version} (\u0443 \u0432\u0430\u0441 {plan.local_version}).")
                        self._log(f"\u0414\u043e\u0441\u0442\u0443\u043f\u043d\u0430 \u043d\u043e\u0432\u0430\u044f \u0432\u0435\u0440\u0441\u0438\u044f: {plan.latest.version} (\u0442\u0435\u043a\u0443\u0449\u0430\u044f {plan.local_version})")
                        if plan.asset:
                            self._log(f"\u041f\u0430\u043a\u0435\u0442: {plan.asset.name} ({human_size(plan.asset.size)})")
                        if plan.latest.body:
                            self._log("\n\u041e\u043f\u0438\u0441\u0430\u043d\u0438\u0435 \u0440\u0435\u043b\u0438\u0437\u0430:\n" + plan.latest.body.strip()[:4000])
                    else:
                        self.var_status.set(f"\u0423\u0441\u0442\u0430\u043d\u043e\u0432\u043b\u0435\u043d\u0430 \u0430\u043a\u0442\u0443\u0430\u043b\u044c\u043d\u0430\u044f \u0432\u0435\u0440\u0441\u0438\u044f ({plan.local_version}).")
                        self._log(f"\u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0439 \u043d\u0435\u0442. \u0422\u0435\u043a\u0443\u0449\u0430\u044f \u0432\u0435\u0440\u0441\u0438\u044f: {plan.local_version}")
                    self._set_busy(False)
                elif kind == "applied":
                    plan, result = item[1], item[2]
                    self._set_busy(False)
                    self.var_progress.set(1.0)
                    if result is None:
                        self.var_status.set(f"\u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0439 \u043d\u0435\u0442 ({plan.local_version}).")
                    else:
                        self.var_status.set(f"\u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0435 \u0443\u0441\u0442\u0430\u043d\u043e\u0432\u043b\u0435\u043d\u043e: {plan.local_version} -> {plan.latest.version}. \u041f\u0435\u0440\u0435\u0437\u0430\u043f\u0443\u0441\u0442\u0438\u0442\u0435 \u043f\u0440\u043e\u0433\u0440\u0430\u043c\u043c\u0443.")
                        self._log(f"\u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u043e \u0444\u0430\u0439\u043b\u043e\u0432: {len(result.updated_files)}; \u0434\u043e\u0431\u0430\u0432\u043b\u0435\u043d\u043e: {len(result.added_files)}")
                        if result.backup_dir:
                            self._log(f"\u0420\u0435\u0437\u0435\u0440\u0432\u043d\u0430\u044f \u043a\u043e\u043f\u0438\u044f: {result.backup_dir}")
                        messagebox.showinfo("\u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0435", f"\u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0435 \u0443\u0441\u0442\u0430\u043d\u043e\u0432\u043b\u0435\u043d\u043e: {plan.local_version} -> {plan.latest.version}\n\n\u041f\u0435\u0440\u0435\u0437\u0430\u043f\u0443\u0441\u0442\u0438\u0442\u0435 nsp-nrobuilder.", parent=self)
                elif kind == "error":
                    self._set_busy(False)
                    self.var_status.set("\u041e\u0448\u0438\u0431\u043a\u0430 \u043e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u044f.")
                    self._log("\u041e\u0448\u0438\u0431\u043a\u0430: " + str(item[1]))
                    messagebox.showerror("\u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0435", str(item[1]), parent=self)
        except queue.Empty:
            pass
        try:
            self.after(60, self._poll)
        except tk.TclError:
            pass

    def _on_close(self) -> None:
        if self._busy:
            if not messagebox.askyesno("\u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0435", "\u0418\u0434\u0451\u0442 \u043e\u043f\u0435\u0440\u0430\u0446\u0438\u044f. \u0417\u0430\u043a\u0440\u044b\u0442\u044c \u043e\u043a\u043d\u043e?", parent=self):
                return
        self._closing = True
        try:
            self.destroy()
        except tk.TclError:
            pass


# ---------------------------------------------------------------------------
# Диалог "Патч" — собрать NSP только с файлами-заменами для уже установленной игры
# ---------------------------------------------------------------------------

class PatchPackDialog(tk.Toplevel):
    def __init__(
        self,
        parent: MainWindow,
        *,
        keys_path: str | None = None,
        default_target: str = "",
        initial_base_nsp: Path | None = None,
        default_title_id: str = "",
    ) -> None:
        super().__init__(parent)
        self.title("Патч — LayeredFS для установленного NSP / патч-NSP")
        self.transient(parent)
        self.parent_window = parent
        self._queue: queue.Queue = queue.Queue()
        self._closing = False
        self._busy = False
        self._items: list[tuple[str, str]] = []  # (local_path, rel_inside_target)
        self._target_hint = default_target
        self._last_result: PatchPackResult | None = None

        self.var_base_nsp = tk.StringVar(value=str(initial_base_nsp) if initial_base_nsp else "")
        self.var_target = tk.StringVar(value=default_target)
        self.var_title = tk.StringVar(value=(f"{default_target} Patch" if default_target else ""))
        self.var_publisher = tk.StringVar(value="nsp-nrobuilder")
        self.var_version = tk.StringVar(value="1.0.0")
        self.var_title_id = tk.StringVar(value=default_title_id or "")
        self.var_next_nro = tk.StringVar(value="")
        self.var_keys = tk.StringVar(value=keys_path or (str(find_keys_file()) if find_keys_file() else ""))
        self.var_output = tk.StringVar(value=str(DEFAULT_OUT_DIR))
        self.var_icon = tk.StringVar()
        self.var_compress = tk.BooleanVar(value=True)
        self.var_keep_plain = tk.BooleanVar(value=False)
        # Основной режим для уже установленного NSP — LayeredFS (без исходного .nsp и ключей).
        self.var_apply_mode = tk.StringVar(value="layeredfs")
        self.var_status = tk.StringVar(value="Добавьте файлы для замены и укажите данные установленной игры.")
        self.var_progress = tk.DoubleVar(value=0.0)

        self._build_ui()
        self._on_mode_changed()
        self.var_apply_mode.trace_add("write", lambda *_a: self._on_mode_changed())
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(60, self._poll)

        self.update_idletasks()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w = min(max(self.winfo_reqwidth() + 20, 960), sw - 60)
        h = min(max(self.winfo_reqheight() + 20, 760), sh - 80)
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        self.geometry(f"{w}x{h}+{min(max(0, px + 30), max(0, sw - w - 20))}+{min(max(0, py + 20), max(0, sh - h - 40))}")
        self.minsize(min(860, w), min(640, h))

    def _build_ui(self) -> None:
        outer = ttk.Frame(self, padding=(8, 6))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(3, weight=1)
        outer.rowconfigure(6, weight=1)

        ttk.Label(
            outer,
            text=(
                "Основной режим — LayeredFS: файлы для установленного NSP кладутся в "
                "SD/atmosphere/contents/<TitleID>/romfs/payload/switch/<папка>/... — исходный .nsp и prod.keys не нужны. "
                "Скопируйте SD-дерево на карту (RomFS Explorer по MTP или картридер) и перезапустите игру. "
                "Запасной вариант — install-over (пересобрать исходный NSP), также доступны отдельные патч-титулы."
            ),
            wraplength=920, foreground=ACCENT, justify="left",
        ).grid(row=0, column=0, sticky="w")

        base = ttk.LabelFrame(outer, text="Исходный NSP", padding=6)
        base.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self.base_frame = base
        base.columnconfigure(1, weight=1)
        ttk.Label(base, text="Исходный .nsp:").grid(row=0, column=0, sticky="w")
        self.entry_base_nsp = ttk.Entry(base, textvariable=self.var_base_nsp)
        self.entry_base_nsp.grid(row=0, column=1, sticky="ew", padx=(4, 4))
        self.btn_browse_base = ttk.Button(base, text="Выбрать...", command=self._browse_base_nsp)
        self.btn_browse_base.grid(row=0, column=2)
        ttk.Label(
            base,
            text="Для LayeredFS не нужен. Нужен только для запасного режима install-over (пересборка того же Title ID).",
            foreground=MUTED,
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))

        tgt = ttk.LabelFrame(outer, text="Игра на SD и режим применения", padding=6)
        tgt.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        tgt.columnconfigure(1, weight=1)
        ttk.Label(tgt, text="Папка в sdmc:/switch/:").grid(row=0, column=0, sticky="w")
        self.entry_target = ttk.Entry(tgt, textvariable=self.var_target)
        self.entry_target.grid(row=0, column=1, sticky="ew", padx=(4, 4))
        self.lbl_target_hint = ttk.Label(tgt, text="например: clx  (или switch/clx)", foreground=MUTED)
        self.lbl_target_hint.grid(row=0, column=2, sticky="w")
        ttk.Label(tgt, text="Запустить NRO (цель):").grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.entry_next_nro = ttk.Entry(tgt, textvariable=self.var_next_nro)
        self.entry_next_nro.grid(row=1, column=1, sticky="ew", padx=(4, 4), pady=(4, 0))
        self.lbl_next_hint = ttk.Label(tgt, text="", foreground=MUTED)
        self.lbl_next_hint.grid(row=1, column=2, sticky="w", pady=(4, 0))

        mode_row = ttk.Frame(tgt)
        mode_row.grid(row=2, column=0, columnspan=3, sticky="w", pady=(6, 0))
        ttk.Label(mode_row, text="Режим:").grid(row=0, column=0, sticky="nw")
        modes = ttk.Frame(mode_row)
        modes.grid(row=0, column=1, sticky="w", padx=(8, 0))
        self.rb_layeredfs = ttk.Radiobutton(
            modes,
            text="LayeredFS — обновить файлы установленного NSP на SD (рекомендуется, без исходного .nsp)",
            variable=self.var_apply_mode,
            value="layeredfs",
        )
        self.rb_layeredfs.grid(row=0, column=0, sticky="w")
        self.rb_install_over = ttk.Radiobutton(
            modes,
            text="install-over — запасной вариант: пересобрать исходный NSP (установится поверх уже установленного)",
            variable=self.var_apply_mode,
            value="install_over",
        )
        self.rb_install_over.grid(row=1, column=0, sticky="w")
        self.rb_overlay = ttk.Radiobutton(
            modes,
            text="Отдельный патч-титул: RomFS-оверлей",
            variable=self.var_apply_mode,
            value="overlay",
        )
        self.rb_overlay.grid(row=2, column=0, sticky="w")
        self.rb_sd_copy = ttk.Radiobutton(
            modes,
            text="Отдельный патч-титул: копировать на SD с заменой при запуске",
            variable=self.var_apply_mode,
            value="sd_copy",
        )
        self.rb_sd_copy.grid(row=3, column=0, sticky="w")

        files_box = ttk.LabelFrame(outer, text="Файлы для замены/добавления (путь — относительно папки игры на SD)", padding=6)
        files_box.grid(row=3, column=0, sticky="nsew", pady=(6, 0))
        files_box.columnconfigure(0, weight=1)
        files_box.rowconfigure(0, weight=1)
        cols = ("local", "rel")
        self.tree = ttk.Treeview(files_box, columns=cols, show="headings", height=7, selectmode="extended")
        self.tree.heading("local", text="Локальный файл/папка")
        self.tree.heading("rel", text="Путь внутри папки игры (относительно sdmc:/switch/<папка>)")
        self.tree.column("local", width=420, anchor="w")
        self.tree.column("rel", width=360, anchor="w")
        ysb = ttk.Scrollbar(files_box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ysb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        fbtns = ttk.Frame(files_box)
        fbtns.grid(row=0, column=2, sticky="ns", padx=(6, 0))
        ttk.Button(fbtns, text="Добавить файл...", command=self._add_file).pack(fill="x")
        ttk.Button(fbtns, text="Добавить папку...", command=self._add_folder).pack(fill="x", pady=(4, 0))
        ttk.Button(fbtns, text="Удалить выбранное", command=self._remove_selected).pack(fill="x", pady=(4, 0))
        ttk.Button(fbtns, text="Очистить", command=self._clear_items).pack(fill="x", pady=(4, 0))
        ttk.Label(
            files_box,
            text=(
                "Для LayeredFS выбранные файлы попадут в atmosphere/contents/<TitleID>/romfs/payload/switch/<папка>/... "
                "(заменяют файлы установленного NSP и добавляют новые). Путь назначения — например: data или game.nro."
            ),
            foreground=MUTED, wraplength=920, justify="left",
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))

        meta = ttk.LabelFrame(outer, text="Метаданные", padding=6)
        meta.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        self.meta_frame = meta
        meta.columnconfigure(1, weight=1)
        meta.columnconfigure(3, weight=1)
        ttk.Label(meta, text="Название:").grid(row=0, column=0, sticky="w")
        self.entry_title = ttk.Entry(meta, textvariable=self.var_title)
        self.entry_title.grid(row=0, column=1, sticky="ew", padx=(4, 8))
        ttk.Label(meta, text="Версия:").grid(row=0, column=2, sticky="w")
        self.entry_version = ttk.Entry(meta, textvariable=self.var_version)
        self.entry_version.grid(row=0, column=3, sticky="ew", padx=(4, 0))
        ttk.Label(meta, text="Издатель:").grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.entry_publisher = ttk.Entry(meta, textvariable=self.var_publisher)
        self.entry_publisher.grid(row=1, column=1, sticky="ew", padx=(4, 8), pady=(4, 0))
        self.lbl_title_id = ttk.Label(meta, text="Title ID:")
        self.lbl_title_id.grid(row=1, column=2, sticky="w", pady=(4, 0))
        self.entry_title_id = ttk.Entry(meta, textvariable=self.var_title_id)
        self.entry_title_id.grid(row=1, column=3, sticky="ew", padx=(4, 0), pady=(4, 0))
        ttk.Label(meta, text="Иконка (опц.):").grid(row=2, column=0, sticky="w", pady=(4, 0))
        icon_row = ttk.Frame(meta)
        icon_row.grid(row=2, column=1, columnspan=3, sticky="ew", pady=(4, 0))
        icon_row.columnconfigure(0, weight=1)
        self.entry_icon = ttk.Entry(icon_row, textvariable=self.var_icon)
        self.entry_icon.grid(row=0, column=0, sticky="ew", padx=(4, 4))
        self.btn_icon = ttk.Button(icon_row, text="Выбрать...", command=self._browse_icon)
        self.btn_icon.grid(row=0, column=1)

        out = ttk.LabelFrame(outer, text="Сборка", padding=6)
        out.grid(row=5, column=0, sticky="ew", pady=(6, 0))
        self.out_frame = out
        out.columnconfigure(1, weight=1)
        self.lbl_keys = ttk.Label(out, text="prod.keys:")
        self.lbl_keys.grid(row=0, column=0, sticky="w")
        kr = ttk.Frame(out)
        kr.grid(row=0, column=1, sticky="ew", padx=(4, 0))
        kr.columnconfigure(0, weight=1)
        self.entry_keys = ttk.Entry(kr, textvariable=self.var_keys)
        self.entry_keys.grid(row=0, column=0, sticky="ew")
        self.btn_keys = ttk.Button(kr, text="Выбрать...", command=self._browse_keys)
        self.btn_keys.grid(row=0, column=1, padx=(4, 0))
        ttk.Label(out, text="Папка вывода:").grid(row=1, column=0, sticky="w", pady=(4, 0))
        orow = ttk.Frame(out)
        orow.grid(row=1, column=1, sticky="ew", padx=(4, 0), pady=(4, 0))
        orow.columnconfigure(0, weight=1)
        self.entry_output = ttk.Entry(orow, textvariable=self.var_output)
        self.entry_output.grid(row=0, column=0, sticky="ew")
        ttk.Button(orow, text="Выбрать...", command=self._browse_output).grid(row=0, column=1, padx=(4, 0))
        opts = ttk.Frame(out)
        opts.grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.chk_compress = ttk.Checkbutton(opts, text="Сжать NSP (LZ4, рекомендуется)", variable=self.var_compress)
        self.chk_compress.pack(side="left")
        self.chk_keep_plain = ttk.Checkbutton(opts, text="Оставить несжатый NSP рядом", variable=self.var_keep_plain)
        self.chk_keep_plain.pack(side="left", padx=(12, 0))

        logf = ttk.LabelFrame(outer, text="Журнал", padding=3)
        logf.grid(row=6, column=0, sticky="nsew", pady=(6, 0))
        logf.columnconfigure(0, weight=1)
        logf.rowconfigure(0, weight=1)
        self.txt_log = ScrolledText(logf, height=7, state="disabled", wrap="word", font=("Consolas", 9))
        self.txt_log.grid(row=0, column=0, sticky="nsew")

        bottom = ttk.Frame(outer)
        bottom.grid(row=7, column=0, sticky="ew", pady=(6, 0))
        bottom.columnconfigure(2, weight=1)
        self.btn_build = ttk.Button(bottom, text="Подготовить LayeredFS (SD)", command=self._start)
        self.btn_build.grid(row=0, column=0, ipadx=8)
        self.btn_explorer = ttk.Button(
            bottom, text="MTP: копировать / RomFS Explorer…", command=self._open_explorer_for_tid
        )
        self.btn_explorer.grid(row=0, column=1, padx=(6, 0))
        ttk.Button(bottom, text="Закрыть", command=self._on_close).grid(row=0, column=3)
        self.progress = ttk.Progressbar(outer, variable=self.var_progress, maximum=1.0)
        self.progress.grid(row=8, column=0, sticky="ew", pady=(4, 0))
        ttk.Label(outer, textvariable=self.var_status, foreground="#333333").grid(row=9, column=0, sticky="w", pady=(2, 0))
        self._log(
            "Основной режим — LayeredFS: укажите Title ID установленной игры (16 hex), папку игры и файлы для замены. "
            "Исходный .nsp и prod.keys не нужны; результат — SD/atmosphere/contents/<TitleID>/romfs/... "
            "для копирования на карту (RomFS Explorer по MTP)."
        )

    def _log(self, msg: str) -> None:
        if self._closing:
            return
        def _append() -> None:
            if self._closing:
                return
            try:
                self.txt_log.configure(state="normal")
                self.txt_log.insert("end", msg + "\n")
                self.txt_log.see("end")
                self.txt_log.configure(state="disabled")
            except tk.TclError:
                pass
        try:
            self.after(0, _append)
        except tk.TclError:
            pass

    def _set_enabled(self, widget: tk.Widget, enabled: bool) -> None:
        try:
            widget.configure(state="normal" if enabled else "disabled")
        except (tk.TclError, AttributeError):
            pass

    def _refresh_tree(self) -> None:
        for i in self.tree.get_children():
            self.tree.delete(i)
        for local, rel in self._items:
            self.tree.insert("", "end", values=(local, rel))

    def _ask_rel(self, default_rel: str) -> str | None:
        dlg = tk.Toplevel(self)
        dlg.title("Путь в папке игры")
        dlg.transient(self)
        dlg.grab_set()
        dlg.resizable(False, False)
        frm = ttk.Frame(dlg, padding=10)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text="Куда положить внутри папки игры?\n(относительный путь, например: game.nro или data/config.ini)", justify="left").pack(anchor="w")
        var = tk.StringVar(value=default_rel)
        entry = ttk.Entry(frm, textvariable=var, width=56)
        entry.pack(fill="x", pady=(8, 8))
        entry.select_range(0, "end")
        entry.focus_set()
        result: dict[str, str | None] = {"value": None}
        def ok(_e=None) -> None:
            result["value"] = var.get()
            dlg.destroy()
        def cancel(_e=None) -> None:
            result["value"] = None
            dlg.destroy()
        btns = ttk.Frame(frm)
        btns.pack(fill="x")
        ttk.Button(btns, text="OK", command=ok).pack(side="right")
        ttk.Button(btns, text="Отмена", command=cancel).pack(side="right", padx=(0, 6))
        dlg.bind("<Return>", ok)
        dlg.bind("<Escape>", cancel)
        dlg.update_idletasks()
        px = self.winfo_rootx()
        py = self.winfo_rooty()
        dlg.geometry(f"+{px + 80}+{py + 80}")
        self.wait_window(dlg)
        return result["value"]

    def _add_file(self) -> None:
        path = filedialog.askopenfilename(title="Выберите файл для патча", parent=self)
        if not path:
            return
        p = Path(path)
        rel = self._ask_rel(p.name)
        if rel is None:
            return
        self._items.append((str(p), (rel or p.name).replace("\\", "/").strip("/")))
        self._refresh_tree()

    def _add_folder(self) -> None:
        path = filedialog.askdirectory(title="Выберите папку для патча", parent=self)
        if not path:
            return
        p = Path(path)
        rel = self._ask_rel(p.name)
        if rel is None:
            return
        rel = rel.replace("\\", "/").strip("/") or p.name
        self._items.append((str(p), rel))
        self._refresh_tree()

    def _remove_selected(self) -> None:
        sel = list(self.tree.selection())
        if not sel:
            return
        indices = []
        for item in sel:
            try:
                indices.append(self.tree.index(item))
            except Exception:
                pass
        for idx in sorted(set(indices), reverse=True):
            if 0 <= idx < len(self._items):
                del self._items[idx]
        self._refresh_tree()

    def _clear_items(self) -> None:
        self._items.clear()
        self._refresh_tree()

    def _on_mode_changed(self) -> None:
        mode = self.var_apply_mode.get() or "layeredfs"
        layered = mode == "layeredfs"
        install_over = mode == "install_over"
        try:
            if install_over:
                if self.var_title.get().strip() in ("", f"{self._target_hint} Patch".strip()):
                    self.var_title.set("")
                if self.var_publisher.get().strip() == "nsp-nrobuilder":
                    self.var_publisher.set("")
                if self.var_version.get().strip() == "1.0.0":
                    self.var_version.set("")
            else:
                if not self.var_title.get().strip():
                    hint = self.var_target.get().strip() or self._target_hint
                    if hint:
                        self.var_title.set(f"{hint} Patch")
                if not self.var_publisher.get().strip():
                    self.var_publisher.set("nsp-nrobuilder")
                if not self.var_version.get().strip():
                    self.var_version.set("1.0.0")
            self._set_enabled(self.entry_base_nsp, install_over)
            self._set_enabled(self.btn_browse_base, install_over)
            self.base_frame.configure(
                text=(
                    "Исходный NSP (нужен только для запасного режима install-over)"
                    if not install_over
                    else "Исходный NSP (для пересборки поверх уже установленного)"
                )
            )
            self._set_enabled(self.entry_next_nro, not layered)
            self._set_enabled(self.entry_target, True)
            for w in (self.entry_title, self.entry_publisher, self.entry_version, self.entry_icon, self.btn_icon):
                self._set_enabled(w, not layered)
            self._set_enabled(self.entry_title_id, not install_over)
            self._set_enabled(self.entry_keys, not layered)
            self._set_enabled(self.btn_keys, not layered)
            self._set_enabled(self.chk_compress, not layered)
            self._set_enabled(self.chk_keep_plain, not layered)
            self.out_frame.configure(text=("Сохранение LayeredFS" if layered else "Сборка"))
            self.lbl_keys.configure(
                text=("prod.keys (не нужен для LayeredFS):" if layered else "prod.keys:")
            )
            if layered:
                self.lbl_target_hint.configure(text="например: clx  (или switch/clx) — обязательно")
                self.lbl_next_hint.configure(text="не используется в LayeredFS")
                self.lbl_title_id.configure(text="Title ID установленной игры (обязательно):")
                self.meta_frame.configure(text="Метаданные (для LayeredFS не используются, кроме Title ID)")
                self.btn_build.configure(text="Подготовить LayeredFS (SD)")
                self.var_status.set(
                    "LayeredFS: укажите Title ID установленной игры, папку игры и файлы. Исходный .nsp и ключи не нужны."
                )
            elif install_over:
                self.lbl_target_hint.configure(text="пусто = определится из исходного NSP")
                self.lbl_next_hint.configure(text="пусто = оставить путь запуска из исходного NSP")
                self.lbl_title_id.configure(text="Title ID (нельзя менять):")
                self.meta_frame.configure(text="Метаданные (пусто = как в исходном NSP)")
                self.btn_build.configure(text="Собрать NSP поверх установленного")
                self.var_status.set("Режим install-over: укажите исходный NSP и файлы для замены.")
            else:
                self.lbl_target_hint.configure(text="например: clx  (или switch/clx)")
                self.lbl_next_hint.configure(text="пусто = sdmc:/switch/<папка>/<папка>.nro")
                self.lbl_title_id.configure(text="Title ID (необязательно, иначе авто):")
                self.meta_frame.configure(text="Метаданные (для патч-NSP)")
                self.btn_build.configure(text="Собрать патч-NSP")
                self.var_status.set(
                    "Режим отдельного патч-титула: укажите папку игры в sdmc:/switch/ и файлы для замены."
                )
        except (tk.TclError, AttributeError):
            pass

    def _browse_base_nsp(self) -> None:
        path = filedialog.askopenfilename(
            title="Выберите исходный NSP (который установлен на Switch)",
            filetypes=[("NSP", "*.nsp"), ("Все файлы", "*.*")],
            parent=self,
        )
        if path:
            self.var_base_nsp.set(path)
            if self.var_apply_mode.get() != "install_over":
                self.var_apply_mode.set("install_over")

    def _browse_keys(self) -> None:
        path = filedialog.askopenfilename(title="Выберите prod.keys", filetypes=[("Keys", "*.keys *.dat *.txt"), ("Все файлы", "*.*")], parent=self)
        if path:
            self.var_keys.set(path)

    def _browse_output(self) -> None:
        path = filedialog.askdirectory(title="Папка для результата", parent=self)
        if path:
            self.var_output.set(path)

    def _browse_icon(self) -> None:
        path = filedialog.askopenfilename(title="Иконка (JPEG/PNG/...)", filetypes=[("Изображения", "*.jpg *.jpeg *.png *.bmp *.webp"), ("Все файлы", "*.*")], parent=self)
        if path:
            self.var_icon.set(path)

    def _open_explorer_for_tid(self) -> None:
        tid = ""
        target = self.var_target.get().strip()
        sd_tree = None
        initial_tab = "explorer"
        if self._last_result is not None and self._last_result.apply_mode == "layeredfs":
            tid = self._last_result.title_id
            target = self._last_result.target_switch_dir or target
            sd_tree = self._last_result.sd_root
            # После сборки LayeredFS сразу открываем вкладку копирования результата на SD
            # (RomFS Explorer — соседняя вкладка этого же окна).
            initial_tab = "main"
        else:
            tid = self.var_title_id.get().strip()
        try:
            target_norm = normalize_switch_target(target) if target else ""
        except ToolError:
            target_norm = ""
        try:
            tid_norm = normalize_title_id(tid) if tid else ""
        except ToolError:
            tid_norm = ""
        MtpDialog(
            self,
            initial_tab=initial_tab,
            explore_title_id=tid_norm,
            explore_target=target_norm,
            initial_sd_tree=sd_tree,
        )

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        try:
            self.btn_build.configure(state=state)
            self.btn_explorer.configure(state=state)
        except Exception:
            pass
        try:
            self.configure(cursor="watch" if busy else "")
        except tk.TclError:
            pass

    def _start(self) -> None:
        if self._busy:
            return
        mode = (self.var_apply_mode.get() or "layeredfs")
        target = self.var_target.get().strip()
        base_raw = self.var_base_nsp.get().strip()
        if mode == "install_over":
            if not base_raw:
                messagebox.showwarning(
                    "Патч",
                    "Для установки поверх уже установленного NSP выберите исходный .nsp (поле «Исходный .nsp»).",
                    parent=self,
                )
                return
            if not Path(base_raw).is_file():
                messagebox.showerror("Патч", f"Исходный NSP не найден:\n{base_raw}", parent=self)
                return
        elif not target:
            messagebox.showwarning("Патч", "Укажите папку игры в sdmc:/switch/ (например: clx).", parent=self)
            return
        if not self._items:
            messagebox.showwarning("Патч", "Добавьте хотя бы один файл или папку для замены.", parent=self)
            return
        missing = [p for p, _ in self._items if not Path(p).exists()]
        if missing:
            messagebox.showerror("Патч", "Не найдены:\n" + "\n".join(missing[:10]), parent=self)
            return
        keys = self.var_keys.get().strip()
        title_id = self.var_title_id.get().strip() or None
        if mode == "layeredfs":
            if not title_id:
                messagebox.showwarning(
                    "Патч",
                    "Для LayeredFS укажите Title ID установленной игры (16 hex, например 0100a1b2c3d40000).",
                    parent=self,
                )
                return
            try:
                title_id = normalize_title_id(title_id)
            except ToolError as exc:
                messagebox.showerror("Патч", str(exc), parent=self)
                return
        else:
            if mode != "install_over" and title_id:
                try:
                    title_id = normalize_title_id(title_id)
                except ToolError as exc:
                    messagebox.showerror("Патч", str(exc), parent=self)
                    return
            if not keys:
                messagebox.showwarning("Патч", "Укажите prod.keys (нужны для сборки NSP).", parent=self)
                return
        files = [(Path(p), rel) for p, rel in self._items]
        layered = mode == "layeredfs"
        opts = PatchPackOptions(
            target_switch_dir=target,
            files=files,
            output_dir=Path(self.var_output.get().strip() or DEFAULT_OUT_DIR),
            title=None if layered else (self.var_title.get().strip() or None),
            publisher=None if layered else (self.var_publisher.get().strip() or None),
            version=None if layered else (self.var_version.get().strip() or None),
            title_id=(None if mode == "install_over" else title_id),
            icon_path=(Path(self.var_icon.get().strip()) if (not layered and self.var_icon.get().strip()) else None),
            keys_path=(Path(keys) if (not layered and keys) else None),
            next_nro=(None if layered else (self.var_next_nro.get().strip() or None)),
            compress_lz=bool(self.var_compress.get()) if not layered else False,
            lz_exe=self.parent_window.lz_exe,
            keep_plain=bool(self.var_keep_plain.get()) if not layered else False,
            apply_mode=mode,
            base_nsp=(Path(base_raw) if (mode == "install_over" and base_raw) else None),
        )
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.configure(state="disabled")
        self.var_progress.set(0.0)
        if mode == "layeredfs":
            status = "Подготовка LayeredFS (SD-дерево)…"
        elif mode == "install_over":
            status = "Пересборка исходного NSP с заменой файлов…"
        else:
            status = "Сборка патч-NSP…"
        self.var_status.set(status)
        self._set_busy(True)
        def worker() -> None:
            try:
                result = build_patch_pack_nsp(opts, log=lambda m: self._queue.put(("log", m)), progress=lambda p, st: self._queue.put(("progress", p, st)))
                self._queue.put(("done", result))
            except ToolError as exc:
                self._queue.put(("error", str(exc)))
            except Exception:
                self._queue.put(("error", traceback.format_exc()))
        threading.Thread(target=worker, daemon=True, name="nsp-patch-pack").start()

    def _poll(self) -> None:
        if self._closing:
            return
        try:
            while True:
                item = self._queue.get_nowait()
                kind = item[0]
                if kind == "log":
                    self._log(item[1])
                elif kind == "progress":
                    self.var_progress.set(float(item[1]))
                    self.var_status.set(str(item[2]))
                elif kind == "done":
                    result: PatchPackResult = item[1]
                    self._last_result = result
                    self._set_busy(False)
                    self.var_progress.set(1.0)
                    if result.apply_mode == "layeredfs":
                        self.var_status.set("Готово: LayeredFS (SD-дерево)")
                        sd_root = result.sd_root or result.out_dir
                        msg = (
                            "LayeredFS-патч для уже установленного NSP подготовлен:\n"
                            f"{result.out_dir}\n\n"
                            f"SD-дерево: {sd_root}\n"
                            f"Title ID установленного NSP: {result.title_id.upper()}\n"
                            f"Папка игры: sdmc:/switch/{result.target_switch_dir}/\n"
                            f"Файлов: {result.file_count}\n\n"
                            "Дальше: скопируйте содержимое папки SD на карту памяти в корень (sdmc:/) — "
                            "кнопкой «MTP: копировать / RomFS Explorer…» (вкладка «Установка NSP и копирование на SD» — "
                            "нажмите «Скопировать на SD»), через вкладку RomFS Explorer или вручную/картридером. "
                            "Затем полностью перезапустите игру.\n\n"
                            "Исходный .nsp пересобирать и переустанавливать не нужно.\n"
                            "Важно: удаление файла в atmosphere/contents/… убирает переопределение LayeredFS; "
                            "если файл встроен в NSP, игра снова увидит оригинал из NSP."
                        )
                        self._log(f"LayeredFS готов: {result.out_dir}")
                        messagebox.showinfo("LayeredFS готов", msg, parent=self)
                    elif result.apply_mode == "install_over":
                        self.var_status.set(f"Готово: {result.nsp_path.name}")
                        msg = (
                            "NSP для установки поверх уже установленного готов:\n"
                            f"{result.nsp_path}\n\n"
                            f"Файлов заменено/добавлено: {result.file_count}\n"
                            f"Title ID: {result.title_id.upper()} (сохранён от исходного NSP)\n"
                            f"Для игры: sdmc:/switch/{result.target_switch_dir}/\n\n"
                            "Дальше: установите этот NSP через DBI поверх уже установленной игры — "
                            "версия содержимого повышена, поэтому консоль/DBI установит его как обновление "
                            "и заменит титул вместе с выбранными файлами.\n"
                        )
                        if result.base_had_payload:
                            msg += (
                                "\nИсходный NSP встроенный: файлы заменены внутри RomFS. Добавлен маркер overlayFirst — "
                                "файлы из NSP теперь читаются раньше старых копий на SD, замена применяется сразу."
                            )
                        else:
                            msg += (
                                "\nИсходный NSP форвардер: при запуске игры выбранные файлы будут записаны "
                                "на SD в sdmc:/switch/<папка>/ с заменой старых (маркер patchApply)."
                            )
                        messagebox.showinfo("Патч-NSP готов", msg, parent=self)
                    else:
                        self.var_status.set(f"Готово: {result.nsp_path.name}")
                        msg = (
                            "Патч-NSP собран:\n"
                            f"{result.nsp_path}\n\n"
                            f"Файлов: {result.file_count}\n"
                            f"Для игры: sdmc:/switch/{result.target_switch_dir}/\n\n"
                            "Дальше: установите NSP через DBI.\n"
                        )
                        if result.apply_mode == "sd_copy":
                            msg += (
                                "Режим: копирование на SD с заменой. Запустите этот патч-титул один раз — "
                                "файлы скопируются в sdmc:/switch/<папка>/ и заменят существующие."
                            )
                        else:
                            msg += (
                                "Режим: RomFS-оверлей. Запускайте этот патч-титул — он подменит только выбранные файлы из RomFS "
                                "(остальные файлы останутся на SD). Он не перезаписывает уже установленный NSP-файл на SD."
                            )
                        messagebox.showinfo("Патч-NSP готов", msg, parent=self)
                    try:
                        open_path_in_explorer(result.out_dir)
                    except Exception:
                        pass
                elif kind == "error":
                    self._set_busy(False)
                    self.var_status.set("Ошибка")
                    messagebox.showerror("Ошибка сборки патча", str(item[1]), parent=self)
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            self.after(80, self._poll)
        except tk.TclError:
            pass

    def _on_close(self) -> None:
        if self._busy:
            if not messagebox.askyesno("Патч", "Идёт сборка. Закрыть окно?", parent=self):
                return
        self._closing = True
        try:
            self.destroy()
        except tk.TclError:
            pass

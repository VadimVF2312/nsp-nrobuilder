from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .builder import BuildOptions, PatchPackOptions, build_nsp, build_patch_pack_nsp, default_title_id
from .errors import ToolError
from .keys import find_keys_file
from .patch import PatchOptions, patch_nsp
from .paths import DEFAULT_OUT_DIR, find_lz_exe
from .port import scan_port
from .util import human_size, open_path_in_explorer


def _setup_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _cmd_scan(args: argparse.Namespace) -> int:
    port = scan_port(args.input, main_nro=args.main_nro)
    print(f"Источник: {port.input_path}")
    print(f"Тип: {port.kind}")
    print(f"Порт: {port.port_name}")
    print(f"Главный NRO: {port.nro_rel} ({human_size(port.nro_size)})")
    print(f"Путь для запуска: {port.sd_path} ({port.sd_path.encode('utf-8')})")
    print(f"Название: {port.nro.name or '—'}")
    print(f"Издатель: {port.nro.publisher or '—'}")
    print(f"Версия: {port.nro.version or '—'}")
    print(f"NACP в NRO: {'да' if port.nro.nacp else 'нет'}; иконка: {port.nro.icon_size} Б")
    print(f"Всего файлов в switch/: {len(port.files)} ({human_size(port.total_bytes)})")
    payload_files = port.payload_files()
    print(
        f"Данных для встраивания: {len(payload_files)} файлов ({human_size(port.payload_bytes())})"
    )
    if len(port.candidates) > 1:
        print("Кандидаты NRO:")
        for c in port.candidates:
            mark = " *" if c.rel == port.nro_rel else ""
            print(f"  - {c.rel} ({human_size(c.size)}){mark}")
    print(f"Title ID по умолчанию: {default_title_id(port).upper()}")
    keys = find_keys_file(args.keys)
    print(f"Ключи: {keys if keys else 'не найдены'}")
    lz = find_lz_exe(args.lz_exe)
    print(f"HacBrewPackLZ: {lz if lz else 'не найден'}")
    return 0


def _cmd_build(args: argparse.Namespace) -> int:
    if args.embed and args.forwarder:
        raise ToolError("Нельзя одновременно указывать --embed и --forwarder.")
    mode = "embed" if args.embed else "forwarder"
    copy_sd: bool | None = None
    if args.copy_sd:
        copy_sd = True
    elif args.no_sd:
        copy_sd = False
    opts = BuildOptions(
        input_path=Path(args.input),
        output_dir=Path(args.output) if args.output else DEFAULT_OUT_DIR,
        mode=mode,
        title=args.title,
        publisher=args.publisher,
        version=args.version,
        title_id=args.title_id,
        icon_path=Path(args.icon) if args.icon else None,
        keys_path=Path(args.keys) if args.keys else None,
        main_nro=args.main_nro,
        copy_sd=copy_sd,
        compress_lz=bool(args.lz),
        lz_exe=Path(args.lz_exe) if args.lz_exe else None,
        keep_plain=bool(args.keep_plain),
        keep_temp=bool(args.keep_temp),
    )
    result = build_nsp(opts, log=print)
    print()
    print("=" * 60)
    print("Готово!")
    print(f"  Папка результата : {result.out_dir}")
    lz_note = " [сжатый HacBrewPackLZ / LZ4]" if result.lz_nsp_path else ""
    print(f"  NSP для Switch   : {result.nsp_path.name} ({human_size(result.nsp_size)}){lz_note}")
    if result.plain_nsp_path and result.plain_nsp_path != result.nsp_path:
        try:
            plain_size = result.plain_nsp_path.stat().st_size
        except OSError:
            plain_size = 0
        print(f"  Несжатый NSP     : {result.plain_nsp_path.name} ({human_size(plain_size)})")
    if result.sd_dir:
        print(f"  Данные на SD     : {result.sd_dir}")
    print(f"  Режим            : {'встроенные данные (overlay)' if result.mode == 'embed' else 'форвардер'}")
    print(f"  Title ID         : {result.title_id.upper()}")
    print("=" * 60)
    return 0


def _cmd_update(args: argparse.Namespace) -> int:
    from .updater import check_for_updates, download_and_apply_latest

    if args.check:
        plan = check_for_updates(repo=args.repo)
        print(f"\u0422\u0435\u043a\u0443\u0449\u0430\u044f \u0432\u0435\u0440\u0441\u0438\u044f:  {plan.local_version}")
        print(f"\u041f\u043e\u0441\u043b\u0435\u0434\u043d\u044f\u044f \u0432\u0435\u0440\u0441\u0438\u044f: {plan.latest.version} ({plan.latest.tag})")
        if plan.latest.name:
            print(f"\u0420\u0435\u043b\u0438\u0437: {plan.latest.name}")
        if plan.latest.html_url:
            print(f"\u0421\u0442\u0440\u0430\u043d\u0438\u0446\u0430: {plan.latest.html_url}")
        if plan.update_available:
            print("\u0421\u0442\u0430\u0442\u0443\u0441: \u0434\u043e\u0441\u0442\u0443\u043f\u043d\u043e \u043e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0435.")
            if plan.asset:
                print(f"\u041f\u0430\u043a\u0435\u0442: {plan.asset.name} ({human_size(plan.asset.size)})")
            return 0
        print("\u0421\u0442\u0430\u0442\u0443\u0441: \u0443\u0441\u0442\u0430\u043d\u043e\u0432\u043b\u0435\u043d\u0430 \u0430\u043a\u0442\u0443\u0430\u043b\u044c\u043d\u0430\u044f \u0432\u0435\u0440\u0441\u0438\u044f.")
        return 0

    plan, result = download_and_apply_latest(repo=args.repo, log=print)
    if result is None:
        return 0
    print()
    print("=" * 60)
    print(f"\u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0435 \u0443\u0441\u0442\u0430\u043d\u043e\u0432\u043b\u0435\u043d\u043e: {plan.local_version} -> {plan.latest.version}")
    print(f"\u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u043e \u0444\u0430\u0439\u043b\u043e\u0432: {len(result.updated_files)}")
    print(f"\u0414\u043e\u0431\u0430\u0432\u043b\u0435\u043d\u043e \u0444\u0430\u0439\u043b\u043e\u0432: {len(result.added_files)}")
    if result.backup_dir:
        print(f"\u0420\u0435\u0437\u0435\u0440\u0432\u043d\u0430\u044f \u043a\u043e\u043f\u0438\u044f \u0437\u0430\u043c\u0435\u043d\u0451\u043d\u043d\u044b\u0445 \u0444\u0430\u0439\u043b\u043e\u0432: {result.backup_dir}")
    print("\u041f\u0435\u0440\u0435\u0437\u0430\u043f\u0443\u0441\u0442\u0438\u0442\u0435 nsp-nrobuilder, \u0447\u0442\u043e\u0431\u044b \u0438\u0441\u043f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u0442\u044c \u043d\u043e\u0432\u0443\u044e \u0432\u0435\u0440\u0441\u0438\u044e.")
    print("=" * 60)
    return 0


def _cmd_patch(args: argparse.Namespace) -> int:
    replacements = [(a, Path(b)) for a, b in (args.replace_file or [])]
    removals = list(args.remove_file or [])
    compress_lz = None
    if args.lz:
        compress_lz = True
    elif args.no_lz:
        compress_lz = False
    opts = PatchOptions(
        nsp_path=Path(args.nsp),
        output_path=Path(args.output) if args.output else None,
        output_dir=Path(args.output_dir) if args.output_dir else None,
        keys_path=Path(args.keys) if args.keys else None,
        replace_nro=Path(args.replace_nro) if args.replace_nro else None,
        replacements=replacements,
        remove_files=removals,
        title=args.title,
        publisher=args.publisher,
        version=args.version,
        title_id=args.title_id,
        icon_path=Path(args.icon) if args.icon else None,
        compress_lz=compress_lz,
        lz_exe=Path(args.lz_exe) if args.lz_exe else None,
        keep_temp=bool(args.keep_temp),
    )
    result = patch_nsp(opts, log=print)
    print()
    print("=" * 60)
    print("\u0413\u043e\u0442\u043e\u0432\u043e!")
    print(f"  NSP:      {result.nsp_path}")
    print(f"  Title ID: {result.title_id.upper()}")
    print(f"  \u0412\u0435\u0440\u0441\u0438\u044f:   {result.version}")
    print(f"  \u0424\u043e\u0440\u043c\u0430\u0442:   {'LZ4 (\u0441\u0436\u0430\u0442\u044b\u0439)' if result.is_lz else '\u043e\u0431\u044b\u0447\u043d\u044b\u0439'}")
    if result.replaced:
        print("  \u0418\u0437\u043c\u0435\u043d\u0435\u043d\u043e:")
        for r in result.replaced:
            print(f"    - {r}")
    print("=" * 60)
    return 0


def _cmd_patch_pack(args: argparse.Namespace) -> int:
    items: list[tuple[Path, str]] = []
    for local, rel in (args.add or []):
        items.append((Path(local), rel))
    # Positional files are mapped to basename inside the target folder.
    for pth in (args.files or []):
        items.append((Path(pth), Path(pth).name))
    if not items:
        raise ToolError("Укажите файлы для патча: --add LOCAL REL или позиционные файлы.")

    base_raw = (getattr(args, "base_nsp", None) or "").strip()
    requested_mode = str(getattr(args, "apply_mode", "auto") or "auto").replace("-", "_").lower()
    if requested_mode == "auto":
        # Без исходного NSP основной режим — LayeredFS (установленный NSP не трогаем).
        apply_mode = "install_over" if base_raw else "layeredfs"
    elif requested_mode in ("layeredfs", "layered", "layered_fs"):
        apply_mode = "layeredfs"
    elif requested_mode in ("install_over", "overlay", "sd_copy"):
        apply_mode = requested_mode
    else:
        raise ToolError(f"Неизвестный режим применения патча: {args.apply_mode!r}")

    if apply_mode == "install_over":
        if not base_raw:
            raise ToolError(
                "Для режима установки поверх установленного NSP укажите исходный NSP: --base-nsp path\\to\\game.nsp"
            )
        if args.title_id and args.title_id.strip():
            raise ToolError(
                "В режиме установки поверх NSP Title ID менять нельзя: он должен совпадать с исходным, "
                "иначе DBI не заменит установленный титул."
            )
    else:
        if base_raw:
            raise ToolError(
                "Параметр --base-nsp используется только для режима install-over "
                "(укажите --apply-mode install-over или auto)."
            )
        if not (args.target and args.target.strip()):
            raise ToolError("Укажите папку игры на SD: --target (например, clx).")
        if apply_mode == "layeredfs" and not (args.title_id and args.title_id.strip()):
            raise ToolError(
                "Для LayeredFS укажите Title ID установленной на Switch игры: "
                "--title-id 0100a1b2c3d40000 (исходный .nsp не нужен)."
            )
        if apply_mode in ("overlay", "sd_copy") and not (args.keys and args.keys.strip()):
            # Ключи всё равно ищутся автоматически; явная проверка не нужна.
            pass

    opts = PatchPackOptions(
        target_switch_dir=args.target or "",
        files=items,
        output_dir=Path(args.output) if args.output else DEFAULT_OUT_DIR,
        title=args.title,
        publisher=args.publisher,
        version=args.version,
        title_id=args.title_id if apply_mode != "install_over" else None,
        icon_path=Path(args.icon) if args.icon else None,
        keys_path=(Path(args.keys) if args.keys else None) if apply_mode != "layeredfs" else None,
        next_nro=args.next_nro,
        compress_lz=not bool(args.no_lz),
        lz_exe=Path(args.lz_exe) if args.lz_exe else None,
        keep_plain=bool(args.keep_plain),
        keep_temp=bool(args.keep_temp),
        apply_mode=apply_mode,
        base_nsp=Path(base_raw) if base_raw else None,
    )
    result = build_patch_pack_nsp(opts, log=print)
    print()
    print("=" * 60)
    if result.apply_mode == "layeredfs":
        print("Готово! LayeredFS-патч для уже установленного NSP подготовлен.")
        print(f"  Папка:     {result.out_dir}")
        if result.sd_root is not None:
            print(f"  SD-дерево: {result.sd_root}")
        print(f"  Title ID:  {result.title_id.upper()} (установленный NSP; .nsp не пересобирался)")
        print(f"  Для игры:  sdmc:/switch/{result.target_switch_dir}/")
        print(f"  Файлов:    {result.file_count} ({human_size(result.total_bytes)})")
        print("  Скопируйте содержимое папки SD на карту памяти в корень (sdmc:/) через MTP")
        print("  (RomFS Explorer в GUI или: nsp-nrobuilder.py mtp copy-sd <путь к SD>)")
        print("  или картридер. Затем полностью перезапустите игру.")
        print("  Внимание: удаление файла в atmosphere/contents/... убирает переопределение;")
        print("  файл, встроенный в NSP, при этом вернётся.")
    elif result.apply_mode == "install_over":
        print("Готово! Патч пересобран поверх исходного NSP.")
        print(f"  Папка:     {result.out_dir}")
        print(f"  NSP:       {result.nsp_path.name} ({human_size(result.nsp_size)})")
        print(f"  Title ID:  {result.title_id.upper()} (сохранён от исходного NSP)")
        print(f"  Для игры:  sdmc:/switch/{result.target_switch_dir}/")
        print(f"  Файлов:    {result.file_count} ({human_size(result.total_bytes)})")
        print("  Установите этот NSP через DBI поверх уже установленной игры — версия содержимого повышена,")
        print("  консоль/DBI установит его как обновление, заменит титул и файлы.")
        if result.base_had_payload:
            print("  Исходный NSP встроенный (embed): файлы заменены внутри RomFS NSP (overlayFirst — приоритет над старыми копиями на SD).")
        else:
            print("  Исходный NSP форвардер: при запуске выбранные файлы копируются на SD с заменой.")
    else:
        print("Готово! Патч-NSP собран.")
        print(f"  Папка:     {result.out_dir}")
        print(f"  NSP:       {result.nsp_path.name} ({human_size(result.nsp_size)})")
        print(f"  Title ID:  {result.title_id.upper()}")
        print(f"  Для игры:  sdmc:/switch/{result.target_switch_dir}/")
        print(f"  Файлов:    {result.file_count} ({human_size(result.total_bytes)})")
        print("  Установите NSP через DBI и запустите этот патч-титул.")
        if result.apply_mode == "sd_copy":
            print("  Режим sd-copy: при запуске файлы скопируются на SD (sdmc:/switch/<папка>/) с заменой.")
        else:
            print("  Режим overlay: при запуске файлы подменяются из RomFS (без перезаписи установленного NSP на SD).")
    print("=" * 60)
    return 0


def _cmd_mtp(args: argparse.Namespace) -> int:
    from . import mtp

    if args.mtp_cmd == "list":
        devices = mtp.list_mtp_devices(log=print)
        if not devices:
            print(
                "MTP-устройства не найдены.\n"
                "Запустите на Switch DBI → «Run MTP responder» и подключите консоль по USB."
            )
            return 1
        for d in devices:
            print(f"Устройство: {d.name}")
            if not d.storages:
                print("  (хранилища не видны)")
            for s in d.storages:
                free = f", свободно {human_size(s.free_bytes)}" if s.free_bytes is not None else ""
                print(f"  - {s.display_name}  [{s.kind}]{free}")
        return 0

    if args.mtp_cmd == "install":
        nsp = Path(args.nsp)
        if not nsp.is_file():
            raise ToolError(f"Файл NSP не найден: {nsp}")
        print(f"Отправка {nsp.name} ({human_size(nsp.stat().st_size)}) в DBI ({'SD' if args.target == 'sd' else 'NAND'} install)…")
        status, detail = mtp.install_nsp_mtp(nsp, device_name=args.device, target=args.target, log=print)
        print(f"Статус: {status} — {detail}")
        if status == "accepted":
            print(
                "DBI принял файл. Установка идёт на консоли — следите за экраном Switch "
                "и не отключайте кабель до сообщения об успешной установке."
            )
        return 0

    if args.mtp_cmd == "copy-sd":
        src, detected_prefix = mtp.resolve_sd_copy_source(args.path)
        prefix = detected_prefix if getattr(args, "remote", None) is None else args.remote
        prefix_display = prefix.strip("/") or "(корень SD)"
        print(f"Отправка {src} → SD Card:/{prefix_display}")
        counter = {"last": None}

        def on_progress(done: int, total: int, name: str) -> None:
            key = (done, total)
            if counter["last"] != key and (done == total or done % 5 == 0 or total <= 10):
                counter["last"] = key
                print(f"  {done}/{total}: {name}")

        stats = mtp.copy_sd_tree_mtp(
            src,
            device_name=args.device,
            remote_prefix=prefix,
            skip_same_size=not args.force,
            progress=on_progress,
            log=print,
        )
        print(
            f"Готово: скопировано {stats['copied']}, пропущено (уже были) {stats['skipped']}, "
            f"из них с подтверждённым размером {stats['verified']}."
        )
        return 0

    if args.mtp_cmd == "ls":
        rel = (args.path or "").strip()
        entries = mtp.list_sd_mtp(rel, device_name=args.device)
        shown = rel.replace("\\", "/").strip("/") or "(корень SD)"
        print(f"SD:/{shown}:")
        if not entries:
            print("  (пусто)")
        for e in entries:
            if e.is_dir:
                print(f"  [папка] {e.name}/")
            else:
                size = human_size(e.size) if e.size is not None else "?"
                print(f"  {size:>12}  {e.name}")
        return 0

    if args.mtp_cmd == "mkdir":
        created = mtp.create_sd_dir_mtp(args.path, device_name=args.device)
        print(f"Создана папка: SD:/{created}")
        return 0

    if args.mtp_cmd == "rm":
        removed = mtp.delete_sd_mtp(args.path, device_name=args.device, recursive=bool(args.recursive))
        print(f"Удалено: SD:/{removed}")
        if removed.lower().startswith("atmosphere/contents/"):
            print(
                "Примечание: удалено переопределение LayeredFS. Если файл встроен в установленный NSP, "
                "игра снова увидит оригинал из NSP."
            )
        return 0

    if args.mtp_cmd == "put":
        local = Path(args.local)
        if not local.exists():
            raise ToolError(f"Локальный файл/папка не найден: {local}")
        remote_dir = args.remote or ""
        if local.is_dir():
            print(f"Отправка папки {local} → SD Card:/{remote_dir.strip('/') or '(корень SD)'}")
            counter = {"last": None}

            def on_put_progress(done: int, total: int, name: str) -> None:
                key = (done, total)
                if counter["last"] != key and (done == total or done % 5 == 0 or total <= 10):
                    counter["last"] = key
                    print(f"  {done}/{total}: {name}")

            stats = mtp.copy_sd_tree_mtp(
                local,
                device_name=args.device,
                remote_prefix=remote_dir,
                skip_same_size=False,
                progress=on_put_progress,
                log=print,
            )
            print(
                f"Готово: скопировано {stats['copied']}, "
                f"с подтверждённым размером {stats['verified']}."
            )
        elif local.is_file():
            name = args.name or local.name
            status, detail = mtp.upload_sd_mtp(
                local,
                remote_dir=remote_dir,
                name=name,
                device_name=args.device,
                overwrite=True,
            )
            remote_rel = f"{remote_dir.strip('/')}/{name}" if remote_dir.strip("/") else name
            print(f"Файл отправлен: SD:/{remote_rel} — {status} ({detail})")
        else:
            raise ToolError(f"Это не файл и не папка: {local}")
        return 0

    if args.mtp_cmd == "get":
        dest = Path(args.local) if args.local else Path.cwd()
        saved = mtp.download_sd_mtp(args.remote_path, dest, device_name=args.device)
        print(f"Скачано: SD:/{args.remote_path.strip('/')} → {saved} ({human_size(saved.stat().st_size)})")
        return 0

    raise ToolError("Неизвестная подкоманда mtp")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nsp-nrobuilder",
        description="nsp-nrobuilder — упаковка портов Xbox → Switch в NSP (для DBI) и данных switch/ на SD.",
    )
    parser.add_argument("--version", action="version", version=f"nsp-nrobuilder {__version__}")
    sub = parser.add_subparsers(dest="command")

    # gui
    p_gui = sub.add_parser("gui", help="Запустить графический интерфейс (по умолчанию)")
    p_gui.set_defaults(func=lambda a: _run_gui())

    # scan
    p_scan = sub.add_parser("scan", help="Показать, как распознан порт, и метаданные NRO")
    p_scan.add_argument("input", help="Папка порта, ZIP-архив или файл .nro")
    p_scan.add_argument("--main-nro", help="Главный NRO (путь относительно switch/)")
    p_scan.add_argument("--keys", help="Путь к prod.keys")
    p_scan.add_argument("--lz-exe", help="Путь к hacbrewpacklz.exe")
    p_scan.set_defaults(func=_cmd_scan)

    # build
    p_build = sub.add_parser("build", help="Собрать NSP")
    p_build.add_argument("input", help="Папка порта, ZIP-архив или файл .nro")
    p_build.add_argument("-o", "--output", help=f"Папка вывода (по умолчанию {DEFAULT_OUT_DIR})")
    mode = p_build.add_mutually_exclusive_group()
    mode.add_argument("--embed", action="store_true", help="Встроить данные порта в NSP (RomFS + overlay-ФС; рекомендуется вместе с --lz)")
    mode.add_argument("--forwarder", action="store_true", help="Только ярлык-форвардер (~300 КБ), данные кладутся в SD/switch (по умолчанию)")
    p_build.add_argument("--title", help="Название (по умолчанию из NACP в NRO)")
    p_build.add_argument("--publisher", help="Издатель")
    p_build.add_argument("--version", dest="version", help="Версия (DisplayVersion)")
    p_build.add_argument("--title-id", help="Title ID (16 hex, можно с 0x)")
    p_build.add_argument("--icon", help="Своя иконка (JPEG/PNG и т.п., будет приведена к 256×256 JPEG)")
    p_build.add_argument("--keys", help="Путь к prod.keys (иначе автопоиск)")
    p_build.add_argument("--main-nro", help="Главный NRO (путь относительно switch/)")
    sd = p_build.add_mutually_exclusive_group()
    sd.add_argument("--copy-sd", action="store_true", help="Всегда копировать данные в <результат>/SD/switch")
    sd.add_argument("--no-sd", action="store_true", help="Не копировать данные в <результат>/SD/switch")
    p_build.add_argument("--lz", action="store_true", help="Сжать NSP через HacBrewPackLZ (рекомендуется с --embed); сжатый NSP заменяет обычный")
    p_build.add_argument("--lz-exe", help="Путь к hacbrewpacklz.exe")
    p_build.add_argument("--keep-plain", action="store_true", help="При сжатии оставить рядом несжатый NSP (по умолчанию он удаляется)")
    p_build.add_argument("--keep-temp", action="store_true", help="Не удалять временную папку сборки")
    p_build.set_defaults(func=_cmd_build)

    # patch
    p_patch = sub.add_parser("patch", help="\u0418\u0437\u043c\u0435\u043d\u0438\u0442\u044c \u0433\u043e\u0442\u043e\u0432\u044b\u0439 NSP: \u0437\u0430\u043c\u0435\u043d\u0438\u0442\u044c NRO/\u0444\u0430\u0439\u043b\u044b, \u043e\u0431\u043d\u043e\u0432\u0438\u0442\u044c \u043c\u0435\u0442\u0430\u0434\u0430\u043d\u043d\u044b\u0435")
    p_patch.add_argument("nsp", help="\u0418\u0441\u0445\u043e\u0434\u043d\u044b\u0439 .nsp")
    p_patch.add_argument("--replace-nro", help="\u041d\u043e\u0432\u044b\u0439 .nro, \u043a\u043e\u0442\u043e\u0440\u044b\u0439 \u0437\u0430\u043c\u0435\u043d\u0438\u0442 \u043e\u0441\u043d\u043e\u0432\u043d\u043e\u0439 NRO \u0432\u043d\u0443\u0442\u0440\u0438 NSP")
    p_patch.add_argument("--replace-file", action="append", nargs=2, metavar=("INTERNAL", "LOCAL"),
                         help="\u0417\u0430\u043c\u0435\u043d\u0438\u0442\u044c/\u0434\u043e\u0431\u0430\u0432\u0438\u0442\u044c \u0444\u0430\u0439\u043b \u0432\u043d\u0443\u0442\u0440\u0438 NSP: INTERNAL LOCAL (\u043d\u0430\u043f\u0440\u0438\u043c\u0435\u0440 romfs/payload/switch/app/app.nro C:\\new.nro)")
    p_patch.add_argument("--remove-file", action="append", metavar="INTERNAL",
                         help="\u0423\u0434\u0430\u043b\u0438\u0442\u044c \u0444\u0430\u0439\u043b \u0432\u043d\u0443\u0442\u0440\u0438 NSP (\u043f\u0443\u0442\u044c \u043e\u0442\u043d\u043e\u0441\u0438\u0442\u0435\u043b\u044c\u043d\u043e \u043a\u043e\u0440\u043d\u044f NSP, \u043d\u0430\u043f\u0440. romfs/payload/switch/app/old.bin)")
    p_patch.add_argument("-o", "--output", help="\u041f\u0443\u0442\u044c \u043a \u0432\u044b\u0445\u043e\u0434\u043d\u043e\u043c\u0443 .nsp (\u043f\u043e \u0443\u043c\u043e\u043b\u0447\u0430\u043d\u0438\u044e: \u0440\u044f\u0434\u043e\u043c/\u0432 out)")
    p_patch.add_argument("--output-dir", help="\u041f\u0430\u043f\u043a\u0430 \u0434\u043b\u044f \u0440\u0435\u0437\u0443\u043b\u044c\u0442\u0430\u0442\u0430 (\u0435\u0441\u043b\u0438 \u043d\u0435 \u0437\u0430\u0434\u0430\u043d --output)")
    p_patch.add_argument("--keys", help="\u041f\u0443\u0442\u044c \u043a prod.keys")
    p_patch.add_argument("--title", help="\u041d\u043e\u0432\u043e\u0435 \u043d\u0430\u0437\u0432\u0430\u043d\u0438\u0435 (\u043d\u0435\u043e\u0431\u044f\u0437\u0430\u0442\u0435\u043b\u044c\u043d\u043e)")
    p_patch.add_argument("--publisher", help="\u041d\u043e\u0432\u044b\u0439 \u0438\u0437\u0434\u0430\u0442\u0435\u043b\u044c (\u043d\u0435\u043e\u0431\u044f\u0437\u0430\u0442\u0435\u043b\u044c\u043d\u043e)")
    p_patch.add_argument("--version", help="\u041d\u043e\u0432\u0430\u044f \u0432\u0435\u0440\u0441\u0438\u044f (\u043d\u0435\u043e\u0431\u044f\u0437\u0430\u0442\u0435\u043b\u044c\u043d\u043e)")
    p_patch.add_argument("--title-id", help="\u041d\u043e\u0432\u044b\u0439 Title ID (16 hex, \u043d\u0435\u043e\u0431\u044f\u0437\u0430\u0442\u0435\u043b\u044c\u043d\u043e)")
    p_patch.add_argument("--icon", help="\u041d\u043e\u0432\u0430\u044f \u0438\u043a\u043e\u043d\u043a\u0430 (JPEG/PNG/...)")
    lz = p_patch.add_mutually_exclusive_group()
    lz.add_argument("--lz", action="store_true", help="\u0421\u043e\u0431\u0440\u0430\u0442\u044c \u0441\u0436\u0430\u0442\u044b\u0439 LZ4 NSP (\u043f\u043e \u0443\u043c\u043e\u043b\u0447\u0430\u043d\u0438\u044e: \u043a\u0430\u043a \u0443 \u0438\u0441\u0445\u043e\u0434\u043d\u043e\u0433\u043e)")
    lz.add_argument("--no-lz", action="store_true", help="\u0421\u043e\u0431\u0440\u0430\u0442\u044c \u043d\u0435\u0441\u0436\u0430\u0442\u044b\u0439 NSP")
    p_patch.add_argument("--lz-exe", help="\u041f\u0443\u0442\u044c \u043a hacbrewpacklz.exe")
    p_patch.add_argument("--keep-temp", action="store_true", help="\u041d\u0435 \u0443\u0434\u0430\u043b\u044f\u0442\u044c \u0432\u0440\u0435\u043c\u0435\u043d\u043d\u0443\u044e \u043f\u0430\u043f\u043a\u0443")
    p_patch.set_defaults(func=_cmd_patch)

    # patch-pack (LayeredFS for installed NSP / fallback install-over / patch NSPs)
    p_pp = sub.add_parser(
        "patch-pack",
        help="Патч для уже установленной игры: LayeredFS на SD (исходный NSP не нужен), установка поверх NSP или отдельный патч-NSP",
    )
    p_pp.add_argument("--target", help="Папка игры на SD внутри switch/ (например: clx или switch/clx). Для install-over можно не указывать — определится из NSP")
    p_pp.add_argument("--base-nsp", help="Исходный .nsp только для режима install-over (пересобрать NSP с теми же Title ID/метаданными)")
    p_pp.add_argument("--add", action="append", nargs=2, metavar=("LOCAL", "REL"), help="Добавить файл/папку и путь назначения внутри папки игры. Пример: --add C:\\build\\game.nro game.nro")
    p_pp.add_argument("files", nargs="*", help="Доп. локальные файлы (будут положены в корень папки игры по имени файла)")
    p_pp.add_argument("-o", "--output", help=f"Папка вывода (по умолчанию {DEFAULT_OUT_DIR})")
    p_pp.add_argument("--title", help="Название (для патч-NSP; для install-over пусто = как в исходном NSP)")
    p_pp.add_argument("--publisher", help="Издатель (для патч-NSP; для install-over пусто = как в исходном NSP)")
    p_pp.add_argument("--version", help="Версия (для патч-NSP; для install-over пусто = как в исходном NSP)")
    p_pp.add_argument("--title-id", help="Title ID (16 hex): для layeredfs — Title ID установленной игры; для overlay/sd-copy — Title ID патч-титула; в install-over менять нельзя")
    p_pp.add_argument("--icon", help="Иконка (JPEG/PNG/...) для патч-NSP")
    p_pp.add_argument("--keys", help="Путь к prod.keys (не нужен для layeredfs)")
    p_pp.add_argument("--next-nro", help="NRO, который запустится после применения (только overlay/sd-copy; в install-over пусто = из исходного NSP)")
    p_pp.add_argument(
        "--apply-mode",
        choices=["auto", "layeredfs", "install-over", "overlay", "sd-copy"],
        default="auto",
        help=(
            "Режим: auto (по умолчанию) = layeredfs без --base-nsp (исходный NSP не нужен, "
            "SD/atmosphere/contents/<TITLEID>/romfs/...) или install-over с --base-nsp; "
            "layeredfs = основной режим для уже установленного NSP; "
            "install-over = запасной вариант: пересобрать исходный NSP с заменой файлов; "
            "overlay = отдельный патч-титул с RomFS-подменой; "
            "sd-copy = отдельный патч-титул, копирующий файлы на SD при запуске"
        ),
    )
    p_pp.add_argument("--no-lz", action="store_true", help="Не сжимать (по умолчанию сжимается LZ4; не для layeredfs)")
    p_pp.add_argument("--lz-exe", help="Путь к hacbrewpacklz.exe")
    p_pp.add_argument("--keep-plain", action="store_true", help="Оставить несжатый NSP рядом")
    p_pp.add_argument("--keep-temp", action="store_true", help="Не удалять временную папку")
    p_pp.set_defaults(func=_cmd_patch_pack)

    # update
    p_upd = sub.add_parser("update", help="\u041f\u0440\u043e\u0432\u0435\u0440\u0438\u0442\u044c/\u0441\u043a\u0430\u0447\u0430\u0442\u044c \u043e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0435 nsp-nrobuilder \u0441 GitHub")
    p_upd.add_argument("--check", action="store_true", help="\u0422\u043e\u043b\u044c\u043a\u043e \u043f\u0440\u043e\u0432\u0435\u0440\u0438\u0442\u044c \u043d\u0430\u043b\u0438\u0447\u0438\u0435 \u043e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u044f (\u043d\u0435 \u0441\u043a\u0430\u0447\u0438\u0432\u0430\u0442\u044c)")
    p_upd.add_argument("--repo", default="VadimVF2312/nsp-nrobuilder", help="GitHub-\u0440\u0435\u043f\u043e\u0437\u0438\u0442\u043e\u0440\u0438\u0439 (owner/name)")
    p_upd.set_defaults(func=_cmd_update)

    # mtp
    p_mtp = sub.add_parser("mtp", help="\u041f\u0435\u0440\u0435\u0434\u0430\u0447\u0430 \u043d\u0430 Switch \u0447\u0435\u0440\u0435\u0437 MTP-\u0440\u0435\u0436\u0438\u043c DBI")
    mtp_sub = p_mtp.add_subparsers(dest="mtp_cmd")
    p_list = mtp_sub.add_parser("list", help="Показать MTP-устройства и хранилища DBI")
    p_list.set_defaults(func=_cmd_mtp)

    p_inst = mtp_sub.add_parser("install", help="Отправить NSP в DBI (SD Card install / NAND install)")
    p_inst.add_argument("nsp", help="Путь к .nsp")
    p_inst.add_argument("--device", help="Имя MTP-устройства (по умолчанию Switch)")
    p_inst.add_argument("--target", choices=("sd", "nand"), default="sd", help="Куда устанавливать: sd или nand")
    p_inst.set_defaults(func=_cmd_mtp)

    p_sd = mtp_sub.add_parser("copy-sd", help="Скопировать switch/ или SD-дерево (LayeredFS) на SD-карту через MTP")
    p_sd.add_argument("path", help="Папка switch/, SD/ (в т.ч. atmosphere/contents/...), либо результат сборки")
    p_sd.add_argument("--device", help="Имя MTP-устройства (по умолчанию Switch)")
    p_sd.add_argument("--remote", default=None, help="Куда копировать внутри SD Card (по умолчанию определяется автоматически: switch/ или корень SD для LayeredFS)")
    p_sd.add_argument("--force", action="store_true", help="Копировать все файлы, даже если на SD уже есть файл того же размера")
    p_sd.set_defaults(func=_cmd_mtp)

    p_ls = mtp_sub.add_parser("ls", help="RomFS Explorer: список файлов папки на SD-карте")
    p_ls.add_argument("path", nargs="?", default="", help="Путь на SD (например, atmosphere/contents/0100.../romfs)")
    p_ls.add_argument("--device", help="Имя MTP-устройства (по умолчанию Switch)")
    p_ls.set_defaults(func=_cmd_mtp)

    p_mkdir = mtp_sub.add_parser("mkdir", help="RomFS Explorer: создать папку на SD-карте")
    p_mkdir.add_argument("path", help="Путь папки на SD (например, atmosphere/contents/0100.../romfs/payload/switch/clx)")
    p_mkdir.add_argument("--device", help="Имя MTP-устройства (по умолчанию Switch)")
    p_mkdir.set_defaults(func=_cmd_mtp)

    p_rm = mtp_sub.add_parser("rm", help="RomFS Explorer: удалить файл/папку на SD-карте")
    p_rm.add_argument("path", help="Путь на SD")
    p_rm.add_argument("--recursive", "-r", action="store_true", help="Удалить папку со всем содержимым")
    p_rm.add_argument("--device", help="Имя MTP-устройства (по умолчанию Switch)")
    p_rm.set_defaults(func=_cmd_mtp)

    p_put = mtp_sub.add_parser("put", help="RomFS Explorer: загрузить/заменить файл или папку на SD-карте через MTP")
    p_put.add_argument("local", help="Локальный файл или папка")
    p_put.add_argument("remote", nargs="?", default="", help="Папка назначения на SD (пусто = корень SD)")
    p_put.add_argument("--name", help="Имя файла на SD (для одного файла; по умолчанию имя локального файла)")
    p_put.add_argument("--device", help="Имя MTP-устройства (по умолчанию Switch)")
    p_put.set_defaults(func=_cmd_mtp)

    p_get = mtp_sub.add_parser("get", help="RomFS Explorer: скачать файл с SD-карты через MTP")
    p_get.add_argument("remote_path", help="Путь файла на SD")
    p_get.add_argument("local", nargs="?", default="", help="Локальный файл или папка назначения (по умолчанию текущая папка)")
    p_get.add_argument("--device", help="Имя MTP-устройства (по умолчанию Switch)")
    p_get.set_defaults(func=_cmd_mtp)

    return parser


def _run_gui() -> int:
    try:
        from .gui import main as gui_main
    except ImportError as exc:
        raise ToolError(f"Не удалось запустить графический интерфейс (tkinter): {exc}") from exc
    return gui_main()


def main(argv: list[str] | None = None) -> int:
    _setup_console()
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        argv = ["gui"]
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    if not hasattr(args, "func"):
        parser.print_help()
        return 2
    try:
        return int(args.func(args) or 0)
    except ToolError as exc:
        print(f"\nОшибка: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nОтменено пользователем.", file=sys.stderr)
        return 130

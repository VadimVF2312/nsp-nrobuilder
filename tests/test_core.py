"""Юнит- и интеграционные тесты nsp-nrobuilder (без реальной консоли и без настоящих ключей).

Запуск из корня инструмента:
    py -3.12 -m unittest discover -s tests -v
"""
from __future__ import annotations

import io
import os
import shutil
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image

from nsp_nrobuilder import nacp, npdm
from nsp_nrobuilder.builder import (
    BuildOptions,
    PatchPackOptions,
    build_nsp,
    build_patch_pack_nsp,
    default_title_id,
    normalize_title_id,
)
from nsp_nrobuilder.errors import ToolError
from nsp_nrobuilder.icon import placeholder_icon, normalize_icon_bytes
from nsp_nrobuilder.nro import parse_nro_reader
from nsp_nrobuilder.patch import inspect_nsp
from nsp_nrobuilder.paths import HACBREWPACK, LOADER_NPDM, LOADER_NSO, find_lz_exe
from nsp_nrobuilder.port import scan_port
from nsp_nrobuilder.switch_paths import (
    join_sd_path,
    layeredfs_payload_rel,
    layeredfs_romfs_rel,
    normalize_sd_rel_path,
    normalize_switch_target,
    switch_game_rel,
)
from nsp_nrobuilder.util import safe_filename

FAKE_KEYS = (
    "header_key = " + "11" * 32 + "\n"
    "key_area_key_application_00 = " + "22" * 16 + "\n"
)


def make_jpeg(color=(200, 80, 40), size=(256, 256)) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def make_nro(nacp_bytes: bytes | None = None, icon_bytes: bytes | None = None, nro_size: int = 0x200) -> bytes:
    body = bytearray(nro_size)
    body[0x10:0x14] = b"NRO0"
    struct.pack_into("<I", body, 0x18, nro_size)
    sections = bytearray()
    base = 0x38

    def add(data: bytes | None) -> tuple[int, int]:
        if not data:
            return 0, 0
        off = base + len(sections)
        sections.extend(data)
        return off, len(data)

    icon_off, icon_size = add(icon_bytes)
    nacp_off, nacp_size = add(nacp_bytes)
    aset_hdr = bytearray(0x38)
    aset_hdr[0:4] = b"ASET"
    struct.pack_into("<I", aset_hdr, 4, 0)
    struct.pack_into("<6Q", aset_hdr, 8, icon_off, icon_size, nacp_off, nacp_size, 0, 0)
    return bytes(body) + bytes(aset_hdr) + bytes(sections)


class NacpTests(unittest.TestCase):
    def test_make_default_flags_and_ids(self):
        tid = "0100a1b2c3d40000"
        data = nacp.make_default_nacp("Тест", "Издатель", "1.2.3", tid)
        self.assertEqual(len(data), 0x4000)
        self.assertEqual(nacp.fields(data), ("Тест", "Издатель", "1.2.3"))
        for slot in range(16):
            self.assertEqual(nacp.get_name(data, slot), "Тест")
            self.assertEqual(nacp.get_publisher(data, slot), "Издатель")
        self.assertEqual(struct.unpack_from("<I", data, 0x302C)[0], 0xFFFF)
        self.assertEqual(data[0x3025], 0)
        self.assertEqual(data[0x3034], 0)
        self.assertEqual(data[0x3035], 0)
        self.assertEqual(data[0x30F1], 0)
        self.assertEqual(data[0x30F0], 2)
        self.assertEqual(data[0x3036], 1)
        self.assertEqual(struct.unpack_from("<Q", data, 0x3038)[0], int(tid, 16))
        self.assertEqual(struct.unpack_from("<Q", data, 0x3070)[0], int(tid, 16) + 0x1000)
        self.assertEqual(struct.unpack_from("<Q", data, 0x3078)[0], int(tid, 16))
        self.assertEqual(data[0x3040:0x3040 + 0x20], nacp.DEFAULT_RATING_AGE)
        self.assertEqual(data[0x3080:0x30A8], b"\x00" * 0x28)
        self.assertEqual(data[0x3148:0x3190], b"\x00" * 0x48)
        self.assertEqual(data[0x3060:0x3065], b"1.2.3")
        self.assertEqual(data[0x3065], 0)

    def test_validate_text_lengths(self):
        with self.assertRaises(ToolError):
            nacp.make_default_nacp("x" * 512, "p", "1", "0100000000000000")
        with self.assertRaises(ToolError):
            nacp.make_default_nacp("t", "p" * 256, "1", "0100000000000000")
        with self.assertRaises(ToolError):
            nacp.make_default_nacp("t", "p", "v" * 17, "0100000000000000")
        # кириллица занимает 2 байта на символ
        with self.assertRaises(ToolError):
            nacp.make_default_nacp("я" * 256, "p", "1", "0100000000000000")

    def test_patch_preserves_localized_names_without_override(self):
        src = bytearray(nacp.make_default_nacp("Original", "Pub", "0.1", "0100000000000000"))
        # заполним второй слот другим языком
        base = 0x300
        src[base:base + 8] = b"Deutsch\x00"
        src[base + 0x200:base + 0x206] = b"PubDE\x00"
        out = nacp.patch_nacp(bytes(src), version="2.0", tid_hex="0100000000001000")
        self.assertEqual(nacp.get_name(out, 0), "Original")
        self.assertEqual(nacp.get_name(out, 1), "Deutsch")
        self.assertEqual(nacp.get_publisher(out, 1), "PubDE")
        self.assertEqual(nacp.get_version(out), "2.0")
        self.assertEqual(struct.unpack_from("<Q", out, 0x3038)[0], 0x0100000000001000)

    def test_patch_override_all_slots(self):
        src = nacp.make_default_nacp("Original", "Pub", "0.1", "0100000000000000")
        out = nacp.patch_nacp(src, title="Новое", publisher="Новый", version="1.0",
                              tid_hex="0100000000002000")
        for slot in range(16):
            self.assertEqual(nacp.get_name(out, slot), "Новое")
            self.assertEqual(nacp.get_publisher(out, slot), "Новый")
        self.assertEqual(struct.unpack_from("<I", out, 0x302C)[0], 0xFFFF)


class NpdmTests(unittest.TestCase):
    def test_patch_loader_npdm(self):
        raw = LOADER_NPDM.read_bytes()
        tid = "019dc56d2e82e000"
        patched = npdm.patch_npdm(raw, tid)
        info = npdm.inspect_npdm(patched)
        self.assertEqual(info["address_space_type"], 3)
        self.assertTrue(info["is_64_bit"])
        self.assertEqual(info["aci0_cpus"], (0, 3))
        self.assertEqual(info["acid_cpus"], (0, 3))
        self.assertEqual(info["aci0_priorities"], (28, 59))
        self.assertEqual(info["acid_priorities"], (28, 59))
        self.assertEqual(info["program_id"], int(tid, 16))
        self.assertEqual(info["title_id_range_min"], int(tid, 16))
        self.assertEqual(info["title_id_range_max"], int(tid, 16))

    def test_bad_npdm(self):
        with self.assertRaises(ToolError):
            npdm.patch_npdm(b"XXXX" + b"\x00" * 0x100, "019dc56d2e82e000")


class NroAndPortTests(unittest.TestCase):
    def test_parse_nro_reader(self):
        n = nacp.make_default_nacp("Game", "Studio", "9.9", "0100000000000000")
        icon = make_jpeg()
        raw = make_nro(n, icon)
        info = parse_nro_reader(io.BytesIO(raw), len(raw), "test.nro")
        self.assertTrue(info.has_aset)
        self.assertEqual(info.name, "Game")
        self.assertEqual(info.publisher, "Studio")
        self.assertEqual(info.version, "9.9")
        self.assertEqual(info.icon, icon)
        self.assertEqual(info.size, 0x200)
        with self.assertRaises(ToolError):
            parse_nro_reader(io.BytesIO(b"\x00" * 0x100), 0x100, "bad.nro")

    def test_scan_folder_variants(self):
        n = nacp.make_default_nacp("My Game", "My Pub", "1.0", "0100000000000000")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # обёртка с switch/ и мусором
            port_dir = root / "wrap" / "Deep" / "switch" / "mygame"
            port_dir.mkdir(parents=True)
            (port_dir / "mygame.nro").write_bytes(make_nro(n))
            (port_dir / "extra.bin").write_bytes(b"12345")
            (port_dir / "__MACOSX").mkdir()
            (port_dir / "__MACOSX" / "junk.nro").write_bytes(b"junk")
            (port_dir / ".DS_Store").write_bytes(b"junk")
            port = scan_port(root / "wrap")
            self.assertEqual(port.kind, "folder")
            self.assertEqual(port.nro_rel, "mygame/mygame.nro")
            self.assertEqual(port.nro.name, "My Game")
            self.assertEqual(port.sd_path, "sdmc:/switch/mygame/mygame.nro")
            rels = [f.rel for f in port.files]
            self.assertIn("mygame/extra.bin", rels)
            self.assertFalse(any("__MACOSX" in r or ".DS_Store" in r for r in rels))

            # папка без switch/ — оборачивается в switch/<имя>/
            plain = root / "plain"
            plain.mkdir()
            (plain / "game.nro").write_bytes(make_nro(n))
            (plain / "data.txt").write_bytes(b"abc")
            port2 = scan_port(plain)
            self.assertEqual(port2.nro_rel, "plain/game.nro")
            self.assertEqual(port2.sd_path, "sdmc:/switch/plain/game.nro")

            # одиночный .nro
            single = root / "Some Game.nro"
            single.write_bytes(make_nro(n))
            port3 = scan_port(single)
            self.assertEqual(port3.kind, "nro")
            self.assertEqual(port3.sd_path, "sdmc:/switch/Some_Game/Some Game.nro")

    def test_scan_zip_and_main_nro_selection(self):
        n1 = make_nro(nacp.make_default_nacp("Tool", "Pub", "1.0", "0100000000000000"))
        n2 = make_nro(nacp.make_default_nacp("Main", "Pub", "1.0", "0100000000000000"), nro_size=0x400)
        with tempfile.TemporaryDirectory() as td:
            zp = Path(td) / "port.zip"
            with zipfile.ZipFile(zp, "w") as zf:
                zf.writestr("PortName/switch/app/tool.nro", n1)
                zf.writestr("PortName/switch/app/main.nro", n2)
                zf.writestr("PortName/switch/app/config.txt", "hello")
                zf.writestr("PortName/__MACOSX/switch/app/._main.nro", b"junk")
            port = scan_port(zp)
            self.assertEqual(port.kind, "zip")
            self.assertEqual(port.nro_rel, "app/main.nro")
            self.assertEqual(port.nro.name, "Main")
            rels = sorted(f.rel for f in port.files)
            self.assertEqual(rels, ["app/config.txt", "app/main.nro", "app/tool.nro"])
            # явный выбор главного NRO
            port2 = scan_port(zp, main_nro="app/tool.nro")
            self.assertEqual(port2.nro_rel, "app/tool.nro")
            self.assertEqual(port2.nro.name, "Tool")
            # через короткое имя
            port3 = scan_port(zp, main_nro="tool.nro")
            self.assertEqual(port3.nro_rel, "app/tool.nro")
            with self.assertRaises(ToolError):
                scan_port(zp, main_nro="nope.nro")

    def test_payload_selection(self):
        n = make_nro(nacp.make_default_nacp("Main", "Pub", "1.0", "0100000000000000"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "switch"
            (root / "game" / "sub").mkdir(parents=True)
            (root / "game" / "game.nro").write_bytes(n)
            (root / "game" / "sub" / "data.bin").write_bytes(b"x" * 10)
            (root / "other").mkdir()
            (root / "other" / "other.nro").write_bytes(n)
            (root / "other" / "big.bin").write_bytes(b"y" * 100)
            port = scan_port(Path(td))
            self.assertEqual(port.nro_rel, "game/game.nro")
            self.assertEqual(sorted(f.rel for f in port.payload_files()),
                             ["game/game.nro", "game/sub/data.bin"])
            self.assertLess(port.payload_bytes(), port.total_bytes)

    def test_embed_limit_allows_over_4gb(self):
        from nsp_nrobuilder.port import MAX_EMBED_BYTES, SwitchFile
        self.assertGreater(MAX_EMBED_BYTES, 4 * 1024**3)
        self.assertLess(4_500_000_000, MAX_EMBED_BYTES)
        n = make_nro(nacp.make_default_nacp("Main", "Pub", "1.0", "0100000000000000"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "switch"
            (root / "demo").mkdir(parents=True)
            (root / "demo" / "demo.nro").write_bytes(n)
            port = scan_port(Path(td))
            port.files.append(SwitchFile("demo/big.bin", MAX_EMBED_BYTES + 1, Path("big.bin")))
            out = Path(td) / "payload_out"
            with self.assertRaises(ToolError) as cm:
                port.extract_payload(out)
            self.assertIn("слишком велики", str(cm.exception))
            self.assertFalse(out.exists())


class HelperTests(unittest.TestCase):
    def test_title_id(self):
        self.assertEqual(normalize_title_id("0x019DC56D2E82E000"), "019dc56d2e82e000")
        for bad in ("", "1234", "zzzzzzzzzzzzzzzz", "0010000000000000", "ff00000000000000"):
            with self.assertRaises(ToolError):
                normalize_title_id(bad)

    def test_safe_filename(self):
        self.assertEqual(safe_filename('Conker: Live & Reloaded? "X"'), "Conker - Live & Reloaded_ _X_")
        self.assertEqual(safe_filename("  ...  "), "port")

    def test_icons(self):
        raw = placeholder_icon("Test Game")
        im = Image.open(io.BytesIO(raw))
        self.assertEqual(im.format, "JPEG")
        self.assertEqual(im.size, (256, 256))
        self.assertEqual(im.mode, "RGB")
        self.assertFalse(im.getexif())
        png = io.BytesIO()
        Image.new("RGBA", (64, 300), (10, 20, 30, 128)).save(png, format="PNG")
        out = normalize_icon_bytes(png.getvalue())
        im2 = Image.open(io.BytesIO(out))
        self.assertEqual((im2.format, im2.size, im2.mode), ("JPEG", (256, 256), "RGB"))
        with self.assertRaises(ToolError):
            normalize_icon_bytes(b"not an image")


class SwitchPathTests(unittest.TestCase):
    def test_layeredfs_paths_use_lowercase_title_id(self):
        tid = "0100A1B2C3D40000"
        self.assertEqual(
            layeredfs_romfs_rel(tid),
            "atmosphere/contents/0100a1b2c3d40000/romfs",
        )
        self.assertEqual(
            layeredfs_payload_rel(tid, "switch/Clx"),
            "atmosphere/contents/0100a1b2c3d40000/romfs/payload/switch/Clx",
        )
        self.assertEqual(switch_game_rel("switch/clx/"), "switch/clx")
        self.assertEqual(join_sd_path("a", "/b/", "c"), "a/b/c")

    def test_sd_path_validation(self):
        self.assertEqual(normalize_sd_rel_path("\\atmosphere\\contents\\x\\"), "atmosphere/contents/x")
        self.assertEqual(normalize_sd_rel_path("sdmc:/switch/clx", allow_empty=True), "switch/clx")
        self.assertEqual(normalize_sd_rel_path("", allow_empty=True), "")
        for bad in ("../evil", "a/../../b", "a:b", ""):
            with self.assertRaises(ToolError):
                normalize_sd_rel_path(bad)
        with self.assertRaises(ToolError):
            normalize_switch_target("")

    def test_resolve_sd_copy_source(self):
        from nsp_nrobuilder import mtp

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            sd = root / "result" / "SD"
            (sd / "atmosphere" / "contents" / "0100a1b2c3d40000" / "romfs").mkdir(parents=True)
            (sd / "atmosphere" / "contents" / "0100a1b2c3d40000" / "romfs" / "overlayFirst").write_bytes(b"1")
            self.assertEqual(mtp.resolve_sd_copy_source(sd), (sd, ""))
            self.assertEqual(mtp.resolve_sd_copy_source(root / "result"), (sd, ""))

            sw = root / "port" / "switch" / "clx"
            sw.mkdir(parents=True)
            self.assertEqual(mtp.resolve_sd_copy_source(root / "port" / "switch"), (root / "port" / "switch", "switch"))
            self.assertEqual(mtp.resolve_sd_copy_source(root / "port"), (root / "port" / "switch", "switch"))
            self.assertEqual(mtp.resolve_sd_copy_source(sw), (sw, "switch"))

            atmo = root / "atmosphere"
            atmo.mkdir()
            self.assertEqual(mtp.resolve_sd_copy_source(atmo), (atmo, "atmosphere"))

            plain = root / "clx"
            plain.mkdir()
            self.assertEqual(mtp.resolve_sd_copy_source(plain), (plain, "switch"))

            both = root / "sdroot"
            (both / "atmosphere").mkdir(parents=True)
            (both / "switch").mkdir()
            self.assertEqual(mtp.resolve_sd_copy_source(both), (both, ""))

    def test_cli_parsers_for_layeredfs_and_explorer(self):
        from nsp_nrobuilder.cli import build_parser

        parser = build_parser()
        args = parser.parse_args([
            "patch-pack", "--target", "clx", "--title-id", "0100A1B2C3D40000", "file.bin",
        ])
        self.assertEqual(args.apply_mode, "auto")
        self.assertEqual(args.title_id, "0100A1B2C3D40000")
        for argv, cmd in (
            (["mtp", "ls", "atmosphere/contents"], "ls"),
            (["mtp", "mkdir", "atmosphere/contents/x"], "mkdir"),
            (["mtp", "rm", "switch/clx/old.bin", "-r"], "rm"),
            (["mtp", "put", "local.bin", "switch/clx"], "put"),
            (["mtp", "get", "switch/clx/a.bin", "out.bin"], "get"),
            (["mtp", "copy-sd", "out/SD"], "copy-sd"),
        ):
            parsed = parser.parse_args(argv)
            self.assertEqual(parsed.mtp_cmd, cmd)


class LayeredFSPatchPackTests(unittest.TestCase):
    def _files(self, td: Path):
        f1 = td / "config.ini"
        f1.write_text("new-config", encoding="utf-8")
        d = td / "data"
        (d / "sub").mkdir(parents=True)
        (d / "one.txt").write_text("one", encoding="utf-8")
        (d / "sub" / "two.bin").write_bytes(b"\x01\x02")
        return f1, d

    def test_layeredfs_patch_pack_without_base_nsp(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            f1, d = self._files(td)
            res = build_patch_pack_nsp(PatchPackOptions(
                target_switch_dir="clx",
                files=[(f1, "config.ini"), (d, "data")],
                output_dir=td / "out",
                title_id="0100A1B2C3D40000",
                apply_mode="layeredfs",
            ))
            self.assertEqual(res.apply_mode, "layeredfs")
            self.assertIsNone(res.nsp_path)
            self.assertIsNone(res.lz_nsp_path)
            self.assertIsNone(res.plain_nsp_path)
            self.assertEqual(res.nsp_size, 0)
            self.assertEqual(res.title_id, "0100a1b2c3d40000")
            self.assertEqual(res.target_switch_dir, "clx")
            self.assertEqual(res.file_count, 3)
            self.assertEqual(res.total_bytes, len("new-config") + len("one") + 2)
            self.assertFalse(any(res.out_dir.glob("*.nsp")))
            self.assertIsNotNone(res.sd_root)
            romfs = res.sd_root / "atmosphere" / "contents" / "0100a1b2c3d40000" / "romfs"
            self.assertTrue(romfs.is_dir())
            self.assertEqual((romfs / "overlayFirst").read_bytes(), b"1")
            payload = romfs / "payload" / "switch" / "clx"
            self.assertEqual((payload / "config.ini").read_text(encoding="utf-8"), "new-config")
            self.assertEqual((payload / "data" / "one.txt").read_text(encoding="utf-8"), "one")
            self.assertEqual((payload / "data" / "sub" / "two.bin").read_bytes(), b"\x01\x02")
            note = (res.out_dir / "УСТАНОВКА_ПАТЧ.txt").read_text(encoding="utf-8-sig")
            self.assertIn("LayeredFS", note)
            self.assertIn("0100a1b2c3d40000", note)
            self.assertIn("overlayFirst", note)
            self.assertIn("RomFS Explorer", note)
            # Никаких ключей/исходного NSP не требовалось.
            self.assertFalse((td / "out" / "keys.dat").exists())

    def test_layeredfs_is_default_without_base_and_requires_title_id(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            f1, _d = self._files(td)
            res = build_patch_pack_nsp(PatchPackOptions(
                target_switch_dir="switch/clx",
                files=[(f1, "config.ini")],
                output_dir=td / "out",
                title_id="0100a1b2c3d40000",
            ))
            self.assertEqual(res.apply_mode, "layeredfs")
            self.assertIsNone(res.nsp_path)
            self.assertEqual(res.target_switch_dir, "clx")
            with self.assertRaises(ToolError) as cm:
                build_patch_pack_nsp(PatchPackOptions(
                    target_switch_dir="clx",
                    files=[(f1, "config.ini")],
                    output_dir=td / "out2",
                    apply_mode="auto",
                ))
            self.assertIn("Title ID", str(cm.exception))


class BuildIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (HACBREWPACK.is_file() and LOADER_NSO.is_file() and LOADER_NPDM.is_file()):
            raise unittest.SkipTest("нет собранных компонентов (hacbrewpack/assets) в корне инструмента")

    def _make_tree(self, td: Path) -> tuple[Path, Path]:
        keys = td / "keys.dat"
        keys.write_text(FAKE_KEYS, encoding="ascii")
        sw = td / "port" / "switch"
        (sw / "demo" / "data").mkdir(parents=True)
        nro = make_nro(nacp.make_default_nacp("Demo Game", "Demo Pub", "0.9", "0100000000000000"),
                       make_jpeg())
        (sw / "demo" / "demo.nro").write_bytes(nro)
        (sw / "demo" / "data" / "file.txt").write_text("payload!", encoding="utf-8")
        return td / "port", keys

    def test_forwarder_build(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, keys = self._make_tree(td)
            out = td / "out"
            res = build_nsp(BuildOptions(input_path=src, output_dir=out, mode="forwarder", keys_path=keys))
            self.assertTrue(res.nsp_path.is_file())
            self.assertLess(res.nsp_path.stat().st_size, 1024 * 1024)  # ярлык ~300 КБ
            self.assertEqual(res.title, "Demo Game")
            self.assertEqual(res.publisher, "Demo Pub")
            self.assertEqual(res.version, "0.9")
            self.assertEqual(res.title_id, default_title_id(res.port))
            self.assertIsNotNone(res.sd_dir)
            self.assertTrue((res.sd_dir / "switch" / "demo" / "demo.nro").is_file())
            self.assertTrue((res.sd_dir / "switch" / "demo" / "data" / "file.txt").is_file())
            self.assertTrue((res.out_dir / "УСТАНОВКА.txt").is_file())
            note = (res.out_dir / "УСТАНОВКА.txt").read_text(encoding="utf-8-sig")
            self.assertIn("форвардер", note.lower())

    def test_embed_build_with_overrides(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, keys = self._make_tree(td)
            out = td / "out"
            res = build_nsp(BuildOptions(
                input_path=src, output_dir=out, mode="embed", keys_path=keys,
                title="My Title", publisher="Me", version="2.0", title_id="0100aabbccdd0000",
                copy_sd=False, keep_temp=True,
            ))
            tmp_dir = None
            try:
                self.assertTrue(res.nsp_path.is_file())
                self.assertGreater(res.nsp_path.stat().st_size, 0x10000)
                self.assertEqual(res.title, "My Title")
                self.assertEqual(res.title_id, "0100aabbccdd0000")
                self.assertIsNone(res.sd_dir)
                self.assertFalse((res.out_dir / "SD").exists())
                self.assertIn("[0100AABBCCDD0000]", res.out_dir.name)

                # RomFS встроенного NSP: nextNroPath/nextArgv + payload/switch/<port>/...
                marker = next(m for m in res.logs if m.startswith("Временная папка сохранена: "))
                tmp_dir = Path(marker.removeprefix("Временная папка сохранена: "))
                romfs = tmp_dir / "build" / "romfs"
                self.assertEqual(
                    (romfs / "nextNroPath").read_bytes(), b"sdmc:/switch/demo/demo.nro"
                )
                self.assertEqual(
                    (romfs / "nextArgv").read_bytes(), b"sdmc:/switch/demo/demo.nro"
                )
                self.assertTrue((romfs / "payload" / "switch" / "demo" / "demo.nro").is_file())
                self.assertEqual(
                    (romfs / "payload" / "switch" / "demo" / "data" / "file.txt").read_text(encoding="utf-8"),
                    "payload!",
                )
                self.assertFalse((romfs / "payload_id").exists())

                note = (res.out_dir / "УСТАНОВКА.txt").read_text(encoding="utf-8-sig")
                self.assertIn("RomFS", note)
                self.assertIn("overlay", note)
                self.assertNotIn("self-extracting", note)
            finally:
                if tmp_dir is not None:
                    shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_embed_build_with_lz_replaces_plain(self):
        if find_lz_exe() is None:
            self.skipTest("HacBrewPackLZ (bin/hacbrewpacklz.exe) не найден")
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, keys = self._make_tree(td)
            out = td / "out"
            res = build_nsp(BuildOptions(
                input_path=src, output_dir=out, mode="embed", keys_path=keys,
                compress_lz=True, copy_sd=False,
            ))
            self.assertIsNotNone(res.lz_nsp_path)
            # сжатый NSP — основной артефакт для Switch, несжатый удалён
            self.assertEqual(res.nsp_path, res.lz_nsp_path)
            self.assertIsNone(res.plain_nsp_path)
            self.assertEqual(list(res.out_dir.glob("*.nsp")), [res.nsp_path])
            self.assertIn("LZ4", res.nsp_path.name)
            self.assertEqual(res.nsp_size, res.nsp_path.stat().st_size)
            note = (res.out_dir / "УСТАНОВКА.txt").read_text(encoding="utf-8-sig")
            self.assertIn("устанавливайте именно его", note)
            self.assertIn("удалён", note)
            self.assertIn("RomFS", note)
            self.assertFalse((res.out_dir / "SD").exists())

            # с --keep-plain несжатый остаётся рядом, но основной всё равно сжатый
            res2 = build_nsp(BuildOptions(
                input_path=src, output_dir=out, mode="embed", keys_path=keys,
                title="Keep Plain", compress_lz=True, keep_plain=True, copy_sd=False,
            ))
            self.assertEqual(res2.nsp_path, res2.lz_nsp_path)
            self.assertIsNotNone(res2.plain_nsp_path)
            self.assertNotEqual(res2.plain_nsp_path, res2.nsp_path)
            self.assertTrue(res2.plain_nsp_path.is_file())
            self.assertEqual(len(list(res2.out_dir.glob("*.nsp"))), 2)

    def test_patch_install_over_embed(self):
        if find_lz_exe() is None:
            self.skipTest("HacBrewPackLZ (bin/hacbrewpacklz.exe) не найден")
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, keys = self._make_tree(td)
            base = build_nsp(BuildOptions(
                input_path=src, output_dir=td / "base", mode="embed", keys_path=keys, copy_sd=False,
            ))
            new_file = td / "new_config.ini"
            new_file.write_text("patched-config", encoding="utf-8")
            extra = td / "extra.bin"
            extra.write_bytes(b"\x01\x02\x03")
            res = build_patch_pack_nsp(PatchPackOptions(
                target_switch_dir="",
                files=[(new_file, "data/file.txt"), (extra, "data/sub/extra.bin")],
                output_dir=td / "patched",
                keys_path=keys,
                compress_lz=False,
                apply_mode="install_over",
                base_nsp=base.nsp_path,
            ))
            self.assertEqual(res.apply_mode, "install_over")
            self.assertTrue(res.base_had_payload)
            self.assertEqual(res.target_switch_dir, "demo")
            self.assertEqual(res.title_id, base.title_id)
            self.assertEqual(res.title, base.title)
            self.assertEqual(res.version, base.version)
            self.assertTrue(base.nsp_path.is_file())
            self.assertNotEqual(res.nsp_path, base.nsp_path)
            self.assertTrue((res.out_dir / "УСТАНОВКА_ПАТЧ.txt").is_file())

            info = inspect_nsp(res.nsp_path, keys_path=keys)
            try:
                root = info.extracted_dir
                self.assertEqual(info.title_id, base.title_id)
                self.assertEqual(info.title, base.title)
                demo = root / "romfs" / "payload" / "switch" / "demo"
                self.assertEqual((demo / "data" / "file.txt").read_text(encoding="utf-8"), "patched-config")
                self.assertEqual((demo / "data" / "sub" / "extra.bin").read_bytes(), b"\x01\x02\x03")
                self.assertTrue((demo / "demo.nro").is_file())
                self.assertTrue((root / "romfs" / "overlayFirst").is_file())
                self.assertFalse((root / "romfs" / "patchApply").exists())
                # загрузчик в пересобранном NSP обновлён до актуальной версии
                self.assertEqual((root / "exefs" / "main").read_bytes(), LOADER_NSO.read_bytes())
                npdm_info = npdm.inspect_npdm((root / "exefs" / "main.npdm").read_bytes())
                self.assertEqual(npdm_info["program_id"], int(base.title_id, 16))
                self.assertEqual(npdm_info["title_id_range_min"], int(base.title_id, 16))
                # версия содержимого (content meta) повышена: v0 -> v1
                self.assertTrue(root.name.endswith("[v1]"), root.name)
                self.assertIn("[v1]", res.nsp_path.name)
                self.assertNotIn("[LZ4]", res.nsp_path.name)
                self.assertEqual(res.plain_nsp_path, res.nsp_path)
                self.assertIsNone(res.lz_nsp_path)
            finally:
                shutil.rmtree(info.extracted_dir.parent, ignore_errors=True)

    def test_patch_install_over_forwarder(self):
        if find_lz_exe() is None:
            self.skipTest("HacBrewPackLZ (bin/hacbrewpacklz.exe) не найден")
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, keys = self._make_tree(td)
            base = build_nsp(BuildOptions(
                input_path=src, output_dir=td / "base", mode="forwarder", keys_path=keys, copy_sd=False,
            ))
            new_file = td / "file.txt"
            new_file.write_text("forwarder-patch", encoding="utf-8")
            res = build_patch_pack_nsp(PatchPackOptions(
                target_switch_dir="demo",
                files=[(new_file, "data/file.txt")],
                output_dir=td / "patched",
                keys_path=keys,
                compress_lz=False,
                apply_mode="install_over",
                base_nsp=base.nsp_path,
            ))
            self.assertEqual(res.apply_mode, "install_over")
            self.assertFalse(res.base_had_payload)
            self.assertEqual(res.title_id, base.title_id)

            info = inspect_nsp(res.nsp_path, keys_path=keys)
            try:
                root = info.extracted_dir
                demo = root / "romfs" / "payload" / "switch" / "demo"
                self.assertEqual((demo / "data" / "file.txt").read_text(encoding="utf-8"), "forwarder-patch")
                self.assertFalse((demo / "demo.nro").exists())
                self.assertTrue((root / "romfs" / "patchApply").is_file())
                self.assertFalse((root / "romfs" / "overlayFirst").exists())
                self.assertEqual(
                    (root / "romfs" / "nextNroPath").read_text(encoding="utf-8"),
                    "sdmc:/switch/demo/demo.nro",
                )
                self.assertEqual((root / "exefs" / "main").read_bytes(), LOADER_NSO.read_bytes())
                npdm_info = npdm.inspect_npdm((root / "exefs" / "main.npdm").read_bytes())
                self.assertEqual(npdm_info["program_id"], int(base.title_id, 16))
                self.assertTrue(root.name.endswith("[v1]"), root.name)
            finally:
                shutil.rmtree(info.extracted_dir.parent, ignore_errors=True)

    def test_patch_install_over_lz_chain_bumps_title_version(self):
        if find_lz_exe() is None:
            self.skipTest("HacBrewPackLZ (bin/hacbrewpacklz.exe) не найден")
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, keys = self._make_tree(td)
            base = build_nsp(BuildOptions(
                input_path=src, output_dir=td / "base", mode="embed", keys_path=keys, copy_sd=False,
            ))
            f1 = td / "one.txt"
            f1.write_text("one", encoding="utf-8")
            p1 = build_patch_pack_nsp(PatchPackOptions(
                target_switch_dir="",
                files=[(f1, "data/file.txt")],
                output_dir=td / "p1",
                keys_path=keys,
                compress_lz=True,
                apply_mode="install_over",
                base_nsp=base.nsp_path,
            ))
            self.assertEqual(p1.lz_nsp_path, p1.nsp_path)
            self.assertIsNone(p1.plain_nsp_path)
            self.assertIn("[v1][LZ4]", p1.nsp_path.name)
            info1 = inspect_nsp(p1.nsp_path, keys_path=keys)
            try:
                self.assertTrue(info1.extracted_dir.name.endswith("[v1]"), info1.extracted_dir.name)
                self.assertEqual(
                    (info1.extracted_dir / "romfs" / "payload" / "switch" / "demo" / "data" / "file.txt")
                    .read_text(encoding="utf-8"),
                    "one",
                )
            finally:
                shutil.rmtree(info1.extracted_dir.parent, ignore_errors=True)

            # повторный патч от предыдущего патча ещё повышает версию содержимого
            f2 = td / "two.txt"
            f2.write_text("two", encoding="utf-8")
            p2 = build_patch_pack_nsp(PatchPackOptions(
                target_switch_dir="",
                files=[(f2, "data/file.txt")],
                output_dir=td / "p2",
                keys_path=keys,
                compress_lz=False,
                apply_mode="install_over",
                base_nsp=p1.nsp_path,
            ))
            self.assertIsNone(p2.lz_nsp_path)
            self.assertEqual(p2.plain_nsp_path, p2.nsp_path)
            self.assertIn("[v2]", p2.nsp_path.name)
            info2 = inspect_nsp(p2.nsp_path, keys_path=keys)
            try:
                self.assertTrue(info2.extracted_dir.name.endswith("[v2]"), info2.extracted_dir.name)
                self.assertEqual(
                    (info2.extracted_dir / "romfs" / "payload" / "switch" / "demo" / "data" / "file.txt")
                    .read_text(encoding="utf-8"),
                    "two",
                )
            finally:
                shutil.rmtree(info2.extracted_dir.parent, ignore_errors=True)

    def test_overlay_and_sd_copy_patch_titles_build(self):
        if find_lz_exe() is None:
            self.skipTest("HacBrewPackLZ (bin/hacbrewpacklz.exe) не найден")
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            _src, keys = self._make_tree(td)
            f1 = td / "extra.txt"
            f1.write_text("extra", encoding="utf-8")
            cases = [
                ("overlay", "overlay", False),
                ("sd-copy", "sd_copy", True),
                ("sd_copy", "sd_copy", True),
            ]
            for idx, (raw_mode, norm_mode, has_patch_apply) in enumerate(cases):
                res = build_patch_pack_nsp(PatchPackOptions(
                    target_switch_dir="switch/demo",
                    files=[(f1, "data/extra.txt")],
                    output_dir=td / f"out{idx}",
                    keys_path=keys,
                    compress_lz=False,
                    apply_mode=raw_mode,
                    title_id="0100a1b2c3d40000",
                ))
                self.assertEqual(res.apply_mode, norm_mode)
                self.assertTrue(res.nsp_path.is_file())
                self.assertEqual(res.target_switch_dir, "demo")
                self.assertEqual(res.file_count, 1)
                info = inspect_nsp(res.nsp_path, keys_path=keys)
                try:
                    romfs = info.extracted_dir / "romfs"
                    self.assertEqual((romfs / "overlayFirst").is_file(), not has_patch_apply)
                    self.assertEqual((romfs / "patchApply").is_file(), has_patch_apply)
                    self.assertEqual(
                        (romfs / "payload" / "switch" / "demo" / "data" / "extra.txt").read_text(encoding="utf-8"),
                        "extra",
                    )
                finally:
                    shutil.rmtree(info.extracted_dir.parent, ignore_errors=True)

    def test_missing_keys(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src, _keys = self._make_tree(td)
            old = os.environ.pop("SWITCH_PROD_KEYS", None)
            try:
                if (ROOT / "prod.keys").exists() or (ROOT / "keys.dat").exists() or (
                    Path.home() / ".switch" / "prod.keys"
                ).exists():
                    self.skipTest("на машине есть настоящие ключи — проверка отсутствия ключей пропущена")
                with self.assertRaises(ToolError):
                    build_nsp(BuildOptions(input_path=src, output_dir=td / "out", mode="forwarder",
                                           keys_path=td / "nope.keys"))
            finally:
                if old is not None:
                    os.environ["SWITCH_PROD_KEYS"] = old


if __name__ == "__main__":
    unittest.main(verbosity=2)

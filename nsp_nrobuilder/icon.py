from __future__ import annotations

import io
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .errors import ToolError

ICON_SIZE = 256


def _fresh_jpeg(img: Image.Image) -> bytes:
    img = img.convert("RGB")
    if img.size != (ICON_SIZE, ICON_SIZE):
        resample = getattr(Image, "Resampling", Image).LANCZOS
        img = img.resize((ICON_SIZE, ICON_SIZE), resample)
    # Новое изображение без EXIF/ICC и прочих метаданных, которые ломают иконку на Switch
    clean = Image.new("RGB", (ICON_SIZE, ICON_SIZE), (0, 0, 0))
    clean.paste(img, (0, 0))
    buf = io.BytesIO()
    clean.save(buf, format="JPEG", quality=98, subsampling=2, optimize=True)
    return buf.getvalue()


def normalize_icon_bytes(data: bytes, *, label: str = "иконка") -> bytes:
    try:
        src = Image.open(io.BytesIO(data))
        src.load()
    except Exception as exc:
        raise ToolError(f"Не удалось прочитать {label}: {exc}") from exc
    if src.mode in ("RGBA", "LA", "P"):
        rgba = src.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (30, 34, 48))
        bg.paste(rgba, mask=rgba.split()[-1])
        src = bg
    return _fresh_jpeg(src)


def normalize_icon_file(path: Path | str) -> bytes:
    p = Path(path)
    if not p.is_file():
        raise ToolError(f"Файл иконки не найден: {p}")
    try:
        data = p.read_bytes()
    except OSError as exc:
        raise ToolError(f"Не удалось прочитать иконку {p}: {exc}") from exc
    return normalize_icon_bytes(data, label=f"иконку {p.name}")


def _load_font(size: int):
    candidates = [
        Path(r"C:\Windows\Fonts\segoeuib.ttf"),
        Path(r"C:\Windows\Fonts\arialbd.ttf"),
        Path(r"C:\Windows\Fonts\calibrib.ttf"),
        Path(r"C:\Windows\Fonts\tahomabd.ttf"),
    ]
    for c in candidates:
        if c.is_file():
            try:
                return ImageFont.truetype(str(c), size)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=size)
    except Exception:
        return ImageFont.load_default()


def _initials(title: str) -> str:
    words = []
    for w in title.replace(":", " ").replace("-", " ").replace("_", " ").split():
        w = "".join(ch for ch in w if ch.isalnum())
        if w:
            words.append(w)
    if not words:
        return "NX"
    if len(words) == 1:
        return words[0][:2].upper()
    return (words[0][0] + words[1][0]).upper()


def placeholder_icon(title: str = "") -> bytes:
    """Рисует простую иконку-заглушку (без чужих ассетов)."""
    img = Image.new("RGB", (ICON_SIZE, ICON_SIZE), (20, 26, 54))
    draw = ImageDraw.Draw(img)
    top = (24, 40, 96)
    bottom = (98, 24, 104)
    for y in range(ICON_SIZE):
        t = y / (ICON_SIZE - 1)
        color = tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
        draw.line([(0, y), (ICON_SIZE, y)], fill=color)
    # рамка
    draw.rounded_rectangle((14, 14, ICON_SIZE - 15, ICON_SIZE - 15), radius=26, outline=(255, 255, 255), width=4)
    letters = _initials(title)
    font_big = _load_font(104)
    try:
        bbox = draw.textbbox((0, 0), letters, font=font_big)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.text(
            ((ICON_SIZE - tw) / 2 - bbox[0], (ICON_SIZE - th) / 2 - bbox[1] - 8),
            letters,
            font=font_big,
            fill=(255, 255, 255),
        )
    except Exception:
        draw.text((48, 96), letters, fill=(255, 255, 255))
    font_small = _load_font(22)
    label = "nsp-nrobuilder"
    try:
        bbox = draw.textbbox((0, 0), label, font=font_small)
        draw.text(((ICON_SIZE - (bbox[2] - bbox[0])) / 2, ICON_SIZE - 46), label, font=font_small, fill=(225, 230, 255))
    except Exception:
        draw.text((88, 214), label, fill=(225, 230, 255))
    return _fresh_jpeg(img)


def make_icon(icon_path: Path | str | None, source_icon: bytes | None, title: str) -> bytes:
    if icon_path:
        return normalize_icon_file(icon_path)
    if source_icon:
        try:
            return normalize_icon_bytes(source_icon, label="иконку из NRO")
        except ToolError:
            # Битые иконки в NRO не должны срывать сборку — берём заглушку
            return placeholder_icon(title)
    return placeholder_icon(title)

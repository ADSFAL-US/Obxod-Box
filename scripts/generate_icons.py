"""Генерация всех иконок приложения из assets/logo500x500.png.

Источник — единственный файл assets/logo500x500.png (тёмный куб на сером фоне).
Скрипт создаёт:

  assets/icon.ico                     Windows: окно, трей, ярлыки, установщик
  assets/icon.png                     Linux: окно и трей (256x256)
  assets/icons/hicolor/<N>x<N>/apps/obxod-box.png   Linux hicolor (16..512)
  packaging/android/res/mipmap-*/ic_launcher.png          Android legacy
  packaging/android/res/mipmap-*/ic_launcher_round.png    Android round
  packaging/android/res/mipmap-*/ic_launcher_foreground.png  adaptive foreground
  packaging/android/res/mipmap-*/splash.png               splash (прозрачный)

Запуск: python scripts/generate_icons.py
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "assets" / "logo500x500.png"

# Фон логотипа — однотонный серый (#3a3a3a). Всё, что светлее порога,
# считаем фоном и делаем прозрачным (для adaptive/splash-вариантов).
BG_LUMA = 59.0
BG_THRESHOLD = 40

# Android: тёмный фон приложения и светлые штрихи (как в startup-анимации).
ANDROID_BG = (45, 45, 45)
ANDROID_STROKE = (190, 195, 202)

ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)
LINUX_SIZES = (16, 24, 32, 48, 64, 128, 256, 512)

# Android: плотность -> (legacy, round, foreground, splash)
ANDROID_SIZES = {
    "mdpi": (48, 108, 160),
    "hdpi": (72, 162, 240),
    "xhdpi": (96, 216, 320),
    "xxhdpi": (144, 324, 480),
    "xxxhdpi": (192, 432, 640),
}


def _load_source() -> Image.Image:
    if not SOURCE.exists():
        raise SystemExit(f"logo not found: {SOURCE}")
    return Image.open(SOURCE).convert("RGB")


def _square_icon(src: Image.Image, size: int) -> Image.Image:
    """Обычная квадратная иконка: логотип как есть, с ресайзом."""
    return src.resize((size, size), Image.LANCZOS)


def _transparent_logo(src: Image.Image, color: tuple[int, int, int]) -> Image.Image:
    """Логотип без серого фона: штрихи заданного цвета + альфа по яркости.

    Исходник — чёрные штрихи на сером фоне. Для тёмной темы Android штрихи
    перекрашиваются в светлый цвет, иначе иконка не видна на тёмном фоне.
    """
    gray = src.convert("L")
    alpha = gray.point(lambda v: 0 if v >= BG_THRESHOLD else int(255 * (BG_LUMA - v) / BG_LUMA))
    out = Image.new("RGBA", src.size, (*color, 0))
    out.putalpha(alpha)
    return out


def _fit_center(logo: Image.Image, canvas: int, scale: float) -> Image.Image:
    """Вписывает логотип в прозрачный квадрат canvas со стороной scale*canvas."""
    side = max(1, int(canvas * scale))
    resized = logo.resize((side, side), Image.LANCZOS)
    out = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    offset = (canvas - side) // 2
    out.paste(resized, (offset, offset), resized)
    return out


def _round_icon(src: Image.Image, size: int) -> Image.Image:
    icon = _square_icon(src, size).convert("RGBA")
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    icon.putalpha(mask)
    return icon


def build_windows(src: Image.Image) -> None:
    ico_path = ROOT / "assets" / "icon.ico"
    frames = [_square_icon(src, s) for s in ICO_SIZES]
    frames[-1].save(ico_path, format="ICO", sizes=[(s, s) for s in ICO_SIZES])
    print(f"  {ico_path.relative_to(ROOT)}")


def build_linux(src: Image.Image) -> None:
    png_path = ROOT / "assets" / "icon.png"
    _square_icon(src, 256).save(png_path, format="PNG")
    print(f"  {png_path.relative_to(ROOT)}")

    for size in LINUX_SIZES:
        dest = (
            ROOT / "assets" / "icons" / "hicolor" / f"{size}x{size}" / "apps" / "obxod-box.png"
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        _square_icon(src, size).save(dest, format="PNG")
        print(f"  {dest.relative_to(ROOT)}")


def _on_dark_background(logo: Image.Image, size: int) -> Image.Image:
    """Светлый логотип на тёмном фоне приложения (#2d2d2d)."""
    out = Image.new("RGBA", (size, size), (*ANDROID_BG, 255))
    fitted = _fit_center(logo, size, 0.86)
    out.alpha_composite(fitted)
    return out


def build_android(src: Image.Image) -> None:
    res = ROOT / "packaging" / "android" / "res"
    logo = _transparent_logo(src, ANDROID_STROKE)
    for density, (legacy, adaptive, splash) in ANDROID_SIZES.items():
        folder = res / f"mipmap-{density}"
        folder.mkdir(parents=True, exist_ok=True)

        _on_dark_background(logo, legacy).save(folder / "ic_launcher.png", format="PNG")
        _round_icon(_on_dark_background(logo, legacy), legacy).save(
            folder / "ic_launcher_round.png", format="PNG"
        )
        # Adaptive foreground: 108dp canvas, логотип в безопасной зоне (~66%).
        _fit_center(logo, adaptive, 0.62).save(
            folder / "ic_launcher_foreground.png", format="PNG"
        )
        # Splash: прозрачный логотип, фон задаёт splash_screen_background.xml.
        _fit_center(logo, splash, 0.72).save(folder / "splash.png", format="PNG")
        print(f"  packaging/android/res/mipmap-{density}/")


def main() -> int:
    src = _load_source()
    print("Windows:")
    build_windows(src)
    print("Linux:")
    build_linux(src)
    print("Android:")
    build_android(src)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

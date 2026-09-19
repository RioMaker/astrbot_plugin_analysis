"""生成插件 logo.png（256×256，1:1）。"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

SIZE = 256
HERE = Path(__file__).resolve().parents[1]  # 插件根目录
TARGET = HERE / "logo.png"


def find_font(size: int) -> ImageFont.FreeTypeFont | None:
    for candidate in (
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
    ):
        if Path(candidate).exists():
            try:
                return ImageFont.truetype(candidate, size, index=0)
            except OSError:
                continue
    return None


def main() -> None:
    image = Image.new("RGBA", (SIZE, SIZE), (24, 28, 48, 255))
    draw = ImageDraw.Draw(image)

    # 渐变背景
    for y in range(SIZE):
        ratio = y / (SIZE - 1)
        color = (
            int(28 + 26 * ratio),
            int(34 + 30 * ratio),
            int(64 + 62 * ratio),
            255,
        )
        draw.line([(0, y), (SIZE, y)], fill=color)

    # 圆角遮罩
    mask = Image.new("L", (SIZE, SIZE), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, SIZE - 1, SIZE - 1], radius=52, fill=255)
    image.putalpha(mask)

    # 柱状图
    baseline = 176
    bars = [(52, 74, (96, 205, 255)), (96, 108, (120, 220, 190)), (140, 56, (255, 196, 96))]
    for x, height, color in bars:
        draw.rounded_rectangle(
            [x, baseline - height, x + 30, baseline],
            radius=8,
            fill=color,
        )

    # 趋势线（穿过柱顶）
    points = [
        (67, baseline - 74),
        (111, baseline - 108),
        (155, baseline - 56),
        (196, baseline - 128),
    ]
    draw.line(points, fill=(255, 255, 255, 230), width=6, joint="curve")
    for px, py in points:
        draw.ellipse([px - 7, py - 7, px + 7, py + 7], fill=(255, 255, 255, 255))

    # 底部文字
    font = find_font(34)
    label = "调用汇总"
    if font is not None:
        box = draw.textbbox((0, 0), label, font=font)
        width = box[2] - box[0]
        draw.text(((SIZE - width) / 2 - box[0], 196), label, font=font, fill=(236, 240, 255))
    else:  # pragma: no cover - 缺少中文字体时退化
        draw.rectangle([64, 200, 192, 224], fill=(236, 240, 255))

    image.convert("RGB").save(TARGET, format="PNG", optimize=True)
    print(f"logo written: {TARGET} ({TARGET.stat().st_size} bytes)")


if __name__ == "__main__":
    main()

"""生成 BuddyDock 图标资源（运行一次即可）。"""

from pathlib import Path
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
ASSETS.mkdir(exist_ok=True)


def make_icon(size: int = 512) -> Image.Image:
    scale = 2
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # 深色底板
    pad = int(s * 0.04)
    r = int(s * 0.24)
    d.rounded_rectangle([pad, pad, s - pad, s - pad], radius=r, fill=(13, 23, 43, 255))

    # 左上蓝色窗口
    a_x, a_y, a_w, a_h = int(s * 0.22), int(s * 0.21), int(s * 0.38), int(s * 0.42)
    d.rounded_rectangle([a_x, a_y, a_x + a_w, a_y + a_h], radius=int(s * 0.075), fill=(79, 123, 255, 255))
    # 右侧紫色窗口（重叠形成“隔离双开”意象）
    b_x, b_y, b_w, b_h = int(s * 0.40), int(s * 0.36), int(s * 0.38), int(s * 0.42)
    d.rounded_rectangle([b_x, b_y, b_x + b_w, b_y + b_h], radius=int(s * 0.075), fill=(124, 98, 255, 255))
    # 重叠区的白色细缝强调分离
    d.rounded_rectangle(
        [b_x - int(s * 0.012), b_y, b_x + int(s * 0.02), b_y + b_h],
        radius=int(s * 0.015),
        fill=(13, 23, 43, 255),
    )
    # 窗口内的标题条与小圆点
    bar_h = int(s * 0.055)
    d.rounded_rectangle(
        [a_x + int(s * 0.055), a_y + int(s * 0.07), a_x + int(s * 0.20), a_y + int(s * 0.07) + bar_h],
        radius=bar_h // 2,
        fill=(255, 255, 255, 235),
    )
    d.rounded_rectangle(
        [b_x + int(s * 0.055), b_y + int(s * 0.07), b_x + int(s * 0.20), b_y + int(s * 0.07) + bar_h],
        radius=bar_h // 2,
        fill=(255, 255, 255, 235),
    )
    for cx, cy, col in [
        (a_x + a_w - int(s * 0.07), a_y + int(s * 0.095), (255, 255, 255, 235)),
        (b_x + b_w - int(s * 0.07), b_y + int(s * 0.095), (255, 255, 255, 235)),
    ]:
        rr = int(s * 0.018)
        d.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], fill=col)

    img = img.resize((size, size), Image.LANCZOS)
    return img


def main() -> None:
    icon = make_icon(512)
    icon.save(ASSETS / "logo.png")
    icon.save(ASSETS / "icon.ico", sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
    print("assets written", ASSETS)


if __name__ == "__main__":
    main()

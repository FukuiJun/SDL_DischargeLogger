"""アプリのアイコンを作る

    python tools/make_icon.py            # 両方
    python tools/make_icon.py cycle      # SDL_CycleLogger だけ

筐体（ボタン・端子）は共通で、液晶の中だけがアプリごとに違う。512×512 の座標で Pillow で描き、次を作り直す:
    SDL_DischargeLogger（デザイン案B「液晶カーブ」。元の図 assets/icon.svg）
        assets/app.ico               exe とウィンドウのアイコン（16〜256 px を 1 ファイルに）
        assets/icon_<n>.png          ウィンドウのアイコン用（16 / 32 / 48 / 256 px）
    SDL_CycleLogger（液晶に循環の矢印。元の図 assets/cycle_icon.svg）
        assets/cycle.ico
        assets/cycle_icon_<n>.png

形や色を変えるときは SVG とこのファイルの両方を直す。
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"
BASE = 512            # デザインの座標の大きさ
SUPER = 2048          # この大きさで描いてから縮小する（線をなめらかにするため）
ICO_SIZES = [16, 24, 32, 48, 64, 128, 256]
PNG_SIZES = [16, 32, 48, 256]

COLORS = {
    "frame": "#9aa1a8",      # 外周の細い枠
    "chassis": "#e3e6e9",    # 筐体
    "bezel": "#2a2d30",      # 液晶の枠
    "lcd": "#050505",        # 液晶
    "cutoff": "#e8892b",     # 終止電圧の破線
    "voltage": "#ffe14a",    # 電圧カーブ
    "current": "#5fb4ff",    # 電流の直線
    "key": "#b9bec3",        # ボタン
    "key_edge": "#9aa1a8",
    "plus": "#d23a2f",       # 赤の端子
    "minus": "#1d1f21",      # 黒の端子
    "ring": "#f4f5f6",       # 端子の白い縁
    "charge": "#f4823b",     # CycleLogger：上の矢印（充電）
    "discharge": "#fcb63c",  # CycleLogger：下の矢印（放電）
}

# アプリごとの出力先: 名前 → (ico, PNG の接頭辞)
OUTPUTS = {"discharge": ("app.ico", "icon_"), "cycle": ("cycle.ico", "cycle_icon_")}

# CycleLogger の循環矢印（液晶の中心 256,228 を中心に 2 本。cycle_icon.svg の path と同じ形）
ARROW_CX, ARROW_CY = 256, 228
ARROW_R, ARROW_W, ARROW_HEAD = 74, 18, 40   # 帯の中心の半径・帯の半分の太さ・矢じりの半分の幅
ARROW_SPAN, ARROW_TIP = (8, 150), 38        # 帯の角度（度・反時計回り）・矢じりの先までの角度


def arrow_points(rotate: float = 0.0, n: int = 64) -> list[tuple[float, float]]:
    """循環矢印 1 本の輪郭（512 座標）。rotate=180 でもう 1 本（下側）になる"""
    cx, cy = ARROW_CX, ARROW_CY

    def pt(r, a):
        t = math.radians(a + rotate)
        return cx + r * math.cos(t), cy - r * math.sin(t)

    a0, a1 = ARROW_SPAN
    ro, ri = ARROW_R + ARROW_W, ARROW_R - ARROW_W
    outer = [pt(ro, a0 + (a1 - a0) * k / n) for k in range(n + 1)]
    head = [pt(ARROW_R + ARROW_HEAD, a1), pt(ARROW_R, a1 + ARROW_TIP), pt(ARROW_R - ARROW_HEAD, a1)]
    inner = [pt(ri, a1 - (a1 - a0) * k / n) for k in range(n + 1)]
    return outer + head + inner


def cubic(p0, p1, p2, p3, n=48):
    pts = []
    for k in range(n + 1):
        t = k / n
        u = 1 - t
        pts.append((u ** 3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t ** 3 * p3[0],
                    u ** 3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t ** 3 * p3[1]))
    return pts


def draw_master(size: int = SUPER, app: str = "discharge") -> Image.Image:
    s = size / BASE
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    def box(x0, y0, x1, y1):
        return (x0 * s, y0 * s, x1 * s - 1, y1 * s - 1)

    def rrect(x0, y0, x1, y1, r, fill, outline=None, width=0):
        d.rounded_rectangle(box(x0, y0, x1, y1), radius=r * s, fill=fill, outline=outline,
                            width=round(width * s))

    def round_line(points, color, width):
        pts = [(x * s, y * s) for x, y in points]
        w = width * s
        d.line(pts, fill=color, width=round(w), joint="curve")
        for x, y in (pts[0], pts[-1]):  # 線の端を丸く
            d.ellipse((x - w / 2, y - w / 2, x + w / 2, y + w / 2), fill=color)

    def circle(cx, cy, r, fill, ring, ring_w):
        # SVG の stroke は輪郭の中心に描かれるので、外側に stroke の半分だけ広げる
        R = r + ring_w / 2
        d.ellipse(((cx - R) * s, (cy - R) * s, (cx + R) * s, (cy + R) * s), fill=fill, outline=ring,
                  width=round(ring_w * s))

    c = COLORS
    rrect(24, 24, 488, 488, 40, c["frame"])
    rrect(40, 40, 472, 472, 26, c["chassis"])
    rrect(84, 96, 428, 360, 10, c["bezel"])
    rrect(104, 116, 408, 340, 4, c["lcd"])
    if app == "cycle":
        draw_arrows(d, s)
    else:
        draw_curve(d, s, round_line)
    for x0 in (106, 150, 194):
        rrect(x0, 398, x0 + 34, 424, 6, c["key"], c["key_edge"], 3)
    circle(325, 411, 28, c["plus"], c["ring"], 6)
    circle(397, 411, 28, c["minus"], c["ring"], 6)
    return img


def draw_arrows(d: ImageDraw.ImageDraw, s: float) -> None:
    """SDL_CycleLogger：充電（上）と放電（下）がくり返す循環の矢印"""
    for rotate, color in ((0, COLORS["charge"]), (180, COLORS["discharge"])):
        d.polygon([(x * s, y * s) for x, y in arrow_points(rotate)], fill=color)


def draw_curve(d: ImageDraw.ImageDraw, s: float, round_line) -> None:
    """SDL_DischargeLogger：放電カーブ・終止電圧・電流"""
    c = COLORS
    # 終止電圧の破線（線 26・間隔 16）
    x = 120
    while x < 392:
        d.line([(x * s, 266 * s), (min(x + 26, 392) * s, 266 * s)], fill=c["cutoff"], width=round(10 * s))
        x += 26 + 16
    # 電圧カーブ M124 146 C190 160, 262 180, 312 196 S 372 224, 392 282
    curve = cubic((124, 146), (190, 160), (262, 180), (312, 196)) + \
        cubic((312, 196), (362, 212), (372, 224), (392, 282))[1:]
    round_line(curve, c["voltage"], 18)
    round_line([(124, 314), (392, 314)], c["current"], 14)


def render(size: int, master: Image.Image | None = None) -> Image.Image:
    master = master or draw_master()
    return master.resize((size, size), Image.LANCZOS)


def make(app: str) -> None:
    ico, prefix = OUTPUTS[app]
    master = draw_master(app=app)
    images = {n: render(n, master) for n in ICO_SIZES}
    largest = images[ICO_SIZES[-1]]
    largest.save(ASSETS / ico, format="ICO", sizes=[(n, n) for n in ICO_SIZES],
                 append_images=[images[n] for n in ICO_SIZES[:-1]])
    for n in PNG_SIZES:
        images[n].save(ASSETS / f"{prefix}{n}.png")
    print(f"作成しました: {ASSETS / ico}（{', '.join(map(str, ICO_SIZES))} px）")


def main(argv: list[str] | None = None) -> None:
    ASSETS.mkdir(exist_ok=True)
    for app in (argv if argv else list(OUTPUTS)):
        make(app)


if __name__ == "__main__":
    main(sys.argv[1:])

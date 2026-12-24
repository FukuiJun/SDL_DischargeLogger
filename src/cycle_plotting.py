"""SDL_CycleLogger のグラフ（上段: 電圧 SDL・BQ27426、下段: BQ27426 の電流 [mA]（充電 +／放電 −））

画面・PNG の見た目は plotting.py（SDL_DischargeLogger）と同じで、次を足す:
    上段に BQ27426 の電圧（細い線）、下段は 0 を中心にした上下対称の軸（充電はプラス、放電はマイナス）
"""

from __future__ import annotations

import bisect
import math
from pathlib import Path
from typing import Sequence

from matplotlib.ticker import FixedLocator, FuncFormatter

import plotting
from theme import C, GOLDEN

LOWER = "電流 [mA]（充電 +／放電 −）"
SOC_LABEL = "SOC [%]"
SOH_MARKS_MAX = 12  # SOH の更新の数字を出す数（横軸に入るうち新しいほうから）


def current_ylim(set_current: float | None, gauge_ma: Sequence[float]) -> float:
    """下段（mA）の上下の幅。放電電流の設定とデータの大きいほうの 1.1 倍を、きりのよい値（1・2・2.5・5 × 10^n）に
    切り上げる（最低 100 mA）。目盛りはその半分ごと"""
    top = (set_current or 0.0) * 1000
    finite = [abs(x) for x in gauge_ma if not math.isnan(x)]
    if finite:
        top = max(top, max(finite))
    return nice_ceil(max(top * 1.1, 100.0))


def nice_ceil(x: float) -> float:
    """x 以上で、1・2・2.5・5 × 10^n のうち最小の値"""
    mag = 10 ** math.floor(math.log10(x))
    for m in (1, 2, 2.5, 5, 10):
        if m * mag >= x - 1e-9:
            return m * mag
    return 10 * mag


def _visible(t: Sequence[float], ys: Sequence[float], xmin_h: float):
    """横軸の範囲に入る点（左端の外の 1 点は残す）を間引いて返す（横軸は時間）"""
    start = max(bisect.bisect_left(t, xmin_h * 3600) - 1, 0) if xmin_h > 0 else 0
    xs, vs = plotting.decimate(t[start:], ys[start:])
    return [x / 3600 for x in xs], vs


def _finish_axes(ax_v, ax_i, t, v, gv, gi, cutoff, set_current) -> None:
    xmin = ax_i.get_xlim()[0]
    xs, ys = _visible(t, gv, xmin)
    ax_v._sdl_gauge.set_data(xs, ys)
    finite = [x for x in list(v) + list(gv) if not math.isnan(x)]
    lo, hi, ticks = plotting.voltage_axis(cutoff, finite)
    ax_v.set_ylim(lo, hi)
    ax_v.yaxis.set_major_locator(FixedLocator(ticks))
    top = current_ylim(set_current, gi)
    ax_i.set_ylim(-top, top)
    ax_i.yaxis.set_major_locator(FixedLocator([-top, -top / 2, 0.0, top / 2, top]))
    ax_i.yaxis.set_major_formatter(FuncFormatter(lambda y, _p: f"{y:+.0f}" if y else "0"))


AMOUNT_COLORS = {"充電": "#8b4513", "放電": "#283c96"}  # 充電量は茶色、放電量は藍色
AMOUNT_Y = 0.78          # 上段の高さに対する文字の位置
AMOUNT_FONT = 13
AMOUNT_FONT_MIN = 7


def _draw_amounts(fig, ax_v, amounts: Sequence[tuple[float, float, str, float]]) -> None:
    """充電・放電の区間の真ん中に mAh を書く。区間が狭いときは文字を小さくして区間の幅に収める"""
    if not amounts:
        return
    renderer = fig.canvas.get_renderer()
    trans = ax_v.get_xaxis_transform()  # 横は経過時間 [h]、縦は上段の高さの割合
    for start, end, phase, mah in amounts:
        color = AMOUNT_COLORS.get(phase)
        if color is None:
            continue
        x0, x1 = start / 3600, end / 3600
        text = ax_v.text((x0 + x1) / 2, AMOUNT_Y, f"{mah:.0f}mAh", transform=trans, ha="center", va="center",
                         color=color, fontsize=AMOUNT_FONT, fontweight="bold", zorder=5, clip_on=True)
        px0 = ax_v.transData.transform((x0, 0))[0]
        px1 = ax_v.transData.transform((x1, 0))[0]
        size = AMOUNT_FONT
        while size > AMOUNT_FONT_MIN and text.get_window_extent(renderer).width > (px1 - px0) * 0.95:
            size -= 0.5
            text.set_fontsize(size)


class CycleLcdPlot(plotting.LcdPlot):
    """画面の 2 段グラフ（plotting.LcdPlot に BQ27426 の電圧と上下対称の電流軸を足したもの）"""

    golden = True  # 電圧グラフ : 電流グラフ = 黄金比

    def __init__(self, figure):
        super().__init__(figure)
        (self.ax_v._sdl_gauge,) = self.ax_v.plot([], [], color=C["lcd-white"], linewidth=1.0, alpha=0.75)
        self.ax_i._sdl_zero = self.ax_i.axhline(0.0, color=C["lcd-label"], linewidth=0.8, alpha=0.6)

    def update_cycle(self, t: Sequence[float], v: Sequence[float], gv: Sequence[float], gi: Sequence[float],
                     cutoff: float | None, set_current: float | None, span_hours: float | None = None,
                     fit: bool = False, markers: Sequence[float] = ()) -> None:
        """t: 経過時間 [s]、v: SDL の電圧、gv: BQ27426 の電圧、gi: BQ27426 の電流 [mA]、set_current: 放電電流 [A]"""
        self.update(t, v, gi, cutoff, None, span_hours, fit=fit, markers=markers, lower=LOWER)
        _finish_axes(self.ax_v, self.ax_i, t, v, gv, gi, cutoff, set_current)
        for tick in self.ax_v.yaxis.get_major_ticks() + self.ax_i.yaxis.get_major_ticks():
            tick.label1.set_fontproperties(self._tick_font)


class CapacityLcdPlot(plotting.LcdPlot):
    """容量・SOC のサブウィンドウのグラフ（上段: BQ27426 の残容量 [mAh]、下段: SOC [%]）。横軸はメインのグラフと同じ。
    SOH は線ではなく、値が変わったところ（初めて出たときを含む）に SOC の線の上の点と数字（ピンク）で示す"""

    golden = True

    def __init__(self, figure):
        super().__init__(figure)
        self.ax_v.set_title("残容量 [mAh]", loc="left", pad=6, color=C["lcd-label"], fontsize=self._head)
        self.ax_v._sdl_line.set_color(C["lcd-value"])
        self.ax_i._sdl_line.set_color(C["lcd-accent"])
        self.ax_i.set_title("● SOH の更新 [%]", loc="right", pad=6, color=C["lcd-soh"], fontsize=self._head * 0.85)
        (self._soh_dots,) = self.ax_i.plot([], [], linestyle="none", marker="o", markersize=4.5, color=C["lcd-soh"],
                                           zorder=self.ax_i._sdl_line.get_zorder() + 1)
        self._soh_texts: list = []
        self.soh_marks: list[tuple[float, float]] = []  # 描いた SOH の更新（経過時間 [h], SOH [%]）

    def update_capacity(self, t: Sequence[float], rm: Sequence[float], soc: Sequence[float],
                        full: float | None = None, span_hours: float | None = None, fit: bool = False,
                        markers: Sequence[float] = (), soh: Sequence[float] = ()) -> None:
        """t: 経過時間 [s]、rm: 残容量 [mAh]、soc: SOC [%]、full: 満充電容量 [mAh]（上段の上限の目安）、
        soh: SOH [%]（t と同じ長さ。出ていない点は nan）"""
        self.update(t, rm, soc, None, None, span_hours, fit=fit, markers=markers, lower=SOC_LABEL)
        self._draw_soh_marks(t, soc, soh)
        finite = [x for x in rm if not math.isnan(x)]
        raw = max(max(finite, default=0.0), full or 0.0, 100.0) * 1.05
        step = nice_ceil(raw / 7)  # 目盛りは 8 本くらいまで（3000 mAh なら 0〜3500 を 500 ごと）
        top = math.ceil(raw / step - 1e-9) * step
        self.ax_v.set_ylim(0, top)
        self.ax_v.yaxis.set_major_locator(FixedLocator([step * k for k in range(round(top / step) + 1)]))
        self.ax_v.yaxis.set_major_formatter(FuncFormatter(lambda y, _p: f"{y:.0f}"))
        self.ax_i.set_ylim(0, 100)
        self.ax_i.yaxis.set_major_locator(FixedLocator([0, 25, 50, 75, 100]))
        self.ax_i.yaxis.set_major_formatter(FuncFormatter(lambda y, _p: f"{y:.0f}"))
        for tick in self.ax_v.yaxis.get_major_ticks() + self.ax_i.yaxis.get_major_ticks():
            tick.label1.set_fontproperties(self._tick_font)

    def _draw_soh_marks(self, t: Sequence[float], soc: Sequence[float], soh: Sequence[float]) -> None:
        """SOH が変わった点（初めて出た点を含む）に、SOC の線の上の点と数字を出す"""
        for text in self._soh_texts:
            text.remove()
        self._soh_texts = []
        marks = soh_changes(t, soc, soh) if len(soh) == len(t) == len(soc) else []
        lo, hi = self.ax_i.get_xlim()
        marks = [m for m in marks if lo <= m[0] / 3600 <= hi][-SOH_MARKS_MAX:]
        self.soh_marks = [(x / 3600, v) for x, _y, v in marks]
        self._soh_dots.set_data([x / 3600 for x, _y, _v in marks], [y for _x, y, _v in marks])
        font = {**self._tick_font, "size": self._head * 0.9}
        for x, y, v in marks:
            above = y < 80  # 上の端に近いときは点の下に書く
            self._soh_texts.append(self.ax_i.annotate(
                f"{v:.0f}", (x / 3600, y), xytext=(0, 7 if above else -7), textcoords="offset points",
                ha="center", va="bottom" if above else "top", color=C["lcd-soh"], fontproperties=font, zorder=self._soh_dots.get_zorder()))


def soh_changes(t: Sequence[float], soc: Sequence[float], soh: Sequence[float]) -> list[tuple[float, float, float]]:
    """SOH の値が変わった点 (経過時間 [s], その時の SOC [%], SOH [%])。初めて値が出た点も含む。
    読めなかった点（nan）は飛ばす（前の値と比べ続ける）。SOC が nan のときは 0 の高さに置く"""
    out = []
    last = None
    for x, y, v in zip(t, soc, soh):
        if math.isnan(v) or v == last:
            continue
        last = v
        out.append((x, 0.0 if math.isnan(y) else y, v))
    return out


def render_png(path: Path, t: Sequence[float], v: Sequence[float], gv: Sequence[float], gi: Sequence[float],
               cutoff: float | None, set_current: float | None, title_lines: list[str],
               markers: Sequence[float] = (), amounts: Sequence[tuple[float, float, str, float]] = ()):
    """1600×1000 px の白背景 PNG（横軸は測定全体）。上段は SDL（青）と BQ27426（灰）の電圧、下段は BQ27426 の電流。
    amounts: 条件に達して終えた充電・放電の (開始 [s], 終了 [s], "充電"/"放電", mAh)。区間の上に充電量（茶）・放電量（藍）を書く"""
    def add(fig, ax_v, ax_i):
        (ax_v._sdl_gauge,) = ax_v.plot([], [], color="#6a7076", linewidth=1.2)
        ax_i.axhline(0.0, color=C["png-text"], linewidth=0.8)
        _finish_axes(ax_v, ax_i, t, v, gv, gi, cutoff, set_current)
        ax_v.legend([ax_v._sdl_line, ax_v._sdl_gauge], ["SDL", "BQ27426"], loc="upper right", fontsize=11)
        _draw_amounts(fig, ax_v, amounts)

    return plotting.render_png(path, t, v, gi, cutoff, None, title_lines, markers=markers, lower=LOWER,
                               before_save=add, upper_ratio=GOLDEN)  # 電圧 : 電流 = 黄金比

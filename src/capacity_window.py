"""容量・SOC のサブウィンドウ（SDL_CycleLogger の［容量・SOC］で開く）

BQ27426 の残容量 [mAh] と SOC [%] を、メインのグラフと同じ横軸（経過時間）で表示する（SOH は更新されたところに数字）。
上に今の値（残容量・SOC・SOH・満充電容量）を液晶と同じ見た目で出す。開いたままでも試験を始められる（非モーダル）。
"""

from __future__ import annotations

import tkinter as tk

from matplotlib.figure import Figure

import cycle_plotting
import theme
from display import DASH
from gui import LcdCanvas
from theme import C, Fonts, px

TITLE = "容量・SOC・SOH"


class CapacityWindow:
    def __init__(self, root: tk.Tk, fonts: Fonts, on_closed):
        self.on_closed = on_closed
        f = fonts
        win = tk.Toplevel(root, bg=C["chassis"])
        self.win = win
        win.title(f"{TITLE} - SDL_CycleLogger")
        win.geometry(f"{px(760)}x{px(520)}")
        win.minsize(px(480), px(360))
        win.protocol("WM_DELETE_WINDOW", self.close)

        bezel = tk.Frame(win, bg=C["bezel"], padx=px(12), pady=px(12))
        bezel.pack(fill="both", expand=True, padx=px(12), pady=px(12))
        bg = C["lcd-bg"]
        lcd = tk.Frame(bezel, bg=bg, padx=px(16))
        lcd.pack(fill="both", expand=True)

        head = tk.Frame(lcd, bg=bg)
        head.pack(fill="x", pady=(px(10), px(4)))
        self.labels: dict[str, tuple[tk.Label, tk.Label]] = {}
        small = ("full",)
        for k, (key, caption, unit) in enumerate((("rm", "残容量", "mAh"), ("soc", "SOC", "%"), ("soh", "SOH", "%"),
                                                  ("full", "満充電容量", "mAh"))):
            head.columnconfigure(k, weight=1, uniform="cap")
            cell = tk.Frame(head, bg=bg)
            cell.grid(row=0, column=k, sticky="e", padx=(px(12) if k else 0, 0))
            tk.Label(cell, text=caption, font=f.ui_px(12), bg=bg, fg=C["lcd-label"], anchor="e").pack(anchor="e")
            line = tk.Frame(cell, bg=bg)
            line.pack(anchor="e")
            value = tk.Label(line, text=DASH, font=f.num_px(30 if key not in small else 22), bg=bg, fg=C["lcd-dim"])
            value.pack(side="left", anchor="s")
            unit_lbl = tk.Label(line, text=unit, font=f.num_px(15 if key not in small else 12), bg=bg,
                                fg=C["lcd-dim"])
            unit_lbl.pack(side="left", anchor="s", padx=(px(3), 0), pady=(0, px(3)))
            self.labels[key] = (value, unit_lbl)
        tk.Frame(lcd, height=1, bg=C["lcd-rule"]).pack(fill="x")

        self.figure = Figure(figsize=(7.0, 3.6), dpi=100 * theme.SCALE, facecolor=bg)
        self.canvas = LcdCanvas(self.figure, master=lcd)
        self.plot = cycle_plotting.CapacityLcdPlot(self.figure)
        widget = self.canvas.get_tk_widget()
        widget.configure(bg=bg, highlightthickness=0)
        widget.pack(fill="both", expand=True, pady=(px(8), px(12)))
        self.canvas.mpl_connect("resize_event", lambda _e: (self.plot.layout(), self.canvas.draw_idle()))
        self._key = None

    def exists(self) -> bool:
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def show_values(self, rm: float | None, soc: float | None, full: float | None, soh: float | None = None) -> None:
        for key, value, fmt, color in (("rm", rm, "{:.0f}", C["lcd-value"]), ("soc", soc, "{:.0f}", C["lcd-value"]),
                                       ("soh", soh, "{:.0f}", C["lcd-value"]), ("full", full, "{:.0f}", C["lcd-white"])):
            num, unit = self.labels[key]
            ok = value is not None
            num.configure(text=fmt.format(value) if ok else DASH, fg=color if ok else C["lcd-dim"])
            unit.configure(fg=color if ok else C["lcd-dim"])

    def update(self, t, rm, soc, full: float | None, span_hours: float | None, fit: bool, markers,
               force: bool = False, soh=()) -> None:
        """グラフを描き直す（点の数・横軸などが変わったときだけ）"""
        key = (len(t), full, span_hours, fit, len(markers))
        if not force and key == self._key:
            return
        self._key = key
        self.plot.update_capacity(t, rm, soc, full, span_hours, fit=fit, markers=markers, soh=soh)
        self.canvas.draw_idle()

    def lift(self) -> None:
        self.win.deiconify()
        self.win.lift()
        self.win.focus_set()

    def close(self) -> None:
        try:
            self.win.destroy()
        finally:
            self.on_closed()

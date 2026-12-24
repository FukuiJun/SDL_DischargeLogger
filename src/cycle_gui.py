"""SDL_CycleLogger の画面（tkinter + matplotlib）。見た目は SDL_DischargeLogger（gui.py・docs/design/DESIGN.md）と同じ

接続は SDL（LAN）と Arduino（USB シリアル）の 2 つ。両方つながると［ON/OFF］で充電 → 放電 のサイクル試験を始める。
通信はすべて別スレッドで行い、結果は ui_queue / session.events 経由で画面スレッドが受け取る。
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from matplotlib.figure import Figure

import arduino_client
import cycle_plotting
import cycle_settings
import display
import gui
import learned_store
import notify
import power
import recorder
import settings as settings_mod
import cycle_session
import theme
import wiring_check
from arduino_client import ArduinoClient, ArduinoError
from anomaly import AnomalyLimits
from cycle_session import (END_REASON_ANOMALY, END_REASON_DONE, PHASE_CHARGE, PHASE_DISCHARGE, PHASE_REST,
                           START_CHARGE, START_DISCHARGE, CycleConditions, CycleSession, CycleStartError)
from display import DASH
from gui import BoxEntry, FlatButton, InputError, LcdCanvas, LoadKey, Segmented, hline, parse_number, try_number
from sdl_client import CONNECT_ERROR_MESSAGE, SDLClient, SDLError
from theme import C, Fonts, px
from capacity_window import CapacityWindow
from gauge_config_dialog import GaugeConfigDialog
from wiring_dialog import WiringDialog

log = logging.getLogger("sdl.cycle.gui")

APP_TITLE = "SDL_CycleLogger"
POLL_MS = 100
GRAPH_MS = 500
IDLE_INTERVAL = 1.0
WINDOW_W, WINDOW_H = 1280, 800
SIDE_W = 400

IDLE = "idle"           # 待機（試験していない）
STARTING = "starting"
RUNNING = "running"     # 充電・放電中
STOPPING = "stopping"
DONE = "done"           # 完了（結果を表示中）

CLOSE_QUESTION = "サイクル試験中です。止めて終了しますか？"
IDLE_ALERT_COUNT = 3   # 待機中の異常（給電を止めているのに充電電流・負荷 OFF なのに放電電流）がこの回数続いたら知らせる
CLOSE_DETAIL = "負荷 OFF・給電停止にして、ここまでのデータを保存してから終了します"


def cycle_warnings(cond: CycleConditions) -> list[str]:
    """開始前に確認したい設定（SDL_DischargeLogger と同じ：放電電流 2A 以上・終止電圧 3.0V 以下）"""
    items = []
    if cond.current >= gui.CONFIRM_CURRENT_A - 1e-9:
        items.append(f"放電電流が {gui.CONFIRM_CURRENT_A:.1f} A 以上です（設定 {cond.current:.3f} A）")
    if cond.cutoff <= gui.CONFIRM_CUTOFF_V + 1e-9:
        items.append(f"終止電圧が {gui.CONFIRM_CUTOFF_V:.1f} V 以下です（設定 {cond.cutoff:.3f} V）")
    return items


def fmt_gauge_current(ma: float) -> str:
    return f"{ma:+.0f} mA" if ma else "0 mA"


def fmt_percent(x: float) -> str:
    return f"{x:.0f} %"


def fmt_temperature(c: float) -> str:
    return f"{c:.1f} ℃"


# 下段の BQ27426 の値と見出し（経過時間も同じ段に並べる）
GAUGE_CAPTIONS = (("gv", "ゲージ電圧"), ("gi", "ゲージ電流"), ("soc", "SOC"), ("soh", "SOH"), ("temp", "温度"), ("elapsed", "経過時間"))
# 下段の各列のいちばん長い値（数字, 単位）。列の幅はこの幅に比例させる（SOC・SOH は狭く、電圧・電流・経過時間は広く）。
# 単位は数字より小さい文字で出す
GAUGE_SAMPLES = {"gv": ("0.000", "V"), "gi": ("-0000", "mA"), "soc": ("100", "%"), "soh": ("100", "%"),
                 "temp": ("00.0", "℃"), "elapsed": ("00:00:00", "")}
UNIT_SCALE = 0.55  # 単位の文字の大きさ（数字に対する比）
UNIT_GAP = 3       # 数字と単位の間 [px]
GAUGE_GAP = 10  # 下段の列の間 [px]


class GaugeRowFont:
    """下段の数字と単位の文字。列の幅を各列のいちばん長い値の幅に比例させ、狭い枠では全部が収まる大きさまで小さくする"""

    def __init__(self, root, fonts: Fonts, size: int):
        self.font = gui.tkfont.Font(root=root, font=fonts.num_px(size))
        self.unit_font = gui.tkfont.Font(root=root, font=fonts.num_px(round(size * UNIT_SCALE)))
        self.full = px(size)

    def _set_size(self, size: int) -> None:
        self.font.configure(size=-size)
        self.unit_font.configure(size=-max(round(size * UNIT_SCALE), px(8)))

    def widths(self) -> dict[str, int]:
        """元の大きさでの各列の幅 [px]（列の比に使う）"""
        self._set_size(self.full)
        return {k: self.font.measure(num) + (px(UNIT_GAP) + self.unit_font.measure(unit) if unit else 0)
                for k, (num, unit) in GAUGE_SAMPLES.items()}

    def fit(self, width: int) -> None:
        need = sum(self.widths().values())
        room = width - px(GAUGE_GAP) * (len(GAUGE_SAMPLES) - 1)
        self._set_size(self.full if need <= room else max(int(self.full * room / need), px(12)))

    @property
    def size(self) -> int:
        return -int(self.font.cget("size"))


VALUE_KEYS = ("v", "i", "p") + tuple(key for key, _ in GAUGE_CAPTIONS)
GAUGE_NONE = {"rm": None, "full": None, "gv": None, "gi": None, "soc": None, "soh": None, "temp": None}


def gauge_values(g) -> dict:
    """BQ27426 の読み（GaugeReading または None）を画面の値にする"""
    if g is None:
        return dict(GAUGE_NONE)
    return {"rm": g.remaining, "full": g.full, "gv": g.voltage, "gi": g.current_ma, "soc": g.soc, "soh": g.soh, "temp": g.temperature}


class Pill:
    """接続の状態を出す黒地の小さなラベル（点の色 + 文字）"""

    def __init__(self, parent, fonts: Fonts):
        self.frame = tk.Frame(parent, bg=C["bezel"], padx=px(10), pady=px(4))
        self.dot = tk.Canvas(self.frame, width=px(8), height=px(8), bg=C["bezel"], highlightthickness=0)
        self.item = self.dot.create_oval(0, 0, px(8), px(8), fill=C["idle"], outline="")
        self.dot.pack(side="left", padx=(0, px(6)))
        self.var = tk.StringVar(value="未接続")
        tk.Label(self.frame, textvariable=self.var, font=fonts.ui_px(12), bg=C["bezel"], fg="#f2f2f2").pack(side="left")

    def set(self, color: str, text: str) -> None:
        self.dot.itemconfigure(self.item, fill=color)
        self.var.set(text)


class CycleApp:
    ICON = "cycle"   # アイコンの名前（paths.ICONS）。SDL_DischargeLogger とは別の図

    def __init__(self, root: tk.Tk):
        self.root = root
        theme.set_scale(gui.screen_scale(root))
        self.fonts = Fonts(root)
        self.settings = cycle_settings.load()
        self.state = IDLE
        self.sdl: SDLClient | None = None
        self.arduino: ArduinoClient | None = None
        self.connecting: set[str] = set()   # 接続処理中（"sdl" / "arduino"）
        self.session: CycleSession | None = None
        self.result = None
        self.ui_queue: queue.Queue = queue.Queue()
        self._monitor_stop: threading.Event | None = None
        self._closing_after_stop = False
        self._saving = False
        self._alarm: notify.Alarm | None = None
        self._graph_key = None
        self.time_span: float | None = None
        self.values: dict[str, float | None] = dict.fromkeys(VALUE_KEYS)
        self._idle_counts = {"charge": 0, "load": 0}
        self._idle_alert: str | None = None   # 待機中に知らせている異常
        # 異常停止中（異常の内容）。解除するまで負荷 OFF・給電停止を保ち、知らせ直さない
        self.anomaly_lock: str | None = None
        self.wiring: WiringDialog | None = None   # 開いている配線チェックの画面
        self.capacity: CapacityWindow | None = None  # 開いている容量・SOC のサブウィンドウ
        self.gauge_cfg: GaugeConfigDialog | None = None  # 開いている BQ27426 設定の画面
        self.learned_store = learned_store.default_store()  # BQ27426 の学習値の保存先（型番ごと）

        root.title(APP_TITLE)
        root.configure(bg=C["chassis"])
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        w, h = min(px(WINDOW_W), sw), min(px(WINDOW_H), max(sh - px(60), 400))
        root.minsize(w, h)
        root.geometry(f"{w}x{h}")
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.report_callback_exception = self._on_tk_error
        gui.App._set_window_icon(self)

        self._build()
        for var in (self.current_var, self.cutoff_var, self.interval_var, self.number_var, self.done_ma_var,
                    self.max_h_var, self.cycles_var, self.max_v_var, self.max_t_var):
            var.trace_add("write", lambda *_: self._refresh())
        self._refresh()
        root.after(POLL_MS, self._poll)
        root.after(GRAPH_MS, self._graph_tick)
        root.after_idle(self._after_shown)

    # ================================================================== 組み立て
    def _build(self) -> None:
        outer = tk.Frame(self.root, bg=C["chassis"])
        outer.pack(fill="both", expand=True, padx=px(20), pady=px(20))
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)
        self._build_connection_bar(outer)
        middle = tk.Frame(outer, bg=C["chassis"])
        middle.grid(row=1, column=0, sticky="nsew", pady=px(16))
        middle.columnconfigure(0, weight=1)
        middle.rowconfigure(0, weight=1)
        self._build_lcd(middle)
        self._build_side(middle)
        self._build_operation_bar(outer)

    def _bar(self, parent, height: int) -> tk.Frame:
        bar = tk.Frame(parent, height=px(height), bg=C["panel"], highlightthickness=1,
                       highlightbackground=C["panel-border"])
        bar.pack_propagate(False)
        return bar

    def _build_connection_bar(self, parent) -> None:
        f = self.fonts
        bar = self._bar(parent, 48)
        bar.grid(row=0, column=0, sticky="ew")
        lab = {"font": f.ui_px(13), "bg": C["panel"], "fg": C["text-sub"]}
        tk.Label(bar, text=APP_TITLE, font=f.ui_px(20, True), bg=C["panel"], fg=C["text"]).pack(
            side="left", padx=(px(16), px(14)))
        # 右から：SDL の状態・接続・Port・IP、Arduino の状態・接続・COM ポート
        self.sdl_pill = Pill(bar, f)
        self.sdl_pill.frame.pack(side="right", padx=(px(10), px(16)))
        self.sdl_btn = FlatButton(bar, f, "接続", self.on_connect_sdl, height=30, size=13, padx=14)
        self.sdl_btn.frame.pack(side="right", padx=(px(10), 0))
        self.port_var = tk.StringVar(value=str(self.settings.port))
        self.port_box = BoxEntry(bar, self.port_var, f.num_px(14), width=60)
        self.port_box.frame.pack(side="right")
        tk.Label(bar, text="Port", **lab).pack(side="right", padx=(px(10), px(8)))
        self.host_var = tk.StringVar(value=self.settings.host)
        self.host_box = BoxEntry(bar, self.host_var, f.num_px(14), width=120)
        self.host_box.frame.pack(side="right")
        tk.Label(bar, text="SDL", **lab).pack(side="right", padx=(px(20), px(8)))
        self.ard_pill = Pill(bar, f)
        self.ard_pill.frame.pack(side="right", padx=(px(10), 0))
        self.ard_btn = FlatButton(bar, f, "接続", self.on_connect_arduino, height=30, size=13, padx=14)
        self.ard_btn.frame.pack(side="right", padx=(px(10), 0))
        self.root.option_add("*TCombobox*Listbox.font", f.ui_px(14))
        self.ard_port_var = tk.StringVar(value=self.settings.arduino_port)
        self.ard_port_box = ttk.Combobox(bar, textvariable=self.ard_port_var, width=10, font=f.num_px(14),
                                         postcommand=self._fill_ports)
        self.ard_port_box.pack(side="right")
        tk.Label(bar, text="Arduino", **lab).pack(side="right", padx=(0, px(8)))

    def _fill_ports(self) -> None:
        self.ard_port_box.configure(values=arduino_client.list_ports())

    def _build_lcd(self, parent) -> None:
        f = self.fonts
        bezel = tk.Frame(parent, bg=C["bezel"], padx=px(12), pady=px(12))
        bezel.grid(row=0, column=0, sticky="nsew", padx=(0, px(16)))
        lcd = tk.Frame(bezel, bg=C["lcd-bg"], padx=px(16))
        lcd.pack(fill="both", expand=True)
        lcd.columnconfigure(0, weight=1)
        lcd.rowconfigure(4, weight=1)
        bg = C["lcd-bg"]

        row = tk.Frame(lcd, bg=bg)
        row.grid(row=0, column=0, sticky="ew", pady=(px(10), px(6)))
        self.phase_label = tk.Label(row, text="待機", font=f.ui_px(13, True), bg=C["mode-chip"], fg=C["lcd-white"],
                                    padx=px(10))
        self.phase_label.pack(side="left")
        self.load_label = tk.Label(row, text="LOAD OFF", font=f.ui_px(13, True), bg=bg, fg=C["lcd-white"])
        self.load_label.pack(side="left", padx=(px(10), 0))
        self.state_label = tk.Label(row, text="未接続", font=f.ui_px(13), bg=bg, fg=C["lcd-label"])
        self.state_label.pack(side="left", padx=(px(10), 0))
        self.plan_label = tk.Label(row, text="", font=f.ui_px(13), bg=bg, fg="#c9c9c9", anchor="e")
        self.plan_label.pack(side="right")
        self._status_row = row
        self._plan_full = ""
        self._plan_font = gui.tkfont.Font(root=self.root, font=f.ui_px(13))
        row.bind("<Configure>", lambda _e: self._fit_plan())
        hline(lcd, C["lcd-rule"]).grid(row=1, column=0, sticky="ew")

        # 上段: SDL の電圧・電流・電力、下段: BQ27426 の電圧・電流・SOC・SOH・温度、経過時間（小さい見出しつき）
        values = tk.Frame(lcd, bg=bg)
        values.grid(row=2, column=0, sticky="ew", pady=px(8), padx=px(4))
        self.value_labels: dict[str, tk.Label] = {}
        # 数字の大きさは枠の幅に合わせて小さくする（狭い画面で隣の値と重ならないように）
        # 文字の大きさは 上段 : 下段 = 黄金比
        self.value_fonts = [gui.FittedFont(self.root, f, theme.NUM_L, 3, "00.000 W", 12),
                            GaugeRowFont(self.root, f, theme.NUM_M)]
        values.bind("<Configure>", lambda e: [vf.fit(e.width) for vf in self.value_fonts])
        big_font, gauge_font = (vf.font for vf in self.value_fonts)
        top = tk.Frame(values, bg=bg)
        top.pack(fill="x")
        for k, key in enumerate(("v", "i", "p")):
            top.columnconfigure(k, weight=1, uniform="val")
            lbl = tk.Label(top, text=DASH, font=big_font, bg=bg, fg=C["lcd-dim"], anchor="e")
            lbl.grid(row=0, column=k, sticky="ew", padx=(px(12) if k else 0, 0))
            self.value_labels[key] = lbl
        bottom = tk.Frame(values, bg=bg)
        bottom.pack(fill="x", pady=(px(4), 0))
        col_w = self.value_fonts[1].widths()
        self.unit_labels: dict[str, tk.Label] = {}
        for k, (key, caption) in enumerate(GAUGE_CAPTIONS):
            bottom.columnconfigure(k, weight=col_w[key], uniform="gauge")
            gap = (px(GAUGE_GAP) if k else 0, 0)
            tk.Label(bottom, text=caption, font=f.ui_px(12), bg=bg, fg=C["lcd-label"], anchor="e").grid(
                row=0, column=k, sticky="ew", padx=gap)
            cell = tk.Frame(bottom, bg=bg)
            cell.grid(row=1, column=k, sticky="ew", padx=gap)
            if GAUGE_SAMPLES[key][1]:  # 単位（小さい文字。数字の下の線にそろえる）
                unit = tk.Label(cell, text="", font=self.value_fonts[1].unit_font, bg=bg, fg=C["lcd-dim"])
                unit.pack(side="right", anchor="s", padx=(px(UNIT_GAP), 0), pady=(0, px(3)))
                self.unit_labels[key] = unit
            lbl = tk.Label(cell, text=DASH, font=gauge_font, bg=bg, fg=C["lcd-dim"], anchor="e")
            lbl.pack(side="right", anchor="s")
            self.value_labels[key] = lbl
        hline(lcd, C["lcd-rule"]).grid(row=3, column=0, sticky="ew")

        self.figure = Figure(figsize=(7.7, 3.6), dpi=100 * theme.SCALE, facecolor=bg)
        self.canvas = LcdCanvas(self.figure, master=lcd)
        self.plot = cycle_plotting.CycleLcdPlot(self.figure)
        widget = self.canvas.get_tk_widget()
        widget.configure(bg=bg, highlightthickness=0, height=px(300))
        widget.grid(row=4, column=0, sticky="nsew", pady=(px(8), 0))
        self.canvas.mpl_connect("resize_event", lambda _e: (self.plot.layout(), self.canvas.draw_idle()))

        chips = tk.Frame(lcd, bg=bg)
        chips.grid(row=5, column=0, sticky="ew", pady=(px(8), px(12)))
        self.chip_values: list[tk.Label] = []
        for k, name in enumerate(("放電電流", "終止電圧", "充電完了", "サイクル", "取得周期")):
            chips.columnconfigure(k, weight=1, uniform="chip")
            border = C["chip-border"]
            cell = tk.Frame(chips, bg=bg, highlightthickness=1, highlightbackground=border, pady=px(4))
            cell.grid(row=0, column=k, sticky="ew", padx=(0 if k == 0 else px(3), 0 if k == 4 else px(3)))
            tk.Label(cell, text=name, font=f.ui_px(12), bg=bg, fg=C["lcd-label"]).pack()
            value = tk.Label(cell, text=DASH, font=f.num_px(theme.NUM_S), bg=bg, fg=C["lcd-white"])
            value.pack()
            self.chip_values.append(value)

    def _build_side(self, parent) -> None:
        f = self.fonts
        s = self.settings
        side = tk.Frame(parent, width=px(SIDE_W), bg=C["panel"], highlightthickness=1,
                        highlightbackground=C["panel-border"])
        side.grid(row=0, column=1, sticky="ns")
        gui.golden_split(parent, side)
        side.pack_propagate(False)
        body = tk.Frame(side, bg=C["panel"])
        body.pack(fill="both", expand=True, padx=px(18), pady=px(16))
        lab = {"bg": C["panel"], "fg": C["text-sub"], "font": f.ui_px(13)}

        tk.Label(body, text="試験条件", font=f.ui_px(15, True), bg=C["panel"], fg=C["text"]).pack(anchor="w")
        self.segments = []  # 選択式の入力（取得周期）。試験中は変えられない

        self.model_var = tk.StringVar(value="")
        self.model_var.trace_add("write", lambda *_: len(self.model_var.get()) > gui.MODEL_MAX_LEN
                                 and self.model_var.set(self.model_var.get()[:gui.MODEL_MAX_LEN]))
        self.number_var = tk.StringVar(value="")
        self.number_var.trace_add("write", lambda *_: self._sanitize_number())
        self.current_var = tk.StringVar(value=f"{s.current:.3f}")
        self.cutoff_var = tk.StringVar(value=f"{s.cutoff:.3f}")
        self.done_ma_var = tk.StringVar(value=f"{s.charge_done_ma:g}")
        self.max_h_var = tk.StringVar(value=f"{s.charge_max_h:g}")
        self.cycles_var = tk.StringVar(value=str(s.cycles))
        self.rest_var = tk.StringVar(value=f"{s.rest_s:g}")
        self.discharge_first_var = tk.BooleanVar(value=s.start_with == START_DISCHARGE)
        self.max_v_var = tk.StringVar(value=f"{s.max_voltage:.2f}")
        self.max_t_var = tk.StringVar(value=f"{s.max_temp:g}")
        self.interval_var = tk.StringVar(value=f"{s.interval:g}")
        self.folder_var = tk.StringVar(value=s.folder)
        self.boxes: list[BoxEntry] = []

        def grid_form(parent, label_w: int = 96) -> tk.Frame:
            frm = tk.Frame(parent, bg=C["panel"])
            frm.columnconfigure(1, weight=1)
            frm.columnconfigure(0, minsize=px(label_w))
            return frm

        def row(frm, r: int, text: str, pady: int = 4) -> tk.Frame:
            tk.Label(frm, text=text, **lab).grid(row=r, column=0, sticky="w", pady=px(pady))
            cell = tk.Frame(frm, bg=C["panel"])
            cell.grid(row=r, column=1, sticky="ew", pady=px(pady))
            return cell

        def box(cell, var, width=1, font=None, side="left", expand=False) -> BoxEntry:
            b = BoxEntry(cell, var, font or f.num_px(15), width=width)
            b.frame.pack(side=side, fill="x" if expand else None, expand=expand)
            self.boxes.append(b)
            return b

        def note(cell, text: str) -> None:
            tk.Label(cell, text=text, **lab).pack(side="left", padx=(px(6), px(10)))

        top = grid_form(body)
        top.pack(fill="x", pady=(px(12), 0))
        cell = row(top, 0, "型番")
        self.number_box = box(cell, self.number_var, 88, f.ui_px(13), side="right")
        tk.Label(cell, text="番号", **lab).pack(side="right", padx=(px(10), px(6)))
        self.model_box = box(cell, self.model_var, font=f.ui_px(13), expand=True)

        # 放電設定・充電設定（左右に並べた枠。見出しは液晶の枠と同じ黒）
        groups = tk.Frame(body, bg=C["panel"])
        groups.pack(fill="x", pady=(px(10), 0))
        groups.columnconfigure(0, weight=1, uniform="grp")
        groups.columnconfigure(1, weight=1, uniform="grp")

        def card(col: int, title: str) -> tk.Frame:
            outer = tk.Frame(groups, bg=C["panel"], highlightthickness=1, highlightbackground=C["bezel"])
            outer.grid(row=0, column=col, sticky="nsew", padx=(0, px(5)) if col == 0 else (px(5), 0))
            tk.Label(outer, text=title, font=f.ui_px(14, True), bg=C["bezel"], fg="#ffffff", anchor="w",
                     padx=px(10), pady=px(4)).pack(fill="x")
            inner = grid_form(outer, 0)
            inner.pack(fill="both", expand=True, padx=px(10), pady=(px(6), px(8)))
            return inner

        def card_row(frm, r: int, text: str, var) -> None:
            tk.Label(frm, text=text, bg=C["panel"], fg=C["text-sub"], font=f.ui_px(12)).grid(
                row=r, column=0, sticky="w", pady=px(3), padx=(0, px(6)))
            b = BoxEntry(frm, var, f.num_px(14), width=1)
            b.frame.grid(row=r, column=1, sticky="ew", pady=px(3))
            self.boxes.append(b)

        # 放電：電流・終止電圧（Von は 終止電圧 − 0.1 V を自動で設定）
        dis = card(0, "放電設定")
        card_row(dis, 0, "電流 [A]", self.current_var)
        card_row(dis, 1, "終止電圧 [V]", self.cutoff_var)
        # 充電：BQ27426 の電流が「完了電流」以下で 10 秒続くか、「充電上限」の時間がたったら終える
        chg = card(1, "充電設定")
        card_row(chg, 0, "完了電流 [mA]", self.done_ma_var)
        card_row(chg, 1, "充電上限 [h]", self.max_h_var)

        form = grid_form(body)
        form.pack(fill="x", pady=(px(8), 0))
        # 放電から始める（チェックなしは充電から。試験中は変えられない）
        self.discharge_first_chk = tk.Checkbutton(
            form, text="放電から始める", variable=self.discharge_first_var,
            bg=C["panel"], fg=C["text"], activebackground=C["panel"], activeforeground=C["text"],
            selectcolor=C["input-bg"], font=f.ui_px(13), highlightthickness=0, bd=0, anchor="w", padx=0,
            command=self._refresh)
        self.discharge_first_chk.grid(row=0, column=0, columnspan=2, sticky="w", pady=px(4))
        # BQ27426 の設定（設計容量など）を読み書きする画面。Arduino 接続中・試験していないときだけ
        self.gauge_cfg_btn = FlatButton(form, f, "BQ27426 設定", self.on_gauge_config, height=28, size=12, padx=10)
        self.gauge_cfg_btn.frame.grid(row=0, column=1, sticky="e", pady=px(4))
        cell = row(form, 1, "サイクル数")
        box(cell, self.cycles_var, 52)
        tk.Label(cell, text="切替の休止", **lab).pack(side="left", padx=(px(16), px(6)))
        box(cell, self.rest_var, 60)
        note(cell, "秒")
        # 異常検知：電圧・温度がこの値以上になったら止める（ほかの異常は固定のしきい値。README の「異常検知」）
        cell = row(form, 2, "異常検知")
        box(cell, self.max_v_var, 60)
        note(cell, "V 以上")
        box(cell, self.max_t_var, 52)
        note(cell, "℃ 以上")
        # 取得周期は 1・2・5・10 秒から選ぶ（ボタン形式）
        self.interval_segment = Segmented(row(form, 3, "取得周期 [s]"), f, self.interval_var,
                                          [(f"{v:g}", f"{v:g}") for v in cycle_settings.INTERVAL_PRESETS])
        self.interval_segment.frame.pack(fill="x")
        self.segments.append(self.interval_segment)
        cell = row(form, 4, "保存先")
        self.folder_btn = FlatButton(cell, f, "参照", self.on_browse, height=30, size=12, padx=10)
        self.folder_btn.frame.pack(side="right", padx=(px(6), 0))
        self.folder_box = BoxEntry(cell, self.folder_var, f.ui_px(12))
        self.folder_box.frame.pack(side="left", fill="x", expand=True)
        self.folder_box.set_state("readonly")

        self.keep_awake_var = tk.BooleanVar(value=s.keep_awake)
        self.sound_var = tk.BooleanVar(value=s.sound)
        self.final_charge_var = tk.BooleanVar(value=s.final_charge)
        opts = tk.Frame(body, bg=C["panel"])
        opts.pack(fill="x", pady=(px(8), 0))
        chk = {"bg": C["panel"], "fg": C["text"], "activebackground": C["panel"], "activeforeground": C["text"],
               "selectcolor": C["input-bg"], "font": f.ui_px(12), "highlightthickness": 0, "bd": 0,
               "anchor": "w", "padx": 0, "pady": px(1), "command": self._refresh}
        self.final_charge_chk = tk.Checkbutton(opts, text="最後に充電して終える", variable=self.final_charge_var, **chk)
        self.final_charge_chk.pack(fill="x")
        line = tk.Frame(opts, bg=C["panel"])
        line.pack(fill="x")
        self.keep_awake_chk = tk.Checkbutton(line, text="測定中継続表示", variable=self.keep_awake_var, **chk)
        self.sound_chk = tk.Checkbutton(line, text="測定終了音", variable=self.sound_var, **chk)
        self.keep_awake_chk.pack(side="left")
        self.sound_chk.pack(side="left", padx=(px(16), 0))

        memo_head = tk.Frame(body, bg=C["panel"])
        memo_head.pack(fill="x", pady=(px(12), px(6)))
        tk.Label(memo_head, text="備考", **lab).pack(side="left")
        tk.Label(memo_head, text="（試験中も編集可）", font=f.ui_px(11), bg=C["panel"], fg="#4a5056").pack(
            side="left", padx=(px(4), 0))
        self.note_text = tk.Text(body, font=f.ui_px(13), wrap="char", undo=True, relief="flat", bd=0, padx=px(8),
                                 pady=px(8), bg=C["memo-bg"], fg=C["text"], insertbackground=C["text"],
                                 highlightthickness=1, highlightbackground=C["accent-blue"],
                                 highlightcolor=C["accent-blue"], width=10, height=4)
        self.note_text.pack(fill="both", expand=True)
        self.note_text.bind("<<Modified>>", self._on_note_modified)

    def _build_operation_bar(self, parent) -> None:
        f = self.fonts
        bar = self._bar(parent, 64)
        bar.grid(row=2, column=0, sticky="ew")
        opts = {"height": 44, "size": 15, "padx": 22}
        self.onoff_btn = LoadKey(bar, f, self.on_onoff)
        self.csv_btn = FlatButton(bar, f, "CSV保存", self.on_save_csv, "primary", **opts)
        self.graph_btn = FlatButton(bar, f, "グラフ保存", self.on_save_graph, "akane", **opts)
        self.wiring_btn = FlatButton(bar, f, "配線チェック", self.on_wiring_check, **opts)
        # 容量・SOC のサブウィンドウ（BQ27426 の残容量と SOC のグラフ）。いつでも開ける
        self.capacity_btn = FlatButton(bar, f, "容量・SOC", self.on_capacity, **opts)
        for k, b in enumerate((self.onoff_btn, self.csv_btn, self.graph_btn, self.wiring_btn, self.capacity_btn)):
            b.frame.pack(side="left", padx=(px(16) if k == 0 else px(12), 0))
        tk.Label(bar, text="横軸", font=f.ui_px(13), bg=C["panel"], fg=C["text-sub"]).pack(
            side="left", padx=(px(20), px(6)))
        self.span_var = tk.StringVar(value=gui.SPAN_AUTO)
        self.span_box = ttk.Combobox(bar, textvariable=self.span_var, values=gui.SPAN_PRESETS, width=7,
                                     font=f.ui_px(14))
        self.span_box.pack(side="left")
        for seq in ("<<ComboboxSelected>>", "<Return>", "<FocusOut>"):
            self.span_box.bind(seq, lambda _e: self.apply_span())
        self.message_var = tk.StringVar(value="")
        self.message_label = tk.Label(bar, textvariable=self.message_var, font=f.ui_px(13), bg=C["panel"],
                                      fg=C["text-sub"], anchor="e", justify="right")
        self.message_label.pack(side="left", fill="both", expand=True, padx=(px(16), px(16)))
        self.message_label.bind("<Configure>", lambda e: self.message_label.configure(wraplength=max(e.width, 100)))

    # ================================================================== 表示
    def message(self, text: str, level: str = "info") -> None:
        color = {"info": C["text-sub"], "warn": C["message-warn"], "error": C["danger"]}[level]
        self.message_var.set(display.fmt_message(text))
        self.message_label.configure(fg=color)

    @property
    def running(self) -> bool:
        return self.state in (STARTING, RUNNING, STOPPING)

    @property
    def ready(self) -> bool:
        return self.sdl is not None and self.arduino is not None

    def _set_state(self, state: str) -> None:
        self.state = state
        self._refresh()

    def _refresh(self) -> None:
        s = self.state
        running = self.running
        # 接続
        for name, client, pill, btn, boxes in (
                ("sdl", self.sdl, self.sdl_pill, self.sdl_btn, (self.host_box, self.port_box)),
                ("arduino", self.arduino, self.ard_pill, self.ard_btn, ())):
            if name in self.connecting:
                pill.set(C["idle"], "接続しています…")
            elif client is None:
                pill.set(C["idle"], "未接続")
            else:
                pill.set(C["ok"], "接続中")
            btn.button.configure(text="切断" if client is not None else "接続")
            btn.set_enabled(not running and name not in self.connecting)
            for b in boxes:
                b.set_state("normal" if client is None else "readonly")
        self.ard_port_box.configure(state="normal" if self.arduino is None else "disabled")

        # ステータス行
        phase = self.session.phase if running and self.session is not None else None
        self.phase_label.configure(text={PHASE_CHARGE: "充電", PHASE_DISCHARGE: "放電", PHASE_REST: "休止"}.get(phase, "待機"))
        self.load_label.configure(text="LOAD ON" if phase == PHASE_DISCHARGE else "LOAD OFF")
        self._update_state_label()
        self._plan_full = self._plan_text()
        self._fit_plan()

        # 入力（試験中は備考と 測定中継続表示・測定終了音 だけ変えられる）
        editable = not running
        for seg in self.segments:
            seg.set_enabled(editable)
        for b in self.boxes:
            b.set_state("normal" if editable else "disabled")
        self.folder_btn.set_enabled(editable)
        # 最後に充電して終える：充電から始めるときだけ（放電から始めるとサイクルが充電で終わる）
        charge_first = (self.session.cond.start_with == START_CHARGE if running and self.session
                        else not self.discharge_first_var.get())
        self.discharge_first_chk.configure(state="normal" if editable else "disabled")
        self.final_charge_chk.configure(state="normal" if editable and charge_first else "disabled")
        power.keep_awake(self.keep_awake_var.get() and running)

        # ボタン
        has_data = self.session is not None and self.session.finished
        self.onoff_btn.set(enabled=(self.ready and s in (IDLE, DONE) or s == RUNNING) and not self._saving,
                           lit=running)
        self.csv_btn.set_enabled(s == DONE and has_data and not self._saving)
        self.graph_btn.set_enabled(s == DONE and has_data and not self._saving)
        self.wiring_btn.set_enabled(self.ready and s in (IDLE, DONE) and not self._saving and self.wiring is None)
        self.gauge_cfg_btn.set_enabled(self.arduino is not None and not running and self.gauge_cfg is None)

        # 条件チップ
        cur = try_number(self.current_var.get(), settings_mod.CURRENT_RANGE)
        cutoff = try_number(self.cutoff_var.get(), settings_mod.CUTOFF_RANGE)
        ma = try_number(self.done_ma_var.get(), cycle_settings.CHARGE_DONE_MA_RANGE)
        sec = cycle_session.CHARGE_DONE_S
        cycles = self.cycles_var.get().strip()
        if running and self.session is not None:
            c = self.session.cond
            cur, cutoff, ma, sec = c.current, c.cutoff, c.charge_done_ma, c.charge_done_s
            cycles = "最後の充電" if self.session.final_charging else f"{self.session.cycle}/{c.cycles}"
        chips = [display.fmt_current(cur) if cur is not None else DASH,
                 display.fmt_voltage(cutoff) if cutoff is not None else DASH,
                 f"満充電/{ma:g}mA" if ma is not None and sec is not None else DASH,  # BQ27426 の満充電の判断が先
                 cycles or DASH, f"{self._shown_interval()} s" if self._shown_interval() else DASH]
        for label, value in zip(self.chip_values, chips):
            label.configure(text=value, fg=C["lcd-dim"] if value == DASH else C["lcd-white"])
        self._render_values()

    def _shown_interval(self) -> str:
        """条件チップの取得周期（試験中は試験の値）"""
        if self.running and self.session is not None:
            return f"{self.session.cond.interval:g}"
        return self.interval_var.get()

    def _update_state_label(self) -> None:
        s, session = self.state, self.session
        if s == RUNNING and session is not None and session.phase is not None:
            c = session.cond
            where = "最後の充電" if session.final_charging else f"{session.cycle}/{c.cycles} サイクル"
            elapsed = session.phase_elapsed()
            t = f"  {display.fmt_elapsed(elapsed)}" if elapsed is not None else ""
            text, color = f"● {session.phase}中  {where}{t}", C["lcd-value"]
        elif s == STARTING:
            text, color = "開始しています…", C["lcd-white"]
        elif s == STOPPING:
            text, color = "停止しています…", C["lcd-white"]
        elif s == DONE and self.anomaly_lock:
            text, color = "● 異常停止中（負荷 OFF・給電停止を保持）", C["lcd-warn"]
        elif s == DONE and self.result is not None:
            reason = self.result.end_reason
            if reason == END_REASON_ANOMALY:  # 異常停止を解除したあと
                text, color = "異常停止（解除済み）", C["lcd-white"]
            else:
                text, color = ("完了" if reason == END_REASON_DONE else f"完了: {reason}"), C["lcd-white"]
        elif not self.ready:
            missing = [n for n, cl in (("SDL", self.sdl), ("Arduino", self.arduino)) if cl is None]
            text, color = f"未接続（{'・'.join(missing)}）", C["lcd-label"]
        else:
            text, color = "待機中", C["lcd-white"]
        self.state_label.configure(text=text, fg=color)
        self._fit_plan()

    def _plan_text(self) -> str:
        s = self.session
        if self.running and s is not None and s.base_name:
            return f"保存予定: {s.base_name}.csv"
        if self.state == DONE and self.result is not None:
            r = self.result
            return f"保存済み: {r.csv_path.name}" if r.csv_path else "保存できませんでした（一時ファイルを残しました）"
        cur = try_number(self.current_var.get(), settings_mod.CURRENT_RANGE)
        cutoff = try_number(self.cutoff_var.get(), settings_mod.CUTOFF_RANGE)
        name = recorder.name_from("YYYYMMDD_HHMM", recorder.MODE_CC, cur, cutoff, None)
        return f"保存予定: {recorder.file_base_name(name + '_サイクル', self.number_var.get() or None)}.csv"

    def _fit_plan(self) -> None:
        width = self._status_row.winfo_width()
        if width <= 1:
            self.plan_label.configure(text=self._plan_full)
            return
        used = sum(w.winfo_reqwidth() for w in (self.phase_label, self.load_label, self.state_label)) + px(56)
        self.plan_label.configure(text=gui.elide_middle(self._plan_full, width - used, self._plan_font.measure))

    def _render_values(self) -> None:
        fmt = {"v": display.fmt_voltage, "i": display.fmt_current, "p": display.fmt_power,
               "gv": display.fmt_voltage, "gi": fmt_gauge_current, "soc": fmt_percent, "soh": fmt_percent, "temp": fmt_temperature,
               "elapsed": display.fmt_elapsed}
        for key, label in self.value_labels.items():
            value = self.values[key]
            unit = self.unit_labels.get(key)
            if value is None:
                label.configure(text=DASH, fg=C["lcd-dim"])
                if unit is not None:
                    unit.configure(text=GAUGE_SAMPLES[key][1], fg=C["lcd-dim"])
                continue
            text, color = fmt[key](value), C["lcd-white"] if key == "elapsed" else C["lcd-value"]
            if unit is not None:  # 下段は 数字 と 単位（小さい文字）に分けて出す
                text, _, u = text.rpartition(" ")
                unit.configure(text=u, fg=color)
            label.configure(text=text, fg=color)

    def _set_values(self, **values) -> None:
        self.values.update(values)
        self._render_values()

    # ================================================================== 接続
    def on_connect_sdl(self) -> None:
        if self.running or "sdl" in self.connecting:
            return
        if self.sdl is not None:
            client, self.sdl = self.sdl, None
            threading.Thread(target=client.close, daemon=True).start()
            self._set_values(v=None, i=None, p=None)
            self.message("SDL を切断しました")
            self._after_connection_change()
            return
        host = self.host_var.get().strip()
        try:
            port = int(self.port_var.get().strip())
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            messagebox.showerror(APP_TITLE, "ポートは 1〜65535 の整数で入力してください")
            return
        if not host:
            messagebox.showerror(APP_TITLE, "IP アドレスを入力してください")
            return
        client = SDLClient(host, port)
        self.connecting.add("sdl")
        self._refresh()
        self._run_bg(client.connect, lambda idn: self._on_connected("sdl", client, idn),
                     lambda e: self._on_connect_failed("sdl", e))

    def on_connect_arduino(self) -> None:
        if self.running or "arduino" in self.connecting:
            return
        if self.arduino is not None:
            client, self.arduino = self.arduino, None
            threading.Thread(target=client.close, daemon=True).start()
            self._set_values(**GAUGE_NONE)
            self.message("Arduino を切断しました")
            self._after_connection_change()
            return
        port = self.ard_port_var.get().strip()
        if not port:
            messagebox.showerror(APP_TITLE, "Arduino の COM ポートを選んでください")
            return
        client = ArduinoClient(port, boot_wait=0 if "://" in port else arduino_client.BOOT_WAIT)
        self.connecting.add("arduino")
        self._refresh()
        self._run_bg(client.connect, lambda idn: self._on_connected("arduino", client, idn),
                     lambda e: self._on_connect_failed("arduino", e))

    def _on_connected(self, name: str, client, idn: str) -> None:
        self.connecting.discard(name)
        if name == "sdl":
            self.sdl = client
            self.settings.host, self.settings.port = client.host, client.port
        else:
            self.arduino = client
            self.settings.arduino_port = client.port
        self.message(f"{'SDL' if name == 'sdl' else 'Arduino'} に接続しました: {idn}")
        self._after_connection_change()

    def _on_connect_failed(self, name: str, exc: BaseException) -> None:
        self.connecting.discard(name)
        if name == "sdl":
            text = str(exc) if isinstance(exc, SDLError) else CONNECT_ERROR_MESSAGE
        else:
            text = str(exc) if isinstance(exc, ArduinoError) else arduino_client.CONNECT_ERROR_MESSAGE
        self._refresh()
        self.message(text, "error")
        messagebox.showerror(APP_TITLE, text)

    def _after_connection_change(self) -> None:
        self._refresh()
        if not self.running:
            self._start_monitor()

    # 待機中の表示（1 秒ごとに SDL と BQ27426 を読む）
    def _start_monitor(self) -> None:
        self._stop_monitor()
        if self.sdl is None and self.arduino is None:
            return
        stop = threading.Event()
        self._monitor_stop = stop
        threading.Thread(target=self._monitor_loop, args=(self.sdl, self.arduino, stop), name="idle-monitor",
                         daemon=True).start()

    def _stop_monitor(self) -> None:
        if self._monitor_stop is not None:
            self._monitor_stop.set()
            self._monitor_stop = None

    def _monitor_loop(self, sdl, arduino, stop: threading.Event) -> None:
        while not stop.is_set():
            values = {}
            locked = self.anomaly_lock is not None
            reasserted = []
            if sdl is not None:
                try:
                    m = sdl.measure()
                    values.update(v=m.voltage, i=m.current, p=m.power)
                except SDLError:
                    values.update(v=None, i=None, p=None)
                if locked:  # 異常停止中：負荷が ON に戻っていたら OFF にし直す
                    try:
                        if sdl.load_state():
                            sdl.set_load(False)
                            reasserted.append("負荷")
                    except SDLError:
                        pass
            if arduino is not None:
                try:
                    g = arduino.read_gauge()
                    values.update(gauge_values(g))
                except ArduinoError:
                    values.update(GAUGE_NONE)
                try:
                    values["_charge_on"] = arduino.charge_state()
                    if locked and values["_charge_on"]:  # 異常停止中：給電が ON に戻っていたら OFF にし直す
                        arduino.set_charge(False)
                        values["_charge_on"] = False
                        reasserted.append("給電")
                except ArduinoError:
                    values["_charge_on"] = None
            values["_reasserted"] = reasserted
            if not stop.is_set():
                self.ui_queue.put((self._on_idle_values, (stop, values)))
            stop.wait(IDLE_INTERVAL)

    def _on_idle_values(self, stop, values) -> None:
        if stop.is_set() or self.running:
            return
        charge_on = values.pop("_charge_on", None)
        reasserted = values.pop("_reasserted", [])
        self._set_values(**values)
        if reasserted and self.anomaly_lock:
            text = f"異常停止中のため、ON に戻っていた{'・'.join(reasserted)}を OFF にし直しました"
            log.warning(text)
            self.message(text, "warn")
        self._watch_idle(values.get("i"), values.get("gi"), charge_on)

    def _watch_idle(self, sdl_current, gauge_ma, charge_on) -> None:
        """試験していないあいだも、給電を止めているのに充電電流・負荷 OFF なのに放電電流が流れていないか見る。
        異常停止中は、異常を一度知らせてあるので知らせ直さない"""
        if self.anomaly_lock:
            return
        lim = AnomalyLimits()
        found = {"charge": charge_on is False and gauge_ma is not None and gauge_ma > lim.leak_charge_ma,
                 "load": sdl_current is not None and sdl_current > lim.leak_load_a}
        for key, bad in found.items():
            self._idle_counts[key] = self._idle_counts[key] + 1 if bad else 0
        if self._idle_counts["charge"] >= IDLE_ALERT_COUNT:
            text = (f"待機中（給電停止）なのに充電電流が流れています（BQ27426 {gauge_ma:+.0f} mA）。"
                    "BQ51013B の EN1/EN2 と送電器を確認してください")
        elif self._idle_counts["load"] >= IDLE_ALERT_COUNT:
            text = f"待機中（負荷 OFF）なのに放電電流が流れています（SDL {sdl_current:.3f} A）。SDL を確認してください"
        else:
            if self._idle_alert and not any(self._idle_counts.values()):
                self._idle_alert = None
                self.message("待機中の異常はおさまりました")
            return
        if self._idle_alert is None:
            self._idle_alert = text
            log.error("待機中の異常: %s", text)
            self.message(text, "error")
            if self.sound_var.get():
                self._stop_alarm()
                self._alarm = notify.start_alarm(notify.ALERT)

    # ================================================================== 試験
    def _sanitize_number(self) -> None:
        text = self.number_var.get()
        clean = recorder.sanitize_number(text)
        if clean != text:
            self.number_var.set(clean)

    def note(self) -> str:
        return self.note_text.get("1.0", "end-1c")

    def _on_note_modified(self, _event=None) -> None:
        if self.session is not None:
            self.session.note = self.note()
        self.note_text.edit_modified(False)

    def read_conditions(self) -> CycleConditions:
        current = parse_number(self.current_var.get(), "放電電流", *settings_mod.CURRENT_RANGE, "A", 3)
        cutoff = parse_number(self.cutoff_var.get(), "終止電圧", *settings_mod.CUTOFF_RANGE, "V", 3)
        done_ma = parse_number(self.done_ma_var.get(), "充電完了の電流", *cycle_settings.CHARGE_DONE_MA_RANGE, "mA", 0)
        max_h = parse_number(self.max_h_var.get(), "充電上限", *cycle_settings.CHARGE_MAX_H_RANGE, "時間", 1)
        try:
            rest = parse_number(self.rest_var.get(), "切替の休止", *cycle_settings.REST_RANGE, "秒", 0)
        except InputError as e:
            raise InputError(f"{e}（最大 5 時間）") from None
        start_with = START_DISCHARGE if self.discharge_first_var.get() else START_CHARGE
        max_v = parse_number(self.max_v_var.get(), "異常検知の電圧の上限", *cycle_settings.MAX_VOLTAGE_RANGE, "V", 2)
        max_t = parse_number(self.max_t_var.get(), "異常検知の温度の上限", *cycle_settings.MAX_TEMP_RANGE, "℃", 0)
        if max_v <= cutoff:
            raise InputError("異常検知の電圧の上限は終止電圧より高くしてください")
        lo, hi = cycle_settings.CYCLES_RANGE
        try:
            cycles = int(self.cycles_var.get().strip())
        except ValueError:
            cycles = 0
        if not lo <= cycles <= hi:
            raise InputError(f"サイクル数は {lo}〜{hi} の整数で入力してください")
        interval = float(self.interval_var.get() or 0)
        if interval not in cycle_settings.INTERVAL_PRESETS:
            raise InputError("取得周期は 1・2・5・10 秒から選んでください")
        return CycleConditions(model=self.model_var.get().strip(), current=current, cutoff=cutoff, interval=interval,
                               charge_done_ma=done_ma, charge_done_s=cycle_session.CHARGE_DONE_S,
                               charge_max_h=max_h, cycles=cycles,
                               final_charge=self.final_charge_var.get(), von=round(cutoff - gui.VON_OFFSET_V, 3),
                               number=self.number_var.get(), max_voltage=max_v, max_temp=max_t, rest_s=rest,
                               start_with=start_with)

    def on_onoff(self) -> None:
        if self.state == RUNNING:
            self.on_stop()
        else:
            self.on_start()

    # ================================================================== 配線チェック
    def on_gauge_config(self) -> None:
        """［BQ27426 設定］：設定の画面を開く。開いている間は待機中の読み出しを止める（設定の読み書きと重ねない）"""
        if self.arduino is None or self.running or self.gauge_cfg is not None:
            return
        self._stop_monitor()
        self.gauge_cfg = GaugeConfigDialog(self.root, self.fonts, self.ui_queue, self.arduino,
                                           lambda text: self.message(text), self._on_gauge_config_closed,
                                           store=self.learned_store, model=self.model_var.get().strip(),
                                           number=self.number_var.get().strip())
        self._refresh()

    def _on_gauge_config_closed(self) -> None:
        self.gauge_cfg = None
        self._after_connection_change()  # 待機中の表示を再開

    def on_wiring_check(self) -> None:
        if self.state not in (IDLE, DONE) or not self.ready or self._saving or self.wiring is not None:
            return
        self.wiring = WiringDialog(self.root, self.fonts, self.ui_queue, self._begin_wiring, self._end_wiring,
                                   self._on_wiring_closed, test_current=wiring_check.TEST_CURRENT)
        self._refresh()

    def _on_wiring_closed(self) -> None:
        self.wiring = None
        self._refresh()

    def _begin_wiring(self, on_update, step: bool = False, on_pause=None):
        """［チェック開始］：充電・放電を少し行うので、異常停止中なら解除を確かめ、待機中の表示を止める"""
        if not self.ready or self.state not in (IDLE, DONE):
            return None
        if self.anomaly_lock:
            question = (f"異常を検知して止まっています。\n\n{self.anomaly_lock}\n\n"
                        "配線チェックでは充電と放電を少し行います。異常停止を解除してチェックを始めますか？")
            if not messagebox.askyesno(APP_TITLE, question, icon="warning", default="no", parent=self.wiring.win):
                return None
            log.warning("配線チェックのため異常停止を解除: %s", self.anomaly_lock)
            self.anomaly_lock = None
        cutoff = try_number(self.cutoff_var.get(), settings_mod.CUTOFF_RANGE) or self.settings.cutoff
        max_v = try_number(self.max_v_var.get(), cycle_settings.MAX_VOLTAGE_RANGE) or self.settings.max_voltage
        self._stop_monitor()
        self._idle_counts = {"charge": 0, "load": 0}
        self.message("配線チェック中です（充電・放電を少し行います）")
        return wiring_check.WiringCheck(self.sdl, self.arduino, cutoff=cutoff, max_voltage=max_v,
                                        on_update=on_update, step=step, on_pause=on_pause)

    def _end_wiring(self, result) -> None:
        self.message(result.summary(), "info" if result.ok else "warn" if result.stopped else "error")
        self._after_connection_change()  # 待機中の表示を再開

    def on_start(self) -> None:
        if self.state not in (IDLE, DONE) or not self.ready or self._saving:
            return
        self._stop_alarm()
        if self.anomaly_lock:
            question = (f"異常を検知して止まっています。\n\n{self.anomaly_lock}\n\n"
                        "原因を取り除きましたか？異常停止を解除して試験を始めますか？")
            if not messagebox.askyesno(APP_TITLE, question, icon="warning", default="no"):
                self.message("異常停止中のままにしました（負荷 OFF・給電停止を保持）", "warn")
                return
            log.warning("異常停止を解除: %s", self.anomaly_lock)
            self.anomaly_lock = None
        try:
            cond = self.read_conditions()
        except InputError as e:
            messagebox.showerror(APP_TITLE, str(e))
            return
        items = cycle_warnings(cond)
        if items:
            text = ("設定を確認してください。\n\n" + "\n".join(f"・{t}" for t in items)
                    + "\n\nこの設定で試験を開始しますか？")
            if not messagebox.askyesno(APP_TITLE, text, icon="warning", default="no"):
                self.message("試験を開始しませんでした（設定を確認してください）", "warn")
                return
        self._remember_settings()
        cycle_settings.save(self.settings)
        self._stop_monitor()
        session = CycleSession(self.sdl, self.arduino, Path(self.folder_var.get()), cond, note=self.note(),
                               learned=self.learned_store)
        self.session = session
        self.result = None
        self._set_values(**dict.fromkeys(self.values))
        self._graph_key = None
        self._set_state(STARTING)
        self._draw_graph(force=True)
        self._update_capacity(force=True)
        self._run_bg(session.start, lambda _r: self._on_started(session), self._on_start_failed)

    def _on_started(self, session: CycleSession) -> None:
        self._set_state(RUNNING)
        c = session.cond
        self.message(f"サイクル試験を開始しました（{c.cycles} サイクル。まず充電します。"
                     f"充電完了 {c.charge_done_ma:g} mA 以下 {c.charge_done_s:g} 秒 または {c.charge_max_h:g} 時間）")

    def _on_start_failed(self, exc: BaseException) -> None:
        self.session = None
        self._set_state(IDLE)
        self._draw_graph(force=True)
        self._update_capacity(force=True)
        self._start_monitor()
        if not isinstance(exc, (CycleStartError, SDLError, ArduinoError)):
            log.error("試験開始で想定外のエラー", exc_info=exc)
        text = str(exc)
        self.message(text, "error")
        messagebox.showwarning(APP_TITLE, text)

    def on_stop(self) -> None:
        if self.state != RUNNING or self.session is None:
            return
        self.session.note = self.note()
        self.session.request_stop()
        self._set_state(STOPPING)

    def _on_sample(self, s) -> None:
        g = s.gauge
        self._set_values(v=s.voltage, i=s.current, p=s.power, elapsed=s.elapsed, **gauge_values(g))

    def _on_phase(self, phase: str) -> None:
        self._refresh()
        s = self.session
        if s is None:
            return
        if phase == PHASE_CHARGE:
            where = "最後の充電" if s.final_charging else f"{s.cycle} サイクル目の充電"
            self.message(f"{where}を始めました（負荷 OFF・給電 ON）")
        elif phase == PHASE_DISCHARGE:
            self.message(f"{s.cycle} サイクル目の放電を始めました（{s.cond.current:.3f} A・給電 OFF）")
        else:
            nxt = "放電" if s._next_phase == PHASE_DISCHARGE else "充電"
            self.message(f"{s.cond.rest_s:g} 秒休止してから{nxt}を始めます（負荷 OFF・給電 OFF）")

    def _on_finished(self, result) -> None:
        self.result = result
        if result.end_reason == END_REASON_ANOMALY:
            # 知らせるのはこの 1 回。解除するまで負荷 OFF・給電停止を保つ（待機中の見張りが 1 秒ごとに確かめる）
            self.anomaly_lock = result.anomaly or END_REASON_ANOMALY
            log.error("異常停止中にします: %s", self.anomaly_lock)
        self._set_state(DONE)
        self._draw_graph(force=True)
        self._update_capacity(force=True)
        self._start_monitor()
        problems = [m for m in ([result.error] if result.error else []) + result.messages if m]
        n = len([r for r in result.records if r.discharge_mah is not None])
        if result.csv_path is None:
            text, level = result.error or "保存できませんでした", "error"
        else:
            if result.end_reason == END_REASON_DONE:
                head = f"サイクル試験（放電 {n} 回）が終わりました。"
            elif result.end_reason == END_REASON_ANOMALY:
                head = "異常を検知して止めました（負荷 OFF・給電停止）。"
            else:
                head = f"{result.end_reason}で停止しました。"
            text, level = f"{head}保存しました: {result.csv_path}", "info"
        if problems:
            level = "error"
        full = "\n".join([text] + [m for m in problems if m != text])
        self.message(full.replace("\n", " / "), level)
        if self._closing_after_stop:
            self._quit()
            return
        self._start_alarm(result, bool(problems))
        try:
            if problems:
                messagebox.showerror(APP_TITLE, full)
            elif not result.stopped_by_user:
                messagebox.showinfo(APP_TITLE, full)
        finally:
            self._stop_alarm()

    def _start_alarm(self, result, problems: bool) -> None:
        if not self.sound_var.get() or result.stopped_by_user:
            return
        self._stop_alarm()
        self._alarm = notify.start_alarm(notify.ALERT if problems or result.end_reason != END_REASON_DONE
                                         else notify.DONE)

    def _stop_alarm(self) -> None:
        if self._alarm is not None:
            self._alarm.stop()
            self._alarm = None

    def on_save_csv(self) -> None:
        if self.state != DONE or self.session is None or self._saving:
            return
        self.session.note = self.note()
        self._saving = True
        self._refresh()
        self._run_bg(self.session.save, self._on_csv_saved, self._on_csv_save_failed)

    def _on_csv_saved(self, result) -> None:
        self._saving = False
        self.result = result
        self._refresh()
        if not result.save_ok:
            self.message(result.error or "保存できませんでした", "error")
            messagebox.showerror(APP_TITLE, result.error or "保存できませんでした")
            return
        self.message(f"保存しました: {result.csv_path}")

    def _on_csv_save_failed(self, exc: BaseException) -> None:
        self._saving = False
        self._refresh()
        log.error("CSV 保存で想定外のエラー", exc_info=exc)
        self.message(f"保存できませんでした: {exc}", "error")
        messagebox.showerror(APP_TITLE, f"保存できませんでした: {exc}")

    def on_save_graph(self) -> None:
        s = self.session
        if s is None or s.run_dir is None:
            return
        path = s.run_dir / f"{s.base_name}_{datetime.now():%H%M%S}.png"
        t, v, gv, gi = s.graph_data()
        try:
            cycle_plotting.render_png(path, t, v, gv, gi, s.cond.cutoff, s.cond.current, s.title_lines(),
                                      markers=s.markers(), amounts=s.amounts())
        except Exception as e:  # noqa: BLE001
            log.exception("グラフを保存できません")
            self.message(f"グラフを保存できませんでした: {path}", "error")
            messagebox.showerror(APP_TITLE, f"グラフを保存できませんでした: {path}\n{e}")
            return
        self.message(f"グラフを保存しました: {path}")

    # ================================================================== グラフ
    def _graph_tick(self) -> None:
        try:
            self._draw_graph()
            self._update_capacity()
            s = self.session
            if self.state == RUNNING and s is not None and s.start_monotonic is not None:
                self._set_values(elapsed=time.monotonic() - s.start_monotonic)
                self._update_state_label()
        finally:
            try:
                self.root.after(GRAPH_MS, self._graph_tick)
            except tk.TclError:
                pass

    def _draw_graph(self, force: bool = False) -> None:
        s = self.session
        if s is not None:
            t, v, gv, gi = s.graph_data()
            cutoff, current, markers = s.cond.cutoff, s.cond.current, s.markers()
        else:
            t = v = gv = gi = []
            cutoff = try_number(self.cutoff_var.get(), settings_mod.CUTOFF_RANGE)
            current = try_number(self.current_var.get(), settings_mod.CURRENT_RANGE)
            markers = []
        fit = self.time_span is None and s is not None and s.finished and len(t) >= 2
        key = (id(s), len(t), cutoff, current, self.time_span, fit, len(markers))
        if not force and key == self._graph_key:
            return
        self._graph_key = key
        self.plot.update_cycle(t, v, gv, gi, cutoff, current, self.time_span, fit=fit, markers=markers)
        self.canvas.draw_idle()

    # ================================================================== 容量・SOC
    def on_capacity(self) -> None:
        if self.capacity is not None and self.capacity.exists():
            self.capacity.lift()
            return
        self.capacity = CapacityWindow(self.root, self.fonts, self._on_capacity_closed)
        self._update_capacity(force=True)

    def _on_capacity_closed(self) -> None:
        self.capacity = None

    def _update_capacity(self, force: bool = False) -> None:
        """容量・SOC のサブウィンドウを今のデータで描き直す（開いているときだけ）"""
        w = self.capacity
        if w is None or not w.exists():
            return
        s = self.session
        if s is not None:
            t, rm, soc, soh = s.capacity_data()
            markers = s.markers()
        else:
            t, rm, soc, soh, markers = [], [], [], [], []
        full = self.values.get("full")
        fit = self.time_span is None and s is not None and s.finished and len(t) >= 2
        w.show_values(self.values.get("rm"), self.values.get("soc"), full, self.values.get("soh"))
        w.update(t, rm, soc, full, self.time_span, fit, markers, force=force, soh=soh)

    def apply_span(self) -> None:
        try:
            span = gui.parse_span(self.span_var.get())
        except InputError as e:
            self.span_var.set(gui.format_span(self.time_span))
            self.message(str(e), "warn")
            return
        self.span_var.set(gui.format_span(span))
        if span != self.time_span:
            self.time_span = span
            self._draw_graph(force=True)
            self._update_capacity(force=True)

    # ================================================================== 保存先・終了
    def on_browse(self) -> None:
        folder = filedialog.askdirectory(parent=self.root, title="保存先フォルダ",
                                         initialdir=self.folder_var.get() or None, mustexist=True)
        if folder:
            self.folder_var.set(os.path.normpath(folder))
            self.settings.folder = self.folder_var.get()
            self._check_partials()

    def _check_partials(self) -> None:
        found = recorder.find_partial_files(Path(self.folder_var.get()))
        if found:
            more = f" ほか {len(found) - 1} 件" if len(found) > 1 else ""
            self.message(f"前回の記録が途中で終了しています: {found[0]}{more}", "warn")

    def _remember_settings(self) -> None:
        s = self.settings
        if self.host_var.get().strip():
            s.host = self.host_var.get().strip()
        try:
            port = int(self.port_var.get())
            if 1 <= port <= 65535:
                s.port = port
        except ValueError:
            pass
        if self.ard_port_var.get().strip():
            s.arduino_port = self.ard_port_var.get().strip()
        if self.folder_var.get():
            s.folder = self.folder_var.get()
        for name, var, rng in (("current", self.current_var, settings_mod.CURRENT_RANGE),
                               ("cutoff", self.cutoff_var, settings_mod.CUTOFF_RANGE),
                               ("charge_done_ma", self.done_ma_var, cycle_settings.CHARGE_DONE_MA_RANGE),
                               ("charge_max_h", self.max_h_var, cycle_settings.CHARGE_MAX_H_RANGE),
                               ("max_voltage", self.max_v_var, cycle_settings.MAX_VOLTAGE_RANGE),
                               ("max_temp", self.max_t_var, cycle_settings.MAX_TEMP_RANGE),
                               ("rest_s", self.rest_var, cycle_settings.REST_RANGE)):
            value = try_number(var.get(), rng)
            if value is not None:
                setattr(s, name, value)
        try:
            cycles = int(self.cycles_var.get())
            if cycle_settings.CYCLES_RANGE[0] <= cycles <= cycle_settings.CYCLES_RANGE[1]:
                s.cycles = cycles
        except ValueError:
            pass
        if self.interval_var.get() and float(self.interval_var.get()) in cycle_settings.INTERVAL_PRESETS:
            s.interval = float(self.interval_var.get())
        s.final_charge = self.final_charge_var.get()
        s.start_with = START_DISCHARGE if self.discharge_first_var.get() else START_CHARGE
        s.keep_awake = self.keep_awake_var.get()
        s.sound = self.sound_var.get()

    def on_close(self) -> None:
        if self.wiring is not None and self.wiring.running:  # 配線チェックを止めてから（負荷 OFF・給電 OFF）
            self.wiring.on_start_stop()
            self.message("配線チェックを止めています。終わってから閉じてください", "warn")
            return
        if self.running:
            if self.state == STOPPING:
                return
            if not messagebox.askyesno(APP_TITLE, CLOSE_QUESTION, detail=CLOSE_DETAIL, icon="warning"):
                return
            self._closing_after_stop = True
            self.on_stop()
            return
        self._quit()

    def _quit(self) -> None:
        self._stop_alarm()
        self._stop_monitor()
        self._remember_settings()
        cycle_settings.save(self.settings)
        power.keep_awake(False)
        for client in (self.sdl, self.arduino):
            if client is not None:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    # ================================================================== その他
    def _run_bg(self, func, on_ok, on_err) -> None:
        def worker():
            try:
                value = func()
            except BaseException as e:  # noqa: BLE001
                self.ui_queue.put((on_err, (e,)))
            else:
                self.ui_queue.put((on_ok, (value,)))

        threading.Thread(target=worker, daemon=True).start()

    def _poll(self) -> None:
        try:
            while True:
                try:
                    func, args = self.ui_queue.get_nowait()
                except queue.Empty:
                    break
                func(*args)
            s = self.session
            while s is not None and s is self.session:
                try:
                    kind, payload = s.events.get_nowait()
                except queue.Empty:
                    break
                if kind == "sample":
                    self._on_sample(payload)
                elif kind == "phase":
                    self._on_phase(payload)
                elif kind == "status":
                    self.message(payload, "warn")
                elif kind == "learned":
                    self.message(f"BQ27426 の学習値を保存しました（型番 {payload.model or 'なし'}・Qmax {payload.learned.qmax}・"
                                 f"Update Status 0x{payload.learned.update_status:02X}）")
                elif kind == "finished":
                    self._on_finished(payload)
        finally:
            try:
                self.root.after(POLL_MS, self._poll)
            except tk.TclError:
                pass

    def _after_shown(self) -> None:
        gui.App._apply_taskbar_icon(self)
        ready = os.environ.get("SDL_LOGGER_READY_FILE")
        if ready:
            self.root.update_idletasks()
            try:
                Path(ready).write_text("ready", encoding="utf-8")
            except OSError:
                pass
        self._check_partials()

    def _on_tk_error(self, exc_type, exc, tb) -> None:
        log.error("画面の処理で想定外のエラー", exc_info=(exc_type, exc, tb))
        try:
            messagebox.showerror(APP_TITLE, f"想定外のエラーが発生しました:\n{exc}\n\n詳細は sdl_logger.log を参照してください")
        except tk.TclError:
            pass


"""BQ27426 の設定の画面（SDL_CycleLogger の［BQ27426 設定］で開く）

BQ27426 の 設計容量・設計エネルギー・終止電圧・テーパー電流（Taper Rate）を読み、入力した値を書き込む。
書き込みは手動だけ（試験の開始時などに自動では書かない）。読み書きは Arduino（スケッチ 1.7 以降）経由で 1〜3 秒かかるので
作業用のスレッドで行い、結果は ui_queue で受け取る。
"""

from __future__ import annotations

import logging
import threading
import tkinter as tk
from tkinter import messagebox

import arduino_client as ac
from display import DASH
from gui import BoxEntry, FlatButton, Segmented
from theme import C, Fonts, px

log = logging.getLogger("sdl.gaugecfg")

TITLE = "BQ27426 設定"
# 項目: (キー, 名前, 単位, 入力の桁)
FIELDS = (("dc", "設計容量", "mAh", 0), ("de", "設計エネルギー", "mWh", 0), ("tv", "終止電圧", "V", 3),
          ("taper", "テーパー電流", "mA", 0), ("tapv", "テーパー電圧", "V", 3), ("vchg", "充電終了電圧", "V", 3))
VOLTAGE_KEYS = ("tapv", "vchg")  # Chem Data の値（スケッチ 1.9 以降）


# ケミストリプロファイルの選択肢（表示, Chem ID）
CHEM_OPTIONS = [("4.2 V", "1202"), ("4.35 V", "3230"), ("4.4 V", "3142")]


def chem_text(chem: str | None) -> str:
    if chem is None:
        return "-（スケッチ 1.8 以降）"
    return f"{chem}（{ac.CHEM_PROFILES.get(chem, '?').replace('（初期値）', '')}）"


class InputError(Exception):
    pass


def parse_voltages(texts: dict[str, str]) -> tuple[int, int]:
    """テーパー電圧・充電終了電圧の入力（V）→ (Taper Voltage mV, V at Chg Term mV)。おかしければ InputError"""
    out = []
    for key, name, (lo, hi) in (("tapv", "テーパー電圧", ac.TAPER_VOLTAGE_RANGE),
                                ("vchg", "充電終了電圧", ac.CHARGE_TERM_VOLTAGE_RANGE)):
        try:
            mv = round(float(texts[key].strip()) * 1000)
        except ValueError:
            raise InputError(f"{name}を数値で入力してください") from None
        if not lo <= mv <= hi:
            raise InputError(f"{name}は {lo / 1000:.3f}〜{hi / 1000:.3f} V で入力してください")
        out.append(mv)
    return out[0], out[1]


def parse_inputs(texts: dict[str, str]) -> tuple[int, int, int, int]:
    """入力欄の文字 → (設計容量 mAh, 設計エネルギー mWh, 終止電圧 mV, Taper Rate)。おかしければ InputError"""
    def num(key: str, name: str) -> float:
        try:
            return float(texts[key].strip())
        except ValueError:
            raise InputError(f"{name}を数値で入力してください") from None

    dc = round(num("dc", "設計容量"))
    de = round(num("de", "設計エネルギー"))
    tv = round(num("tv", "終止電圧") * 1000)
    taper = num("taper", "テーパー電流")
    for value, (lo, hi), name, unit in ((dc, ac.DESIGN_CAPACITY_RANGE, "設計容量", "mAh"),
                                        (de, ac.DESIGN_ENERGY_RANGE, "設計エネルギー", "mWh")):
        if not lo <= value <= hi:
            raise InputError(f"{name}は {lo}〜{hi} {unit} で入力してください")
    lo, hi = ac.TERMINATE_VOLTAGE_RANGE
    if not lo <= tv <= hi:
        raise InputError(f"終止電圧は {lo / 1000:.3f}〜{hi / 1000:.3f} V で入力してください")
    if taper <= 0:
        raise InputError("テーパー電流は 0 より大きい値で入力してください")
    rate = ac.taper_rate_for(dc, taper)
    lo, hi = ac.TAPER_RATE_RANGE
    if not lo <= rate <= hi:
        raise InputError(f"テーパー電流は {dc / (0.1 * hi):.0f}〜{dc / (0.1 * lo):.0f} mA で入力してください"
                         f"（設計容量 {dc} mAh のとき）")
    return dc, de, tv, rate


class GaugeConfigDialog:
    """client: ArduinoClient。on_written(text) は書き込みが終わったら（メッセージ欄用）、on_closed() は閉じたら呼ぶ"""

    def __init__(self, root: tk.Tk, fonts: Fonts, ui_queue, client, on_written, on_closed):
        self.root, self.fonts, self.ui_queue, self.client = root, fonts, ui_queue, client
        self.on_written, self.on_closed = on_written, on_closed
        self.config: ac.GaugeConfig | None = None
        self.busy = False
        f = fonts
        bg = C["panel"]
        win = tk.Toplevel(root, bg=bg)
        self.win = win
        win.title(TITLE)
        win.transient(root)
        win.resizable(False, False)
        win.protocol("WM_DELETE_WINDOW", self.on_close)
        body = tk.Frame(win, bg=bg)
        body.pack(fill="both", expand=True, padx=px(20), pady=px(16))

        tk.Label(body, text=TITLE, font=f.ui_px(17, True), bg=bg, fg=C["text"]).pack(anchor="w")
        tk.Label(body, text=("BQ27426（燃料ゲージ）の設定を読み、入力した値を書き込みます。\n"
                             "・電池を外す（BQ27426 の電源が切れる）と初期値に戻ります。そのときは書き込み直してください\n"
                             "・SOH は、BQ27426 が電池を学習してから表示されます（満充電 → 休止 → 放電 → 休止 を何回か）"),
                 font=f.ui_px(12), bg=bg, fg=C["text-sub"], justify="left").pack(anchor="w", pady=(px(6), px(12)))

        table = tk.Frame(body, bg="#ffffff", highlightthickness=1, highlightbackground=C["panel-border"])
        table.pack(fill="x")
        head = {"font": f.ui_px(12, True), "bg": "#ffffff", "fg": C["text-sub"]}
        tk.Label(table, text="項目", anchor="w", **head).grid(row=0, column=0, sticky="w", padx=px(12), pady=px(8))
        tk.Label(table, text="今の設定", anchor="e", **head).grid(row=0, column=1, sticky="e", padx=px(12))
        tk.Label(table, text="書き込む値", anchor="w", **head).grid(row=0, column=2, sticky="w", padx=px(12))
        table.columnconfigure(1, minsize=px(150))
        table.columnconfigure(2, minsize=px(210))  # ケミストリの 3 つのボタンが収まる幅
        self.current: dict[str, tk.Label] = {}
        self.vars: dict[str, tk.StringVar] = {}
        self.boxes: list[BoxEntry] = []
        self.box_by_key: dict[str, BoxEntry] = {}
        for r, (key, name, unit, _digits) in enumerate(FIELDS, start=1):
            tk.Frame(table, height=1, bg="#e3e6e9").grid(row=2 * r - 1, column=0, columnspan=4, sticky="ew")
            tk.Label(table, text=name, font=f.ui_px(14, True), bg="#ffffff", fg=C["text"], anchor="w").grid(
                row=2 * r, column=0, sticky="w", padx=px(12), pady=px(6))
            cur = tk.Label(table, text=DASH, font=f.num_px(14), bg="#ffffff", fg=C["text-sub"], anchor="e")
            cur.grid(row=2 * r, column=1, sticky="e", padx=px(12))
            self.current[key] = cur
            cell = tk.Frame(table, bg="#ffffff")
            cell.grid(row=2 * r, column=2, sticky="w", padx=(px(12), px(12)))
            var = tk.StringVar(value="")
            box = BoxEntry(cell, var, f.num_px(14), width=90)
            box.frame.pack(side="left")
            tk.Label(cell, text=unit, font=f.ui_px(13), bg="#ffffff", fg=C["text-sub"]).pack(side="left",
                                                                                             padx=(px(6), 0))
            self.vars[key] = var
            self.boxes.append(box)
            self.box_by_key[key] = box
        # ケミストリプロファイル（BQ27426 に組み込みの 3 つ。電池の最大充電電圧で選ぶ）
        r = len(FIELDS) + 1
        tk.Frame(table, height=1, bg="#e3e6e9").grid(row=2 * r - 1, column=0, columnspan=4, sticky="ew")
        tk.Label(table, text="ケミストリ", font=f.ui_px(14, True), bg="#ffffff", fg=C["text"], anchor="w").grid(
            row=2 * r, column=0, sticky="w", padx=px(12), pady=px(6))
        self.chem_current = tk.Label(table, text=DASH, font=f.num_px(14), bg="#ffffff", fg=C["text-sub"], anchor="e")
        self.chem_current.grid(row=2 * r, column=1, sticky="e", padx=px(12))
        self.chem_var = tk.StringVar(value="")
        self.chem_segment = Segmented(table, fonts, self.chem_var, CHEM_OPTIONS)
        self.chem_segment.frame.configure(bg="#ffffff")
        self.chem_segment.frame.grid(row=2 * r, column=2, columnspan=2, sticky="ew", padx=(px(12), px(12)), pady=px(6))
        self.state_label = tk.Label(body, text="", font=f.ui_px(12), bg=bg, fg=C["text-sub"], anchor="w",
                                    justify="left")
        self.state_label.pack(fill="x", pady=(px(8), 0))

        foot = tk.Frame(body, bg=bg)
        foot.pack(fill="x", pady=(px(10), 0))
        self.summary = tk.Label(foot, text="", font=f.ui_px(13, True), bg=bg, fg=C["text-sub"], anchor="w",
                                justify="left", wraplength=px(300))
        self.summary.pack(side="left", fill="x", expand=True)
        self.close_btn = FlatButton(foot, f, "閉じる", self.on_close, height=36, size=14, padx=18)
        self.close_btn.frame.pack(side="right")
        self.write_btn = FlatButton(foot, f, "書き込む", self.on_write, "primary", height=36, size=14, padx=18)
        self.write_btn.frame.pack(side="right", padx=(0, px(10)))
        self.read_btn = FlatButton(foot, f, "読み込む", self.on_read, height=36, size=14, padx=18)
        self.read_btn.frame.pack(side="right", padx=(0, px(10)))

        win.update_idletasks()
        x = root.winfo_rootx() + max((root.winfo_width() - win.winfo_reqwidth()) // 2, 0)
        y = root.winfo_rooty() + max((root.winfo_height() - win.winfo_reqheight()) // 2, 0)
        win.geometry(f"+{x}+{y}")
        win.grab_set()
        win.focus_set()
        self.on_read(fill_inputs=True)

    # ---- 表示 ----
    def _set_busy(self, busy: bool, text: str = "") -> None:
        self.busy = busy
        for b in (self.read_btn, self.write_btn, self.close_btn):
            b.set_enabled(not busy)
        volts_ok = self.config is not None and self.config.taper_voltage is not None
        for key, box in self.box_by_key.items():
            box.set_state("disabled" if busy or (key in VOLTAGE_KEYS and not volts_ok) else "normal")
        chem_ok = self.config is not None and self.config.chem is not None
        self.chem_segment.set_enabled(not busy and chem_ok)
        if text:
            self.summary.configure(text=text, fg=C["accent-blue"] if busy else C["text-sub"])

    def _show_config(self, cfg: ac.GaugeConfig, fill_inputs: bool) -> None:
        self.config = cfg
        taper = cfg.taper_current
        shown = {"dc": f"{cfg.design_capacity} mAh", "de": f"{cfg.design_energy} mWh",
                 "tv": f"{cfg.terminate_voltage / 1000:.3f} V",
                 "taper": (f"{taper:.0f} mA" if taper else "- mA") + f"（Rate {cfg.taper_rate}）"}
        for key, mv in (("tapv", cfg.taper_voltage), ("vchg", cfg.charge_term_voltage)):
            shown[key] = f"{mv / 1000:.3f} V" if mv is not None else "-（スケッチ 1.9 以降）"
        for key, label in self.current.items():
            unknown = key in VOLTAGE_KEYS and cfg.taper_voltage is None
            label.configure(text=shown[key], fg=C["text-disabled"] if unknown else C["text"])
        for key in VOLTAGE_KEYS:
            self.box_by_key[key].set_state("normal" if cfg.taper_voltage is not None else "disabled")
        self.chem_current.configure(text=chem_text(cfg.chem), fg=C["text"] if cfg.chem else C["text-disabled"])
        self.chem_segment.set_enabled(cfg.chem is not None)
        if fill_inputs and cfg.chem:
            self.chem_var.set(cfg.chem)
        if fill_inputs:
            self.vars["dc"].set(str(cfg.design_capacity))
            self.vars["de"].set(str(cfg.design_energy))
            self.vars["tv"].set(f"{cfg.terminate_voltage / 1000:.3f}")
            self.vars["taper"].set(f"{taper:.0f}" if taper else "")
            if cfg.taper_voltage is not None:
                self.vars["tapv"].set(f"{cfg.taper_voltage / 1000:.3f}")
                self.vars["vchg"].set(f"{cfg.charge_term_voltage / 1000:.3f}")
        lines = [f"ロック: {'ロック中（読み書きのときだけ解除して戻します）' if cfg.sealed else '解除されています'}"]
        if cfg.chem == "3230":
            lines.append("ケミストリは初期値（4.35 V 用）です。電池の最大充電電圧が 4.2 V 以下なら 4.2 V を選んでください")
        if cfg.itpor:
            lines.append("⚠ BQ27426 は電源の入り直しで初期値に戻っています（書き込むと ITPOR が消えます）")
        self.state_label.configure(text="\n".join(lines), fg=C["message-warn"] if cfg.itpor else C["text-sub"])

    # ---- 操作 ----
    def _run(self, func, on_ok) -> None:
        def worker():
            try:
                value = func()
            except ac.ArduinoError as e:
                self.ui_queue.put((self._on_error, (str(e),)))
            except Exception as e:  # noqa: BLE001
                log.exception("BQ27426 の設定で想定外のエラー")
                self.ui_queue.put((self._on_error, (f"想定外のエラー: {e}",)))
            else:
                self.ui_queue.put((on_ok, (value,)))

        threading.Thread(target=worker, name="gauge-config", daemon=True).start()

    def _alive(self) -> bool:
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def _on_error(self, text: str) -> None:
        if not self._alive():
            return
        self._set_busy(False)
        self.summary.configure(text=text, fg=C["danger"])

    def on_read(self, fill_inputs: bool = False) -> None:
        if self.busy:
            return
        self._set_busy(True, "BQ27426 から読んでいます…")

        def done(cfg: ac.GaugeConfig) -> None:
            if not self._alive():
                return
            self._set_busy(False)
            self._show_config(cfg, fill_inputs)
            self.summary.configure(text="読み込みました", fg=C["text-sub"])

        self._run(self.client.read_config, done)

    def on_write(self) -> None:
        if self.busy:
            return
        try:
            dc, de, tv, rate = parse_inputs({k: v.get() for k, v in self.vars.items()})
        except InputError as e:
            self.summary.configure(text=str(e), fg=C["danger"])
            return
        chem = self.chem_var.get() if self.config is not None and self.config.chem is not None else None
        if chem is not None and chem not in ac.CHEM_PROFILES:
            chem = None
        tapv = vchg = None
        if chem is not None and self.config.taper_voltage is not None:
            try:
                tapv, vchg = parse_voltages({k: v.get() for k, v in self.vars.items()})
            except InputError as e:
                self.summary.configure(text=str(e), fg=C["danger"])
                return
        chem_line = f" / ケミストリ {chem_text(chem)}" if chem else ""
        if tapv is not None:
            chem_line += f"\nテーパー電圧 {tapv / 1000:.3f} V / 充電終了電圧 {vchg / 1000:.3f} V"
        text = (f"BQ27426 の設定を書き換えます。\n\n設計容量 {dc} mAh / 設計エネルギー {de} mWh / "
                f"終止電圧 {tv / 1000:.3f} V / Taper Rate {rate}{chem_line}\n\n"
                "書き込むと BQ27426 は計算をやり直します。書き込みますか？")
        if not messagebox.askyesno(TITLE, text, parent=self.win):
            return
        self._set_busy(True, "BQ27426 に書き込んでいます…（数秒かかります）")

        def done(cfg: ac.GaugeConfig) -> None:
            if not self._alive():
                return
            self._set_busy(False)
            self._show_config(cfg, fill_inputs=False)
            ok = ((cfg.design_capacity, cfg.design_energy, cfg.terminate_voltage, cfg.taper_rate) == (dc, de, tv, rate)
                  and (chem is None or cfg.chem == chem)
                  and (tapv is None or (cfg.taper_voltage, cfg.charge_term_voltage) == (tapv, vchg)))
            msg = "書き込みました（読み戻して確かめました）" if ok else "書き込みましたが、読み戻した値が違います"
            self.summary.configure(text=msg, fg="#2e7d32" if ok else C["danger"])
            self.on_written(f"BQ27426 の設定を書きました（設計容量 {dc} mAh・設計エネルギー {de} mWh・"
                            f"終止電圧 {tv / 1000:.3f} V・Taper Rate {rate}{'・ケミストリ ' + chem if chem else ''}"
                            f"{f'・テーパー電圧 {tapv / 1000:.3f} V・充電終了電圧 {vchg / 1000:.3f} V' if tapv else ''}）"
                            if ok else msg)

        self._run(lambda: self.client.write_config(dc, de, tv, rate, chem, tapv, vchg), done)

    def on_close(self) -> None:
        if self.busy:  # 書き込みの途中で閉じない（設定モードのままにしないため、終わるのを待つ）
            return
        try:
            self.win.grab_release()
            self.win.destroy()
        finally:
            self.on_closed()

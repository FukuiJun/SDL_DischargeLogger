"""BQ27426 の設定の画面（SDL_CycleLogger の［BQ27426 設定］で開く）

BQ27426 の 設計容量・設計エネルギー・終止電圧・テーパー電流（Taper Rate）を読み、入力した値を書き込む。
学習値（Qmax・Update Status・Ra テーブル）を型番ごとに保存し、BQ27426 が初期値に戻ったら書き戻す（スケッチ 1.11 以降）。
書き込みは手動だけ（試験の開始時などに自動では書かない）。読み書きは Arduino（スケッチ 1.7 以降）経由で 1〜3 秒かかるので
作業用のスレッドで行い、結果は ui_queue で受け取る。
"""

from __future__ import annotations

import logging
import threading
import tkinter as tk
from tkinter import messagebox

import arduino_client as ac
import learned_store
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

    def __init__(self, root: tk.Tk, fonts: Fonts, ui_queue, client, on_written, on_closed, *,
                 store: learned_store.LearnedStore | None = None, model: str = "", number: str = ""):
        self.root, self.fonts, self.ui_queue, self.client = root, fonts, ui_queue, client
        self.on_written, self.on_closed = on_written, on_closed
        self.store, self.model, self.number = store, model, number
        self.config: ac.GaugeConfig | None = None
        self.learned: ac.LearnedData | None = None   # BQ27426 の今の学習値（読めなければ None）
        self.learn_supported = True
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

        # 学習値（型番ごとに保存・書き戻し）
        learn = tk.Frame(body, bg="#ffffff", highlightthickness=1, highlightbackground=C["panel-border"])
        learn.pack(fill="x", pady=(px(10), 0))
        tk.Label(learn, text=f"学習値（Qmax・Ra テーブル）　型番: {model or 'なし'}", font=f.ui_px(13, True),
                 bg="#ffffff", fg=C["text"], anchor="w").pack(fill="x", padx=px(12), pady=(px(8), 0))
        self.learn_label = tk.Label(learn, text="", font=f.ui_px(12), bg="#ffffff", fg=C["text-sub"], anchor="w",
                                    justify="left")
        self.learn_label.pack(fill="x", padx=px(12), pady=(px(4), 0))
        row = tk.Frame(learn, bg="#ffffff")
        row.pack(fill="x", padx=px(12), pady=(px(6), px(10)))
        self.save_btn = FlatButton(row, f, "学習値を保存", self.on_save_learned, height=30, size=12, padx=12)
        self.save_btn.frame.pack(side="left")
        self.restore_btn = FlatButton(row, f, "保存した値を書き戻す", self.on_restore, height=30, size=12, padx=12)
        self.restore_btn.frame.pack(side="left", padx=(px(8), 0))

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
        latest = self.store.latest(self.model) if self.store is not None else None
        self.save_btn.set_enabled(not busy and self.store is not None and self.learn_supported)
        self.restore_btn.set_enabled(not busy and latest is not None and self.learn_supported)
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
            if self.store is not None and self.store.latest(self.model) is not None:
                lines.append("　 下の［保存した値を書き戻す］で、保存してある設定と学習値をまとめて戻せます")
        self.state_label.configure(text="\n".join(lines), fg=C["message-warn"] if cfg.itpor else C["text-sub"])

    def _show_learned(self) -> None:
        if not self.learn_supported:
            now = "今の値: -（スケッチ 1.11 以降で読み書きできます）"
        elif self.learned is None:
            now = "今の値: -"
        else:
            lr = self.learned
            now = f"今の値: Qmax {lr.qmax}・Update Status 0x{lr.update_status:02X}"
        latest = self.store.latest(self.model) if self.store is not None else None
        if latest is None:
            saved = "保存した値: まだありません（試験中、充電・放電・休止の区切りで自動で保存します）"
        else:
            lr = latest.learned
            saved = (f"保存した値: {latest.saved_at}（番号 {latest.number or 'なし'}・{latest.source}）"
                     f" Qmax {lr.qmax}・Update Status 0x{lr.update_status:02X}")
        self.learn_label.configure(text=f"{now}\n{saved}")
        self.save_btn.set_enabled(not self.busy and self.store is not None and self.learn_supported)
        self.restore_btn.set_enabled(not self.busy and latest is not None and self.learn_supported)

    def _read_learned(self) -> ac.LearnedData | None:
        """作業用のスレッドから呼ぶ。スケッチが対応していなければ None（learn_supported を False に）"""
        try:
            return self.client.read_learned()
        except ac.ArduinoUnsupported:
            self.learn_supported = False
            return None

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

        def done(value) -> None:
            cfg, learned = value
            if not self._alive():
                return
            self.learned = learned
            self._set_busy(False)
            self._show_config(cfg, fill_inputs)
            self._show_learned()
            self.summary.configure(text="読み込みました", fg=C["text-sub"])

        self._run(lambda: (self.client.read_config(), self._read_learned()), done)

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

        def done(value) -> None:
            cfg, learned = value
            if not self._alive():
                return
            self.learned = learned
            self._set_busy(False)
            self._show_config(cfg, fill_inputs=False)
            self._show_learned()
            ok = ((cfg.design_capacity, cfg.design_energy, cfg.terminate_voltage, cfg.taper_rate) == (dc, de, tv, rate)
                  and (chem is None or cfg.chem == chem)
                  and (tapv is None or (cfg.taper_voltage, cfg.charge_term_voltage) == (tapv, vchg)))
            msg = "書き込みました（読み戻して確かめました）" if ok else "書き込みましたが、読み戻した値が違います"
            self.summary.configure(text=msg, fg="#2e7d32" if ok else C["danger"])
            self.on_written(f"BQ27426 の設定を書きました（設計容量 {dc} mAh・設計エネルギー {de} mWh・"
                            f"終止電圧 {tv / 1000:.3f} V・Taper Rate {rate}{'・ケミストリ ' + chem if chem else ''}"
                            f"{f'・テーパー電圧 {tapv / 1000:.3f} V・充電終了電圧 {vchg / 1000:.3f} V' if tapv else ''}）"
                            if ok else msg)

        self._run(lambda: (self.client.write_config(dc, de, tv, rate, chem, tapv, vchg), self._read_learned()), done)

    def on_save_learned(self) -> None:
        """［学習値を保存］：今の学習値と設定を型番ごとのファイルに保存する（初期値に戻っているときは保存しない）"""
        if self.busy or self.store is None:
            return
        self._set_busy(True, "学習値を読んでいます…")

        def work():
            cfg = self.client.read_config()
            if cfg.itpor:
                raise ac.ArduinoError("BQ27426 は初期値に戻っているため保存しません（保存してある値を初期値で上書きしないため）")
            learned = self.client.read_learned()
            try:
                entry = self.store.add(self.model, self.number, cfg, learned, learned_store.SOURCE_MANUAL)
            except OSError as e:
                raise ac.ArduinoError(f"学習値を保存できません: {e}") from e
            return cfg, learned, entry

        def done(value) -> None:
            cfg, learned, entry = value
            if not self._alive():
                return
            self.learned = learned
            self._set_busy(False)
            self._show_config(cfg, fill_inputs=False)
            self._show_learned()
            self.summary.configure(text="保存しました" if entry else "前回保存した値と同じなので、保存しませんでした",
                                   fg="#2e7d32" if entry else C["text-sub"])

        self._run(work, done)

    def on_restore(self) -> None:
        """［保存した値を書き戻す］：型番の最後に保存した設定と学習値を BQ27426 に書く"""
        if self.busy or self.store is None:
            return
        entry = self.store.latest(self.model)
        if entry is None:
            self.summary.configure(text="この型番の保存した学習値がありません", fg=C["danger"])
            return
        c, lr = entry.config, entry.learned
        cfg_line = ""
        if c.get("dc") is not None:
            cfg_line = (f"設定: 設計容量 {c['dc']} mAh / 設計エネルギー {c['de']} mWh / 終止電圧 {c['tv'] / 1000:.3f} V / "
                        f"Taper Rate {c['tr']}" + (f" / ケミストリ {chem_text(c['chem'])}" if c.get("chem") else "")
                        + (f"\nテーパー電圧 {c['tapv'] / 1000:.3f} V / 充電終了電圧 {c['vchg'] / 1000:.3f} V"
                           if c.get("tapv") is not None else "") + "\n")
        warn = ""
        if self.number and entry.number and self.number != entry.number:
            warn = f"\n⚠ 保存したときの番号（{entry.number}）と今の番号（{self.number}）が違います。同じ電池か確かめてください\n"
        text = (f"型番 {self.model or 'なし'} の保存した値を BQ27426 に書き戻します。\n\n"
                f"保存した日時: {entry.saved_at}（番号 {entry.number or 'なし'}・{entry.source}）\n{cfg_line}"
                f"学習値: Qmax {lr.qmax} / Update Status 0x{lr.update_status:02X} / Ra {'/'.join(map(str, lr.ra))}\n{warn}\n"
                "学習値は電池 1 本ごとのものです。同じ電池のときだけ書き戻してください。書き戻しますか？")
        if not messagebox.askyesno(TITLE, text, parent=self.win):
            return
        self._set_busy(True, "BQ27426 に書き戻しています…（数秒かかります）")

        def done(value) -> None:
            cfg, learned = value
            if not self._alive():
                return
            self.learned = learned
            self._set_busy(False)
            self._show_config(cfg, fill_inputs=True)
            self._show_learned()
            ok = learned == entry.learned
            msg = "書き戻しました（読み戻して確かめました）" if ok else "書き戻しましたが、読み戻した学習値が違います"
            self.summary.configure(text=msg, fg="#2e7d32" if ok else C["danger"])
            self.on_written(f"BQ27426 に保存した設定と学習値を書き戻しました（型番 {self.model or 'なし'}・{entry.saved_at} の値・"
                            f"Qmax {lr.qmax}）" if ok else msg)

        self._run(lambda: learned_store.restore(self.client, entry), done)

    def on_close(self) -> None:
        if self.busy:  # 書き込みの途中で閉じない（設定モードのままにしないため、終わるのを待つ）
            return
        try:
            self.win.grab_release()
            self.win.destroy()
        finally:
            self.on_closed()

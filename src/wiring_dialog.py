"""配線チェックの画面（SDL_CycleLogger の［配線チェック］で開く）

項目を上から順に並べ、それぞれの状態（待機・確認中・OK・注意・NG・省略）・測った値・
NG や注意のときに見るべきところを出す。チェックは作業用のスレッドで動かし、結果は app.ui_queue で受け取る。
"""

from __future__ import annotations

import threading
import tkinter as tk

import wiring_check as wc
from gui import FlatButton
from theme import C, Fonts, px

TITLE = "配線チェック"
BADGE = {  # 状態 → (地の色, 文字の色)
    wc.PENDING: ("#c9cdd1", "#3b4146"),
    wc.RUNNING: (C["accent-blue"], "#ffffff"),
    wc.OK: ("#2e7d32", "#ffffff"),
    wc.WARN: (C["warn"], "#ffffff"),
    wc.NG: (C["danger"], "#ffffff"),
    wc.SKIP: ("#e9ebed", "#6a7076"),
}
HINT_COLOR = {wc.NG: C["danger"], wc.WARN: C["message-warn"]}


class WiringDialog:
    """on_start(on_update) → WiringCheck を作って返す（作れないときは None）。
    on_finish(result) はチェックが終わったら、on_closed() は画面を閉じたら呼ぶ"""

    def __init__(self, root: tk.Tk, fonts: Fonts, ui_queue, on_start, on_finish, on_closed, *,
                 test_current: float):
        self.root, self.fonts, self.ui_queue = root, fonts, ui_queue
        self.on_start, self.on_finish, self.on_closed = on_start, on_finish, on_closed
        self.check: wc.WiringCheck | None = None
        self.result: wc.CheckResult | None = None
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
        tk.Label(body, text=("電池・BQ27426・給電（BQ51013B）・SDL・Arduino の配線を上から順に確かめます。\n"
                             f"充電と放電（{test_current:.3f} A）を数秒ずつ行います（合わせて 30 秒ほど）。"),
                 font=f.ui_px(13), bg=bg, fg=C["text-sub"], justify="left").pack(anchor="w", pady=(px(6), px(12)))

        table = tk.Frame(body, bg="#ffffff", highlightthickness=1, highlightbackground=C["panel-border"])
        table.pack(fill="x")
        table.columnconfigure(2, weight=1)
        self.rows: dict[str, tuple[tk.Label, tk.Label, tk.Label]] = {}
        for k, (key, name) in enumerate(wc.ITEMS):
            if k:
                tk.Frame(table, height=1, bg="#e3e6e9").grid(row=2 * k - 1, column=0, columnspan=4, sticky="ew")
            r = 2 * k
            tk.Label(table, text=str(k + 1), font=f.num_px(13), bg="#ffffff", fg=C["text-disabled"], width=2).grid(
                row=r, column=0, sticky="nw", padx=(px(10), 0), pady=px(9))
            badge = tk.Label(table, text=wc.PENDING, font=f.ui_px(12, True), width=6, pady=px(2))
            badge.grid(row=r, column=1, sticky="nw", padx=(px(8), px(12)), pady=px(8))
            cell = tk.Frame(table, bg="#ffffff")
            cell.grid(row=r, column=2, sticky="ew", pady=px(8), padx=(0, px(12)))
            head = tk.Frame(cell, bg="#ffffff")
            head.pack(fill="x")
            tk.Label(head, text=name, font=f.ui_px(14, True), bg="#ffffff", fg=C["text"]).pack(side="left")
            detail = tk.Label(head, text="", font=f.num_px(13), bg="#ffffff", fg=C["text-sub"], anchor="e")
            detail.pack(side="right", padx=(px(16), 0))
            hint = tk.Label(cell, text="", font=f.ui_px(12), bg="#ffffff", fg=C["danger"], justify="left",
                            anchor="w", wraplength=px(560))
            self.rows[key] = (badge, detail, hint)
            self._show(wc.CheckItem(key, name))

        # 1 項目ずつ進める（充電・放電のどの操作のあとに BQ27426 が読めなくなるかを切り分ける）
        self.step_var = tk.BooleanVar(value=False)
        self.step_chk = tk.Checkbutton(body, text="1 項目ずつ進める（各項目の前で止まり、BQ27426 を読めるかを表示します）",
                                       variable=self.step_var, font=f.ui_px(13), bg=bg, fg=C["text-sub"],
                                       activebackground=bg, highlightthickness=0, anchor="w")
        self.step_chk.pack(anchor="w", pady=(px(10), 0))

        foot = tk.Frame(body, bg=bg)
        foot.pack(fill="x", pady=(px(10), 0))
        self.summary = tk.Label(foot, text="［チェック開始］を押すと始まります", font=f.ui_px(13, True), bg=bg,
                                fg=C["text-sub"], anchor="w")
        self.summary.pack(side="left", fill="x", expand=True)
        self.close_btn = FlatButton(foot, f, "閉じる", self.on_close, height=36, size=14, padx=18)
        self.close_btn.frame.pack(side="right")
        self.start_btn = FlatButton(foot, f, "チェック開始", self.on_start_stop, "primary", height=36, size=14,
                                    padx=18)
        self.start_btn.frame.pack(side="right", padx=(0, px(10)))
        self.next_btn = FlatButton(foot, f, "次へ", self.on_next, "primary", height=36, size=14, padx=18)
        self.next_btn.frame.pack(side="right", padx=(0, px(10)))
        self.next_btn.set_enabled(False)
        self.summary.configure(wraplength=px(330), justify="left")

        win.update_idletasks()
        x = root.winfo_rootx() + max((root.winfo_width() - win.winfo_reqwidth()) // 2, 0)
        y = root.winfo_rooty() + max((root.winfo_height() - win.winfo_reqheight()) // 2, 0)
        win.geometry(f"+{x}+{y}")
        win.grab_set()
        win.focus_set()

    @property
    def running(self) -> bool:
        return self.check is not None

    def _show(self, item: wc.CheckItem) -> None:
        badge, detail, hint = self.rows[item.key]
        bg, fg = BADGE[item.status]
        badge.configure(text=item.status, bg=bg, fg=fg)
        detail.configure(text=item.detail, fg=C["text-disabled"] if item.status == wc.SKIP else C["text-sub"])
        if item.hint:
            hint.configure(text=item.hint, fg=HINT_COLOR.get(item.status, C["text-sub"]))
            hint.pack(fill="x", pady=(px(3), 0))
        else:
            hint.pack_forget()

    # ---- 操作 ----
    def on_start_stop(self) -> None:
        if self.check is not None:
            self.check.request_stop()
            self.start_btn.set_enabled(False)
            self.summary.configure(text="止めています…（負荷 OFF・給電 OFF にします）", fg=C["text-sub"])
            return
        check = self.on_start(lambda item: self.ui_queue.put((self._on_update, (wc.CheckItem(**vars(item)),))),
                              self.step_var.get(),
                              lambda key, gauge, holding: self.ui_queue.put((self._on_pause, (key, gauge, holding))))
        if check is None:
            return
        self.check = check
        self.result = None
        for key, name in wc.ITEMS:
            self._show(wc.CheckItem(key, name))
        self.start_btn.button.configure(text="止める")
        self.close_btn.set_enabled(False)
        self.step_chk.configure(state="disabled")
        self.summary.configure(text="確認しています…", fg=C["accent-blue"])
        threading.Thread(target=self._worker, args=(check,), name="wiring-check", daemon=True).start()

    def _on_pause(self, key: str, gauge: str, holding: str) -> None:
        """1 項目ずつのとき：次の項目の前で止まった"""
        if self.check is None or not self.win.winfo_exists():
            return
        name = dict(wc.ITEMS)[key]
        lines = [f"次: {name}", gauge] + ([holding] if holding else [])
        ok = gauge.startswith("BQ27426: 読めます")
        self.summary.configure(text="\n".join(lines), fg=C["text-sub"] if ok else C["danger"])
        self.next_btn.set_enabled(True)

    def on_next(self) -> None:
        if self.check is None:
            return
        self.next_btn.set_enabled(False)
        self.summary.configure(text="確認しています…", fg=C["accent-blue"])
        self.check.proceed()

    def _worker(self, check: wc.WiringCheck) -> None:
        result = check.run()
        self.ui_queue.put((self._on_done, (result,)))

    def _on_update(self, item: wc.CheckItem) -> None:
        if self.win.winfo_exists():
            self._show(item)

    def _on_done(self, result: wc.CheckResult) -> None:
        self.check = None
        self.result = result
        if self.win.winfo_exists():
            ng = any(i.status == wc.NG for i in result.items)
            color = C["danger"] if ng else C["text-sub"] if result.stopped else "#2e7d32"
            text = result.summary().replace("配線チェック: ", "")
            if result.after:
                text += "\n終わったあと " + result.after
                if not result.after.startswith("BQ27426: 読めます"):
                    color = C["danger"]
            self.summary.configure(text=text, fg=color)
            self.next_btn.set_enabled(False)
            self.step_chk.configure(state="normal")
            self.start_btn.button.configure(text="もう一度")
            self.start_btn.set_enabled(True)
            self.close_btn.set_enabled(True)
        self.on_finish(result)

    def on_close(self) -> None:
        if self.check is not None:  # チェック中は止めてから閉じる
            self.on_start_stop()
            return
        self.win.grab_release()
        self.win.destroy()
        self.on_closed()

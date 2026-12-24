"""SDL_CycleLogger：充電（Arduino で BQ51013B の給電 ON）と放電（SDL の CC 放電）を交互にくり返す 1 回分の試験

流れ（1 サイクル = 充電 → 放電。start_with が放電なら 放電 → 充電）:
    充電: 負荷 OFF のまま給電 ON。BQ27426 の平均電流が charge_done_ma 以下の状態が charge_done_s 秒続く、
          または充電開始から charge_max_h 時間たったら給電 OFF
    放電: SDL の CC で放電し、終止電圧以下が連続 3 回で負荷 OFF
    休止: 充電と放電を切り替えるあいだ rest_s 秒、給電も負荷も止めて待つ（0 なら休止しない）
    cycles 回くり返したら終わる。充電から始めるときは、final_charge なら最後にもう一度充電して終わる
GUI（cycle_gui.py）から使う。測定は別スレッドで行い、進行は events（queue.Queue）で知らせる:
    ("sample", CycleSample) / ("phase", 区間) / ("status", str) / ("finished", CycleResult)
"""

from __future__ import annotations

import logging
import math
import os
import queue
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import cycle_plotting
import recorder
from anomaly import AnomalyDetector, AnomalyLimits
import learned_store
from arduino_client import ArduinoClient, ArduinoError, ArduinoUnsupported, GaugeError, GaugeReading
from recorder import CSV_ENCODING, CSV_NEWLINE, Integrator, PartialWriter, _csv_line
from sdl_client import SDLClient, SDLConnectionError, SDLError, SDLResponseError

log = logging.getLogger("sdl.cycle")

PHASE_CHARGE = "充電"
PHASE_DISCHARGE = "放電"
PHASE_REST = "休止"            # 充電と放電を切り替えるあいだ（給電も負荷も止める）
CHARGE_DONE_S = 10.0            # 充電完了：BQ27426 の電流が完了電流以下の状態がこの秒数続いたら（固定。Flags を読めないとき）
# BQ27426 の Flags を読めるとき（スケッチ 1.5 以降）は、満充電の判断（FC）で充電を終える。電流が完了電流以下になっても
# FC が立たないとき（充電器が先に止めたときなど）は、この秒数続いたら終える（BQ27426 の判定に数十秒〜1 分ほどかかるため長め）
CHARGE_FC_WAIT_S = 600.0
START_CHARGE = PHASE_CHARGE     # 充電から始める
START_DISCHARGE = PHASE_DISCHARGE
NAME_SUFFIX = "サイクル"        # 出力フォルダ・ファイル名の一番後ろ

CHARGE_END_FULL = "満充電"      # BQ27426 が満充電と判断した（Flags の FC）
CHARGE_END_CURRENT = "電流"     # 充電電流がしきい値以下で続いた
CHARGE_END_TIME = "時間"        # 充電の上限時間になった

END_REASON_DONE = "完了"
END_REASON_MANUAL = recorder.END_REASON_MANUAL
END_REASON_COMM_LOST = recorder.END_REASON_COMM_LOST
END_REASON_WRITE_ERROR = recorder.END_REASON_WRITE_ERROR
END_REASON_ERROR = recorder.END_REASON_ERROR
END_REASON_ANOMALY = "異常停止"   # 異常検知（anomaly.py）で止めた
CHARGE_MISMATCH_LIMIT = 2         # Arduino の給電の状態が指示と違うことがこの回数続いたら異常

CUTOFF_CONSECUTIVE = 3
MAX_INVALID = 10            # 数値でない応答・BQ27426 を読めないことがこの回数続いたら止める
RECONNECT_ATTEMPTS = 10
RECONNECT_INTERVAL = 1.0

COLUMNS = ["日時", "経過時間[s]", "サイクル", "区間", "電圧[V]", "電流[A]", "電力[W]", "放電容量[mAh]", "電力量[Wh]",
           "ゲージ電圧[V]", "ゲージ電流[mA]", "SOC[%]", "SOH[%]", "残容量[mAh]", "満充電容量[mAh]", "温度[℃]",
           "Flags", "満充電判定", "SOH生値"]
CYCLE_COLUMNS = ["サイクル", "充電時間[s]", "充電完了", "充電量[mAh]", "放電時間[s]", "放電容量[mAh]", "電力量[Wh]",
                 "放電後SOC[%]", "SOH[%]", "満充電容量[mAh]"]
CAPACITY_TITLE_MAX = 5  # 画像タイトルに並べる放電容量の数（超えたら最初と最後だけ）


class CycleStartError(Exception):
    """試験を開始できない（メッセージは画面にそのまま出せる文言）"""


@dataclass(frozen=True)
class CycleConditions:
    model: str
    current: float              # 放電電流 [A]
    cutoff: float               # 終止電圧 [V]
    interval: float             # 取得周期 [s]
    charge_done_ma: float = 10.0   # 充電完了：BQ27426 の電流がこの値以下で
    charge_done_s: float = CHARGE_DONE_S  # この秒数続いたら（画面からは変えない。テストで短くする）
    charge_fc_wait_s: float = CHARGE_FC_WAIT_S  # Flags を読めるとき、FC が立たなくても終えるまで（テストで短くする）
    charge_max_h: float = 2.0      # 充電の上限時間 [h]
    cycles: int = 1                # 充電 → 放電 をくり返す回数
    final_charge: bool = True      # 最後にもう一度充電して終える
    von: float | None = None       # 開始時に SDL に設定する Von [V]
    number: str = ""
    max_voltage: float = 4.30      # 異常検知：電圧の上限 [V]
    max_temp: float = 50.0         # 異常検知：BQ27426 の温度の上限 [℃]
    rest_s: float = 20.0           # 充電と放電を切り替えるあいだの休止 [s]（0 なら休止しない）
    start_with: str = START_CHARGE  # 充電から始めるか（START_CHARGE）、放電から始めるか（START_DISCHARGE）

    @property
    def order(self) -> tuple[str, str]:
        """1 サイクルの中の順番"""
        if self.start_with == START_DISCHARGE:
            return (PHASE_DISCHARGE, PHASE_CHARGE)
        return (PHASE_CHARGE, PHASE_DISCHARGE)

    @property
    def ends_with_final_charge(self) -> bool:
        """サイクル数を終えたあと、最後にもう一度充電する（充電から始めるときだけ）"""
        return self.final_charge and self.start_with == START_CHARGE


@dataclass
class CycleRecord:
    """サイクルごとの結果（CSV の「サイクル結果」）"""
    cycle: int
    charge_s: float | None = None
    charge_end: str = ""
    charge_mah: float = 0.0
    discharge_s: float | None = None
    discharge_mah: float | None = None
    discharge_wh: float | None = None
    end_soc: int | None = None
    soh: int | None = None
    full: int | None = None

    def row(self) -> list[str]:
        def num(v, fmt):
            return format(v, fmt) if v is not None else ""
        return [str(self.cycle), num(self.charge_s, ".0f"), self.charge_end,
                f"{self.charge_mah:.1f}" if self.charge_s is not None else "", num(self.discharge_s, ".0f"),
                num(self.discharge_mah, ".1f"), num(self.discharge_wh, ".3f"), num(self.end_soc, "d"),
                num(self.soh, "d"), num(self.full, "d")]


@dataclass(frozen=True)
class CycleSample:
    timestamp: datetime
    elapsed: float
    cycle: int
    phase: str
    voltage: float | None
    current: float | None
    power: float | None
    mah: float
    wh: float
    gauge: GaugeReading | None
    texts: tuple[str, str, str] = ("", "", "")  # SDL の応答そのまま（電圧・電流・電力）

    def row(self) -> list[str]:
        g = self.gauge
        vt, it, pt = self.texts
        return [recorder.format_datetime_ms(self.timestamp), f"{self.elapsed:.3f}", str(self.cycle), self.phase,
                vt or ("" if self.voltage is None else f"{self.voltage:.5f}"),
                it or ("" if self.current is None else f"{self.current:.4f}"),
                pt or ("" if self.power is None else f"{self.power:.4f}"),
                f"{self.mah:.3f}", f"{self.wh:.4f}",
                *(("",) * 10 if g is None else
                  (f"{g.voltage:.3f}", f"{g.current_ma:.0f}", str(g.soc), "" if g.soh is None else str(g.soh),
                   str(g.remaining), str(g.full),
                   f"{g.temperature:.1f}",
                   "" if g.flags is None else f"0x{g.flags:04X}",
                   "" if g.flags is None else ("1" if g.full_charge else "0"),
                   "" if g.soh_raw is None else f"0x{g.soh_raw:04X}"))]


@dataclass
class CycleResult:
    end_reason: str
    csv_path: Path | None = None
    png_path: Path | None = None
    partial_path: Path | None = None
    error: str | None = None
    save_ok: bool = True
    load_off_ok: bool = True
    charge_off_ok: bool = True
    stopped_by_user: bool = False
    anomaly: str | None = None         # 異常検知で止めたときの内容
    records: list[CycleRecord] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)


def run_name(start: datetime, cond: CycleConditions) -> str:
    """出力フォルダの名前（ファイル名は番号があれば末尾に _no<番号>）"""
    name = recorder.name_from(start.strftime("%Y%m%d_%H%M"), recorder.MODE_CC, cond.current, cond.cutoff, None)
    return f"{name}_{NAME_SUFFIX}"


class CycleSession:
    def __init__(self, sdl: SDLClient, arduino: ArduinoClient, folder: Path, conditions: CycleConditions, *,
                 note: str = "", reconnect_attempts: int = RECONNECT_ATTEMPTS,
                 reconnect_interval: float = RECONNECT_INTERVAL, anomaly_limits: AnomalyLimits | None = None,
                 learned: learned_store.LearnedStore | None = None):
        """learned: BQ27426 の学習値の保存先（充電・放電・休止の区切りと試験の終わりに読んで保存する。None なら保存しない）"""
        self.sdl = sdl
        self.learned = learned
        self._learn_off = False      # スケッチが学習値に対応していない（1.10 以前）。試験中はもう読まない
        self._itpor_warned = False   # BQ27426 が初期値に戻っていることを知らせた
        self.learned_saved = 0       # この試験で学習値を保存した回数
        self.arduino = arduino
        self.folder = Path(folder)
        self.cond = conditions
        self.note = note
        self.reconnect_attempts = reconnect_attempts
        self.reconnect_interval = reconnect_interval
        self.events: queue.Queue = queue.Queue()
        self.base_name: str | None = None
        self.run_dir: Path | None = None
        self.paths: dict[str, Path] = {}
        self.start_time: datetime | None = None
        self.start_monotonic: float | None = None
        self.phase: str | None = None
        self.cycle = 1
        self.phase_start: float | None = None      # いまの区間を始めた time.monotonic
        self.done_since: float | None = None       # 充電電流がしきい値以下になった time.monotonic
        self.records: list[CycleRecord] = []
        self.latest: CycleSample | None = None
        self.result: CycleResult | None = None
        self._marks: list[float] = []
        self._amounts: list[tuple[float, float, str, float]] = []  # 条件で終えた充電・放電の (開始, 終了 [s], 区間, mAh)
        self._integrator = Integrator()            # 放電（SDL の電流・電力）
        self._charge_integrator = Integrator()     # 充電（BQ27426 の電流）
        self._writer: PartialWriter | None = None
        self._measured: str | None = None
        self._von_prev: tuple[float, bool] | None = None
        self._invalid = 0
        self._gauge_invalid = 0
        self._gauge_resets: int | None = None  # BQ27426 のリセットの回数（スケッチ 1.5 以降が数える）
        self._below = 0
        self._next_phase: str | None = None   # 休止のあとに始める区間
        # anomaly_limits はテストで待ち時間などを短くするとき。ふだんは電圧・温度の上限だけ試験条件から
        limits = anomaly_limits or AnomalyLimits(max_voltage=conditions.max_voltage, max_temp=conditions.max_temp)
        self._detector = AnomalyDetector(limits, conditions.current)
        self._charge_on: bool | None = None   # 直前に Arduino から読んだ給電の状態
        self._charge_mismatch = 0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._finished = threading.Event()
        self._end_time: datetime | None = None
        self._data_lock = threading.Lock()
        self._t: list[float] = []
        self._v: list[float] = []
        self._gv: list[float] = []
        self._gi: list[float] = []
        self._rm: list[float] = []    # BQ27426 の残容量 [mAh]（容量・SOC のサブウィンドウ）
        self._soc: list[float] = []   # BQ27426 の SOC [%]
        self._soh: list[float] = []   # BQ27426 の SOH [%]（まだ出ていない点は nan）

    # ---- 状態 ----
    @property
    def running(self) -> bool:
        return self._thread is not None and not self._finished.is_set()

    @property
    def finished(self) -> bool:
        return self._finished.is_set()

    @property
    def final_charging(self) -> bool:
        """最後の充電（サイクル数を終えたあと）"""
        return self.cycle > self.cond.cycles

    def capacity_data(self) -> tuple[list[float], list[float], list[float], list[float]]:
        """(経過時間, BQ27426 の残容量 [mAh], SOC [%], SOH [%])。読めなかった点は nan"""
        with self._data_lock:
            return list(self._t), list(self._rm), list(self._soc), list(self._soh)

    def graph_data(self) -> tuple[list[float], list[float], list[float], list[float]]:
        """(経過時間, SDL の電圧, BQ27426 の電圧, BQ27426 の電流 [mA])。測れなかった点は nan"""
        with self._data_lock:
            return list(self._t), list(self._v), list(self._gv), list(self._gi)

    def amounts(self) -> list[tuple[float, float, str, float]]:
        """条件に達して終えた充電・放電ごとの (開始 [s], 終了 [s], 区間, 充電量・放電量 [mAh])（画像に書く）"""
        return list(self._amounts)

    def _add_amount(self, phase: str, mah: float) -> None:
        if self.start_monotonic is None or self.phase_start is None:
            return
        now = time.monotonic()
        self._amounts.append((self.phase_start - self.start_monotonic, now - self.start_monotonic, phase, mah))

    def markers(self) -> list[float]:
        """充電・放電を切り替えた経過時間 [s]（グラフの縦線）"""
        return list(self._marks)

    def phase_elapsed(self) -> float | None:
        if self.phase_start is None or self.finished:
            return None
        return time.monotonic() - self.phase_start

    def title_lines(self, base: str | None = None) -> list[str]:
        c = self.cond
        lines = [base or self.base_name or "（未開始）"]
        # 画像の上が見切れないよう、2 行目は型番・放電条件・充電の終了電流・サイクル数だけにする（ほかは CSV に残る）
        second = [c.model] if c.model else []
        second += [f"放電 {c.current:.3f} A → {c.cutoff:.3f} V", f"終了電流 {c.charge_done_ma:g} mA",
                   f"{c.cycles} サイクル"]
        lines.append(" / ".join(second))
        done = [r.discharge_mah for r in self.records if r.discharge_mah is not None]
        third = []
        if done:
            if len(done) <= CAPACITY_TITLE_MAX:
                third.append("放電容量: " + " / ".join(f"{m:.1f}" for m in done) + " mAh")
            else:
                third.append(f"放電容量（{len(done)} 回）: 最初 {done[0]:.1f} / 最後 {done[-1]:.1f} mAh")
        if self.result is not None:
            third.append(f"終了理由: {self.result.end_reason}")
        if third:
            lines.append(" / ".join(third))
        if self.result is not None and self.result.anomaly:
            lines.append(f"異常: {self.result.anomaly.split('。')[0]}")
        return lines

    # ---- 開始 ----
    def start(self) -> None:
        c = self.cond
        try:
            recorder.check_writable(self.folder)
        except OSError as e:
            raise CycleStartError(str(e)) from e
        try:
            self.sdl.set_load(False)
            if self.sdl.load_state():
                raise CycleStartError("SDL の負荷が OFF になりません。SDL の状態を確認してください")
            self.sdl.setup_cc(c.current)
        except SDLError as e:
            raise CycleStartError(f"SDL を設定できません: {e}") from e
        if c.von is not None:
            try:
                self._von_prev = self.sdl.von_settings()
                self.sdl.set_von(c.von, latch=False)
            except SDLError as e:
                self._restore_von()
                raise CycleStartError(f"SDL に Von（{c.von:.3f} V）を設定できませんでした: {e}") from e
        start_time = datetime.now()
        try:
            self.run_dir = recorder.create_run_dir(self.folder, run_name(start_time, c), c.model)
        except OSError as e:
            self._restore_von()
            raise CycleStartError(f"保存先にフォルダを作れません: {self.folder}（{e}）") from e
        self.base_name = recorder.unique_base_name(self.run_dir, recorder.file_base_name(self.run_dir.name, c.number))
        self.paths = recorder.output_paths(self.run_dir, self.base_name)
        try:
            self._writer = PartialWriter(self.paths["partial"], COLUMNS)
        except OSError as e:
            recorder.remove_dir_if_empty(self.run_dir, self.folder)
            self._restore_von()
            raise CycleStartError(f"一時ファイルを作れません: {self.paths['partial']}（{e}）") from e
        self.start_time = start_time
        self.start_monotonic = time.monotonic()
        first = c.order[0]
        try:
            self._start_phase(first)
        except (SDLError, ArduinoError) as e:
            self.arduino.charge_off_safely()
            self.sdl.load_off_safely()
            self._writer.close()
            _unlink(self.paths["partial"])
            recorder.remove_dir_if_empty(self.run_dir, self.folder)
            self._restore_von()
            raise CycleStartError(f"{first}を開始できません: {e}") from e
        log.info("サイクル試験開始 %s 放電 %.3fA 終止 %.3fV 充電完了 %gmA/%gs 上限 %gh %d サイクル %sから 休止 %gs "
                 "最後に充電 %s", self.base_name, c.current, c.cutoff, c.charge_done_ma, c.charge_done_s,
                 c.charge_max_h, c.cycles, c.start_with, c.rest_s, c.ends_with_final_charge)
        self._thread = threading.Thread(target=self._run, name="cycle", daemon=True)
        self._thread.start()

    def request_stop(self) -> None:
        """［ON/OFF］で止める（負荷 OFF・給電 OFF にして、ここまでを保存する）"""
        self._stop_event.set()

    def wait(self, timeout: float | None = None) -> CycleResult | None:
        self._finished.wait(timeout)
        return self.result

    # ---- 区間の切り替え ----
    def _set_phase(self, phase: str) -> None:
        self.phase = phase
        self.phase_start = time.monotonic()
        self.done_since = None
        self._below = 0
        if self.start_monotonic is not None and self.latest is not None:
            self._marks.append(self.phase_start - self.start_monotonic)
        self.events.put(("phase", phase))

    def _record_for(self, cycle: int) -> CycleRecord:
        for r in self.records:
            if r.cycle == cycle:
                return r
        r = CycleRecord(cycle)
        self.records.append(r)
        return r

    def _start_phase(self, phase: str) -> None:
        """充電（給電 ON）か放電（負荷 ON）を始める。失敗したら SDLError・ArduinoError"""
        where = "最後" if self.final_charging else self.cycle
        if phase == PHASE_CHARGE:
            self.arduino.set_charge(True)
            self._charge_integrator = Integrator()
        else:
            self._integrator = Integrator()
            self.sdl.set_load(True)
            if not self.sdl.load_state():
                raise SDLError("負荷が ON になりません。SDL の状態を確認してください")
        self._set_phase(phase)  # 画面のお知らせは phase で出す
        log.info("%s サイクル目の%sを開始", where, phase)
        self._sample()

    def _after(self, ended: str) -> bool:
        """充電・放電を終えたあと：休止をはさんで次の区間へ。試験が終わったら False"""
        c = self.cond
        self._save_learned()
        if ended == c.order[1]:
            self.cycle += 1
        nxt = PHASE_DISCHARGE if ended == PHASE_CHARGE else PHASE_CHARGE
        if self.cycle > c.cycles and not (nxt == PHASE_CHARGE and c.ends_with_final_charge and ended != PHASE_CHARGE):
            self._finish(END_REASON_DONE)
            return False
        if c.rest_s > 0:
            self._next_phase = nxt
            self._set_phase(PHASE_REST)
            log.info("休止 %gs（次は%s）", c.rest_s, nxt)
            return self._sample() != "done"
        return self._begin(nxt)

    def _begin(self, phase: str) -> bool:
        try:
            self._start_phase(phase)
        except (SDLError, ArduinoError) as e:
            self._finish(END_REASON_ERROR, error=f"{phase}を開始できません: {e}")
            return False
        return not self.finished

    def _end_charge(self, reason: str) -> bool:
        """充電を終える（給電 OFF）。続けるなら放電へ。終了したら False"""
        if not self.arduino.charge_off_safely():
            self._finish(END_REASON_ERROR, error="給電を止められなかったため停止しました。Arduino と回路を確認してください")
            return False
        r = self._record_for(self.cycle)
        r.charge_s = time.monotonic() - self.phase_start
        r.charge_end = reason
        r.charge_mah = self._charge_integrator.mah
        log.info("充電完了（%s）%.0fs %.1fmAh", reason, r.charge_s, r.charge_mah)
        self._add_amount(PHASE_CHARGE, r.charge_mah)
        return self._after(PHASE_CHARGE)

    def _end_discharge(self) -> bool:
        if not self.sdl.load_off_safely():
            self._finish(END_REASON_ERROR, error="負荷を OFF にできなかったため停止しました")
            return False
        r = self._record_for(self.cycle)
        r.discharge_s = time.monotonic() - self.phase_start
        r.discharge_mah, r.discharge_wh = self._integrator.mah, self._integrator.wh
        g = self.latest.gauge if self.latest else None
        r.end_soc, r.soh, r.full = (g.soc, g.soh, g.full) if g else (None, None, None)
        log.info("%d サイクル目の放電完了 %.1fmAh", self.cycle, r.discharge_mah)
        self._add_amount(PHASE_DISCHARGE, r.discharge_mah)
        return self._after(PHASE_DISCHARGE)

    # ---- 測定スレッド ----
    def _run(self) -> None:
        try:
            self._loop()
        except Exception as e:  # noqa: BLE001
            log.exception("サイクル試験のスレッドで想定外のエラー")
            if not self._finished.is_set():
                self._finish(END_REASON_ERROR, error=f"想定外のエラーで停止しました: {e}")

    def _loop(self) -> None:
        c = self.cond
        next_t = time.monotonic() + c.interval
        while not self.finished:
            if self._stop_event.wait(max(next_t - time.monotonic(), 0)):
                self._finish(END_REASON_MANUAL, by_user=True)
                return
            next_t += c.interval
            if next_t <= time.monotonic():
                next_t = time.monotonic() + c.interval
            outcome = self._sample()
            if outcome == "done":
                return
            if outcome == "skip":  # 今回は測れなかった（前回の値で判定しない）
                continue
            s = self.latest
            anomaly = self._check_anomaly(s)
            if anomaly:
                log.error("異常を検知して停止します: %s", anomaly)
                self._finish(END_REASON_ANOMALY, error=anomaly)
                return
            if self.phase == PHASE_REST:
                if time.monotonic() - self.phase_start >= c.rest_s - 1e-6:
                    self._save_learned()  # 休止のあとは学習が進んでいることがある（電圧が落ち着いたところで Qmax を更新）
                    if not self._begin(self._next_phase):
                        return
            elif self.phase == PHASE_CHARGE:
                reason = self._charge_done(s)
                if reason and not self._end_charge(reason):
                    return
            elif self.phase == PHASE_DISCHARGE and s.voltage is not None:
                self._below = self._below + 1 if s.voltage <= c.cutoff else 0
                if self._below >= CUTOFF_CONSECUTIVE and not self._end_discharge():
                    return

    def _save_learned(self) -> None:
        """BQ27426 の学習値と設定を読んで保存する（型番ごと。前回と同じなら保存しない）。
        BQ27426 が初期値に戻っている（ITPOR）ときは、保存してある値を初期値で上書きしないよう保存しない"""
        if self.learned is None or self._learn_off:
            return
        try:
            cfg = self.arduino.read_config()
            if cfg.itpor:
                log.warning("BQ27426 が初期値に戻っているため、学習値を保存しません")
                self._warn_itpor()
                return
            data = self.arduino.read_learned()
            entry = self.learned.add(self.cond.model, self.cond.number, cfg, data, learned_store.SOURCE_CYCLE)
        except ArduinoUnsupported as e:
            self._learn_off = True
            log.info("学習値を保存しません: %s", e)
            return
        except ArduinoError as e:
            log.warning("BQ27426 の学習値を読めません（保存は次の区切りで）: %s", e)
            return
        except OSError as e:
            log.warning("BQ27426 の学習値を保存できません: %s", e)
            self._status(f"BQ27426 の学習値を保存できません: {e}")
            return
        if entry is not None:
            self.learned_saved += 1
            self.events.put(("learned", entry))

    def _warn_itpor(self) -> None:
        if self._itpor_warned:
            return
        self._itpor_warned = True
        log.warning("BQ27426 の設定・学習値が初期値に戻っています（ITPOR）")
        self._status("BQ27426 の設定・学習値が初期値に戻っています。試験のあと［BQ27426 設定］で書き戻してください")

    def _note_gauge_resets(self, gauge: GaugeReading) -> None:
        """BQ27426 がリセットされた（電源の入り直し）ことを Arduino が数えていたら、ログとメッセージに残す"""
        if gauge.resets is None:
            return
        before, self._gauge_resets = self._gauge_resets, gauge.resets
        if before is not None and gauge.resets > before:
            log.warning("BQ27426 がリセットされました（Arduino が起動してから %d 回）。BQ27426 の電源（BAT）が瞬間的に"
                        "下がっている可能性があります", gauge.resets)
            self._status(f"BQ27426 がリセットされました（{gauge.resets} 回目）。BQ27426 の電源・配線を確認してください")

    def _check_anomaly(self, s: CycleSample) -> str | None:
        """異常の内容（なければ None）。Arduino の給電の状態が指示と違えば、まず指示し直す"""
        expected = self.phase == PHASE_CHARGE
        if self._charge_on is not None and self._charge_on != expected:
            self._charge_mismatch += 1
            log.warning("Arduino の給電の状態が指示と違います（指示 %s、Arduino %s、%d 回目）",
                        "ON" if expected else "OFF", "ON" if self._charge_on else "OFF", self._charge_mismatch)
            if self._charge_mismatch >= CHARGE_MISMATCH_LIMIT:
                return (f"Arduino の給電の状態が指示と違います（指示 {'ON' if expected else 'OFF'}、"
                        f"Arduino {'ON' if self._charge_on else 'OFF'}）。Arduino が再起動した可能性があります")
            try:
                self.arduino.set_charge(expected)
            except ArduinoError as e:
                log.warning("給電の状態を指示し直せませんでした: %s", e)
        elif self._charge_on is not None:
            self._charge_mismatch = 0
        since = time.monotonic() - self.phase_start if self.phase_start is not None else 0.0
        return self._detector.check(self.phase, since, s.voltage, s.current, s.gauge, self._gauge_invalid)

    def _charge_done(self, s: CycleSample) -> str | None:
        """充電を終える理由（まだなら None）。
        Flags を読めるとき：BQ27426 が満充電と判断（FC）したら終える。電流が完了電流以下のまま charge_fc_wait_s 続いても終える。
        Flags を読めないとき（古いスケッチ）：電流が完了電流以下の状態が charge_done_s 続いたら終える"""
        c = self.cond
        now = time.monotonic()
        g = s.gauge
        if g is not None and g.full_charge and now - self.phase_start >= c.charge_done_s - 1e-6:
            return CHARGE_END_FULL  # 給電を始めた直後に前の FC が残っていることがあるので、少し待ってから見る
        if g is not None and g.current_ma <= c.charge_done_ma:
            if self.done_since is None:
                self.done_since = now
            wait = c.charge_done_s if g.flags is None else c.charge_fc_wait_s
            if now - self.done_since >= wait - 1e-6:
                return CHARGE_END_CURRENT
        elif s.gauge is not None:
            self.done_since = None
        if now - self.phase_start >= c.charge_max_h * 3600 - 1e-6:
            return CHARGE_END_TIME
        return None

    def _sample(self) -> str:
        """SDL と BQ27426 を 1 回ずつ読んで記録する。'ok' / 'skip' / 'done'"""
        now = time.monotonic()
        timestamp = datetime.now()
        try:
            m = self.sdl.measure()
            self._invalid = 0
        except SDLResponseError as e:
            self._invalid += 1
            log.warning("SDL から数値でない応答（%d 回連続）: %s", self._invalid, e)
            if self._invalid >= MAX_INVALID:
                self._finish(END_REASON_COMM_LOST, error="SDL から数値でない応答が続いたため停止しました")
                return "done"
            return "skip"
        except SDLConnectionError as e:
            log.warning("SDL との通信エラー: %s", e)
            outcome = self._reconnect_sdl()
            if outcome != "ok":
                self._finish(END_REASON_COMM_LOST if outcome != "stopped" else END_REASON_MANUAL,
                             error=None if outcome == "stopped" else outcome, by_user=outcome == "stopped")
                return "done"
            return "skip"
        try:
            try:
                gauge = self.arduino.read_gauge()
                self._gauge_invalid = 0
                self._note_gauge_resets(gauge)
                if gauge.itpor:
                    self._warn_itpor()
                elif gauge.itpor is False:
                    self._itpor_warned = False
            except GaugeError as e:
                gauge = None
                self._gauge_invalid += 1
                log.warning("BQ27426 を読めません（%d 回連続）: %s", self._gauge_invalid, e)
                if self._gauge_invalid == 1:
                    self._status("BQ27426 を読めません。配線を確認してください（続くと異常として止めます）")
            self._charge_on = self.arduino.charge_state()
        except ArduinoError as e:
            self._charge_on = None
            log.warning("Arduino との通信エラー: %s", e)
            outcome = self._reconnect_arduino()
            if outcome != "ok":
                self._finish(END_REASON_COMM_LOST if outcome != "stopped" else END_REASON_MANUAL,
                             error=None if outcome == "stopped" else outcome, by_user=outcome == "stopped")
                return "done"
            gauge = None
        elapsed = now - self.start_monotonic
        if self.phase == PHASE_DISCHARGE:
            mah, wh = self._integrator.add(elapsed, m.current, m.power)
        else:
            mah, wh = 0.0, 0.0
            if gauge is not None and self.phase == PHASE_CHARGE:
                i = max(gauge.current_ma, 0.0) / 1000
                self._charge_integrator.add(elapsed, i, i * gauge.voltage)
        sample = CycleSample(timestamp, elapsed, self.cycle, self.phase, m.voltage, m.current, m.power, mah, wh,
                             gauge, (m.voltage_text, m.current_text, m.power_text))
        try:
            self._writer.append(sample)
        except OSError as e:
            self._finish(END_REASON_WRITE_ERROR, error=f"保存先に書き込めなくなったため停止しました（{e}）")
            return "done"
        with self._data_lock:
            self._t.append(elapsed)
            self._v.append(m.voltage)
            self._gv.append(gauge.voltage if gauge else math.nan)
            self._gi.append(gauge.current_ma if gauge else math.nan)
            self._rm.append(float(gauge.remaining) if gauge else math.nan)
            self._soc.append(float(gauge.soc) if gauge else math.nan)
            self._soh.append(float(gauge.soh) if gauge and gauge.soh is not None else math.nan)
        self.latest = sample
        self.events.put(("sample", sample))
        return "ok"

    def _reconnect_sdl(self) -> str:
        for attempt in range(1, self.reconnect_attempts + 1):
            if self._stop_event.wait(self.reconnect_interval):
                return "stopped"
            try:
                self.sdl.reconnect()
                on = self.sdl.load_state()
            except SDLError as e:
                log.warning("SDL 再接続失敗（%d/%d）: %s", attempt, self.reconnect_attempts, e)
                continue
            if self.phase == PHASE_DISCHARGE and not on:
                return "再接続後、SDL の負荷が OFF になっていたため停止しました"
            if self.phase != PHASE_DISCHARGE and on:
                self.sdl.load_off_safely()
            log.info("SDL に再接続しました（%d/%d）", attempt, self.reconnect_attempts)
            return "ok"
        return f"SDL に {self.reconnect_attempts} 回再接続を試みましたが復帰しませんでした"

    def _reconnect_arduino(self) -> str:
        for attempt in range(1, self.reconnect_attempts + 1):
            if self._stop_event.wait(self.reconnect_interval):
                return "stopped"
            try:
                self.arduino.reconnect()
                # 再接続で Arduino がリセットされると給電 OFF に戻るので、いまの区間に合わせ直す
                self.arduino.set_charge(self.phase == PHASE_CHARGE)
            except ArduinoError as e:
                log.warning("Arduino 再接続失敗（%d/%d）: %s", attempt, self.reconnect_attempts, e)
                continue
            log.info("Arduino に再接続しました（%d/%d）", attempt, self.reconnect_attempts)
            return "ok"
        return f"Arduino に {self.reconnect_attempts} 回再接続を試みましたが復帰しませんでした"

    def _status(self, text: str) -> None:
        self.events.put(("status", text))

    # ---- 終了・保存 ----
    def _finish(self, reason: str, error: str | None = None, by_user: bool = False) -> None:
        if self._finished.is_set():
            return
        load_off_ok = self.sdl.load_off_safely()
        charge_off_ok = self.arduino.charge_off_safely()
        if load_off_ok:
            self._restore_von()
        if reason in (END_REASON_DONE, END_REASON_MANUAL):
            self._save_learned()
        if self._writer is not None:
            self._writer.close()
        # 途中で止めた回の放電・充電も、そこまでの値を残す
        if self.phase == PHASE_DISCHARGE and reason != END_REASON_DONE:
            r = self._record_for(self.cycle)
            if r.discharge_mah is None:
                r.discharge_s = time.monotonic() - self.phase_start
                r.discharge_mah, r.discharge_wh = self._integrator.mah, self._integrator.wh
        elif self.phase == PHASE_CHARGE and reason != END_REASON_DONE:
            r = self._record_for(self.cycle)
            if r.charge_s is None:
                r.charge_s, r.charge_end = time.monotonic() - self.phase_start, "中断"
                r.charge_mah = self._charge_integrator.mah
        self._end_time = datetime.now()
        result = CycleResult(end_reason=reason, load_off_ok=load_off_ok, charge_off_ok=charge_off_ok,
                             stopped_by_user=by_user, records=self.records)
        if error:
            result.messages.append(error)
        if reason == END_REASON_ANOMALY:
            result.anomaly = error
        if not load_off_ok:
            result.messages.append("負荷 OFF を送信できませんでした。SDL 本体で負荷を OFF にしてください")
        if not charge_off_ok:
            result.messages.append("給電を止められませんでした。BQ51013B の EN1/EN2 と Arduino を確認してください")
        self.result = result
        log.info("サイクル試験終了 %s 理由: %s サイクル %d", self.base_name, reason, len(self.records))
        self._save(result)
        self.phase_start = None
        self._finished.set()
        self.events.put(("finished", result))

    def _restore_von(self) -> None:
        if self._von_prev is None:
            return
        von, latch = self._von_prev
        self._von_prev = None
        try:
            self.sdl.set_von(von, latch)
        except SDLError as e:
            log.warning("Von を元に戻せませんでした: %s", e)

    def save(self) -> CycleResult:
        """［CSV保存］：もう一度保存する（上書きせず <ベース名>_2.csv …）。備考は呼んだ時点の self.note"""
        result = self.result
        if result is None:
            raise RuntimeError("保存できるデータがありません")
        result.error = None
        base = None if result.csv_path is None else recorder.unique_base_name(self.run_dir, self.base_name)
        self._save(result, base)
        return result

    def _save(self, result: CycleResult, base: str | None = None) -> None:
        paths = self.paths if base is None else recorder.output_paths(self.run_dir, base)
        partial = self.paths["partial"]
        try:
            if self._measured is None:
                with open(partial, "r", encoding=CSV_ENCODING, newline="") as fp:
                    self._measured = fp.read()
            write_cycle_csv(paths["csv"], self, result, self._measured)
        except OSError as e:
            log.error("CSV を作れません %s: %s", paths["csv"], e)
            result.save_ok = False
            result.partial_path = partial if partial.exists() else None
            result.error = f"保存できませんでした。一時ファイル: {partial}" if partial.exists() else \
                f"保存できませんでした: {paths['csv']}（{e}）"
            return
        result.save_ok = True
        result.csv_path = paths["csv"]
        try:
            t, v, gv, gi = self.graph_data()
            cycle_plotting.render_png(paths["png"], t, v, gv, gi, self.cond.cutoff, self.cond.current,
                                      self.title_lines(paths["csv"].stem), markers=self.markers(),
                                      amounts=self.amounts())
            result.png_path = paths["png"]
        except Exception as e:  # noqa: BLE001 - グラフの失敗で CSV を失わない
            log.exception("グラフ画像を保存できません")
            result.error = f"グラフ画像を保存できませんでした（{e}）"
        _unlink(partial)
        log.info("保存 %s", result.csv_path)


def info_rows(session: CycleSession, result: CycleResult) -> list[list[str]]:
    c = session.cond
    return [
        ["試験情報"],
        ["開始日時", recorder.format_datetime(session.start_time)],
        ["終了日時", recorder.format_datetime(session._end_time or datetime.now())],
        ["終了理由", result.end_reason],
        ["異常", result.anomaly or ""],
        ["型番", c.model or ""],
        ["番号", c.number or ""],
        ["放電電流[A]", f"{c.current:.3f}"],
        ["終止電圧[V]", f"{c.cutoff:.3f}"],
        ["充電完了電流[mA]", f"{c.charge_done_ma:g}"],
        ["充電完了時間[s]", f"{c.charge_done_s:g}"],
        ["充電完了の判定", f"BQ27426 の満充電判定（Flags の FC）。FC が立たなくても完了電流以下が {c.charge_fc_wait_s:g} 秒続いたら完了"
                          f"（Flags を読めない古いスケッチでは {c.charge_done_s:g} 秒）"],
        ["充電上限[h]", f"{c.charge_max_h:g}"],
        ["サイクル数", str(c.cycles)],
        ["開始", f"{c.start_with}から"],
        ["休止[s]", f"{c.rest_s:g}"],
        ["最後に充電", "する" if c.ends_with_final_charge else "しない"],
        ["異常検知 電圧上限[V]", f"{c.max_voltage:.2f}"],
        ["異常検知 温度上限[℃]", f"{c.max_temp:g}"],
        ["取得周期[s]", recorder.format_interval(c.interval)],
        ["機器", session.sdl.idn],
        ["Arduino", session.arduino.idn],
    ]


def write_cycle_csv(path: Path, session: CycleSession, result: CycleResult, measured: str) -> None:
    """試験情報 ＋ 備考 ＋ 空行 ＋ サイクル結果 ＋ 空行 ＋ 測定データ。同名があれば FileExistsError"""
    path = Path(path)
    text = "".join(_csv_line(r) for r in info_rows(session, result))
    text += '備考,"' + (session.note or "").replace('"', '""') + '"' + CSV_NEWLINE
    text += CSV_NEWLINE + _csv_line(["サイクル結果"]) + _csv_line(CYCLE_COLUMNS)
    for r in result.records:
        row = r.row()
        if r.cycle > session.cond.cycles:
            row[0] = "最後の充電"  # サイクル数を終えたあとの充電
        text += _csv_line(row)
    text += CSV_NEWLINE
    try:
        with open(path, "x", encoding=CSV_ENCODING, newline="") as fp:
            fp.write(text)
            fp.write(measured)
            fp.flush()
            os.fsync(fp.fileno())
    except FileExistsError:
        raise
    except OSError:
        try:
            path.unlink()
        except OSError:
            pass
        raise


def _unlink(path: Path) -> None:
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        log.warning("一時ファイルを削除できません %s: %s", path, e)

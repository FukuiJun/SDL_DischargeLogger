"""配線チェック（SDL_CycleLogger）

試験を始める前に、電池・BQ27426・BQ51013B（ワイヤレス給電）・SDL・Arduino の配線を順に確かめる。
充電と放電を数秒ずつだけ行い、BQ27426 と SDL の値が期待どおりかを見る。

    1 Arduino との通信        *IDN? に BQCYCLER が返る
    2 SDL との通信            *IDN? に応答がある
    3 BQ27426 との通信（I2C） READ? で値が読める（電圧・温度がありえる範囲）
    4 電池電圧                 SDL と BQ27426 の電圧の差が 0.10 V 以内（センス線・電池の接続）
    5 充電                     給電 ON で BQ27426 に充電電流（+20 mA 以上）が流れる
    6 充電の停止               給電 OFF で充電電流が止まる（20 mA 未満）
    7 放電                     負荷 ON（0.1 A）で SDL に電流が流れ、BQ27426 も同じくらいの放電電流を示す
    8 放電の停止               負荷 OFF で SDL の電流が止まる

途中で止めても（stop）、例外が起きても、最後に必ず 負荷 OFF・給電 OFF にし、Von を元に戻す。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field

from arduino_client import ArduinoError, GaugeReading
from sdl_client import SDLError

log = logging.getLogger("sdl.wiring")

# 状態
PENDING, RUNNING, OK, WARN, NG, SKIP = "待機", "確認中", "OK", "注意", "NG", "省略"

TEST_CURRENT = 0.100        # 放電の確認に流す電流 [A]
VOLTAGE_MATCH_V = 0.10      # SDL と BQ27426 の電圧の差の許容 [V]
CHARGE_MIN_MA = 20.0        # 充電しているとみなす BQ27426 の電流 [mA]
STOPPED_MA = 20.0           # 止まっているとみなす BQ27426 の電流の大きさ [mA]
STOPPED_A = 0.005           # 止まっているとみなす SDL の電流 [A]
NEAR_FULL_V = 4.10          # 充電電流が少なくても「満充電に近いのかも」と注意にとどめる電圧 [V]
CHARGE_TIMEOUT = 10.0       # 充電電流が流れるのを待つ時間 [s]（BQ27426 の平均電流は約 1 秒ごとに更新）
STOP_TIMEOUT = 10.0
DISCHARGE_TIMEOUT = 8.0
POLL = 0.5                  # 待つあいだに読む間隔 [s]
SETTLE_COUNT = 2            # この回数続けて条件を満たしたら決める


@dataclass
class CheckItem:
    key: str
    name: str
    status: str = PENDING
    detail: str = ""        # 測った値など
    hint: str = ""          # NG・注意のとき、どこを見ればよいか


@dataclass
class CheckResult:
    items: list[CheckItem] = field(default_factory=list)
    stopped: bool = False   # 途中で止めた
    after: str = ""         # 1 項目ずつのとき、最後の項目のあとの BQ27426 の状態

    @property
    def ok(self) -> bool:
        return not self.stopped and all(i.status in (OK, WARN) for i in self.items)

    def summary(self) -> str:
        if self.stopped:
            return "配線チェックを途中で止めました"
        ng = [i.name for i in self.items if i.status == NG]
        warn = [i.name for i in self.items if i.status == WARN]
        if ng:
            return f"配線チェック: NG {len(ng)} 件（{'・'.join(ng)}）"
        if warn:
            return f"配線チェック: OK（注意 {len(warn)} 件: {'・'.join(warn)}）"
        return "配線チェック: すべて OK"


ITEMS = (
    ("arduino", "Arduino との通信"),
    ("sdl", "SDL との通信"),
    ("i2c", "BQ27426 との通信（I2C）"),
    ("voltage", "電池電圧（SDL と BQ27426）"),
    ("charge", "充電（給電 ON）"),
    ("charge_stop", "充電の停止（給電 OFF）"),
    ("discharge", "放電（負荷 ON）"),
    ("discharge_stop", "放電の停止（負荷 OFF）"),
)


SDA_STUCK_COUNT = 16   # I2C? でこれ以上のアドレスが見つかったら SDA が LOW のまま（ふつうはせいぜい数個）
I2C_WIRING = "A4（SDA）・A5（SCL）・GND の配線とプルアップ（5.1kΩ を 5V へ）"


def i2c_hint(error: str, scan: str = "") -> str:
    """BQ27426 を読めないときに見るところ。error はスケッチの ERR I2C <理由>、scan は I2C? の応答"""
    found = scan.split()[1:] if scan else []
    if len(found) >= SDA_STUCK_COUNT:  # どのアドレスにも「応答あり」＝ SDA が LOW のまま（本当に応答しているのではない）
        return (f"I2C の全アドレス（{len(found)} 個）が応答したように見えます。SDA が LOW（0 V）のままです。"
                "SDA と GND（VSS）のショート・はんだブリッジ、SDA のプルアップ（5.1kΩ を 5V へ）を確認してください")
    if found and found != ["NONE"] and "0x55" not in found:
        return (f"I2C に {'・'.join(found)} の機器はいますが、BQ27426（0x55）がいません。"
                "BQ27426 の電源（電池）と SDA・SCL の配線を確認してください")
    if "NACK_ADDR" in error or found == ["NONE"]:
        return ("BQ27426（0x55）が応答しません。BQ27426 に電池がつながっているか（BAT・VSS）、"
                f"{I2C_WIRING}、SDA と SCL が入れ替わっていないかを確認してください")
    if "BUS" in error or "TIMEOUT" in error:
        return (f"I2C の線が LOW のままか、つながっていません。{I2C_WIRING}、SDA・SCL が GND とショートしていないかを確認してください")
    if "SHORT" in error or "NACK_DATA" in error:
        return f"BQ27426 は応答しますが、読み出しが途中で失敗します。{I2C_WIRING}と線の長さを確認してください"
    return (f"{I2C_WIRING}、BQ27426 の電源（電池がつながっているか）を確認してください。"
            "スケッチ 1.2 以降を書き込むと、読めない理由が表示されます")


class _Stopped(Exception):
    pass


class WiringCheck:
    """on_update(item) は項目の状態が変わるたびに（作業用のスレッドから）呼ばれる"""

    def __init__(self, sdl, arduino, *, cutoff: float, max_voltage: float = 4.30,
                 test_current: float = TEST_CURRENT, on_update=None, timing_scale: float = 1.0,
                 step: bool = False, on_pause=None):
        self.sdl, self.arduino = sdl, arduino
        self.cutoff, self.max_voltage, self.test_current = cutoff, max_voltage, test_current
        self.on_update = on_update or (lambda item: None)
        self.k = timing_scale  # テストで待ち時間を縮める
        self.items = {key: CheckItem(key, name) for key, name in ITEMS}
        self._stop = threading.Event()
        # 1 項目ずつ進める：各項目の前で止まり、on_pause(次の項目, BQ27426 の状態, 保っている状態) を呼んで
        # proceed() を待つ（充電・放電のどの操作のあとに BQ27426 が読めなくなるかを切り分けるため）
        self.step = step
        self.on_pause = on_pause or (lambda key, gauge, holding: None)
        self._next = threading.Event()
        self._started = False

    def request_stop(self) -> None:
        self._stop.set()

    def proceed(self) -> None:
        """1 項目ずつのとき、次の項目へ進む"""
        self._next.set()

    def gauge_status(self) -> str:
        """いま BQ27426 を読めるか（1 項目ずつのときに止まっている間の表示用）"""
        try:
            g = self.arduino.read_gauge()
        except ArduinoError as e:
            return f"BQ27426: 読めません（{str(e).replace('BQ27426 を読めません: ', '')}）"
        return f"BQ27426: 読めます（{g.voltage:.3f} V / {g.current_ma:+.0f} mA）"

    def _gate(self, key: str) -> None:
        """1 項目ずつのとき、この項目の前で止まる（最初の項目の前では止まらない）"""
        self._check_stop()
        if not self.step or not self._started:
            self._started = True
            return
        holding = {"charge_stop": "給電 ON のまま待っています",
                   "discharge_stop": f"負荷 ON（{self.test_current:.3f} A）のまま待っています"}.get(key, "")
        self._next.clear()  # on_pause の中ですぐ proceed() されても取りこぼさないよう、先に戻しておく
        self.on_pause(key, self.gauge_status(), holding)
        while not self._next.wait(0.1):
            self._check_stop()
        self._check_stop()

    # ------------------------------------------------------------------
    def run(self) -> CheckResult:
        result = CheckResult(items=list(self.items.values()))
        von_prev = None
        try:
            ard_ok = self._check_arduino()
            sdl_ok = self._check_sdl()
            gauge = self._check_i2c() if ard_ok else self._skip("i2c", "Arduino と通信できないため")
            if gauge is None:
                reason = "BQ27426 を読めないため" if ard_ok else "Arduino と通信できないため"
                for key in ("voltage", "charge", "charge_stop"):
                    self._skip(key, reason)
            else:
                volts_ok = self._check_voltage(gauge) if sdl_ok else self._skip("voltage", "SDL と通信できないため")
                if volts_ok is False:
                    self._skip("charge", "電池電圧に問題があるため")
                    self._skip("charge_stop", "電池電圧に問題があるため")
                else:
                    self._check_charge()
                    self._check_charge_stop()
            if not sdl_ok:
                self._skip("discharge", "SDL と通信できないため")
                self._skip("discharge_stop", "SDL と通信できないため")
            elif self.items["voltage"].status == NG:
                self._skip("discharge", "電池電圧に問題があるため")
                self._skip("discharge_stop", "電池電圧に問題があるため")
            else:
                von_prev = self._von_before()
                self._check_discharge(gauge is not None)
                self._check_discharge_stop(gauge is not None)
            if self.step:
                result.after = self.gauge_status()
        except _Stopped:
            result.stopped = True
            for item in self.items.values():
                if item.status in (PENDING, RUNNING):
                    self._set(item.key, SKIP, "止めたため確認していません")
        finally:
            self._safe_off(von_prev)
        log.info("%s", result.summary())
        return result

    # ------------------------------------------------------------------
    def _set(self, key: str, status: str, detail: str = "", hint: str = "") -> CheckItem:
        item = self.items[key]
        item.status, item.detail, item.hint = status, detail, hint
        log.info("配線チェック %s: %s %s %s", item.name, status, detail, hint)
        self.on_update(item)
        return item

    def _skip(self, key: str, reason: str) -> None:
        self._set(key, SKIP, f"{reason}確認していません")
        return None

    def _wait(self, seconds: float) -> None:
        if self._stop.wait(seconds * self.k):
            raise _Stopped

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise _Stopped

    def _read(self) -> GaugeReading | None:
        try:
            return self.arduino.read_gauge()
        except ArduinoError:
            return None

    def _sdl_current(self) -> float | None:
        try:
            return self.sdl.measure().current
        except SDLError:
            return None

    # ---- 1〜4 ----
    def _check_arduino(self) -> bool:
        self._gate("arduino")
        self._check_stop()
        self._set("arduino", RUNNING)
        try:
            idn = self.arduino.query("*IDN?")
        except ArduinoError as e:
            self._set("arduino", NG, str(e), "USB ケーブル・COM ポート・スケッチの書き込みを確認してください")
            return False
        if not idn.upper().startswith("BQCYCLER"):
            self._set("arduino", NG, f"応答: {idn}", "BQCycler のスケッチを書き込んでください")
            return False
        version = idn.split(",", 1)[1] if "," in idn else "?"
        hint = "" if version >= "1.1" else "SOH を表示するにはスケッチ 1.1 以降を書き込んでください"
        self._set("arduino", WARN if hint else OK, f"BQCycler スケッチ {version}", hint)
        return True

    def _check_sdl(self) -> bool:
        self._gate("sdl")
        self._check_stop()
        self._set("sdl", RUNNING)
        try:
            idn = self.sdl.query("*IDN?")
        except SDLError as e:
            self._set("sdl", NG, str(e), "LAN ケーブル・SDL の IP アドレスを確認してください")
            return False
        model = idn.split(",")[1].strip() if idn.count(",") >= 1 else idn
        self._set("sdl", OK, model)
        return True

    def _check_i2c(self) -> GaugeReading | None:
        self._gate("i2c")
        self._check_stop()
        self._set("i2c", RUNNING)
        try:
            g = self.arduino.read_gauge()
        except ArduinoError as e:
            self._set("i2c", NG, str(e), i2c_hint(str(e), self._scan()))
            return None
        detail = f"{g.voltage:.3f} V / {g.temperature:.1f} ℃ / SOC {g.soc} %"
        if not (2.0 <= g.voltage <= 5.0) or not (-20 <= g.temperature <= 80):
            scan = self._scan()
            hint = (i2c_hint("", scan) if len(scan.split()[1:]) >= SDA_STUCK_COUNT else
                    "読めた値がありえない範囲です。BQ27426 の BAT 端子・電池の接続を確認してください")
            self._set("i2c", NG, detail, hint)
            return None
        self._set("i2c", OK, detail)
        return g

    def _scan(self) -> str:
        """I2C? の応答（スケッチ 1.2 以降。古いスケッチ・失敗なら空）"""
        try:
            reply = self.arduino.query("I2C?")
        except ArduinoError:
            return ""
        return reply if reply.upper().startswith("I2C") else ""

    def _check_voltage(self, g: GaugeReading) -> bool:
        self._gate("voltage")
        self._check_stop()
        self._set("voltage", RUNNING)
        try:
            v = self.sdl.measure_voltage()
        except SDLError as e:
            self._set("voltage", NG, str(e))
            return False
        detail = f"SDL {v:.3f} V / BQ {g.voltage:.3f} V（差 {abs(v - g.voltage):.3f}）"
        if v < 0.5:
            self._set("voltage", NG, detail, "SDL に電池の電圧が来ていません。SDL の入力端子（＋・－）の配線を確認してください")
            return False
        if abs(v - g.voltage) > VOLTAGE_MATCH_V:
            self._set("voltage", NG, detail,
                      "SDL と BQ27426 が別の点の電圧を測っています。SDL の配線・BQ27426 の BAT 端子を確認してください")
            return False
        if max(v, g.voltage) >= self.max_voltage:
            self._set("voltage", NG, detail, f"電圧が異常検知の上限 {self.max_voltage:.2f} V 以上です")
            return False
        if v <= self.cutoff:
            self._set("voltage", WARN, detail, f"終止電圧 {self.cutoff:.3f} V 以下のため、放電の確認は行いません")
            return True
        self._set("voltage", OK, detail)
        return True

    # ---- 5・6 充電 ----
    def _check_charge(self) -> None:
        self._gate("charge")
        self._check_stop()
        self._set("charge", RUNNING, "給電 ON（最大 10 秒）")
        try:
            self.arduino.set_charge(True)
        except ArduinoError as e:
            self._set("charge", NG, str(e), "Arduino が給電 ON の命令を受け付けませんでした")
            return
        g = self._poll_gauge(lambda r: r.current_ma >= CHARGE_MIN_MA, CHARGE_TIMEOUT)
        if g is not None and g.current_ma >= CHARGE_MIN_MA:
            self._set("charge", OK, f"BQ27426 {g.current_ma:+.0f} mA")
            return
        last = self._read()
        ma = f"BQ27426 {last.current_ma:+.0f} mA" if last else "BQ27426 を読めません"
        if last is not None and last.current_ma <= -CHARGE_MIN_MA:
            self._set("charge", NG, ma, "電流の向きが逆です。BQ27426 のセンス抵抗（SRP・SRN）の向きを確認してください")
        elif last is not None and last.voltage >= NEAR_FULL_V:
            self._set("charge", WARN, f"{ma}（{last.voltage:.3f} V）",
                      "満充電に近いと充電電流がほとんど流れません。少し放電してからもう一度確かめてください")
        else:
            self._set("charge", NG, ma,
                      "D7 → 1kΩ → 2N3904 → EN1・EN2 の配線、送電側の電源、受電コイルの位置、"
                      "BQ51013B の出力 → 充電 IC → 電池 の配線を確認してください")

    def _check_charge_stop(self) -> None:
        self._gate("charge_stop")
        self._check_stop()
        self._set("charge_stop", RUNNING, "給電 OFF（最大 10 秒）")
        try:
            self.arduino.set_charge(False)
            state = self.arduino.charge_state()
        except ArduinoError as e:
            self._set("charge_stop", NG, str(e), "Arduino が給電 OFF の命令を受け付けませんでした")
            return
        if state:
            self._set("charge_stop", NG, "CHG? が ON のまま", "スケッチを確認してください")
            return
        g = self._poll_gauge(lambda r: r.current_ma < STOPPED_MA, STOP_TIMEOUT)
        if g is not None and g.current_ma < STOPPED_MA:
            self._set("charge_stop", OK, f"BQ27426 {g.current_ma:+.0f} mA")
            return
        last = self._read()
        if last is None:
            self._set("charge_stop", NG, "BQ27426 を読めません",
                      "給電を止めたあと BQ27426 を読めなくなりました。BQ27426 の GND（VSS）・電源（BAT）と、"
                      "給電の ON/OFF のときの電圧の揺れを確認してください")
            return
        self._set("charge_stop", NG, f"BQ27426 {last.current_ma:+.0f} mA",
                  "給電を止めても充電電流が流れています。EN1・EN2 が HIGH になるか（2N3904・プルアップ）を確認してください")

    def _poll_gauge(self, cond, timeout: float) -> GaugeReading | None:
        """cond を SETTLE_COUNT 回続けて満たした読みを返す。時間切れなら None"""
        end = time.monotonic() + timeout * self.k
        hits = 0
        while time.monotonic() < end:
            self._wait(POLL)
            g = self._read()
            hits = hits + 1 if g is not None and cond(g) else 0
            if hits >= SETTLE_COUNT:
                return g
        return None

    # ---- 7・8 放電 ----
    def _von_before(self):
        try:
            return self.sdl.von_settings()
        except SDLError:
            return None

    def _check_discharge(self, with_gauge: bool) -> None:
        self._gate("discharge")
        self._check_stop()
        if self.items["voltage"].status == WARN and "終止電圧" in self.items["voltage"].hint:
            self._skip("discharge", "電池電圧が終止電圧以下のため")
            return
        amps = self.test_current
        self._set("discharge", RUNNING, f"負荷 ON {amps:.3f} A（最大 {DISCHARGE_TIMEOUT:g} 秒）")
        try:
            self.sdl.set_load(False)
            self.sdl.setup_cc(amps)
            self.sdl.set_von(max(self.cutoff - 0.1, 0.0), latch=False)  # 電池を下げすぎないための安全策
            self.sdl.set_load(True)
        except SDLError as e:
            self._set("discharge", NG, str(e), "SDL に放電の設定ができませんでした")
            return
        end = time.monotonic() + DISCHARGE_TIMEOUT * self.k
        hits, sdl_a, g = 0, None, None
        while time.monotonic() < end:
            self._wait(POLL)
            sdl_a = self._sdl_current()
            g = self._read() if with_gauge else None
            good = sdl_a is not None and sdl_a >= amps * 0.8 and (
                not with_gauge or (g is not None and self._gauge_matches(g, amps)))
            hits = hits + 1 if good else 0
            if hits >= SETTLE_COUNT:
                break
        parts = [f"SDL {sdl_a:.3f} A" if sdl_a is not None else "SDL を読めません"]
        if with_gauge:
            parts.append(f"BQ27426 {g.current_ma:+.0f} mA" if g is not None else "BQ27426 を読めません")
        detail = " / ".join(parts)
        if hits >= SETTLE_COUNT:
            self._set("discharge", OK if with_gauge else WARN, detail,
                      "" if with_gauge else "BQ27426 を読めないため SDL の電流だけ確かめました")
        elif sdl_a is None or sdl_a < amps * 0.8:
            self._set("discharge", NG, detail,
                      "SDL に電流が流れません。SDL の入力端子と電池の間の配線、SDL の Von・保護の表示を確認してください")
        elif g is not None and g.current_ma > STOPPED_MA:
            self._set("discharge", NG, detail,
                      "電流の向きが逆です。BQ27426 のセンス抵抗（SRP・SRN）の向きを確認してください")
        elif g is not None and abs(g.current_ma) < STOPPED_MA:
            self._set("discharge", NG, detail,
                      "BQ27426 が放電電流を検知していません。SDL を BQ27426 のセンス抵抗を電流が通る位置に"
                      "つないでいるか（電池寄りにつないでいないか）を確認してください")
        else:
            self._set("discharge", NG, detail,
                      "SDL と BQ27426 の電流が合いません。センス抵抗の値・配線、ほかに電流の通り道がないかを確認してください")

    @staticmethod
    def _gauge_matches(g: GaugeReading, amps: float) -> bool:
        """BQ27426 の放電電流が SDL の電流とおおむね同じ（±30 % か ±20 mA の大きいほう）"""
        expect = -amps * 1000
        return abs(g.current_ma - expect) <= max(abs(expect) * 0.3, 20.0)

    def _check_discharge_stop(self, with_gauge: bool) -> None:
        self._gate("discharge_stop")
        self._check_stop()
        if self.items["discharge"].status == SKIP:
            self._skip("discharge_stop", "放電の確認をしていないため")
            return
        self._set("discharge_stop", RUNNING, "負荷 OFF")
        try:
            off = self.sdl.load_off_safely()
        except SDLError:
            off = False
        if not off:
            self._set("discharge_stop", NG, "負荷を OFF にできません", "SDL の前面で負荷を OFF にしてください")
            return
        end = time.monotonic() + STOP_TIMEOUT * self.k
        sdl_a, g, hits = None, None, 0
        while time.monotonic() < end:
            self._wait(POLL)
            sdl_a = self._sdl_current()
            g = self._read() if with_gauge else None
            good = sdl_a is not None and sdl_a < STOPPED_A and (
                not with_gauge or (g is not None and abs(g.current_ma) < STOPPED_MA))
            hits = hits + 1 if good else 0
            if hits >= SETTLE_COUNT:
                break
        parts = [f"SDL {sdl_a:.3f} A" if sdl_a is not None else "SDL を読めません"]
        if with_gauge:
            parts.append(f"BQ27426 {g.current_ma:+.0f} mA" if g is not None else "BQ27426 を読めません")
        detail = " / ".join(parts)
        if hits >= SETTLE_COUNT:
            self._set("discharge_stop", OK, detail)
        elif sdl_a is not None and sdl_a >= STOPPED_A:
            self._set("discharge_stop", NG, detail, "負荷 OFF でも SDL に電流が流れています。SDL を確認してください")
        else:
            self._set("discharge_stop", NG, detail,
                      "負荷 OFF でも BQ27426 が電流を示しています。ほかに電流の通り道（回路の消費・漏れ）がないかを確認してください")

    # ------------------------------------------------------------------
    def _safe_off(self, von_prev) -> None:
        """最後に必ず 負荷 OFF・給電 OFF にし、Von を元に戻す"""
        try:
            self.sdl.load_off_safely()
        except Exception:  # noqa: BLE001 - 後片付けは続ける
            log.exception("配線チェックの後片付け（負荷 OFF）に失敗")
        try:
            self.arduino.charge_off_safely()
        except Exception:  # noqa: BLE001
            log.exception("配線チェックの後片付け（給電 OFF）に失敗")
        if von_prev is not None:
            try:
                self.sdl.set_von(*von_prev)
            except Exception:  # noqa: BLE001
                log.exception("配線チェックの後片付け（Von を戻す）に失敗")

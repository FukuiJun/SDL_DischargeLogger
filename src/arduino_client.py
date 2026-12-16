"""Arduino（BQ51013B の給電 ON/OFF と BQ27426 の読み出し）との通信（USB シリアル、1 行ずつの文字の命令）

Arduino のスケッチは arduino/BQCycler/BQCycler.ino。命令と応答（改行は LF）:
    *IDN?    → BQCYCLER,<版>
    CHG ON   → OK      給電を許可（EN1/EN2 を LOW）
    CHG OFF  → OK      給電を停止（EN1/EN2 を HIGH）
    CHG?     → ON / OFF
    READ?    → V=4061,I=512,SOC=85,SOH=97,RM=1800,FCC=2100,T=2981  （mV, mA, %, %, mAh, mAh, 0.1K）
               SOH は BQ27426 がまだ求めていないとき -1。SOH のない古いスケッチ（1.0）の応答も読める
               BQ27426 を読めないときは ERR <理由>
電流は充電がプラス、放電がマイナス（BQ27426 の AverageCurrent のまま）。

テスト・動作確認では、ポート名に "socket://127.0.0.1:<ポート>" を渡すと tools/fake_arduino.py のシミュレータにつながる。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

log = logging.getLogger("sdl.arduino")

BAUDRATE = 115200
DEFAULT_TIMEOUT = 2.0
BOOT_WAIT = 2.0          # ポートを開いたあと Arduino が起動し終わるまで待つ時間 [s]（開くとリセットされる機種がある）
IDN_PREFIX = "BQCYCLER"
CONNECT_ERROR_MESSAGE = "Arduino に接続できません。COM ポートと USB ケーブルを確認してください"


class ArduinoError(Exception):
    """Arduino との通信の失敗"""


class ArduinoConnectionError(ArduinoError):
    """ポートを開けない・応答がない（再接続を試みる）"""


class ArduinoUnsupported(ArduinoError):
    """スケッチがその命令に対応していない（ERR UNKNOWN。古いスケッチ）"""


class GaugeError(ArduinoError):
    """Arduino はつながっているが BQ27426 を読めない"""


@dataclass(frozen=True)
class GaugeReading:
    voltage: float      # [V]
    current_ma: float   # [mA]（充電がプラス）
    soc: int            # [%]
    remaining: int      # 残容量 [mAh]
    full: int           # 満充電容量 [mAh]
    temperature: float  # [℃]
    soh: int | None = None  # 劣化度 SOH [%]（BQ27426 がまだ求めていない・古いスケッチは None）
    resets: int | None = None  # BQ27426 のリセットを Arduino が見た回数（スケッチ 1.5 以降。古いスケッチは None）
    flags: int | None = None   # BQ27426 の Flags()（スケッチ 1.5 以降。読めなければ None）
    soh_raw: int | None = None  # StateOfHealth() の 2 バイトそのまま（スケッチ 1.10 以降。読めなければ None）

    @property
    def full_charge(self) -> bool | None:
        """BQ27426 が満充電と判断している（Flags の FC）。Flags が無ければ None"""
        return None if self.flags is None else bool(self.flags & FLAG_FC)

    @property
    def itpor(self) -> bool | None:
        """BQ27426 が電源の入り直しで初期値に戻っている（Flags の ITPOR）。Flags が無ければ None"""
        return None if self.flags is None else bool(self.flags & FLAG_ITPOR)


FLAG_FC = 0x0200    # Flags の FC：BQ27426 が満充電と判断した（充電の終わりを検出した）
FLAG_DSG = 0x0001   # Flags の DSG：放電中
FLAG_ITPOR = 0x0020  # Flags の ITPOR：電源の入り直しで設定・学習値が初期値に戻っている


def _hex_or_none(text: str | None) -> int | None:
    try:
        return int(text, 16) if text is not None else None
    except ValueError:
        return None  # "NA"（読めなかった）


def parse_reading(text: str) -> GaugeReading:
    """'V=4061,I=512,SOC=85,SOH=97,RM=1800,FCC=2100,T=2981' を GaugeReading にする"""
    t = text.strip()
    if t.upper().startswith("ERR"):
        raise GaugeError(f"BQ27426 を読めません: {t[3:].strip() or '理由不明'}")
    try:
        d = dict(part.split("=", 1) for part in t.split(","))
        soh = int(d["SOH"]) if "SOH" in d else -1
        soh_raw = _hex_or_none(d.get("SOHW"))
        if soh_raw is not None and 0 < (soh_raw & 0xFF) <= 100:
            # BQ27426 は状態（上位バイト）が 0 のままでも下位バイトに SOH を出す（実機で 0x005C = 92 %）。
            # スケッチは状態 0 を「まだ」として -1 を返すので、生の値があればそちらの下位バイトを使う
            soh = soh_raw & 0xFF
        return GaugeReading(voltage=int(d["V"]) / 1000, current_ma=float(int(d["I"])), soc=int(d["SOC"]),
                            remaining=int(d["RM"]), full=int(d["FCC"]), temperature=round(int(d["T"]) / 10 - 273.15, 1),
                            soh=soh if 0 <= soh <= 100 else None,
                            resets=int(d["RST"]) if "RST" in d else None,
                            flags=_hex_or_none(d.get("FLG")),
                            soh_raw=soh_raw)
    except (KeyError, ValueError) as e:
        raise ArduinoError(f"Arduino の応答が不正です: {text!r}") from e


CONFIG_TIMEOUT = 15.0  # CFG（BQ27426 の設定の読み書き）の応答を待つ時間 [s]（ロック解除・設定モードで 1〜3 秒かかる）
# 設定の値の範囲（BQ27426 Technical Reference の State サブクラス）
DESIGN_CAPACITY_RANGE = (1, 32767)      # [mAh]
DESIGN_ENERGY_RANGE = (0, 32767)        # [mWh]
TERMINATE_VOLTAGE_RANGE = (2500, 3700)  # [mV]
TAPER_RATE_RANGE = (1, 2000)            # [0.1 h]（0 だと充電の終わりを判定しない）
TAPER_VOLTAGE_RANGE = (3000, 4500)      # [mV]（Chem Data の Taper Voltage。満充電と判断する電圧の下限）
CHARGE_TERM_VOLTAGE_RANGE = (3500, 4500)  # [mV]（Chem Data の V at Chg Term。充電の終わりの電圧）
# ケミストリプロファイル（BQ27426 に組み込みの 3 つ）。Chem ID → 向いている電池の最大充電電圧
CHEM_PROFILES = {"1202": "4.2 V", "3230": "4.35 V（初期値）", "3142": "4.4 V"}
CONFIG_STEPS = {  # ERR CFG <段階> の意味
    "CHEM": "ケミストリプロファイルを切り替えられません（スケッチ 1.8 以降が必要です）",
    "STATUS": "BQ27426 の状態を読めません",
    "UNSEAL": "BQ27426 のロックを解除できません（ロック解除キーが初期値と違う可能性があります）",
    "CFGUPDATE": "BQ27426 が設定モードに入りません",
    "READ": "BQ27426 の設定を読めません",
    "WRITE": "BQ27426 に設定を書けません",
    "CHECKSUM": "BQ27426 にチェックサムを書けません",
    "VERIFY": "書いた値を読み戻すと違っていました",
    "SOFTRESET": "BQ27426 が設定モードから抜けません",
    "RANGE": "値が範囲外です",
    "FORMAT": "命令の形が正しくありません",
}


@dataclass(frozen=True)
class GaugeConfig:
    """BQ27426 の設定（State サブクラス）。CFG? の応答"""
    design_capacity: int    # [mAh]
    design_energy: int      # [mWh]
    terminate_voltage: int  # [mV]
    taper_rate: int         # [0.1 h]
    sealed: bool            # ロック中だった
    itpor: bool | None      # 電源の入り直しで初期値に戻っている（読めなければ None）
    chem: str | None = None  # ケミストリプロファイルの Chem ID（"3230" など。スケッチ 1.7 以前・読めなければ None）
    taper_voltage: int | None = None        # Taper Voltage [mV]（スケッチ 1.9 以降）
    charge_term_voltage: int | None = None  # V at Chg Term [mV]（スケッチ 1.9 以降）

    @property
    def taper_current(self) -> float | None:
        """Taper Rate から求めたテーパー電流 [mA]（= 設計容量 / (0.1 × Taper Rate)）"""
        return self.design_capacity / (0.1 * self.taper_rate) if self.taper_rate else None


def taper_rate_for(design_capacity: float, taper_ma: float) -> int:
    """テーパー電流 [mA] → Taper Rate [0.1 h]（= 設計容量 / (0.1 × テーパー電流)）"""
    return round(design_capacity / (0.1 * taper_ma))


def _config_error(reply: str) -> ArduinoError:
    if reply.upper() == "ERR UNKNOWN":
        return ArduinoUnsupported("この Arduino のスケッチは BQ27426 の設定に対応していません。スケッチ 1.7 以降を書き込んでください")
    if reply.upper().startswith("ERR CFG"):
        step = reply[7:].strip()
        return ArduinoError(f"{CONFIG_STEPS.get(step, 'BQ27426 の設定に失敗しました')}（{step}）")
    return ArduinoError(f"Arduino の応答が不正です: {reply!r}")


def parse_config(text: str) -> GaugeConfig:
    """'CFG DC=1340,DE=4960,TV=3200,TR=100,SEALED=1,ITPOR=1' を GaugeConfig にする"""
    t = text.strip()
    if not t.upper().startswith("CFG "):
        raise _config_error(t)
    try:
        d = dict(part.split("=", 1) for part in t[4:].split(","))
        itpor = int(d.get("ITPOR", "-1"))
        return GaugeConfig(design_capacity=int(d["DC"]), design_energy=int(d["DE"]), terminate_voltage=int(d["TV"]),
                           taper_rate=int(d["TR"]), sealed=d.get("SEALED") == "1",
                           itpor=None if itpor < 0 else bool(itpor),
                           chem=d["CHEM"].upper() if d.get("CHEM", "NA").upper() in CHEM_PROFILES else None,
                           taper_voltage=int(d["TAPV"]) if "TAPV" in d else None,
                           charge_term_voltage=int(d["VCHG"]) if "VCHG" in d else None)
    except (KeyError, ValueError) as e:
        raise ArduinoError(f"Arduino の応答が不正です: {text!r}") from e


RA_POINTS = 15                 # Ra テーブルの点の数（R_a RAM サブクラス 89）
QMAX_RANGE = (1, 32767)        # Qmax Cell 0
RA_RANGE = (0, 32767)


@dataclass(frozen=True)
class LearnedData:
    """BQ27426 が学習した値（LRN? の応答。スケッチ 1.11 以降）。電源が切れると初期値に戻るので PC に保存して書き戻す"""
    qmax: int                 # Qmax Cell 0（State サブクラス 82 のオフセット 0）
    update_status: int        # Update Status（State のオフセット 2。学習の進み具合）
    ra: tuple[int, ...]       # Ra テーブル 15 点（R_a RAM サブクラス 89）

    def command(self) -> str:
        """書き戻す命令（LRN <QMAX>,<US>,<Ra0>/…/<Ra14>）"""
        return f"LRN {self.qmax},{self.update_status:X}," + "/".join(str(v) for v in self.ra)

    def validate(self) -> None:
        if len(self.ra) != RA_POINTS:
            raise ArduinoError(f"Ra テーブルは {RA_POINTS} 点です（{len(self.ra)} 点）")
        if not QMAX_RANGE[0] <= self.qmax <= QMAX_RANGE[1]:
            raise ArduinoError(f"Qmax が範囲外です（{self.qmax}）")
        if not 0 <= self.update_status <= 0xFF:
            raise ArduinoError(f"Update Status が範囲外です（{self.update_status}）")
        if any(not RA_RANGE[0] <= v <= RA_RANGE[1] for v in self.ra):
            raise ArduinoError("Ra テーブルの値が範囲外です")


def _learned_error(reply: str) -> ArduinoError:
    if reply.upper() == "ERR UNKNOWN":
        return ArduinoUnsupported("この Arduino のスケッチは学習値の読み書きに対応していません。スケッチ 1.11 以降を書き込んでください")
    if reply.upper().startswith("ERR LRN"):
        step = reply[7:].strip()
        return ArduinoError(f"{CONFIG_STEPS.get(step, '学習値の読み書きに失敗しました').replace('設定', '学習値')}（{step}）")
    return ArduinoError(f"Arduino の応答が不正です: {reply!r}")


def parse_learned(text: str) -> LearnedData:
    """'LRN QMAX=1050,US=3,RA=102/98/…' を LearnedData にする"""
    t = text.strip()
    if not t.upper().startswith("LRN "):
        raise _learned_error(t)
    try:
        d = dict(part.split("=", 1) for part in t[4:].split(","))
        ra = tuple(int(v) for v in d["RA"].split("/"))
        data = LearnedData(qmax=int(d["QMAX"]), update_status=int(d["US"], 16), ra=ra)
    except (KeyError, ValueError) as e:
        raise ArduinoError(f"Arduino の応答が不正です: {text!r}") from e
    if len(data.ra) != RA_POINTS:
        raise ArduinoError(f"Arduino の応答が不正です（Ra テーブルが {len(data.ra)} 点）: {text!r}")
    return data


def list_ports() -> list[str]:
    """PC の COM ポート（Arduino を探す画面の選択肢）"""
    try:
        from serial.tools import list_ports as lp
    except ImportError:
        return []
    return [p.device for p in sorted(lp.comports(), key=lambda p: p.device)]


class ArduinoClient:
    def __init__(self, port: str, *, timeout: float = DEFAULT_TIMEOUT, boot_wait: float = BOOT_WAIT):
        self.port = port
        self.timeout = timeout
        self.boot_wait = boot_wait
        self.idn = ""
        self._ser = None
        self._lock = threading.RLock()

    @property
    def connected(self) -> bool:
        return self._ser is not None

    def connect(self) -> str:
        """ポートを開いて *IDN? で確かめる。戻り値は IDN"""
        import serial

        self.close()
        try:
            if "://" in self.port:
                ser = serial.serial_for_url(self.port, baudrate=BAUDRATE, timeout=self.timeout)
            else:
                ser = serial.Serial(self.port, BAUDRATE, timeout=self.timeout)
        except (serial.SerialException, OSError, ValueError) as e:
            log.warning("Arduino 接続失敗 %s: %s", self.port, e)
            raise ArduinoConnectionError(CONNECT_ERROR_MESSAGE) from e
        self._ser = ser
        if self.boot_wait:
            time.sleep(self.boot_wait)
        try:
            ser.reset_input_buffer()
            idn = self.query("*IDN?")
        except ArduinoError:
            self.close()
            raise
        if not idn.startswith(IDN_PREFIX):
            self.close()
            raise ArduinoConnectionError(f"BQCycler のスケッチが書き込まれた Arduino ではありません（応答: {idn!r}）")
        self.idn = idn
        log.info("Arduino 接続 %s: %s", self.port, idn)
        return idn

    def reconnect(self) -> str:
        return self.connect()

    def close(self) -> None:
        with self._lock:
            ser, self._ser = self._ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:  # noqa: BLE001
                pass

    def query(self, command: str, timeout: float | None = None) -> str:
        """1 行送って 1 行受け取る。timeout: 応答を待つ時間 [s]（省略時は接続のときの値）"""
        import serial

        with self._lock:
            ser = self._ser
            if ser is None:
                raise ArduinoConnectionError("Arduino に接続していません")
            try:
                ser.write((command + "\n").encode("ascii"))
                if timeout is None:
                    line = ser.readline()
                else:
                    ser.timeout = timeout
                    try:
                        line = ser.readline()
                    finally:
                        ser.timeout = self.timeout
            except (serial.SerialException, OSError) as e:
                self.close()
                raise ArduinoConnectionError(f"Arduino との通信が途切れました（{command}）: {e}") from e
        if not line.endswith(b"\n"):
            raise ArduinoConnectionError(f"Arduino から応答がありません（{command}）")
        return line.decode("ascii", errors="replace").strip()

    def set_charge(self, on: bool) -> None:
        """BQ51013B の給電を許可（ON）／停止（OFF）し、読み戻して確かめる"""
        reply = self.query(f"CHG {'ON' if on else 'OFF'}")
        if reply != "OK":
            raise ArduinoError(f"給電の切り替えに失敗しました（応答: {reply!r}）")
        if self.charge_state() != on:
            raise ArduinoError("給電の状態が切り替わりません")
        log.info("給電 %s", "ON" if on else "OFF")

    def charge_state(self) -> bool:
        reply = self.query("CHG?")
        if reply not in ("ON", "OFF"):
            raise ArduinoError(f"給電の状態の応答が不正です: {reply!r}")
        return reply == "ON"

    def read_gauge(self) -> GaugeReading:
        return parse_reading(self.query("READ?"))

    def read_config(self) -> GaugeConfig:
        """BQ27426 の設定（設計容量など）を読む（スケッチ 1.7 以降）"""
        return parse_config(self.query("CFG?", timeout=CONFIG_TIMEOUT))

    def write_config(self, design_capacity: int, design_energy: int, terminate_voltage: int,
                     taper_rate: int, chem: str | None = None, taper_voltage: int | None = None,
                     charge_term_voltage: int | None = None) -> GaugeConfig:
        """BQ27426 に設定を書き、読み戻した設定を返す（スケッチ 1.7 以降。chem（Chem ID）はスケッチ 1.8 以降、
        taper_voltage・charge_term_voltage [mV] はスケッチ 1.9 以降で、chem と一緒に渡す）"""
        if (taper_voltage is None) != (charge_term_voltage is None) or (taper_voltage is not None and chem is None):
            raise ArduinoError("テーパー電圧と充電終了電圧は、ケミストリと一緒に 2 つとも指定してください")
        if chem is not None and chem not in CHEM_PROFILES:
            raise ArduinoError(f"ケミストリプロファイルの Chem ID が正しくありません（{chem}）")
        for value, (lo, hi), name in ((design_capacity, DESIGN_CAPACITY_RANGE, "設計容量"),
                                      (design_energy, DESIGN_ENERGY_RANGE, "設計エネルギー"),
                                      (terminate_voltage, TERMINATE_VOLTAGE_RANGE, "終止電圧"),
                                      (taper_rate, TAPER_RATE_RANGE, "Taper Rate")):
            if not lo <= value <= hi:
                raise ArduinoError(f"{name}が範囲外です（{value}、{lo}〜{hi}）")
        if taper_voltage is not None:
            for value, (lo, hi), name in ((taper_voltage, TAPER_VOLTAGE_RANGE, "テーパー電圧"),
                                          (charge_term_voltage, CHARGE_TERM_VOLTAGE_RANGE, "充電終了電圧")):
                if not lo <= value <= hi:
                    raise ArduinoError(f"{name}が範囲外です（{value} mV、{lo}〜{hi} mV）")
        command = f"CFG {design_capacity},{design_energy},{terminate_voltage},{taper_rate}"
        if chem is not None:
            command += f",{chem}"
        if taper_voltage is not None:
            command += f",{taper_voltage},{charge_term_voltage}"
        reply = self.query(command, timeout=CONFIG_TIMEOUT)
        if reply != "OK":
            raise _config_error(reply)
        log.info("BQ27426 の設定を書きました: 設計容量 %d mAh・設計エネルギー %d mWh・終止電圧 %d mV・Taper Rate %d・"
                 "Chem ID %s・Taper Voltage %s・V at Chg Term %s", design_capacity, design_energy, terminate_voltage,
                 taper_rate, chem or "（変えない）", taper_voltage or "（変えない）", charge_term_voltage or "（変えない）")
        return self.read_config()

    def read_learned(self) -> LearnedData:
        """BQ27426 が学習した値（Qmax・Update Status・Ra テーブル）を読む（スケッチ 1.11 以降）"""
        return parse_learned(self.query("LRN?", timeout=CONFIG_TIMEOUT))

    def write_learned(self, data: LearnedData) -> LearnedData:
        """学習した値を書き戻し、読み戻した値を返す（スケッチ 1.11 以降）"""
        data.validate()
        reply = self.query(data.command(), timeout=CONFIG_TIMEOUT)
        if reply != "OK":
            raise _learned_error(reply)
        log.info("BQ27426 に学習値を書き戻しました: Qmax %d・Update Status 0x%02X・Ra %s",
                 data.qmax, data.update_status, "/".join(map(str, data.ra)))
        return self.read_learned()

    def charge_off_safely(self) -> bool:
        """給電を止める（止められなかったら False。ログに残す）"""
        try:
            self.set_charge(False)
            return True
        except ArduinoError as e:
            log.error("給電を止められませんでした: %s", e)
            try:
                self.reconnect()
                self.set_charge(False)
                return True
            except ArduinoError:
                return False

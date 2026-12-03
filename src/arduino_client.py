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


def parse_reading(text: str) -> GaugeReading:
    """'V=4061,I=512,SOC=85,SOH=97,RM=1800,FCC=2100,T=2981' を GaugeReading にする"""
    t = text.strip()
    if t.upper().startswith("ERR"):
        raise GaugeError(f"BQ27426 を読めません: {t[3:].strip() or '理由不明'}")
    try:
        d = dict(part.split("=", 1) for part in t.split(","))
        soh = int(d["SOH"]) if "SOH" in d else -1
        return GaugeReading(voltage=int(d["V"]) / 1000, current_ma=float(int(d["I"])), soc=int(d["SOC"]),
                            remaining=int(d["RM"]), full=int(d["FCC"]), temperature=round(int(d["T"]) / 10 - 273.15, 1),
                            soh=soh if 0 <= soh <= 100 else None,
                            resets=int(d["RST"]) if "RST" in d else None)
    except (KeyError, ValueError) as e:
        raise ArduinoError(f"Arduino の応答が不正です: {text!r}") from e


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

    def query(self, command: str) -> str:
        """1 行送って 1 行受け取る"""
        import serial

        with self._lock:
            ser = self._ser
            if ser is None:
                raise ArduinoConnectionError("Arduino に接続していません")
            try:
                ser.write((command + "\n").encode("ascii"))
                line = ser.readline()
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

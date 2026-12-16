"""Arduino（BQCycler スケッチ）のシミュレータ（TCP サーバ）

実機なしで SDL_CycleLogger の動作確認・自動テストをするためのもの。アプリのポートに
"socket://127.0.0.1:<ポート>" を入れて接続する。SDL シミュレータ（fake_sdl.FakeSDL）を渡すと同じ電池を共有し、
給電 ON で電池が充電され（定電流 → 満充電が近づくと電流が減る → 終止電流で止まる）、
BQ27426 の電流は 充電電流 − SDL の放電電流 になる。

    python tools/fake_arduino.py                 # 127.0.0.1:5026、SDL シミュレータ（127.0.0.1:5025）も一緒に起動
    python tools/fake_arduino.py --speed 120     # 時間を 120 倍速で進める
"""

from __future__ import annotations

import argparse
import socket
import threading
import time

from fake_sdl import FakeSDL, ocv

IDN = "BQCYCLER,1.11"
# BQ27426 の学習値（LRN?・LRN）の初期値（模擬。実機の初期値とは限らない）
DEFAULT_LEARNED = {"QMAX": 1000, "US": 0x00, "RA": [102, 102, 99, 107, 72, 59, 62, 63, 53, 47, 60, 70, 140, 222, 344]}


class FakeArduino:
    def __init__(self, host: str = "127.0.0.1", port: int = 5026, *, sdl: FakeSDL | None = None,
                 charge_ma: float = 1000.0, term_ma: float = 20.0, cv_soc: float = 0.85, resistance: float = 0.05,
                 standby_ma: float = 0.0):
        self.host = host
        self.port = port
        self.sdl = sdl or FakeSDL(port=0)
        self.charge_ma = charge_ma    # 定電流で充電する電流
        self.term_ma = term_ma        # この電流まで下がったら充電を止める（BQ25616 の終止電流）
        self.cv_soc = cv_soc          # この SOC から電流が減り始める（定電圧の区間）
        self.resistance = resistance
        self.standby_ma = standby_ma  # 回路の自己消費（BQ27426 から見て放電の向き）
        self.charge_enabled = False
        self.terminated = False       # 充電が終止電流で止まった（給電を OFF→ON にするまで止まったまま）
        self.gauge_error = "NACK_ADDR"  # gauge_ok が False のときの ERR I2C の理由
        self.gauge_ok = True          # False にすると READ? に ERR を返す（BQ27426 の配線不良の模擬）
        self.stuck_charge = False     # True にすると給電を止めても充電電流が流れる（EN が効かない故障の模擬）
        self.charge_dead = False      # True にすると給電 ON でも充電されない（EN・コイル・配線の不良の模擬）
        self.load_bypass = False      # True にすると BQ27426 が SDL の放電電流を見ない（SDL を電池寄りにつないだ模擬）
        self.temperature_c = 25.0     # BQ27426 の温度 [℃]
        self.soh = 97                 # BQ27426 の SOH [%]（-1 はまだ求めていない）
        self.resets = 0               # BQ27426 のリセットを見た回数（READ? の RST）
        self.fc_enabled = True        # False にすると満充電（FC）を立てない（BQ27426 が満充電を判断しない場合の模擬）
        self.send_flags = True        # False にすると READ? に FLG を付けない（古いスケッチの模擬）
        # BQ27426 の設定（CFG?・CFG）。初期値は BQ27426 の初期値。電源の入り直しで初期値に戻ったことを itpor で表す
        self.config = {"DC": 1340, "DE": 4960, "TV": 3200, "TR": 100}
        self.sealed = True
        self.itpor = True
        self.chem = "3230"            # ケミストリプロファイルの Chem ID（初期値 4.35 V 用）
        self.chem_data = {"TAPV": 4100, "VCHG": 4190}  # Chem Data の Taper Voltage・V at Chg Term [mV]
        self.config_error = ""        # "UNSEAL" などにすると CFG がその段階で失敗する
        self.learned = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULT_LEARNED.items()}
        self.learn_supported = True   # False にすると LRN? に ERR UNKNOWN（スケッチ 1.10 以前の模擬）
        self.silent = False
        self.commands: list[str] = []
        self._lock = threading.Lock()
        self._last = time.monotonic()
        self._server: socket.socket | None = None
        self._clients: list[socket.socket] = []
        self._running = False

    # ---- 電池 ----
    @property
    def soc(self) -> float:
        s = self.sdl
        return s.remaining_mah / s.capacity_mah

    def _charge_current(self) -> float:
        """いまの充電電流 [mA]（給電 OFF・充電終了なら 0）"""
        if not (self.charge_enabled or self.stuck_charge) or self.terminated or (self.charge_dead and not self.stuck_charge):
            return 0.0
        soc = self.soc
        if soc < self.cv_soc or self.cv_soc >= 1.0:
            return self.charge_ma
        return self.charge_ma * max(1.0 - soc, 0.0) / (1.0 - self.cv_soc)

    def _advance(self) -> None:
        s = self.sdl
        with s._lock:
            s._advance()
            now = time.monotonic()
            dt = (now - self._last) * s.speed
            self._last = now
            i = self._charge_current()
            if i and i < self.term_ma:
                self.terminated = True
                i = 0.0
            s.remaining_mah = min(s.capacity_mah, s.remaining_mah + (i - self.standby_ma) * dt / 3600)

    def reading(self) -> str:
        self._advance()
        s = self.sdl
        with s._lock:
            load_ma = 0.0 if self.load_bypass else s._actual_current() * 1000
            charge = self._charge_current()
            current = charge - load_ma - self.standby_ma
            voltage = ocv(self.soc) + current / 1000 * self.resistance
            remaining = s.remaining_mah
            full = s.capacity_mah
        return (f"V={round(voltage * 1000)},I={round(current)},SOC={round(self.soc * 100)},SOH={self.soh},"
                f"RM={round(remaining)},FCC={round(full)},T={round((self.temperature_c + 273.15) * 10)},"
                f"RST={self.resets}" + (f",FLG={self.flags(current):X},SOHW={self.soh_word():X}" if self.send_flags else ""))

    def soh_word(self) -> int:
        """StateOfHealth() の 2 バイト（上位 = 状態 3（求めた）、下位 = SOH。まだなら 0）"""
        return 0 if self.soh < 0 else 0x0300 | self.soh

    def flags(self, current_ma: float) -> int:
        """BQ27426 の Flags（BAT_DET は常に 1、FC は充電が終止電流で止まった／ほぼ満充電、DSG は放電中）"""
        f = 0x0008
        if self.fc_enabled and (self.terminated or self.soc >= 0.999):
            f |= 0x0200
        if current_ma < 0:
            f |= 0x0001
        if self.itpor:
            f |= 0x0020
        return f

    # ---- 命令 ----
    def handle(self, line: str) -> str:
        cmd = line.strip().upper()
        with self._lock:
            self.commands.append(cmd)
        if cmd == "*IDN?":
            return IDN
        if cmd in ("CHG ON", "CHG OFF"):
            self._advance()
            on = cmd.endswith("ON")
            if on and not self.charge_enabled:
                self.terminated = False  # 給電をやり直すと充電も始まり直す
            self.charge_enabled = on
            return "OK"
        if cmd == "CHG?":
            return "ON" if self.charge_enabled else "OFF"
        if cmd == "READ?":
            return self.reading() if self.gauge_ok else f"ERR I2C {self.gauge_error} 0x04"
        if cmd == "I2C?":
            return "I2C 0x55" if self.gauge_ok else "I2C NONE"
        if cmd == "CFG?":
            if not self.gauge_ok:
                return "ERR CFG STATUS"
            c = self.config
            return (f"CFG DC={c['DC']},DE={c['DE']},TV={c['TV']},TR={c['TR']},SEALED={int(self.sealed)},"
                    f"TAPV={self.chem_data['TAPV']},VCHG={self.chem_data['VCHG']},CHEM={self.chem},ITPOR={int(self.itpor)}")
        if cmd.startswith("CFG "):
            return self._write_config(cmd[4:])
        if cmd == "LRN?" and self.learn_supported:
            if not self.gauge_ok:
                return "ERR LRN STATUS"
            lr = self.learned
            return f"LRN QMAX={lr['QMAX']},US={lr['US']:X},RA=" + "/".join(str(v) for v in lr["RA"])
        if cmd.startswith("LRN ") and self.learn_supported:
            return self._write_learned(cmd[4:])
        return "ERR UNKNOWN"

    def _write_learned(self, args: str) -> str:
        try:
            q, us, ra = args.split(",")
            qmax, status, values = int(q), int(us, 16), [int(v) for v in ra.split("/")]
        except ValueError:
            return "ERR LRN FORMAT"
        if len(values) != 15:
            return "ERR LRN FORMAT"
        if not (1 <= qmax <= 32767 and 0 <= status <= 0xFF and all(0 <= v <= 32767 for v in values)):
            return "ERR LRN RANGE"
        if not self.gauge_ok:
            return "ERR LRN STATUS"
        if self.config_error:
            return f"ERR LRN {self.config_error}"
        self.learned = {"QMAX": qmax, "US": status, "RA": values}
        self.itpor = False  # 設定モードを抜けるソフトリセットで ITPOR は 0 になる
        return "OK"

    def _write_config(self, args: str) -> str:
        parts = args.split(",")
        volts = None
        if len(parts) == 7:
            try:
                volts = (int(parts.pop(5)), int(parts.pop(5)))
            except ValueError:
                return "ERR CFG FORMAT"
            if not (3000 <= volts[0] <= 4500 and 3500 <= volts[1] <= 4500):
                return "ERR CFG RANGE"
        chem = parts.pop() if len(parts) == 5 else None
        try:
            dc, de, tv, tr = (int(x) for x in parts)
        except ValueError:
            return "ERR CFG FORMAT"
        if chem is not None and chem not in ("3230", "1202", "3142"):
            return "ERR CFG RANGE"
        if not (1 <= dc <= 32767 and 0 <= de <= 32767 and 2500 <= tv <= 3700 and 0 <= tr <= 2000):
            return "ERR CFG RANGE"
        if not self.gauge_ok:
            return "ERR CFG STATUS"
        if self.config_error:
            return f"ERR CFG {self.config_error}"
        if chem is not None and chem != self.chem:
            self.chem = chem
            self.chem_data = {"TAPV": 4100, "VCHG": 4190}  # ケミストリを切り替えると Chem Data は初期値に戻る
        if volts is not None:
            self.chem_data = {"TAPV": volts[0], "VCHG": volts[1]}
        self.config = {"DC": dc, "DE": de, "TV": tv, "TR": tr}
        self.itpor = False  # 設定モードを抜けるソフトリセットで ITPOR は 0 になる
        return "OK"

    def power_cycle_gauge(self) -> None:
        """BQ27426 の電源を入れ直す（設定が初期値に戻り、ITPOR が 1 になる）"""
        self.config = {"DC": 1340, "DE": 4960, "TV": 3200, "TR": 100}
        self.chem = "3230"
        self.chem_data = {"TAPV": 4100, "VCHG": 4190}
        self.learned = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULT_LEARNED.items()}
        self.itpor = True

    # ---- サーバ ----
    def start(self) -> "FakeArduino":
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.host, self.port))
        srv.listen(4)
        self.port = srv.getsockname()[1]
        self._server = srv
        self._running = True
        threading.Thread(target=self._accept_loop, name="fake-arduino", daemon=True).start()
        return self

    @property
    def url(self) -> str:
        return f"socket://{self.host}:{self.port}"

    def stop(self) -> None:
        self._running = False
        if self._server is not None:
            try:
                self._server.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._server.close()
            self._server = None
        for c in list(self._clients):
            try:
                c.close()
            except OSError:
                pass
        self._clients.clear()

    def _accept_loop(self) -> None:
        while self._running:
            try:
                conn, _ = self._server.accept()
            except OSError:
                break
            self._clients.append(conn)
            threading.Thread(target=self._client_loop, args=(conn,), daemon=True).start()

    def _client_loop(self, conn: socket.socket) -> None:
        buf = b""
        try:
            while True:
                data = conn.recv(1024)
                if not data:
                    break
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    reply = self.handle(line.decode("ascii", errors="replace"))
                    if not self.silent:
                        conn.sendall((reply + "\n").encode("ascii"))
        except OSError:
            pass
        finally:
            if conn in self._clients:
                self._clients.remove(conn)
            try:
                conn.close()
            except OSError:
                pass


def main() -> None:
    ap = argparse.ArgumentParser(description="Arduino（BQCycler）シミュレータ。SDL シミュレータも一緒に起動する")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5026, help="Arduino のポート（既定 5026）")
    ap.add_argument("--sdl-port", type=int, default=5025, help="SDL シミュレータのポート（既定 5025）")
    ap.add_argument("--speed", type=float, default=1.0, help="時間の倍速（既定 1）")
    ap.add_argument("--soc", type=float, default=0.3, help="開始時の充電状態 0〜1（既定 0.3）")
    ap.add_argument("--capacity", type=float, default=3000.0, help="電池容量 mAh（既定 3000）")
    args = ap.parse_args()
    sdl = FakeSDL(args.host, args.sdl_port, speed=args.speed, soc=args.soc, capacity_mah=args.capacity,
                  noise=0.001).start()
    fake = FakeArduino(args.host, args.port, sdl=sdl).start()
    print(f"SDL シミュレータ: {args.host}:{sdl.port}  Arduino シミュレータ: {fake.url}（{args.speed:g} 倍速）")
    print("Ctrl+C で終了")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        fake.stop()
        sdl.stop()


if __name__ == "__main__":
    main()

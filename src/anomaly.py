"""SDL_CycleLogger の異常検知（長時間の無人運転で危険な状態を見つけたら、試験を止めて知らせる）

測定 1 回ごとに check() を呼ぶ。異常なら内容の文言を返す（呼び出し側が負荷 OFF・給電 OFF にして止める）。
ノイズで止まらないよう、電流・電圧・温度の異常は連続 consecutive 回で異常とする。電流の異常は、充電と放電を
切り替えた直後の grace_s 秒は見ない（BQ27426 の平均電流は 1 秒ごとにならした値で、切り替え直後は前の電流が残るため）。

    区間   見るもの
    放電   給電を止めているのに充電電流が流れている：BQ27426 の電流 + SDL の放電電流 > 充電もれの許容
    充電   負荷を OFF にしているのに放電電流が流れている：SDL の電流 > 負荷もれの許容、または BQ27426 が放電を示す
    休止   給電も負荷も止めているのに、充電電流（BQ27426 > 充電もれの許容）か放電電流（SDL > 負荷もれの許容）が流れている
    両方   電圧が上限以上になった（SDL・BQ27426 の高いほう）／BQ27426 の温度が上限以上になった／
           BQ27426 を読めない状態が gauge_lost 回続いた（通信の途絶）
Arduino の給電の状態（CHG?）が指示と違うことは cycle_session.py で確かめる（通信が要るため）。
"""

from __future__ import annotations

from dataclasses import dataclass

from arduino_client import GaugeReading

PHASE_CHARGE = "充電"
PHASE_DISCHARGE = "放電"
PHASE_REST = "休止"


@dataclass(frozen=True)
class AnomalyLimits:
    max_voltage: float = 4.30       # 電圧の上限 [V]
    max_temp: float = 50.0          # BQ27426 の温度の上限 [℃]
    leak_charge_ma: float = 50.0    # 給電を止めているときに流れてよい充電電流 [mA]（＋放電電流の 5%）
    leak_load_a: float = 0.02       # 負荷を OFF にしているときに流れてよい放電電流 [A]
    consecutive: int = 3            # 電流・電圧・温度の異常がこの回数続いたら止める
    grace_s: float = 10.0           # 充電と放電を切り替えてから電流を見始めるまで [s]
    gauge_lost: int = 5             # BQ27426 を読めない状態がこの回数続いたら止める


class AnomalyDetector:
    def __init__(self, limits: AnomalyLimits, discharge_current: float):
        self.limits = limits
        self.discharge_current = discharge_current  # 放電電流の設定 [A]
        self._counts: dict[str, int] = {}

    def charge_leak_tolerance_ma(self) -> float:
        """放電中の「BQ27426 の電流 + SDL の放電電流」の許容（ゲージと SDL の測り方の差を見込む）"""
        return self.limits.leak_charge_ma + 0.05 * self.discharge_current * 1000

    def check(self, phase: str | None, since_phase_s: float, sdl_voltage: float | None, sdl_current: float | None,
              gauge: GaugeReading | None, gauge_failures: int) -> str | None:
        """異常なら内容の文言、なければ None"""
        lim = self.limits
        if gauge_failures >= lim.gauge_lost:
            return (f"BQ27426 から値を読めない状態が {gauge_failures} 回続きました（通信が途絶えました）。"
                    "Arduino と BQ27426 の配線を確認してください")
        found: dict[str, str] = {}
        volts = [v for v in (sdl_voltage, gauge.voltage if gauge else None) if v is not None]
        if volts and max(volts) >= lim.max_voltage:
            found["voltage"] = f"電圧が上限 {lim.max_voltage:.2f} V 以上になりました（{max(volts):.3f} V）"
        if gauge is not None and gauge.temperature >= lim.max_temp:
            found["temp"] = f"BQ27426 の温度が上限 {lim.max_temp:g} ℃ 以上になりました（{gauge.temperature:.1f} ℃）"
        if since_phase_s >= lim.grace_s:
            if phase == PHASE_DISCHARGE and gauge is not None and sdl_current is not None:
                extra = gauge.current_ma + sdl_current * 1000  # 給電が止まっていれば 0 付近
                if extra > self.charge_leak_tolerance_ma():
                    found["charge_leak"] = (f"給電を止めているのに充電電流が流れています（BQ27426 {gauge.current_ma:+.0f} mA、"
                                            f"SDL の放電 {sdl_current * 1000:.0f} mA、差 {extra:+.0f} mA）。"
                                            "BQ51013B の EN1/EN2 と送電器を確認してください")
            if phase == PHASE_CHARGE:
                if sdl_current is not None and sdl_current > lim.leak_load_a:
                    found["load_leak"] = (f"負荷を OFF にしているのに放電電流が流れています（SDL {sdl_current:.3f} A）。"
                                          "SDL の状態と配線を確認してください")
                elif gauge is not None and gauge.current_ma < -lim.leak_charge_ma:
                    found["load_leak"] = (f"負荷を OFF にしているのに電池から放電しています（BQ27426 "
                                          f"{gauge.current_ma:+.0f} mA）。SDL と回路の配線を確認してください")
            if phase == PHASE_REST:
                if gauge is not None and gauge.current_ma > lim.leak_charge_ma:
                    found["charge_leak"] = (f"休止中（給電停止）なのに充電電流が流れています（BQ27426 {gauge.current_ma:+.0f} mA）。"
                                            "BQ51013B の EN1/EN2 と送電器を確認してください")
                if sdl_current is not None and sdl_current > lim.leak_load_a:
                    found["load_leak"] = (f"休止中（負荷 OFF）なのに放電電流が流れています（SDL {sdl_current:.3f} A）。"
                                          "SDL の状態と配線を確認してください")
        for key in list(self._counts):
            if key not in found:
                self._counts[key] = 0
        for key, text in found.items():
            self._counts[key] = self._counts.get(key, 0) + 1
            if self._counts[key] >= lim.consecutive:
                return text
        return None

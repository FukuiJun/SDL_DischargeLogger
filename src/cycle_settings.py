"""SDL_CycleLogger の設定ファイル（sdl_cycle_settings.json。exe と同じフォルダ）

保存する項目: SDL の IP・ポート、Arduino の COM ポート、保存先、放電電流、終止電圧、充電完了の電流と時間、
充電の上限時間、サイクル数、開始（充電から・放電から）、切替の休止、最後に充電、異常検知の電圧・温度の上限、取得周期（1・2・5・10 秒のどれか）、測定中継続表示、測定終了音。
メーカー・満充電電圧・型番・番号・備考は保存しない（SDL_DischargeLogger と同じ）。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, fields
from pathlib import Path

import paths
from settings import CURRENT_RANGE, CUTOFF_RANGE, DEFAULT_HOST, DEFAULT_PORT, PORT_RANGE

log = logging.getLogger("sdl.cycle.settings")

SETTINGS_FILE = "sdl_cycle_settings.json"
CHARGE_DONE_MA_RANGE = (0.0, 1000.0)
CHARGE_DONE_S_RANGE = (0.0, 3600.0)
CHARGE_MAX_H_RANGE = (0.1, 24.0)
CYCLES_RANGE = (1, 100)
MAX_VOLTAGE_RANGE = (3.0, 5.0)   # 異常検知：電圧の上限 [V]
MAX_TEMP_RANGE = (20.0, 90.0)    # 異常検知：BQ27426 の温度の上限 [℃]
REST_RANGE = (0.0, 3600.0)        # 充電と放電を切り替えるあいだの休止 [s]
START_CHOICES = ("充電", "放電")   # 充電から始めるか、放電から始めるか
INTERVAL_PRESETS = (1.0, 2.0, 5.0, 10.0)  # 取得周期は この中から選ぶ [s]（BQ27426 は約 1 秒ごとに値を更新する）


@dataclass
class CycleSettings:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    arduino_port: str = ""
    folder: str = ""
    current: float = 0.400
    cutoff: float = 3.500
    interval: float = 1.0
    charge_done_ma: float = 10.0
    charge_done_s: float = 60.0
    charge_max_h: float = 2.0
    cycles: int = 3
    final_charge: bool = True
    rest_s: float = 20.0
    start_with: str = "充電"
    max_voltage: float = 4.30
    max_temp: float = 50.0
    keep_awake: bool = True
    sound: bool = True


def settings_path() -> Path:
    return paths.app_dir() / SETTINGS_FILE


def _in_range(value, lo, hi) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and lo <= value <= hi


def load(path: Path | None = None) -> CycleSettings:
    path = path or settings_path()
    s = CycleSettings(folder=str(paths.app_dir()))
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return s
    except (OSError, ValueError) as e:
        log.warning("設定ファイルを読めません（既定値を使います）%s: %s", path, e)
        return s
    if not isinstance(data, dict):
        return s
    for name in ("host", "arduino_port"):
        if isinstance(data.get(name), str) and data[name].strip():
            setattr(s, name, data[name].strip())
    if isinstance(data.get("port"), int) and _in_range(data["port"], *PORT_RANGE):
        s.port = data["port"]
    if isinstance(data.get("folder"), str) and data["folder"] and Path(data["folder"]).is_dir():
        s.folder = data["folder"]
    if _in_range(data.get("interval"), 0, 60) and data["interval"] in INTERVAL_PRESETS:  # true などは 1 とみなさない
        s.interval = float(data["interval"])
    for name, rng in (("current", CURRENT_RANGE), ("cutoff", CUTOFF_RANGE),
                      ("charge_done_ma", CHARGE_DONE_MA_RANGE), ("charge_done_s", CHARGE_DONE_S_RANGE),
                      ("charge_max_h", CHARGE_MAX_H_RANGE), ("max_voltage", MAX_VOLTAGE_RANGE),
                      ("max_temp", MAX_TEMP_RANGE), ("rest_s", REST_RANGE)):
        if _in_range(data.get(name), *rng):
            setattr(s, name, float(data[name]))
    if data.get("start_with") in START_CHOICES:
        s.start_with = data["start_with"]
    if isinstance(data.get("cycles"), int) and _in_range(data["cycles"], *CYCLES_RANGE):
        s.cycles = data["cycles"]
    for name in ("final_charge", "keep_awake", "sound"):
        if isinstance(data.get(name), bool):
            setattr(s, name, data[name])
    return s


def save(s: CycleSettings, path: Path | None = None) -> bool:
    path = path or settings_path()
    data = {f.name: getattr(s, f.name) for f in fields(CycleSettings)}
    try:
        tmp = Path(path).with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
        return True
    except OSError as e:
        log.warning("設定ファイルを保存できません %s: %s", path, e)
        return False

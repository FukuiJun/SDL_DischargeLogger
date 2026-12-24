"""BQ27426 の学習値（Qmax・Update Status・Ra テーブル）と設定を、電池の型番ごとに保存する

BQ27426 は設定も学習した値も RAM に持っていて、電源が切れる（電池を外す）と初期値に戻る（Flags の ITPOR が 1）。
SDL_CycleLogger は試験中に学習値を定期的に読んでここへ保存し、初期値に戻ったら［BQ27426 設定］から書き戻す。

保存先: <アプリのフォルダ>/bq27426_learned/<型番>.json（型番がないときは "_型番なし.json"）
    {"model": "NCR18650B", "entries": [{"saved_at": "2026/12/16 10:23:45", "number": "3", "source": "サイクル",
      "qmax": 1050, "update_status": 3, "ra": [15 個], "config": {"dc": 1100, ...}}, ...]}
entries は古い順で、新しいものから MAX_ENTRIES 件まで残す。前回と同じ値なら追加しない。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import arduino_client as ac

log = logging.getLogger("sdl.learned")

FOLDER_NAME = "bq27426_learned"
MAX_ENTRIES = 100
NO_MODEL = "_型番なし"
SOURCE_CYCLE = "サイクル"   # 試験中に自動で保存した
SOURCE_MANUAL = "手動"      # ［BQ27426 設定］の［学習値を保存］


def config_dict(cfg: ac.GaugeConfig) -> dict:
    return {"dc": cfg.design_capacity, "de": cfg.design_energy, "tv": cfg.terminate_voltage, "tr": cfg.taper_rate,
            "chem": cfg.chem, "tapv": cfg.taper_voltage, "vchg": cfg.charge_term_voltage}


@dataclass(frozen=True)
class LearnedEntry:
    saved_at: str
    model: str
    number: str
    source: str
    learned: ac.LearnedData
    config: dict = field(default_factory=dict)  # 保存したときの設定（config_dict の形）

    def to_json(self) -> dict:
        return {"saved_at": self.saved_at, "number": self.number, "source": self.source,
                "qmax": self.learned.qmax, "update_status": self.learned.update_status,
                "ra": list(self.learned.ra), "config": dict(self.config)}

    @classmethod
    def from_json(cls, model: str, d: dict) -> "LearnedEntry":
        learned = ac.LearnedData(qmax=int(d["qmax"]), update_status=int(d["update_status"]),
                                 ra=tuple(int(v) for v in d["ra"]))
        learned.validate()
        return cls(saved_at=str(d.get("saved_at", "")), model=model, number=str(d.get("number", "")),
                   source=str(d.get("source", "")), learned=learned, config=dict(d.get("config") or {}))

    def same_values(self, learned: ac.LearnedData, config: dict) -> bool:
        return self.learned == learned and self.config == config


def file_stem(model: str) -> str:
    """型番 → ファイル名（Windows で使えない文字は _ に）"""
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", model.strip()).strip(" .")
    return name or NO_MODEL


class LearnedStore:
    def __init__(self, folder: Path):
        self.folder = Path(folder)

    def path_for(self, model: str) -> Path:
        return self.folder / f"{file_stem(model)}.json"

    def entries(self, model: str) -> list[LearnedEntry]:
        """保存した学習値（古い順）。ファイルがない・壊れているときは空"""
        path = self.path_for(model)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as e:
            log.warning("学習値のファイルを読めません %s: %s", path, e)
            return []
        out = []
        for d in data.get("entries", []):
            try:
                out.append(LearnedEntry.from_json(model.strip(), d))
            except (KeyError, TypeError, ValueError, ac.ArduinoError) as e:
                log.warning("学習値のファイルに読めない記録があります %s: %s", path, e)
        return out

    def latest(self, model: str) -> LearnedEntry | None:
        entries = self.entries(model)
        return entries[-1] if entries else None

    def add(self, model: str, number: str, config: ac.GaugeConfig, learned: ac.LearnedData,
            source: str) -> LearnedEntry | None:
        """保存する。前回と同じ値なら保存せず None"""
        learned.validate()
        model = model.strip()
        cfg = config_dict(config)
        entries = self.entries(model)
        if entries and entries[-1].same_values(learned, cfg):
            return None
        entry = LearnedEntry(saved_at=time.strftime("%Y/%m/%d %H:%M:%S"), model=model, number=number.strip(),
                             source=source, learned=learned, config=cfg)
        entries = (entries + [entry])[-MAX_ENTRIES:]
        path = self.path_for(model)
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"model": model, "entries": [e.to_json() for e in entries]},
                                  ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
        log.info("BQ27426 の学習値を保存しました（型番 %s・%s）: Qmax %d・Update Status 0x%02X",
                 model or NO_MODEL, source, learned.qmax, learned.update_status)
        return entry


def default_store() -> LearnedStore:
    import paths
    return LearnedStore(paths.app_dir() / FOLDER_NAME)


def restore(client, entry: LearnedEntry) -> tuple[ac.GaugeConfig, ac.LearnedData]:
    """保存した設定と学習値を BQ27426 に書き戻す（設定 → 学習値の順。ケミストリの切り替えで学習値が初期値に戻るため）。
    読み戻した (設定, 学習値) を返す"""
    c = entry.config
    if c.get("dc") is not None:
        chem = c.get("chem")
        volts = (c.get("tapv"), c.get("vchg")) if chem and c.get("tapv") is not None else (None, None)
        client.write_config(int(c["dc"]), int(c["de"]), int(c["tv"]), int(c["tr"]), chem, *volts)
    learned = client.write_learned(entry.learned)
    return client.read_config(), learned

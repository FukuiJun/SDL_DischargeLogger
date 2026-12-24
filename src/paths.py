"""ファイルの置き場所"""

from __future__ import annotations

import os
import sys
from pathlib import Path

SETTINGS_FILE = "sdl_logger_settings.json"
LOG_FILE = "sdl_logger.log"


def app_dir() -> Path:
    """設定ファイル・ログを置くフォルダ（exe と同じフォルダ）。

    開発時（python で直接実行）は sdl_discharge_logger フォルダ。環境変数 SDL_LOGGER_APP_DIR で変更可。
    """
    override = os.environ.get("SDL_LOGGER_APP_DIR")
    if override:
        return Path(override)
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def resource_dir() -> Path:
    """exe に同梱したファイル（アイコンなど）の置き場所。開発時はリポジトリの直下"""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parents[1]


# アプリごとのアイコン: 名前 → (ico, PNG の接頭辞)。"app" は SDL_DischargeLogger、"cycle" は SDL_CycleLogger
ICONS = {"app": ("app.ico", "icon_"), "cycle": ("cycle.ico", "cycle_icon_")}
ICON_PNG_SIZES = (256, 48, 32, 16)


def icon_ico(app: str = "app") -> Path:
    return resource_dir() / "assets" / ICONS[app][0]


def icon_pngs(app: str = "app") -> list[Path]:
    """ウィンドウのアイコン用 PNG（大きい順）"""
    return [resource_dir() / "assets" / f"{ICONS[app][1]}{n}.png" for n in ICON_PNG_SIZES]


def settings_path() -> Path:
    return app_dir() / SETTINGS_FILE


def log_path() -> Path:
    return app_dir() / LOG_FILE


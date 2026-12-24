"""PyInstaller で exe を作る（build.bat から呼ぶ）

フォルダ形式（--onedir）で dist/SDL_DischargeLogger/ と dist/SDL_CycleLogger/ を作る。
中身はそれぞれ <名前>.exe と _internal フォルダ。
exe 1 つの形（--onefile）は起動のたびに中身を一時フォルダへ展開し、ウイルス対策ソフトの検査も毎回かかって
起動が遅くなるため使わない。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import PyInstaller.__main__

ROOT = Path(__file__).resolve().parent
EXE_NAME = "SDL_DischargeLogger"
# (exe の名前, エントリポイント, 入れないモジュール, アイコン (ico, PNG の接頭辞))。
# SDL_DischargeLogger はシリアル通信を使わない。アイコンは src/paths.py の ICONS と同じ名前にする
APPS = [(EXE_NAME, "main.py", ["serial"], ("app.ico", "icon_")),
        ("SDL_CycleLogger", "cycle_main.py", [], ("cycle.ico", "cycle_icon_"))]
EXCLUDES = ["PyQt5", "PyQt6", "PySide2", "PySide6", "wx", "gi", "IPython", "jupyter", "notebook",
            "pytest", "scipy", "pandas", "sphinx"]


def build(name: str, entry: str, excludes: list[str], icon: tuple[str, str]) -> None:
    ico, prefix = icon
    ext = ".exe" if sys.platform == "win32" else ""
    dist = ROOT / "dist"
    args = [
        str(ROOT / "src" / entry),
        "--onedir", "--windowed", "--noconfirm", "--clean",
        "--name", name,
        "--icon", str(ROOT / "assets" / ico),
        "--paths", str(ROOT / "src"),
        "--distpath", str(dist),
        "--workpath", str(ROOT / "build"),
        "--specpath", str(ROOT / "build"),
    ]
    # ウィンドウのアイコン用（exe の中の assets フォルダに入れる）
    for asset in [ico] + [f"{prefix}{n}.png" for n in (16, 32, 48, 256)]:
        args += ["--add-data", f"{ROOT / 'assets' / asset}{os.pathsep}assets"]
    for mod in EXCLUDES + excludes:
        args += ["--exclude-module", mod]
    PyInstaller.__main__.run(args)

    folder = dist / name
    target = folder / f"{name}{ext}"
    size = sum(f.stat().st_size for f in folder.rglob("*") if f.is_file())
    print(f"作成しました: {target}（フォルダ全体 {size / 1024 / 1024:.1f} MB。フォルダごと配布する）")


def main() -> int:
    for name, entry, excludes, icon in APPS:
        build(name, entry, excludes, icon)
    return 0


if __name__ == "__main__":
    sys.exit(main())

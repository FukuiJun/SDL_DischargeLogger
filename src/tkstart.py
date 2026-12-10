"""tk.Tk() を作る（両方の exe で使う）

exe を「ソ」「表」「能」などを含む名前のフォルダに置くと、Tcl が同梱のライブラリ（_internal\\_tcl_data）を
見つけられず `Can't find a usable init.tcl` で起動できないことがある。これらの文字は Shift_JIS で 2 バイト目が
「\\」（0x5C）になり、Tcl の中でパスが壊れるため（例: ソ = 0x83 0x5C）。日本語以外の Windows では日本語のフォルダ名
そのものが同じ失敗になることもある。

そのときは（exe のときだけ）、同梱の Tcl/Tk のライブラリを英数字だけのパスのフォルダへコピーし、
TCL_LIBRARY・TK_LIBRARY をそこに向けて作り直す。それでも失敗したら、フォルダを移すよう Windows のメッセージで知らせる。
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
from pathlib import Path

log = logging.getLogger("sdl.tkstart")

TCL_DIRS = ("_tcl_data", "_tk_data", "tcl8")  # PyInstaller が同梱する Tcl/Tk のライブラリ（tcl8 は無いこともある）
DONE_MARK = ".copied"
FOLDER_HINT = ("このアプリを置いたフォルダの名前に「ソ」「表」「能」「十」「予」などの文字が入っていると、"
               "起動できないことがあります。\n英数字だけの名前のフォルダ（例 C:\\Tools）に移してから起動してください。")


def is_ascii(path) -> bool:
    try:
        str(path).encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def fallback_dirs(version: str) -> list[Path]:
    """Tcl/Tk のライブラリをコピーする先の候補（英数字だけのパス）"""
    roots = [os.environ.get("LOCALAPPDATA"), os.environ.get("PUBLIC"), os.environ.get("ProgramData")]
    if sys.platform == "win32":  # 環境変数が無いときの最後の候補（Windows 以外では相対パスになるので入れない）
        roots.append(r"C:\ProgramData")
    seen, out = set(), []
    for root in roots:
        if not root:
            continue
        d = Path(root) / "SDL_Logger" / f"tcl-{version}"
        if is_ascii(d) and str(d) not in seen:
            seen.add(str(d))
            out.append(d)
    return out


def copy_tcl(base: Path, dest: Path) -> None:
    """同梱の Tcl/Tk のライブラリを dest へコピーする（版ごとに 1 回。済んでいれば何もしない）"""
    if (dest / DONE_MARK).exists():
        return
    if not (base / "_tcl_data").is_dir():
        raise OSError(f"同梱の Tcl のライブラリがありません: {base / '_tcl_data'}")
    dest.mkdir(parents=True, exist_ok=True)
    for name in TCL_DIRS:
        if (base / name).is_dir():
            shutil.copytree(base / name, dest / name, dirs_exist_ok=True)
    (dest / DONE_MARK).write_text("ok", encoding="ascii")


def show_error(title: str, text: str) -> None:
    """Tk が使えないときのエラー表示（Windows のメッセージボックス）"""
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)  # MB_ICONERROR
            return
        except Exception:  # noqa: BLE001
            pass
    print(f"{title}: {text}", file=sys.stderr)


def create_root(title: str, version: str, tk_factory=None):
    """tk.Tk() を返す。作れなかったら知らせて None を返す（呼び出し側は終了する）"""
    import tkinter as tk

    factory = tk_factory or tk.Tk
    try:
        return factory()
    except tk.TclError as e:
        frozen = getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS")
        if "init.tcl" not in str(e) and "tk.tcl" not in str(e):
            raise
        log.warning("Tcl を初期化できません（フォルダ名の文字が原因の可能性）: %s", e)
        if not frozen:
            raise
        first = e
    base = Path(sys._MEIPASS)
    for dest in fallback_dirs(version):
        try:
            copy_tcl(base, dest)
            os.environ["TCL_LIBRARY"] = str(dest / "_tcl_data")
            os.environ["TK_LIBRARY"] = str(dest / "_tk_data")
            root = factory()
        except (OSError, tk.TclError) as e:
            log.warning("Tcl のライブラリを %s から読めません: %s", dest, e)
            continue
        log.info("Tcl のライブラリを %s にコピーして起動しました（exe のフォルダ: %s）", dest, Path(sys.executable).parent)
        return root
    log.error("起動できません: %s", first)
    show_error(title, f"起動できません。\n\n{FOLDER_HINT}\n\n（{str(first).splitlines()[0]}）")
    return None

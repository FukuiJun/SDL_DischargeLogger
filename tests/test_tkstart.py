"""tkstart：フォルダ名の文字で Tcl を初期化できないとき、ライブラリを英数字のパスにコピーして作り直す"""

import os
import sys
import tkinter as tk

import pytest

import tkstart


@pytest.fixture
def frozen_exe(tmp_path, monkeypatch):
    """exe（PyInstaller）として動いているふりをする。同梱のライブラリを置いた _MEIPASS を作る"""
    meipass = tmp_path / "自作ソフト" / "_internal"
    for name in ("_tcl_data", "_tk_data"):
        (meipass / name).mkdir(parents=True)
        (meipass / name / "init.tcl").write_text("# test", encoding="ascii")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    local = tmp_path / "local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.delenv("PUBLIC", raising=False)
    monkeypatch.delenv("ProgramData", raising=False)
    monkeypatch.delenv("TCL_LIBRARY", raising=False)
    monkeypatch.delenv("TK_LIBRARY", raising=False)
    # コピー先はテスト用の一時フォルダだけ（リポジトリの中にファイルを作らない）
    monkeypatch.setattr(tkstart, "fallback_dirs", lambda version: [local / "SDL_Logger" / f"tcl-{version}"])
    return local


def test_retries_with_copied_library(frozen_exe):
    calls = []

    def factory():
        calls.append(os.environ.get("TCL_LIBRARY"))
        if len(calls) == 1:
            raise tk.TclError("Can't find a usable init.tcl in the following directories: ...")
        return "root"

    if not tkstart.is_ascii(frozen_exe):
        pytest.skip("一時フォルダのパスが英数字だけでない")
    assert tkstart.create_root("App", "9.9.9", tk_factory=factory) == "root"
    dest = frozen_exe / "SDL_Logger" / "tcl-9.9.9"
    assert calls == [None, str(dest / "_tcl_data")]
    assert os.environ["TK_LIBRARY"] == str(dest / "_tk_data")
    assert (dest / "_tcl_data" / "init.tcl").exists() and (dest / tkstart.DONE_MARK).exists()


def test_gives_up_with_message(frozen_exe, monkeypatch):
    shown = []
    monkeypatch.setattr(tkstart, "show_error", lambda title, text: shown.append(text))

    def factory():
        raise tk.TclError("Can't find a usable init.tcl")

    assert tkstart.create_root("App", "9.9.9", tk_factory=factory) is None
    assert shown and "「ソ」" in shown[0] and "英数字だけ" in shown[0]


def test_other_errors_are_raised(frozen_exe):
    def factory():
        raise tk.TclError("no display name and no $DISPLAY environment variable")

    with pytest.raises(tk.TclError, match="no display"):
        tkstart.create_root("App", "9.9.9", tk_factory=factory)


def test_fallback_dirs_are_ascii(monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\山田\AppData\Local")
    monkeypatch.setenv("PUBLIC", r"C:\Users\Public")
    monkeypatch.delenv("ProgramData", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    dirs = tkstart.fallback_dirs("1.0.0")
    assert all(tkstart.is_ascii(d) for d in dirs) and "Public" in str(dirs[0])

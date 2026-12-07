"""SDL_CycleLogger（充電と放電をくり返すサイクル試験）エントリポイント（GUI）

SDL1020X-E（放電）と Arduino（BQ51013B の給電 ON/OFF・BQ27426 の読み出し）を PC から制御する。
SDL_DischargeLogger と部品（SDL 通信・CSV・グラフ・画面）を共有する。
"""

from __future__ import annotations

import atexit
import logging
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import applog  # noqa: E402
import main as discharge_main  # noqa: E402
import paths  # noqa: E402

LOG_FILE = "sdl_cycle_logger.log"
log = logging.getLogger("sdl.cycle.main")


def main() -> int:
    applog.setup(paths.app_dir() / LOG_FILE)
    log.info("起動 SDL_CycleLogger %s", discharge_main.VERSION)
    sys.excepthook = discharge_main._excepthook
    threading.excepthook = discharge_main._thread_excepthook
    atexit.register(discharge_main._emergency_off)
    if sys.platform == "win32":
        discharge_main.enable_dpi_awareness()
        try:
            import ctypes

            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SDLCycleLogger")
        except Exception:  # noqa: BLE001
            pass

    from tkinter import messagebox

    import cycle_gui
    import tkstart

    root = tkstart.create_root(cycle_gui.APP_TITLE, discharge_main.VERSION)
    if root is None:  # フォルダ名の文字などで Tcl を初期化できない（知らせてある）
        return 1
    try:
        cycle_gui.CycleApp(root)
        root.mainloop()
    except BaseException as e:
        log.critical("想定外のエラーで終了します", exc_info=True)
        try:
            messagebox.showerror(cycle_gui.APP_TITLE, f"想定外のエラーで終了します:\n{e}")
        except Exception:  # noqa: BLE001
            pass
        return 1
    finally:
        discharge_main._emergency_off()
    return 0


if __name__ == "__main__":
    sys.exit(main())

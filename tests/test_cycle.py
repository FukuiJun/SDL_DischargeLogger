"""SDL_CycleLogger（充電と放電のサイクル試験）：Arduino 通信・サイクルの進行・保存・設定・画面"""

import csv
import sys
import time

import pytest

import arduino_client
import cycle_plotting
import cycle_settings
from arduino_client import ArduinoClient, ArduinoConnectionError, GaugeError
from cycle_session import CycleConditions, CycleSession
from fake_arduino import FakeArduino
from sdl_client import SDLClient


@pytest.fixture
def bench(fake):
    """SDL シミュレータ（fake）と電池を共有する Arduino シミュレータ（速く進める）"""
    fake.speed = 2000
    fake.remaining_mah = fake.capacity_mah * 0.5
    ard = FakeArduino(port=0, sdl=fake, term_ma=50).start()
    yield fake, ard
    ard.stop()


def clients(sdl_fake, ard):
    sdl = SDLClient("127.0.0.1", sdl_fake.port)
    sdl.connect()
    a = ArduinoClient(ard.url, boot_wait=0)
    a.connect()
    return sdl, a


def cond(**kw):
    base = dict(model="NCR18650B", current=1.0, cutoff=3.0, interval=0.1,
                charge_done_ma=10, charge_done_s=0.3, charge_max_h=1.0, cycles=2, final_charge=True, von=2.9,
                number="7", rest_s=0)
    base.update(kw)
    return CycleConditions(**base)


def read_csv(path):
    return list(csv.reader(path.read_text(encoding="utf-8-sig").splitlines()))


# ---- Arduino ----
def test_parse_reading():
    r = arduino_client.parse_reading("V=4061,I=-512,SOC=85,RM=1800,FCC=2100,T=2981")
    assert (r.voltage, r.current_ma, r.soc, r.remaining, r.full) == (4.061, -512, 85, 1800, 2100)
    assert r.temperature == pytest.approx(24.95, abs=0.06)  # 0.1 K → ℃（小数 1 桁）
    assert r.soh is None  # SOH のない古いスケッチ（1.0）の応答
    assert arduino_client.parse_reading("V=4061,I=-512,SOC=85,SOH=97,RM=1800,FCC=2100,T=2981").soh == 97
    assert arduino_client.parse_reading("V=4061,I=-512,SOC=85,SOH=-1,RM=1800,FCC=2100,T=2981").soh is None
    r = arduino_client.parse_reading("V=4061,I=-512,SOC=85,SOH=97,RM=1800,FCC=2100,T=2981,RST=2,FLG=28")
    assert r.resets == 2 and r.soh == 97 and r.flags == 0x28 and not r.full_charge  # スケッチ 1.5 以降
    assert arduino_client.parse_reading("V=4100,I=30,SOC=100,SOH=97,RM=1800,FCC=2100,T=2981,RST=0,FLG=208").full_charge
    assert arduino_client.parse_reading("V=4061,I=-512,SOC=85,RM=1800,FCC=2100,T=2981").flags is None
    r = arduino_client.parse_reading("V=4061,I=-512,SOC=85,SOH=-1,RM=1800,FCC=2100,T=2981,RST=0,FLG=8,SOHW=50")
    assert r.soh == 0x50 and r.soh_raw == 0x50  # 状態 0 でも下位バイトの SOH を使う（実機の BQ27426 がこう返す）
    r = arduino_client.parse_reading("V=4061,I=-512,SOC=85,SOH=-1,RM=1800,FCC=2100,T=2981,RST=0,FLG=8,SOHW=0")
    assert r.soh is None and r.soh_raw == 0  # 下位バイトも 0 なら、まだ
    assert arduino_client.parse_reading("V=4061,I=-512,SOC=85,SOH=-1,RM=1800,FCC=2100,T=2981,FLG=8,SOHW=NA").soh_raw is None
    assert arduino_client.parse_reading("V=4061,I=-512,SOC=85,RM=1800,FCC=2100,T=2981").resets is None
    with pytest.raises(GaugeError):
        arduino_client.parse_reading("ERR I2C")
    with pytest.raises(arduino_client.ArduinoError):
        arduino_client.parse_reading("V=abc")


def test_arduino_client_with_simulator(bench):
    _, ard = bench
    a = ArduinoClient(ard.url, boot_wait=0)
    assert a.connect().startswith("BQCYCLER")
    assert a.charge_state() is False  # 起動直後は給電停止
    a.set_charge(True)
    assert ard.charge_enabled and a.charge_state() is True
    assert a.read_gauge().current_ma > 0  # 充電はプラス
    a.set_charge(False)
    assert not ard.charge_enabled
    ard.gauge_ok = False
    with pytest.raises(GaugeError):
        a.read_gauge()


def test_arduino_connect_errors():
    with pytest.raises(ArduinoConnectionError):
        ArduinoClient("socket://127.0.0.1:1", boot_wait=0).connect()


# ---- サイクルの進行 ----
def test_cycle_run_charge_discharge_and_final_charge(bench, tmp_path):
    """充電 → 放電 を 2 回、最後に充電。終わったら負荷 OFF・給電 OFF・Von を戻す。CSV に結果とデータ"""
    fake, ard = bench
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond(), note="メモ")
    s.start()
    assert s.base_name.endswith("_SDL_1000mA_3000mV_サイクル_no7") and s.run_dir.name.endswith("_3000mV_サイクル") and s.run_dir.parent == tmp_path / "NCR18650B"
    assert ard.charge_enabled and not fake.load_on and fake.von == 2.9
    phases = []
    end = time.monotonic() + 60
    while not s.finished and time.monotonic() < end:
        if not phases or phases[-1] != s.phase:
            phases.append(s.phase)
            if s.phase == "放電":
                assert fake.load_on and not ard.charge_enabled  # 放電中は給電を止める
        time.sleep(0.02)
    r = s.wait(5)
    assert r.end_reason == "完了"
    assert phases == ["充電", "放電", "充電", "放電", "充電"]
    assert not fake.load_on and not ard.charge_enabled and fake.von == 0.0
    assert [rec.cycle for rec in r.records] == [1, 2, 3]
    assert all(rec.charge_end == "満充電" for rec in r.records)  # BQ27426 の満充電（FC）で充電を終える
    assert all(rec.discharge_mah > 0 for rec in r.records[:2]) and r.records[2].discharge_mah is None
    assert len(s.markers()) == 4
    rows = read_csv(r.csv_path)
    d = {row[0]: row[1:] for row in rows if row}
    assert d["終了理由"] == ["完了"] and d["サイクル数"] == ["2"] and d["最後に充電"] == ["する"]
    assert d["Arduino"] == ["BQCYCLER,1.11"] and d["備考"] == ["メモ"]
    assert "メーカー" not in d and "満充電電圧[V]" not in d  # SDL_CycleLogger では選ばない
    i = rows.index(["サイクル結果"])
    assert rows[i + 1][:3] == ["サイクル", "充電時間[s]", "充電完了"]
    assert [row[0] for row in rows[i + 2:i + 5]] == ["1", "2", "最後の充電"]
    head = rows.index(["日時", "経過時間[s]", "サイクル", "区間", "電圧[V]", "電流[A]", "電力[W]", "放電容量[mAh]",
                       "電力量[Wh]", "ゲージ電圧[V]", "ゲージ電流[mA]", "SOC[%]", "SOH[%]", "残容量[mAh]",
                       "満充電容量[mAh]", "温度[℃]", "Flags", "満充電判定", "SOH生値"])
    data = rows[head + 1:]
    assert {row[3] for row in data} == {"充電", "放電"}
    assert {row[2] for row in data} == {"1", "2", "3"}
    charge = [row for row in data if row[3] == "充電"]
    assert float(charge[0][10]) > 0  # 充電中の BQ27426 の電流はプラス
    assert {row[18] for row in data} == {"0x0361"}  # SOH の生値（状態 3・97 %）
    assert {row[12] for row in data} == {"97"} and float(data[0][15]) == pytest.approx(25.0, abs=0.11)  # SOH・温度
    assert rows[i + 1][7:10] == ["放電後SOC[%]", "SOH[%]", "満充電容量[mAh]"] and rows[i + 2][8] == "97"
    assert r.png_path.exists() and not s.paths["partial"].exists()


def test_cycle_charge_time_limit_and_no_final_charge(bench, tmp_path):
    """充電電流が下がらなくても上限時間で放電へ。最後に充電しないなら放電で終わる"""
    fake, ard = bench
    ard.term_ma = 0  # 充電が止まらない電池
    ard.charge_ma = 1.0
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond(cycles=1, final_charge=False, charge_done_ma=0, charge_max_h=0.0002))
    s.start()
    r = s.wait(30)
    assert r.end_reason == "完了"
    assert [(x.cycle, x.charge_end) for x in r.records] == [(1, "時間")]
    assert r.records[0].discharge_mah is not None
    assert not ard.charge_enabled and not fake.load_on


def test_cycle_manual_stop_saves(bench, tmp_path):
    """［ON/OFF］で止めると負荷 OFF・給電 OFF にして、ここまでを保存する"""
    fake, ard = bench
    ard.term_ma = 0
    ard.charge_ma = 1.0
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond(charge_done_ma=0, charge_max_h=1))
    s.start()
    time.sleep(0.4)
    s.request_stop()
    r = s.wait(10)
    assert r.end_reason == "手動停止" and r.stopped_by_user
    assert r.records[0].charge_end == "中断"
    assert r.csv_path.exists() and not ard.charge_enabled
    again = s.save()  # もう一度保存すると _2
    assert again.csv_path.name.endswith("_2.csv")


def test_cycle_gauge_error_is_tolerated(bench, tmp_path):
    """BQ27426 を読めないあいだも記録は続ける（BQ27426 の列は空欄）"""
    fake, ard = bench
    ard.term_ma = 0
    ard.charge_ma = 1.0
    sdl, a = clients(fake, ard)
    # 通信の途絶（異常検知）で止まらないよう、途絶とみなす回数を大きくする（取得周期 0.1 秒だと 0.5 秒で 5 回になる）
    s = CycleSession(sdl, a, tmp_path, cond(charge_done_ma=0), anomaly_limits=AnomalyLimits(gauge_lost=1000))
    s.start()
    ard.gauge_ok = False
    time.sleep(0.6)
    assert s.running
    statuses = []
    while not s.events.empty():
        kind, payload = s.events.get()
        if kind == "status":
            statuses.append(payload)
    assert any("BQ27426 を読めません" in t for t in statuses)
    s.request_stop()
    r = s.wait(10)
    rows = read_csv(r.csv_path)
    assert any(len(row) == 19 and row[3] == "充電" and row[10] == "" and row[16] == "" and row[18] == "" for row in rows)


def test_cycle_charge_end_without_fc_waits_longer(bench, tmp_path):
    """FC が立たないときは完了電流以下が charge_fc_wait_s 続いたら終える（BQ27426 の判断を待つ）"""
    fake, ard = bench
    ard.fc_enabled = False
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond(cycles=1, final_charge=False, charge_fc_wait_s=1.5))
    s.start()
    r = s.wait(30)
    assert [x.charge_end for x in r.records] == ["電流"]
    assert r.records[0].charge_s >= 1.5
    rows = read_csv(r.csv_path)
    assert {row[17] for row in rows if len(row) == 19 and row[3] == "充電"} == {"0"}


def test_cycle_charge_end_old_sketch_uses_short_wait(bench, tmp_path):
    """Flags を返さない古いスケッチでは、これまでどおり完了電流以下 charge_done_s 秒で終える"""
    fake, ard = bench
    ard.send_flags = False
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond(cycles=1, final_charge=False, charge_fc_wait_s=600))
    s.start()
    r = s.wait(30)
    assert [x.charge_end for x in r.records] == ["電流"]


def test_nice_current_axis():
    assert cycle_plotting.nice_ceil(1798) == 2000
    assert cycle_plotting.current_ylim(0.4, [100]) == 500
    assert cycle_plotting.current_ylim(None, []) == 100


# ---- 設定 ----
def test_cycle_settings_roundtrip(app_dir, tmp_path):
    s = cycle_settings.load()
    assert (s.current, s.cutoff, s.charge_done_ma, s.charge_max_h, s.cycles, s.final_charge, s.rest_s, s.start_with) == \
        (0.4, 3.5, 10.0, 2.0, 3, True, 20.0, "充電")
    s.arduino_port, s.cycles, s.final_charge, s.folder = "COM7", 5, False, str(tmp_path)
    assert cycle_settings.save(s)
    assert (app_dir / "sdl_cycle_settings.json").exists()
    assert cycle_settings.load() == s
    (app_dir / "sdl_cycle_settings.json").write_text('{"interval": 0.5}', encoding="utf-8")
    assert cycle_settings.load().interval == 1.0  # 選択肢にない値は初期値（1 秒）
    (app_dir / "sdl_cycle_settings.json").write_text('{"interval": true}', encoding="utf-8")
    assert cycle_settings.load().interval == 1.0
    (app_dir / "sdl_cycle_settings.json").write_text('{"interval": 5}', encoding="utf-8")
    assert cycle_settings.load().interval == 5.0


# ---- 画面 ----
tk = pytest.importorskip("tkinter")


def _has_display():
    try:
        tk.Tk().destroy()
        return True
    except Exception:  # noqa: BLE001
        return False


needs_display = pytest.mark.skipif(not _has_display(), reason="ディスプレイが無いためスキップ")


def pump(root, cond_, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        root.update()
        if cond_():
            return True
        time.sleep(0.02)
    return False


def new_tk():
    """tk.Tk() を作る。GitHub Actions の Windows では init.tcl をときどき読めずに失敗するので、少し待って作り直す"""
    for attempt in range(5):
        try:
            return tk.Tk()
        except tk.TclError:
            if attempt == 4:
                raise
            time.sleep(0.5)
    raise AssertionError("unreachable")


@pytest.fixture
def cycle_app(monkeypatch):
    import cycle_gui

    calls = []
    for name in ("showinfo", "showwarning", "showerror", "askyesno"):
        monkeypatch.setattr(cycle_gui.messagebox, name, lambda *a, _n=name, **k: calls.append((_n, a)) or True)
    root = new_tk()
    app = cycle_gui.CycleApp(root)
    app.dialogs = calls
    yield app
    try:
        root.destroy()
    except tk.TclError:
        pass


@needs_display
def test_cycle_gui_uses_cycle_icon(monkeypatch):
    """SDL_CycleLogger のウィンドウ・タスクバーには CycleLogger 用のアイコン（cycle）を使う"""
    import cycle_gui
    import gui
    import paths

    asked = []
    for name in ("icon_ico", "icon_pngs"):
        orig = getattr(paths, name)
        monkeypatch.setattr(paths, name, lambda app="app", _o=orig: asked.append(app) or _o(app))
    root = new_tk()
    try:
        app = cycle_gui.CycleApp(root)
        if sys.platform == "win32":
            gui.App._apply_taskbar_icon(app)   # タスクバー用（_after_shown と同じ呼び方）
        assert asked and set(asked) == {"cycle"}
        if sys.platform != "win32":
            assert len(app._icon_images) == 4
    finally:
        root.destroy()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows だけ")
def test_cycle_taskbar_icon_is_set_on_windows(cycle_app):
    """CycleLogger でも、タスクバー（大）とタイトルバー（小）の両方にアイコンが設定される"""
    import winicon

    cycle_app.root.update()
    cycle_app._after_shown()
    assert cycle_app._win_icons is not None
    assert winicon.current(cycle_app.root) == cycle_app._win_icons


@needs_display
def test_cycle_gui_needs_both_connections(cycle_app, bench, tmp_path):
    """SDL と Arduino の両方につながるまで［ON/OFF］は押せない"""
    fake, ard = bench
    app = cycle_app
    assert app.state_label["text"] == "未接続（SDL・Arduino）" and not app.onoff_btn.enabled
    assert not hasattr(app, "maker_var") and not hasattr(app, "full_var")  # メーカー・満充電電圧は選ばない
    assert [c["text"] for c in app.chip_values][4] == "1 s"  # 5 つ目のチップは取得周期
    app.host_var.set("127.0.0.1")
    app.port_var.set(str(fake.port))
    app.on_connect_sdl()
    assert pump(app.root, lambda: app.sdl is not None)
    assert app.state_label["text"] == "未接続（Arduino）" and not app.onoff_btn.enabled
    app.ard_port_var.set(ard.url)
    app.on_connect_arduino()
    assert pump(app.root, lambda: app.arduino is not None)
    assert app.state_label["text"] == "待機中" and app.onoff_btn.enabled
    assert pump(app.root, lambda: app.values["soc"] is not None)  # 待機中も BQ27426 を読む
    texts = {k: app.value_labels[k]["text"] for k in ("soc", "soh", "temp")}
    units = {k: app.unit_labels[k]["text"] for k in ("soc", "soh", "temp")}
    assert texts["soh"] == "97" and texts["temp"] in ("25.0", "25.1") and texts["soc"].isdigit()
    assert units == {"soc": "%", "soh": "%", "temp": "℃"}  # 単位は小さい文字で別に出す
    ard.soh = -1  # BQ27426 がまだ SOH を求めていない
    assert pump(app.root, lambda: app.values["soh"] is None)
    gauge = app.value_fonts[1]
    gauge.fit(500)  # 狭い枠では、下段の 6 列の値が全部収まる大きさまで小さくする
    widths = {k: gauge.font.measure(n) + gauge.unit_font.measure(u)
              for k, (n, u) in __import__("cycle_gui").GAUGE_SAMPLES.items()}
    assert gauge.size < gauge.full and sum(widths.values()) <= 500
    assert widths["soc"] < widths["gi"]  # SOC・SOH の列は電流の列より狭い
    gauge.fit(2000)
    assert gauge.size == gauge.full
    assert app._plan_full == "保存予定: YYYYMMDD_HHMM_SDL_400mA_3500mV_サイクル.csv"


@needs_display
def test_cycle_gui_wiring_check(cycle_app, bench, monkeypatch):
    """［配線チェック］：両方つながると押せる。画面で開始すると全項目を確かめ、結果をメッセージ欄にも出す"""
    import wiring_check

    monkeypatch.setattr(wiring_check, "POLL", 0.05)
    fake, ard = bench
    app = cycle_app
    assert not app.wiring_btn.enabled
    app.host_var.set("127.0.0.1")
    app.port_var.set(str(fake.port))
    app.ard_port_var.set(ard.url)
    app.on_connect_sdl()
    app.on_connect_arduino()
    assert pump(app.root, lambda: app.ready and app.wiring_btn.enabled)
    ard.load_bypass = True  # SDL を BQ27426 のセンス抵抗の外につないだ配線ミス
    app.wiring_btn.invoke()
    dialog = app.wiring
    assert dialog is not None and not app.wiring_btn.enabled
    dialog.start_btn.invoke()
    assert pump(app.root, lambda: dialog.result is not None, timeout=60)
    status = {i.key: i.status for i in dialog.result.items}
    assert status["discharge"] == wiring_check.NG and status["charge"] == wiring_check.OK
    assert "NG 1 件" in app.message_var.get()
    assert not fake.load_on and not ard.charge_enabled
    dialog.close_btn.invoke()
    assert pump(app.root, lambda: app.wiring is None and app.wiring_btn.enabled)


@needs_display
def test_cycle_gui_golden_ratio(cycle_app):
    """SDL_CycleLogger の割り付けは黄金比：液晶 : 試験条件パネル（広げても保つ）、電圧グラフ : 電流グラフ"""
    import gui
    import theme

    app = cycle_app
    app.root.geometry("1280x800")
    side = app.note_text.master.master
    bezel = app.canvas.get_tk_widget().master.master

    def ratio() -> float:
        return bezel.winfo_width() / max(side.winfo_width(), 1)

    assert pump(app.root, lambda: abs(ratio() - theme.GOLDEN) < 0.02, timeout=3)
    # ウィンドウを広げたとき（CI の画面は小さくて実際には広げられないので、広がったという通知を送る）
    middle = side.master
    middle.event_generate("<Configure>", width=1560, height=600)
    assert int(side.cget("width")) == round(theme.golden_minor(1560 - gui.LCD_SIDE_GAP))  # 590
    middle.event_generate("<Configure>", width=600, height=600)
    assert int(side.cget("width")) == gui.SIDE_MIN  # 狭すぎるときは最小幅
    heights = [ax.get_position().height for ax in (app.plot.ax_v, app.plot.ax_i)]
    assert heights[0] / heights[1] == pytest.approx(theme.GOLDEN, rel=1e-3)
    assert [vf.full for vf in app.value_fonts] == [theme.NUM_L, theme.NUM_M]


def test_cycle_png_golden_ratio(tmp_path):
    """PNG も 電圧グラフ : 電流グラフ = 黄金比（SDL_DischargeLogger の PNG は 2 : 1 のまま）"""
    import theme

    fig = cycle_plotting.render_png(tmp_path / "c.png", [0, 1, 2], [4.0, 3.9, 3.8], [4.0, 3.9, 3.8],
                                    [-100, -100, -100], 3.0, 0.1, ["t"])
    ax_v, ax_i = fig.axes[:2]
    assert ax_v.get_position().height / ax_i.get_position().height == pytest.approx(theme.GOLDEN, rel=1e-3)


@needs_display
def test_cycle_gui_run_to_done(cycle_app, bench, tmp_path, monkeypatch):
    import cycle_session

    fake, ard = bench
    app = cycle_app
    app.host_var.set("127.0.0.1")
    app.port_var.set(str(fake.port))
    app.ard_port_var.set(ard.url)
    app.folder_var.set(str(tmp_path))
    app.on_connect_sdl()
    app.on_connect_arduino()
    assert pump(app.root, lambda: app.ready)
    app.current_var.set("1.000")
    app.cutoff_var.set("3.100")
    app.done_ma_var.set("10")
    monkeypatch.setattr(cycle_session, "CHARGE_DONE_S", 0.3)  # 充電完了の時間は 10 秒固定（テストでは短く）
    app.rest_var.set("0")
    app.cycles_var.set("1")
    app.interval_segment.radios[0].invoke()  # 1 秒
    app.final_charge_var.set(False)
    app.onoff_btn.invoke()
    assert pump(app.root, lambda: app.state == "running")
    assert app.phase_label["text"] == "充電" and app.load_label["text"] == "LOAD OFF"
    assert "1/1 サイクル" in app.state_label["text"]
    assert all(str(b.entry["state"]) == "disabled" for b in app.boxes)
    assert all(str(rb["state"]) == "disabled" for rb in app.interval_segment.radios)
    assert pump(app.root, lambda: app.phase_label["text"] == "放電", timeout=60)
    assert app.load_label["text"] == "LOAD ON"
    assert pump(app.root, lambda: app.state == "done", timeout=60)
    assert app.state_label["text"] == "完了"
    assert app.csv_btn.enabled and app.graph_btn.enabled
    assert "サイクル試験（放電 1 回）が終わりました" in app.message_var.get()
    assert app.result.csv_path.exists()


@needs_display
def test_cycle_gui_input_checks(cycle_app):
    import cycle_gui

    app = cycle_app
    app.cycles_var.set("0")
    with pytest.raises(cycle_gui.InputError, match="サイクル数は 1〜100"):
        app.read_conditions()
    app.cycles_var.set("3")
    app.max_h_var.set("0")
    with pytest.raises(cycle_gui.InputError, match="充電上限"):
        app.read_conditions()
    app.max_h_var.set("2")
    c = app.read_conditions()
    assert (c.charge_done_ma, c.charge_done_s, c.charge_max_h, c.cycles, c.von, c.interval) == (10, 10, 2, 3, 3.4, 1.0)
    assert (c.start_with, c.rest_s) == ("充電", 20.0)  # チェックなしは充電から
    app.discharge_first_var.set(True)
    app.rest_var.set("5")
    c = app.read_conditions()
    assert (c.start_with, c.rest_s, c.ends_with_final_charge) == ("放電", 5.0, False)
    app.rest_var.set("18000")  # 5 時間まで
    assert app.read_conditions().rest_s == 18000
    app.rest_var.set("18001")
    with pytest.raises(cycle_gui.InputError, match="0〜18000 秒.*最大 5 時間"):
        app.read_conditions()
    app.rest_var.set("5")
    app._refresh()
    assert str(app.final_charge_chk["state"]) == "disabled"  # 放電から始めると、最後の充電は使わない


@needs_display
def test_cycle_gui_interval_presets(cycle_app, app_dir):
    """取得周期は 1・2・5・10 秒から選ぶ（初期値 1 秒）。選んだ値は次回も使う"""
    import cycle_gui

    app = cycle_app
    assert [str(rb["text"]) for rb in app.interval_segment.radios] == ["1", "2", "5", "10"]
    assert app.interval_var.get() == "1"
    app.interval_segment.radios[2].invoke()
    assert app.read_conditions().interval == 5.0
    app.interval_var.set("0.2")  # 選択肢にない値は使わない
    with pytest.raises(cycle_gui.InputError, match="1・2・5・10 秒"):
        app.read_conditions()
    app.interval_segment.radios[3].invoke()
    app._remember_settings()
    assert app.settings.interval == 10.0


# ---- 異常検知 ----
from anomaly import AnomalyDetector, AnomalyLimits  # noqa: E402
from arduino_client import GaugeReading  # noqa: E402

FAST = AnomalyLimits(max_voltage=4.30, max_temp=50.0, consecutive=3, grace_s=0.3, gauge_lost=5)


def g(ma=0.0, v=3.8, temp=25.0):
    return GaugeReading(voltage=v, current_ma=ma, soc=50, remaining=1500, full=3000, temperature=temp)


def test_anomaly_detector_rules():
    d = AnomalyDetector(AnomalyLimits(), discharge_current=1.0)
    # 放電中：ゲージ −1000 mA と SDL 1 A は一致（異常なし）。給電が止まらず +600 mA 足されると異常（3 回続けて）
    assert d.check("放電", 20, 3.7, 1.0, g(-1000), 0) is None
    assert [d.check("放電", 20, 3.7, 1.0, g(-400), 0) for _ in range(3)][-1].startswith("給電を止めているのに充電電流")
    # 1 回だけの外れ値では止めない（連続 3 回）
    d = AnomalyDetector(AnomalyLimits(), 1.0)
    assert d.check("放電", 20, 3.7, 1.0, g(-400), 0) is None
    assert d.check("放電", 20, 3.7, 1.0, g(-1000), 0) is None
    assert d.check("放電", 20, 3.7, 1.0, g(-400), 0) is None
    # 切り替え直後（10 秒未満）は電流を見ない
    d = AnomalyDetector(AnomalyLimits(), 1.0)
    assert all(d.check("放電", 5, 3.7, 1.0, g(-400), 0) is None for _ in range(5))
    # 充電中：負荷 OFF なのに SDL に電流、または BQ27426 が放電を示す
    d = AnomalyDetector(AnomalyLimits(), 1.0)
    assert [d.check("充電", 20, 3.9, 0.1, g(500), 0) for _ in range(3)][-1].startswith("負荷を OFF にしているのに放電電流")
    d = AnomalyDetector(AnomalyLimits(), 1.0)
    assert [d.check("充電", 20, 3.9, 0.0, g(-200), 0) for _ in range(3)][-1].startswith("負荷を OFF にしているのに電池から放電")
    assert AnomalyDetector(AnomalyLimits(), 1.0).check("充電", 20, 3.9, 0.0, g(-3), 0) is None  # 自己消費程度は許す
    # 電圧・温度の上限（切り替え直後でも見る）
    d = AnomalyDetector(AnomalyLimits(), 1.0)
    assert [d.check("充電", 0, 4.35, 0.0, g(10, v=4.2), 0) for _ in range(3)][-1].startswith("電圧が上限 4.30 V")
    d = AnomalyDetector(AnomalyLimits(), 1.0)
    assert [d.check("放電", 0, 3.7, 1.0, g(-1000, temp=55), 0) for _ in range(3)][-1].startswith("BQ27426 の温度が上限 50")
    # ちょうど上限の値も異常（画面の「V 以上」「℃ 以上」）。少し下なら異常にしない
    d = AnomalyDetector(AnomalyLimits(), 1.0)
    assert [d.check("充電", 0, 4.30, 0.0, g(10, v=4.2), 0) for _ in range(3)][-1].startswith("電圧が上限 4.30 V 以上")
    d = AnomalyDetector(AnomalyLimits(), 1.0)
    assert [d.check("放電", 0, 3.7, 1.0, g(-1000, temp=50.0), 0) for _ in range(3)][-1].startswith("BQ27426 の温度が上限 50 ℃ 以上")
    d = AnomalyDetector(AnomalyLimits(), 1.0)
    assert [d.check("充電", 0, 4.29, 0.0, g(10, v=4.2, temp=49.9), 0) for _ in range(3)][-1] is None
    # BQ27426 との通信の途絶（5 回）
    d = AnomalyDetector(AnomalyLimits(), 1.0)
    assert d.check("充電", 0, 3.9, 0.0, None, 4) is None
    assert "通信が途絶えました" in d.check("充電", 0, 3.9, 0.0, None, 5)


def run_until_finished(s, timeout=30):
    end = time.monotonic() + timeout
    while not s.finished and time.monotonic() < end:
        time.sleep(0.02)
    return s.wait(5)


def test_anomaly_charge_current_after_charge_off(bench, tmp_path):
    """放電中に給電が止まらない（EN が効かない）→ 異常停止。負荷 OFF・給電 OFF にして CSV に異常の内容"""
    fake, ard = bench
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond(charge_done_ma=10, charge_done_s=0.2), anomaly_limits=FAST)
    s.start()
    end = time.monotonic() + 30
    while s.phase != "放電" and time.monotonic() < end:
        time.sleep(0.02)
    ard.cv_soc, ard.term_ma = 1.0, 0.0  # 満充電に近くても 1000 mA 流れ続ける
    ard.stuck_charge = True
    ard.terminated = False
    r = run_until_finished(s)
    assert r.end_reason == "異常停止" and r.anomaly.startswith("給電を止めているのに充電電流が流れています")
    assert not fake.load_on and not ard.charge_enabled and fake.von == 0.0
    d = {row[0]: row[1:] for row in read_csv(r.csv_path) if row}
    assert d["終了理由"] == ["異常停止"] and d["異常"][0].startswith("給電を止めているのに")
    assert any(line.startswith("異常: 給電を止めているのに") for line in s.title_lines())


def test_anomaly_load_current_while_charging(bench, tmp_path):
    """充電中（負荷 OFF）なのに電流が流れる → 異常停止"""
    fake, ard = bench
    ard.term_ma = 0
    ard.charge_ma = 1.0
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond(charge_done_ma=0, charge_done_s=100), anomaly_limits=FAST)
    s.start()
    fake.leak_current = 0.2
    r = run_until_finished(s)
    assert r.end_reason == "異常停止" and r.anomaly.startswith("負荷を OFF にしているのに放電電流が流れています")


def test_anomaly_gauge_lost(bench, tmp_path):
    """BQ27426 を読めない状態が 5 回続く → 異常停止（その前に 1 回目でお知らせ）"""
    fake, ard = bench
    ard.term_ma = 0
    ard.charge_ma = 1.0
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond(charge_done_ma=0), anomaly_limits=FAST)
    s.start()
    ard.gauge_ok = False
    r = run_until_finished(s)
    assert r.end_reason == "異常停止" and "通信が途絶えました" in r.anomaly
    assert not ard.charge_enabled


def test_anomaly_over_voltage_and_temperature(bench, tmp_path):
    fake, ard = bench
    ard.term_ma = 0
    ard.charge_ma = 1.0
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond(charge_done_ma=0), anomaly_limits=FAST)
    s.start()
    fake.voltage_override = 4.5
    r = run_until_finished(s)
    assert r.end_reason == "異常停止" and r.anomaly.startswith("電圧が上限 4.30 V 以上になりました")
    fake.voltage_override = None
    s = CycleSession(sdl, a, tmp_path, cond(charge_done_ma=0), anomaly_limits=FAST)
    s.start()
    ard.temperature_c = 60.0
    r = run_until_finished(s)
    assert r.end_reason == "異常停止" and r.anomaly.startswith("BQ27426 の温度が上限 50 ℃ 以上になりました")


def test_arduino_reset_is_recovered_once(bench, tmp_path):
    """充電中に Arduino の給電が OFF に戻っても（再起動など）、1 回目は指示し直して続ける"""
    fake, ard = bench
    ard.term_ma = 0
    ard.charge_ma = 1.0
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond(charge_done_ma=0), anomaly_limits=FAST)
    s.start()
    time.sleep(0.3)
    ard.charge_enabled = False
    time.sleep(0.6)
    assert s.running and ard.charge_enabled  # 指示し直した
    s.request_stop()
    assert s.wait(10).end_reason == "手動停止"


@needs_display
def test_cycle_gui_anomaly_stop_is_shown(cycle_app, bench, tmp_path):
    """BQ27426 との通信が途絶えたら異常停止：液晶に「異常停止」、エラーのダイアログ、警告の音"""
    import cycle_gui

    fake, ard = bench
    ard.term_ma = 0
    ard.charge_ma = 1.0
    app = cycle_app
    alarms = []
    app_notify = cycle_gui.notify
    orig = app_notify.start_alarm
    app_notify.start_alarm = lambda kind: alarms.append(kind) or orig(kind)
    try:
        app.host_var.set("127.0.0.1")
        app.port_var.set(str(fake.port))
        app.ard_port_var.set(ard.url)
        app.folder_var.set(str(tmp_path))
        app.on_connect_sdl()
        app.on_connect_arduino()
        assert pump(app.root, lambda: app.ready)
        app.done_ma_var.set("0")
        app.onoff_btn.invoke()
        assert pump(app.root, lambda: app.state == "running")
        ard.gauge_ok = False
        assert pump(app.root, lambda: app.state == "done", timeout=30)
        assert app.state_label["text"] == "● 異常停止中（負荷 OFF・給電停止を保持）"
        assert app.anomaly_lock and "通信が途絶えました" in app.anomaly_lock
        assert "異常を検知して止めました" in app.message_var.get()
        assert [n for n, args in app.dialogs if n == "showerror" and "通信が途絶えました" in args[1]] == ["showerror"]
        assert alarms == [app_notify.ALERT]  # 知らせるのは 1 回
        assert not ard.charge_enabled and not fake.load_on
        # 異常停止中は、負荷・給電が ON に戻っても OFF にし直す（知らせ直さない）
        ard.gauge_ok = True
        fake.load_on = True
        ard.charge_enabled = True
        assert pump(app.root, lambda: not fake.load_on and not ard.charge_enabled, timeout=10)
        assert pump(app.root, lambda: "OFF にし直しました" in app.message_var.get(), timeout=5)
        assert alarms == [app_notify.ALERT]
        # 再開するには確認がいる。「いいえ」なら異常停止中のまま
        monkey_answers = [False, True]
        cycle_gui.messagebox.askyesno = lambda *a, **k: app.dialogs.append(("askyesno", a)) or monkey_answers.pop(0)
        app.onoff_btn.invoke()
        assert app.anomaly_lock and app.state == "done"
        assert "通信が途絶えました" in app.dialogs[-1][1][1]
        app.onoff_btn.invoke()  # 「はい」で解除して開始
        assert app.anomaly_lock is None
        assert pump(app.root, lambda: app.state == "running")
        app.on_stop()
        assert pump(app.root, lambda: app.state == "done", timeout=20)
        assert app.anomaly_lock is None  # 手動停止は異常停止中にしない
    finally:
        app_notify.start_alarm = orig


@needs_display
def test_cycle_gui_idle_watch(cycle_app, bench):
    """試験していないときも、負荷 OFF なのに放電電流が流れたら知らせる"""
    fake, ard = bench
    app = cycle_app
    app.sound_var.set(False)
    app.host_var.set("127.0.0.1")
    app.port_var.set(str(fake.port))
    app.ard_port_var.set(ard.url)
    app.on_connect_sdl()
    app.on_connect_arduino()
    assert pump(app.root, lambda: app.ready)
    fake.leak_current = 0.1
    assert pump(app.root, lambda: app._idle_alert is not None, timeout=10)
    assert "待機中（負荷 OFF）なのに放電電流が流れています" in app.message_var.get()
    fake.leak_current = 0.0
    assert pump(app.root, lambda: app._idle_alert is None, timeout=10)


@needs_display
def test_cycle_gui_limits_input(cycle_app, app_dir):
    import cycle_gui

    app = cycle_app
    assert (app.max_v_var.get(), app.max_t_var.get()) == ("4.30", "50")
    c = app.read_conditions()
    assert (c.max_voltage, c.max_temp) == (4.30, 50.0)
    app.max_v_var.set("3.000")
    app.cutoff_var.set("3.000")
    with pytest.raises(cycle_gui.InputError, match="終止電圧より高く"):
        app.read_conditions()
    app.max_v_var.set("4.25")
    app.max_t_var.set("45")
    app._remember_settings()
    assert (app.settings.max_voltage, app.settings.max_temp) == (4.25, 45.0)


def test_cycle_logs_gauge_reset(bench, tmp_path, caplog):
    """BQ27426 のリセットの回数（スケッチ 1.5 の RST）が増えたらログとメッセージに残す"""
    fake, ard = bench
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond())
    s.start()
    time.sleep(0.4)
    ard.resets = 1
    time.sleep(0.4)
    s.request_stop()
    s.wait(10)
    assert any("BQ27426 がリセットされました（Arduino が起動してから 1 回）" in r.message for r in caplog.records)
    statuses = []
    while not s.events.empty():
        kind, payload = s.events.get()
        if kind == "status":
            statuses.append(payload)
    assert any("1 回目" in t for t in statuses)


def test_cycle_rest_between_phases(bench, tmp_path):
    """切替の休止：充電と放電のあいだに 給電 OFF・負荷 OFF で休止をはさむ（CSV の区間は「休止」）"""
    fake, ard = bench
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond(cycles=1, final_charge=False, rest_s=0.5))
    phases = []
    s.start()
    while not s.finished:
        if s.phase and (not phases or phases[-1] != s.phase):
            phases.append(s.phase)
            if s.phase == "休止":
                assert not fake.load_on and not ard.charge_enabled
        time.sleep(0.02)
    r = s.wait(10)
    assert r.end_reason == "完了"
    assert phases == ["充電", "休止", "放電"]
    rows = read_csv(r.csv_path)
    d = {row[0]: row[1:] for row in rows if row}
    assert d["休止[s]"] == ["0.5"] and d["開始"] == ["充電から"]
    assert any(len(row) > 3 and row[3] == "休止" for row in rows)


def test_cycle_start_with_discharge(bench, tmp_path):
    """放電から始める：1 サイクル = 放電 → 充電。最後に充電はしない（充電で終わるため）"""
    fake, ard = bench
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond(cycles=2, final_charge=True, start_with="放電", rest_s=0.2))
    phases = []
    s.start()
    assert fake.load_on and not ard.charge_enabled  # 放電から始まる
    while not s.finished:
        if s.phase and (not phases or phases[-1] != s.phase):
            phases.append(s.phase)
        time.sleep(0.02)
    r = s.wait(10)
    assert r.end_reason == "完了"
    assert phases == ["放電", "休止", "充電", "休止", "放電", "休止", "充電"]
    assert [rec.cycle for rec in r.records] == [1, 2]
    assert all(rec.discharge_mah and rec.charge_s is not None for rec in r.records)
    d = {row[0]: row[1:] for row in read_csv(r.csv_path) if row}
    assert d["開始"] == ["放電から"] and d["最後に充電"] == ["しない"]
    assert not fake.load_on and not ard.charge_enabled


def test_capacity_data_and_plot(bench, tmp_path):
    """容量・SOC：試験中の BQ27426 の残容量と SOC を記録し、サブウィンドウのグラフに描ける"""
    from matplotlib.figure import Figure

    fake, ard = bench
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond())
    s.start()
    time.sleep(0.5)
    s.request_stop()
    s.wait(10)
    t, rm, soc, soh = s.capacity_data()
    assert len(t) == len(rm) == len(soc) == len(soh) >= 2 and set(soh) == {97.0}
    assert all(0 <= x <= 100 for x in soc) and all(x > 0 for x in rm)
    plot = cycle_plotting.CapacityLcdPlot(Figure(figsize=(7, 3.6)))
    plot.update_capacity(t, rm, soc, full=3000, soh=soh)
    assert [v for _x, v in plot.soh_marks] == [97.0]  # SOH は変わらないので、初めて出た 1 点だけ数字にする
    assert plot.ax_v.get_ylim() == (0, 3500) and plot.ax_i.get_ylim() == (0, 100)
    assert plot.ax_v.get_title(loc="left") == "残容量 [mAh]" and plot.ax_i.get_title(loc="left") == "SOC [%]"


def test_soh_changes():
    """SOH の数字は、初めて出た点と値が変わった点だけ（nan は飛ばす）"""
    nan = float("nan")
    t = [0, 1, 2, 3, 4, 5, 6]
    soc = [50, 51, nan, 53, 54, 55, 56]
    soh = [nan, 92, 92, nan, 92, 91, 91]
    assert cycle_plotting.soh_changes(t, soc, soh) == [(1, 51, 92), (5, 55, 91)]


@needs_display
def test_cycle_gui_capacity_window(cycle_app, bench):
    """［容量・SOC］でサブウィンドウを開く。もう一度押すと同じウィンドウを前に出す。閉じられる"""
    fake, ard = bench
    app = cycle_app
    assert app.capacity_btn.enabled
    app.capacity_btn.invoke()
    w = app.capacity
    assert w is not None and w.exists()
    app.capacity_btn.invoke()
    assert app.capacity is w
    app.ard_port_var.set(ard.url)
    app.on_connect_arduino()
    assert pump(app.root, lambda: app.values.get("rm") is not None)  # 待機中も残容量を読む
    app._update_capacity(force=True)
    assert w.labels["rm"][0]["text"] != "---" and w.labels["soc"][0]["text"].isdigit()
    assert w.labels["soh"][0]["text"] == "97"
    w.close()
    assert app.capacity is None


def test_cycle_saves_learned_values(bench, tmp_path):
    """試験中、充電・放電・休止の区切りで BQ27426 の学習値を型番ごとに保存する（同じ値なら保存しない）"""
    import learned_store

    fake, ard = bench
    ard.itpor = False
    store = learned_store.LearnedStore(tmp_path / "lrn")
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond(cycles=1, final_charge=False, rest_s=0.3), learned=store)
    s.start()
    end = time.monotonic() + 30
    while s.phase != "放電" and time.monotonic() < end:
        time.sleep(0.02)
    ard.learned = {**ard.learned, "QMAX": 2950, "US": 3}  # 学習が進んだ
    r = s.wait(60)
    assert r.end_reason == "完了"
    entries = store.entries("NCR18650B")
    assert [e.learned.qmax for e in entries] == [1000, 2950]
    assert entries[-1].number == "7" and entries[-1].source == "サイクル" and entries[-1].config["dc"] == 1340
    assert s.learned_saved == 2


def test_cycle_does_not_save_reset_gauge(bench, tmp_path):
    """BQ27426 が初期値に戻っている（ITPOR）ときは保存せず、書き戻すよう知らせる"""
    import learned_store

    fake, ard = bench
    ard.itpor = True
    store = learned_store.LearnedStore(tmp_path / "lrn")
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond(cycles=1, final_charge=False), learned=store)
    s.start()
    r = s.wait(60)
    assert r.end_reason == "完了" and store.entries("NCR18650B") == []
    statuses = []
    while not s.events.empty():
        kind, payload = s.events.get()
        if kind == "status":
            statuses.append(payload)
    assert sum("初期値に戻っています" in t for t in statuses) == 1  # 1 回だけ知らせる


def test_cycle_learned_old_sketch(bench, tmp_path):
    """学習値に対応していないスケッチでも試験はふつうに進む（保存しない）"""
    import learned_store

    fake, ard = bench
    ard.itpor = False
    ard.learn_supported = False
    store = learned_store.LearnedStore(tmp_path / "lrn")
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond(cycles=1, final_charge=False), learned=store)
    s.start()
    r = s.wait(60)
    assert r.end_reason == "完了" and store.entries("NCR18650B") == []
    assert sum(c == "LRN?" for c in ard.commands) == 1  # 1 回で諦める


def test_title_lines_short(tmp_path):
    """画像タイトルは 型番・放電条件・終了電流・サイクル数 と 放電容量・終了理由 だけ（充電条件や休止は出さない）"""
    from cycle_session import CycleRecord, CycleResult
    s = CycleSession(None, None, tmp_path, cond(cycles=3, current=0.4, cutoff=3.4, model="Pa01", charge_done_ma=150))
    s.records = [CycleRecord(1, discharge_mah=956.8)]
    s.result = CycleResult("手動停止")
    assert s.title_lines("base") == ["base", "Pa01 / 放電 0.400 A → 3.400 V / 終了電流 150 mA / 3 サイクル",
                                     "放電容量: 956.8 mAh / 終了理由: 手動停止"]
    s.records = [CycleRecord(i, discharge_mah=1000.0 - i) for i in range(1, 9)]
    assert s.title_lines("base")[2] == "放電容量（8 回）: 最初 999.0 / 最後 992.0 mAh / 終了理由: 手動停止"


def test_png_title_shrinks_to_fit(tmp_path):
    """長いタイトルは文字を小さくして画像の幅に収める"""
    long = "長い名前" * 24
    fig = cycle_plotting.render_png(tmp_path / "c.png", [0, 1, 2], [4.0, 3.9, 3.8], [4.0, 3.9, 3.8],
                                    [-400, -400, -400], 3.0, 0.4, [long])
    title = fig._suptitle
    assert title.get_fontsize() < 15
    assert title.get_window_extent(fig.canvas.get_renderer()).width <= fig.bbox.width


def test_png_amounts(tmp_path):
    """条件で終えた充電・放電の区間の真ん中に、充電量（茶）・放電量（藍）を mAh で書く"""
    amounts = [(0, 8600, "放電", 956.8), (11600, 20000, "充電", 1003.2)]
    fig = cycle_plotting.render_png(tmp_path / "c.png", [0, 10000, 20000], [3.8, 3.6, 4.1], [3.8, 3.6, 4.1],
                                    [-400, 0, 400], 3.0, 0.4, ["t"], amounts=amounts)
    ax_v = fig.axes[0]
    texts = {t.get_text(): t for t in ax_v.texts}
    assert texts["957mAh"].get_color() == cycle_plotting.AMOUNT_COLORS["放電"]
    assert texts["1003mAh"].get_color() == cycle_plotting.AMOUNT_COLORS["充電"]
    assert abs(texts["957mAh"].get_position()[0] - 4300 / 3600) < 1e-9


def test_amounts_only_when_condition_reached(bench, tmp_path):
    """条件で終えた区間だけ amounts に入る（手動停止で途中の区間は入らない）"""
    fake, ard = bench
    sdl, a = clients(fake, ard)
    s = CycleSession(sdl, a, tmp_path, cond(cycles=1, final_charge=False))
    s.start()
    r = run_until_finished(s)
    assert r.end_reason == "完了"
    kinds = [k for _s, _e, k, _m in s.amounts()]
    assert kinds == ["充電", "放電"]
    for start, end, _k, mah in s.amounts():
        assert end > start and mah >= 0
    assert s.amounts()[1][3] == s.records[0].discharge_mah

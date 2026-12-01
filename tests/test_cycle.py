"""SDL_CycleLogger（充電と放電のサイクル試験）：Arduino 通信・サイクルの進行・保存・設定・画面"""

import csv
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
                number="7")
    base.update(kw)
    return CycleConditions(**base)


def read_csv(path):
    return list(csv.reader(path.read_text(encoding="utf-8-sig").splitlines()))


# ---- Arduino ----
def test_parse_reading():
    r = arduino_client.parse_reading("V=4061,I=-512,SOC=85,RM=1800,FCC=2100,T=2981")
    assert (r.voltage, r.current_ma, r.soc, r.remaining, r.full) == (4.061, -512, 85, 1800, 2100)
    assert r.temperature == pytest.approx(24.95, abs=0.06)  # 0.1 K → ℃（小数 1 桁）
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
    assert s.base_name.endswith("_SDL_1000mA_3000mV_サイクル_no7") and s.run_dir.name.endswith("_3000mV_サイクル")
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
    assert all(rec.charge_end == "電流" for rec in r.records)
    assert all(rec.discharge_mah > 0 for rec in r.records[:2]) and r.records[2].discharge_mah is None
    assert len(s.markers()) == 4
    rows = read_csv(r.csv_path)
    d = {row[0]: row[1:] for row in rows if row}
    assert d["終了理由"] == ["完了"] and d["サイクル数"] == ["2"] and d["最後に充電"] == ["する"]
    assert d["Arduino"] == ["BQCYCLER,1.0"] and d["備考"] == ["メモ"]
    assert "メーカー" not in d and "満充電電圧[V]" not in d  # SDL_CycleLogger では選ばない
    i = rows.index(["サイクル結果"])
    assert rows[i + 1][:3] == ["サイクル", "充電時間[s]", "充電完了"]
    assert [row[0] for row in rows[i + 2:i + 5]] == ["1", "2", "最後の充電"]
    head = rows.index(["日時", "経過時間[s]", "サイクル", "区間", "電圧[V]", "電流[A]", "電力[W]", "放電容量[mAh]",
                       "電力量[Wh]", "ゲージ電圧[V]", "ゲージ電流[mA]", "SOC[%]", "残容量[mAh]", "満充電容量[mAh]",
                       "温度[℃]"])
    data = rows[head + 1:]
    assert {row[3] for row in data} == {"充電", "放電"}
    assert {row[2] for row in data} == {"1", "2", "3"}
    charge = [row for row in data if row[3] == "充電"]
    assert float(charge[0][10]) > 0  # 充電中の BQ27426 の電流はプラス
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
    s = CycleSession(sdl, a, tmp_path, cond(charge_done_ma=0))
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
    assert any(len(row) == 15 and row[3] == "充電" and row[10] == "" for row in rows)


def test_nice_current_axis():
    assert cycle_plotting.nice_ceil(1798) == 2000
    assert cycle_plotting.current_ylim(0.4, [100]) == 500
    assert cycle_plotting.current_ylim(None, []) == 100


# ---- 設定 ----
def test_cycle_settings_roundtrip(app_dir, tmp_path):
    s = cycle_settings.load()
    assert (s.current, s.cutoff, s.charge_done_ma, s.charge_done_s, s.charge_max_h, s.cycles, s.final_charge) == \
        (0.4, 3.5, 10.0, 60.0, 2.0, 3, True)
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


@pytest.fixture
def cycle_app(monkeypatch):
    import cycle_gui

    calls = []
    for name in ("showinfo", "showwarning", "showerror", "askyesno"):
        monkeypatch.setattr(cycle_gui.messagebox, name, lambda *a, _n=name, **k: calls.append((_n, a)) or True)
    root = tk.Tk()
    app = cycle_gui.CycleApp(root)
    app.dialogs = calls
    yield app
    try:
        root.destroy()
    except tk.TclError:
        pass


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
    assert app._plan_full == "保存予定: YYYYMMDD_HHMM_SDL_400mA_3500mV_サイクル.csv"


@needs_display
def test_cycle_gui_run_to_done(cycle_app, bench, tmp_path):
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
    app.done_s_var.set("0.3")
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
    assert (c.charge_done_ma, c.charge_done_s, c.charge_max_h, c.cycles, c.von, c.interval) == (10, 60, 2, 3, 3.4, 1.0)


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

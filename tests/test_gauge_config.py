"""BQ27426 の設定（設計容量など）の読み書き：arduino_client・シミュレータ・画面"""

import time
import tkinter as tk

import pytest

import arduino_client as ac
from arduino_client import ArduinoClient, ArduinoError
from fake_arduino import FakeArduino
from gauge_config_dialog import InputError, parse_inputs


@pytest.fixture
def ard(fake):
    a = FakeArduino(port=0, sdl=fake).start()
    yield a
    a.stop()


@pytest.fixture
def client(ard):
    c = ArduinoClient(ard.url, boot_wait=0)
    c.connect()
    yield c
    c.close()


def test_parse_config():
    cfg = ac.parse_config("CFG DC=1340,DE=4960,TV=3200,TR=100,SEALED=1,ITPOR=1")
    assert (cfg.design_capacity, cfg.design_energy, cfg.terminate_voltage, cfg.taper_rate) == (1340, 4960, 3200, 100)
    assert cfg.sealed and cfg.itpor and cfg.taper_current == pytest.approx(134.0)
    assert ac.parse_config("CFG DC=1300,DE=4810,TV=3400,TR=118,SEALED=0,ITPOR=-1").itpor is None
    with pytest.raises(ArduinoError, match="スケッチ 1.7 以降"):
        ac.parse_config("ERR UNKNOWN")
    with pytest.raises(ArduinoError, match="ロックを解除できません"):
        ac.parse_config("ERR CFG UNSEAL")
    assert ac.taper_rate_for(1300, 110) == 118
    cfg = ac.parse_config("CFG DC=1100,DE=4070,TV=3400,TR=100,SEALED=1,CHEM=1202,ITPOR=0")
    assert cfg.chem == "1202" and cfg.itpor is False
    assert ac.parse_config("CFG DC=1100,DE=4070,TV=3400,TR=100,SEALED=1,CHEM=NA,ITPOR=0").chem is None
    cfg = ac.parse_config("CFG DC=1100,DE=4070,TV=3400,TR=100,SEALED=1,TAPV=4000,VCHG=4100,CHEM=1202,ITPOR=0")
    assert (cfg.taper_voltage, cfg.charge_term_voltage) == (4000, 4100)
    assert cfg.taper_voltage is not None and ac.parse_config("CFG DC=1,DE=1,TV=3200,TR=1,SEALED=0").taper_voltage is None


def test_read_write_roundtrip(ard, client):
    cfg = client.read_config()
    assert cfg.design_capacity == 1340 and cfg.itpor and cfg.chem == "3230"  # 初期値に戻る
    back = client.write_config(1300, 4810, 3400, 118)
    assert (back.design_capacity, back.design_energy, back.terminate_voltage, back.taper_rate) == (1300, 4810, 3400, 118)
    assert back.itpor is False  # 書き込み（ソフトリセット）で ITPOR は消える
    assert back.chem == "3230"  # chem を渡さなければケミストリは変えない
    back = client.write_config(1100, 4070, 3400, 100, chem="1202")
    assert back.chem == "1202" and back.design_capacity == 1100
    with pytest.raises(ArduinoError, match="Chem ID が正しくありません"):
        client.write_config(1100, 4070, 3400, 100, chem="9999")
    # テーパー電圧・充電終了電圧（Chem Data）。ケミストリと一緒に渡す
    back = client.write_config(1100, 4070, 3400, 100, "1202", 4000, 4100)
    assert (back.taper_voltage, back.charge_term_voltage, back.chem) == (4000, 4100, "1202")
    with pytest.raises(ArduinoError, match="ケミストリと一緒に"):
        client.write_config(1100, 4070, 3400, 100, None, 4000, 4100)
    with pytest.raises(ArduinoError, match="テーパー電圧が範囲外"):
        client.write_config(1100, 4070, 3400, 100, "1202", 2000, 4100)
    ard.power_cycle_gauge()  # 電池を外すと初期値に戻る
    cfg = client.read_config()
    assert cfg.design_capacity == 1340 and cfg.itpor


def test_write_errors(ard, client):
    with pytest.raises(ArduinoError, match="終止電圧が範囲外"):
        client.write_config(1300, 4810, 4000, 118)
    ard.config_error = "UNSEAL"
    with pytest.raises(ArduinoError, match="ロックを解除できません"):
        client.write_config(1300, 4810, 3400, 118)
    assert client.read_config().design_capacity == 1340  # 失敗したら変わらない


def test_parse_inputs():
    assert parse_inputs({"dc": "1300", "de": "4810", "tv": "3.4", "taper": "110"}) == (1300, 4810, 3400, 118)
    with pytest.raises(InputError, match="終止電圧は 2.500〜3.700 V"):
        parse_inputs({"dc": "1300", "de": "4810", "tv": "4.0", "taper": "110"})
    with pytest.raises(InputError, match="テーパー電流は"):
        parse_inputs({"dc": "1300", "de": "4810", "tv": "3.4", "taper": "0.01"})
    with pytest.raises(InputError, match="設計容量を数値で"):
        parse_inputs({"dc": "abc", "de": "4810", "tv": "3.4", "taper": "110"})


def _has_display() -> bool:
    try:
        tk.Tk().destroy()
        return True
    except tk.TclError:
        return False


@pytest.mark.skipif(not _has_display(), reason="ディスプレイが無いためスキップ")
def test_cycle_gui_gauge_config_dialog(ard, monkeypatch):
    """［BQ27426 設定］：Arduino に接続すると押せる。開くと今の値が入る。書き込むと読み戻した値が表示される"""
    import cycle_gui
    import gauge_config_dialog

    monkeypatch.setattr(gauge_config_dialog.messagebox, "askyesno", lambda *a, **k: True)
    root = tk.Tk()
    app = cycle_gui.CycleApp(root)

    def pump(cond, timeout=15.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            root.update()
            if cond():
                return True
            time.sleep(0.02)
        return False

    try:
        assert not app.gauge_cfg_btn.enabled
        app.ard_port_var.set(ard.url)
        app.on_connect_arduino()
        assert pump(lambda: app.arduino is not None and app.gauge_cfg_btn.enabled)
        app.gauge_cfg_btn.invoke()
        d = app.gauge_cfg
        assert d is not None and not app.gauge_cfg_btn.enabled
        assert pump(lambda: d.config is not None)
        assert d.vars["dc"].get() == "1340" and d.vars["tv"].get() == "3.200" and d.vars["taper"].get() == "134"
        assert "初期値に戻っています" in d.state_label["text"] and "4.35 V 用" in d.state_label["text"]
        assert d.chem_var.get() == "3230" and d.chem_current["text"].startswith("3230")
        d.chem_var.set("1202")  # 4.2 V
        assert d.vars["tapv"].get() == "4.100" and d.vars["vchg"].get() == "4.190"
        d.vars["tapv"].set("4.000")
        d.vars["vchg"].set("4.100")
        d.vars["dc"].set("1300")
        d.vars["de"].set("4810")
        d.vars["tv"].set("3.400")
        d.vars["taper"].set("110")
        d.write_btn.invoke()
        assert pump(lambda: not d.busy and d.config.design_capacity == 1300)
        assert ard.config == {"DC": 1300, "DE": 4810, "TV": 3400, "TR": 118} and ard.chem == "1202"
        assert ard.chem_data == {"TAPV": 4000, "VCHG": 4100}  # ケミストリを切り替えたあとに書いている
        assert d.chem_current["text"].startswith("1202（4.2 V）")
        assert "読み戻して確かめました" in d.summary["text"]
        assert "BQ27426 の設定を書きました" in app.message_var.get()
        d.close_btn.invoke()
        assert pump(lambda: app.gauge_cfg is None and app.gauge_cfg_btn.enabled)
    finally:
        root.destroy()


# ---- 学習値（Qmax・Update Status・Ra テーブル）の保存と書き戻し ----
RA = (110, 108, 101, 112, 75, 61, 64, 66, 55, 49, 62, 73, 150, 230, 360)


def test_parse_learned_and_command():
    lr = ac.parse_learned("LRN QMAX=1050,US=3,RA=" + "/".join(map(str, RA)))
    assert (lr.qmax, lr.update_status, lr.ra) == (1050, 3, RA)
    assert lr.command() == "LRN 1050,3," + "/".join(map(str, RA))
    with pytest.raises(ac.ArduinoUnsupported):
        ac.parse_learned("ERR UNKNOWN")
    with pytest.raises(ArduinoError, match="ロックを解除"):
        ac.parse_learned("ERR LRN UNSEAL")
    with pytest.raises(ArduinoError):
        ac.parse_learned("LRN QMAX=1050,US=3,RA=1/2/3")  # 15 点ない
    with pytest.raises(ArduinoError):
        ac.LearnedData(0, 0, RA).validate()


def test_learned_read_write_roundtrip(ard, client):
    lr = client.read_learned()
    assert lr.qmax == 1000 and len(lr.ra) == 15
    back = client.write_learned(ac.LearnedData(1050, 0x03, RA))
    assert back == ac.LearnedData(1050, 0x03, RA) and ard.learned["QMAX"] == 1050 and not ard.itpor
    ard.learn_supported = False
    with pytest.raises(ac.ArduinoUnsupported):
        client.read_learned()


def _cfg(**kw):
    base = dict(design_capacity=1100, design_energy=4070, terminate_voltage=3400, taper_rate=69, sealed=True,
                itpor=False, chem="1202", taper_voltage=4000, charge_term_voltage=4100)
    base.update(kw)
    return ac.GaugeConfig(**base)


def test_learned_store(tmp_path):
    import learned_store

    store = learned_store.LearnedStore(tmp_path / "lrn")
    assert store.latest("TSL24026") is None
    lr = ac.LearnedData(1050, 3, RA)
    e = store.add("TSL24026", "3", _cfg(), lr, learned_store.SOURCE_CYCLE)
    assert e is not None and store.add("TSL24026", "3", _cfg(), lr, learned_store.SOURCE_CYCLE) is None  # 同じなら保存しない
    store.add("TSL24026", "3", _cfg(), ac.LearnedData(1040, 3, RA), learned_store.SOURCE_MANUAL)
    entries = store.entries("TSL24026")
    assert [x.learned.qmax for x in entries] == [1050, 1040] and entries[-1].source == "手動"
    assert entries[-1].config["dc"] == 1100 and entries[-1].config["chem"] == "1202"
    assert store.latest("other") is None  # 型番ごと
    assert learned_store.file_stem('a/b:c*') == "a_b_c_" and learned_store.file_stem("  ") == "_型番なし"
    for k in range(learned_store.MAX_ENTRIES + 5):
        store.add("X", "", _cfg(), ac.LearnedData(500 + k, 1, RA), learned_store.SOURCE_CYCLE)
    assert len(store.entries("X")) == learned_store.MAX_ENTRIES
    store.path_for("broken").write_text("{", encoding="utf-8")
    assert store.entries("broken") == []


def test_learned_restore(ard, client, tmp_path):
    """書き戻しは 設定 → 学習値 の順（ケミストリの切り替えで学習値が初期値に戻るため）"""
    import learned_store

    store = learned_store.LearnedStore(tmp_path)
    entry = store.add("TSL24026", "3", _cfg(), ac.LearnedData(1050, 3, RA), learned_store.SOURCE_CYCLE)
    ard.power_cycle_gauge()
    cfg, lr = learned_store.restore(client, entry)
    assert lr == entry.learned and ard.learned["QMAX"] == 1050
    assert ard.config == {"DC": 1100, "DE": 4070, "TV": 3400, "TR": 69} and ard.chem == "1202"
    assert ard.chem_data == {"TAPV": 4000, "VCHG": 4100} and not cfg.itpor
    cmds = [c.split(" ")[0] for c in ard.commands if c.startswith(("CFG ", "LRN "))]
    assert cmds == ["CFG", "LRN"]


@pytest.mark.skipif(not _has_display(), reason="ディスプレイが無いためスキップ")
def test_gauge_config_dialog_learned(ard, monkeypatch, tmp_path):
    """［学習値を保存］で型番ごとに保存し、初期値に戻ったら［保存した値を書き戻す］で戻せる"""
    import gauge_config_dialog
    import learned_store
    import queue

    monkeypatch.setattr(gauge_config_dialog.messagebox, "askyesno", lambda *a, **k: True)
    root = tk.Tk()
    q = queue.Queue()
    client = ArduinoClient(ard.url, boot_wait=0)
    client.connect()
    store = learned_store.LearnedStore(tmp_path)
    written = []

    def pump(cond, timeout=15.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            root.update()
            while not q.empty():
                func, args = q.get()
                func(*args)
            if cond():
                return True
            time.sleep(0.02)
        return False

    try:
        ard.itpor = False
        ard.learned = {"QMAX": 1050, "US": 3, "RA": list(RA)}
        d = gauge_config_dialog.GaugeConfigDialog(root, fonts_for(root), q, client, written.append, lambda: None,
                                                  store=store, model="TSL24026", number="3")
        assert pump(lambda: d.config is not None and not d.busy)
        assert "Qmax 1050" in d.learn_label["text"] and "まだありません" in d.learn_label["text"]
        assert not d.restore_btn.enabled
        d.save_btn.invoke()
        assert pump(lambda: not d.busy and store.latest("TSL24026") is not None)
        assert d.restore_btn.enabled and "保存しました" in d.summary["text"]
        ard.power_cycle_gauge()  # 電池を外した
        d.read_btn.invoke()
        assert pump(lambda: not d.busy and d.config.itpor)
        assert "書き戻す" in d.state_label["text"]
        d.save_btn.invoke()  # 初期値に戻っているときは保存しない
        assert pump(lambda: not d.busy)
        assert "保存しません" in d.summary["text"] and len(store.entries("TSL24026")) == 1
        d.restore_btn.invoke()
        assert pump(lambda: not d.busy and d.learned is not None and d.learned.qmax == 1050)
        assert ard.learned["QMAX"] == 1050 and ard.config["DC"] == 1340 and not ard.itpor
        assert "読み戻して確かめました" in d.summary["text"] and "書き戻しました" in written[-1]
    finally:
        client.close()
        root.destroy()


def fonts_for(root):
    from theme import Fonts
    return Fonts(root)

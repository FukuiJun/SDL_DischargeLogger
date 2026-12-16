"""放電の進行（F-03〜F-06、9 章、AC-04, AC-06, AC-07）"""

import csv
import time

import pytest

from sdl_client import SDLClient
from session import Conditions, DischargeSession, StartError

COND = Conditions(maker="Panasonic", full_voltage="4.1V", model="NCR18650B", current=1.0, cutoff=3.0,
                  interval=0.2)


def make_session(fake, folder, cond=COND, **kw):
    client = SDLClient("127.0.0.1", fake.port)
    client.connect()
    kw.setdefault("reconnect_attempts", 3)
    kw.setdefault("reconnect_interval", 0.1)
    return DischargeSession(client, folder, cond, **kw)


def samples(session):
    out = []
    while not session.events.empty():
        kind, payload = session.events.get()
        if kind == "sample":
            out.append(payload)
    return out


def test_start_sets_cc_and_load_on(fake, tmp_path):
    s = make_session(fake, tmp_path)
    s.start()
    try:
        assert ":SOUR:FUNC CURR" in fake.commands
        assert ":SOUR:CURR:IRANG 5" in fake.commands
        assert ":SOUR:CURR:LEV:IMM 1.000" in fake.commands
        assert fake.load_on
        assert s.paths["partial"].exists()
        assert s.base_name.endswith("_SDL_1000mA_3000mV_pa")
        assert s.run_dir.name == s.base_name  # 出力フォルダとファイルは同じ名前
    finally:
        s.request_stop(save=False)
        s.wait(5)


def test_cp_mode_start_record_and_save(fake, tmp_path):
    """CP モード：CP の設定で負荷 ON。名前は _SDL_CP_<電力>mW_、CSV に放電モードと放電電力、PNG の下段は電力"""
    cond = Conditions(maker="Panasonic", full_voltage="4.1V", model="NCR18650B", current=None, cutoff=3.0,
                      interval=0.2, mode="CP", power=1.5)
    s = make_session(fake, tmp_path, cond)
    s.start()
    assert ":SOUR:FUNC POW" in fake.commands
    assert ":SOUR:POW:IRANG 5" in fake.commands
    assert ":SOUR:POW:LEV:IMM 1.500" in fake.commands
    assert not any(c.startswith(":SOUR:CURR:LEV") for c in fake.commands)
    assert fake.load_on
    assert s.base_name.endswith("_SDL_CP_1500mW_3000mV_pa") and s.run_dir.name == s.base_name
    time.sleep(0.5)
    fake.voltage_override = 2.9
    result = s.wait(10)
    assert result.end_reason == "終止電圧到達"
    t, v, lower = s.graph_data()
    assert lower[0] == pytest.approx(1.5, abs=0.01)  # 下段は電力
    assert s.snapshot()[2][0] == pytest.approx(1.5 / v[0], rel=0.01)
    assert "放電電力: 1.500 W" in s.title_lines()[1]
    rows = list(csv.reader(result.csv_path.read_text(encoding="utf-8-sig").splitlines()))
    d = {r[0]: r[1:] for r in rows if r}
    assert d["放電モード"] == ["CP"] and d["放電電力[W]"] == ["1.500"] and d["放電電流[A]"] == [""]
    assert result.png_path.exists()


def test_start_refused_when_voltage_at_or_below_cutoff(fake, tmp_path):
    fake.voltage_override = 3.0
    s = make_session(fake, tmp_path)
    with pytest.raises(StartError, match="電圧が終止電圧以下です"):
        s.start()
    assert not fake.load_on
    assert list(tmp_path.iterdir()) == []


def test_start_refused_when_folder_missing(fake, tmp_path):
    s = make_session(fake, tmp_path / "なし")
    with pytest.raises(StartError):
        s.start()
    assert not fake.load_on


def test_auto_stop_at_cutoff(fake, tmp_path):
    """AC-04：終止電圧を下回ると 3 サンプル以内に負荷 OFF が送られ、CSV・PNG が保存される"""
    s = make_session(fake, tmp_path)
    s.start()
    time.sleep(0.5)
    fake.voltage_override = 2.9
    n_before = len(s.snapshot()[0])
    result = s.wait(10)
    assert result is not None
    assert result.end_reason == "終止電圧到達"
    assert not fake.load_on
    assert ":SOUR:INP:STAT OFF" in fake.commands[-2:]
    t, v, _ = s.snapshot()
    below = [x for x in v if x <= 3.0]
    assert len(below) == 3  # 3 サンプル目で停止（それ以上は測らない）
    assert len(t) <= n_before + 4
    assert result.csv_path.exists() and result.png_path.exists()
    assert not s.paths["partial"].exists()
    text = result.csv_path.read_text(encoding="utf-8-sig")
    assert "終了理由,終止電圧到達" in text


def test_noise_does_not_stop(fake, tmp_path):
    """終止電圧以下が 2 回続いただけでは止まらない（連続 3 回で停止）"""
    # 取得周期 0.2 秒で 0.25 秒だけ下げる（多くても 2 回しか測らない。Windows の時計の粗さ 15ms を見込んでも余裕がある）
    s = make_session(fake, tmp_path, cond=Conditions(None, None, "", 1.0, 3.0, 0.2))
    s.start()
    try:
        for _ in range(3):
            fake.voltage_override = 2.9
            time.sleep(0.25)
            fake.voltage_override = 3.5
            time.sleep(0.45)
        assert s.running
    finally:
        s.request_stop(save=False)
        s.wait(5)


def test_manual_stop_and_save_with_note(fake, tmp_path):
    """F-05：停止・保存。備考は放電中に変えた内容（保存時点）が CSV に入る"""
    s = make_session(fake, tmp_path, note="最初")
    s.start()
    time.sleep(0.5)
    s.note = "25℃恒温槽内。\n2回目"
    s.request_stop(save=True)
    result = s.wait(10)
    assert result.end_reason == "手動停止"
    assert not fake.load_on
    assert result.csv_path.name == f"{s.base_name}.csv"
    assert result.png_path.name == f"{s.base_name}.png"
    assert not s.paths["partial"].exists()
    with open(result.csv_path, encoding="utf-8-sig", newline="") as fp:
        rows = list(csv.reader(fp))
    info = {r[0]: r[1:] for r in rows[:rows.index([])] if r}
    assert info["備考"] == ["25℃恒温槽内。\n2回目"]
    assert info["型番"] == ["NCR18650B"]
    header = rows.index(["日時", "経過時間[s]", "電圧[V]", "電流[A]", "電力[W]", "放電容量[mAh]", "電力量[Wh]", "区間"])
    data = rows[header + 1:]
    assert len(data) == len(s.snapshot()[0]) >= 3
    assert {r[7] for r in data} == {"放電"}  # オフセットなしなら全部「放電」
    assert data[0][1] == "0.000"
    assert float(data[-1][5]) == pytest.approx(result.mah, abs=0.001)


def test_discard(fake, tmp_path):
    """AC-06：停止・破棄で CSV・PNG・一時ファイルが残らず、負荷 OFF が送られる"""
    s = make_session(fake, tmp_path)
    s.start()
    time.sleep(0.5)
    s.request_stop(save=False)
    result = s.wait(10)
    assert result.discarded
    assert ":SOUR:INP:STAT OFF" in fake.commands[-2:]
    assert not fake.load_on
    assert list(tmp_path.iterdir()) == []


def test_comm_lost_saves(fake, tmp_path):
    """AC-07：放電中にシミュレータを止めると、再接続を試みた後「通信断」で保存される"""
    s = make_session(fake, tmp_path)
    s.start()
    time.sleep(0.5)
    fake.stop()
    result = s.wait(15)
    assert result is not None
    assert result.end_reason == "通信断"
    assert not result.load_off_ok
    assert any("負荷を OFF" in m for m in result.messages)
    attempts = []
    while not s.events.empty():
        kind, payload = s.events.get()
        if kind == "reconnecting":
            attempts.append(payload)
    assert attempts == [(1, 3), (2, 3), (3, 3)]
    assert result.csv_path.exists() and result.png_path.exists()
    assert "終了理由,通信断" in result.csv_path.read_text(encoding="utf-8-sig")


def test_reconnect_and_continue(fake, tmp_path):
    """9 章：一時的な切断なら再接続して記録を続ける"""
    s = make_session(fake, tmp_path, reconnect_attempts=10, reconnect_interval=0.2)
    s.start()
    time.sleep(0.5)
    fake.stop()
    time.sleep(0.5)
    fake.restart()
    n = len(s.snapshot()[0])
    time.sleep(1.5)
    assert s.running
    assert len(s.snapshot()[0]) > n
    s.request_stop(save=True)
    result = s.wait(10)
    assert result.end_reason == "手動停止"
    assert result.load_off_ok
    assert not fake.load_on


def test_reconnect_finds_load_off_stops(fake, tmp_path):
    """再接続後に負荷が OFF（SDL の再起動など）なら止めて保存する"""
    s = make_session(fake, tmp_path, reconnect_interval=0.2)
    s.start()
    time.sleep(0.3)
    fake.stop()
    fake.load_on = False
    fake.restart()
    result = s.wait(10)
    assert result.end_reason == "通信断"
    assert result.csv_path.exists()


def test_invalid_responses_ten_times_is_comm_lost(fake, tmp_path):
    """9 章：数値でない応答はスキップし、連続 10 回で通信断扱い"""
    s = make_session(fake, tmp_path, cond=Conditions(None, None, "", 1.0, 3.0, 0.05))
    s.start()
    time.sleep(0.2)
    n = len(s.snapshot()[0])
    fake.garbage = True
    result = s.wait(10)
    assert result.end_reason == "通信断"
    assert len(s.snapshot()[0]) <= n + 1  # 切り替えた瞬間に測定中だった 1 回分は記録されうる
    assert not fake.load_on


def test_invalid_response_is_skipped(fake, tmp_path):
    s = make_session(fake, tmp_path, cond=Conditions(None, None, "", 1.0, 3.0, 0.1))
    s.start()
    time.sleep(0.25)
    fake.garbage = True
    time.sleep(0.35)
    fake.garbage = False
    time.sleep(0.3)
    assert s.running
    s.request_stop(save=False)
    s.wait(5)


def test_final_csv_failure_keeps_partial(fake, tmp_path):
    """9 章：最終 CSV が作れないとき一時ファイルを残し、パスを知らせる"""
    s = make_session(fake, tmp_path)
    s.start()
    time.sleep(0.3)
    s.paths["csv"].write_text("Excel で開いている同名ファイル")
    s.request_stop(save=True)
    result = s.wait(10)
    assert result.csv_path is None
    assert result.partial_path == s.paths["partial"]
    assert result.error == f"保存できませんでした。一時ファイル: {s.paths['partial']}"
    assert s.paths["partial"].exists()


def test_partial_has_rows_while_running(fake, tmp_path):
    """8 章：放電中も一時ファイルに直前の行まで書かれている"""
    s = make_session(fake, tmp_path)
    s.start()
    time.sleep(0.7)
    n = len(s.snapshot()[0])
    lines = s.paths["partial"].read_text(encoding="utf-8-sig").splitlines()
    assert len(lines) - 1 >= n - 1
    s.request_stop(save=False)
    s.wait(5)


def test_run_dir_per_discharge(fake, tmp_path):
    """出力は保存先の中の 型番のフォルダ / <YYYYMMDD_HHMM>_SDL_… フォルダにまとめる（中のファイルも同じ名前）。
    同じ分に同じ条件で 2 回始めると _2"""
    dirs = []
    for _ in range(2):
        s = make_session(fake, tmp_path)
        s.start()
        dirs.append(s.run_dir)
        assert s.paths["partial"].parent == s.run_dir
        s.request_stop(save=True)
        result = s.wait(10)
        assert result.csv_path.parent == s.run_dir and result.png_path.parent == s.run_dir
        assert s.run_dir.name == s.base_name
    assert all(d.parent == tmp_path / "NCR18650B" for d in dirs)  # 型番ごとのフォルダ
    assert dirs[0].name.endswith("_SDL_1000mA_3000mV_pa")
    if dirs[0].name[:13] == dirs[1].name[:13]:
        assert dirs[1].name == dirs[0].name + "_2"


def test_stop_keep_then_save(fake, tmp_path):
    """ON/OFF で停止：負荷 OFF・一時ファイルを残して保存待ち。CSV保存で CSV と PNG を作る"""
    s = make_session(fake, tmp_path, note="最初")
    s.start()
    time.sleep(0.5)
    s.request_stop(keep=True)
    result = s.wait(10)
    assert result.pending and not result.discarded
    assert result.end_reason == "手動停止"
    assert not fake.load_on
    assert s.paths["partial"].exists() and not s.paths["csv"].exists()
    s.note = "保存時点の備考"
    result = s.save()
    assert not result.pending
    assert result.csv_path.exists() and result.png_path.exists()
    assert not s.paths["partial"].exists()
    assert '備考,"保存時点の備考"' in result.csv_path.read_text(encoding="utf-8-sig")


def test_stop_keep_then_discard(fake, tmp_path):
    s = make_session(fake, tmp_path)
    s.start()
    time.sleep(0.4)
    s.request_stop(keep=True)
    s.wait(10)
    s.discard_pending()
    assert s.result.discarded and not s.result.pending
    assert list(tmp_path.iterdir()) == []


def test_stop_keep_save_failure_can_retry(fake, tmp_path):
    s = make_session(fake, tmp_path)
    s.start()
    time.sleep(0.4)
    s.request_stop(keep=True)
    s.wait(10)
    s.paths["csv"].write_text("Excel で開いている同名ファイル")
    result = s.save()
    assert result.pending and not result.save_ok
    assert result.error.startswith("保存できませんでした。一時ファイル:")
    s.paths["csv"].unlink()
    result = s.save()
    assert not result.pending and result.save_ok and result.error is None and result.csv_path.exists()


def test_save_again_after_auto_save(fake, tmp_path):
    """自動保存のあとも何度でも保存できる。上書きせずに <ベース名>_2.csv, _3.csv …（測定データは同じ）"""
    s = make_session(fake, tmp_path, note="1回目")
    s.start()
    time.sleep(0.4)
    s.request_stop(save=True)
    first = s.wait(10).csv_path
    assert first == s.paths["csv"] and first.exists() and not s.paths["partial"].exists()
    assert s.can_save
    s.note = "2回目"
    result = s.save()
    second = s.run_dir / f"{s.base_name}_2.csv"
    assert result.save_ok and result.csv_path == second and result.png_path == s.run_dir / f"{s.base_name}_2.png"
    result = s.save()
    assert result.csv_path == s.run_dir / f"{s.base_name}_3.csv"
    data = [p.read_text(encoding="utf-8-sig").split("\n\n", 1)[1] for p in (first, second, result.csv_path)]
    assert data[0] == data[1] == data[2]
    assert '備考,"1回目"' in first.read_text(encoding="utf-8-sig")
    assert '備考,"2回目"' in second.read_text(encoding="utf-8-sig")


def test_cannot_save_after_discard(fake, tmp_path):
    s = make_session(fake, tmp_path)
    s.start()
    time.sleep(0.3)
    s.request_stop(save=False)
    s.wait(10)
    assert not s.can_save


def test_von_set_before_load_on_and_restored(fake, tmp_path):
    """Von を設定してから負荷 ON。終わって負荷 OFF にしたら元の Von・Latch に戻す"""
    cond = Conditions(maker=None, full_voltage=None, model="", current=1.0, cutoff=3.0, interval=0.2, von=2.9)
    s = make_session(fake, tmp_path, cond)
    s.start()
    assert fake.von == 2.9 and fake.von_latch is False
    cmds = fake.commands
    assert cmds.index(":SOUR:VOLT:LEV:ON 2.900") < cmds.index(":SOUR:INP:STAT ON")
    s.request_stop(save=True)
    s.wait(10)
    assert not fake.load_on
    assert fake.von == 0.0 and fake.von_latch is True  # 元に戻す


def test_von_failure_refuses_start(fake, tmp_path):
    """Von を設定できなければ開始しない（負荷 ON しない・フォルダも作らない）"""
    fake.von_supported = False
    cond = Conditions(maker=None, full_voltage=None, model="", current=1.0, cutoff=3.0, interval=0.2, von=2.9)
    s = make_session(fake, tmp_path, cond)
    with pytest.raises(StartError, match="Von"):
        s.start()
    assert not fake.load_on and ":SOUR:INP:STAT ON" not in fake.commands
    assert list(tmp_path.iterdir()) == []


def test_no_von_when_not_requested(fake, tmp_path):
    s = make_session(fake, tmp_path)  # COND は von=None
    s.start()
    s.request_stop(save=False)
    s.wait(10)
    assert not any("VOLT" in c and "MEAS" not in c for c in fake.commands)


# ---- オフセット（前休止・後休止） ----
def wait_until(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def rest_cond(pre=0.0, post=0.0):
    return Conditions(None, None, "", 1.0, 3.0, 0.1, pre_rest=pre, post_rest=post)


def test_pre_rest_keeps_load_off_then_discharges(fake, tmp_path):
    """前休止：負荷 OFF のまま電圧を記録し、時間が来たら負荷 ON。放電容量は放電の区間だけで数える"""
    s = make_session(fake, tmp_path, cond=rest_cond(pre=0.6))
    s.start()
    try:
        assert s.phase == "前休止" and not fake.load_on
        assert ":SOUR:CURR:LEV:IMM 1.000" in fake.commands  # CC の設定は開始時に済ませる
        assert s.phase_remaining() is not None and s.phase_remaining() <= 0.6 + 1e-6  # Windows は時計の刻みが粗い
        assert wait_until(lambda: s.phase == "放電")
        assert fake.load_on
        assert wait_until(lambda: len([x for x in samples_so_far(s) if x.phase == "放電"]) >= 3)
    finally:
        s.request_stop(save=True)
        result = s.wait(10)
    rows = samples_so_far(s)
    pre = [x for x in rows if x.phase == "前休止"]
    dis = [x for x in rows if x.phase == "放電"]
    assert len(pre) >= 5 and all(x.current == 0 and x.mah == 0 for x in pre)
    assert pre[0].elapsed == 0.0  # 経過時間の 0 は測定開始
    assert s.load_on_elapsed == pytest.approx(0.6, abs=0.15)
    assert pre[-1].elapsed <= s.load_on_elapsed <= dis[0].elapsed  # ON の直前と直後を記録する
    assert dis[0].mah == 0.0 and dis[-1].mah > 0
    assert s.pre_voltage == pre[-1].voltage and s.post_voltage is None
    assert s.markers() == [s.load_on_elapsed]
    assert result.end_reason == "手動停止"
    text = result.csv_path.read_text(encoding="utf-8-sig")
    assert "オフセット 放電前[s],0.6" in text and f"放電前電圧[V],{s.pre_voltage:.3f}" in text
    assert ",前休止" in text and ",放電" in text and ",後休止" not in text


def samples_so_far(session):
    """記録された全サンプル（events を読み、読んだ分を貯めておく）"""
    store = session.__dict__.setdefault("_test_samples", [])
    store.extend(samples(session))
    return store


def test_post_rest_records_recovery_then_finishes(fake, tmp_path):
    """後休止：終止電圧で負荷を OFF にし、決めた時間だけ電圧を記録してから終止電圧到達として保存する"""
    s = make_session(fake, tmp_path, cond=rest_cond(post=0.6))
    s.start()
    assert s.phase == "放電" and fake.load_on
    fake.voltage_override = 2.9
    assert wait_until(lambda: s.phase == "後休止")
    assert not fake.load_on
    mah = s.latest.mah
    fake.voltage_override = None  # 負荷 OFF で電圧が戻る
    result = s.wait(10)
    assert result.end_reason == "終止電圧到達" and not result.stopped_by_user
    rows = samples_so_far(s)
    post = [x for x in rows if x.phase == "後休止"]
    assert len(post) >= 5 and all(x.current == 0 and x.mah == mah for x in post)
    assert post[-1].elapsed - s.load_off_elapsed == pytest.approx(0.6, abs=0.15)
    assert s.post_voltage == post[-1].voltage > 3.0
    assert result.mah == mah
    assert s.markers() == [s.load_off_elapsed]
    assert "放電後電圧: " in s.title_lines()[-1]
    text = result.csv_path.read_text(encoding="utf-8-sig")
    assert "オフセット 放電後[s],0.6" in text and ",後休止" in text
    assert result.png_path.exists()


def test_stop_during_post_rest_saves_as_cutoff(fake, tmp_path):
    """後休止を［ON/OFF］（keep）で止めても、放電は終止電圧で終わっているので終止電圧到達として保存する"""
    s = make_session(fake, tmp_path, cond=rest_cond(post=30))
    s.start()
    fake.voltage_override = 2.9
    assert wait_until(lambda: s.phase == "後休止")
    s.request_stop(save=False, keep=True)
    result = s.wait(10)
    assert result.end_reason == "終止電圧到達" and result.stopped_by_user
    assert not result.pending and result.csv_path.exists()


def test_stop_during_pre_rest_never_turns_load_on(fake, tmp_path):
    s = make_session(fake, tmp_path, cond=rest_cond(pre=30, post=30))
    s.start()
    time.sleep(0.3)
    s.request_stop(save=True)
    result = s.wait(10)
    assert result.end_reason == "手動停止" and result.mah == 0
    assert ":SOUR:INP:STAT ON" not in fake.commands
    assert s.markers() == []


def test_pre_and_post_rest_title_lines(fake, tmp_path):
    s = make_session(fake, tmp_path, cond=rest_cond(pre=0.3, post=0.3))
    s.start()
    assert wait_until(lambda: s.phase == "放電")
    fake.voltage_override = 2.9
    result = s.wait(10)
    assert result.end_reason == "終止電圧到達"
    assert len(s.markers()) == 2 and s.markers()[0] < s.markers()[1]
    last = s.title_lines()[-1]
    assert last == f"放電前電圧: {s.pre_voltage:.3f} V / 放電後電圧: {s.post_voltage:.3f} V"


def test_series_mode_halves_current_after_wait(fake, tmp_path):
    """連続放電：終止電圧で負荷 OFF → 待機 → 電流を半分にして次の回。設定した回数で終わり、各回の容量を残す"""
    cond = Conditions(maker="Panasonic", full_voltage=None, model="", current=1.0, cutoff=3.0, interval=0.1,
                      mode="SERIES", wait=0.4, count=3, von=2.9)
    s = make_session(fake, tmp_path, cond)
    s.start()
    assert s.base_name.endswith("_SDL_1000mA_3000mV_pa_連続放電") and s.run_dir.name == s.base_name
    phases = []  # 区間の移り変わり（何回目かは下で CSV の区間 放電1・待機1 … で確かめる）
    end = time.monotonic() + 20
    while not s.finished and time.monotonic() < end:
        if not phases or phases[-1] != s.phase:
            phases.append(s.phase)
            if s.phase == "放電":
                time.sleep(0.35)          # 少し放電してから
                fake.voltage_override = 2.9  # 終止電圧を下回らせる
            elif s.phase == "待機":
                fake.voltage_override = 3.6  # 待機中に電圧が戻る
                assert not fake.load_on and fake.von == 2.9  # 待機中は負荷 OFF、Von はそのまま
        time.sleep(0.02)
    result = s.wait(5)
    assert result.end_reason == "終止電圧到達"
    assert phases == ["放電", "待機", "放電", "待機", "放電"]
    assert s.step == 3 and s.step_current == 0.25
    levels = [c for c in fake.commands if c.startswith(":SOUR:CURR:LEV:IMM")]
    assert levels == [":SOUR:CURR:LEV:IMM 1.000", ":SOUR:CURR:LEV:IMM 0.500", ":SOUR:CURR:LEV:IMM 0.250"]
    assert not fake.load_on and fake.von == 0.0  # 終わったら Von を元に戻す
    assert len(s.markers()) == 4  # OFF・ON が 2 回ずつ
    mah = s.step_mah
    assert len(mah) == 3 and all(m > 0 for m in mah)
    assert sum(mah) == pytest.approx(result.mah)
    rows = list(csv.reader(result.csv_path.read_text(encoding="utf-8-sig").splitlines()))
    d = {r[0]: r[1:] for r in rows if r}
    assert d["放電モード"] == ["連続放電"] and d["放電回数"] == ["3"] and d["待機[s]"] == ["0.4"]
    assert d["各回の電流[A]"] == ["1.000", "0.500", "0.250"]
    assert len(d["各回の放電容量[mAh]"]) == 3
    head = rows.index(["日時", "経過時間[s]", "電圧[V]", "電流[A]", "電力[W]", "放電容量[mAh]", "電力量[Wh]", "区間"])
    data = rows[head + 1:]
    sections = []
    for r in data:
        if not sections or sections[-1] != r[7]:
            sections.append(r[7])
    assert sections == ["放電1", "待機1", "放電2", "待機2", "放電3"]
    # 待機のあいだは積算しない（待機をはさんで前の回とつないで積算しない）
    wait1 = [r for r in data if r[7] == "待機1"]
    first2 = next(r for r in data if r[7] == "放電2")
    assert float(first2[5]) == pytest.approx(float(wait1[-1][5]))
    assert "各回の放電容量" in s.title_lines()[-1]


def test_series_mode_manual_stop_during_wait(fake, tmp_path):
    """連続放電の待機中に止めると手動停止（保存待ち）。止めるまでの回の容量が残る"""
    cond = Conditions(None, None, "", 1.0, 3.0, 0.1, mode="SERIES", wait=30.0, count=4)
    s = make_session(fake, tmp_path, cond)
    s.start()
    time.sleep(0.3)
    fake.voltage_override = 2.9
    end = time.monotonic() + 10
    while s.phase != "待機" and time.monotonic() < end:
        time.sleep(0.02)
    assert s.phase == "待機" and s.phase_remaining() > 20
    s.request_stop(save=False, keep=True)
    result = s.wait(5)
    assert result.end_reason == "手動停止" and result.pending
    assert len(s.step_mah) == 1

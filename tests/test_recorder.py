"""ファイル名・積算・一時ファイル・最終 CSV（AC-02, AC-03, 5.2）"""

import csv
from datetime import datetime, timedelta

import pytest

import recorder
from recorder import Integrator, PartialWriter, Sample, TestInfo

START = datetime(2026, 10, 1, 14, 30, 5)


@pytest.mark.parametrize("mode, setpoint, cutoff, maker, expected", [
    ("CC", 0.4, 3.0, "Panasonic", "20261001_1430_SDL_400mA_3000mV_pa"),
    ("CC", 1.0, 2.75, "マクセル", "20261001_1430_SDL_1000mA_2750mV_ma"),
    ("CC", 0.001, 3.5, "Spard", "20261001_1430_SDL_1mA_3500mV_sp"),
    ("CC", 2.5, 3.0, None, "20261001_1430_SDL_2500mA_3000mV"),
    ("CP", 1.5, 3.0, "Panasonic", "20261001_1430_SDL_CP_1500mW_3000mV_pa"),
    ("CP", 12.345, 3.3, None, "20261001_1430_SDL_CP_12345mW_3300mV"),
])
def test_base_name_patterns(mode, setpoint, cutoff, maker, expected):
    """AC-02：仕様書 5.2 の表のパターン。日付_時間_SDL_電流mA_終止電圧mV(_pa/_ma/_sp)、CP は 電流 の代わりに CP_電力mW。
    ドットは使わない"""
    assert recorder.make_base_name(START, mode, setpoint, cutoff, maker) == expected
    assert "." not in expected


def test_unique_base_name_adds_suffix(tmp_path):
    """AC-02：同名ファイルがあると _2、さらにあると _3"""
    base = "20261001_1430_SDL_400mA_3000mV_pa"
    assert recorder.unique_base_name(tmp_path, base) == base
    (tmp_path / f"{base}.csv").write_text("x")
    assert recorder.unique_base_name(tmp_path, base) == f"{base}_2"
    (tmp_path / f"{base}_2_partial.csv").write_text("x")
    assert recorder.unique_base_name(tmp_path, base) == f"{base}_3"
    (tmp_path / f"{base}_3.png").write_text("x")
    assert recorder.unique_base_name(tmp_path, base) == f"{base}_4"


def test_capacity_1a_3600s():
    """AC-03：1.000A 一定・3600 秒で 1000.0 ± 0.1 mAh"""
    integ = Integrator()
    for t in range(3601):
        integ.add(float(t), 1.000, 4.0)
    assert integ.mah == pytest.approx(1000.0, abs=0.1)
    assert integ.wh == pytest.approx(4.0, abs=0.001)


def test_capacity_trapezoid_with_gap():
    """欠損区間（通信断からの復帰）も台形で積算する"""
    integ = Integrator()
    integ.add(0.0, 1.0, 4.0)
    integ.add(1.0, 1.0, 4.0)
    integ.add(11.0, 1.0, 4.0)  # 10 秒の欠損
    assert integ.mah == pytest.approx(11 / 3.6)


def test_sample_row_format():
    s = Sample(datetime(2026, 10, 1, 14, 30, 6, 121000), 1.0012, 4.1502, 1.0001, 4.1506, 0.2779, 0.00116,
               "4.15020", "1.0001", "4.1506", "放電")
    assert s.row() == ["2026/10/01 14:30:06.121", "1.001", "4.15020", "1.0001", "4.1506", "0.278", "0.0012", "放電"]


def _info(**kw):
    base = dict(start=START, end=datetime(2026, 10, 1, 17, 12, 40), end_reason="終止電圧到達", maker="Panasonic",
                full_voltage="4.1V", model="NCR18650B", current=1.0, cutoff=3.0, mah=2702.5, wh=9.874,
                interval=1.0, idn="Siglent Technologies,SDL1020X-E,SDL001,1.1", note="25℃恒温槽内。2回目",
                number="a-12")
    base.update(kw)
    return TestInfo(**base)


def _write(tmp_path, info, n=3):
    partial = tmp_path / "x_partial.csv"
    w = PartialWriter(partial)
    integ = Integrator()
    for k in range(n):
        mah, wh = integ.add(float(k), 1.0, 4.1)
        w.append(Sample(START + timedelta(seconds=k), float(k), 4.1, 1.0, 4.1, mah, wh))
    w.close()
    out = tmp_path / "x.csv"
    recorder.write_final_csv(out, info, recorder.read_measured(partial))
    return out


def test_final_csv_layout(tmp_path):
    out = _write(tmp_path, _info())
    raw = out.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")  # BOM
    text = raw.decode("utf-8-sig")
    assert "\r\n" in text and "\n" not in text.replace("\r\n", "")
    lines = text.split("\r\n")
    assert lines[0] == "試験情報"
    assert lines[1] == "開始日時,2026/10/01 14:30"  # 試験情報の日時は分まで
    assert lines[2] == "終了日時,2026/10/01 17:12"
    assert lines[3] == "終了理由,終止電圧到達"
    assert lines[4] == "メーカー,Panasonic"
    assert lines[5] == "満充電電圧[V],4.1"
    assert lines[6] == "型番,NCR18650B"
    assert lines[7] == "番号,a-12"
    assert lines[8] == "放電モード,CC"
    assert lines[9] == "放電電流[A],1.000"
    assert lines[10] == "放電電力[W],"  # CC モードのときは空欄
    assert lines[11] == "電流の倍率,"  # 連続放電でないときは空欄
    assert lines[12] == "待機[s],"
    assert lines[13] == "放電回数,"
    assert lines[14] == "各回の電流[A]"
    assert lines[15] == "各回の放電容量[mAh]"
    assert lines[16] == "終止電圧[V],3.000"
    assert lines[17] == "放電容量[mAh],2702.5"
    assert lines[18] == "電力量[Wh],9.874"
    assert lines[19] == "取得周期[s],1.0"
    assert lines[20] == "オフセット 放電前[s],0"
    assert lines[21] == "オフセット 放電後[s],0"
    assert lines[22] == "放電前電圧[V],"  # オフセットを入れないときは空欄
    assert lines[23] == "放電後電圧[V],"
    assert lines[24] == '機器,"Siglent Technologies,SDL1020X-E,SDL001,1.1"'
    assert lines[25] == '備考,"25℃恒温槽内。2回目"'
    assert lines[26] == ""
    assert lines[27] == "日時,経過時間[s],電圧[V],電流[A],電力[W],放電容量[mAh],電力量[Wh],区間"
    assert lines[28].startswith("2026/10/01 14:30:05.000,0.000,")
    assert len([ln for ln in lines[28:] if ln]) == 3


def test_final_csv_series_mode(tmp_path):
    """連続放電：放電モードは 連続放電、倍率・待機・回数・各回の電流と放電容量が入る（各回は横に並べる）"""
    out = _write(tmp_path, _info(mode="SERIES", current=0.4, ratio=0.5, wait=600.0, count=4,
                                 step_currents=(0.4, 0.2, 0.1, 0.05), step_mah=(2702.5, 150.25, 40.0, 10.0)))
    rows = list(csv.reader(out.read_text(encoding="utf-8-sig").splitlines()))
    d = {r[0]: r[1:] for r in rows if r}
    assert d["放電モード"] == ["連続放電"] and d["放電電流[A]"] == ["0.400"]
    assert d["電流の倍率"] == ["0.5"] and d["待機[s]"] == ["600"] and d["放電回数"] == ["4"]
    assert d["各回の電流[A]"] == ["0.400", "0.200", "0.100", "0.050"]
    assert d["各回の放電容量[mAh]"] == ["2702.5", "150.2", "40.0", "10.0"]


def test_series_currents_and_name():
    """連続放電：電流は回ごとに倍率をかけ 0.1 mA 単位に四捨五入。名前は CC と同じ並びで一番後ろに _連続放電"""
    assert recorder.series_currents(0.4, 0.5, 7) == [0.4, 0.2, 0.1, 0.05, 0.025, 0.0125, 0.0063]
    assert [recorder.format_current(i) for i in recorder.series_currents(0.4, 0.5, 6)] == [
        "0.400", "0.200", "0.100", "0.050", "0.025", "0.0125"]
    assert recorder.series_currents(1.0, 0.8, 4) == [1.0, 0.8, 0.64, 0.512]
    assert recorder.series_currents(0.4, 1.0, 3) == [0.4, 0.4, 0.4]  # 倍率 1 なら毎回同じ電流
    assert recorder.format_ratio(0.5) == "0.5" and recorder.format_ratio(1.0) == "1"
    assert recorder.make_base_name(START, "SERIES", 0.4, 3.0, "Panasonic") == "20261001_1430_SDL_400mA_3000mV_pa_連続放電"
    assert recorder.make_base_name(START, "SERIES", 0.4, 3.0, None) == "20261001_1430_SDL_400mA_3000mV_連続放電"
    assert recorder.file_base_name("20261001_1430_SDL_400mA_3000mV_pa_連続放電", "3") == \
        "20261001_1430_SDL_400mA_3000mV_pa_連続放電_no3"


def test_sample_row_step():
    """連続放電の区間は 放電1・待機1 … と書く"""
    s = Sample(START, 1.0, 3.5, 0.2, 0.7, 1.0, 0.001, phase="待機", step=2)
    assert s.row()[-1] == "待機2"


def test_final_csv_cp_mode(tmp_path):
    """CP モードは放電モードが CP、放電電力に値が入り、放電電流は空欄（行の並びは同じ）"""
    out = _write(tmp_path, _info(mode="CP", current=None, power=1.5))
    rows = list(csv.reader(out.read_text(encoding="utf-8-sig").splitlines()))
    d = {r[0]: r[1:] for r in rows if r}
    assert d["放電モード"] == ["CP"]
    assert d["放電電流[A]"] == [""]
    assert d["放電電力[W]"] == ["1.500"]
    keys = [r[0] for r in rows if r]
    assert keys.index("放電モード") + 2 == keys.index("放電電力[W]")


def test_final_csv_offsets_and_rest_voltages(tmp_path):
    """オフセットを入れたときは秒数と放電前・放電後の電圧が入る"""
    out = _write(tmp_path, _info(pre_rest=10.0, post_rest=600.0, pre_voltage=4.1523, post_voltage=3.4127))
    rows = list(csv.reader(out.read_text(encoding="utf-8-sig").splitlines()))
    d = {r[0]: r[1:] for r in rows if r}
    assert d["オフセット 放電前[s]"] == ["10"]
    assert d["オフセット 放電後[s]"] == ["600"]
    assert d["放電前電圧[V]"] == ["4.152"]
    assert d["放電後電圧[V]"] == ["3.413"]


def test_final_csv_unselected_fields_are_blank(tmp_path):
    """AC-05：メーカー・満充電電圧が未選択、型番が未入力なら値が空欄（行は残す）"""
    out = _write(tmp_path, _info(maker=None, full_voltage=None, model="", number=""))
    rows = list(csv.reader(out.read_text(encoding="utf-8-sig").splitlines()))
    d = {r[0]: r[1:] for r in rows if r}
    assert d["メーカー"] == [""]
    assert d["満充電電圧[V]"] == [""]
    assert d["型番"] == [""]
    assert d["番号"] == [""]


def test_final_csv_note_with_newline_comma_quote(tmp_path):
    note = '1行目, カンマ\n2行目 "引用"'
    out = _write(tmp_path, _info(note=note))
    with open(out, encoding="utf-8-sig", newline="") as fp:
        rows = list(csv.reader(fp))
    d = {r[0]: r[1:] for r in rows if r}
    assert d["備考"] == [note]
    assert d["機器"] == ["Siglent Technologies,SDL1020X-E,SDL001,1.1"]


def test_final_csv_does_not_overwrite(tmp_path):
    (tmp_path / "x.csv").write_text("既存")
    with pytest.raises(FileExistsError):
        _write(tmp_path, _info())
    assert (tmp_path / "x.csv").read_text() == "既存"


def test_partial_writer_flushes_each_row(tmp_path):
    """8 章：1 行ごとに flush され、閉じる前でも読める"""
    p = tmp_path / "a_partial.csv"
    w = PartialWriter(p)
    w.append(Sample(START, 0.0, 4.1, 1.0, 4.1, 0.0, 0.0))
    assert p.read_bytes().count(b"\r\n") == 2
    w.close()


def test_format_interval():
    assert recorder.format_interval(1.0) == "1.0"
    assert recorder.format_interval(0.25) == "0.25"
    assert recorder.format_interval(60) == "60.0"


def test_check_writable(tmp_path):
    recorder.check_writable(tmp_path)
    with pytest.raises(OSError):
        recorder.check_writable(tmp_path / "なし")


def test_find_partial_files(tmp_path):
    """一時ファイルは <ベース名>_partial.csv。v1.0.5 までの <ベース名>.partial.csv も見つける"""
    (tmp_path / "a_partial.csv").write_text("x")
    (tmp_path / "b.partial.csv").write_text("x")
    (tmp_path / "c.csv").write_text("x")
    assert recorder.find_partial_files(tmp_path) == [tmp_path / "a_partial.csv", tmp_path / "b.partial.csv"]


def test_model_dirs(tmp_path):
    """出力フォルダは型番ごとのフォルダの中に作る。型番なしは「型番なし」。破棄で空になれば型番のフォルダも消す"""
    assert recorder.model_dir_name("NCR18650B") == "NCR18650B"
    assert recorder.model_dir_name('a/b:c*?') == "a_b_c__" and recorder.model_dir_name("  ") == "型番なし"
    run = recorder.create_run_dir(tmp_path, "20261216_1000_SDL_400mA_3000mV", "TSL24026")
    assert run == tmp_path / "TSL24026" / "20261216_1000_SDL_400mA_3000mV"
    assert recorder.create_run_dir(tmp_path, "20261216_1000_SDL_400mA_3000mV", "TSL24026").name.endswith("_2")
    (run / "x_partial.csv").write_text("x")
    assert recorder.find_partial_files(tmp_path) == [run / "x_partial.csv"]
    other = recorder.create_run_dir(tmp_path, "20261216_1001_SDL_400mA_3000mV", "")
    assert other.parent.name == "型番なし"
    recorder.remove_dir_if_empty(other, tmp_path)
    assert not (tmp_path / "型番なし").exists()  # 空になった型番のフォルダも消す
    (run / "x_partial.csv").unlink()
    recorder.remove_dir_if_empty(run, tmp_path)
    assert (tmp_path / "TSL24026").exists()  # ほかの出力（_2）が残っていれば型番のフォルダは消さない
    assert recorder.create_run_dir(tmp_path, "plain").parent == tmp_path  # model を渡さなければ従来どおり


def test_file_base_name_with_number():
    """番号はファイル名だけに _no<番号> として付ける（フォルダ名には入れない）。未入力なら付けない"""
    assert recorder.file_base_name("20261001_1430_SDL_400mA_3000mV_pa", "3") == "20261001_1430_SDL_400mA_3000mV_pa_no3"
    assert recorder.file_base_name("20261001_1430_SDL_400mA_3000mV_pa", "") == "20261001_1430_SDL_400mA_3000mV_pa"
    assert recorder.file_base_name("20261001_1430_SDL_400mA_3000mV_pa_2", "a-1") == \
        "20261001_1430_SDL_400mA_3000mV_pa_2_noa-1"


def test_name_when_value_missing():
    """待機中の表示で値が未入力・不正なら ? にする"""
    assert recorder.name_from("YYYYMMDD_HHMM", "CC", None, 3.0, None) == "YYYYMMDD_HHMM_SDL_?mA_3000mV"
    assert recorder.name_from("YYYYMMDD_HHMM", "CP", 1.5, None, "Spard") == "YYYYMMDD_HHMM_SDL_CP_1500mW_?mV_sp"


def test_run_dir_name_and_suffix(tmp_path):
    """出力フォルダは make_base_name の名前。同名があれば _2, _3 …"""
    name = recorder.make_base_name(START, "CC", 0.4, 3.0, "Panasonic")
    first = recorder.create_run_dir(tmp_path, name)
    assert first == tmp_path / "20261001_1430_SDL_400mA_3000mV_pa" and first.is_dir()
    assert recorder.create_run_dir(tmp_path, name) == tmp_path / f"{name}_2"
    (tmp_path / f"{name}_3").write_text("同名のファイル")
    assert recorder.create_run_dir(tmp_path, name) == tmp_path / f"{name}_4"


def test_remove_dir_if_empty(tmp_path):
    empty, used = tmp_path / "a", tmp_path / "b"
    empty.mkdir()
    used.mkdir()
    (used / "x.csv").write_text("x")
    recorder.remove_dir_if_empty(empty)
    recorder.remove_dir_if_empty(used)
    assert not empty.exists() and used.exists()


def test_find_partial_files_in_run_dirs(tmp_path):
    """起動時の検出は出力フォルダ（*_SDL*）の中も見る"""
    for name in ("20261001_1430_SDL_2", "20261001_1430_SDL_400mA_3000mV_pa"):  # v1.1.1 までの名前と今の名前
        run = tmp_path / name
        run.mkdir()
        (run / f"{name}_partial.csv").write_text("x")
        (run / f"{name}.csv").write_text("x")
    other = tmp_path / "other"
    other.mkdir()
    (other / "z_partial.csv").write_text("x")
    assert recorder.find_partial_files(tmp_path) == [
        tmp_path / "20261001_1430_SDL_2" / "20261001_1430_SDL_2_partial.csv",
        tmp_path / "20261001_1430_SDL_400mA_3000mV_pa" / "20261001_1430_SDL_400mA_3000mV_pa_partial.csv"]


def test_sanitize_number():
    """英字は小文字に、半角の英数字と - _ 以外は捨てる。最大 20 文字"""
    assert recorder.sanitize_number("A-12_b") == "a-12_b"
    assert recorder.sanitize_number("No.3 あ／x") == "no3x"
    assert recorder.sanitize_number("１２3") == "3"
    assert recorder.sanitize_number("x" * 25) == "x" * 20

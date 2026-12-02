"""配線チェック（wiring_check.py）をシミュレータで確かめる"""

import pytest

from arduino_client import ArduinoClient
from fake_arduino import FakeArduino
from sdl_client import SDLClient
from wiring_check import NG, OK, SKIP, WARN, WiringCheck

K = 0.05  # 待ち時間を 1/20 に


@pytest.fixture
def bench(fake):
    fake.remaining_mah = fake.capacity_mah * 0.5
    ard = FakeArduino(port=0, sdl=fake, term_ma=50).start()
    sdl = SDLClient("127.0.0.1", fake.port)
    sdl.connect()
    a = ArduinoClient(ard.url, boot_wait=0)
    a.connect()
    yield fake, ard, sdl, a
    a.close()
    sdl.close()
    ard.stop()


def run(sdl, a, **kw):
    updates = []
    check = WiringCheck(sdl, a, cutoff=3.0, timing_scale=K, on_update=lambda item: updates.append(item.key), **kw)
    result = check.run()
    return {i.key: i for i in result.items}, result, updates


def test_all_ok(bench):
    fake, ard, sdl, a = bench
    fake.von = 1.5
    items, result, updates = run(sdl, a)
    assert {k: i.status for k, i in items.items()} == dict.fromkeys(items, OK)
    assert result.ok and result.summary() == "配線チェック: すべて OK"
    assert "BQ27426 +" in items["charge"].detail and "SDL 0.100 A" in items["discharge"].detail
    assert updates[0] == "arduino" and updates[-1] == "discharge_stop"
    # 最後は負荷 OFF・給電 OFF、Von は元どおり
    assert not fake.load_on and not ard.charge_enabled and fake.von == 1.5


def test_i2c_error_skips_gauge_checks(bench):
    fake, ard, sdl, a = bench
    ard.gauge_ok = False
    items, result, _ = run(sdl, a)
    assert items["i2c"].status == NG and "A4（SDA）" in items["i2c"].hint
    assert "NACK_ADDR" in items["i2c"].detail and "0x55）が応答しません" in items["i2c"].hint
    assert [items[k].status for k in ("voltage", "charge", "charge_stop")] == [SKIP] * 3
    assert items["discharge"].status == WARN  # SDL の電流だけ確かめる
    assert not result.ok and "BQ27426 との通信" in result.summary()


def test_charge_does_not_flow(bench):
    fake, ard, sdl, a = bench
    ard.charge_dead = True
    items, _, _ = run(sdl, a)
    assert items["charge"].status == NG and "EN1・EN2" in items["charge"].hint
    assert items["charge_stop"].status == OK and items["discharge"].status == OK


def test_charge_does_not_stop(bench):
    fake, ard, sdl, a = bench
    ard.stuck_charge = True
    items, _, _ = run(sdl, a)
    assert items["charge"].status == OK
    assert items["charge_stop"].status == NG and "HIGH" in items["charge_stop"].hint


def test_load_bypasses_sense_resistor(bench):
    fake, ard, sdl, a = bench
    ard.load_bypass = True
    items, _, _ = run(sdl, a)
    assert items["discharge"].status == NG and "センス抵抗を電流が通る位置" in items["discharge"].hint
    assert not fake.load_on


def test_stop_midway_turns_everything_off(bench):
    fake, ard, sdl, a = bench
    check = None

    def on_update(item):
        if item.key == "charge" and item.status == "確認中":
            check.request_stop()

    check = WiringCheck(sdl, a, cutoff=3.0, timing_scale=K, on_update=on_update)
    result = check.run()
    assert result.stopped and not result.ok
    assert all(i.status == SKIP for i in result.items[4:])
    assert not ard.charge_enabled and not fake.load_on


def test_i2c_hint_by_reason():
    from wiring_check import i2c_hint

    assert "が応答しません" in i2c_hint("BQ27426 を読めません: I2C NACK_ADDR 0x04", "I2C NONE")
    assert "0x6B の機器はいますが" in i2c_hint("BQ27426 を読めません: I2C NACK_ADDR 0x04", "I2C 0x6B")
    assert "LOW のまま" in i2c_hint("BQ27426 を読めません: I2C TIMEOUT 0x04")
    assert "途中で失敗" in i2c_hint("BQ27426 を読めません: I2C SHORT 0x04", "I2C 0x55")
    assert "スケッチ 1.2 以降" in i2c_hint("BQ27426 を読めません: I2C")  # 古いスケッチ
    every = "I2C " + " ".join(f"0x{a:02X}" for a in range(1, 127))
    assert "SDA が LOW（0 V）のまま" in i2c_hint("BQ27426 を読めません: I2C NACK_DATA 0x04", every)

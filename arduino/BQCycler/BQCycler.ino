// BQCycler: SDL_CycleLogger から USB シリアルで命令を受けて、
//   ・BQ51013B のワイヤレス給電を ON/OFF する（EN1/EN2 を 2N3904 で駆動）
//   ・BQ27426（燃料ゲージ）の電圧・平均電流・SOC などを I2C で読む
// 対象: Arduino Uno（R4 WiFi・R4 Minima・R3）。BQ27426 は A4（SDA）・A5（SCL）の I2C「Wire」につなぐ
//       （SDA・SCL は 5.1kΩ で 5V へプルアップ。BQ27426 の SDA・SCL の絶対最大定格は 6V）
//
// 配線（README.md の「SDL_CycleLogger」）:
//   CHG_PIN ─[1kΩ]─ 2N3904 のベース。コレクタは EN1/EN2（3.3V へ 10kΩ でプルアップ）、エミッタは GND
//   CHG_PIN が HIGH → 2N3904 ON → EN1/EN2 LOW → 給電する
//   CHG_PIN が LOW  → 2N3904 OFF → EN1/EN2 HIGH → 給電を止める（EPT 0x01）
//   プルアップの 3.3V と Arduino の電源は BQ51013B の出力から取らないこと（止めると電源が落ちて給電が再開する）
//
// 命令（PC → Arduino、改行は LF。応答も 1 行）:
//   *IDN?    → BQCYCLER,1.2
//   CHG ON   → OK      給電を許可
//   CHG OFF  → OK      給電を停止
//   CHG?     → ON / OFF
//   READ?    → V=4061,I=512,SOC=85,SOH=97,RM=1800,FCC=2100,T=2981（mV, mA（充電がプラス）, %, %, mAh, mAh, 0.1K）
//              SOH は BQ27426 がまだ求めていない（状態が 0）・読めないとき -1
//              読めないときは ERR I2C <理由> <コマンド>（理由: NACK_ADDR = アドレスに応答なし、NACK_DATA、
//              BUS = バスエラー、TIMEOUT、SHORT = 2 バイト読めない、E<番号> = その他）例: ERR I2C NACK_ADDR 0x04
//   I2C?     → I2C 0x55 / I2C NONE   I2C バスにいる機器のアドレス（配線の確認用。BQ27426 は 0x55）
// 起動直後は給電を停止にする。PC から命令が来ないあいだは最後の状態を保つ。

#include <Wire.h>

const int CHG_PIN = 7;            // 2N3904 のベースへ（1kΩ を通して）
const uint8_t BQ27426_ADDR = 0x55;
#define GAUGE_WIRE Wire           // A4/A5。Uno R4 WiFi の Qwiic コネクタ（3.3V）を使うときは Wire1 にする

// BQ27426 の標準コマンド（2 バイト、リトルエンディアン）
const uint8_t CMD_TEMPERATURE = 0x02;  // 0.1 K
const uint8_t CMD_VOLTAGE = 0x04;      // mV
const uint8_t CMD_REMAINING = 0x0C;    // mAh
const uint8_t CMD_FULL = 0x0E;         // mAh
const uint8_t CMD_AVG_CURRENT = 0x10;  // mA（符号つき）
const uint8_t CMD_SOC = 0x1C;          // %
const uint8_t CMD_SOH = 0x20;          // 下位バイト: SOH [%]、上位バイト: 状態（0 = まだ求めていない）

bool chargeOn = false;
String line;

void setCharge(bool on) {
  chargeOn = on;
  digitalWrite(CHG_PIN, on ? HIGH : LOW);
}

const char *i2cError = "";        // 最後に読めなかった理由（ERR I2C で返す）
uint8_t i2cErrorCmd = 0;
char i2cErrorText[8];

// BQ27426 の 2 バイトのコマンドを読む。失敗したら i2cError に理由を入れて false
bool readWord(uint8_t cmd, uint16_t &value) {
  GAUGE_WIRE.beginTransmission(BQ27426_ADDR);
  GAUGE_WIRE.write(cmd);
  uint8_t err = GAUGE_WIRE.endTransmission();
  delayMicroseconds(100);  // BQ27426 は通信と通信の間に 66µs 以上あける
  i2cErrorCmd = cmd;
  if (err != 0) {
    switch (err) {
      case 2: i2cError = "NACK_ADDR"; break;
      case 3: i2cError = "NACK_DATA"; break;
      case 4: i2cError = "BUS"; break;
      case 5: i2cError = "TIMEOUT"; break;
      default: snprintf(i2cErrorText, sizeof(i2cErrorText), "E%u", err); i2cError = i2cErrorText;
    }
    return false;
  }
  uint8_t n = GAUGE_WIRE.requestFrom(BQ27426_ADDR, (uint8_t)2);
  delayMicroseconds(100);
  if (n != 2) {
    while (GAUGE_WIRE.available() > 0) GAUGE_WIRE.read();
    i2cError = "SHORT";
    return false;
  }
  uint8_t lo = GAUGE_WIRE.read();
  uint8_t hi = GAUGE_WIRE.read();
  value = (uint16_t)lo | ((uint16_t)hi << 8);
  return true;
}

void replyI2cError() {
  Serial.print("ERR I2C ");
  Serial.print(i2cError);
  Serial.print(" 0x");
  if (i2cErrorCmd < 0x10) Serial.print('0');
  Serial.println(i2cErrorCmd, HEX);
}

// I2C バスにいる機器のアドレスを返す（配線の確認用）
void replyScan() {
  bool found = false;
  Serial.print("I2C");
  for (uint8_t addr = 1; addr < 127; addr++) {
    GAUGE_WIRE.beginTransmission(addr);
    if (GAUGE_WIRE.endTransmission() == 0) {
      Serial.print(" 0x");
      if (addr < 0x10) Serial.print('0');
      Serial.print(addr, HEX);
      found = true;
    }
    delayMicroseconds(100);
  }
  Serial.println(found ? "" : " NONE");
}

void replyReading() {
  uint16_t v, i, soc, soh, rm, fcc, t;
  if (!readWord(CMD_VOLTAGE, v) || !readWord(CMD_AVG_CURRENT, i) || !readWord(CMD_SOC, soc) ||
      !readWord(CMD_REMAINING, rm) || !readWord(CMD_FULL, fcc) || !readWord(CMD_TEMPERATURE, t)) {
    replyI2cError();
    return;
  }
  if (!readWord(CMD_SOH, soh)) soh = 0;  // SOH だけ読めないときは -1 を返す（ほかの値は返す）
  Serial.print("V="); Serial.print(v);
  Serial.print(",I="); Serial.print((int16_t)i);
  Serial.print(",SOC="); Serial.print(soc);
  Serial.print(",SOH="); Serial.print((soh >> 8) == 0 ? -1 : (int)(soh & 0xFF));
  Serial.print(",RM="); Serial.print(rm);
  Serial.print(",FCC="); Serial.print(fcc);
  Serial.print(",T="); Serial.println(t);
}

void handle(String cmd) {
  cmd.trim();
  cmd.toUpperCase();
  if (cmd == "*IDN?") {
    Serial.println("BQCYCLER,1.2");
  } else if (cmd == "CHG ON") {
    setCharge(true);
    Serial.println("OK");
  } else if (cmd == "CHG OFF") {
    setCharge(false);
    Serial.println("OK");
  } else if (cmd == "CHG?") {
    Serial.println(chargeOn ? "ON" : "OFF");
  } else if (cmd == "READ?") {
    replyReading();
  } else if (cmd == "I2C?") {
    replyScan();
  } else if (cmd.length() > 0) {
    Serial.println("ERR UNKNOWN");
  }
}

void setup() {
  pinMode(CHG_PIN, OUTPUT);
  setCharge(false);  // 起動直後は給電を止める
  Serial.begin(115200);
  GAUGE_WIRE.begin();
  GAUGE_WIRE.setClock(100000);
}

void loop() {
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\n') {
      handle(line);
      line = "";
    } else if (c != '\r' && line.length() < 64) {
      line += c;
    }
  }
}

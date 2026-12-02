// BQCycler: SDL_CycleLogger から USB シリアルで命令を受けて、
//   ・BQ51013B のワイヤレス給電を ON/OFF する（EN1/EN2 を 2N3904 で駆動）
//   ・BQ27426（燃料ゲージ）の電圧・平均電流・SOC などを I2C で読む
// 対象: Arduino Uno（R4 WiFi・R4 Minima・R3）。BQ27426 は SDA（A4）・SCL（A5）ピンにつなぐ
//       （SDA・SCL は 5.1kΩ で 5V へプルアップ。BQ27426 の SDA・SCL の絶対最大定格は 6V）
//
// 配線（README.md の「SDL_CycleLogger」）:
//   CHG_PIN ─[1kΩ]─ 2N3904 のベース。コレクタは EN1/EN2（3.3V へ 10kΩ でプルアップ）、エミッタは GND
//   CHG_PIN が HIGH → 2N3904 ON → EN1/EN2 LOW → 給電する
//   CHG_PIN が LOW  → 2N3904 OFF → EN1/EN2 HIGH → 給電を止める（EPT 0x01）
//   プルアップの 3.3V と Arduino の電源は BQ51013B の出力から取らないこと（止めると電源が落ちて給電が再開する）
//
// 命令（PC → Arduino、改行は LF。応答も 1 行）:
//   *IDN?    → BQCYCLER,1.4
//   CHG ON   → OK      給電を許可
//   CHG OFF  → OK      給電を停止
//   CHG?     → ON / OFF
//   READ?    → V=4061,I=512,SOC=85,SOH=97,RM=1800,FCC=2100,T=2981（mV, mA（充電がプラス）, %, %, mAh, mAh, 0.1K）
//              SOH は BQ27426 がまだ求めていない（状態が 0）・読めないとき -1
//              読めないときは ERR I2C <理由> <コマンド>（理由: NACK_ADDR = アドレスに応答なし、NACK_DATA、
//              BUS = バスエラー、TIMEOUT、SHORT = 2 バイト読めない、E<番号> = その他）例: ERR I2C NACK_ADDR 0x04
//   I2C?     → I2C 0x55 / I2C NONE   I2C バスにいる機器のアドレス（配線の確認用。BQ27426 は 0x55）
//   STAT?    → RETRY=<回数>   BQ27426 を読み直した回数（起動してからの合計。通信の調子を見る用）
//   READ? は 1 つの値につき 3 回まで読み直す（それでも読めないときだけ ERR I2C）
// 起動直後は給電を停止にする。PC から命令が来ないあいだは最後の状態を保つ。

// I2C の方式: GAUGE_SOFT_I2C が 1 なら SDA・SCL ピンを直接動かして通信する（ソフトウェア I2C）。
//   Arduino UNO R4 の Wire では BQ27426 が応答しない例があったため、こちらを標準にする（R3 でも動く）。
//   0 にすると Wire（GAUGE_WIRE）を使う。
#define GAUGE_SOFT_I2C 1

#include <Wire.h>

const int CHG_PIN = 7;            // 2N3904 のベースへ（1kΩ を通して）
const uint8_t BQ27426_ADDR = 0x55;
#define GAUGE_WIRE Wire           // GAUGE_SOFT_I2C が 0 のとき。Uno R4 WiFi の Qwiic（3.3V）なら Wire1
const int SDA_P = A4;             // GAUGE_SOFT_I2C が 1 のとき。SDA ピンと同じ信号
const int SCL_P = A5;             // SCL ピンと同じ信号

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

#if GAUGE_SOFT_I2C
// ---- ソフトウェア I2C（約 25kHz。SDA・SCL は外付けのプルアップで HIGH にし、LOW のときだけ出力する）----
const unsigned long STRETCH_LIMIT_US = 50000;  // BQ27426 が SCL を LOW に保つ（クロックストレッチ）のを待つ上限

void lineHigh(int p) { pinMode(p, INPUT); }
void lineLow(int p) { digitalWrite(p, LOW); pinMode(p, OUTPUT); }
void half() { delayMicroseconds(20); }

// SCL を離して HIGH になるのを待つ（BQ27426 が SCL を引き延ばすことがある）。時間切れなら false
bool sclHigh() {
  lineHigh(SCL_P);
  unsigned long t0 = micros();
  while (digitalRead(SCL_P) == LOW) {
    if (micros() - t0 > STRETCH_LIMIT_US) return false;
  }
  return true;
}

bool i2cStart() {
  lineHigh(SDA_P);
  if (!sclHigh()) return false;
  half();
  if (digitalRead(SDA_P) == LOW) return false;  // SDA が LOW のまま
  lineLow(SDA_P); half();
  lineLow(SCL_P); half();
  return true;
}

void i2cStop() {
  lineLow(SDA_P); half();
  sclHigh(); half();
  lineHigh(SDA_P); half();
}

// 1 バイト送る。戻り値 0: 相手の返事あり、1: 返事なし、2: SCL の時間切れ
uint8_t i2cWrite(uint8_t b) {
  for (int i = 7; i >= 0; i--) {
    if (b & (1 << i)) lineHigh(SDA_P); else lineLow(SDA_P);
    half();
    if (!sclHigh()) return 2;
    half();
    lineLow(SCL_P);
  }
  lineHigh(SDA_P); half();
  if (!sclHigh()) return 2;
  half();
  bool ack = digitalRead(SDA_P) == LOW;
  lineLow(SCL_P); half();
  return ack ? 0 : 1;
}

// 1 バイト受け取る。ack が true なら続けて読む（返事を返す）、false なら最後のバイト
bool i2cRead(uint8_t &b, bool ack) {
  b = 0;
  lineHigh(SDA_P);
  for (int i = 0; i < 8; i++) {
    half();
    if (!sclHigh()) return false;
    half();
    b = (b << 1) | (digitalRead(SDA_P) == HIGH ? 1 : 0);
    lineLow(SCL_P);
  }
  if (ack) lineLow(SDA_P); else lineHigh(SDA_P);
  half();
  if (!sclHigh()) return false;
  half();
  lineLow(SCL_P);
  lineHigh(SDA_P); half();
  return true;
}

// 止まった相手を戻す（SDA が LOW のままなら SCL を 9 回動かしてからストップ）
void i2cRecover() {
  lineHigh(SDA_P);
  lineHigh(SCL_P);
  for (int i = 0; i < 9 && digitalRead(SDA_P) == LOW; i++) {
    lineLow(SCL_P); half(); half();
    lineHigh(SCL_P); half(); half();
  }
  i2cStop();
}

void gaugeBegin() { i2cRecover(); }

// アドレスだけ呼ぶ（I2C? 用）。0: 返事あり
uint8_t gaugeProbe(uint8_t addr) {
  if (!i2cStart()) { i2cRecover(); return 4; }
  uint8_t r = i2cWrite(addr << 1);
  i2cStop();
  return r == 0 ? 0 : 2;
}

bool fail(const char *reason) {
  i2cError = reason;
  i2cStop();
  delayMicroseconds(100);
  return false;
}

// BQ27426 の 2 バイトのコマンドを 1 回読む。失敗したら i2cError に理由を入れて false
bool readWordOnce(uint8_t cmd, uint16_t &value) {
  i2cErrorCmd = cmd;
  if (!i2cStart()) { i2cRecover(); i2cError = "BUS"; return false; }
  uint8_t r = i2cWrite(BQ27426_ADDR << 1);
  if (r == 1) return fail("NACK_ADDR");
  if (r == 2) return fail("TIMEOUT");
  r = i2cWrite(cmd);
  if (r == 1) return fail("NACK_DATA");
  if (r == 2) return fail("TIMEOUT");
  i2cStop();
  delayMicroseconds(100);  // BQ27426 は通信と通信の間に 66µs 以上あける
  if (!i2cStart()) { i2cRecover(); i2cError = "BUS"; return false; }
  r = i2cWrite((BQ27426_ADDR << 1) | 1);
  if (r == 1) return fail("NACK_ADDR");
  if (r == 2) return fail("TIMEOUT");
  uint8_t lo, hi;
  if (!i2cRead(lo, true) || !i2cRead(hi, false)) return fail("TIMEOUT");
  i2cStop();
  delayMicroseconds(100);
  value = (uint16_t)lo | ((uint16_t)hi << 8);
  return true;
}

#else
// ---- Wire（Arduino の I2C 機能）----
void gaugeBegin() {
  GAUGE_WIRE.begin();
  GAUGE_WIRE.setClock(100000);
}

uint8_t gaugeProbe(uint8_t addr) {
  GAUGE_WIRE.beginTransmission(addr);
  return GAUGE_WIRE.endTransmission();
}

// BQ27426 の 2 バイトのコマンドを 1 回読む。失敗したら i2cError に理由を入れて false
bool readWordOnce(uint8_t cmd, uint16_t &value) {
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
#endif

// 読めなかったら少し待って読み直す（BQ27426 は内部の処理中に返事をしないことがある。雑音で 1 回失敗することもある）
const int READ_TRIES = 3;
uint16_t retryCount = 0;   // 読み直した回数（STAT? で返す。起動してからの合計）

bool readWord(uint8_t cmd, uint16_t &value) {
  for (int k = 0; k < READ_TRIES; k++) {
    if (k > 0) {
      retryCount++;
#if GAUGE_SOFT_I2C
      i2cRecover();
#endif
      delay(5);
    }
    if (readWordOnce(cmd, value)) return true;
  }
  return false;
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
    if (gaugeProbe(addr) == 0) {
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
    Serial.println("BQCYCLER,1.4");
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
  } else if (cmd == "STAT?") {
    Serial.print("RETRY=");
    Serial.println(retryCount);
  } else if (cmd.length() > 0) {
    Serial.println("ERR UNKNOWN");
  }
}

void setup() {
  pinMode(CHG_PIN, OUTPUT);
  setCharge(false);  // 起動直後は給電を止める
  Serial.begin(115200);
  gaugeBegin();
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

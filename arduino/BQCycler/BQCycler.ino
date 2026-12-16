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
//   *IDN?    → BQCYCLER,1.11
//   CHG ON   → OK      給電を許可
//   CHG OFF  → OK      給電を停止
//   CHG?     → ON / OFF
//   READ?    → V=4061,I=512,SOC=85,SOH=97,RM=1800,FCC=2100,T=2981（mV, mA（充電がプラス）, %, %, mAh, mAh, 0.1K）
//              SOH は BQ27426 がまだ求めていない（状態が 0）・読めないとき -1
//              読めないときは ERR I2C <理由> <コマンド>（理由: NACK_ADDR = アドレスに応答なし、NACK_DATA、
//              BUS = バスエラー、TIMEOUT、SHORT = 2 バイト読めない、E<番号> = その他）例: ERR I2C NACK_ADDR 0x04
//   I2C?     → I2C 0x55 / I2C NONE   I2C バスにいる機器のアドレス（配線の確認用。BQ27426 は 0x55）
//   CFG?     → CFG DC=1340,DE=4960,TV=3200,TR=100,SEALED=1,TAPV=4100,VCHG=4190,CHEM=3230,ITPOR=1   BQ27426 の設定（設計容量 mAh・設計エネルギー mWh・
//              終止電圧 mV・Taper Rate 0.1h）と、ロック中か・電源の入り直しで初期値に戻っているか（ITPOR）
//   CFG <DC>,<DE>,<TV>,<TR>[,<CHEM>[,<TAPV>,<VCHG>]] → OK / ERR CFG <段階>   BQ27426 に設定を書く（1〜5 秒かかる）。
//              CHEM はケミストリプロファイルの Chem ID（3230 = 4.35 V（初期値）・1202 = 4.2 V・3142 = 4.4 V）
//   LRN?     → LRN QMAX=<Qmax Cell 0>,US=<Update Status の 16 進>,RA=<Ra0>/<Ra1>/…/<Ra14>   BQ27426 が学習した値
//              （State サブクラス 82 の Qmax Cell 0・Update Status、R_a RAM サブクラス 89 の Ra テーブル 15 点）。1.11 から
//   LRN <QMAX>,<US の 16 進>,<Ra0>/…/<Ra14> → OK / ERR LRN <段階>   学習した値を書き戻す（電源が切れて初期値に戻ったとき）。
//              段階は CFG と同じ（UNSEAL・CFGUPDATE・READ・WRITE・CHECKSUM・VERIFY・SOFTRESET・RANGE・FORMAT）
//   STAT?    → RETRY=<回数>,RST=<回数>,POR=<結果>   読み直した回数・BQ27426 のリセットを見た回数（起動してから）・
//              ITPOR を最後に消そうとした結果（OK / ERR_… / -）
//   READ? の末尾に ,RST=<回数>,FLG=<Flags の 16 進>（BQ27426 のリセットの確認用。下の「リセットの検出」）
//   1.10 から、さらに ,SOHW=<StateOfHealth の 2 バイトそのまま（16 進）>（読めなければ NA）。
//              下位バイト = SOH [%]、上位バイト = 状態。SOH が -1 のままのとき、BQ27426 が実際に何を返しているかを見る
//   READ? は 1 つの値につき 3 回まで読み直す（それでも読めないときだけ ERR I2C）
// 起動直後は給電を停止にする。PC から命令が来ないあいだは最後の状態を保つ。

// I2C の方式: GAUGE_SOFT_I2C が 1 なら SDA・SCL ピンを直接動かして通信する（ソフトウェア I2C）。
//   Arduino UNO R4 の Wire では BQ27426 が応答しない例があったため、こちらを標準にする（R3 でも動く）。
//   0 にすると Wire（GAUGE_WIRE）を使う。
#define GAUGE_SOFT_I2C 1

// BQ27426 のリセットの検出（ITPOR を数えて、正式な手順で消す）。1.5 で入れたが、消す手順のあと BQ27426 が
// 応答しなくなる例があったため、1.6 からは止めておく（0）。1 にすると 1.5 と同じ動き
#define GAUGE_RESET_CHECK 0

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
const unsigned int LINE_MAX = 160;  // 1 行の長さの上限（LRN の書き込みは 100 文字ほどになる）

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

// BQ27426 の 2 バイトのコマンドに書く（Control() の命令用）
bool writeWordOnce(uint8_t cmd, uint16_t value) {
  i2cErrorCmd = cmd;
  if (!i2cStart()) { i2cRecover(); i2cError = "BUS"; return false; }
  if (i2cWrite(BQ27426_ADDR << 1) != 0) return fail("NACK_ADDR");
  if (i2cWrite(cmd) != 0 || i2cWrite(value & 0xFF) != 0 || i2cWrite(value >> 8) != 0) return fail("NACK_DATA");
  i2cStop();
  delayMicroseconds(100);
  return true;
}

// 1 バイトを読む・書く（BQ27426 の設定のブロック用）
bool readByteOnce(uint8_t cmd, uint8_t &value) {
  i2cErrorCmd = cmd;
  if (!i2cStart()) { i2cRecover(); i2cError = "BUS"; return false; }
  if (i2cWrite(BQ27426_ADDR << 1) != 0) return fail("NACK_ADDR");
  if (i2cWrite(cmd) != 0) return fail("NACK_DATA");
  i2cStop();
  delayMicroseconds(100);
  if (!i2cStart()) { i2cRecover(); i2cError = "BUS"; return false; }
  if (i2cWrite((BQ27426_ADDR << 1) | 1) != 0) return fail("NACK_ADDR");
  if (!i2cRead(value, false)) return fail("TIMEOUT");
  i2cStop();
  delayMicroseconds(100);
  return true;
}

bool writeByteOnce(uint8_t cmd, uint8_t value) {
  i2cErrorCmd = cmd;
  if (!i2cStart()) { i2cRecover(); i2cError = "BUS"; return false; }
  if (i2cWrite(BQ27426_ADDR << 1) != 0) return fail("NACK_ADDR");
  if (i2cWrite(cmd) != 0 || i2cWrite(value) != 0) return fail("NACK_DATA");
  i2cStop();
  delayMicroseconds(100);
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

bool writeWordOnce(uint8_t cmd, uint16_t value) {
  i2cErrorCmd = cmd;
  GAUGE_WIRE.beginTransmission(BQ27426_ADDR);
  GAUGE_WIRE.write(cmd);
  GAUGE_WIRE.write((uint8_t)(value & 0xFF));
  GAUGE_WIRE.write((uint8_t)(value >> 8));
  uint8_t err = GAUGE_WIRE.endTransmission();
  delayMicroseconds(100);
  if (err != 0) { i2cError = err == 2 ? "NACK_ADDR" : "NACK_DATA"; return false; }
  return true;
}

bool readByteOnce(uint8_t cmd, uint8_t &value) {
  i2cErrorCmd = cmd;
  GAUGE_WIRE.beginTransmission(BQ27426_ADDR);
  GAUGE_WIRE.write(cmd);
  uint8_t err = GAUGE_WIRE.endTransmission();
  delayMicroseconds(100);
  if (err != 0) { i2cError = err == 2 ? "NACK_ADDR" : "NACK_DATA"; return false; }
  if (GAUGE_WIRE.requestFrom(BQ27426_ADDR, (uint8_t)1) != 1) { i2cError = "SHORT"; return false; }
  value = GAUGE_WIRE.read();
  delayMicroseconds(100);
  return true;
}

bool writeByteOnce(uint8_t cmd, uint8_t value) {
  i2cErrorCmd = cmd;
  GAUGE_WIRE.beginTransmission(BQ27426_ADDR);
  GAUGE_WIRE.write(cmd);
  GAUGE_WIRE.write(value);
  uint8_t err = GAUGE_WIRE.endTransmission();
  delayMicroseconds(100);
  if (err != 0) { i2cError = err == 2 ? "NACK_ADDR" : "NACK_DATA"; return false; }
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

bool writeWord(uint8_t cmd, uint16_t value) {
  for (int k = 0; k < READ_TRIES; k++) {
    if (k > 0) {
      retryCount++;
#if GAUGE_SOFT_I2C
      i2cRecover();
#endif
      delay(5);
    }
    if (writeWordOnce(cmd, value)) return true;
  }
  return false;
}

bool readByte(uint8_t cmd, uint8_t &value) {
  for (int k = 0; k < READ_TRIES; k++) {
    if (k > 0) {
      retryCount++;
#if GAUGE_SOFT_I2C
      i2cRecover();
#endif
      delay(5);
    }
    if (readByteOnce(cmd, value)) return true;
  }
  return false;
}

bool writeByte(uint8_t cmd, uint8_t value) {
  for (int k = 0; k < READ_TRIES; k++) {
    if (k > 0) {
      retryCount++;
#if GAUGE_SOFT_I2C
      i2cRecover();
#endif
      delay(5);
    }
    if (writeByteOnce(cmd, value)) return true;
  }
  return false;
}

// ---- BQ27426 のリセットの検出（Flags の ITPOR）----
// ITPOR は BQ27426 がリセット（電源の入り直し）されると 1 になり、自分では消えない。
// そこで 1 を見たら「リセット 1 回」と数え、正式な手順（ロック解除 → 設定モード → ソフトリセット → 再ロック）で 0 に戻す。
// 次にまた 1 になっていたら、その間にもう一度リセットされたということ。ソフトリセットで設定は変わらない。
const uint8_t CMD_CONTROL = 0x00;
const uint8_t CMD_FLAGS = 0x06;
const uint16_t FLAG_CFGUPMODE = 0x0010;
const uint16_t FLAG_ITPOR = 0x0020;
const uint16_t CTRL_STATUS = 0x0000;
const uint16_t CTRL_SET_CFGUPDATE = 0x0013;
const uint16_t CTRL_SEALED = 0x0020;
const uint16_t CTRL_SOFT_RESET = 0x0042;
const uint16_t UNSEAL_KEY = 0x8000;      // BQ27426 の初期のロック解除キー（2 回書く）
const uint16_t STATUS_SS = 0x2000;       // CONTROL_STATUS の SS（ロック中）

uint16_t resetCount = 0;     // BQ27426 のリセットを見た回数（Arduino が起動してから。起動時に立っていた分は数えない）
bool porChecked = false;     // 起動後の最初の確認が済んだ
const char *porState = "-";  // 最後に ITPOR を消そうとした結果（STAT? で返す）

bool waitFlag(uint16_t mask, bool set, unsigned long ms) {
  unsigned long t0 = millis();
  uint16_t f;
  while (millis() - t0 < ms) {
    if (readWord(CMD_FLAGS, f) && (((f & mask) != 0) == set)) return true;
    delay(20);
  }
  return false;
}

// ITPOR を 0 に戻す。成功したら true
bool clearItpor() {
  uint16_t status;
  if (!writeWord(CMD_CONTROL, CTRL_STATUS) || !readWord(CMD_CONTROL, status)) { porState = "ERR_STATUS"; return false; }
  bool sealed = (status & STATUS_SS) != 0;
  if (sealed && (!writeWord(CMD_CONTROL, UNSEAL_KEY) || !writeWord(CMD_CONTROL, UNSEAL_KEY))) {
    porState = "ERR_UNSEAL"; return false;
  }
  bool ok = writeWord(CMD_CONTROL, CTRL_SET_CFGUPDATE) && waitFlag(FLAG_CFGUPMODE, true, 1000);
  if (!ok) porState = "ERR_CFGUPDATE";
  // 設定モードに入れなくても、入れたときも、ソフトリセットで抜ける（設定モードのままにしない）
  if (!writeWord(CMD_CONTROL, CTRL_SOFT_RESET) || !waitFlag(FLAG_CFGUPMODE, false, 1000)) {
    if (ok) porState = "ERR_SOFTRESET";
    ok = false;
  }
  if (sealed) writeWord(CMD_CONTROL, CTRL_SEALED);
  uint16_t f;
  if (ok && readWord(CMD_FLAGS, f) && (f & FLAG_ITPOR)) { porState = "ERR_STILL_SET"; ok = false; }
  if (ok) porState = "OK";
  return ok;
}

// ---- BQ27426 の設定（State サブクラス 82：設計容量・設計エネルギー・終止電圧・Taper Rate）----
// BQ27426 Technical Reference（SLUUBB0）の State サブクラス。値はビッグエンディアン。
// 設定は BQ27426 の RAM にあり、電源が切れる（電池を外す）と初期値に戻る（そのとき ITPOR が 1 になる）。
const uint8_t CMD_BLOCK_CTRL = 0x61;   // BlockDataControl
const uint8_t CMD_BLOCK_CLASS = 0x3E;  // DataBlockClass
const uint8_t CMD_BLOCK = 0x3F;        // DataBlock
const uint8_t CMD_BLOCK_DATA = 0x40;   // BlockData（0x40〜0x5F の 32 バイト）
const uint8_t CMD_BLOCK_SUM = 0x60;    // BlockDataCheckSum
const uint8_t SUBCLASS_STATE = 82;
const uint8_t OFF_DC = 6;    // Design Capacity [mAh]
const uint8_t OFF_DE = 8;    // Design Energy [mWh]
const uint8_t OFF_TV = 10;   // Terminate Voltage [mV]
const uint8_t OFF_TR = 21;   // Taper Rate [0.1 h]
// ケミストリプロファイル（BQ27426 に組み込みの 3 つ）。Chem ID（16 進で読む）と、切り替える Control の命令
const uint16_t CTRL_CHEM_ID = 0x0008;
const uint16_t CHEM_IDS[] = {0x3230, 0x1202, 0x3142};      // 4.35 V（初期値）・4.2 V・4.4 V
const uint16_t CHEM_CMDS[] = {0x0030, 0x0031, 0x0032};     // CHEM_A・CHEM_B・CHEM_C

bool readChemId(uint16_t &id) {
  return writeWord(CMD_CONTROL, CTRL_CHEM_ID) && readWord(CMD_CONTROL, id);
}

bool readStatus(bool &sealed) {
  uint16_t s;
  if (!writeWord(CMD_CONTROL, CTRL_STATUS) || !readWord(CMD_CONTROL, s)) return false;
  sealed = (s & STATUS_SS) != 0;
  return true;
}

// ロック中ならロックを解く。戻り値: エラーの段階（成功なら nullptr）。wasSealed に元の状態
const char *unsealIfNeeded(bool &wasSealed) {
  if (!readStatus(wasSealed)) return "STATUS";
  if (!wasSealed) return nullptr;
  bool still;
  if (!writeWord(CMD_CONTROL, UNSEAL_KEY) || !writeWord(CMD_CONTROL, UNSEAL_KEY) || !readStatus(still) || still) {
    return "UNSEAL";
  }
  return nullptr;
}

// Chem Data サブクラス（109）：充電の終わりの電圧（V at Chg Term）・満充電と判断する電圧の下限（Taper Voltage）[mV]
const uint8_t SUBCLASS_CHEM_DATA = 109;
const uint8_t OFF_VCHG = 6;   // V at Chg Term（初期値 4190）
const uint8_t OFF_TAPV = 8;   // Taper Voltage（初期値 4100）

// サブクラスのブロック 0（32 バイト）を読む
bool readBlock(uint8_t subclass, uint8_t *buf) {
  if (!writeByte(CMD_BLOCK_CTRL, 0x00) || !writeByte(CMD_BLOCK_CLASS, subclass) || !writeByte(CMD_BLOCK, 0x00)) {
    return false;
  }
  delay(5);
  for (uint8_t i = 0; i < 32; i++) {
    if (!readByte(CMD_BLOCK_DATA + i, buf[i])) return false;
  }
  return true;
}

bool readStateBlock(uint8_t *buf) { return readBlock(SUBCLASS_STATE, buf); }

uint16_t be16(const uint8_t *buf, uint8_t off) { return ((uint16_t)buf[off] << 8) | buf[off + 1]; }

void put16(uint8_t *buf, uint8_t off, uint16_t v) {
  buf[off] = v >> 8;
  buf[off + 1] = v & 0xFF;
}

// CFG? → CFG DC=1340,DE=4960,TV=3200,TR=100,SEALED=1,ITPOR=1
void replyConfig() {
  bool sealed = false;
  const char *err = unsealIfNeeded(sealed);
  uint8_t buf[32];
  if (!err && !readStateBlock(buf)) err = "READ";
  uint8_t chemBuf[32];
  bool chemOk = !err && readBlock(SUBCLASS_CHEM_DATA, chemBuf);
  uint16_t flags = 0;
  bool haveFlags = readWord(CMD_FLAGS, flags);
  if (sealed) writeWord(CMD_CONTROL, CTRL_SEALED);
  if (err) {
    Serial.print("ERR CFG ");
    Serial.println(err);
    return;
  }
  Serial.print("CFG DC="); Serial.print(be16(buf, OFF_DC));
  Serial.print(",DE="); Serial.print(be16(buf, OFF_DE));
  Serial.print(",TV="); Serial.print(be16(buf, OFF_TV));
  Serial.print(",TR="); Serial.print(be16(buf, OFF_TR));
  Serial.print(",SEALED="); Serial.print(sealed ? 1 : 0);
  if (chemOk) {
    Serial.print(",TAPV="); Serial.print(be16(chemBuf, OFF_TAPV));
    Serial.print(",VCHG="); Serial.print(be16(chemBuf, OFF_VCHG));
  }
  uint16_t chem;
  Serial.print(",CHEM=");
  if (readChemId(chem)) Serial.print(chem, HEX); else Serial.print("NA");
  Serial.print(",ITPOR=");
  if (haveFlags) Serial.println((flags & FLAG_ITPOR) ? 1 : 0); else Serial.println(-1);
}

// 設定モードに入る → fn → ソフトリセットで抜ける。戻り値: エラーの段階（成功なら nullptr）
const char *inConfigMode(const char *(*fn)(void *), void *arg) {
  const char *err = nullptr;
  if (!writeWord(CMD_CONTROL, CTRL_SET_CFGUPDATE) || !waitFlag(FLAG_CFGUPMODE, true, 1500)) err = "CFGUPDATE";
  if (!err) err = fn(arg);
  // 設定モードのままにしない
  if (!writeWord(CMD_CONTROL, CTRL_SOFT_RESET) || !waitFlag(FLAG_CFGUPMODE, false, 1500)) {
    if (!err) err = "SOFTRESET";
  }
  return err;
}

const char *sendChemCommand(void *arg) {
  uint16_t cmd = *(uint16_t *)arg;
  return writeWord(CMD_CONTROL, cmd) ? nullptr : "CHEM";
}

// 設定モードの中で、サブクラスのブロック 0 の 2 バイトの値（ビッグエンディアン）を書き、チェックサムを書いて読み戻す
const char *writeBlockValues(uint8_t subclass, const uint8_t *offs, const uint16_t *vals, uint8_t n) {
  uint8_t buf[32];
  if (!readBlock(subclass, buf)) return "READ";
  for (uint8_t k = 0; k < n; k++) {
    put16(buf, offs[k], vals[k]);
    if (!writeByte(CMD_BLOCK_DATA + offs[k], buf[offs[k]]) || !writeByte(CMD_BLOCK_DATA + offs[k] + 1, buf[offs[k] + 1])) {
      return "WRITE";
    }
  }
  uint8_t sum = 0;
  for (uint8_t i = 0; i < 32; i++) sum += buf[i];
  if (!writeByte(CMD_BLOCK_SUM, 255 - sum)) return "CHECKSUM";
  delay(10);
  uint8_t back[32];
  if (!readBlock(subclass, back)) return "VERIFY";
  for (uint8_t k = 0; k < n; k++) {
    if (be16(back, offs[k]) != vals[k]) return "VERIFY";
  }
  return nullptr;
}

// CFG <DC>,<DE>,<TV>,<TR>[,<CHEM>[,<TAPV>,<VCHG>]] → OK / ERR CFG <段階>
// TAPV・VCHG は Chem Data の Taper Voltage・V at Chg Term [mV]（CHEM のあとに 2 つとも付ける）
// CHEM（3230・1202・3142）を付けると、ケミストリプロファイルが違うときは先に切り替える
// （切り替えはソフトリセットで有効になるので、切り替え → 設定の書き込み の 2 回に分ける）
// 手順: ロック解除 → 設定モード（SET_CFGUPDATE）→ ブロックを読む → 変える値を書く → チェックサム → 読み戻して確かめる
//       → ソフトリセットで設定モードを抜ける（失敗しても必ず送る）→ 元がロック中ならロックし直す
void writeConfig(const String &args) {
  long dc, de, tv, tr, tapv = 0, vchg = 0;
  unsigned int chemWant = 0;
  int n = sscanf(args.c_str(), "%ld,%ld,%ld,%ld,%x,%ld,%ld", &dc, &de, &tv, &tr, &chemWant, &tapv, &vchg);
  if (n != 4 && n != 5 && n != 7) { Serial.println("ERR CFG FORMAT"); return; }
  if (n == 7 && (tapv < 3000 || tapv > 4500 || vchg < 3500 || vchg > 4500)) { Serial.println("ERR CFG RANGE"); return; }
  int chemIndex = -1;
  if (n >= 5) {
    for (int k = 0; k < 3; k++) if (CHEM_IDS[k] == chemWant) chemIndex = k;
    if (chemIndex < 0) { Serial.println("ERR CFG RANGE"); return; }
  }
  if (dc < 1 || dc > 32767 || de < 0 || de > 32767 || tv < 2500 || tv > 3700 || tr < 0 || tr > 2000) {
    Serial.println("ERR CFG RANGE");
    return;
  }
  bool sealed = false;
  const char *err = unsealIfNeeded(sealed);
  if (err) {
    if (sealed) writeWord(CMD_CONTROL, CTRL_SEALED);
    Serial.print("ERR CFG "); Serial.println(err);
    return;
  }
  // ケミストリプロファイルの切り替え（違うときだけ）
  uint16_t chemNow = 0;
  if (chemIndex >= 0 && (!readChemId(chemNow) || chemNow != CHEM_IDS[chemIndex])) {
    uint16_t cmd = CHEM_CMDS[chemIndex];
    err = inConfigMode(sendChemCommand, &cmd);
    if (!err && (!readChemId(chemNow) || chemNow != CHEM_IDS[chemIndex])) err = "CHEM";
  }
  if (!err && (!writeWord(CMD_CONTROL, CTRL_SET_CFGUPDATE) || !waitFlag(FLAG_CFGUPMODE, true, 1500))) err = "CFGUPDATE";
  if (!err) {
    const uint8_t offs[] = {OFF_DC, OFF_DE, OFF_TV, OFF_TR};
    const uint16_t vals[] = {(uint16_t)dc, (uint16_t)de, (uint16_t)tv, (uint16_t)tr};
    err = writeBlockValues(SUBCLASS_STATE, offs, vals, 4);
  }
  if (!err && n == 7) {  // ケミストリを切り替えたあとに書く（切り替えで Chem Data が初期値に戻るため）
    const uint8_t offs[] = {OFF_TAPV, OFF_VCHG};
    const uint16_t vals[] = {(uint16_t)tapv, (uint16_t)vchg};
    err = writeBlockValues(SUBCLASS_CHEM_DATA, offs, vals, 2);
  }
  // 設定モードのままにしない
  if (!writeWord(CMD_CONTROL, CTRL_SOFT_RESET) || !waitFlag(FLAG_CFGUPMODE, false, 1500)) {
    if (!err) err = "SOFTRESET";
  }
  if (sealed) writeWord(CMD_CONTROL, CTRL_SEALED);
  if (err) {
    Serial.print("ERR CFG "); Serial.println(err);
  } else {
    Serial.println("OK");
  }
}

// ---- 学習した値（LRN? / LRN）----
// Qmax Cell 0（State の 0〜1）・Update Status（State の 2）・Ra テーブル（R_a RAM サブクラス 89 の 0〜29、15 点）。
// どれも BQ27426 の RAM にあり、電源が切れると初期値に戻る。PC に保存しておき、初期値に戻ったら書き戻す
const uint8_t SUBCLASS_RA = 89;
const uint8_t OFF_QMAX = 0;
const uint8_t OFF_US = 2;
const uint8_t RA_POINTS = 15;

void replyLearned() {
  bool sealed = false;
  const char *err = unsealIfNeeded(sealed);
  uint8_t st[32], ra[32];
  if (!err && (!readBlock(SUBCLASS_STATE, st) || !readBlock(SUBCLASS_RA, ra))) err = "READ";
  if (sealed) writeWord(CMD_CONTROL, CTRL_SEALED);
  if (err) { Serial.print("ERR LRN "); Serial.println(err); return; }
  Serial.print("LRN QMAX="); Serial.print(be16(st, OFF_QMAX));
  Serial.print(",US="); Serial.print(st[OFF_US], HEX);
  Serial.print(",RA=");
  for (uint8_t k = 0; k < RA_POINTS; k++) {
    if (k) Serial.print('/');
    Serial.print(be16(ra, 2 * k));
  }
  Serial.println();
}

// 設定モードの中で、サブクラスのブロック 0 の start から n バイトを書き、チェックサムを書いて読み戻す
const char *writeBlockBytes(uint8_t subclass, uint8_t start, const uint8_t *bytes, uint8_t n) {
  uint8_t buf[32];
  if (!readBlock(subclass, buf)) return "READ";
  for (uint8_t i = 0; i < n; i++) {
    buf[start + i] = bytes[i];
    if (!writeByte(CMD_BLOCK_DATA + start + i, bytes[i])) return "WRITE";
  }
  uint8_t sum = 0;
  for (uint8_t i = 0; i < 32; i++) sum += buf[i];
  if (!writeByte(CMD_BLOCK_SUM, 255 - sum)) return "CHECKSUM";
  delay(10);
  uint8_t back[32];
  if (!readBlock(subclass, back)) return "VERIFY";
  for (uint8_t i = 0; i < n; i++) {
    if (back[start + i] != bytes[i]) return "VERIFY";
  }
  return nullptr;
}

// LRN <QMAX>,<US>,<Ra0>/…/<Ra14>
void writeLearned(const String &args) {
  int c1 = args.indexOf(','), c2 = args.indexOf(',', c1 + 1);
  if (c1 < 0 || c2 < 0) { Serial.println("ERR LRN FORMAT"); return; }
  long qmax = args.substring(0, c1).toInt();
  long us = strtol(args.substring(c1 + 1, c2).c_str(), nullptr, 16);
  uint16_t ra[RA_POINTS];
  String rest = args.substring(c2 + 1);
  uint8_t count = 0;
  while (rest.length() > 0 && count < RA_POINTS) {
    int s = rest.indexOf('/');
    String part = s < 0 ? rest : rest.substring(0, s);
    long v = part.toInt();
    if (part.length() == 0 || v < 0 || v > 32767) { Serial.println("ERR LRN RANGE"); return; }
    ra[count++] = (uint16_t)v;
    rest = s < 0 ? String("") : rest.substring(s + 1);
  }
  if (count != RA_POINTS || rest.length() > 0) { Serial.println("ERR LRN FORMAT"); return; }
  if (qmax < 1 || qmax > 32767 || us < 0 || us > 0xFF) { Serial.println("ERR LRN RANGE"); return; }
  bool sealed = false;
  const char *err = unsealIfNeeded(sealed);
  if (!err && (!writeWord(CMD_CONTROL, CTRL_SET_CFGUPDATE) || !waitFlag(FLAG_CFGUPMODE, true, 1500))) err = "CFGUPDATE";
  if (!err) {
    const uint8_t st[3] = {(uint8_t)(qmax >> 8), (uint8_t)(qmax & 0xFF), (uint8_t)us};
    err = writeBlockBytes(SUBCLASS_STATE, OFF_QMAX, st, 3);
  }
  if (!err) {
    uint8_t bytes[2 * RA_POINTS];
    for (uint8_t k = 0; k < RA_POINTS; k++) put16(bytes, 2 * k, ra[k]);
    err = writeBlockBytes(SUBCLASS_RA, 0, bytes, 2 * RA_POINTS);
  }
  // 設定モードのままにしない（ロック解除に失敗したときは入っていないが、送っても害はない）
  if (!writeWord(CMD_CONTROL, CTRL_SOFT_RESET) || !waitFlag(FLAG_CFGUPMODE, false, 1500)) {
    if (!err) err = "SOFTRESET";
  }
  if (sealed) writeWord(CMD_CONTROL, CTRL_SEALED);
  if (err) { Serial.print("ERR LRN "); Serial.println(err); } else { Serial.println("OK"); }
}

bool needClear = false;  // ITPOR を消す（READ? の応答を返したあとで行う。PC を待たせないため）

// READ? のたびに呼ぶ。ITPOR が立っていたら数え、消す予約をする
void checkReset(uint16_t flags) {
  if (!(flags & FLAG_ITPOR)) { porChecked = true; return; }
  if (porChecked) resetCount++;  // 起動して最初に見た分（電池をつないだときのもの）は数えない
  porChecked = true;
  needClear = true;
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
  bool haveSoh = readWord(CMD_SOH, soh);
  if (!haveSoh) soh = 0;  // SOH だけ読めないときは -1 を返す（ほかの値は返す）
  uint16_t flags;
  bool haveFlags = readWord(CMD_FLAGS, flags);
#if GAUGE_RESET_CHECK
  if (haveFlags) checkReset(flags);
#endif
  Serial.print("V="); Serial.print(v);
  Serial.print(",I="); Serial.print((int16_t)i);
  Serial.print(",SOC="); Serial.print(soc);
  Serial.print(",SOH="); Serial.print((soh >> 8) == 0 ? -1 : (int)(soh & 0xFF));
  Serial.print(",RM="); Serial.print(rm);
  Serial.print(",FCC="); Serial.print(fcc);
  Serial.print(",T="); Serial.print(t);
  Serial.print(",RST="); Serial.print(resetCount);
  Serial.print(",FLG=");
  if (haveFlags) Serial.print(flags, HEX); else Serial.print("NA");
  Serial.print(",SOHW=");
  if (haveSoh) Serial.println(soh, HEX); else Serial.println("NA");
  if (needClear) {  // 応答を返してから（1〜2 秒かかることがある）
    Serial.flush();
    needClear = false;
    clearItpor();
  }
}

void handle(String cmd) {
  cmd.trim();
  cmd.toUpperCase();
  if (cmd == "*IDN?") {
    Serial.println("BQCYCLER,1.11");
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
  } else if (cmd == "CFG?") {
    replyConfig();
  } else if (cmd.startsWith("CFG ")) {
    writeConfig(cmd.substring(4));
  } else if (cmd == "LRN?") {
    replyLearned();
  } else if (cmd.startsWith("LRN ")) {
    writeLearned(cmd.substring(4));
  } else if (cmd == "STAT?") {
    Serial.print("RETRY="); Serial.print(retryCount);
    Serial.print(",RST="); Serial.print(resetCount);
    Serial.print(",POR="); Serial.println(porState);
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
    } else if (c != '\r' && line.length() < LINE_MAX) {
      line += c;
    }
  }
}

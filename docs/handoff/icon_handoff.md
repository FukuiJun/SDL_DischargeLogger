# 引き継ぎ資料：SDL_CycleLogger のアイコン調整

作成: 2026-12-02 ／ 対象ブランチ: `claude/relaxed-bardeen-pxkqd2`（作業・push はこのブランチだけ）／ リポジトリ: FukuiJun/SDL_DischargeLogger

## 1. 依頼
SDL_CycleLogger（2 つ目の exe）のアイコンを調整したい。具体的なデザインはこれから決める（ユーザーと相談）。

## 2. いまの状態（重要）
- **2 つのアプリが同じアイコンを使っている。** SDL_DischargeLogger 用に作った `assets/app.ico`（デザイン案B「液晶カーブ」）を、SDL_CycleLogger もそのまま使っている。
- つまり、CycleLogger だけ別のアイコンにするには「ファイルを差し替える」だけでは足りず、**アプリごとにアイコンを選べる仕組み**を足す必要がある（3 章）。
- 今のアイコンの図: `assets/icon.svg`（元の図。512×512）、見た目の確認は `assets/icon_256.png`。
  - 灰色の筐体の中に黒い液晶。黄色の電圧カーブ（右下がり）、オレンジの終止電圧の破線、青の電流の直線、下にボタン 3 つと赤・黒の端子。
  - 色: 枠 `#9aa1a8`、筐体 `#e3e6e9`、ベゼル `#2a2d30`、液晶 `#050505`、電圧 `#ffe14a`、終止電圧 `#e8892b`、電流 `#5fb4ff`、＋端子 `#d23a2f`、−端子 `#1d1f21`（アプリの画面の色トークン `src/theme.py` と同じ系統）

## 3. アイコンが使われている場所（全部）
| 場所 | 内容 | CycleLogger 専用にするときに直すこと |
|---|---|---|
| `tools/make_icon.py` | Pillow で `icon.svg` と同じ形を描き、`assets/app.ico`（16/24/32/48/64/128/256 px）と `assets/icon_{16,32,48,256}.png` を作る。**形・色を変えるときは `icon.svg` とこのファイルの両方を直す** | CycleLogger 用の図を描く関数と出力先（例 `assets/cycle.ico`・`assets/cycle_icon_<n>.png`・`assets/cycle_icon.svg`）を足す |
| `build_exe.py` | `APPS = [(SDL_DischargeLogger, main.py, ...), (SDL_CycleLogger, cycle_main.py, ...)]`。どちらも `--icon assets/app.ico` で exe のアイコン（エクスプローラーに出るもの）を付け、`app.ico`・`icon_*.png` を `--add-data` で exe に同梱 | アプリごとに ico と PNG を選ぶ（APPS にアイコンのファイル名を足す） |
| `src/paths.py` | `icon_ico()` → `assets/app.ico`、`icon_pngs()` → `assets/icon_{256,48,32,16}.png`（固定） | アプリ名で切り替えられるようにする（引数か、cycle 用の関数を足す） |
| `src/gui.py` `App._set_window_icon()` | タイトルバー（小）のアイコンを設定。Windows は `iconbitmap(ico)`、ほかは `iconphoto(PNG)` | 使う ico・PNG を外から渡せるようにする |
| `src/gui.py` `App._apply_taskbar_icon()` ＋ `src/winicon.py` | 表示後にタスクバー・Alt+Tab 用の大きいアイコンを Win32 API で設定（Tk だけだと羽根のアイコンのままになるため） | 同上 |
| `src/cycle_gui.py` | `gui.App._set_window_icon(self)`（約 147 行目）と `gui.App._apply_taskbar_icon(self)`（`_after_shown`）を**借りて**呼んでいる → 今は DischargeLogger と同じアイコンになる | CycleLogger 用の ico・PNG を渡す |
| `tests/test_settings.py::test_icon_files` | ico に 16〜256 px があり、PNG があること | CycleLogger 用のファイルも確かめる |
| `tests/test_gui.py::test_taskbar_icon_is_set_on_windows` | Windows だけ。タスクバー用アイコンが設定されること | CycleLogger でも同じテストを足すとよい |
| `.github/workflows/build.yml` | DischargeLogger の起動テストでタイトルバーを撮影し、アイコン領域の**黒い画素**（液晶）が 10 個以上あるかで判定。`shots/titlebar.png`・`shots/taskbar_icon.png` を Artifacts に保存。CycleLogger は起動するかだけ見ている | 新しいアイコンに黒い部分がないとこの判定は落ちる（DischargeLogger のアイコンを変える場合）。CycleLogger にも同じ撮影を足すと目視確認できる |

## 4. 作業の進め方（このプロジェクトでの約束）
- **大きな見た目の変更は、実装前にデザインを見せて確認をもらう**（ユーザーの希望）。アイコンは数案を PNG で並べて見せ、選んでもらうのがよい（16 px・32 px・256 px で見え方を並べると判断しやすい。16 px で潰れないか）。
- ユーザーへの返事は日本語。選択肢を出すときはおすすめを 1 つ示す。
- 見た目の確認: Linux の作業環境では `xvfb-run -a` で実アプリを起動してスクリーンショットを撮れる（`SDL_LOGGER_SCALE=1`、`SDL_LOGGER_APP_DIR` に一時フォルダ）。シミュレータは `tools/fake_sdl.py`・`tools/fake_arduino.py`。
- テスト: `pytest`（GUI テストは `xvfb-run -a` で）。flake8 相当は `pyflakes src tests tools`。いまは 184 件が通る（Windows だけのテストが 1 件スキップ）。
- コミットは日本語の本文。末尾に次の 2 行:
  ```
  Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
  Claude-Session: <そのセッションの URL>
  ```
- リリースはユーザーが「vX.Y.Z としてrelease更新お願いします」と言ったときだけ。手順: `src/main.py` の `VERSION` を上げてコミット・push → `gh api -X POST repos/FukuiJun/SDL_DischargeLogger/actions/workflows/build.yml/dispatches -f ref=claude/relaxed-bardeen-pxkqd2 -f 'inputs[release_version]=X.Y.Z'`（タグの push は 403 で不可）→ 完了後に zip 2 つ（`SDL_DischargeLogger-vX.Y.Z.zip`・`SDL_CycleLogger-vX.Y.Z.zip`）を落として中身を確かめる。GitHub は `gh api`（REST）だけ使える。
- **SDL_DischargeLogger の見た目はユーザーが今の形を気に入っている**（画面の黄金比を DischargeLogger だけ元に戻した経緯あり）。CycleLogger の変更が DischargeLogger に波及しないようにすること。

## 5. 参考：SDL_CycleLogger とは
SDL1020X-E（電子負荷、LAN）と Arduino Uno R4（USB）で、電池の 充電 → 放電 をくり返す試験アプリ。BQ51013B（ワイヤレス受電）の給電を Arduino の D7 で ON/OFF、BQ27426（燃料ゲージ）を I2C で読む。画面は SDL_DischargeLogger と同じ部品・配色で、割り付けだけ黄金比。アイコンで DischargeLogger と見分けられるように「充電と放電のくり返し（サイクル）」が伝わる図にするのが自然（例: 液晶に のこぎり波・上下する電流、循環の矢印、プラグ／コイル など。ユーザーと相談して決める）。

## 6. ほかの未完了の作業（アイコンとは別。触らなくてよい）
- **BQ27426 の I2C**: Arduino UNO R4 の Wire では応答せず、ソフトウェア I2C にしたスケッチ 1.3（`arduino/BQCycler/BQCycler.ino`、`GAUGE_SOFT_I2C 1`）で `READ?` が読めた（V=3971,I=0,SOC=68,SOH=-1,RM=856,FCC=1263,T=2975）。ただし `I2C?` はまだ `NONE` を返すことがあり、原因を確認中（ユーザーが Arduino のある環境に戻ってから。`I2C?`→`READ?` を 2〜3 回くり返して結果をもらう予定）。
- 未リリースの変更（v1.4.1 より後）: スケッチ 1.2/1.3（I2C の失敗理由、`I2C?`、ソフトウェア I2C）、配線チェックで I2C の失敗理由ごとに案内を出し分け（全アドレスが見つかる＝SDA が LOW のまま、も判定）。
- BQ27426 の設定（設計容量など）は未実装。FCC が電池の容量と合わないなら必要になる（ユーザーと相談中）。

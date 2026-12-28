# mori-kikori 🪓🌲

Unofficial daily transcript exporter for [Mori](https://mori.to/) journaling AI.
Fetches your conversation transcripts every day via the official Mori MCP server and saves them as plain text files — like a woodcutter (木こり *kikori*) harvesting logs from the forest (森 *mori*).

[mori](https://mori.to/)（ウェアラブル型ジャーナリング AI）の会話 Transcript を毎日自動でテキスト保存する非公式ツール。
名前の由来: 森（mori）からログを切り出す木こり（kikori）。

> **Disclaimer / 免責**: This is an unofficial community tool and is not affiliated with or endorsed by franky Inc. (the maker of Mori).
> 本ツールは franky Inc. とは無関係の非公式コミュニティツールです。

## クイックスタート

```bash
git clone https://github.com/iloli-source/mori-kikori.git && cd mori-kikori
uv venv --python 3.14 --managed-python .venv && uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/python mori_fetch.py --login        # 初回のみ: ブラウザで mori にサインイン
.venv/bin/python mori_fetch.py --days-ago 1   # 昨日の分を取得 → data/mori_transcript_YYYY-MM-DD.txt
./install_launchd.sh                          # macOS: 毎日自動で取得（Linux は「スケジュール実行」の cron）
```

2行目は [uv](https://docs.astral.sh/uv/) を使う形（無ければ `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`。
違いは「セットアップ」を参照）。

動いているかは、いつでも次の1コマンドで確かめられる（通信しない。取得の実行中でも見られる）:

```bash
.venv/bin/python mori_fetch.py --status
```

## セットアップ

前提:

- **Python 3.11 以上**（`BaseExceptionGroup` を使用しているため）。下の手順どおり uv に用意させれば、
  手元に入っている Python の版は気にしなくてよい
- 初回認証にはブラウザが必要（OAuth のリダイレクトを `localhost:8976` で受けるため、**同じマシンのブラウザ**でサインインする）。ヘッドレスサーバーに入れる場合は手元のPCから `ssh -L 8976:localhost:8976 <server>` でポートフォワードした上で `--login` を実行し、表示されるURLを手元のブラウザで開く

```bash
git clone https://github.com/iloli-source/mori-kikori.git
cd mori-kikori          # 以降のコマンドはすべてリポジトリ直下で実行する

# Python の用意（推奨: uv が管理する Python で .venv を作る）
uv python install 3.14
uv venv --python 3.14 --managed-python .venv
uv pip install --python .venv/bin/python -r requirements.txt

# 初回のみ: ブラウザで mori にサインイン
.venv/bin/python mori_fetch.py --login

# 動作確認: まず昨日1日分だけ取得してみる（1日あたり1〜3分程度かかる）
.venv/bin/python mori_fetch.py --days-ago 1
ls -la data/            # mori_transcript_YYYY-MM-DD.txt ができていれば成功
```

**なぜ uv の Python か**: 毎日無人で動かす道具なので、`.venv` が指す Python の実体が勝手に消えないことが
大事になる。uv が入れる Python は `~/.local/share/uv/python/` に置かれ、自分で消すまで残る。
一方、Homebrew の Python で作った `.venv` は Homebrew 側の実体を指すリンクで、`brew upgrade` や
掃除でその版が消えると、ある日突然「Python を起動できません」で止まる（気づくまで取得が止まる）。

uv を使わない場合は従来どおりでも動く（Homebrew の Python を使うなら、上の点に注意）:

```bash
python3 -c 'import sys; assert sys.version_info >= (3, 11), f"Python 3.11+ が必要: {sys.version}"'
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

`.venv` が何を指しているかは `readlink -f .venv/bin/python3`（macOS は `python3 -c 'import os; print(os.path.realpath(".venv/bin/python3"))'`）で確かめられる。

昨日録音がなかった場合は 0 バイトのスキップマークが作られ、終了コード `2` で終わる（これも正常。
中身が入るのは録音があった日だけ）。

いきなり引数なしで実行すると過去30日のバックフィルが走り、レート制限回避の
待機（セッション間7秒）のため数十分かかることがある。まず1日分で疎通確認を推奨。

## 使い方

```bash
.venv/bin/python mori_fetch.py                     # 未取得日を自動バックフィル（過去30日〜昨日）
.venv/bin/python mori_fetch.py --date 2026-08-21   # 指定日のみ
.venv/bin/python mori_fetch.py --days-ago 1        # 前日分のみ（0=今日, 1=昨日）
.venv/bin/python mori_fetch.py --refetch-recent 8  # バックフィル + 直近8日は取得済みでも再取得
.venv/bin/python mori_fetch.py --status            # 動いているかを1画面で表示（通信なし）
.venv/bin/python mori_fetch.py --list-tools        # MCP ツールスキーマ表示（デバッグ用）
```

| オプション | 説明 |
|---|---|
| （引数なし） | バックフィルモード。過去 `--days-back` 日（デフォルト 30）〜昨日のうち未取得日を古い順に取得。30 日より前に未取得の日が残っている時（長く止まっていた後など）は、そこまで自動で遡る（上限 180 日） |
| `--date YYYY-MM-DD` | 指定日のみ取得 |
| `--days-ago N` | N 日前のみ取得（`0`=今日, `1`=昨日） |
| `--start-date` / `--end-date` | バックフィル範囲を明示指定（`--end-date` デフォルトは昨日） |
| `--days-back N` | バックフィル対象の過去日数（デフォルト 30） |
| `--refetch-recent N` | バックフィル後、直近 N 日を取得済みでも再取得して上書き（文字起こし遅延の取り込み用。日次運用では `8` を推奨） |
| `--status` | 最終成功日・連続失敗・未取得の日・再取得待ちの日などを表示。通信もロックもしない。他のオプションとは併用できない |
| `--login` | OAuth 認証（ブラウザが開く）。初回と、認証が失効した時に使う |
| `--list-tools` | MCP ツール一覧とスキーマを表示（要・認証済み） |

単日系（`--date` / `--days-ago`）とバックフィル系（`--start-date` / `--end-date` / `--days-back` / `--refetch-recent`）は排他で、併用するとエラーで拒否される。不正な範囲（開始日 > 終了日、`--days-back 0` 等）も黙って成功扱いにはならずエラーになる。

日付は常に **Asia/Tokyo** 基準（ホスト OS のタイムゾーンに依存しない）。
バックフィルは当日を対象にしない（その日の記録がまだ確定していないため）。

### 保存される内容

保存先: `data/mori_transcript_YYYY-MM-DD.txt`（1日1ファイル。0 バイトは「録音なしの日」のマーク）

```
# セッションタイトル
[HH:MM:SS] 話者名: 発言テキスト
...

---

# 次のセッション
...
```

ただのテキストなので、検索は `grep` で足りる:

```bash
grep -l "キーワード" data/*.txt                                   # その言葉が出た日の一覧
grep -h -B2 -A2 "キーワード" data/mori_transcript_2026-08-*.txt   # 8月分から、前後2行つきで
```

### 終了コード

| コード | 意味 | 対処 |
|---|---|---|
| `0` | 成功（単日: 保存した / バックフィル: 全日付の処理が完了。録音なしの日は成功扱い） | — |
| `1` | 失敗（API エラー・接続断など。バックフィルは1日以上失敗）。ファイルは変更しない | 次回のバックフィルで自動再試行される |
| `2` | 単日実行のみ: 取得は成功したが録音なし（0 バイトのマークを作成）。バックフィルでは返らない | — |
| `75` | 別の実行が動いていたので何もしなかった（成功でも失敗でもない） | 次の発火で実行される |
| `77` | 認証が失効しており、`--login` のやり直しが要る | `.venv/bin/python mori_fetch.py --login` |

`77` は、待っても直らないので一時障害の `1` と分けている。バックフィルは失効が分かった時点で残りの日を
回さずに終わる。`77` を返すのは、トークンの更新そのものが拒否された時か、更新できたのに取り直しても
認証エラーになった時。取得の途中で認証エラーになっても（スリープ明けにアクセストークンだけが切れていた等）、
更新して取り直せば取れる間は失効として扱わない。

日次ラッパーの監視は `0` = 成功 / `75` = 未実施（他が実行中）/ `77` = 認証失効（要 `--login`）/ それ以外 = 失敗、で判定する。

### データを壊さないための動き

再取得時にサーバーが一時的に 0 件・縮小データを返しても、既存の実データを空マークや
より小さい内容で上書きすることはない（サイズ比較によるヒューリスティックなガード）。ガードが働いて
既存のファイルを残した日は、実行の最後の要約に「保持」として数えられ、日付も出る。

一時的な接続断はバックオフ付きで最大 2 回（15 秒 → 45 秒）自動リトライし、それでも失敗した日は
次回のバックフィル（毎時の実行なら次の発火）で再試行される。

書き込みはアトミック（tmp → rename）で、途中クラッシュしても壊れたファイルは残らない。

## スケジュール実行

日次実行は `run_mori_daily.sh`（バックフィルモード）が担う。
単日取得ではなくバックフィルで動かすことで、**過去に失敗した日が翌日以降に自動で再試行される**。
さらに直近 8 日は取得済みでも再取得して上書きする（mori の文字起こしは最大 7 日遅れる
ことがあるため。遅延の末尾が深夜の実行タイミングを跨いでも拾えるよう +1 日の余裕を持たせている）。
ログ: `logs/mori-cron.log`。

スケジューラから呼ぶのは、その外側の `run_mori_catchup.sh`。毎時呼ばれても、**その日（JST）まだ
成功していない時だけ**日次実行を走らせる（成功済みの日はスタンプ `logs/.last-success-date` により
即スキップ）。失敗した日はスタンプが残らず、次の発火で自動再試行される。連続失敗の回数を数え、
通知も担当する。

二重起動は `flock(2)` による実行ロック（`runlock.py`、ロックファイル `.run.lock`）で防止する。
手動の `mori_fetch.py` も同じロックを取るので、日次実行と重なった側は何もせず終了コード `75` で終わる
（成功でも失敗でもない。`run_mori_catchup.sh` は `75` のとき成功スタンプも失敗カウントも更新せず、
次の発火で実行する）。ロックは保持プロセスが終了すれば OS が解放するため、強制終了や電源断の後に
手で片付ける必要はない。`.run.lock` / `.catchup.lock` は消さずに置いておく。

### macOS: launchd（推奨）

cron は Mac がスリープ/電源断中に発火せず、起きた後も取りこぼし分を実行しない。
macOS では launchd + `run_mori_catchup.sh` を使うと次の 3 経路で起動する:

- 毎日 0:15（`StartCalendarInterval`。Mac のシステム時刻基準。スリープで跨いだ場合は起床直後に発火）
- ログイン時（`RunAtLoad`。電源断で 0:15 を逃した日のキャッチアップ）
- 1 時間ごと（`StartInterval`。当日失敗時の自動リトライ。スリープ中の分は発火しないが、上の2経路が拾う）

登録はインストーラ1発（plist 生成 → 構文検証 → 登録 → 登録確認まで自動。再実行すれば更新にもなる）:

```bash
./install_launchd.sh
```

> 注意:
> - `RunAtLoad` により **登録した瞬間に初回実行が始まる**。まだ取得していない過去分が多いと
>   初回は数十分かかる（進捗は `tail -f logs/mori-cron.log`）
> - LaunchAgent は **GUI ログインセッションが必要**。ログインしっぱなしにしない Mac mini 等の
>   常時稼働サーバーでは、launchd ではなく下記の cron を使う

**実際に取得まで成功したこと**の確認は `--status`（登録成功≠実行成功）。ファイルで直接見るなら:

```bash
cat logs/.last-success-date        # 今日の日付になっていれば当日実行まで完了
tail -3 logs/mori-cron.log         # 「END (exit=0)」で終わっていれば取得成功
```

手動で発火させたい場合は `launchctl kickstart gui/$(id -u)/com.iloli.mori-kikori` のあと上記で確認する
（本日成功済みなら `logs/mori-catchup.log` に `already succeeded today — skip` が増える）。

解除は `launchctl bootout gui/$(id -u)/com.iloli.mori-kikori`。
手動で plist を配置したい場合は `com.iloli.mori-kikori.plist.example` のコメントを参照
（`/path/to/mori-kikori` の置換に sed を使う場合、パスに `&` や `|` が含まれると壊れる点に注意。
インストーラは python 置換なのでこの問題がない）。

### Linux 等: cron

```
15 * * * * /absolute/path/to/mori-kikori/run_mori_catchup.sh
```

毎時呼んでも、取得が走るのはその日（JST）まだ成功していない時だけ。失敗した日は次の1時間後に
再試行され、連続失敗の回数と通知の記録が `logs/mori-catchup.log` に残る（デスクトップ通知は macOS のみ）。
日付の判定はスクリプト内で常に JST なので、ホストのタイムゾーンに合わせた読み替えは要らない。

- パスは `~` に頼らず絶対パスで書く（cron の `~` 展開はシェル依存）
- 初回の `--login` はブラウザが必要（ヘッドレスサーバーの場合は上記セットアップのポートフォワード手順を参照）
- 1日1回だけ動かしたい場合は `5 0 * * * …/run_mori_daily.sh` でも動く（その場合は再試行が翌晩になり、
  `logs/.last-success-date` と連続失敗の記録は作られない。発火時刻はホストのタイムゾーン基準なので、
  ホストが UTC なら JST 0:05 は `5 15 * * *` と読み替える。`CRON_TZ=Asia/Tokyo` が使えるのは cronie
  （RHEL 系など）で、Debian / Ubuntu の cron では効かない）

## 動作確認（動いているか不安になったら）

まず `--status`:

```
$ .venv/bin/python mori_fetch.py --status
mori-kikori の状態（2026-08-22）

[実行]
  最終成功日: 2026-08-22（今日）
  連続失敗: 0 回
  直近の定時実行: 2026-08-22 00:29:10 に終了: 成功（exit=0）
  　　要約: === 完了: 保存 8 日 / 録音なし 0 日 / 保持 0 日 / 失敗 0 日 / 所要 14 分 ===
  通知済みの原因: なし

[データ（次のバックフィルが見る範囲: 2026-07-23 〜 2026-08-21）]
  最新の取得日: 2026-08-21
  取得済み: 実データ 28 日 / 録音なし 2 日
  未取得: なし
  古い再取得待ち: なし
  自動取得をやめた日: なし
  直近分の定期取り直し: 8 日（正常。文字起こしが遅れて確定するため、直近 8 日は毎日取り直します）
  再取得の日数: 8 日（直近の定時実行で使われた値）

[環境]
  トークン: あり（最後に更新: 2026-08-22 00:20）
  スケジューラ: launchd に登録あり
```

手を打つ必要が分かっている所には `←` が付き、次に打つことが添えられる（認証失効、連続失敗、何日も成功していない、
自動取得をやめた日がある、など）。範囲と対象日は、次の定時実行と同じ決め方で数えている。
見るべきなのは、最終成功日が古い・連続失敗が増えている・直近の定時実行が失敗している・未取得の日がある、のどれか。

元になっているファイル:

| 見る場所 | 内容 |
|---|---|
| `data/` | 取得結果本体。`mori_transcript_昨日.txt` があれば正常（0 バイトは「録音なしの日」のマーク） |
| `logs/.last-success-date` | 毎時スクリプト（`run_mori_catchup.sh`）の最終成功日（JST）。今日の日付なら「今日の実行（＝昨日までの取り込み）」は完了済み。`run_mori_daily.sh` を直接呼ぶ運用ではこのファイルは作られない |
| `logs/mori-cron.log` | 取得処理の本体ログ。バックフィルで取得対象があった実行は、最後に `=== 完了: 保存 N 日 / 録音なし N 日 / 保持 N 日 / 失敗 N 日 / 所要 N 分 ===` の要約が1行出る。「保持」は、サーバーの内容が手元より小さかったので既存のファイルを残した日（その日付と取り込み直し方も続けて出る） |
| `logs/mori-catchup.log` | 毎時スクリプトの判定ログ。成功済みの日も毎時 `already succeeded today — skip` が1行残るので、**この行が毎時増えていればスケジューラは生きている** |
| `logs/mori-launchd.log` | launchd が捕まえた標準出力/エラー（通常は空。ここに Python の traceback が出ていたら環境異常） |

### 通知

認証失効すると `logs/mori-cron.log` に「認証が失効しています」が記録され（終了コードは `77`）、launchd 運用の macOS では**デスクトップ通知**でも知らせる。通知した文面は `logs/mori-catchup.log` に `notify:` の行としても残る。

通知は**同じ日・同じ原因につき1回**だけ出る（原因: 認証失効 / Python を起動できない / 3回連続の失敗）。
その日まだ通知していない原因の時と、翌日になっても直っていない時は改めて出る。通知済みの状態から取得が成功すると
「復旧しました」が1回出る。

## トラブルシューティング

- **「Python を起動できません」と記録される**（launchd 運用の macOS ではデスクトップ通知も出る）: `.venv/bin/python3` が起動できない状態。
  Homebrew の Python で作った `.venv` は Homebrew 側の Python を指すリンクなので、Homebrew が
  その版を消す（更新・掃除）と動かなくなる。`.venv` を作り直せば直る（`data/` と `tokens.json` は
  そのまま使える）。また消えないよう、uv が管理する Python で作り直すのを勧める:
  `mv .venv .venv.broken && uv python install 3.14 && uv venv --python 3.14 --managed-python .venv && uv pip install --python .venv/bin/python -r requirements.txt`
  （uv を使わない場合: `mv .venv .venv.broken && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`）
- **「認証が失効しています」エラー**（終了コード `77`）: 30 日以上実行されなかった等でリフレッシュトークンが失効。
  リポジトリ直下で `.venv/bin/python mori_fetch.py --login` を実行して再サインインする
  （`--login` は保存済みのクライアント登録も捨てて登録からやり直すので、登録側が無効になっていた場合も
  これだけで直る。新しいトークンを受け取るまで元の `tokens.json` には触らないので、失敗・中断しても元の認証は残る）
- **30 日を超えて止まっていた場合**: 再ログイン後の範囲指定なしの実行（定時実行を含む）が、
  いちばん古い未取得の日の少し前まで自動で遡って回収する（上限 180 日。最初に保存した日より前へは
  遡らない。遡った時はログに1行出る）。回収の途中で失敗した日も、次の実行でまた対象になる
  （失敗した日は `data/.retry-dates` に記録される。7 日続けて失敗した日は自動では取りに行かなくなり、
  `--status` の「自動取得をやめた日」に出るので、原因を確かめて `--date` で個別に取得する）。
  `data/` にある最も古い日より後の穴はすべて埋めに行くので、昔の1日だけを `--date` で取ってある場合は、
  そこから昨日までが対象になる（1日あたり1〜3分。180 日分なら数時間かかる）。
  それより前の欠落日は `--start-date 2026-06-01` のように範囲を指定して一度手動実行する。
  `--days-back` / `--start-date` / `--end-date` を指定した時は、指定どおりの範囲だけを見る
- **要約に「保持 N 日」が出る**: サーバーから返った内容が手元のファイルより小さかった（または空だった）ので、
  手元を残した日がある。たいていはサーバー側の一時的な欠けで、手元が正しい。サーバー側を正として
  取り込み直したい時だけ、そのファイルを `data/` の外へ移してから取得する:
  `mv data/mori_transcript_2026-08-21.txt ~/ && .venv/bin/python mori_fetch.py --date 2026-08-21`
- **8 日以上遅れて文字起こしが確定した場合**: 自動再取得は「対象日 + 8 日（公称最大遅延
  7 日 + 1 日）以降に一度取得できた」時点で打ち切る（ファイルの更新時刻で判定。電源断や
  認証失効で何日も実行できなかった場合は、再開後にバックフィル範囲内の未確定日をまとめて
  再取得する）。それより後に確定した発話は取り込まれず、空マークや部分データのままになる。気づいたら `--date YYYY-MM-DD` で個別に
  再取得すれば取り込める（既存の実データをより小さい内容で上書きすることはない）。
  遅延が常態的に長い場合は `MORI_REFETCH_DAYS=14` のように窓自体を広げられる
  （cron なら、スケジュールの行より前の**別の行**に `MORI_REFETCH_DAYS=14` と書く。スケジュールの行の先頭に
  書くと、その行はジョブとして動かなくなる。launchd はシェルの export を引き継がないため、
  リポジトリ直下の `com.iloli.mori-kikori.plist.example` の `EnvironmentVariables` に `MORI_REFETCH_DAYS` を
  追記してから `./install_launchd.sh` で再登録する。インストーラはこのファイルから plist を作り直すので、
  `~/Library/LaunchAgents/` 側を直接編集しても次の再登録で消える）
- **スケジューラに登録したのに何も起きない**: `--status` と上記「動作確認」の表の順に確認。`launchctl print` で
  登録が見えない場合は `./install_launchd.sh` をやり直す。Python の traceback や
  venv 未作成のエラーは `logs/mori-cron.log` に出る（`logs/mori-launchd.log` は
  スクリプト自体が起動できなかった場合にだけ内容が入る）
- **`--login` が「接続拒否」やタイムアウトで失敗する**: ポート `8976` を別プロセスが使っていないか
  確認（`lsof -i :8976`）し、ブラウザのタブを閉じてから `--login` をやり直す。認可画面の応答が
  速すぎて一時的に競合することがあるが、再実行で通る
- **レート制限**: Transcript fetch は 10 回/分のため、セッション間に 7 秒待機している。
  1 日のセッション数が多いと数分かかるのは正常

## 仕組み

mori には公開 REST API がない（API キー・PAT・webhook は「将来対応予定」のみ）。
そのため公式 MCP サーバー **https://mcp.mori.to** を MCP クライアントとして直接呼び出す。

- 認証: OAuth 2.1（PKCE + 動的クライアント登録）。トークンは `tokens.json`（chmod 600）に保存
- アクセストークン 1 時間 / リフレッシュトークン 30 日。**毎回の実行冒頭で自前でリフレッシュしてから接続する**（mcp SDK はトークン有効期限をプロセス内にしか保持せず、再起動後に期限切れトークンを送ってしまうため）。リフレッシュ成功のたびに 30 日延命されるので、定時実行が 30 日以内に一度でも動いていれば再ログイン不要
- Mori MCP は読み取り専用（レコードの追加・編集・削除は不可能）

### mori MCP の仕様（実測メモ）

公式ドキュメントが乏しいため、`--list-tools` と実運用で確認した仕様を記す（2026-08 時点。予告なく変わる可能性あり）。

- **エンドポイント**: `https://mcp.mori.to`（Streamable HTTP）。トークンエンドポイントは `https://mcp.mori.to/oauth/token`
- **認証**: OAuth 2.1（PKCE + 動的クライアント登録）。スコープは `mori.sessions:read mori.transcripts:read`。アクセストークン 1 時間 / リフレッシュトークン 30 日（リフレッシュ成功で 30 日延命）
- **提供ツール**: `search` / `fetch` / `list_sessions` / `list_journals`（すべて読み取り専用）
- **`list_sessions`**: 引数 `{from, to, limit, offset}`。`limit` は最大 50。ページネーションは `offset` で行う
- **`fetch`**: 引数 `{uri: "mori://transcript/session/<id>"}`。セッション ID `mori://session/<id>` の `session/` を `transcript/session/` に読み替えると transcript URI になる。レスポンスは `object.transcript.utterances[]` に発話が一括で入り、各発話は `{started_at, text, speaker_name?}`（`start_time` / `speaker` という別名で返るケースもある）
- **レート制限**: transcript fetch は約 10 回/分。本ツールはセッション間 7 秒・list ページ間 1 秒・バックフィル日次間 7 秒待機して回避している
- **文字起こしの遅延**: 録音がサーバー側で文字起こしされるまで**最大 7 日程度遅れる**ことがある。当日〜数日前の取得結果は不完全な可能性があるため、日次運用では `--refetch-recent 8` で直近分を再取得し続ける
- **公開 REST API / API キー / webhook**: 現時点では提供なし（「将来対応予定」のアナウンスのみ）

## 開発

- **テスト**: `.venv/bin/python -m pytest tests/ -q`（push と pull request で GitHub Actions でも実行）
- **並行・再実行まわりの設計根拠**: `formal/README.md`（TLA+ の有界モデルと、対応する回帰テストの一覧）

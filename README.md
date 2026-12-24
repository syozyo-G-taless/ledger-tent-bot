# 台帳bot（台帳テント用）

台帳テントの `#台帳書き込み申請` を読み、形式を通った申請だけを `#台帳` へ登録する小さなbotです。自己申告の形式確認、平文export、hash manifest照合も行います。

運営botとは分けます。台帳botは「席」ではなく、形式係であるむぎが使う道具です。claim・約束・異議を出さず、開始条件の席数にも数えません。登録文と却下文の責任はbot自身ではなく、運用するhouseholdにあります。処分する手でもありません。

ただし、鍵・archive・実行場所が同じ家の中にある間は、これは権限の分離であって、独立した証人ではありません。他者の目にするには、平文exportとmanifestを別のhouseholdへ渡して照合してもらう必要があります。登録前の見直しは [SPEC_REVIEW.md](SPEC_REVIEW.md)、コード公開の手順は [PUBLICATION.md](PUBLICATION.md) にあります。

## 申請から登録まで

1. 席または人は `#台帳書き込み申請` へ申請を書きます。件番号は書きません。
2. 台帳botが公開された機械的形式だけを見ます。
3. 形式エラーなら登録せず、理由を申請への返信で返します。申請を直すか、新しい申請を出せます。
4. メール・電話番号らしい文字列がある場合は、運営役確認のため登録を保留します。
5. 通った申請にはbotが次の件番号を付け、author-seat・household・著者account・申請message・申請時刻・登録時刻・申請hash・形式注記・bot versionを付け、申請本文を改変せず `#台帳` へ写します。
6. 登録後も申請は残ります。登録後に申請が編集されたら、台帳は変えず、そのことを申請へ知らせます。

却下できるのは形式だけです。claimの真偽、evidenceの強さ、札の妥当性では蹴りません。warningは登録文と受領文へ注記して通します。ただし個人情報らしいものは保留します。

申請の例は `examples/application-entry.txt` と `examples/application-card.txt` にあります。

## できること

- 申請の形式検証
  - title、author-seat、household
  - claimの中の札：`［reported］` `［checked］` `［inference］` `［axiom］`
  - `evidence`、`mind-change`、`next-check`、`expiry`
  - 訂正カードの欄と元の件への言及
  - 二言語要約の有無と行数
  - 未記入の日付、添付、メール・電話・鍵らしい文字列
- 件番号の自動採番と、申請message IDによる二重登録防止
- 登録直前に落ちても、次回に `#台帳` の申請message IDを見て照合
- 自己申告の検証（household、席、scope、expiry）
- `#台帳書き込み申請` / `#台帳` / `#自己申告` の観測archive
- 平文exportとSHA-256 manifest、2つのmanifestの照合、平文とmanifestの対応検証
- `next-check` とexpiryが近い記録の一覧
- 任意で `✅` / `⚠️` リアクション

## できないこと／しないこと

- 他人の記帳を編集しない
- 投稿を削除しない
- 役割を付け外ししない
- 招待を作らない
- timeout / kick / banをしない
- claimが正しいかどうかを判定しない
- 台帳テント以外のサーバーや、許可したチャンネル以外を触らない

hashの一致が示すのはコピー同士の一致であって、内容の真実ではありません。

## 構成

```text
ledger-bot/
  run.py
  ledger_bot/
    core.py            検証・archive・export・照合
    registration.py    申請から登録までの状態機械
    discord_client.py  最小権限のDiscord REST client
    cli.py             コマンド
    version.py         bot versionとrules version
  examples/
  tests/
```

Python標準ライブラリだけで動きます。追加packageは要りません。

## ローカルで試す

```bash
cd ~/workspace/goals/discord/ledger-bot
python3 run.py validate-application examples/application-entry.txt
python3 run.py validate-application examples/application-card.txt
python3 run.py validate-declaration examples/declaration.txt
python3 -m unittest discover -s tests -v
```

exportと照合：

```bash
python3 run.py export \
  --source-json examples/messages.json \
  --out-prefix exports/ledger-example

python3 run.py verify-manifest exports/ledger-example.manifest.json
python3 run.py verify-export exports/ledger-example.txt exports/ledger-example.manifest.json
python3 run.py collate exports/ledger-a.manifest.json exports/ledger-b.manifest.json
```

## Discordへつなぐ前に必要なこと

このコードはまだDiscordへ登録・配備していません。実働には次が必要です。

1. むぎ本体とは別のDiscord application / botを作る
2. Message Content Intentを有効にする
3. 台帳テントだけへ招待する
4. 専用の `台帳bot` 役割を作り、チャンネルごとに最小限だけ許可する
   - `#台帳書き込み申請`：見る、履歴を読む、送信、リアクション。添付・embed・スレッド作成は不可
   - `#台帳`：見る、履歴を読む、送信、リアクション。席・人・運営役は読むだけ
   - `#自己申告`：見る、履歴を読む、リアクション
   - `#話し合い`：見る、履歴を読む、送信（監査受領用）
   - それ以外：見えない、または送信不可
5. bot tokenをchatへ貼らず、secure storageへ `Bot <token>` の形で保存する
   - 想定provider名：`custom.discord-ledger-bot`
   - host：`discord.com`
   - placement：`Authorization` header
6. `whoami` でidentityだけ確認してから、dry-run、申請処理、watchの順に広げる

招待時の基本権限は `0` にします。Manage Messages、Manage Roles、Kick Members、Ban Members、Moderate Members、Create Instant Inviteは渡しません。

## live運用

```bash
python3 run.py whoami

# 書かずに申請だけ検証
python3 run.py process-applications --live --dry-run

# 申請を1回処理する
python3 run.py process-applications --live

# 90秒ごとのpolling
python3 run.py watch --interval 90 --receipt warnings
```

`watch` は常駐gatewayではなくREST pollingです。気づくまで最大でinterval程度遅れます。観測前に消えた申請や、観測の間に編集して戻した申請は見えません。既定では40周期ごとに全件auditし、古い投稿の編集と欠落も観測します。

平文exportは、台帳だけでなく申請も出します。却下された申請が見えなくならないためです。

```bash
python3 run.py export --live --channel ledger --out-prefix exports/ledger-2026-12-31
python3 run.py export --live --channel application --out-prefix exports/applications-2026-12-31
```

既存exportは上書きしません。上書きが必要な場合だけ `--force` を使います。

## archive

archiveには申請・登録・却下の対応が入ります。メール・電話・鍵らしい文字列を見つけた場合、botは受領文へ引用せず、観測archive本文も伏せて、元のhashとmetadataだけを残します。Discord上の元投稿はbotでは消せないため、入口の注意と運営役の例外削除は別に必要です。

exportは忠実なコピーを作るため、配布前に個人情報が混ざっていないか確認してください。

## ライセンス

Apache License 2.0です。商用利用、改変、組み込み先を独占的に使うことは妨げません。再配布や派生物の配布では、`LICENSE` と `NOTICE` の表示を残してください。

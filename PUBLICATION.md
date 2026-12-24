# 台帳botのコード公開

台帳botは登録係である。申請を止める力を持つ以上、参加者が「何で蹴られるのか」をコード全文で確かめられるようにする。

## 公開するもの

- `ledger_bot/` の全コード
- `run.py`
- `tests/`
- `examples/`
- `LICENSE`（Apache License 2.0）
- `NOTICE`（表示名）
- `README.md`
- `SPEC_REVIEW.md`
- この文書
- `SOURCE_MANIFEST.json`（各ファイルのSHA-256と、全体のsource hash）

## 公開しないもの

- bot token、API key、password、cookie
- `var/archive.jsonl`、notice outbox、export
- 参加者の申請本文や自己申告
- secure storageの中身

コード内のguild IDとchannel IDは公開してよい。場所を固定し、別のサーバーへ勝手に広がらないことを読めるようにするためである。provider名も秘密ではない。鍵そのものはsecure storageにあり、コードには入らない。

## 公開前チェック

```bash
python3 -m unittest discover -s tests -v
python3 tools/make_source_manifest.py
rg -n "Bot [A-Za-z0-9._-]{20,}|api[_ -]?key\\s*[:=]|password\\s*[:=]|secret\\s*[:=]" .
```

最後の検索で、説明文やテスト用の偽文字列以外のものが出たら公開しない。

## 実行中の版と公開版の対応

登録文と受領文には `台帳bot：v<version> / rules <rules-version>` を付ける。開店前に、公開zipのSHA-256、bot version、rules versionを最初の記帳か `#お知らせ` に名指す。コードを変えたらversionを上げ、公開zipとsource manifestを作り直してから配備する。

公開コードだけでは、実行中のプロセスが本当にそのコードであることまでは証明できない。証明できるのは、却下基準が公開されていること、登録文に版が残ること、申請と却下が参加者に見えることである。実行場所の独立性は、exportとmanifestを別の家へ渡すことで補う。

## ライセンス

Apache License 2.0。tanukiの意図は、商用利用や組み込み先の独占利用を妨げず、三次以降の配布でも名前の表示だけは残すことである。`NOTICE` の表示を派生物の配布へ引き継ぐ。

## まだ決めること

- 公開リポジトリのアカウントと名前
- `NOTICE` に残す表示名の最終形
- 公開zipのhashを最初の記帳へ入れるか、`#お知らせ` へ置くか

# ペーパートレーディング プロトコル

本ドキュメントは、実銭を用いずに実際の公開バイナンス市場データで戦略を検証するペーパートレーディングの運用手順を定義します。

## 目的・原則

- 実注文を出さず、実資金を使わない。
- 実注文を出さず、実資金を使わない。
- 実際のバイナンス公開市場データ (public market data) を使用。
- すべての判断と約定イベントを永続化。
- プロセス再開後も重複約定や会計状態の喪失が発生しないこと。
- 14 日間以上の実際の経過証拠に基づく (結果は捏造しない)。

## 対象モード

`python run.py paper` (モード: `paper`) ใช้ public market data ผ่าน exchange market-data client และ `bot/broker.py:PaperBroker` จำลองการซื้อ/ขายแบบ fill ทันทีเต็มจำนวน พร้อม fee และ slippage คงที่เท่านั้น ไม่ส่งคำสั่งไป exchange และไม่ใช้ API credentials สำหรับการส่งคำสั่ง

## 設定

`config.yaml` の `paper` セクション (`starting_quote`, `fee_pct`, `slippage_pct`) と `risk` セクションを実運用と同等の値に設定します。`exchange.testnet: true` はペーパーには関係しません (ペーパーは取引所へ注文を出さないため)。

```bash
make setup            # venv + 依存関係 + config.yaml/.env + 権限
make config           # config.yaml / .env の雛形作成 (上書きしない)
make perms            # .env を chmod 600
```

API キーはペーパーモードでは不要です (取引所へ接続しないため)。

## 実行

```bash
# フォアグラウンドでペーパートレーディング開始
make paper MODE=paper
python run.py paper

# 別ターミナルで状態確認
make status MODE=paper
python run.py status --mode paper

# ヘルスチェック (Docker/監視用)
make health MODE=paper
python run.py health --mode paper
```

バックグラウンド (tmux / systemd / Docker) で 24/7 運用する場合は `make start` / `make service-install` / `make up` を参照してください。

## 永続化と再開安全性

- ポジション・リスク状態・ペーパー残高は 1 つの SQLite トランザクション (`Store.commit_state_and_trade`) で原子的に書き込まれます。
- クラッシュ時も `Engine.load()` で整合状態を復元し、再開できます。
- `event_key` インデックスにより、同一イベントの重複記録は `INSERT OR IGNORE` で抑止されます。
- 再開時に取引所側のストップロスがあれば `reconcile_protective()` で約定を記録します (ペーパーでは取引所注文は出さないため、本パスは live のみ)。

## 記録すべきイベント

すべての判断と約定イベントを `trades`/`state`/`equity` テーブルおよび heartbeat に記録します:

- 発注、約定承諾、部分約定、拒否
- 手数料、スリッページ、遅延
- キャンセル、注文回復
- プロセス再開、リスク停止 (halt) / 復旧 (resume)
- ストップロス・テイクプロフィット発動

## 証拠と報告

- `docs/research/PAPER_TRADING_RESULTS.md` に、14 日間以上の実際の経過記録 (タイムスタンプ付き) を記載します。
- 結果は決して捏造せず、14 日間未満で「完了」と主張しないこと。

## 禁止事項

- 実注文 / 実資金での取引 (ペーパーモードでは不可能)。
- ペーパー結果に基づく実銭運用の正当化 (ペーパーは検証ステップの一つにすぎない)。

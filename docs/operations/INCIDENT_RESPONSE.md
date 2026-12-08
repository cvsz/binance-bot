# インシデント対応 (Incident Response)

ボットが異常を検知した際の対応手順です。すべての操作は **ペーパー/テストネット環境で検証してから** 実運用に適用してください。実銭モードの変更は `make live-real` の 4 段階ゲートと `BOT_CONFIRM_REAL_MONEY` が必要です。

## 1. ボットが停止/ハングした場合

| 兆候 | 対応 |
|---|---|
| tmux セッションが消滅 / 応答なし | `make ps MODE=paper\|live` で確認。`make stop MODE=…` でグレースフル停止 (Ctrl+C → 状態保存 → 最大 30s 待機)。 |
| systemd サービスが停止 | `make service-status MODE=…` → `make service-stop` → `make service-start` または `make restart MODE=…`。 |
| Docker コンテナ停止 | `make down` → `make up MODE=paper` (DASHBOARD_TOKEN 必須)。 |

ボットは `SIGINT`/`SIGTERM` で状態を SQLite に保存し、シャットダウン通知を送信します (`bot/runner.py:run()`)。再開は最後に保存された状態から再開します。

## 2. キルスイッチ (halt) が発動した場合

halt は**新規エントリの停止**のみ。既存ポジションのストップロス/テイクプロフィットは引き続き管理されます。

|  halt 理由 | 確認事項 | 復旧 (`make resume MODE=…`) |
|---|---|---|
| 日次損失超過 (`max_daily_loss_pct`) | 日次損失が妥当か。翌日 UTC 0:00 に自動解除。 | `make resume MODE=…` |
| 最大ドローダウン (`max_drawdown_halt_pct`) | ポートフォリオがピークからどれだけ下落したか。人間による承認が必要。 | `make resume MODE=…` (ピークを現在 equity に再ベース) |
| 発注状態不明 (`OrderStateUnknown`) | **必須**: Binance アカウントの注文/残高を確認。重複発注の有無。 | 状態を確認・修正してから `make resume MODE=…` |
| ウォレットに未追跡の base コイン | 購入は成立したが永続化失敗。Binance で確認。 | `make resume MODE=…` |
| 数量不一致 (`quantity mismatch`) | ウォレットと tracked 数量が 1% 超で乖離。 | Binance と照合し、整合をとってから `make resume` |

復旧手順:
```bash
# 1. Binance アカウントを直接確認 (注文履歴・残高)
# 2. 問題を修正 (必要なら手動で注文キャンセル等)
# 3. 復旧リクエスト
make resume MODE=paper       # または live
python run.py resume --mode paper
```

## 3. ストップロスが約定しない場合

- ボット側ストップ: `poll_seconds` ごとに価格チェック。ボット停止中はストップ不動作。`exchange.protective_stop` (取引所側 STOP_LOSS) を併用することでボット不在時も保護。
- 取引所側ストップ (`exchange.protective_stop`): `sync_protective()` で毎ティック状態確認。約定済みなら `exchange_stop` として記録、重複売却を防ぐ。
- 約定確認失敗: `pending_order_id` を保持し、次のティックで `fill_from_order()` (クライアントオーダーID) による照合を試みる。未確認なら halt。

## 4. API キー漏洩 / 不正利用の疑い

1. **即座に API キーをローテーション**: Binance API Management で既存キーを削除 → 新キー発行 → `.env` 更新 (`chmod 600`) → `make restart`。
2. **出金権限を無効化** (運用時からオフにすることを推奨)。
3. **IP ホワイトリストを再確認**。
4. 影響トレードの洗い出し: `data/*.db` の `trades` テーブルを確認。

## 5. データベース破損 / ロック競合

- `database in use by another bot instance` (exit 2): 他のボットプロセス (tmux/systemd/Docker) が DB を保持。`make ps` / `make service-status` で特定し停止してから起動。
- `sqlite3.OperationalError: database is locked`: プロセスレベルロック (`bot/lock.py`) により重複起動を防止。重複プロセスを排除。
- 破損疑い: `PRAGMA integrity_check`。NG なら `backups/` から最新の整合バックアップをリストア。

## 6. ダッシュボード関連

- ダッシュボードは **read-only** (`mode=ro`)、トレード注文は不可能。
- `0.0.0.0` 公開時は `DASHBOARD_TOKEN` 必須。トークン漏洩疑い時は `.env` で再発行。
- アクセスは SSH トンネルまたは Cloudflare Tunnel/Access を推奨。直接インターネット公開は非推奨。

## 7. エスカレーション基準

以下は人間オペレーターの介入が必要です (自動復旧しません)。

- 最大ドローダウン到達 (`make resume` が手動操作)
- 発注状態不明の持続 (Binance アカウントの手動確認必須)
- API キー漏洩 (キーローテーション必須)
- 実銭モードへの移行 (4 段階ゲート + `BOT_CONFIRM_REAL_MONEY`)

## 8. インシデント記録

すべての halt/再開/エラーは `state` テーブルの `halted_reason`、`heartbeat`、および `trades` テーブルに記録されます。インシデント対応後は `logs/` と DB レコードを保存し、事後レビューの対象とします。

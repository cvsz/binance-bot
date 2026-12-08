# Backup, restore and recovery

プロセス: `run.py backup` / `run.py restore` + Makefile targets `make backup` / `make restore` / `make reset-paper`.

## 対象データベース

モードごとに SQLite ファイルが分かれます（`bot/config.py:DB_MODES`）。

| モード | DB ファイル |
|---|---|
| paper | `data/bot.paper.db` |
| live + testnet | `data/bot.live.testnet.db` |
| live (実銭) | `data/bot.live.db` |
| research ledger | `data/research.db` |

`data/`、`backups/`、`logs/` は git 管理対象外です (`.gitignore`)。`.env` や `config.yaml` も含め、運用データは絶対にコミットしません。

## バックアップ (`make backup` / `run.py backup --dir backups`)

`run.py backup` はすべてのモードの DB を `backups/` にコピーします。

- SQLite のオンラインバックアップ API (`src.backup(dst)`) を使用し、**実行中のボットを停止せずに整合的なコピーを取得**します。
- コピー元は `mode=ro` (read-only URI) で開き、書き込みを発生させません。
- 出力ファイル名: `<dbstem>.<YYYYMMDD-HHMMSS>.db`
- 戻り値: 1 つ以上の DB をコピーすれば 0、対象 DB がなければ 1。

```bash
make backup              # デフォルト dir=backups
make backup BACKUP_DIR=/mnt/offsite/backups
python run.py backup --dir backups
```

## リストア (`make restore MODE=paper FILE=backups/x.db`)

`make restore` は `run.py restore` 相当の処理をラップします。

- **復元対象の DB は bot が停止していること** (同一モードのインスタンスが DB ロックを保持していないことを `check_stopped` で確認)。
- 復元前に SQLite `PRAGMA integrity_check` を実行し、`ok` で必須テーブル (`trades`, `state`, `equity`) を持つことを検証。無効なファイルは何もしません。
- 現在の DB (`-wal`, `-shm` 含む) は `backups/pre-restore-<ts>/` に退避してから上書きします（元に戻せる）。
- 復元元のコピーを DB パスに配置します。

```bash
make restore MODE=paper FILE=backups/bot.paper.20261208-030000.db
```

リストア後は `make doctor` / `make health MODE=paper` で整合性と heartbeat を確認してください。

## 復元整合性検証

リストア後の DB に対して以下を確認します（例）：

```bash
python -c "
import sqlite3
c = sqlite3.connect('data/bot.paper.db?mode=ro', uri=True)
print('integrity:', c.execute('PRAGMA integrity_check').fetchone()[0])
print('tables:', [r[0] for r in c.execute(\"SELECT name FROM sqlite_master WHERE type='table'\")])
print('state keys:', [r[0] for r in c.execute('SELECT k FROM state')])
print('trade count:', c.execute('SELECT COUNT(*) FROM trades').fetchone()[0])
"
```

## 運用上の注意

- **テストでは運用 DB を上書きしない**: テストは `tmp_path` や `:memory:` DB を使用し、`data/*.db` に触れません (`tests/` 準拠)。
- バックアップファイルは機密情報 (トレード履歴、残高) を含むため、取り扱いに注意してください (`backups/` は git 管理外)。
- 定期的なバックアップを cron/systemd タイマーでスケジュールすることを推奨します。
- WAL モード (`journal_mode=WAL`) により、ダッシュボードはボット書き込み中に read-only で読み取り可能です。

## 復旧目標 (RPO / RTO)

| 項目 | 目標 | 備考 |
|---|---|---|
| RPO | 最後のバックアップ時点 | スケジュール頻度に依存 |
| RTO | 数分 | DB ファイルのコピー戻し + integrity 検証 |
| 整合性 | 原子トランザクション | `position`/`risk`/`paper_balances` は 1 トランザクションで書き込み (`Store.commit_state_and_trade`) |

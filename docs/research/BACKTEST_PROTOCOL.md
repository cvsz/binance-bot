# バックテスト プロトコル

本ドキュメントは、イベント駆動バックテストの実行と、結果を信頼するための検証手順を定義します。`bot/backtest.py` (`run_backtest`) と `run.py backtest` が実装です。

## 実行モデル

`bot/engine.py` の `Engine` をバックテスト・ペーパー・ライブで **共有** します。したがってバックテストのトレードロジックは実運用と同一です。

- 信号はバー `i` の**終値時点で確定**し、注文は次のバー `i+1` の**始値**で約定 (ライブで達成可能な価格)。
- ストップ/テイクプロフィットはバー内の高値/安値でチェック。両方に触れた場合はストップを優先 (保守的)。
- トレーリングストップはバー `i` の高値で更新し、同バーの安値で再チェック。
- 手数料・スリッページを `PaperBroker` で模擬。

## ルックアヘッド防止

- 指標 (`bot/indicators.py`) はすべて因果 (バー `i` 以前のみ使用)。
- `drop_open_candle()` で未確定の足を除外。
- `bot/backtest.py:trailing_atr()` はシフト済み ATR を使用 (バー `i` の ATR はバー `i+1` で使用)。
- `test_no_lookahead` が両戦略でパラメータ化され、検証済み。

## 実行手順

```bash
# 公開データ取得 (チェックサム検証付き)
make public-data SYMBOL=BTCUSDT INTERVAL=15m DAYS=365

# バックテスト実行
make backtest DAYS=180
make backtest CSV=reports/public_BTCUSDT_15m.csv
```

出力: `reports/backtest_trades.csv`, `reports/backtest_equity.csv`。

## 算出指標

`compute_stats()` が以下を算出:

- 純損益 (Net PnL)、総損益 (Gross PnL)
- 最大ドローダウン、シャープレシオ、ソーティノレシオ
- プロフィットファクター、期待値、勝率、平均勝ち/負け
- 売買高回転率、手数料比率、露出、執行率、スリッページ、トレード数

## 再現性

以下を記録・固定します:

- データセットのチェックサム (`bot/research.py:frame_sha256`)
- モデルバージョン、設定スナップショット (`config.yaml`)
- ランダムシード
- 約定想定 (手数料/スリッページ)
- 評価タイムスタンプ

## 評価方法

- 年代順の train / validation / test 分割
- ウォークフォワード検証
- サンプル外 (OOS) テスト
- 時間的リークを防ぐパージ/エンバーゴ分割
- 多重比較補正 (Benjamini–Hochberg FDR、`make research-fdr`)
- ブートストラップ信頼区間、レジーム別分析

## 禁止事項

- 訓練データに基づく収益性の主張。
- 同じデータでパラメータ調整と結果報告を兼ねること。
- ルックアヘッド / ターゲットリーク。

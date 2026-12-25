# BrainAI 研究 — 決定木アンサンブル

本ドキュメントは、Binance Spot 取引における決定木ベースアンサンブルの研究設計・実装・評価を記録します。

## 概要

- モジュール配置: `bot/brainai/` (`tree.py`, `ensemble.py`, `features.py`, `evaluation.py`, `model.py`)
- 依存: numpy のみ (scikit-learn 不要)。オフライン・決定論的 (シード固定) で実行可能。
- 目的: 売買サインを直接発生させることではなく、**期待リターン/方向性の予測**を提供すること。
- **重要**: モデルの信頼度が高くても自動的に注文を許可しない。RiskManager が最終的な注文可否を決定する (BrainAI は RiskManager より従属)。

## 設計

### 1. 特徴量パイプライン (`bot/brainai/features.py`)

バージョン付きの因果的特徴量パイプライン。すべての特徴量は**決定時点で利用可能な過去バーのみ**から計算し、ルックアヘード・バイアスとターゲットリークを防止する。

| 特徴量 | 説明 |
|---|---|
| `ret_1`, `ret_5` | 1 / 5 バーのリターン |
| `volatility_20` | 20 バーのボラティリティ (ローリング標準偏差) |
| `momentum_10` | 10 バーのモメンタム |
| `trend_strength` | 価格 / 20バーSMA − 1 |
| `volume_imbalance` | 買い/売り出来高アンバランス |
| `spread_proxy` | (高値 − 安値) / 終値 |
| `liquidity_proxy` | 出来高 / 20バー平均出来高 |

スキーマ: `FeaturePipeline.version = "1.0.0"`。

### 2. アンサンブル投票 (`bot/brainai/ensemble.py`)

- バギング決定木アンサンブル (`RandomForestRegressor`)。
- 木数: 構成可 (比較対象: 8 / 16 / 32 / 64 / 160 本)。
- 各ブートストラップ標本 + ランダム特徴量部分集合で木を構築。
- 予測: 既定では等重み平均。別 calibration split 上の MAE から逆誤差重みを学習し、weighted mean/variance を利用可能 (`calibrate_weights`)。
- 不เห็นด้วย/abstention: weighted disagreement ใช้ตัดสิน abstain ตาม threshold ที่กำหนด
- `confidence` ยังคงเป็น disagreement heuristic **ไม่ใช่ calibrated probability** และห้ามใช้เป็น order authorization

### 3. モデルバージョン管理 (`bot/brainai/model.py`)

すべてのモデルは以下を記録する:

- モデル ID、モデルバージョン、訓練データセット ID、特徴量スキーマバージョン
- 訓練/検証/保持期間 (window)、ハイパーパラメータ、評価指標
- アーティファクトチェックサム (SHA-256)、作成タイムスタンプ

検証済みモデルは**黙って置き換えない** (`ModelRegistry.register` は同一 (model_id, model_version) の重複登録を拒否)。

### 4. 評価 (`bot/brainai/evaluation.py`)

- 年代順の train / validation / test 分割 (ルックアヘードなし)
- ウォークフォワード評価 (`walk_forward_evaluate`)
- サンプル外 (out-of-sample) 評価
- 指標: MSE, MAE, RMSE, R², 方向性精度 (directional accuracy)
- ブートストラップ信頼区間 (`bootstrap_ci`)
- Split-conformal absolute-residual prediction intervals (`ConformalIntervalCalibrator`): fit ด้วย calibration split แยกจาก train และ final holdout; ให้ marginal coverage ภายใต้ exchangeability ไม่ใช่ per-trade probability และไม่รับประกันเมื่อ regime shift
- 複数比較補正の検討 (Benjamini–Hochberg は `bot/ledger.py` で既に提供)

## アンサンブルサイズ比較

比較対象: **8 / 16 / 32 / 64 / 160 本**の決定木。同一データ・同一約定想定で評価。

> 160 本がより小さなアンサンブルを上回るとは**仮定しない**。詳細な定量結果は `docs/research/ENSEMBLE_BENCHMARKS.md` に記録する。160 本が小規模アンサンブルを上回らない場合は、その結果を文書化し、最小の採用モデルを選択する。

## 制約

- 実データ (Binance 公開 klines) を用いた検証は別途実施が必要。
- 本研究の結果は収益性を保証するものではない。RiskManager のストップロス・露出制限は独立して強制される。

## Weighted calibration protocol

1. Fit tree models only on the training window.
2. Use a separate chronological calibration window to call `calibrate_weights`; do not use final holdout/test outcomes to derive weights.
3. Fit `ConformalIntervalCalibrator` on a separate calibration set of predictions and outcomes; report calibration sample size, alpha, quantile and empirical coverage.
4. Evaluate once on a locked chronological holdout. Refit/recalibrate only under a documented model-version change.
5. Confidence from tree disagreement remains heuristic. Conformal intervals provide marginal coverage only under exchangeability; neither authorizes an order or replaces RiskManager.

Weighted aggregation and interval calibration are research tools only. No market-data performance claim is made until a reproducible Binance walk-forward/OOS evaluation is recorded.


Walk-forward supports explicit `purge_bars` between the training window and test window, and `embargo_bars` between consecutive test windows. Set purge at least to the forward-label horizon. The embargo is a chronological gap between test windows; earlier test observations may enter later rolling training windows only after they are historical. Final locked holdout and regime-shift testing are still required.

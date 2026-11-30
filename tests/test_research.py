"""Research gates: bar permutation, objective, plateau selection, walk-forward, MCPT,
ledger/FDR and the `run.py research` commands. All offline, synthetic data only."""

import math
import shutil
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

import run
from bot import strategies
from bot.ledger import ResearchLedger, benjamini_hochberg, hypothesis_key
from bot.permutation import permute_bars
from bot.research import (
    MAX_PROFIT_FACTOR,
    Evaluation,
    GateConfig,
    ResearchError,
    Setup,
    bar_returns,
    frame_sha256,
    load_research_data,
    objective_value,
    out_of_sample,
    p_value,
    parse_assignments,
    run_gates,
    run_permutations,
    select,
    walk_forward,
)
from bot.risk import RiskConfig
from bot.strategies import BUY, HOLD, Strategy
from tests.test_bot import synthetic

ROOT = Path(__file__).resolve().parents[1]


def hourly(n: int, seed: int = 5, trend: bool = True) -> pd.DataFrame:
    """Hourly OHLC. trend=True: persistent drift regimes (a real, exploitable structure)."""
    rng = np.random.default_rng(seed)
    drift = np.repeat(rng.choice([-0.003, 0.003], size=n // 150 + 1), 150)[:n] if trend else np.zeros(n)
    rets = drift + rng.normal(0, 0.004, n)
    close = 20000 * np.exp(np.cumsum(rets))
    open_ = np.r_[20000, close[:-1]]
    wick = np.abs(rng.normal(0, 0.002, n)) * close
    idx = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
    return pd.DataFrame(
        {
            "open": open_,
            "high": np.maximum(open_, close) + wick,
            "low": np.minimum(open_, close) - wick,
            "close": close,
            "volume": rng.uniform(1, 2, n),
        },
        index=idx,
    )


def ema_setup(**overrides: Any) -> Setup:
    kwargs: dict[str, Any] = {
        "strategy": "ema_cross",
        "base_params": {"rsi_period": 14, "rsi_max_entry": 100},
        "grid": {"fast": [5, 8], "slow": [20, 30]},
        "risk": RiskConfig(take_profit_pct=None, stop_loss_pct=5.0, cooldown_bars=0, max_trades_per_day=50),
    }
    kwargs.update(overrides)
    return Setup(**kwargs)


# ---- bar permutation ------------------------------------------------------------


def test_permutation_keeps_endpoints_and_the_building_blocks():
    df = synthetic(800)
    out = permute_bars(df, np.random.default_rng(1))
    assert out.index.equals(df.index)
    assert out.iloc[0].tolist() == df.iloc[0].tolist()
    assert out["close"].iloc[-1] == pytest.approx(df["close"].iloc[-1], rel=1e-9)

    def blocks(frame):
        log = np.log(frame[["open", "high", "low", "close"]].to_numpy())
        gaps = np.sort(log[1:, 0] - log[:-1, 3])
        shapes = np.sort(np.round(log[1:, 1:] - log[1:, :1], 12), axis=0)
        return gaps, shapes

    (g1, s1), (g2, s2) = blocks(df), blocks(out)
    assert np.allclose(g1, g2) and np.allclose(s1, s2)
    assert not np.allclose(df["close"].to_numpy(), out["close"].to_numpy()), "order must change"


def test_permutation_bars_are_valid_ohlc():
    out = permute_bars(synthetic(500), np.random.default_rng(2))
    assert (out["high"] >= out[["open", "close"]].max(axis=1) - 1e-9).all()
    assert (out["low"] <= out[["open", "close"]].min(axis=1) + 1e-9).all()
    assert (out[["open", "high", "low", "close"]] > 0).all().all()


def test_permutation_start_keeps_the_prefix_and_is_seeded():
    df = synthetic(600)
    a = permute_bars(df, np.random.default_rng(7), start=300)
    b = permute_bars(df, np.random.default_rng(7), start=300)
    c = permute_bars(df, np.random.default_rng(8), start=300)
    pd.testing.assert_frame_equal(a.iloc[:301], df.iloc[:301])
    pd.testing.assert_frame_equal(a, b)
    assert not a.equals(c)
    assert a["close"].iloc[-1] == pytest.approx(df["close"].iloc[-1], rel=1e-9)


def test_permutation_rejects_bad_input():
    df = synthetic(50)
    with pytest.raises(ValueError, match="start"):
        permute_bars(df, np.random.default_rng(0), start=50)
    bad = df.copy()
    bad.iloc[3, 0] = 0.0
    with pytest.raises(ValueError, match="> 0"):
        permute_bars(bad, np.random.default_rng(0))


# ---- objective / selection / p-value ------------------------------------------------


def test_objective_values_and_edge_cases():
    rets = np.array([0.02, -0.01, 0.0, 0.03, -0.01])
    assert objective_value("profit_factor", rets, 8760) == pytest.approx(2.5)
    assert objective_value("profit_factor", np.zeros(5), 8760) == 1.0  # no trading = break-even
    assert objective_value("profit_factor", np.array([0.01, 0.0]), 8760) == MAX_PROFIT_FACTOR
    assert objective_value("log_return", rets, 8760) == pytest.approx(0.03)
    assert objective_value("sharpe", np.zeros(10), 8760) == 0.0
    assert bar_returns([100.0, 110.0]) == pytest.approx([math.log(1.1)])
    with pytest.raises(ResearchError):
        bar_returns([100.0, 0.0])


def test_plateau_selection_prefers_a_broad_region_over_a_spike():
    scores = [1.0, 3.0, 1.0, 1.0, 1.3, 1.35, 1.3, 1.0]
    evals = [Evaluation((i,), {"x": i}, s, 40) for i, s in enumerate(scores)]
    assert select(evals, "best").params == {"x": 1}
    plateau = select(evals, "plateau")
    assert plateau.params == {"x": 5}, "the only setting whose neighbours are all good"
    assert plateau.statistic == pytest.approx(1.3) and plateau.score == pytest.approx(1.35)
    assert plateau.best_params == {"x": 1}


def test_selection_ignores_invalid_settings_and_fails_when_none_are_valid():
    evals = [Evaluation((0,), {"x": 0}, None, 0), Evaluation((1,), {"x": 1}, 1.2, 35)]
    assert select(evals, "plateau").params == {"x": 1}
    with pytest.raises(ResearchError, match="no parameter combination"):
        select([Evaluation((0,), {"x": 0}, None, 0)], "best")


def test_p_value_counts_ties_and_the_real_ordering():
    assert p_value(2.0, [1.0, 1.5, 1.9]) == pytest.approx(1 / 4)
    assert p_value(2.0, [2.0, 3.0, 1.0]) == pytest.approx(3 / 4)
    assert p_value(1.0, []) == 1.0


# ---- setup / parsing / data -----------------------------------------------------------


def test_parse_assignments():
    assert parse_assignments(["fast=9,5,5", "slow=21"]) == {"fast": [5, 9], "slow": [21]}
    assert parse_assignments(["rsi_max_entry=70.5,65"]) == {"rsi_max_entry": [65.0, 70.5]}
    assert parse_assignments(["fast=9"], single=True) == {"fast": 9}
    for bad in (["fast"], ["fast="], ["fast=a"], ["fast=1", "fast=2"], ["fast=nan"]):
        with pytest.raises(ResearchError):
            parse_assignments(bad)
    with pytest.raises(ResearchError, match="exactly one"):
        parse_assignments(["fast=1,2"], single=True)


def test_setup_rejects_unknown_parameters_and_options():
    with pytest.raises(ResearchError, match="no parameter"):
        ema_setup(grid={"fastt": [5]})
    with pytest.raises(ResearchError, match="objective"):
        ema_setup(objective="cagr")
    with pytest.raises(ResearchError, match="unknown strategy"):
        ema_setup(strategy="nope")
    fixed = ema_setup(grid={})  # an empty grid tests the base setting as-is
    assert [params for _, params in fixed.combos()] == [{"rsi_period": 14, "rsi_max_entry": 100}]


def test_load_research_data_locks_the_holdout(tmp_path):
    df = hourly(24 * 20)
    path = tmp_path / "d.csv"
    df.assign(timestamp=df.index.as_unit("ns").asi8 // 1_000_000).to_csv(path, index=False)
    data = load_research_data(str(path), "2024-01-15")
    assert data.frame.index[-1] < pd.Timestamp("2024-01-15", tz="UTC") <= data.holdout.index[0]
    assert len(data.frame) + len(data.holdout) == len(df)
    assert data.timeframe == "1h" and data.bars(2) == 48 and data.holdout_from == "2024-01-15"
    assert data.sha256 == frame_sha256(data.frame) != frame_sha256(df)
    with pytest.raises(ResearchError, match="no data before"):
        load_research_data(str(path), "2023-01-01")


# ---- walk-forward ----------------------------------------------------------------------


def test_walk_forward_covers_every_out_of_sample_bar():
    df = hourly(1500)
    wf = walk_forward(df, ema_setup(), train_bars=500, test_bars=200)
    assert len(wf.folds) == 5
    assert len(wf.returns) == len(df) - 500
    assert wf.folds[0].test_first == str(df.index[500])
    assert wf.trades == sum(f.test_trades for f in wf.folds)


class _AlwaysLong(Strategy):
    name = "always_long_test"
    warmup = 3

    def __init__(self, hold: int = 0):
        self.hold = hold

    def signals(self, df: pd.DataFrame) -> pd.Series:
        sig = pd.Series(HOLD, index=df.index, dtype="int64")
        sig.iloc[self.warmup] = BUY
        return sig


def test_out_of_sample_charges_an_exit_for_a_position_left_open(monkeypatch):
    monkeypatch.setitem(strategies.STRATEGIES, _AlwaysLong.name, _AlwaysLong)
    df = hourly(200, trend=False)
    risk = RiskConfig(stop_loss_pct=99.0, take_profit_pct=None, risk_per_trade_pct=5.0)
    setup = Setup(_AlwaysLong.name, {}, {"hold": [0]}, risk, fee_pct=0.1, slippage_pct=0.05)
    returns, trades = out_of_sample(df, setup, {"hold": 0}, first=100, last=200)
    assert trades == 1, "the open position counts as a (forced) closed trade"
    assert len(returns) == 100
    # mark-to-market of the same window without the forced exit
    from bot.backtest import run_backtest

    marked = run_backtest(df.iloc[97:200], _AlwaysLong(), setup.risk, fee_pct=0.1, slippage_pct=0.05).equity
    assert returns[-1] != 0.0, "the position is still open on the last bar"
    assert returns.sum() < math.log(marked.iloc[-1] / marked.iloc[2])


# ---- permutation tests -------------------------------------------------------------------


def test_permutations_are_identical_for_any_number_of_workers():
    df = hourly(700)
    setup = ema_setup(grid={"fast": [5], "slow": [20, 30]})
    one = run_permutations("is", df, setup, n=4, seed=3, workers=1)
    two = run_permutations("is", df, setup, n=4, seed=3, workers=2)
    assert one == two and len(set(one)) > 1


@pytest.mark.slow
def test_gates_detect_a_planted_trend_and_reject_a_random_walk():
    setup = ema_setup()
    cfg = GateConfig(train_bars=1500, test_bars=300, gates=(2,), is_permutations=19, seed=11)
    trend = run_gates(hourly(1800, seed=21), setup, cfg)[0]
    assert trend.p_value == pytest.approx(1 / 20), "no permutation should match the trending series"
    noise = run_gates(hourly(1800, seed=21, trend=False), setup, cfg)[0]
    assert noise.p_value > 0.2


def test_run_gates_stops_at_the_first_failure_and_explains_why():
    df = hourly(1600, trend=False)
    cfg = GateConfig(train_bars=1000, test_bars=200, is_permutations=3, wf_permutations=2, min_trades=10_000)
    results = run_gates(df, ema_setup(), cfg)
    assert [r.gate for r in results] == [1]
    assert not results[0].passed and "min 10000" in results[0].reason


def test_run_gates_rejects_too_little_data():
    with pytest.raises(ResearchError, match="train window"):
        run_gates(hourly(300), ema_setup(), GateConfig(train_bars=400, test_bars=50))


# ---- ledger / FDR ---------------------------------------------------------------------------


def test_benjamini_hochberg_matches_the_textbook_example():
    adjusted, flags = benjamini_hochberg([0.01, 0.04, 0.03, 0.005, 0.2], 0.05)
    assert flags == [True, True, True, True, False]
    assert adjusted == pytest.approx([0.025, 0.05, 0.05, 0.025, 0.2])
    with pytest.raises(ValueError):
        benjamini_hochberg([0.1], 1.5)


def test_ledger_round_trip_and_one_row_per_distinct_test(tmp_path):
    ledger = ResearchLedger(tmp_path / "r.db")
    row = {
        "run_id": "r1",
        "gate": "is_mcpt",
        "strategy": "ema_cross",
        "symbol": "BTC/USDT",
        "data_sha256": "abc",
        "grid": {"fast": [5, 9]},
        "p_value": 0.2,
        "passed": False,
        "detail": {"note": np.int64(3)},
    }
    ledger.record({**row, "test_key": hypothesis_key(a=1)})
    ledger.record({**row, "run_id": "r2", "test_key": hypothesis_key(a=1), "p_value": 0.03})  # same test, re-run
    ledger.record({**row, "run_id": "r3", "test_key": hypothesis_key(a=2), "p_value": 0.5})
    latest = ledger.latest_per_test("is_mcpt")
    assert [r["run_id"] for r in latest] == ["r2", "r3"]
    assert latest[0]["grid"] == {"fast": [5, 9]} and latest[0]["detail"] == {"note": 3}
    with pytest.raises(ValueError, match="unknown ledger columns"):
        ledger.record({**row, "test_key": "k", "evil": 1})


# ---- CLI ----------------------------------------------------------------------------------------


@pytest.fixture
def research_env(tmp_path, monkeypatch):
    # never pick up a developer's .env (API keys, Telegram) while testing the CLI
    monkeypatch.setattr(run, "load_dotenv", lambda *args, **kwargs: False)
    cfg = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config.example.yaml", cfg)
    df = hourly(1400)
    csv = tmp_path / "data.csv"
    df.assign(timestamp=df.index.as_unit("ns").asi8 // 1_000_000).to_csv(csv, index=False)
    return {"cfg": str(cfg), "csv": str(csv), "out": str(tmp_path / "out"), "ledger": str(tmp_path / "r.db")}


def test_cli_gates_writes_report_and_ledger(research_env, capsys):
    env = research_env
    code = run.main(
        [
            "-c",
            env["cfg"],
            "research",
            "gates",
            "--csv",
            env["csv"],
            "--grid",
            "fast=5,8",
            "--grid",
            "slow=20,30",
            "--param",
            "rsi_max_entry=100",
            "--train-days",
            "35",
            "--test-days",
            "7",
            "--holdout-from",
            "2024-02-25",
            "--perms",
            "3",
            "--wf-perms",
            "2",
            "--min-trades",
            "1",
            "--min-oos-trades",
            "1",
            "--no-stop",
            "--out",
            env["out"],
            "--ledger",
            env["ledger"],
        ]
    )
    out = capsys.readouterr().out
    assert code in (0, 1)
    assert "verdict:" in out and "holdout: from 2024-02-25" in out
    reports = list(Path(env["out"]).glob("*/summary.md"))
    assert len(reports) == 1
    folder = reports[0].parent
    assert {p.name for p in folder.iterdir()} >= {
        "report.json",
        "summary.md",
        "in_sample_grid.csv",
        "is_mcpt_permutations.csv",
        "walk_forward_folds.csv",
        "wf_mcpt_permutations.csv",
    }
    rows = ResearchLedger(env["ledger"]).rows()
    assert [r["gate"] for r in rows] == ["in_sample", "is_mcpt", "walk_forward", "wf_mcpt"]
    assert all(r["holdout_from"] == "2024-02-25" for r in rows)
    assert run.main(["-c", env["cfg"], "research", "fdr", "--ledger", env["ledger"]]) == 0
    assert "distinct tests" in capsys.readouterr().out


def test_cli_holdout_is_evaluated_once_unless_forced(research_env, capsys):
    env = research_env
    args = ["-c", env["cfg"], "research", "holdout", "--csv", env["csv"], "--holdout-from", "2024-02-25"]
    args += ["--ledger", env["ledger"], "--param", "fast=8", "--param", "slow=20"]
    assert run.main(args) in (0, 1)
    assert "holdout 2024-02-25" in capsys.readouterr().out
    assert run.main(args) == 2, "a second look at the same holdout window must be refused"
    assert "refusing" in capsys.readouterr().err
    assert run.main([*args, "--force"]) in (0, 1)
    assert "forced re-use" in capsys.readouterr().out
    rows = ResearchLedger(env["ledger"]).rows("holdout")
    assert len(rows) == 2 and rows[1]["detail"]["forced_reuse"] is True


def test_cli_research_errors_exit_2(research_env, capsys):
    env = research_env
    code = run.main(["-c", env["cfg"], "research", "gates", "--csv", env["csv"], "--grid", "fastt=5"])
    assert code == 2 and "research error" in capsys.readouterr().err


def test_cli_gates_notify_sends_one_summary(research_env, capsys, monkeypatch):
    from bot.notify import Notifier

    env = research_env
    sent: list[str] = []
    monkeypatch.setattr(Notifier, "_send_async", lambda self, text: sent.append(text))
    base = ["-c", env["cfg"], "research", "gates", "--csv", env["csv"], "--grid", "fast=5,8", "--gates", "1"]
    base += ["--train-days", "35", "--out", env["out"], "--ledger", env["ledger"], "--notify"]
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    run.main(base)
    assert "notify: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set - skipped" in capsys.readouterr().out
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "c")
    run.main(base)
    assert len(sent) == 1 and sent[0].startswith("🔬 research ema_cross") and "1 in_sample" in sent[0]

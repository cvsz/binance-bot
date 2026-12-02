"""Research gates: is a strategy's backtest edge real, or what an optimiser finds in noise?

Four gates, run in order; each one costs more than the one before it:

1. ``in_sample``    optimise a parameter grid on the first train window; the selected
                    setting (and its neighbours) must beat the objective's break-even
                    level with enough trades
2. ``is_mcpt``      in-sample Monte Carlo permutation test: run the SAME optimisation on
                    bar permutations of that window; ``p = (k + 1) / (n + 1)``
3. ``walk_forward`` re-optimise on a trailing train window, trade the next test window
                    with the chosen setting, roll forward over all the data
4. ``wf_mcpt``      permute only the bars after the first train window and repeat 3

Every backtest goes through :func:`bot.backtest.run_backtest`, i.e. the shared Engine,
risk rules, fees and slippage used by paper and live trading. Permutation results are
reproducible from the seed, whatever the number of worker processes.

A pass is evidence, not proof: it does not remove regime risk, and testing many ideas
makes lucky passes certain — record everything in the ledger and use ``research fdr``.
"""

from __future__ import annotations

import hashlib
import inspect
import itertools
import logging
import math
import os
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from .backtest import run_backtest
from .data import load_csv
from .permutation import permute_bars
from .risk import RiskConfig
from .strategies import STRATEGIES, build_strategy

log = logging.getLogger(__name__)

OBJECTIVES = ("profit_factor", "log_return", "sharpe")
BASELINES = {"profit_factor": 1.0, "log_return": 0.0, "sharpe": 0.0}
SELECTIONS = ("plateau", "best")
GATE_NAMES = {1: "in_sample", 2: "is_mcpt", 3: "walk_forward", 4: "wf_mcpt"}
MAX_PROFIT_FACTOR = 100.0  # keeps the statistic finite when a window has no losing bar
SECONDS_PER_YEAR = 365 * 86_400
SUSPICIOUS_PROFIT_FACTOR = 4.0
SUSPICIOUS_WIN_RATE = 80.0

Params = dict[str, Any]


class ResearchError(ValueError):
    """The run cannot produce a meaningful result (bad grid, too little data, ...)."""


# ---- setup ------------------------------------------------------------------


@dataclass(frozen=True)
class Setup:
    """Everything one backtest needs; pickled once per worker process."""

    strategy: str
    base_params: Mapping[str, Any]
    grid: Mapping[str, Sequence[Any]]
    risk: RiskConfig
    symbol: str = "BTC/USDT"
    starting_quote: float = 1000.0
    fee_pct: float = 0.1
    slippage_pct: float = 0.05
    objective: str = "profit_factor"
    selection: str = "plateau"

    def __post_init__(self) -> None:
        if self.strategy not in STRATEGIES:
            raise ResearchError(f"unknown strategy {self.strategy!r}; available: {', '.join(STRATEGIES)}")
        if self.objective not in OBJECTIVES:
            raise ResearchError(f"objective must be one of {OBJECTIVES}, got {self.objective!r}")
        if self.selection not in SELECTIONS:
            raise ResearchError(f"selection must be one of {SELECTIONS}, got {self.selection!r}")
        allowed = set(inspect.signature(STRATEGIES[self.strategy].__init__).parameters) - {"self"}
        unknown = (set(self.grid) | set(self.base_params)) - allowed
        if unknown:
            raise ResearchError(f"{self.strategy} has no parameter(s) {sorted(unknown)}; valid: {sorted(allowed)}")
        for name, values in self.grid.items():
            if not values:
                raise ResearchError(f"grid parameter {name!r} has no values")

    @property
    def baseline(self) -> float:
        return BASELINES[self.objective]

    def combos(self) -> list[tuple[tuple[int, ...], Params]]:
        """Every grid point as (index coordinates, full parameter dict)."""
        keys = sorted(self.grid)
        out = []
        for coords in itertools.product(*(range(len(self.grid[k])) for k in keys)):
            params = dict(self.base_params)
            params.update({k: self.grid[k][i] for k, i in zip(keys, coords, strict=True)})
            out.append((coords, params))
        return out


def parse_assignments(items: Sequence[str], *, single: bool = False) -> dict[str, Any]:
    """Parse ``name=v1,v2,...`` (grid) or ``name=v`` (single value) command-line items."""
    out: dict[str, Any] = {}
    for item in items:
        name, sep, raw = item.partition("=")
        name = name.strip()
        if not sep or not name or not raw.strip():
            raise ResearchError(f"expected name=value{'' if single else '[,value...]'}, got {item!r}")
        tokens = [t.strip() for t in raw.split(",") if t.strip()]
        if single and len(tokens) != 1:
            raise ResearchError(f"{name}: give exactly one value, got {raw!r}")
        try:
            values = [int(t) for t in tokens] if all(_is_int(t) for t in tokens) else [float(t) for t in tokens]
        except ValueError as exc:
            raise ResearchError(f"{name}: values must be numbers, got {raw!r}") from exc
        if any(not math.isfinite(float(v)) for v in values):
            raise ResearchError(f"{name}: values must be finite numbers")
        if name in out:
            raise ResearchError(f"{name} given twice")
        out[name] = values[0] if single else sorted(set(values))
    return out


def _is_int(token: str) -> bool:
    try:
        int(token)
    except ValueError:
        return False
    return True


# ---- data -------------------------------------------------------------------


@dataclass(frozen=True)
class ResearchData:
    frame: pd.DataFrame  # data the gates may see (holdout removed)
    holdout: pd.DataFrame  # bars at/after holdout_from: never seen by the gates
    bar_seconds: float
    path: str
    holdout_from: str | None = None

    @property
    def timeframe(self) -> str:
        return timeframe_label(self.bar_seconds)

    @property
    def sha256(self) -> str:
        return frame_sha256(self.frame)

    def bars(self, days: float) -> int:
        return int(round(days * 86_400 / self.bar_seconds))


def bar_seconds(index: pd.Index) -> float:
    if not isinstance(index, pd.DatetimeIndex) or len(index) < 2:
        raise ResearchError("research data needs a datetime index with at least 2 bars")
    step = pd.Series(index).diff().median()
    seconds = float(step.total_seconds()) if isinstance(step, pd.Timedelta) else 0.0
    if seconds <= 0:
        raise ResearchError("cannot infer the bar size: timestamps are not increasing")
    return seconds


def timeframe_label(seconds: float) -> str:
    for unit, size in (("d", 86_400), ("h", 3_600), ("m", 60), ("s", 1)):
        if seconds >= size and seconds % size == 0:
            return f"{int(seconds // size)}{unit}"
    return f"{seconds:g}s"


def frame_sha256(df: pd.DataFrame) -> str:
    """Content hash of the exact bars used (independent of CSV formatting)."""
    h = hashlib.sha256()
    index = df.index
    stamps = index.as_unit("ns").asi8.tobytes() if isinstance(index, pd.DatetimeIndex) else repr(list(index)).encode()
    h.update(stamps)
    h.update(np.ascontiguousarray(df[["open", "high", "low", "close"]].to_numpy(dtype=float)).tobytes())
    return h.hexdigest()


def load_research_data(path: str, holdout_from: str | None = None) -> ResearchData:
    """Load a backtest CSV and split off the locked holdout (bars at/after ``holdout_from``).

    A fixed date (not "the last N days") keeps the holdout the same window night after
    night, so repeated looks at it can be detected in the ledger.
    """
    df = load_csv(path)
    seconds = bar_seconds(df.index)
    if not holdout_from:
        return ResearchData(df, df.iloc[0:0], seconds, path)
    try:
        cut = pd.Timestamp(holdout_from)
    except ValueError as exc:
        raise ResearchError(f"holdout date must look like YYYY-MM-DD, got {holdout_from!r}") from exc
    cut = cut.tz_localize("UTC") if cut.tzinfo is None else cut.tz_convert("UTC")
    research = df[df.index < cut]
    if research.empty:
        raise ResearchError(f"no data before the holdout date {holdout_from} (data starts {df.index[0]})")
    return ResearchData(research, df[df.index >= cut], seconds, path, str(cut.date()))


# ---- objective ----------------------------------------------------------------


def bar_returns(equity: Sequence[float] | np.ndarray) -> np.ndarray:
    """Per-bar log returns of an equity curve (fees and slippage already inside)."""
    eq = np.asarray(equity, dtype=float)
    if len(eq) < 2:
        return np.zeros(0)
    if (eq <= 0).any() or not np.isfinite(eq).all():
        raise ResearchError("equity must stay finite and > 0")
    return np.diff(np.log(eq))


def objective_value(objective: str, returns: np.ndarray, bars_per_year: float) -> float:
    if objective == "profit_factor":
        gains = float(returns[returns > 0].sum())
        losses = float(-returns[returns < 0].sum())
        if losses <= 0.0:
            return 1.0 if gains <= 0.0 else MAX_PROFIT_FACTOR
        return min(gains / losses, MAX_PROFIT_FACTOR)
    if objective == "log_return":
        return float(returns.sum())
    if objective == "sharpe":
        if len(returns) < 2:
            return 0.0
        sd = float(returns.std(ddof=1))
        return 0.0 if sd == 0.0 else float(returns.mean()) / sd * math.sqrt(bars_per_year)
    raise ResearchError(f"unknown objective {objective!r}")


# ---- optimisation -----------------------------------------------------------------


@dataclass(frozen=True)
class Evaluation:
    coords: tuple[int, ...]
    params: Params
    score: float | None  # None: invalid parameters or too little data for the warmup
    trades: int


@dataclass(frozen=True)
class Selection:
    params: Params
    statistic: float  # what the permutation tests compare ("plateau": worst score in the neighbourhood)
    score: float  # raw objective of the selected setting
    trades: int
    best_params: Params
    best_score: float
    surface: tuple[Evaluation, ...]


def evaluate(df: pd.DataFrame, setup: Setup, params: Params, coords: tuple[int, ...] = ()) -> Evaluation:
    try:
        strategy = build_strategy(setup.strategy, params)
    except ValueError:
        return Evaluation(coords, params, None, 0)
    if len(df) <= strategy.warmup + 2:
        return Evaluation(coords, params, None, 0)
    res = run_backtest(df, strategy, setup.risk, setup.symbol, setup.starting_quote, setup.fee_pct, setup.slippage_pct)
    bpy = SECONDS_PER_YEAR / bar_seconds(df.index)
    value = objective_value(setup.objective, bar_returns(res.equity.to_numpy()), bpy)
    return Evaluation(coords, params, value, int(res.stats["closed_trades"]))


def select(evaluations: Sequence[Evaluation], rule: str) -> Selection:
    """Choose a setting. "plateau" is maximin: it picks the setting whose WORST direct grid
    neighbour (itself included) scores best, so an isolated lucky spike loses to a broad
    profitable region, and a setting next to a spike gains nothing from it."""
    valid = [(e, e.score) for e in evaluations if e.score is not None]
    if not valid:
        raise ResearchError("no parameter combination in the grid is valid for this data (warmup too long?)")
    best, best_score = max(valid, key=lambda item: item[1])
    if rule == "best":
        chosen, statistic = best, best_score
    elif rule == "plateau":

        def smoothed(e: Evaluation) -> float:
            near = [
                s
                for o, s in valid
                if max((abs(a - b) for a, b in zip(o.coords, e.coords, strict=True)), default=0) <= 1
            ]
            return float(min(near))

        statistic, chosen = max(((smoothed(e), e) for e, _ in valid), key=lambda item: item[0])
    else:
        raise ResearchError(f"unknown selection {rule!r}")
    score = chosen.score if chosen.score is not None else best_score
    return Selection(chosen.params, statistic, score, chosen.trades, best.params, best_score, tuple(evaluations))


def optimize(df: pd.DataFrame, setup: Setup) -> Selection:
    return select([evaluate(df, setup, params, coords) for coords, params in setup.combos()], setup.selection)


# ---- walk-forward ---------------------------------------------------------------


@dataclass(frozen=True)
class Fold:
    train_first: str
    test_first: str
    test_last: str
    params: Params
    train_statistic: float
    test_score: float
    test_trades: int


@dataclass(frozen=True)
class WalkForward:
    folds: tuple[Fold, ...]
    returns: np.ndarray  # out-of-sample bar log returns, all folds concatenated
    statistic: float
    trades: int


def out_of_sample(df: pd.DataFrame, setup: Setup, params: Params, first: int, last: int) -> tuple[np.ndarray, int]:
    """Trade ``params`` on bars [first, last) of ``df``, flat before and forced flat after.

    Bars before ``first`` are only indicator warmup (no signal is acted on there). A
    position still open at the end is charged a market exit at the last close, so a
    window never banks unrealised gains. Returns (bar log returns, closed trades).
    """
    strategy = build_strategy(setup.strategy, params)
    lead = strategy.warmup
    if first < lead:
        raise ResearchError(f"need {lead} warmup bars before the test window, only {first} available")
    segment = df.iloc[first - lead : last]
    res = run_backtest(
        segment, strategy, setup.risk, setup.symbol, setup.starting_quote, setup.fee_pct, setup.slippage_pct
    )
    equity = res.equity.to_numpy(dtype=float)[max(lead - 1, 0) :].copy()
    trades = int(res.stats["closed_trades"])
    open_qty = 0.0
    for trade in res.trades:
        if trade["side"] == "buy":
            open_qty = float(trade["qty"])
        else:
            open_qty = 0.0
    if open_qty > 0:
        value = open_qty * float(segment["close"].iloc[-1])
        proceeds = value * (1 - setup.slippage_pct / 100) * (1 - setup.fee_pct / 100)
        equity[-1] -= value - proceeds
        trades += 1
    return bar_returns(equity), trades


def walk_forward(df: pd.DataFrame, setup: Setup, train_bars: int, test_bars: int) -> WalkForward:
    n = len(df)
    if train_bars < 3 or test_bars < 3:
        raise ResearchError("train and test windows need at least 3 bars each")
    if train_bars + 3 > n:
        raise ResearchError(f"{n} bars cannot hold a {train_bars}-bar train window plus a test window")
    bpy = SECONDS_PER_YEAR / bar_seconds(df.index)
    folds: list[Fold] = []
    chunks: list[np.ndarray] = []
    trades = 0
    for first in range(train_bars, n, test_bars):
        last = min(first + test_bars, n)
        if last - first < 3:
            break
        chosen = optimize(df.iloc[first - train_bars : first], setup)
        rets, fold_trades = out_of_sample(df, setup, chosen.params, first, last)
        chunks.append(rets)
        trades += fold_trades
        folds.append(
            Fold(
                train_first=str(df.index[first - train_bars]),
                test_first=str(df.index[first]),
                test_last=str(df.index[last - 1]),
                params=chosen.params,
                train_statistic=chosen.statistic,
                test_score=objective_value(setup.objective, rets, bpy),
                test_trades=fold_trades,
            )
        )
    returns = np.concatenate(chunks)
    return WalkForward(tuple(folds), returns, objective_value(setup.objective, returns, bpy), trades)


# ---- permutation tests ------------------------------------------------------------


@dataclass(frozen=True)
class PermutationTest:
    statistic: float
    permuted: tuple[float, ...]
    p_value: float
    seed: int


def p_value(real: float, permuted: Sequence[float]) -> float:
    """Share of permutations at least as good as the real data, counting the real data
    itself as one of the possible orderings: (k + 1) / (n + 1), never 0."""
    k = sum(1 for value in permuted if value >= real)
    return (k + 1) / (len(permuted) + 1)


_WORKER: dict[str, Any] = {}


def _init_worker(df: pd.DataFrame, setup: Setup, train_bars: int, test_bars: int, engine_log_level: int) -> None:
    _WORKER.update(df=df, setup=setup, train_bars=train_bars, test_bars=test_bars)
    logging.getLogger("bot.engine").setLevel(engine_log_level)


def _permuted_statistic(job: tuple[str, np.random.SeedSequence]) -> float:
    kind, seed = job
    df: pd.DataFrame = _WORKER["df"]
    setup: Setup = _WORKER["setup"]
    rng = np.random.default_rng(seed)
    try:
        if kind == "is":
            return optimize(permute_bars(df, rng), setup).statistic
        train_bars, test_bars = _WORKER["train_bars"], _WORKER["test_bars"]
        return walk_forward(permute_bars(df, rng, start=train_bars - 1), setup, train_bars, test_bars).statistic
    except ResearchError:
        return -math.inf  # nothing valid on this ordering: it cannot beat the real data


def run_permutations(
    kind: str,
    df: pd.DataFrame,
    setup: Setup,
    n: int,
    seed: int,
    workers: int = 1,
    train_bars: int = 0,
    test_bars: int = 0,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[float, ...]:
    """Statistic of the gate on ``n`` permutations; identical for any ``workers``."""
    if kind not in ("is", "wf"):
        raise ValueError(f"kind must be 'is' or 'wf', got {kind!r}")
    if n < 1:
        raise ResearchError("the number of permutations must be >= 1")
    jobs = [(kind, s) for s in np.random.SeedSequence(seed).spawn(n)]
    init = (df, setup, train_bars, test_bars, logging.getLogger("bot.engine").getEffectiveLevel())
    out: list[float] = []
    if workers <= 1:
        _init_worker(*init)
        try:
            for job in jobs:
                out.append(_permuted_statistic(job))
                if progress:
                    progress(len(out), n)
        finally:
            _WORKER.clear()
        return tuple(out)
    chunk = max(1, n // (workers * 8))
    with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker, initargs=init) as pool:
        for value in pool.map(_permuted_statistic, jobs, chunksize=chunk):
            out.append(value)
            if progress:
                progress(len(out), n)
    return tuple(out)


# ---- gates ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GateConfig:
    train_bars: int
    test_bars: int
    gates: tuple[int, ...] = (1, 2, 3, 4)
    min_trades: int = 30
    min_oos_trades: int = 10
    is_permutations: int = 1000
    wf_permutations: int = 200
    alpha_is: float = 0.01
    alpha_wf: float | None = None  # None: 0.05 when the out-of-sample span is <= 1 year, else 0.01
    seed: int = 42
    workers: int = 1
    stop_on_fail: bool = True

    def __post_init__(self) -> None:
        if not self.gates or set(self.gates) - set(GATE_NAMES):
            raise ResearchError(f"gates must be a non-empty subset of {sorted(GATE_NAMES)}")
        for name in ("alpha_is", "alpha_wf"):
            value = getattr(self, name)
            if value is not None and not 0 < value < 1:
                raise ResearchError(f"{name} must be in (0, 1)")
        if self.workers < 1:
            raise ResearchError("workers must be >= 1")


@dataclass
class GateResult:
    gate: int
    passed: bool
    statistic: float | None
    p_value: float | None = None
    alpha: float | None = None
    n_permutations: int | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    permuted: tuple[float, ...] = ()
    reason: str = ""

    @property
    def name(self) -> str:
        return GATE_NAMES[self.gate]


def estimate_backtests(n_bars: int, setup: Setup, cfg: GateConfig) -> int:
    grid = len(setup.combos())
    folds = max(0, math.ceil((n_bars - cfg.train_bars) / cfg.test_bars))
    walk = folds * (grid + 1)
    count = 0
    if cfg.gates and min(cfg.gates) <= 2:
        count += grid + 1  # real in-sample optimisation (+ the selected setting's report)
    if 2 in cfg.gates:
        count += cfg.is_permutations * grid
    if 3 in cfg.gates:
        count += walk
    if 4 in cfg.gates:
        count += cfg.wf_permutations * walk
    return count


def wf_alpha(cfg: GateConfig, n_bars: int, seconds_per_bar: float) -> float:
    if cfg.alpha_wf is not None:
        return cfg.alpha_wf
    oos_years = (n_bars - cfg.train_bars) * seconds_per_bar / SECONDS_PER_YEAR
    return 0.05 if oos_years <= 1.0 else 0.01


def run_gates(
    df: pd.DataFrame,
    setup: Setup,
    cfg: GateConfig,
    progress: Callable[[str, int, int], None] | None = None,
) -> list[GateResult]:
    """Run the requested gates in order; by default stop after the first failure."""
    if cfg.train_bars + 3 > len(df):
        raise ResearchError(
            f"{len(df)} bars cannot hold the {cfg.train_bars}-bar train window plus a test window: "
            "download more data or shorten --train-days"
        )
    in_sample = df.iloc[: cfg.train_bars]
    seconds = bar_seconds(df.index)
    results: list[GateResult] = []
    cache: dict[str, Any] = {}

    def in_sample_selection() -> Selection:
        if "is" not in cache:
            cache["is"] = optimize(in_sample, setup)
        return cache["is"]  # type: ignore[no-any-return]

    def real_walk_forward() -> WalkForward:
        if "wf" not in cache:
            cache["wf"] = walk_forward(df, setup, cfg.train_bars, cfg.test_bars)
        return cache["wf"]  # type: ignore[no-any-return]

    def report(name: str) -> Callable[[int, int], None] | None:
        if progress is None:
            return None
        callback = progress
        return lambda done, total: callback(name, done, total)

    for gate in sorted(cfg.gates):
        if gate == 1:
            result = _gate_in_sample(in_sample, in_sample_selection(), setup, cfg)
        elif gate == 2:
            chosen = in_sample_selection()
            real = chosen.statistic
            permuted = run_permutations(
                "is", in_sample, setup, cfg.is_permutations, cfg.seed, cfg.workers, progress=report("is_mcpt")
            )
            p = p_value(real, permuted)
            result = GateResult(
                2,
                p < cfg.alpha_is,
                real,
                p,
                cfg.alpha_is,
                len(permuted),
                permuted=permuted,
                reason=_p_reason(p, cfg.alpha_is),
                detail={"selected_params": {k: chosen.params[k] for k in sorted(setup.grid)}},
            )
        elif gate == 3:
            wf = real_walk_forward()
            passed = wf.statistic > setup.baseline and wf.trades >= cfg.min_oos_trades
            reason = (
                f"out-of-sample {setup.objective} {wf.statistic:.4f} vs break-even {setup.baseline:g}, "
                f"{wf.trades} trades (min {cfg.min_oos_trades})"
            )
            result = GateResult(3, passed, wf.statistic, detail=_walk_forward_detail(wf, cfg), reason=reason)
        else:
            real = real_walk_forward().statistic
            permuted = run_permutations(
                "wf",
                df,
                setup,
                cfg.wf_permutations,
                cfg.seed,
                cfg.workers,
                cfg.train_bars,
                cfg.test_bars,
                progress=report("wf_mcpt"),
            )
            alpha = wf_alpha(cfg, len(df), seconds)
            p = p_value(real, permuted)
            result = GateResult(
                4, p < alpha, real, p, alpha, len(permuted), permuted=permuted, reason=_p_reason(p, alpha)
            )
        results.append(result)
        log.info("gate %d %s: %s", gate, result.name, "PASS" if result.passed else "FAIL")
        if cfg.stop_on_fail and not result.passed:
            break
    return results


def _gate_in_sample(df: pd.DataFrame, chosen: Selection, setup: Setup, cfg: GateConfig) -> GateResult:
    stats = run_backtest(
        df,
        build_strategy(setup.strategy, chosen.params),
        setup.risk,
        setup.symbol,
        setup.starting_quote,
        setup.fee_pct,
        setup.slippage_pct,
    ).stats
    warnings = []
    pf, win = stats.get("profit_factor"), float(stats.get("win_rate_pct") or 0.0)
    if stats["closed_trades"] >= cfg.min_trades and (
        (pf is not None and pf > SUSPICIOUS_PROFIT_FACTOR) or win > SUSPICIOUS_WIN_RATE
    ):
        warnings.append("suspiciously good in-sample result: check for look-ahead or a data error before trusting it")
    passed = chosen.trades >= cfg.min_trades and chosen.score > setup.baseline and chosen.statistic > setup.baseline
    reason = (
        f"selected {setup.objective} {chosen.score:.4f}, neighbourhood {chosen.statistic:.4f} vs break-even "
        f"{setup.baseline:g}, {chosen.trades} trades (min {cfg.min_trades})"
    )
    keys = sorted(setup.grid)
    detail = {
        "selected_params": {k: chosen.params[k] for k in keys},
        "selected_score": chosen.score,
        "selected_trades": chosen.trades,
        "best_params": {k: chosen.best_params[k] for k in keys},
        "best_score": chosen.best_score,
        "backtest": stats,
        "warnings": warnings,
        "surface": [
            {"params": {k: e.params[k] for k in keys}, "score": e.score, "trades": e.trades} for e in chosen.surface
        ],
    }
    return GateResult(1, passed, chosen.statistic, detail=detail, reason=reason)


def _p_reason(p: float, alpha: float) -> str:
    return f"p {p:.4f} {'<' if p < alpha else '>='} alpha {alpha:g}"


def _walk_forward_detail(wf: WalkForward, cfg: GateConfig) -> dict[str, Any]:
    return {
        "oos_trades": wf.trades,
        "min_oos_trades": cfg.min_oos_trades,
        "oos_bars": int(len(wf.returns)),
        "oos_log_return": float(wf.returns.sum()),
        "folds": [asdict(f) for f in wf.folds],
    }


def evaluate_holdout(data: ResearchData, setup: Setup, params: Params) -> dict[str, Any]:
    """Trade ``params`` once over the holdout, warmed up on the bars just before it."""
    if data.holdout.empty:
        raise ResearchError("there are no bars at/after the holdout date in this data")
    full = pd.concat([data.frame, data.holdout])
    first = len(data.frame)
    returns, trades = out_of_sample(full, setup, params, first, len(full))
    bpy = SECONDS_PER_YEAR / data.bar_seconds
    return {
        "statistic": objective_value(setup.objective, returns, bpy),
        "baseline": setup.baseline,
        "trades": trades,
        "log_return": float(returns.sum()),
        "bars": int(len(data.holdout)),
        "first": str(data.holdout.index[0]),
        "last": str(data.holdout.index[-1]),
    }


def default_workers() -> int:
    return max(1, (os.cpu_count() or 2) - 1)

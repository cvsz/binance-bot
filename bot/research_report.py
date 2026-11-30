"""Research run artefacts: JSON report, Markdown summary, CSVs and ledger rows.

Everything here is derived from the gate results; nothing is recomputed, so what a
human (or an LLM orchestrating the nightly run) reads is exactly what was measured.
"""

from __future__ import annotations

import csv
import json
import math
import subprocess
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from .ledger import hypothesis_key, json_default
from .research import GATE_NAMES, GateConfig, GateResult, ResearchData, Setup


def to_json(obj: Any, **kwargs: Any) -> str:
    """json.dumps that turns numpy scalars into plain numbers."""
    return json.dumps(obj, default=json_default, **kwargs)


def plain(obj: Any) -> Any:
    """Deep copy with numpy scalars converted, safe for json/sqlite."""
    return json.loads(to_json(obj))


def git_sha(root: Path | None = None) -> str | None:
    """Commit of the code that produced a result (None outside a git checkout)."""
    try:
        out = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["git", "rev-parse", "--short=12", "HEAD"],  # noqa: S607 - git from PATH is the intended tool
            cwd=root,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def verdict(results: list[GateResult], cfg: GateConfig) -> str:
    if any(not r.passed for r in results):
        return "FAIL"
    return "PASS" if {r.gate for r in results} == set(cfg.gates) else "INCOMPLETE"


def build_report(
    data: ResearchData,
    setup: Setup,
    cfg: GateConfig,
    results: list[GateResult],
    run_id: str,
    sha: str | None,
) -> dict[str, Any]:
    frame = data.frame
    return {
        "run_id": run_id,
        "created_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_sha": sha,
        "verdict": verdict(results, cfg),
        "data": {
            "path": data.path,
            "sha256": data.sha256,
            "first": str(frame.index[0]),
            "last": str(frame.index[-1]),
            "bars": len(frame),
            "timeframe": data.timeframe,
            "holdout_from": data.holdout_from,
            "holdout_bars": len(data.holdout),
        },
        "setup": {
            "strategy": setup.strategy,
            "symbol": setup.symbol,
            "base_params": dict(setup.base_params),
            "grid": {k: list(v) for k, v in setup.grid.items()},
            "objective": setup.objective,
            "baseline": setup.baseline,
            "selection": setup.selection,
            "risk": asdict(setup.risk),
            "fee_pct": setup.fee_pct,
            "slippage_pct": setup.slippage_pct,
            "starting_quote": setup.starting_quote,
        },
        "config": asdict(cfg),
        "gates": [
            {
                "gate": r.gate,
                "name": r.name,
                "passed": r.passed,
                "statistic": _finite(r.statistic),
                "p_value": r.p_value,
                "alpha": r.alpha,
                "n_permutations": r.n_permutations,
                "reason": r.reason,
                "permuted_summary": _summary(r.permuted) if r.permuted else None,
                "detail": r.detail,
            }
            for r in results
        ],
        "not_run": [GATE_NAMES[g] for g in sorted(set(cfg.gates) - {r.gate for r in results})],
    }


def _finite(value: float | None) -> float | None:
    return value if value is None or math.isfinite(value) else None


def _summary(values: tuple[float, ...]) -> dict[str, Any]:
    finite = np.array([v for v in values if math.isfinite(v)], dtype=float)
    if not len(finite):
        return {"n": len(values), "finite": 0}
    return {
        "n": len(values),
        "finite": int(len(finite)),
        "min": float(finite.min()),
        "median": float(np.median(finite)),
        "p95": float(np.percentile(finite, 95)),
        "max": float(finite.max()),
    }


def ledger_rows(report: dict[str, Any]) -> list[dict[str, Any]]:
    """One ledger row per gate that ran (failures included)."""
    data, setup, cfg = report["data"], report["setup"], report["config"]
    rows = []
    for gate in report["gates"]:
        detail = plain({k: v for k, v in gate["detail"].items() if k != "surface"})
        params = detail.get("selected_params")
        key = hypothesis_key(
            gate=gate["name"],
            strategy=setup["strategy"],
            symbol=setup["symbol"],
            timeframe=data["timeframe"],
            data_sha256=data["sha256"],
            objective=setup["objective"],
            selection=setup["selection"],
            grid=setup["grid"],
            base_params=setup["base_params"],
            risk=setup["risk"],
            costs=[setup["fee_pct"], setup["slippage_pct"]],
            windows=[cfg["train_bars"], cfg["test_bars"]],
        )
        rows.append(
            {
                "run_id": report["run_id"],
                "gate": gate["name"],
                "test_key": key,
                "strategy": setup["strategy"],
                "symbol": setup["symbol"],
                "timeframe": data["timeframe"],
                "data_sha256": data["sha256"],
                "data_first": data["first"],
                "data_last": data["last"],
                "bars": data["bars"],
                "holdout_from": data["holdout_from"],
                "objective": setup["objective"],
                "selection": setup["selection"],
                "grid": setup["grid"],
                "params": params,
                "statistic": gate["statistic"],
                "n_permutations": gate["n_permutations"],
                "seed": cfg["seed"] if gate["n_permutations"] else None,
                "p_value": gate["p_value"],
                "alpha": gate["alpha"],
                "passed": gate["passed"],
                "git_sha": report["git_sha"],
                "detail": detail,
            }
        )
    return rows


def text_histogram(values: tuple[float, ...], real: float | None, bins: int = 20, width: int = 40) -> list[str]:
    finite = [v for v in values if math.isfinite(v)]
    if not finite:
        return ["(no finite permutation results)"]
    points = finite + ([real] if real is not None and math.isfinite(real) else [])
    lo, hi = min(points), max(points)
    if hi <= lo:
        hi = lo + 1e-9
    counts, edges = np.histogram(finite, bins=bins, range=(lo, hi))
    top = max(int(counts.max()), 1)
    lines = []
    for i, count in enumerate(counts):
        inside = real is not None and (edges[i] <= real < edges[i + 1] or (i == bins - 1 and real == edges[-1]))
        bar = "#" * int(round(count / top * width))
        lines.append(f"{edges[i]:>12.4f} | {bar}{'  <== real data' if inside else ''}")
    return lines


def render_markdown(report: dict[str, Any], results: list[GateResult]) -> str:
    data, setup = report["data"], report["setup"]
    out = [
        f"# Research gates: {setup['strategy']} on {setup['symbol']} {data['timeframe']} — {report['verdict']}",
        "",
        f"- run `{report['run_id']}`, code `{report['git_sha'] or 'unknown'}`, created {report['created_utc']}",
        f"- data `{data['path']}`: {data['bars']} bars {data['first']} → {data['last']} "
        f"(sha256 {data['sha256'][:12]}…)",
        f"- locked holdout from {data['holdout_from']} ({data['holdout_bars']} bars, not used here)"
        if data["holdout_from"]
        else "- no locked holdout reserved (recommended: --holdout-from)",
        f"- objective `{setup['objective']}` (break-even {setup['baseline']}), selection `{setup['selection']}`, "
        f"grid `{json.dumps(setup['grid'])}`",
        "",
        "| Gate | Result | Statistic | p-value | alpha | Why |",
        "|---|---|---|---|---|---|",
    ]
    for g in report["gates"]:
        stat = "—" if g["statistic"] is None else f"{g['statistic']:.4f}"
        p = "—" if g["p_value"] is None else f"{g['p_value']:.4f}"
        alpha = "—" if g["alpha"] is None else f"{g['alpha']:g}"
        result = "PASS" if g["passed"] else "FAIL"
        out.append(f"| {g['gate']} {g['name']} | {result} | {stat} | {p} | {alpha} | {g['reason']} |")
    for name in report["not_run"]:
        out.append(f"| {name} | not run | — | — | — | an earlier gate failed |")
    for r in results:
        out += ["", f"## {r.gate} {r.name}", ""]
        if r.gate == 1:
            d = r.detail
            bt = d["backtest"]
            out += [
                f"- selected {d['selected_params']} score {d['selected_score']:.4f}, trades {d['selected_trades']}",
                f"- best single point {d['best_params']} score {d['best_score']:.4f}",
                f"- backtest of the selection: return {bt['total_return_pct']}% "
                f"(buy & hold {bt['buy_and_hold_pct']}%), max DD {bt['max_drawdown_pct']}%, "
                f"PF {bt['profit_factor']}, win rate {bt['win_rate_pct']}%",
            ]
            out += [f"- WARNING: {w}" for w in d["warnings"]]
        elif r.gate == 3:
            d = r.detail
            out += [
                f"- out-of-sample: {d['oos_bars']} bars, {d['oos_trades']} trades (min {d['min_oos_trades']}), "
                f"log return {d['oos_log_return']:.4f}",
                "",
                "| Test window | Params | Train statistic | Test score | Trades |",
                "|---|---|---|---|---|",
            ]
            keys = sorted(setup["grid"])
            for f in d["folds"]:
                params = {k: f["params"][k] for k in keys}
                out.append(
                    f"| {f['test_first'][:10]} → {f['test_last'][:10]} | {params} | {f['train_statistic']:.4f} "
                    f"| {f['test_score']:.4f} | {f['test_trades']} |"
                )
        else:
            real_stat = r.statistic if r.statistic is not None else float("nan")
            beat = sum(1 for v in r.permuted if v >= real_stat)
            out += [
                f"- {beat} of {len(r.permuted)} permutations scored at least as well as the real data",
                f"- p = (k + 1) / (n + 1) = {r.p_value:.4f}: if the strategy had no edge, a result this good would "
                "appear about this often. It is not the probability that the edge is real.",
                "",
                "```",
                *text_histogram(r.permuted, r.statistic),
                "```",
            ]
    out += [
        "",
        "Passing every gate earns paper trading, not real money: see docs/RESEARCH.md and docs/RISK.md.",
        "",
    ]
    return "\n".join(out)


def write_report(report: dict[str, Any], results: list[GateResult], out_dir: Path) -> Path:
    """Write report.json, summary.md and per-gate CSVs into ``out_dir/<run_id>/``."""
    target: Path = out_dir / str(report["run_id"])
    target.mkdir(parents=True, exist_ok=True)
    (target / "report.json").write_text(to_json(report, indent=2), encoding="utf-8")
    (target / "summary.md").write_text(render_markdown(report, results), encoding="utf-8")
    for r in results:
        if r.permuted:
            with (target / f"{r.name}_permutations.csv").open("w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(["permutation", "statistic"])
                writer.writerows((i, v) for i, v in enumerate(r.permuted))
        if r.gate == 1:
            keys = sorted(report["setup"]["grid"])
            with (target / "in_sample_grid.csv").open("w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow([*keys, "score", "trades"])
                for point in r.detail["surface"]:
                    writer.writerow([*(point["params"][k] for k in keys), point["score"], point["trades"]])
        if r.gate == 3:
            with (target / "walk_forward_folds.csv").open("w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(
                    ["train_first", "test_first", "test_last", "params", "train_statistic", "test_score", "trades"]
                )
                for f in r.detail["folds"]:
                    writer.writerow(
                        [
                            f["train_first"],
                            f["test_first"],
                            f["test_last"],
                            json.dumps(f["params"], sort_keys=True),
                            f["train_statistic"],
                            f["test_score"],
                            f["test_trades"],
                        ]
                    )
    return target

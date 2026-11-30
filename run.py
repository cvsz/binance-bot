#!/usr/bin/env python3
"""Binance spot trading bot.

python run.py backtest --days 180          # test a strategy on history
python run.py backtest --csv data.csv      # ...or on your own OHLCV CSV
python run.py paper                        # live prices, simulated money
python run.py live                         # Binance TESTNET orders (exchange.testnet: true)
python run.py live --real-money            # REAL orders (needs extra confirmation)
python run.py status --mode paper          # position, balances, recent trades
python run.py dashboard                    # web dashboard at http://localhost:8080
python run.py health --mode paper          # exit 0 if the bot's heartbeat is fresh (Docker/monitoring)
python run.py resume --mode live           # clear a kill-switch halt after checking the account
python run.py backup --dir backups         # consistent copy of every bot database (safe while running)
python run.py research gates --csv data.csv --grid fast=5,9,13 --grid slow=21,34,55   # 4-gate validation
python run.py research fdr                 # false-discovery control over every recorded test
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

from bot.config import check_live_allowed, load_config


class JsonFormatter(logging.Formatter):
    """JSON log formatter for production log aggregation."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, datefmt="%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload)


def cmd_backtest(cfg, args) -> int:
    from bot.backtest import run_backtest
    from bot.data import fetch_history, load_csv
    from bot.runner import make_exchange
    from bot.strategies import build_strategy

    if not args.verbose:
        logging.getLogger("bot.engine").setLevel(logging.WARNING)
    if args.csv:
        df = load_csv(args.csv)
    else:
        df = fetch_history(make_exchange(cfg, authenticated=False), cfg.symbol, cfg.timeframe, args.days)
    strategy = build_strategy(cfg.strategy, cfg.strategy_params)
    res = run_backtest(df, strategy, cfg.risk, cfg.symbol, cfg.paper_starting_quote, cfg.fee_pct, cfg.slippage_pct)
    print(f"\n{cfg.symbol} {cfg.timeframe}  {df.index[0]} -> {df.index[-1]}  ({len(df)} candles)")
    print(f"strategy: {cfg.strategy} {cfg.strategy_params}\n")
    for k, v in res.stats.items():
        print(f"  {k:<18} {v}")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    import pandas as pd

    pd.DataFrame(res.trades).to_csv(out / "backtest_trades.csv", index=False)
    res.equity.to_csv(out / "backtest_equity.csv")
    print(f"\n  trades -> {out / 'backtest_trades.csv'}\n  equity -> {out / 'backtest_equity.csv'}")
    return 0


def cmd_run(cfg, args, mode: str) -> int:
    from bot.lock import LockError
    from bot.runner import Runner

    if mode == "live":
        try:
            check_live_allowed(cfg, args.real_money)
        except PermissionError as exc:
            print(f"refusing to start live trading: {exc}", file=sys.stderr)
            return 2
        if not cfg.testnet:
            print("!!! REAL-MONEY MODE: orders will use real funds on Binance !!!", file=sys.stderr)
    try:
        runner = Runner(cfg, mode, real_money=getattr(args, "real_money", False))
    except LockError as exc:
        # another bot instance owns this mode's database (tmux, Docker or a systemd service):
        # exit 2 so supervisors do not restart into the same conflict
        print(
            f"refusing to start {mode}: database in use by another bot instance ({exc}) - stop it first",
            file=sys.stderr,
        )
        return 2
    return runner.run()


def cmd_health(cfg, args) -> int:
    from bot.config import db_path_for
    from bot.dashboard import heartbeat_status
    from bot.store import Store

    path = db_path_for(cfg, args.mode)
    if not path.exists():
        print(f"unhealthy: no database at {path}")
        return 1
    hb = Store(path, read_only=True).get("heartbeat") or {}
    status, age = heartbeat_status(hb)
    print(f"{status}" + (f" (heartbeat {age:.0f}s ago)" if age is not None else ""))
    return 0 if status == "online" else 1


def cmd_resume(cfg, args) -> int:
    from bot.config import db_path_for
    from bot.engine import RESUME_KEY
    from bot.store import Store

    path = db_path_for(cfg, args.mode)
    if not path.exists():
        print(f"no state yet at {path}")
        return 1
    s = Store(path)
    reason = (s.get("risk") or {}).get("halted_reason")
    if not reason:
        print("bot is not halted; nothing to do")
        return 0
    import pandas as pd

    s.put(RESUME_KEY, pd.Timestamp.now(tz="UTC").isoformat())
    print(
        f"resume requested (was halted: {reason}).\n"
        "A running bot applies it on its next poll; otherwise it applies on next start."
    )
    return 0


def cmd_status(cfg, args) -> int:
    from bot.config import db_path_for
    from bot.store import Store

    path = db_path_for(cfg, args.mode)
    if not path.exists():
        print(f"no state yet at {path}")
        return 1
    s = Store(path)
    print(
        json.dumps(
            {
                "position": s.get("position"),
                "risk": s.get("risk"),
                "paper_balances": s.get("paper_balances"),
                "last_bar": s.get("last_bar"),
                "recent_trades": s.trades()[-10:],
            },
            indent=2,
            default=str,
        )
    )
    return 0


def cmd_dashboard(cfg, args) -> int:
    from bot.config import DB_MODES, db_path_for
    from bot.dashboard import serve

    try:
        serve({m: db_path_for(cfg, m) for m in DB_MODES}, args.host, args.port)
    except PermissionError as exc:
        print(f"refusing to start dashboard: {exc}", file=sys.stderr)
        return 2
    return 0


def cmd_backup(cfg, args) -> int:
    import sqlite3
    import time

    from bot.config import DB_MODES

    base = Path(cfg.db_path)
    out = Path(args.dir)
    ts = time.strftime("%Y%m%d-%H%M%S")
    done = 0
    for suffix in DB_MODES.values():
        src = base.with_name(base.stem + suffix + base.suffix)
        if not src.exists():
            continue
        out.mkdir(parents=True, exist_ok=True)
        dst = out / f"{src.stem}.{ts}{src.suffix}"
        # SQLite online backup API: consistent even while the bot is writing
        s = sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True)
        d = sqlite3.connect(dst)
        try:
            s.backup(d)
        finally:
            d.close()
            s.close()
        print(f"  {src} -> {dst}")
        done += 1
    if not done:
        print(f"no databases found next to {base}")
        return 1
    return 0


def _research_setup(cfg, args, grid: dict, single: dict):
    from bot.research import Setup

    strategy = args.strategy or cfg.strategy
    base = dict(cfg.strategy_params) if strategy == cfg.strategy else {}
    base.update(single)
    for name in grid:
        base.pop(name, None)
    return Setup(
        strategy=strategy,
        base_params=base,
        grid=grid,
        risk=cfg.risk,
        symbol=args.symbol or cfg.symbol,
        starting_quote=cfg.paper_starting_quote,
        fee_pct=cfg.fee_pct,
        slippage_pct=cfg.slippage_pct,
        objective=args.objective,
        selection=getattr(args, "selection", "plateau"),
    )


def cmd_research_gates(cfg, args) -> int:
    import uuid

    from bot import research
    from bot.ledger import ResearchLedger
    from bot.research_report import build_report, git_sha, ledger_rows, write_report

    if not args.verbose:
        logging.getLogger("bot.engine").setLevel(logging.WARNING)
    data = research.load_research_data(args.csv, args.holdout_from)
    setup = _research_setup(
        cfg, args, research.parse_assignments(args.grid), research.parse_assignments(args.param, single=True)
    )
    try:
        gates = tuple(sorted({int(g) for g in args.gates.split(",") if g.strip()}))
    except ValueError:
        raise research.ResearchError(f"--gates must be a list like 1,2,3,4, got {args.gates!r}") from None
    gate_cfg = research.GateConfig(
        train_bars=data.bars(args.train_days),
        test_bars=data.bars(args.test_days),
        gates=gates,
        min_trades=args.min_trades,
        min_oos_trades=args.min_oos_trades,
        is_permutations=args.perms,
        wf_permutations=args.wf_perms,
        alpha_is=args.alpha_is,
        alpha_wf=args.alpha_wf,
        seed=args.seed,
        workers=args.workers or research.default_workers(),
        stop_on_fail=not args.no_stop,
    )
    frame = data.frame
    print(f"{setup.strategy} on {args.csv}: {len(frame)} {data.timeframe} bars {frame.index[0]} -> {frame.index[-1]}")
    if data.timeframe != cfg.timeframe:
        print(f"  note: data is {data.timeframe}, config.yaml timeframe is {cfg.timeframe} (the data decides)")
    if data.holdout_from:
        print(f"  holdout: from {data.holdout_from} ({len(data.holdout)} bars, never used here)")
    else:
        print("  holdout: none (recommended: --holdout-from YYYY-MM-DD)")
    print(
        f"  grid {dict(setup.grid)} -> {len(setup.combos())} settings; train {gate_cfg.train_bars} bars, "
        f"test {gate_cfg.test_bars} bars; gates {','.join(map(str, gates))}; workers {gate_cfg.workers}"
    )
    print(f"  ~{research.estimate_backtests(len(frame), setup, gate_cfg):,} backtests\n")

    def progress(name: str, done: int, total: int) -> None:
        if done == total or done % max(1, total // 10) == 0:
            print(f"  {name}: {done}/{total}", flush=True)

    results = research.run_gates(frame, setup, gate_cfg, progress)
    run_id = time.strftime("%Y%m%d-%H%M%S") + f"-{setup.strategy}-{uuid.uuid4().hex[:6]}"
    report = build_report(data, setup, gate_cfg, results, run_id, git_sha(Path(__file__).resolve().parent))
    target = write_report(report, results, Path(args.out))
    ledger = ResearchLedger(args.ledger)
    for row in ledger_rows(report):
        ledger.record(row)
    print()
    for g in report["gates"]:
        extra = f" p={g['p_value']:.4f} (alpha {g['alpha']:g})" if g["p_value"] is not None else ""
        stat = "n/a" if g["statistic"] is None else f"{g['statistic']:.4f}"
        print(f"  gate {g['gate']} {g['name']:<12} {'PASS' if g['passed'] else 'FAIL'}  statistic={stat}{extra}")
        print(f"         {g['reason']}")
    for name in report["not_run"]:
        print(f"  {name:<19} not run (an earlier gate failed)")
    print(f"\nverdict: {report['verdict']}\n  report -> {target / 'summary.md'}\n  ledger -> {args.ledger}")
    if args.notify:
        _notify_research(report, target / "summary.md")
    return 0 if report["verdict"] == "PASS" else 1


def _notify_research(report: dict, summary: Path) -> None:
    """Morning brief: one Telegram message per research run (same channel as trading alerts)."""
    from bot.notify import Notifier

    notifier = Notifier()
    if not notifier.enabled:
        print("  notify: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set - skipped")
        return
    setup, data = report["setup"], report["data"]
    lines = [f"🔬 research {setup['strategy']} {setup['symbol']} {data['timeframe']}: {report['verdict']}"]
    lines += [f"{g['gate']} {g['name']}: {'PASS' if g['passed'] else 'FAIL'} - {g['reason']}" for g in report["gates"]]
    lines += [f"{name}: not run" for name in report["not_run"]]
    lines.append(f"report: {summary}")
    notifier.send("\n".join(lines))
    if not notifier.flush(10.0):
        print("  notify: Telegram did not answer within 10s")


def cmd_research_fdr(cfg, args) -> int:
    from bot.ledger import ResearchLedger, benjamini_hochberg

    ledger = ResearchLedger(args.ledger)
    for gate in ("is_mcpt", "wf_mcpt"):
        rows = ledger.latest_per_test(gate)
        if not rows:
            print(f"{gate}: no permutation tests recorded yet")
            continue
        adjusted, flags = benjamini_hochberg([r["p_value"] for r in rows], args.q)
        print(f"{gate}: {len(rows)} distinct tests, Benjamini-Hochberg q={args.q:g} -> {sum(flags)} discovery(ies)")
        ranked = sorted(zip(rows, adjusted, flags, strict=True), key=lambda item: item[0]["p_value"])
        for row, adj, flag in ranked:
            print(
                f"  {'*' if flag else ' '} #{row['id']:<5} p={row['p_value']:.4f} q={adj:.4f} {row['strategy']} "
                f"{row['symbol']} {row['timeframe']} {row['data_first'][:10]}..{row['data_last'][:10]} "
                f"grid={row['grid']}" + (f" selected={row['params']}" if row["params"] else "")
            )
    print("\n* = still significant after correcting for every distinct test in the ledger")
    return 0


def cmd_research_holdout(cfg, args) -> int:
    from bot import research
    from bot.ledger import ResearchLedger, hypothesis_key
    from bot.research_report import git_sha, plain

    if not args.verbose:
        logging.getLogger("bot.engine").setLevel(logging.WARNING)
    data = research.load_research_data(args.csv, args.holdout_from)
    setup = _research_setup(cfg, args, {}, research.parse_assignments(args.param, single=True))
    params = dict(setup.base_params)
    ledger = ResearchLedger(args.ledger)
    window = {"strategy": setup.strategy, "symbol": setup.symbol, "timeframe": data.timeframe}
    earlier = [
        r
        for r in ledger.rows("holdout")
        if r["holdout_from"] == data.holdout_from and all(r[k] == v for k, v in window.items())
    ]
    if earlier and not args.force:
        print(
            f"refusing: this holdout window (from {data.holdout_from}) was already evaluated {len(earlier)}x for "
            f"{setup.strategy} {setup.symbol} {data.timeframe} (ledger ids {[r['id'] for r in earlier]}).\n"
            "Choosing between settings on the holdout turns it into in-sample data. Use a later --holdout-from "
            "for new ideas, or --force to record a deliberate re-use.",
            file=sys.stderr,
        )
        return 2
    result = research.evaluate_holdout(data, setup, params)
    passed = result["statistic"] > result["baseline"] and result["trades"] >= args.min_trades
    ledger.record(
        {
            "run_id": time.strftime("%Y%m%d-%H%M%S") + "-holdout",
            "gate": "holdout",
            "test_key": hypothesis_key(gate="holdout", holdout_from=data.holdout_from, **window),
            "strategy": setup.strategy,
            "symbol": setup.symbol,
            "timeframe": data.timeframe,
            "data_sha256": research.frame_sha256(data.holdout),
            "data_first": result["first"],
            "data_last": result["last"],
            "bars": result["bars"],
            "holdout_from": data.holdout_from,
            "objective": setup.objective,
            "params": params,
            "statistic": result["statistic"],
            "passed": passed,
            "git_sha": git_sha(Path(__file__).resolve().parent),
            "detail": plain({**result, "forced_reuse": bool(earlier), "previous_evaluations": len(earlier)}),
        }
    )
    print(
        f"holdout {result['first']} -> {result['last']} ({result['bars']} bars) {setup.strategy} {params}\n"
        f"  {setup.objective}={result['statistic']:.4f} (break-even {result['baseline']}), trades={result['trades']}, "
        f"log return={result['log_return']:.4f} (min trades {args.min_trades}) -> {'PASS' if passed else 'FAIL'}"
        + (f"\n  NOTE: forced re-use, {len(earlier)} earlier evaluation(s) of this window" if earlier else "")
    )
    return 0 if passed else 1


def cmd_research(cfg, args) -> int:
    from bot.research import ResearchError

    handlers = {"gates": cmd_research_gates, "fdr": cmd_research_fdr, "holdout": cmd_research_holdout}
    try:
        return handlers[args.research_cmd](cfg, args)
    except ResearchError as exc:
        print(f"research error: {exc}", file=sys.stderr)
        return 2


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-c", "--config", default="config.yaml")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backtest")
    b.add_argument("--days", type=int, default=90)
    b.add_argument("--csv")
    b.add_argument("--out", default="reports")
    sub.add_parser("paper")
    lv = sub.add_parser("live")
    lv.add_argument("--real-money", action="store_true")
    st = sub.add_parser("status")
    st.add_argument("--mode", choices=["paper", "live"], default="paper")
    bk = sub.add_parser("backup")
    bk.add_argument("--dir", default="backups")
    for name in ("health", "resume"):
        sp = sub.add_parser(name)
        sp.add_argument("--mode", choices=["paper", "live"], default="paper")
    rs = sub.add_parser("research", help="4-gate strategy validation (docs/RESEARCH.md)")
    rsub = rs.add_subparsers(dest="research_cmd", required=True)
    g = rsub.add_parser("gates", help="run the validation gates on a backtest CSV")
    g.add_argument("--csv", required=True, help="OHLCV CSV, e.g. from make public-data")
    g.add_argument("--grid", action="append", default=[], metavar="NAME=V1,V2,...", help="parameter values to sweep")
    g.add_argument("--param", action="append", default=[], metavar="NAME=VALUE", help="fixed parameter override")
    g.add_argument("--strategy", help="default: strategy.name from the config")
    g.add_argument("--symbol", help="label only (default: symbol from the config)")
    g.add_argument("--gates", default="1,2,3,4")
    g.add_argument("--perms", type=int, default=1000, help="permutations for the in-sample test (gate 2)")
    g.add_argument("--wf-perms", type=int, default=200, help="permutations for the walk-forward test (gate 4)")
    g.add_argument("--train-days", type=float, default=365)
    g.add_argument("--test-days", type=float, default=30)
    g.add_argument("--holdout-from", metavar="YYYY-MM-DD", help="bars from this date on are never used")
    g.add_argument("--objective", choices=["profit_factor", "log_return", "sharpe"], default="profit_factor")
    g.add_argument("--selection", choices=["plateau", "best"], default="plateau")
    g.add_argument("--min-trades", type=int, default=30)
    g.add_argument("--min-oos-trades", type=int, default=10)
    g.add_argument("--alpha-is", type=float, default=0.01)
    g.add_argument("--alpha-wf", type=float, help="default: 0.05 if out-of-sample <= 1 year, else 0.01")
    g.add_argument("--seed", type=int, default=42)
    g.add_argument("--workers", type=int, default=1, help="processes; 0 = CPU count - 1")
    g.add_argument("--no-stop", action="store_true", help="run every gate even after a failure")
    g.add_argument("--out", default="reports/research")
    g.add_argument("--ledger", default="data/research.db")
    g.add_argument("--notify", action="store_true", help="send a summary to Telegram (TELEGRAM_* in .env)")
    fd = rsub.add_parser("fdr", help="Benjamini-Hochberg over every permutation test in the ledger")
    fd.add_argument("--q", type=float, default=0.10, help="target false discovery rate")
    fd.add_argument("--ledger", default="data/research.db")
    ho = rsub.add_parser("holdout", help="evaluate one setting once on the locked holdout")
    ho.add_argument("--csv", required=True)
    ho.add_argument("--holdout-from", required=True, metavar="YYYY-MM-DD")
    ho.add_argument("--param", action="append", default=[], metavar="NAME=VALUE")
    ho.add_argument("--strategy")
    ho.add_argument("--symbol")
    ho.add_argument("--objective", choices=["profit_factor", "log_return", "sharpe"], default="profit_factor")
    ho.add_argument("--min-trades", type=int, default=10)
    ho.add_argument("--force", action="store_true", help="record a deliberate re-use of the holdout")
    ho.add_argument("--ledger", default="data/research.db")
    d = sub.add_parser("dashboard")
    d.add_argument("--host", default="0.0.0.0")  # noqa: S104 - intentional: Docker binds 0.0.0.0; DASHBOARD_TOKEN required for non-loopback
    d.add_argument("--port", type=int, default=8080)
    args = p.parse_args(argv)

    load_dotenv()
    log_format = os.getenv("LOG_FORMAT", "text").lower()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    if log_format == "json":
        for handler in logging.getLogger().handlers:
            handler.setFormatter(JsonFormatter())
    try:
        cfg = load_config(args.config)
    except (OSError, ValueError, TypeError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    if args.cmd == "health":
        return cmd_health(cfg, args)
    if args.cmd == "resume":
        return cmd_resume(cfg, args)
    if args.cmd == "backup":
        return cmd_backup(cfg, args)
    if args.cmd == "backtest":
        return cmd_backtest(cfg, args)
    if args.cmd == "status":
        return cmd_status(cfg, args)
    if args.cmd == "dashboard":
        return cmd_dashboard(cfg, args)
    if args.cmd == "research":
        return cmd_research(cfg, args)
    return cmd_run(cfg, args, args.cmd)


if __name__ == "__main__":
    sys.exit(main())

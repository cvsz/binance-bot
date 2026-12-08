"""Position sizing, stop/take-profit levels and account-level kill switches.

Enhanced with zksato-inspired trailing stop types (percentage / ATR / fixed)
and activation price, plus a TrailingStopConfig/TrailingStopState model.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum

DAILY_PREFIX = "daily"

# Fee-aware risk sizing uses Decimal for monetary precision. All risk-limit
# checks operate on quote-currency amounts.
_QUANT = Decimal("0.01")


class TrailingStopType(StrEnum):
    """Trailing stop calculation methods."""

    PERCENTAGE = "percentage"
    ATR = "atr"
    FIXED = "fixed"


@dataclass(frozen=True, slots=True)
class TrailingStopConfig:
    """Configuration for a trailing stop."""

    stop_type: TrailingStopType = TrailingStopType.PERCENTAGE
    percentage: float = 2.0  # % below peak for long positions
    atr_multiplier: float = 2.0  # multiplier applied to ATR value
    atr_period: int = 14  # ATR lookback period
    fixed_amount: float | None = None  # fixed quote amount below peak
    activation_price: float | None = None  # price at which trailing activates


@dataclass(frozen=True, slots=True)
class TrailingStopState:
    """Current state of a trailing stop for a position."""

    symbol: str
    config: TrailingStopConfig
    highest_price: float = 0.0  # highest price seen since entry (long)
    lowest_price: float = 0.0  # lowest price seen since entry (short)
    stop_price: float = 0.0  # current stop price
    activated: bool = False  # whether trailing is active


@dataclass
class RiskConfig:
    risk_per_trade_pct: float = 1.0  # % of equity lost if the stop is hit
    stop_loss_pct: float = 2.0  # stop distance from entry
    take_profit_pct: float | None = 4.0
    trailing_stop_pct: float | None = None
    trailing_stop_type: str = "percentage"  # percentage | atr | fixed
    trailing_stop_atr_multiplier: float = 2.0
    trailing_stop_atr_period: int = 14
    trailing_stop_fixed_amount: float | None = None
    trailing_stop_activation_price: float | None = None
    max_position_pct: float = 25.0  # cap on % of equity in one position
    max_daily_loss_pct: float = 3.0  # stop opening trades after this daily drawdown
    max_trades_per_day: int = 10
    cooldown_bars: int = 2  # bars to wait after an exit
    # stop opening trades (until `run.py resume`) once equity falls this far below its peak
    max_drawdown_halt_pct: float | None = None
    # Account-level exposure caps (enforced independently of strategy).
    max_total_exposure_pct: float = 100.0  # max % of equity in all open positions
    max_order_notional_pct: float | None = None  # max single order notional as % of equity
    max_concurrent_positions: int = 1  # max open positions at once
    stale_price_max_age_s: float | None = None  # reject entries when last price is this stale (s)

    def __post_init__(self):
        if self.stop_loss_pct <= 0 or self.stop_loss_pct >= 100:
            raise ValueError("stop_loss_pct must be in (0, 100) (a stop is mandatory)")
        if not 0 < self.risk_per_trade_pct <= 5:
            raise ValueError("risk_per_trade_pct must be in (0, 5]")
        if not 0 < self.max_position_pct <= 100:
            raise ValueError("max_position_pct must be in (0, 100]")
        if not 0 < self.max_total_exposure_pct <= 100:
            raise ValueError("max_total_exposure_pct must be in (0, 100]")
        if self.max_order_notional_pct is not None and not 0 < self.max_order_notional_pct <= 100:
            raise ValueError("max_order_notional_pct must be in (0, 100] or null")
        if int(self.max_concurrent_positions) < 1:
            raise ValueError("max_concurrent_positions must be >= 1")
        if self.take_profit_pct is not None and self.take_profit_pct <= 0:
            raise ValueError("take_profit_pct must be > 0 or null")
        if self.trailing_stop_pct is not None and not 0 < self.trailing_stop_pct < 100:
            raise ValueError("trailing_stop_pct must be in (0, 100) or null")
        if self.trailing_stop_type not in ("percentage", "atr", "fixed"):
            raise ValueError("trailing_stop_type must be 'percentage', 'atr', or 'fixed'")
        if not 0 < self.trailing_stop_atr_multiplier <= 10:
            raise ValueError("trailing_stop_atr_multiplier must be in (0, 10]")
        if int(self.trailing_stop_atr_period) < 1:
            raise ValueError("trailing_stop_atr_period must be >= 1")
        if self.trailing_stop_fixed_amount is not None and self.trailing_stop_fixed_amount <= 0:
            raise ValueError("trailing_stop_fixed_amount must be > 0 or null")
        if self.trailing_stop_activation_price is not None and self.trailing_stop_activation_price <= 0:
            raise ValueError("trailing_stop_activation_price must be > 0 or null")
        if not 0 < self.max_daily_loss_pct <= 100:
            raise ValueError("max_daily_loss_pct must be in (0, 100]")
        if self.max_drawdown_halt_pct is not None and not 0 < self.max_drawdown_halt_pct <= 100:
            raise ValueError("max_drawdown_halt_pct must be in (0, 100] or null")
        if int(self.max_trades_per_day) < 1:
            raise ValueError("max_trades_per_day must be >= 1")
        if int(self.cooldown_bars) < 0:
            raise ValueError("cooldown_bars must be >= 0")
        if self.stale_price_max_age_s is not None and self.stale_price_max_age_s <= 0:
            raise ValueError("stale_price_max_age_s must be > 0 or null")

    @classmethod
    def from_dict(cls, raw: dict | None) -> RiskConfig:
        raw = raw or {}
        known = {f.name for f in fields(cls)}
        unknown = set(raw) - known
        if unknown:
            raise ValueError(f"unknown risk settings: {sorted(unknown)} (valid: {sorted(known)})")
        return cls(**raw)


@dataclass
class Position:
    qty: float
    entry_price: float
    cost_quote: float  # quote spent including fees
    stop: float
    take: float | None
    peak: float
    opened_at: str
    pending_order_id: str | None = None  # client id of a sell whose result is unconfirmed
    protective_order_id: str | None = None  # client id of the bot's sell stop resting on the exchange
    protective_stop_price: float | None = None  # its trigger price

    @classmethod
    def from_state(cls, raw: dict) -> tuple[Position, dict[str, object]]:
        """Rebuild a stored position, tolerating fields written by other versions.

        Returns the position plus every unknown field that carries a value. Unknown
        fields set to ``None`` are dropped silently; a non-empty second item means the
        stored state references something this version cannot manage (for example an
        exchange-side order id), so the caller must fail closed.
        """
        known = {f.name for f in fields(cls)}
        position = cls(**{k: v for k, v in raw.items() if k in known})
        unmanaged = {k: v for k, v in raw.items() if k not in known and v is not None}
        return position, unmanaged


@dataclass
class RiskState:
    day: str | None = None
    day_start_equity: float = 0.0
    trades_today: int = 0
    last_exit_bar: int | None = None
    halted_reason: str | None = None
    peak_equity: float = 0.0
    open_positions: int = 0  # number of positions currently tracked by the engine
    total_exposure_quote: float = 0.0  # quote value of all open positions

    @classmethod
    def from_dict(cls, raw: dict | None) -> RiskState:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in (raw or {}).items() if k in known})


@dataclass
class RiskDecision:
    """A single risk decision recorded for the audit log.

    Attributes:
        ts: ISO 8601 timestamp of the decision.
        decision: ``"entry"`` / ``"exit"`` / ``"halt"`` / ``"resume"``.
        allowed: whether the action was permitted.
        reason: human-readable reason (allow reason or halt/deny reason).
        symbol: traded symbol.
        price: reference price used for the check.
        notional_quote: order notional in quote currency (entry) or None.
        risk_amount_quote: quote amount at risk (entry) or None.
        exposure_quote_pct: resulting total exposure as % of equity.
    """

    ts: str
    decision: str
    allowed: bool
    reason: str
    symbol: str = ""
    price: float | None = None
    notional_quote: float | None = None
    risk_amount_quote: float | None = None
    exposure_quote_pct: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)


class RiskManager:
    def __init__(self, cfg: RiskConfig, state: RiskState | None = None):
        self.cfg = cfg
        self.state = state or RiskState()
        # Risk decision audit log: every entry/exit/halt/resume decision, in order.
        self.decision_log: list[RiskDecision] = []

    # ---- sizing / levels -------------------------------------------------
    def position_size_quote(self, equity: float, free_quote: float) -> float:
        """Fee-agnostic position size in quote currency (backward compatible).

        ``min(by_risk, max_position_pct of equity, free_quote)``.
        """
        by_risk = equity * (self.cfg.risk_per_trade_pct / 100) / (self.cfg.stop_loss_pct / 100)
        cap = equity * self.cfg.max_position_pct / 100
        return max(0.0, min(by_risk, cap, free_quote))

    def position_size_quote_decimal(
        self,
        equity: float,
        free_quote: float,
        price: float,
        fee_pct: float = 0.0,
        slippage_pct: float = 0.0,
        min_notional: float = 0.0,
    ) -> Decimal:
        """Fee-aware position size in quote currency using Decimal arithmetic.

        The size is the largest notional such that, if the stop is hit, the loss
        (stop distance + entry fee + exit fee + slippage on both legs) does not
        exceed ``risk_per_trade_pct`` of equity, subject to:

        - ``max_position_pct`` of equity (single-position cap)
        - ``max_total_exposure_pct`` of equity (all-position cap)
        - ``max_order_notional_pct`` of equity (single-order cap)
        - free quote balance
        - exchange minimum notional

        Formula (all Decimal, quote currency):
            risk_budget = equity * risk_per_trade_pct / 100
            cost_pct    = stop_loss_pct + 2*fee_pct + 2*slippage_pct   (% of notional lost on a stopped-out trade)
            max_notional = risk_budget / (cost_pct / 100)
            notional = min(max_notional,
                           equity * max_position_pct/100,
                           equity * (max_total_exposure_pct - current_exposure_pct)/100,
                           equity * max_order_notional_pct/100,
                           free_quote)
            notional = max(notional, min_notional) if affordable else 0

        Returns the notional in quote currency, quantized to 2 dp.
        """
        equity_d = Decimal(str(equity))
        free_d = Decimal(str(free_quote))
        risk_pct = Decimal(str(self.cfg.risk_per_trade_pct))
        stop_pct = Decimal(str(self.cfg.stop_loss_pct))
        fee_d = Decimal(str(fee_pct))
        slip_d = Decimal(str(slippage_pct))
        min_notional_d = Decimal(str(min_notional))

        # Cost (as % of notional) of a trade stopped out at the stop: stop
        # distance plus entry and exit fees plus slippage on both legs.
        cost_pct = stop_pct + 2 * fee_d + 2 * slip_d
        if cost_pct <= 0:
            cost_pct = Decimal("0.0001")  # avoid divide-by-zero; never unlimited

        risk_budget = equity_d * risk_pct / Decimal(100)
        max_notional_by_risk = risk_budget / (cost_pct / Decimal(100))

        caps = [max_notional_by_risk, equity_d * Decimal(str(self.cfg.max_position_pct)) / Decimal(100), free_d]

        # Total-exposure cap: remaining headroom as % of equity.
        current_exposure_pct = (
            Decimal(str(self.state.total_exposure_quote / equity * 100)) if equity > 0 else Decimal(0)
        )
        headroom_pct = Decimal(str(self.cfg.max_total_exposure_pct)) - current_exposure_pct
        if headroom_pct > 0:
            caps.append(equity_d * headroom_pct / Decimal(100))

        # Single-order notional cap.
        if self.cfg.max_order_notional_pct is not None:
            caps.append(equity_d * Decimal(str(self.cfg.max_order_notional_pct)) / Decimal(100))

        notional = min(caps)

        # Enforce minimum notional: if we cannot afford min_notional, do not trade.
        if min_notional_d > 0 and notional < min_notional_d:
            return Decimal("0")

        if notional <= 0:
            return Decimal("0")

        return notional.quantize(_QUANT, rounding=ROUND_HALF_UP)

    def exposure_headroom_pct(self, equity: float) -> float:
        """Remaining total-exposure headroom as % of equity (0..cfg cap)."""
        if equity <= 0:
            return 0.0
        used = self.state.total_exposure_quote / equity * 100
        return max(0.0, self.cfg.max_total_exposure_pct - used)

    def levels(self, entry: float) -> tuple[float, float | None]:
        stop = entry * (1 - self.cfg.stop_loss_pct / 100)
        take = entry * (1 + self.cfg.take_profit_pct / 100) if self.cfg.take_profit_pct else None
        return stop, take

    def update_trailing(self, pos: Position, high: float, atr_value: float | None = None) -> None:
        """Update trailing stop for ``pos`` using the configured stop type.

        ``atr_value`` is required when ``trailing_stop_type == "atr"``.
        Activation price (if set) gates when trailing begins.
        """
        cfg = self.cfg
        pos.peak = max(pos.peak, high)

        # Determine if trailing is activated
        activated = True
        if cfg.trailing_stop_activation_price is not None and high < cfg.trailing_stop_activation_price:
            activated = False

        if not activated:
            return

        stop_type = cfg.trailing_stop_type
        if stop_type == "percentage" and cfg.trailing_stop_pct:
            new_stop = pos.peak * (1 - cfg.trailing_stop_pct / 100)
            pos.stop = max(pos.stop, new_stop)
        elif stop_type == "atr" and atr_value is not None:
            new_stop = pos.peak - (cfg.trailing_stop_atr_multiplier * atr_value)
            pos.stop = max(pos.stop, new_stop)
        elif stop_type == "fixed" and cfg.trailing_stop_fixed_amount is not None:
            new_stop = pos.peak - cfg.trailing_stop_fixed_amount
            pos.stop = max(pos.stop, new_stop)

    # ---- account guards --------------------------------------------------
    def roll_day(self, day: str, equity: float) -> None:
        if self.state.day != day:
            self.state.day = day
            self.state.day_start_equity = equity
            self.state.trades_today = 0
            if self.state.halted_reason and self.state.halted_reason.startswith(DAILY_PREFIX):
                self.state.halted_reason = None

    def observe_equity(self, equity: float) -> None:
        """Track peak equity and trip the max-drawdown kill switch."""
        s = self.state
        s.peak_equity = max(s.peak_equity, equity)
        lim = self.cfg.max_drawdown_halt_pct
        if lim and s.peak_equity > 0 and not s.halted_reason:
            dd = (s.peak_equity - equity) / s.peak_equity * 100
            if dd >= lim:
                s.halted_reason = f"max drawdown {dd:.2f}% >= {lim}% from peak {s.peak_equity:.2f}"

    def halt(self, reason: str) -> None:
        """Manual/fatal halt: only cleared by resume()."""
        self.state.halted_reason = reason

    def resume(self, equity: float | None = None) -> str | None:
        """Clear any halt. Re-bases the drawdown peak so the halt doesn't immediately re-trip."""
        prev = self.state.halted_reason
        self.state.halted_reason = None
        if equity is not None:
            self.state.peak_equity = equity
        return prev

    def can_enter(
        self,
        equity: float,
        bar_index: int,
        notional_quote: float | None = None,
        price_age_s: float | None = None,
    ) -> tuple[bool, str]:
        """Whether a new entry is allowed, plus the reason.

        Checks (in order): halt, daily loss, max trades/day, cooldown,
        concurrent positions, total exposure, order notional cap, stale price.
        Records every decision to :attr:`decision_log`.
        """
        s = self.state
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S%z")

        def _deny(reason: str) -> tuple[bool, str]:
            self.decision_log.append(
                RiskDecision(
                    ts=now,
                    decision="entry",
                    allowed=False,
                    reason=reason,
                    notional_quote=notional_quote,
                    exposure_quote_pct=None,
                )
            )
            return False, reason

        if s.halted_reason:
            return _deny(s.halted_reason)
        if s.day_start_equity > 0:
            dd = (s.day_start_equity - equity) / s.day_start_equity * 100
            if dd >= self.cfg.max_daily_loss_pct:
                s.halted_reason = f"{DAILY_PREFIX} loss {dd:.2f}% >= {self.cfg.max_daily_loss_pct}%"
                return _deny(s.halted_reason)
        if s.trades_today >= self.cfg.max_trades_per_day:
            return _deny("max trades per day reached")
        if s.last_exit_bar is not None and bar_index - s.last_exit_bar < self.cfg.cooldown_bars:
            return _deny("cooldown")
        if s.open_positions >= self.cfg.max_concurrent_positions:
            return _deny(f"max concurrent positions {self.cfg.max_concurrent_positions} reached")
        if self.cfg.max_total_exposure_pct < 100 and self.exposure_headroom_pct(equity) <= 0:
            return _deny(f"max total exposure {self.cfg.max_total_exposure_pct}% reached")
        if notional_quote is not None and equity > 0:
            notional_pct = notional_quote / equity * 100
            if self.cfg.max_order_notional_pct is not None and notional_pct > self.cfg.max_order_notional_pct:
                return _deny(f"order notional {notional_pct:.2f}% > max {self.cfg.max_order_notional_pct}%")
        if (
            price_age_s is not None
            and self.cfg.stale_price_max_age_s is not None
            and price_age_s > self.cfg.stale_price_max_age_s
        ):
            return _deny(f"stale market data ({price_age_s:.0f}s > {self.cfg.stale_price_max_age_s:.0f}s)")

        self.decision_log.append(
            RiskDecision(
                ts=now,
                decision="entry",
                allowed=True,
                reason="ok",
                notional_quote=notional_quote,
                exposure_quote_pct=None,
            )
        )
        return True, "ok"

    def record_decision(
        self,
        *,
        decision: str,
        allowed: bool,
        reason: str,
        symbol: str = "",
        price: float | None = None,
        notional_quote: float | None = None,
        risk_amount_quote: float | None = None,
        exposure_quote_pct: float | None = None,
    ) -> None:
        """Append an arbitrary risk decision to the audit log."""
        self.decision_log.append(
            RiskDecision(
                ts=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S%z"),
                decision=decision,
                allowed=allowed,
                reason=reason,
                symbol=symbol,
                price=price,
                notional_quote=notional_quote,
                risk_amount_quote=risk_amount_quote,
                exposure_quote_pct=exposure_quote_pct,
            )
        )

    def record_entry(self, notional_quote: float = 0.0) -> None:
        self.state.trades_today += 1
        self.state.open_positions += 1
        self.state.total_exposure_quote += notional_quote

    def record_exit(self, bar_index: int, notional_quote: float = 0.0) -> None:
        self.state.last_exit_bar = bar_index
        if self.state.open_positions > 0:
            self.state.open_positions -= 1
        self.state.total_exposure_quote = max(0.0, self.state.total_exposure_quote - notional_quote)

    def state_dict(self) -> dict:
        return asdict(self.state)


__all__ = [
    "TrailingStopType",
    "TrailingStopConfig",
    "TrailingStopState",
    "RiskConfig",
    "Position",
    "RiskState",
    "RiskManager",
    "RiskDecision",
    "DAILY_PREFIX",
]

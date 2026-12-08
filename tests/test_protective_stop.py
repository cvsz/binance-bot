"""Exchange-side protective stop: a sell stop resting on Binance below the bot's own stop.

The bot keeps managing its own stop; the resting order only matters while the bot is
down. These tests pin the invariants that make the two safe together: the bot cancels
the resting stop before it sells, books a stop that already filled instead of selling
twice, never mistakes coins locked by its own stop for a missing position, and keeps
working when the exchange refuses the stop.
"""

from __future__ import annotations

import sqlite3
import time

import ccxt
import pytest

from bot.broker import LiveBroker
from bot.config import AppConfig
from bot.engine import PROTECTIVE_REPLACE_STEP, Engine
from bot.risk import RiskConfig, RiskManager
from bot.runner import Runner
from bot.store import Store
from tests.test_bot import synthetic
from tests.test_hardening import RecordingNotifier
from tests.test_runner import FakeExchange, fast_broker

STOP_TYPES = ("LIMIT", "LIMIT_MAKER", "MARKET", "STOP_LOSS", "STOP_LOSS_LIMIT", "TAKE_PROFIT", "TAKE_PROFIT_LIMIT")


class StopExchange(FakeExchange):
    """FakeExchange with Binance-like resting stop orders: coins stay locked while one is open."""

    def __init__(self, order_types=STOP_TYPES):
        super().__init__(synthetic(600))
        self.markets["BTC/USDT"]["info"] = {"orderTypes": list(order_types)}
        self.price = 100.0
        self.locked = 0.0
        self.requests: list[tuple] = []
        self.stop_reject: Exception | None = None
        self.cancel_error: Exception | None = None
        self.cancel_ignored = False  # the exchange acknowledges a cancel but the order stays open
        self.trades: dict[str, list[dict]] = {}

    def fetch_ticker(self, symbol):
        return {"last": self.price}

    def fetch_balance(self):
        balance = super().fetch_balance()
        balance["used"] = {"BTC": self.locked, "USDT": 0.0}
        return balance

    def price_to_precision(self, symbol, price):
        return f"{price:.2f}"

    def create_order(self, symbol, type, side, amount, price=None, params=None):
        params = dict(params or {})
        self.requests.append(("create_order", type, side, amount, price, params))
        if self.stop_reject is not None:
            raise self.stop_reject
        if amount > self.base + 1e-12:
            raise ccxt.InsufficientFunds("Account has insufficient balance for requested action.")
        if params["stopPrice"] >= self.price:
            raise ccxt.OrderImmediatelyFillable("Order would trigger immediately.")
        cid = params["newClientOrderId"]
        self.base -= amount
        self.locked += amount
        self.orders[cid] = {
            "id": f"p{len(self.orders)}",
            "clientOrderId": cid,
            "type": type,
            "side": side,
            "amount": amount,
            "price": price,
            "stopPrice": params["stopPrice"],
            "status": "open",
            "filled": 0.0,
            "remaining": amount,
            "cost": 0.0,
            "average": None,
        }
        return dict(self.orders[cid])

    def create_market_sell_order(self, s, amt, params=None):
        self.requests.append(("market_sell", amt))
        if amt > self.base + 1e-12:  # locked coins cannot be sold, as on Binance
            raise ccxt.InsufficientFunds("Account has insufficient balance for requested action.")
        return super().create_market_sell_order(s, amt, params)

    def fetch_order(self, id, symbol=None, params=None):
        params = params or {}
        cid = params.get("origClientOrderId") or params.get("clientOrderId")
        self.requests.append(("fetch_order", cid))
        return dict(super().fetch_order(id, symbol, {"clientOrderId": cid}))

    def cancel_order(self, id, symbol=None, params=None):
        cid = (params or {}).get("origClientOrderId")
        self.requests.append(("cancel_order", cid))
        if self.cancel_error is not None:
            raise self.cancel_error
        order = self.orders.get(cid)
        if order is None or order["status"] != "open":
            raise ccxt.OrderNotFound("Unknown order sent.")
        if self.cancel_ignored:
            return dict(order)
        order["status"] = "canceled"
        self.base += order["remaining"]
        self.locked -= order["remaining"]
        return dict(order)

    def fetch_my_trades(self, symbol, since=None, limit=None, params=None):
        order_id = (params or {}).get("orderId")
        self.requests.append(("fetch_my_trades", order_id))
        return self.trades.get(order_id, [])

    # ---- test controls ----
    def trigger_stops(self, price: float, fill_ratio: float = 1.0, then: str = "closed") -> None:
        """The exchange triggers every open stop at or above ``price`` and sells at ``price``."""
        self.price = price
        for order in self.orders.values():
            if order.get("stopPrice") and order["status"] == "open" and price <= order["stopPrice"]:
                qty = order["amount"] * fill_ratio
                if then == "open":
                    self.locked -= qty  # the unfilled remainder stays locked
                else:
                    self.locked -= order["amount"]
                    self.base += order["amount"] - qty  # an expired remainder is released
                self.quote += qty * price * 0.999
                order.update(
                    status=then if fill_ratio < 1 else "closed",
                    filled=qty,
                    remaining=order["amount"] - qty,
                    cost=qty * price,
                    average=price,
                )
                self.trades[order["id"]] = [
                    {"order": order["id"], "fee": {"currency": "USDT", "cost": qty * price * 0.001}}
                ]

    def stop_orders(self, status: str | None = None) -> list[dict]:
        return [o for o in self.orders.values() if o.get("stopPrice") and (status is None or o["status"] == status)]

    def market_sells(self) -> list[dict]:
        return [o for o in self.orders.values() if str(o["id"]).startswith("s")]


def protected_engine(ex, store=None, buffer=0.5, **risk) -> Engine:
    risk.setdefault("cooldown_bars", 0)
    return Engine(
        "BTC/USDT",
        fast_broker(ex),
        RiskManager(RiskConfig(**risk)),
        store if store is not None else Store(),
        RecordingNotifier(),
        mode="live-test",
        protective_stop_buffer_pct=buffer,
    )


def live_runner(ex, store, **cfg) -> Runner:
    return Runner(
        AppConfig(**cfg), "live", exchange=ex, broker=fast_broker(ex), store=store, notifier=RecordingNotifier()
    )


def enter(e: Engine, ex: StopExchange) -> dict:
    e._enter("2024-01-01 00:00", ex.price)
    assert e.position is not None and e.position.protective_order_id is not None
    return ex.orders[e.position.protective_order_id]


# ---- placement ---------------------------------------------------------------------
def test_entry_rests_a_stop_loss_below_the_bot_stop_and_persists_its_id():
    ex, store = StopExchange(), Store()
    e = protected_engine(ex, store)
    stop = enter(e, ex)
    pos = e.position
    _, type_, side, amount, limit, params = ex.requests[-1]
    assert (type_, side, limit) == ("STOP_LOSS", "sell", None)
    assert amount == pytest.approx(int(pos.qty * 1e5) / 1e5)
    assert params["stopPrice"] == pytest.approx(round(pos.stop * 0.995, 2))
    assert params["newClientOrderId"] == pos.protective_order_id == stop["clientOrderId"]
    assert pos.protective_order_id.startswith("bbp")
    assert pos.protective_stop_price == pytest.approx(params["stopPrice"])
    assert store.get("position")["protective_order_id"] == pos.protective_order_id
    # the locked coins are still the bot's: equity and wallet checks count them
    assert ex.locked == pytest.approx(amount)
    assert e.broker.balances(use_cache=False)[0] == pytest.approx(pos.qty)


def test_stop_limit_only_symbols_are_rejected_as_unprotected():
    ex = StopExchange(order_types=("LIMIT", "MARKET", "STOP_LOSS_LIMIT"))
    e = protected_engine(ex)
    e._enter("t", ex.price)
    assert e.position is not None and e.position.protective_order_id is None
    assert not [r for r in ex.requests if r[0] == "create_order"]
    assert any("STOP_LOSS market orders" in m for m in e.notifier.msgs)


def test_disabled_by_default_and_ignored_outside_live():
    ex = StopExchange()
    e = protected_engine(ex, buffer=None)
    e._enter("t", ex.price)
    assert e.position is not None and e.position.protective_order_id is None
    assert not [r for r in ex.requests if r[0] == "create_order"]
    store = Store()
    assert live_runner(StopExchange(), store).engine.protective_buffer is None
    paper = Runner(AppConfig(protective_stop=True), "paper", exchange=StopExchange(), store=Store())
    assert paper.engine.protective_buffer is None


def test_rejected_stop_keeps_the_entry_alerts_once_and_retries_later():
    ex = StopExchange()
    ex.stop_reject = ccxt.InvalidOrder("Filter failure: PERCENT_PRICE_BY_SIDE")
    e = protected_engine(ex)
    e._enter("t", ex.price)
    assert e.position is not None and e.position.protective_order_id is None
    assert [t["side"] for t in e.store.trades()] == ["buy"]
    alerts = [m for m in e.notifier.msgs if "protective stop NOT placed" in m]
    assert len(alerts) == 1
    attempts = len([r for r in ex.requests if r[0] == "create_order"])
    e.sync_protective("t")  # inside the retry interval: no new attempt
    assert len([r for r in ex.requests if r[0] == "create_order"]) == attempts
    e._next_protective_attempt = 0.0
    e.sync_protective("t")  # retried, failed again: no second alert
    assert len([r for r in ex.requests if r[0] == "create_order"]) == attempts + 1
    assert len([m for m in e.notifier.msgs if "protective stop NOT placed" in m]) == 1
    ex.stop_reject = None
    e._next_protective_attempt = 0.0
    e.sync_protective("t")
    assert e.position.protective_order_id and ex.stop_orders("open")


def test_dust_position_gets_no_stop_order():
    ex = StopExchange()
    e = protected_engine(ex)
    e._enter("t", ex.price)
    cid = e.position.protective_order_id
    ex.cancel_order(None, "BTC/USDT", {"origClientOrderId": cid})
    ex.base = 0.00004  # sold elsewhere down to dust
    e.position.qty = 0.00004
    e.sync_protective("t")
    assert e.position.protective_order_id is None
    assert any("below the exchange minimum" in m for m in e.notifier.msgs)


# ---- the bot sells -------------------------------------------------------------------
def test_bot_exit_cancels_the_stop_before_selling():
    ex = StopExchange()
    e = protected_engine(ex)
    stop = enter(e, ex)
    ex.price = e.position.stop - 0.01  # below the bot's stop, above the exchange trigger
    e.on_price("t1", ex.price, ex.price)
    assert e.position is None
    assert stop["status"] == "canceled" and ex.locked == pytest.approx(0)
    names = [r[0] for r in ex.requests]
    assert names.index("cancel_order") < names.index("market_sell")
    assert len(ex.market_sells()) == 1
    assert [t["reason"] for t in e.store.trades() if t["side"] == "sell"] == ["stop_loss"]
    assert ex.base < 1e-5  # sold everything the stop had locked


def test_sell_is_postponed_while_the_stop_cannot_be_released():
    ex = StopExchange()
    e = protected_engine(ex)
    stop = enter(e, ex)
    ex.price = e.position.stop - 0.01
    ex.cancel_ignored = True  # acknowledged, yet still open
    e.on_price("t1", ex.price, ex.price)
    assert e.position is not None and e.position.protective_order_id == stop["clientOrderId"]
    assert "market_sell" not in [r[0] for r in ex.requests]
    assert any("SELL postponed" in m for m in e.notifier.msgs)
    ex.cancel_ignored = False
    ex.cancel_error = ccxt.RequestTimeout("cancel timed out")
    with pytest.raises(ccxt.NetworkError):  # the runner backs off and the next tick retries
        e.on_price("t2", ex.price, ex.price)
    assert e.position.protective_order_id == stop["clientOrderId"] and stop["status"] == "open"
    ex.cancel_error = None
    e.on_price("t3", ex.price, ex.price)
    assert e.position is None and len(ex.market_sells()) == 1


def test_bot_exit_books_a_stop_that_already_filled_instead_of_selling_again():
    ex = StopExchange()
    e = protected_engine(ex)
    stop = enter(e, ex)
    ex.trigger_stops(stop["stopPrice"] - 0.5)  # gap through both stops between two polls
    e.on_price("t1", ex.price, ex.price)
    assert e.position is None
    assert ex.market_sells() == []  # no second sell of coins already sold
    (sell,) = [t for t in e.store.trades() if t["side"] == "sell"]
    gross = stop["amount"] * ex.price
    assert sell["reason"] == "exchange_stop"
    assert sell["quote"] == pytest.approx(gross * 0.999)  # net of the fee from the trade list
    assert ("fetch_my_trades", stop["id"]) in ex.requests


def test_trailing_stop_moves_the_exchange_stop_in_steps():
    ex = StopExchange()
    e = protected_engine(ex, trailing_stop_pct=1.0, take_profit_pct=None)
    first = enter(e, ex)
    ex.price = e.position.peak * 1.002
    e.on_price("t1", ex.price, ex.price)
    second = ex.orders[e.position.protective_order_id]
    assert first["status"] == "canceled" and second["status"] == "open"
    assert second["stopPrice"] == pytest.approx(round(e.position.stop * 0.995, 2))
    ex.price *= 1.001  # the stop rises less than the replacement step: leave the order alone
    e.on_price("t2", ex.price, ex.price)
    assert e.position.protective_order_id == second["clientOrderId"]
    assert e.position.stop * 0.995 < second["stopPrice"] * (1 + PROTECTIVE_REPLACE_STEP)
    ex.price *= 1.01
    e.on_price("t3", ex.price, ex.price)
    assert e.position.protective_order_id != second["clientOrderId"]
    assert len(ex.stop_orders("open")) == 1 and ex.locked == pytest.approx(second["amount"])


# ---- the exchange acts while the bot watches -----------------------------------------
def test_stop_cancelled_outside_the_bot_is_placed_again():
    ex = StopExchange()
    e = protected_engine(ex)
    stop = enter(e, ex)
    ex.cancel_order(None, "BTC/USDT", {"origClientOrderId": stop["clientOrderId"]})
    e.sync_protective("t1")
    assert any("protective stop canceled" in m for m in e.notifier.msgs)
    assert e.position.protective_order_id != stop["clientOrderId"]
    assert len(ex.stop_orders("open")) == 1


def test_partial_fill_then_expiry_books_the_sold_part_and_protects_the_rest():
    ex = StopExchange()
    e = protected_engine(ex)
    stop = enter(e, ex)
    qty, cost = e.position.qty, e.position.cost_quote
    ex.trigger_stops(stop["stopPrice"] - 0.5, fill_ratio=0.4, then="expired")
    ex.price = stop["stopPrice"] + 1.0  # bounced: the bot's stop is not breached
    e.sync_protective("t1")
    (sell,) = [t for t in e.store.trades() if t["side"] == "sell"]
    assert sell["reason"] == "exchange_stop" and sell["qty"] == pytest.approx(stop["amount"] * 0.4)
    assert e.position.qty == pytest.approx(qty - sell["qty"])
    assert e.position.cost_quote == pytest.approx(cost * (1 - sell["qty"] / qty))
    (rest,) = ex.stop_orders("open")
    assert rest["amount"] == pytest.approx(int(e.position.qty * 1e5) / 1e5)


def test_runner_books_a_fill_before_reading_equity():
    ex, store = StopExchange(), Store()
    e = protected_engine(ex, store)
    stop = enter(e, ex)
    r = live_runner(ex, store, protective_stop=True)
    r.restore()
    r.step()  # first run: syncs to the current bar without trading
    ex.i += 1  # a new bar closes: this step evaluates a signal and reads equity
    ex.trigger_stops(stop["stopPrice"] - 0.5)
    ex.price = stop["stopPrice"] + 1.0  # recovered before the next poll
    r.step()
    assert r.engine.position is None
    assert [t["reason"] for t in store.trades() if t["side"] == "sell"] == ["exchange_stop"]
    wallet = ex.base * ex.price + ex.quote
    # the sold coins are not counted twice (locked + proceeds) in any equity the bot recorded
    assert r.engine.risk.state.peak_equity == pytest.approx(wallet)
    heartbeat = store.get("heartbeat")
    assert heartbeat["base"] == pytest.approx(ex.base)
    assert heartbeat["equity"] == pytest.approx(wallet)


# ---- restarts ----------------------------------------------------------------------------
def test_restart_keeps_a_position_whose_coins_the_stop_has_locked():
    ex, store = StopExchange(), Store()
    stop = enter(protected_engine(ex, store), ex)
    assert ex.base < 1e-5  # every coin locked by the stop: "free" alone would look empty
    r = live_runner(ex, store, protective_stop=True)
    r.restore()
    assert r.engine.position is not None
    assert r.engine.position.protective_order_id == stop["clientOrderId"]
    assert r.engine.risk.state.halted_reason is None
    assert r.broker.protected_qty == pytest.approx(stop["amount"])


def test_restart_books_a_stop_that_filled_while_the_bot_was_down():
    ex, store = StopExchange(), Store()
    stop = enter(protected_engine(ex, store), ex)
    ex.trigger_stops(stop["stopPrice"] - 1.0)
    r = live_runner(ex, store, protective_stop=True)
    r.restore()
    assert r.engine.position is None
    (sell,) = [t for t in store.trades() if t["side"] == "sell"]
    assert sell["reason"] == "exchange_stop" and sell["pnl_quote"] < 0
    assert ex.market_sells() == []
    assert r.engine.risk.state.halted_reason is None


def test_restart_with_the_feature_switched_off_takes_the_stop_down():
    ex, store = StopExchange(), Store()
    stop = enter(protected_engine(ex, store), ex)
    r = live_runner(ex, store, protective_stop=False)
    r.restore()
    assert stop["status"] == "canceled" and ex.locked == pytest.approx(0)
    assert r.engine.position is not None and r.engine.position.protective_order_id is None
    assert r.engine.risk.state.halted_reason is None


def test_restart_fails_rather_than_guessing_when_the_stop_cannot_be_looked_up():
    ex, store = StopExchange(), Store()
    enter(protected_engine(ex, store), ex)
    ex.fail_lookup = True
    r = live_runner(ex, store, protective_stop=True)
    with pytest.raises(ccxt.NetworkError):
        r.restore()
    assert store.get("position") is not None  # not dropped as "missing from wallet"


def test_crash_between_saving_the_id_and_submitting_is_repaired():
    ex, store = StopExchange(), Store()
    e = protected_engine(ex, store)
    enter(e, ex)
    ex.cancel_order(None, "BTC/USDT", {"origClientOrderId": e.position.protective_order_id})
    ex.orders.pop(e.position.protective_order_id)  # the exchange never saw it
    r = live_runner(ex, store, protective_stop=True)
    r.restore()
    assert r.engine.position is not None and r.engine.position.protective_order_id is None
    assert any("missing on the exchange" in m for m in r.engine.notifier.msgs)
    r.engine.sync_protective("t1")  # the first tick places it again
    assert r.engine.position.protective_order_id and len(ex.stop_orders("open")) == 1


def test_symbol_without_stop_orders_halts_entries_but_keeps_managing():
    ex = StopExchange(order_types=("LIMIT", "MARKET"))
    r = live_runner(ex, Store(), protective_stop=True)
    r.restore()
    assert "does not support STOP_LOSS market orders" in (r.engine.risk.state.halted_reason or "")
    assert r.engine.protective_buffer is None


def test_config_validates_the_new_keys():
    with pytest.raises(ValueError, match="protective_stop_buffer_pct"):
        AppConfig(protective_stop_buffer_pct=10)
    with pytest.raises(ValueError, match="protective_stop_buffer_pct"):
        AppConfig(protective_stop_buffer_pct=-0.1)
    with pytest.raises(ValueError, match="not supported"):
        AppConfig(exchange_name="binanceth", testnet=False, protective_stop=True)


# ---- the real ccxt binance client, offline ------------------------------------------------
EXCHANGE_INFO = {
    "timezone": "UTC",
    "serverTime": 1_700_000_000_000,
    "rateLimits": [],
    "exchangeFilters": [],
    "symbols": [
        {
            "symbol": "BTCUSDT",
            "status": "TRADING",
            "baseAsset": "BTC",
            "baseAssetPrecision": 8,
            "quoteAsset": "USDT",
            "quotePrecision": 8,
            "quoteAssetPrecision": 8,
            "orderTypes": list(STOP_TYPES),
            "isSpotTradingAllowed": True,
            "isMarginTradingAllowed": False,
            "permissions": [],
            "permissionSets": [["SPOT"]],
            "filters": [
                {"filterType": "PRICE_FILTER", "minPrice": "0.01", "maxPrice": "1000000.00", "tickSize": "0.01"},
                {"filterType": "LOT_SIZE", "minQty": "0.00001", "maxQty": "9000.00", "stepSize": "0.00001"},
                {"filterType": "NOTIONAL", "minNotional": "5.00", "applyMinToMarket": True, "maxNotional": "9000000"},
            ],
        }
    ],
}


def test_real_ccxt_binance_sends_the_expected_requests():
    """Pins the request shapes against the pinned ccxt version; no network is touched."""
    ex = ccxt.binance(
        {
            "apiKey": "k" * 64,
            "secret": "s" * 64,
            "options": {
                "defaultType": "spot",
                "fetchMarkets": ["spot"],
                "fetchMargins": False,
                "fetchCurrencies": False,
            },
        }
    )

    def no_network(*args, **kwargs):
        raise AssertionError(f"unexpected HTTP call: {args[:2]}")

    ex.fetch = no_network
    calls: list[tuple[str, dict]] = []
    order = {
        "symbol": "BTCUSDT",
        "orderId": 42,
        "orderListId": -1,
        "clientOrderId": "bbpTEST",
        "price": "0.00000000",
        "origQty": "0.00123000",
        "executedQty": "0.00000000",
        "cummulativeQuoteQty": "0.00000000",
        "status": "NEW",
        "timeInForce": "GTC",
        "type": "STOP_LOSS",
        "side": "SELL",
        "stopPrice": "59700.00",
        "time": 1,
        "updateTime": 1,
        "workingTime": -1,
    }
    filled = {**order, "status": "FILLED", "executedQty": "0.00123000", "cummulativeQuoteQty": "73.43"}

    def endpoint(name, response):
        def call(params=None, *args, **kwargs):
            calls.append((name, dict(params or {})))
            return response

        return call

    ex.publicGetExchangeInfo = endpoint("exchangeInfo", EXCHANGE_INFO)
    ex.sapiGetMarginAllPairs = endpoint("marginPairs", [])
    ex.sapiGetMarginIsolatedAllPairs = endpoint("isolatedPairs", [])
    ex.privateGetAccount = endpoint(
        "account",
        {
            "balances": [
                {"asset": "BTC", "free": "0.00123456", "locked": "0"},
                {"asset": "USDT", "free": "100", "locked": "0"},
            ],
            "updateTime": 1,
        },
    )
    ex.privatePostOrder = endpoint("POST /api/v3/order", order)
    ex.privateDeleteOrder = endpoint("DELETE /api/v3/order", {**order, "status": "CANCELED"})
    ex.privateGetMyTrades = endpoint(
        "GET /api/v3/myTrades",
        [
            {
                "symbol": "BTCUSDT",
                "id": 7,
                "orderId": 42,
                "price": "59700.00",
                "qty": "0.00123000",
                "quoteQty": "73.43",
                "commission": "0.07343",
                "commissionAsset": "USDT",
                "time": 1,
                "isBuyer": False,
                "isMaker": False,
            }
        ],
    )
    broker = LiveBroker(ex, "BTC/USDT", lookup_attempts=1, lookup_delay=0)
    assert broker.supports_protective_stop()

    placed = broker.place_protective_stop(0.00123456, 59700.004, "bbpTEST")
    name, params = calls[-1]
    assert name == "POST /api/v3/order"
    assert {k: params[k] for k in ("symbol", "side", "type", "quantity", "stopPrice", "newClientOrderId")} == {
        "symbol": "BTCUSDT",
        "side": "SELL",
        "type": "STOP_LOSS",
        "quantity": "0.00123",
        "stopPrice": "59700",
        "newClientOrderId": "bbpTEST",
    }
    assert "price" not in params and placed == pytest.approx(59700.0)
    assert broker.protected_qty == pytest.approx(0.00123)

    ex.privateGetOrder = endpoint("GET /api/v3/order", order)
    assert broker.protective_stop_status("bbpTEST")["status"] == "open"
    assert calls[-1] == ("GET /api/v3/order", {"symbol": "BTCUSDT", "origClientOrderId": "bbpTEST"})

    ex.privateGetOrder = endpoint("GET /api/v3/order", {**order, "status": "CANCELED"})
    assert broker.cancel_protective_stop("bbpTEST")["status"] == "canceled"
    assert ("DELETE /api/v3/order", {"symbol": "BTCUSDT", "origClientOrderId": "bbpTEST"}) in calls
    assert broker.protected_qty == 0

    fill = broker.protective_fill(ex.parse_order(filled))
    assert calls[-1] == ("GET /api/v3/myTrades", {"symbol": "BTCUSDT", "orderId": "42"})
    assert fill is not None and fill.qty == pytest.approx(0.00123)
    assert fill.quote == pytest.approx(73.43 - 0.07343)


def test_unknown_order_codes_map_to_order_not_found():
    """cancel/status rely on Binance -2011/-2013 surfacing as ccxt.OrderNotFound."""
    ex = ccxt.binance()
    for code, msg in ((-2011, "Unknown order sent."), (-2013, "Order does not exist.")):
        body = f'{{"code":{code},"msg":"{msg}"}}'
        with pytest.raises(ccxt.OrderNotFound):
            ex.handle_errors(
                400,
                "Bad Request",
                "https://api.binance.com/api/v3/order",
                "DELETE",
                {},
                body,
                {"code": code, "msg": msg},
                {},
                {},
            )


def test_retry_interval_is_bounded():
    from bot.engine import PROTECTIVE_RETRY_SECONDS

    ex = StopExchange()
    ex.stop_reject = ccxt.InvalidOrder("rejected")
    e = protected_engine(ex)
    before = time.monotonic()
    e._enter("t", ex.price)
    assert (
        before + PROTECTIVE_RETRY_SECONDS - 1
        <= e._next_protective_attempt
        <= time.monotonic() + PROTECTIVE_RETRY_SECONDS
    )


def test_crash_right_after_submitting_finds_the_stop_on_restart():
    """The id is saved before the order is sent, so a crash mid-submission loses nothing."""

    class Crash(BaseException):
        pass

    class CrashingExchange(StopExchange):
        def create_order(self, *args, **kwargs):
            super().create_order(*args, **kwargs)  # the exchange accepted it ...
            raise Crash  # ... and the process died before the reply was handled

    ex, store = CrashingExchange(), Store()
    e = protected_engine(ex, store)
    with pytest.raises(Crash):
        e._enter("t", ex.price)
    (stop,) = ex.stop_orders("open")
    assert store.get("position")["protective_order_id"] == stop["clientOrderId"]
    r = live_runner(ex, store, protective_stop=True)
    r.restore()
    assert r.engine.position is not None and r.engine.risk.state.halted_reason is None
    assert r.engine.position.protective_order_id == stop["clientOrderId"]


def test_fatal_stop_alert_says_what_still_protects_the_position(monkeypatch):
    ex, store = StopExchange(), Store()
    enter(protected_engine(ex, store), ex)
    r = live_runner(ex, store, protective_stop=True)
    r.restore()

    def fatal():
        raise ccxt.AuthenticationError("Invalid API-key, IP, or permissions for action.")

    monkeypatch.setattr(r, "step", fatal)
    r.tick(30)
    assert r.exit_code == 3
    assert "only the stop resting on the exchange protects it" in r.engine.notifier.msgs[-1]
    r.engine.position.protective_order_id = None
    r.tick(30)
    assert "NOT protected" in r.engine.notifier.msgs[-1]


def test_crash_during_protective_fill_booking_keeps_durable_order_for_restart(monkeypatch):
    ex, store = StopExchange(), Store()
    e = protected_engine(ex, store)
    stop = enter(e, ex)
    ex.trigger_stops(stop["stopPrice"] - 1.0)

    commit = store.commit_state_and_trade
    attempts = 0

    def fail_once(items, trade):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise sqlite3.OperationalError("simulated transaction failure")
        return commit(items, trade)

    monkeypatch.setattr(store, "commit_state_and_trade", fail_once)
    with pytest.raises(sqlite3.OperationalError, match="simulated transaction failure"):
        e.sync_protective("t1")

    # The state update and sell event must be one transaction: after the failed
    # write, the durable position still carries the exchange client id for recovery.
    persisted = store.get("position")
    assert persisted["protective_order_id"] == stop["clientOrderId"]
    assert not [t for t in store.trades() if t["side"] == "sell"]

    # Simulate a process restart. The closed order is reconciled and booked once.
    r = live_runner(ex, store, protective_stop=True)
    r.restore()
    assert r.engine.position is None
    assert [t["reason"] for t in store.trades() if t["side"] == "sell"] == ["exchange_stop"]
    assert ex.market_sells() == []


def test_restart_reconciles_partial_fill_while_protective_stop_is_still_open():
    ex, store = StopExchange(), Store()
    stop = enter(protected_engine(ex, store), ex)
    original_qty = store.get("position")["qty"]
    ex.trigger_stops(stop["stopPrice"] - 0.5, fill_ratio=0.4, then="open")
    ex.price = stop["stopPrice"] + 1.0  # price rebounds before the remaining position is re-protected

    # The process restarts while the exchange order is still open with a partial fill.
    r = live_runner(ex, store, protective_stop=True)
    r.restore()

    assert stop["status"] == "canceled"
    assert r.engine.position is not None
    (sell,) = [t for t in store.trades() if t["side"] == "sell"]
    assert sell["reason"] == "exchange_stop"
    assert sell["qty"] == pytest.approx(stop["amount"] * 0.4)
    assert r.engine.position.qty == pytest.approx(original_qty - sell["qty"])
    assert r.engine.risk.state.halted_reason is None
    assert ex.market_sells() == []

    # Startup reconciliation leaves placement until the first tick, after the wallet check.
    r.engine.sync_protective("t1")
    (replacement,) = ex.stop_orders("open")
    assert replacement["amount"] == pytest.approx(int(r.engine.position.qty * 1e5) / 1e5)

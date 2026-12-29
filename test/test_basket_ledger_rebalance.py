"""Basket ledger and the rebalance / repair preview built on it."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker

import database.basket_db as basket_db
from portfolio.basket_plan import PlanError, plan_rebalance
from portfolio.ledger import LedgerError, fold_ledger
from services import basket_ledger_service as ledger_svc
from services import basket_rebalance_service as preview_svc


def trade(symbol, side, quantity, price, day="2026-01-05", charges=0.0, seq=0, exchange="NSE"):
    return {
        "symbol": symbol,
        "exchange": exchange,
        "side": side,
        "quantity": quantity,
        "price": price,
        "charges": charges,
        "trade_date": day,
        "seq": seq,
    }


# ---- ledger fold ----


def test_average_cost_includes_buy_charges_and_sells_realise_against_it():
    folded = fold_ledger(
        [
            trade("INFY", "BUY", 10, 100, charges=10, seq=1),
            trade("INFY", "BUY", 10, 120, seq=2),
            trade("INFY", "SELL", 5, 130, day="2026-01-06", charges=5, seq=3),
        ]
    )
    (pos,) = folded["positions"]
    # cost 1000 + 10 + 1200 = 2210 over 20 = 110.5; sell 5 -> 650 - 5 - 552.5
    assert pos["quantity"] == 15
    assert pos["average_price"] == 110.5
    assert pos["invested"] == 1657.5
    assert pos["realised_pnl"] == 92.5
    assert folded["realised_pnl"] == 92.5


def test_selling_more_than_held_is_refused_even_when_entered_out_of_order():
    with pytest.raises(LedgerError):
        fold_ledger([trade("INFY", "SELL", 1, 100)])
    # The buy is recorded first but dated after the sell.
    with pytest.raises(LedgerError) as err:
        fold_ledger(
            [
                trade("INFY", "BUY", 10, 100, day="2026-02-01", seq=1),
                trade("INFY", "SELL", 5, 110, day="2026-01-15", seq=2),
            ]
        )
    assert err.value.held == 0 and err.value.selling == 5


def test_a_full_exit_moves_to_closed_and_exchanges_are_one_holding():
    folded = fold_ledger(
        [
            trade("SBIN", "BUY", 10, 800, seq=1, exchange="NSE"),
            trade("SBIN", "SELL", 10, 820, seq=2, exchange="BSE"),
            trade("TCS", "BUY", 2, 3000, seq=3),
        ]
    )
    assert [p["symbol"] for p in folded["positions"]] == ["TCS"]
    assert folded["closed"] == [{"symbol": "SBIN", "realised_pnl": 200.0}]


# ---- planner ----

T3 = [
    {"symbol": "A", "exchange": "NSE", "weight": 50},
    {"symbol": "B", "exchange": "NSE", "weight": 30},
    {"symbol": "C", "exchange": "BSE", "weight": 20},
]
P = {"A": 100.0, "B": 200.0, "C": 50.0, "X": 400.0}


def orders_of(plan):
    return {o["symbol"]: (o["action"], o["quantity"]) for o in plan["orders"]}


def spent_within(plan):
    s = plan["summary"]
    return s["cash"] + s["sell_value"] - s["buy_value"] - s["estimated_charges"] >= -0.01


def test_rebalance_from_cash_alone_buys_the_target_quantities():
    plan = plan_rebalance(T3, {}, P, cash=10000)
    assert orders_of(plan) == {"A": ("BUY", 50), "B": ("BUY", 15), "C": ("BUY", 40)}
    assert plan["summary"]["cash_after"] == 0


def test_rebalance_trims_tops_up_and_sells_what_was_dropped_sells_first():
    holdings = {
        "A": {"exchange": "NSE", "quantity": 80},  # 8000: overweight
        "B": {"exchange": "NSE", "quantity": 5},  # 1000: underweight
        "X": {"exchange": "NSE", "quantity": 5},  # 2000: dropped
    }
    plan = plan_rebalance(T3, holdings, P)
    # value 11000 -> A 5500 (55), B 3300 (16), C 2200 (44)
    assert orders_of(plan) == {
        "A": ("SELL", 25),
        "X": ("SELL", 5),
        "B": ("BUY", 11),
        "C": ("BUY", 44),
    }
    actions = [o["action"] for o in plan["orders"]]
    assert actions == sorted(actions, key=lambda a: a != "SELL")
    assert {o["symbol"]: o["reason"] for o in plan["orders"]} == {
        "A": "overweight",
        "X": "dropped",
        "B": "underweight",
        "C": "new",
    }
    assert spent_within(plan)


def test_repair_sells_dropped_and_buys_shortfalls_but_never_trims():
    holdings = {
        "A": {"exchange": "NSE", "quantity": 80},
        "B": {"exchange": "NSE", "quantity": 5},
        "X": {"exchange": "NSE", "quantity": 5},
    }
    plan = plan_rebalance(T3, holdings, P, mode="repair")
    assert "A" not in orders_of(plan)
    assert orders_of(plan)["X"] == ("SELL", 5)
    # 2000 to spend on B (short 11 = 2200) and C (short 44 = 2200): shared by need
    buys = {s: q for s, (a, q) in orders_of(plan).items() if a == "BUY"}
    assert set(buys) == {"B", "C"}
    assert buys["B"] <= 11 and buys["C"] <= 44
    # Each gets the same fraction of its shortfall (2000 / 4400): 1000 each.
    assert buys == {"B": 5, "C": 20}
    assert spent_within(plan)
    assert plan["summary"]["buy_value"] > 1800  # most of the proceeds go back to work


def test_repair_short_of_cash_gives_each_holding_the_same_share_of_its_shortfall():
    # Worth 6800. B wants 10 (2000), C wants 27 (1350); X sells for 800, which
    # is 0.239 of the 3350 needed: B gets 2.39 -> 2 shares, C 6.45 -> 6.
    holdings = {
        "A": {"exchange": "NSE", "quantity": 60},
        "X": {"exchange": "NSE", "quantity": 2},
    }
    plan = plan_rebalance(T3, holdings, P, mode="repair")
    assert orders_of(plan) == {"X": ("SELL", 2), "B": ("BUY", 2), "C": ("BUY", 6)}


def test_repair_with_enough_cash_fills_every_shortfall_exactly():
    holdings = {"A": {"exchange": "NSE", "quantity": 50}}
    plan = plan_rebalance(T3, holdings, P, mode="repair", cash=5000)
    # value 10000: B wants 15, C wants 40
    assert orders_of(plan) == {"B": ("BUY", 15), "C": ("BUY", 40)}


def test_open_orders_count_as_done_so_a_rerun_orders_nothing_twice():
    first = plan_rebalance(T3, {}, P, cash=10000)
    pending = {o["symbol"]: o["quantity"] for o in first["orders"]}
    again = plan_rebalance(T3, {}, P, cash=10000 - first["summary"]["buy_value"], pending=pending)
    assert again["orders"] == []


def test_charges_are_paid_for_out_of_the_budget():
    def one_percent(buy, sell, _orders):
        return {"total": (buy + sell) * 0.01}

    plan = plan_rebalance(T3, {}, P, cash=10000, charges=one_percent)
    s = plan["summary"]
    assert s["buy_value"] + s["estimated_charges"] <= 10000 + 1e-6
    assert s["estimated_charges"] > 0
    assert s["buy_value"] > 9500  # shrunk by about the charges, not by half
    # The budget shrinks by the charges and every holding is resized to it,
    # rather than shares being shaved off one holding until it fits.
    assert orders_of(plan) == {"A": ("BUY", 49), "B": ("BUY", 14), "C": ("BUY", 39)}


def test_withdrawing_sells_enough_to_pay_it_out():
    holdings = {
        "A": {"exchange": "NSE", "quantity": 50},
        "B": {"exchange": "NSE", "quantity": 15},
        "C": {"exchange": "BSE", "quantity": 40},
    }
    plan = plan_rebalance(T3, holdings, P, cash=-2000)
    s = plan["summary"]
    assert s["sell_value"] - s["buy_value"] >= 2000
    assert spent_within(plan)


def test_drift_band_and_minimum_trade_skip_small_trades_but_not_dropped_exits():
    holdings = {
        "A": {"exchange": "NSE", "quantity": 51},  # 5100 of 10400 = 49.0% vs 50%
        "B": {"exchange": "NSE", "quantity": 15},
        "C": {"exchange": "BSE", "quantity": 38},
        "X": {"exchange": "NSE", "quantity": 1},  # 400, dropped
    }
    plan = plan_rebalance(T3, holdings, P, drift_band=1.0, min_trade_value=500)
    assert orders_of(plan) == {"X": ("SELL", 1)}
    skipped = {h["symbol"]: h["skipped"] for h in plan["holdings"] if h["skipped"]}
    assert skipped.get("A") == "within_drift_band"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"mode": "repair", "cash": -10}, "Use rebalance to withdraw"),
        ({"mode": "sideways"}, "Unknown mode"),
    ],
)
def test_impossible_requests_are_explained(kwargs, message):
    with pytest.raises(PlanError, match=message):
        plan_rebalance(T3, {}, P, **{"cash": 1000, **kwargs})


def test_a_missing_price_is_named():
    with pytest.raises(PlanError, match="No price for C"):
        plan_rebalance(T3, {}, {"A": 100.0, "B": 200.0}, cash=1000)


# ---- ledger storage ----


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    basket_db.engine = engine
    basket_db.db_session = scoped_session(
        sessionmaker(autocommit=False, autoflush=False, bind=engine)
    )
    basket_db.Base.query = basket_db.db_session.query_property()
    basket_db.Base.metadata.create_all(engine)
    basket = basket_db.create_basket("alice", "Core", T3, date(2026, 1, 1))
    yield basket["id"]
    basket_db.db_session.remove()


def entry(symbol, side, quantity, price, **extra):
    return {"symbol": symbol, "side": side, "quantity": quantity, "price": price, **extra}


TODAY = date(2026, 12, 29)


def test_recording_is_idempotent_on_external_id(db):
    ok, body, status = ledger_svc.record_trades(
        "alice", db, [entry("a", "buy", 10, 100, external_id="T1")], today=TODAY
    )
    assert (ok, status) == (True, 200)
    assert body["positions"][0]["symbol"] == "A" and body["positions"][0]["quantity"] == 10

    ok, body, _ = ledger_svc.record_trades(
        "alice",
        db,
        [entry("A", "BUY", 10, 100, external_id="T1"), entry("A", "BUY", 5, 100, external_id="T2")],
        today=TODAY,
    )
    assert body["duplicates"] == ["T1"] and len(body["recorded"]) == 1
    assert body["positions"][0]["quantity"] == 15


def test_an_oversell_records_nothing_from_the_batch(db):
    ok, body, status = ledger_svc.record_trades(
        "alice", db, [entry("A", "BUY", 10, 100), entry("A", "SELL", 11, 110)], today=TODAY
    )
    assert (ok, status) == (False, 409) and "more than" in body["message"]
    assert ledger_svc.get_ledger("alice", db)[1]["entries"] == []


def test_deleting_a_buy_a_later_sell_needs_is_refused(db):
    _, body, _ = ledger_svc.record_trades(
        "alice", db, [entry("A", "BUY", 10, 100), entry("A", "SELL", 4, 110)], today=TODAY
    )
    buy_id = body["recorded"][0]["id"]
    sell_id = body["recorded"][1]["id"]
    assert ledger_svc.delete_trade("alice", db, buy_id)[2] == 409
    ok, body, _ = ledger_svc.delete_trade("alice", db, sell_id)
    assert ok and body["positions"][0]["quantity"] == 10


def test_ledger_is_private_to_the_basket_owner_and_goes_with_the_basket(db):
    assert ledger_svc.record_trades("bob", db, [entry("A", "BUY", 1, 1)], today=TODAY)[2] == 404
    assert ledger_svc.get_ledger("bob", db)[2] == 404
    ledger_svc.record_trades("alice", db, [entry("A", "BUY", 1, 1)], today=TODAY)
    assert basket_db.delete_basket("alice", db)
    assert basket_db.db_session.query(basket_db.PortfolioBasketLedgerEntry).count() == 0


def test_future_trade_dates_are_refused(db):
    ok, body, status = ledger_svc.record_trades(
        "alice", db, [entry("A", "BUY", 1, 1, trade_date=date(2027, 1, 1))], today=TODAY
    )
    assert (ok, status) == (False, 400)


# ---- preview service ----


def quotes(prices, ok=True, status=200, seen=None):
    def fetch(symbols, api_key=None):
        if seen is not None:
            seen.extend(s["symbol"] for s in symbols)
        if not ok:
            return False, {"status": "error", "message": "x"}, status
        return (
            True,
            {
                "results": [
                    {
                        "symbol": s["symbol"],
                        "exchange": s["exchange"],
                        "data": {"ltp": prices[s["symbol"]]},
                    }
                    for s in symbols
                ]
            },
            200,
        )

    return fetch


def test_preview_reads_holdings_from_the_ledger_by_default(db):
    ledger_svc.record_trades(
        "alice", db, [entry("A", "BUY", 80, 100), entry("X", "BUY", 5, 400)], today=TODAY
    )
    ok, body, status = preview_svc.preview_rebalance(
        "alice", db, api_key="K", fetch_quotes=quotes(P), cost_config={"cost_model": "flat_bps"}
    )
    assert (ok, status) == (True, 200)
    assert body["holdings_source"] == "ledger" and body["warnings"] == []
    assert orders_of(body)["X"] == ("SELL", 5)
    assert set(body["price_source"].values()) == {"ltp"}


def test_preview_uses_sent_holdings_and_prices_without_asking_the_broker(db):
    seen = []
    ok, body, _ = preview_svc.preview_rebalance(
        "alice",
        db,
        api_key="K",
        mode="repair",
        holdings=[{"symbol": "a", "exchange": "NSE", "quantity": 50}],
        prices=[{"symbol": s, "price": p} for s, p in P.items()],
        cash=5000,
        cost_config={"cost_model": "flat_bps"},
        fetch_quotes=quotes(P, seen=seen),
    )
    assert ok and seen == []
    assert body["holdings_source"] == "request"
    assert orders_of(body) == {"B": ("BUY", 15), "C": ("BUY", 40)}


def test_preview_charges_follow_the_basket_settings_unless_overridden(db):
    sent = {"holdings": [], "prices": [{"symbol": s, "price": p} for s, p in P.items()]}
    _, default, _ = preview_svc.preview_rebalance("alice", db, api_key="K", cash=10000, **sent)
    _, flat, _ = preview_svc.preview_rebalance(
        "alice", db, api_key="K", cash=10000, cost_config={"cost_model": "flat_bps"}, **sent
    )
    assert default["summary"]["estimated_charges"] > 0  # STT, stamp duty, fees
    assert "stt" in default["charges"]
    assert flat["summary"]["estimated_charges"] == 0


def test_preview_with_no_trades_warns_and_without_a_broker_says_to_send_prices(db):
    _, body, _ = preview_svc.preview_rebalance(
        "alice", db, api_key="K", cash=1000, fetch_quotes=quotes(P)
    )
    assert "No trades are recorded" in body["warnings"][0]
    ok, body, status = preview_svc.preview_rebalance(
        "alice", db, api_key="K", cash=1000, fetch_quotes=quotes(P, ok=False, status=403)
    )
    assert (ok, status) == (False, 403) and "send the prices" in body["message"]


def test_preview_of_someone_elses_basket_is_not_found(db):
    assert preview_svc.preview_rebalance("bob", db, api_key="K", fetch_quotes=quotes(P))[2] == 404

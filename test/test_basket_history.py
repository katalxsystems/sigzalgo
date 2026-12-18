"""Basket performance reads Historify, filling it from the broker when bars are missing."""

import calendar
from datetime import date, datetime, timedelta

import pandas as pd
import pytest

import database.auth_db as auth_db
import database.historify_db as historify_db
import portfolio.data as pdata
import services.basket_history_service as bh
import services.basket_service as basket_service
import services.basket_watchlist_sync_service as sync
import services.historify_service as hs

START, END = date(2026, 12, 1), date(2026, 12, 11)  # Tuesday .. Friday


def epoch(day, ist_midnight=False):
    return calendar.timegm(day.timetuple()) - (19800 if ist_midnight else 0)


def bars(start, end, close=100.0, ist_midnight=False):
    days = [d.date() for d in pd.bdate_range(start, end)]
    return [
        {"timestamp": epoch(d, ist_midnight), "open": close, "high": close, "low": close,
         "close": close + i, "volume": 1, "oi": 0}
        for i, d in enumerate(days)
    ]


@pytest.fixture
def store(tmp_path, monkeypatch):
    """A real, empty Historify file and a broker that records what it is asked."""
    monkeypatch.setattr(historify_db, "get_db_path", lambda: str(tmp_path / "h.duckdb"))
    historify_db.init_database()
    pdata.clear_price_cache()
    bh._answered.clear()
    monkeypatch.setattr(bh, "last_completed_day", lambda now=None: END)
    monkeypatch.setattr(basket_service, "last_completed_day", lambda: END)
    monkeypatch.setattr(sync, "_api_key", lambda: None)
    live = {"key"}
    monkeypatch.setattr(
        auth_db, "get_auth_token_broker", lambda k, **_: ("tok", "angel") if k in live else (None, None)
    )
    asked, listed = [], {}

    def broker(symbol, exchange, interval, start_date, end_date, api_key, **_):
        asked.append((symbol, start_date, end_date))
        if symbol == "BAD":
            return False, {"message": "refused"}, 500
        start = max(date.fromisoformat(start_date), listed.get(symbol, date.min))
        return True, {"data": bars(start, date.fromisoformat(end_date))}, 200

    monkeypatch.setattr(hs, "get_history", broker)
    broker.asked, broker.listed, broker.live = asked, listed, live
    yield broker
    pdata.clear_price_cache()


def put(symbol, start, end, **kw):
    historify_db.upsert_market_data(pd.DataFrame(bars(start, end, **kw)), symbol, "NSE", "D")


def fill(*symbols):
    return bh.ensure_daily_history([(s, "NSE") for s in symbols], START, END, "key")


def test_stored_history_needs_no_broker_call(store):
    put("A", START, END)
    assert fill("A") == [] and store.asked == []


def test_only_the_missing_part_is_downloaded_and_then_kept(store):
    put("A", date(2026, 12, 3), date(2026, 12, 8))
    assert fill("A", "B") == []
    assert store.asked == [
        ("B", "2026-12-01", "2026-12-11"),
        ("A", "2026-12-01", "2026-12-02"),
        ("A", "2026-12-08", "2026-12-11"),
    ]
    store.asked.clear()
    assert fill("A", "B") == [] and store.asked == []


def test_a_late_listing_is_not_asked_for_on_every_view(store):
    store.listed["NEW"] = date(2026, 12, 7)
    assert fill("NEW") == []
    store.asked.clear()
    fill("NEW")
    fill("NEW")
    assert len(store.asked) == 1


def test_a_refused_script_is_reported_and_tried_again(store):
    assert fill("BAD", "A") == ["BAD"]
    assert fill("BAD") == ["BAD"]
    assert [a[0] for a in store.asked].count("BAD") == 2


def test_without_a_connected_broker_stored_data_is_still_used(store):
    store.live.clear()
    put("A", START, date(2026, 12, 8))
    assert fill("A", "B") == ["B"] and store.asked == []


def test_the_fill_stops_at_its_time_budget(store, monkeypatch):
    monkeypatch.setattr(bh, "FETCH_BUDGET_SECONDS", -1)
    assert fill("A") == ["A"] and store.asked == []


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 12, 11, 11, 0), date(2026, 12, 10)),  # market open
        (datetime(2026, 12, 11, 18, 0), date(2026, 12, 11)),
        (datetime(2026, 12, 13, 12, 0), date(2026, 12, 11)),  # Sunday
        (datetime(2026, 12, 14, 9, 0), date(2026, 12, 11)),  # Monday morning
    ],
)
def test_last_completed_day(now, expected):
    assert bh.last_completed_day(now) == expected


def test_both_daily_stamp_conventions_read_as_the_same_session(store):
    put("UTC", START, END)
    put("IST", START, END, ist_midnight=True)
    closes = pdata.load_prices(["UTC", "IST"], "NSE", START.isoformat(), END.isoformat()).closes
    assert len(closes) == 9 and closes.index[0].date() == START


def test_new_bars_replace_a_cached_price_matrix(store):
    put("A", START, date(2026, 12, 8))
    args = (["A"], "NSE", START.isoformat(), END.isoformat())
    assert pdata.load_prices(*args).end == date(2026, 12, 8)
    fill("A")
    assert pdata.load_prices(*args).end == END


@pytest.fixture
def basket(store, monkeypatch):
    def make(start=START, symbol="A"):
        holdings = [{"symbol": symbol, "exchange": "NSE", "weight": 100}]
        value = {
            "id": 1, "name": "B", "initial_capital": 100000, "cost_config": {},
            "benchmark": "NIFTY", "benchmark_exchange": "NSE_INDEX",
            "versions": [{"version_number": 1, "effective_date": start.isoformat(),
                          "holdings": holdings, "change_summary": {}, "note": None}],
        }
        monkeypatch.setattr(basket_service.basket_db, "get_basket", lambda *_a: value)
    return make


def test_performance_of_an_undownloaded_basket(store, basket):
    basket()
    ok, payload, _ = basket_service.run_basket_backtest("u", 1, end_date="2026-12-11", api_key="key")
    assert ok and payload["meta"]["source"] == "db"
    assert len(payload["equity"]) == 9 and payload["benchmark_equity"]
    assert {a[0] for a in store.asked} == {"A", "NIFTY"}
    store.asked.clear()
    assert basket_service.run_basket_backtest("u", 1, end_date="2026-12-11", api_key="key")[0]
    assert store.asked == []


def test_a_script_that_cannot_be_downloaded_is_named(store, basket):
    basket(symbol="BAD")
    ok, payload, status = basket_service.run_basket_backtest("u", 1, end_date="2026-12-11", api_key="key")
    assert (ok, status) == (False, 422) and "BAD" in payload["message"]


def test_a_basket_started_on_the_last_session_says_when_to_look(store, basket):
    basket(start=END)
    ok, payload, status = basket_service.run_basket_backtest("u", 1, end_date="2026-12-11", api_key="key")
    assert (ok, status) == (False, 422) and "second trading day" in payload["message"]
    assert store.asked == []


def test_the_background_sync_never_downloads_an_unfinished_day(store, monkeypatch):
    jobs = []
    monkeypatch.setattr(sync, "_api_key", lambda: "key")
    monkeypatch.setattr(
        sync, "needed_symbols",
        lambda: {("A", "NSE"): START, ("B", "NSE"): END + timedelta(days=3)},
    )
    monkeypatch.setattr(
        hs, "create_and_start_job", lambda **kw: (jobs.append(kw) or True, {"job_id": "j"}, 200)
    )
    sync.sync_basket_watchlist(today=END + timedelta(days=3))
    assert [(j["symbols"], j["end_date"]) for j in jobs] == [
        ([{"symbol": "A", "exchange": "NSE"}], "2026-12-11")
    ]

"""Basket allocation: whole-share quantities an amount buys at live prices."""

import pytest

from services import basket_allocation_service as svc

H = [
    {"symbol": "INFY", "exchange": "NSE", "weight": 50},
    {"symbol": "TCS", "exchange": "NSE", "weight": 30},
    {"symbol": "SBIN", "exchange": "BSE", "weight": 20},
]
P = {("INFY", "NSE"): 1500.0, ("TCS", "NSE"): 3000.0, ("SBIN", "BSE"): 800.0}


def qty(result):
    return {h["symbol"]: h["quantity"] for h in result["holdings"]}


def test_quantities_round_down_by_weight_and_report_the_cash_left():
    result = svc.allocate_quantities(H, P, 100000)
    # 50000/1500 = 33.3, 30000/3000 = 10, 20000/800 = 25
    assert qty(result) == {"INFY": 33, "TCS": 10, "SBIN": 25}
    assert result["invested"] == 33 * 1500 + 10 * 3000 + 25 * 800 == 99500
    assert result["cash_left"] == 500
    assert result["not_affordable"] == []


def test_weights_can_be_fractions_and_exact_multiples_are_not_lost_to_float_error():
    holdings = [
        {"symbol": "A", "exchange": "NSE", "weight": 0.3},
        {"symbol": "B", "exchange": "NSE", "weight": 0.7},
    ]
    result = svc.allocate_quantities(holdings, {("A", "NSE"): 100.0, ("B", "NSE"): 100.0}, 10000)
    assert qty(result) == {"A": 30, "B": 70}
    assert result["cash_left"] == 0


def test_float_error_does_not_cost_a_share_on_an_exact_multiple():
    # 1000 * (0.6 / 1.6) / 1.0 evaluates to 374.99999999999994 in floating point.
    holdings = [
        {"symbol": "A", "exchange": "NSE", "weight": 1},
        {"symbol": "B", "exchange": "NSE", "weight": 0.6},
    ]
    result = svc.allocate_quantities(holdings, {("A", "NSE"): 1.0, ("B", "NSE"): 1.0}, 1000)
    assert qty(result) == {"A": 625, "B": 375}
    assert result["cash_left"] == 0


def test_fill_leftover_skips_a_share_that_would_overshoot_more_than_it_closes():
    # A: 940 at 100 -> 9 shares, short 0.4 of a share. B: 940 at 1000 -> 0 shares.
    # Cash 980 could buy one more A, but that lands 0.6 over target, further off
    # than staying 0.4 under.
    holdings = [
        {"symbol": "A", "exchange": "NSE", "weight": 50},
        {"symbol": "B", "exchange": "NSE", "weight": 50},
    ]
    prices = {("A", "NSE"): 100.0, ("B", "NSE"): 1000.0}
    result = svc.allocate_quantities(holdings, prices, 1880, fill_leftover=True)
    assert qty(result) == {"A": 9, "B": 0}
    assert result["cash_left"] == 980


def test_never_spends_more_than_the_amount():
    for amount in (1, 799, 5000, 12345.67, 100000, 2_500_000):
        for fill in (False, True):
            result = svc.allocate_quantities(H, P, amount, fill_leftover=fill)
            spent = sum(h["quantity"] * h["price"] for h in result["holdings"])
            assert spent <= amount + 1e-6
            assert result["cash_left"] == pytest.approx(amount - spent, abs=0.01)


def test_a_holding_priced_above_its_share_is_reported():
    result = svc.allocate_quantities(H, P, 5000)
    # TCS's share is 1500, below one share at 3000
    assert qty(result)["TCS"] == 0
    assert [h["symbol"] for h in result["not_affordable"]] == ["TCS"]


def test_fill_leftover_buys_only_where_it_moves_closer_to_target():
    holdings = [
        {"symbol": "INFY", "exchange": "NSE", "weight": 50},
        {"symbol": "SBIN", "exchange": "BSE", "weight": 50},
    ]
    prices = {("INFY", "NSE"): 1500.0, ("SBIN", "BSE"): 1000.0}
    plain = svc.allocate_quantities(holdings, prices, 51000)
    filled = svc.allocate_quantities(holdings, prices, 51000, fill_leftover=True)
    # 25500/1500 = 17 exactly; 25500/1000 = 25.5 -> short by exactly half a share
    assert qty(plain) == {"INFY": 17, "SBIN": 25}
    assert qty(filled) == qty(plain)  # half a share short: one more would overshoot as much

    filled = svc.allocate_quantities(holdings, prices, 52400, fill_leftover=True)
    # 26200/1500 = 17.47 (short 0.47: no), 26200/1000 = 26.2 (short 0.2: no)
    assert qty(filled) == {"INFY": 17, "SBIN": 26}

    filled = svc.allocate_quantities(holdings, prices, 53600, fill_leftover=True)
    # INFY 17.87 (short 0.87), SBIN 26.8 (short 0.8), cash 2100: INFY is furthest
    # from target so it gets the share; the 600 left cannot buy SBIN.
    assert qty(filled) == {"INFY": 18, "SBIN": 26}
    assert filled["cash_left"] == 600


def test_fill_leftover_prefers_the_largest_shortfall_when_cash_covers_one():
    holdings = [
        {"symbol": "A", "exchange": "NSE", "weight": 50},
        {"symbol": "B", "exchange": "NSE", "weight": 50},
    ]
    result = svc.allocate_quantities(
        holdings, {("A", "NSE"): 100.0, ("B", "NSE"): 120.0}, 200, fill_leftover=True
    )
    # A short 1.0 of a share, B short 0.83: A first, then B can't be afforded (100 left < 120)
    assert qty(result) == {"A": 1, "B": 0}
    assert result["cash_left"] == 100


# ---- service: basket lookup, version choice and live prices ----

BASKET = {
    "id": 7,
    "name": "Core",
    "versions": [
        {
            "version_number": 1,
            "effective_date": "2026-01-01",
            "holdings": [{"symbol": "INFY", "exchange": "NSE", "weight": 100}],
        },
        {"version_number": 2, "effective_date": "2026-06-01", "holdings": H},
    ],
}


@pytest.fixture
def basket(monkeypatch):
    monkeypatch.setattr(
        svc.basket_db,
        "get_basket",
        lambda user, bid: BASKET if (user, bid) == ("alice", 7) else None,
    )


def quotes(prices, status=200, ok=True, seen=None):
    def fetch(symbols, api_key=None):
        if seen is not None:
            seen.append((symbols, api_key))
        if not ok:
            return False, {"status": "error", "message": "x"}, status
        return (
            True,
            {
                "status": "success",
                "results": [
                    {"symbol": s, "exchange": e, "data": {"ltp": p}} for (s, e), p in prices.items()
                ],
            },
            200,
        )

    return fetch


def test_latest_version_is_priced_with_the_callers_key(basket):
    seen = []
    ok, body, status = svc.allocate_basket(
        "alice", 7, 100000, api_key="K", fetch_quotes=quotes(P, seen=seen)
    )
    assert (ok, status) == (True, 200)
    assert body["version_number"] == 2 and qty(body) == {"INFY": 33, "TCS": 10, "SBIN": 25}
    assert seen[0][1] == "K"
    assert {(s["symbol"], s["exchange"]) for s in seen[0][0]} == set(P)


def test_a_named_version_is_used(basket):
    ok, body, _ = svc.allocate_basket(
        "alice",
        7,
        10000,
        api_key="K",
        version_number=1,
        fetch_quotes=quotes({("INFY", "NSE"): 1500.0}),
    )
    assert ok and body["version_number"] == 1 and qty(body) == {"INFY": 6}


@pytest.mark.parametrize(
    ("user", "bid", "version"), [("bob", 7, None), ("alice", 8, None), ("alice", 7, 9)]
)
def test_someone_elses_or_a_missing_basket_or_version_is_not_found(basket, user, bid, version):
    ok, body, status = svc.allocate_basket(
        user, bid, 1000, api_key="K", version_number=version, fetch_quotes=quotes(P)
    )
    assert (ok, status) == (False, 404)


def test_no_broker_session_is_explained(basket):
    ok, body, status = svc.allocate_basket(
        "alice", 7, 1000, api_key="K", fetch_quotes=quotes(P, status=403, ok=False)
    )
    assert (ok, status) == (False, 403) and "not connected" in body["message"]


def test_a_missing_or_zero_price_is_named_rather_than_guessed(basket):
    prices = dict(P)
    prices[("TCS", "NSE")] = 0
    ok, body, status = svc.allocate_basket(
        "alice", 7, 1000, api_key="K", fetch_quotes=quotes(prices)
    )
    assert (ok, status) == (False, 422) and body["symbols"] == ["TCS"]

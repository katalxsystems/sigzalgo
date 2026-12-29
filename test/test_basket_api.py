"""
Portfolio Basket API: auth resolution, ownership 404s, and request routing.

Loaded the same isolated way as test_portfolio_api.py -- a bare Flask app with
just this namespace mounted, service functions monkeypatched -- so this tests
the API layer's own logic (auth resolution, error shape, kwarg wiring) without
a real database or broker session. CRUD correctness against a real database is
test_basket_db.py's job; engine correctness is test_basket_engine.py's.
"""

import importlib.util
from pathlib import Path

import pytest
from flask import Flask
from flask_restx import Api

from limiter import limiter

_MODULE_PATH = Path(__file__).parents[1] / "restx_api" / "basket.py"
_SPEC = importlib.util.spec_from_file_location("basket_api_under_test", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
basket_api = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(basket_api)


@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__)
    app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)
    monkeypatch.setattr(limiter, "enabled", False)
    rest_api = Api(app)
    rest_api.add_namespace(basket_api.api, path="/basket")
    return app.test_client()


def holdings_body(**overrides):
    body = {
        "apikey": "key",
        "name": "Core",
        "holdings": [{"symbol": "INFY", "exchange": "NSE", "weight": 100}],
        "effective_date": "2024-01-01",
    }
    body.update(overrides)
    return body


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/basket/create", holdings_body()),
        ("/basket/list", {"apikey": "key"}),
        ("/basket/get", {"apikey": "key", "basket_id": 1}),
        (
            "/basket/rebalance",
            {
                "apikey": "key",
                "basket_id": 1,
                "holdings": [{"symbol": "INFY", "exchange": "NSE", "weight": 100}],
                "effective_date": "2024-02-01",
            },
        ),
        ("/basket/update", {"apikey": "key", "basket_id": 1, "name": "New"}),
        ("/basket/delete", {"apikey": "key", "basket_id": 1}),
        ("/basket/backtest", {"apikey": "key", "basket_id": 1}),
        ("/basket/transfer", {"apikey": "key", "target_apikey": "other", "basket_id": 1}),
        ("/basket/allocate", {"apikey": "key", "basket_id": 1, "amount": 100000}),
        (
            "/basket/ledger/record",
            {
                "apikey": "key",
                "basket_id": 1,
                "entries": [{"symbol": "INFY", "side": "BUY", "quantity": 1, "price": 1500}],
            },
        ),
        ("/basket/ledger/get", {"apikey": "key", "basket_id": 1}),
        ("/basket/ledger/delete", {"apikey": "key", "basket_id": 1, "entry_id": 3}),
        ("/basket/rebalance/preview", {"apikey": "key", "basket_id": 1}),
    ],
)
def test_every_endpoint_rejects_an_invalid_api_key(client, monkeypatch, path, body):
    monkeypatch.setattr(basket_api, "verify_api_key", lambda _key: None)

    response = client.post(path, json=body)

    assert response.status_code == 403
    assert response.get_json()["message"] == "Invalid openalgo apikey"


def test_orphaned_key_with_no_owner_is_refused(client, monkeypatch):
    # A valid, non-revoked key whose account_id nonetheless has no matching
    # Auth row -- e.g. a pre-multi-account key -- must not silently scope to
    # nothing, or (worse) to an empty-string owner shared by every such key.
    monkeypatch.setattr(basket_api, "verify_api_key", lambda _key: "orphan_account")
    monkeypatch.setattr(basket_api, "get_owner_username", lambda _account_id: None)

    response = client.post("/basket/list", json={"apikey": "key"})

    assert response.status_code == 403
    assert "account owner" in response.get_json()["message"]


def test_create_resolves_owner_and_passes_through_holdings(client, monkeypatch):
    monkeypatch.setattr(basket_api, "verify_api_key", lambda _key: "alice_fivepaisa_abc")
    monkeypatch.setattr(basket_api, "get_owner_username", lambda account_id: "alice")

    captured = {}

    def create(user_id, name, holdings, effective_date, **kwargs):
        captured["user_id"] = user_id
        captured["name"] = name
        captured["holdings"] = holdings
        captured["effective_date"] = effective_date
        return True, {"status": "success", "basket": {"id": 1}}, 201

    monkeypatch.setattr(basket_api, "create_basket", create)

    response = client.post("/basket/create", json=holdings_body())

    assert response.status_code == 201
    assert captured["user_id"] == "alice"
    assert captured["name"] == "Core"
    assert captured["effective_date"] == "2024-01-01"
    assert captured["holdings"] == [{"symbol": "INFY", "exchange": "NSE", "weight": 100.0}]


def test_get_missing_basket_is_a_404(client, monkeypatch):
    monkeypatch.setattr(basket_api, "verify_api_key", lambda _key: "alice_fivepaisa_abc")
    monkeypatch.setattr(basket_api, "get_owner_username", lambda account_id: "alice")
    monkeypatch.setattr(
        basket_api,
        "get_basket",
        lambda _user_id, _basket_id: (
            False,
            {"status": "error", "message": "Basket not found"},
            404,
        ),
    )

    response = client.post("/basket/get", json={"apikey": "key", "basket_id": 999})

    assert response.status_code == 404
    assert response.get_json()["message"] == "Basket not found"


def test_backtest_requires_broker_session_for_source_api(client, monkeypatch):
    monkeypatch.setattr(basket_api, "verify_api_key", lambda _key: "alice_fivepaisa_abc")
    monkeypatch.setattr(basket_api, "get_owner_username", lambda account_id: "alice")
    monkeypatch.setattr(basket_api, "get_auth_token_broker", lambda *_a, **_k: (None, None, None))

    def should_not_run(*_args, **_kwargs):
        raise AssertionError("backtest ran without a broker session")

    monkeypatch.setattr(basket_api, "run_basket_backtest", should_not_run)

    response = client.post(
        "/basket/backtest", json={"apikey": "key", "basket_id": 1, "source": "api"}
    )

    assert response.status_code == 403
    assert "No broker session" in response.get_json()["message"]


def test_backtest_propagates_feed_token_and_dates(client, monkeypatch):
    monkeypatch.setattr(basket_api, "verify_api_key", lambda _key: "alice_fivepaisa_abc")
    monkeypatch.setattr(basket_api, "get_owner_username", lambda account_id: "alice")
    monkeypatch.setattr(
        basket_api,
        "get_auth_token_broker",
        lambda *_a, **_k: ("auth", "feed", "xts-broker"),
    )

    captured = {}

    def run(user_id, basket_id, **kwargs):
        captured["user_id"] = user_id
        captured["basket_id"] = basket_id
        captured.update(kwargs)
        return True, {"status": "success"}, 200

    monkeypatch.setattr(basket_api, "run_basket_backtest", run)

    response = client.post(
        "/basket/backtest",
        json={
            "apikey": "key",
            "basket_id": 7,
            "source": "api",
            "end_date": "2024-12-31",
            "risk_free_rate": 0.05,
        },
    )

    assert response.status_code == 200
    assert captured["user_id"] == "alice"
    assert captured["basket_id"] == 7
    assert captured["auth_token"] == "auth"
    assert captured["feed_token"] == "feed"
    assert captured["broker"] == "xts-broker"
    assert captured["end_date"] == "2024-12-31"
    assert captured["risk_free_rate"] == 0.05


def test_update_rejects_empty_body(client, monkeypatch):
    monkeypatch.setattr(basket_api, "verify_api_key", lambda _key: "alice_fivepaisa_abc")
    monkeypatch.setattr(basket_api, "get_owner_username", lambda account_id: "alice")

    def should_not_run(*_args, **_kwargs):
        raise AssertionError("update ran with nothing to update")

    monkeypatch.setattr(basket_api, "update_basket", should_not_run)

    response = client.post("/basket/update", json={"apikey": "key", "basket_id": 1})

    assert response.status_code == 400
    assert "no fields to update" in response.get_json()["message"]


def _owners(monkeypatch, keys):
    """Map each API key to its own account and owner: key -> (account, owner)."""
    monkeypatch.setattr(
        basket_api, "verify_api_key", lambda key: keys[key][0] if key in keys else None
    )
    owners = dict(keys.values())
    monkeypatch.setattr(basket_api, "get_owner_username", lambda account_id: owners.get(account_id))


def test_transfer_resolves_both_owners_and_passes_the_rename(client, monkeypatch):
    _owners(
        monkeypatch,
        {"ra-key": ("alice_angel_1", "alice"), "shared-key": ("cms_angel_1", "cms")},
    )
    captured = {}

    def transfer(from_user_id, to_user_id, basket_id, name=None):
        captured.update(
            from_user_id=from_user_id, to_user_id=to_user_id, basket_id=basket_id, name=name
        )
        return True, {"status": "success", "basket": {"id": basket_id}}, 200

    monkeypatch.setattr(basket_api, "transfer_basket", transfer)

    response = client.post(
        "/basket/transfer",
        json={
            "apikey": "shared-key",
            "target_apikey": "ra-key",
            "basket_id": 18,
            "name": "Core #7",
        },
    )

    assert response.status_code == 200
    assert captured == {
        "from_user_id": "cms",
        "to_user_id": "alice",
        "basket_id": 18,
        "name": "Core #7",
    }


def test_transfer_refuses_an_invalid_target_key(client, monkeypatch):
    _owners(monkeypatch, {"shared-key": ("cms_angel_1", "cms")})

    def should_not_run(*_a, **_k):
        raise AssertionError("transfer_basket must not run without a valid target key")

    monkeypatch.setattr(basket_api, "transfer_basket", should_not_run)

    response = client.post(
        "/basket/transfer",
        json={"apikey": "shared-key", "target_apikey": "bogus", "basket_id": 18},
    )

    assert response.status_code == 403
    assert response.get_json()["message"] == "Invalid target_apikey"


def test_transfer_refuses_a_target_key_with_no_owner(client, monkeypatch):
    _owners(
        monkeypatch,
        {"shared-key": ("cms_angel_1", "cms"), "orphan-key": ("orphan_account", None)},
    )

    def should_not_run(*_a, **_k):
        raise AssertionError("transfer_basket must not run for an ownerless target key")

    monkeypatch.setattr(basket_api, "transfer_basket", should_not_run)

    response = client.post(
        "/basket/transfer",
        json={"apikey": "shared-key", "target_apikey": "orphan-key", "basket_id": 18},
    )

    assert response.status_code == 403
    assert "target_apikey" in response.get_json()["message"]


def test_transfer_of_a_basket_the_caller_does_not_own_is_a_404(client, monkeypatch):
    _owners(
        monkeypatch,
        {"ra-key": ("alice_angel_1", "alice"), "shared-key": ("cms_angel_1", "cms")},
    )
    monkeypatch.setattr(
        basket_api,
        "transfer_basket",
        lambda *_a, **_k: (False, {"status": "error", "message": "Basket not found"}, 404),
    )

    response = client.post(
        "/basket/transfer",
        json={"apikey": "shared-key", "target_apikey": "ra-key", "basket_id": 999},
    )

    assert response.status_code == 404
    assert response.get_json()["message"] == "Basket not found"


def test_allocate_resolves_owner_and_passes_amount_version_and_fill(client, monkeypatch):
    monkeypatch.setattr(basket_api, "verify_api_key", lambda _key: "alice_fivepaisa_abc")
    monkeypatch.setattr(basket_api, "get_owner_username", lambda account_id: "alice")

    captured = {}

    def allocate(user_id, basket_id, amount, **kwargs):
        captured.update(user_id=user_id, basket_id=basket_id, amount=amount, **kwargs)
        return True, {"status": "success", "holdings": []}, 200

    monkeypatch.setattr(basket_api, "allocate_basket", allocate)

    response = client.post(
        "/basket/allocate",
        json={
            "apikey": "key",
            "basket_id": 7,
            "amount": 250000,
            "version_number": 2,
            "fill_leftover": True,
        },
    )

    assert response.status_code == 200
    assert captured == {
        "user_id": "alice",
        "basket_id": 7,
        "amount": 250000.0,
        "api_key": "key",
        "version_number": 2,
        "fill_leftover": True,
    }


@pytest.mark.parametrize("amount", [0, -100, "lots"])
def test_allocate_refuses_an_amount_that_is_not_positive(client, monkeypatch, amount):
    monkeypatch.setattr(basket_api, "verify_api_key", lambda _key: "alice_fivepaisa_abc")
    monkeypatch.setattr(basket_api, "get_owner_username", lambda account_id: "alice")

    def should_not_run(*_a, **_k):
        raise AssertionError("allocate_basket must not run for an invalid amount")

    monkeypatch.setattr(basket_api, "allocate_basket", should_not_run)

    response = client.post(
        "/basket/allocate", json={"apikey": "key", "basket_id": 7, "amount": amount}
    )
    assert response.status_code == 400


def _alice(monkeypatch):
    monkeypatch.setattr(basket_api, "verify_api_key", lambda _key: "alice_fivepaisa_abc")
    monkeypatch.setattr(basket_api, "get_owner_username", lambda account_id: "alice")


def _capture(monkeypatch, name):
    captured = {}

    def fake(*args, **kwargs):
        captured["args"] = args
        captured.update(kwargs)
        return True, {"status": "success"}, 200

    monkeypatch.setattr(basket_api, name, fake)
    return captured


def test_ledger_record_passes_validated_entries(client, monkeypatch):
    _alice(monkeypatch)
    captured = _capture(monkeypatch, "record_trades")

    response = client.post(
        "/basket/ledger/record",
        json={
            "apikey": "key",
            "basket_id": 7,
            "entries": [
                {
                    "symbol": "INFY",
                    "side": "buy",
                    "quantity": 10,
                    "price": 1500.5,
                    "charges": 12.4,
                    "trade_date": "2026-12-01",
                    "external_id": "T-1",
                }
            ],
        },
    )

    assert response.status_code == 200
    user_id, basket_id, entries = captured["args"]
    assert (user_id, basket_id) == ("alice", 7)
    (entry,) = entries
    assert entry["exchange"] == "NSE" and entry["source"] == "external"
    assert entry["trade_date"].isoformat() == "2026-12-01"
    assert entry["external_id"] == "T-1" and entry["charges"] == 12.4


@pytest.mark.parametrize(
    "bad",
    [
        {"quantity": 0},
        {"price": 0},
        {"side": "SHORT"},
        {"exchange": "NFO"},
        {"trade_date": "29-12-2026"},
        {"source": "magic"},
    ],
)
def test_ledger_record_refuses_a_bad_entry(client, monkeypatch, bad):
    _alice(monkeypatch)
    monkeypatch.setattr(
        basket_api, "record_trades", lambda *a, **k: (_ for _ in ()).throw(AssertionError)
    )
    entry = {"symbol": "INFY", "side": "BUY", "quantity": 1, "price": 1500, **bad}
    response = client.post(
        "/basket/ledger/record", json={"apikey": "key", "basket_id": 7, "entries": [entry]}
    )
    assert response.status_code == 400


def test_ledger_get_and_delete_resolve_the_owner(client, monkeypatch):
    _alice(monkeypatch)
    got = _capture(monkeypatch, "get_ledger")
    deleted = _capture(monkeypatch, "delete_trade")

    assert (
        client.post("/basket/ledger/get", json={"apikey": "k", "basket_id": 7}).status_code == 200
    )
    assert got["args"] == ("alice", 7)
    response = client.post(
        "/basket/ledger/delete", json={"apikey": "k", "basket_id": 7, "entry_id": 3}
    )
    assert response.status_code == 200
    assert deleted["args"] == ("alice", 7, 3)


def test_rebalance_preview_passes_every_input_through(client, monkeypatch):
    _alice(monkeypatch)
    captured = _capture(monkeypatch, "preview_rebalance")

    response = client.post(
        "/basket/rebalance/preview",
        json={
            "apikey": "key",
            "basket_id": 7,
            "mode": "repair",
            "version_number": 2,
            "cash": 5000,
            "holdings": [{"symbol": "INFY", "quantity": 10}],
            "open_orders": [{"symbol": "TCS", "side": "BUY", "quantity": 2}],
            "prices": [{"symbol": "INFY", "price": 1500}],
            "cost_config": {"charges": {"brokerage": {"flat": 20}}, "gst_rate": 0.18},
            "drift_band": 1.5,
            "min_trade_value": 500,
        },
    )

    assert response.status_code == 200
    assert captured["args"] == ("alice", 7)
    assert captured["api_key"] == "key"
    assert captured["mode"] == "repair" and captured["version_number"] == 2
    assert captured["cash"] == 5000
    assert captured["holdings"] == [{"symbol": "INFY", "exchange": "NSE", "quantity": 10}]
    assert captured["open_orders"] == [
        {"symbol": "TCS", "exchange": "NSE", "side": "BUY", "quantity": 2}
    ]
    assert captured["prices"] == [{"symbol": "INFY", "exchange": None, "price": 1500}]
    assert captured["cost_config"] == {"charges": {"brokerage": {"flat": 20}}, "gst_rate": 0.18}
    assert captured["drift_band"] == 1.5 and captured["min_trade_value"] == 500


def test_rebalance_preview_defaults_to_the_ledger_and_rebalance_mode(client, monkeypatch):
    _alice(monkeypatch)
    captured = _capture(monkeypatch, "preview_rebalance")

    client.post("/basket/rebalance/preview", json={"apikey": "key", "basket_id": 7})

    assert captured["mode"] == "rebalance"
    assert captured["holdings"] is None  # None means read the ledger
    assert captured["cash"] == 0 and captured["open_orders"] == []


def test_rebalance_preview_refuses_an_unknown_mode(client, monkeypatch):
    _alice(monkeypatch)
    response = client.post(
        "/basket/rebalance/preview", json={"apikey": "key", "basket_id": 7, "mode": "yolo"}
    )
    assert response.status_code == 400

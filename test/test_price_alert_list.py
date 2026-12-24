"""POST /api/v1/pricealert/list: an account sees the alerts /create made for
it, with a status the CMS can show, and nothing else."""

from datetime import UTC, datetime, timedelta

import pytest

from database import auth_db
from database.flow_db import (
    FlowWorkflow,
    FlowWorkflowExecution,
    create_execution,
    create_workflow,
    db_session,
    init_db,
    update_execution_status,
)
from services.price_alert_service import DESCRIPTION_PREFIX, list_for_api_key

ACCT = "pal_t_angel_1"
OTHER = "pal_t_zerodha_2"
KEY = "PAL-KEY-1"
OTHER_KEY = "PAL-KEY-2"


def _alert(account, symbol, *, trigger="once", expiration="none", active=True, age=None,
           description=None, fired=0):
    nodes = [
        {
            "id": "trigger",
            "type": "priceAlert",
            "data": {
                "symbol": symbol,
                "exchange": "NSE",
                "condition": "crosses_above",
                "price": 100.5,
                "trigger": trigger,
                "expiration": expiration,
                "message": f"{symbol} msg",
            },
        },
        {"id": "notify", "type": "httpRequest", "data": {"url": "https://example.com/hook"}},
    ]
    wf = create_workflow(
        name=f"pal-test-{symbol}",
        description=description if description is not None
        else f"{DESCRIPTION_PREFIX}{symbol}@NSE crosses_above 100.5",
        nodes=nodes,
        account_id=account,
    )
    stored = FlowWorkflow.query.get(wf.id)
    stored.is_active = active
    if age is not None:
        stored.created_at = datetime.now(UTC) - age
    db_session.commit()
    # As the executor does it: created running (which stamps started_at), then finished.
    for _ in range(fired):
        update_execution_status(create_execution(wf.id, status="running").id, "completed")
    return wf.id


@pytest.fixture
def alerts():
    auth_db.init_db()
    init_db()
    auth_db.upsert_api_key(ACCT, KEY)
    auth_db.upsert_api_key(OTHER, OTHER_KEY)
    ids = {
        "active": _alert(ACCT, "ACTIVE"),
        "expired": _alert(ACCT, "EXPIRED", expiration="1h", age=timedelta(hours=2)),
        "fresh_1h": _alert(ACCT, "FRESH", expiration="1h", age=timedelta(minutes=5)),
        "triggered": _alert(ACCT, "TRIGGERED", active=False, fired=1),
        "cancelled": _alert(ACCT, "CANCELLED", active=False),
        "every_stopped": _alert(ACCT, "EVERY", trigger="every_time", active=False, fired=3),
        "hand_built": _alert(ACCT, "HAND", description="my own flow"),
        "other_account": _alert(OTHER, "OTHERS"),
    }
    db_session.remove()
    yield ids
    wf_ids = list(ids.values())
    FlowWorkflowExecution.query.filter(FlowWorkflowExecution.workflow_id.in_(wf_ids)).delete(
        synchronize_session=False
    )
    FlowWorkflow.query.filter(FlowWorkflow.name.like("pal-test-%")).delete(
        synchronize_session=False
    )
    db_session.commit()
    db_session.remove()
    auth_db.ApiKeys.query.filter(auth_db.ApiKeys.account_id.in_([ACCT, OTHER])).delete(
        synchronize_session=False
    )
    auth_db.db_session.commit()
    auth_db.db_session.remove()


def _by_symbol(data):
    return {a["symbol"]: a for a in data}


def test_lists_only_this_accounts_api_built_alerts_newest_first(alerts):
    ok, body, code = list_for_api_key(KEY)

    assert ok and code == 200 and body["status"] == "success"
    symbols = [a["symbol"] for a in body["data"]]
    assert set(symbols) == {"ACTIVE", "EXPIRED", "FRESH", "TRIGGERED", "CANCELLED", "EVERY"}
    ids = [a["workflow_id"] for a in body["data"]]
    assert ids == sorted(ids, reverse=True)


def test_each_alert_gets_the_right_status(alerts):
    data = _by_symbol(list_for_api_key(KEY)[1]["data"])

    assert data["ACTIVE"]["status"] == "active"
    assert data["FRESH"]["status"] == "active"
    assert data["EXPIRED"]["status"] == "expired"
    assert data["TRIGGERED"]["status"] == "triggered"
    assert data["CANCELLED"]["status"] == "cancelled"
    assert data["EVERY"]["status"] == "cancelled"


def test_fields_the_cms_shows(alerts):
    data = _by_symbol(list_for_api_key(KEY)[1]["data"])

    t = data["TRIGGERED"]
    assert t["workflow_id"] == alerts["triggered"]
    assert (t["exchange"], t["condition"], t["price"]) == ("NSE", "crosses_above", 100.5)
    assert (t["trigger"], t["expiration"], t["message"]) == ("once", "none", "TRIGGERED msg")
    assert t["trigger_count"] == 1 and t["last_trigger_status"] == "completed"
    assert t["last_triggered_at"].endswith("+00:00")
    assert data["EVERY"]["trigger_count"] == 3
    assert data["ACTIVE"]["trigger_count"] == 0 and data["ACTIVE"]["last_triggered_at"] is None
    assert data["ACTIVE"]["created_at"].endswith("+00:00")
    # The webhook URL is never echoed back.
    assert "webhook_url" not in t and "https://example.com" not in str(t)


def test_active_filter_and_limit(alerts):
    active = list_for_api_key(KEY, status="active")[1]["data"]
    assert {a["symbol"] for a in active} == {"ACTIVE", "FRESH"}

    assert len(list_for_api_key(KEY, limit=2)[1]["data"]) == 2


def test_the_other_account_sees_only_its_own(alerts):
    data = list_for_api_key(OTHER_KEY)[1]["data"]

    assert [a["symbol"] for a in data] == ["OTHERS"]


def test_an_unknown_key_is_refused(alerts):
    ok, body, code = list_for_api_key("NOT-A-KEY")

    assert not ok and code == 403 and body["status"] == "error"


def test_list_schema_defaults_and_bounds():
    from marshmallow import ValidationError

    from restx_api.data_schemas import PriceAlertListSchema

    schema = PriceAlertListSchema()
    assert schema.load({"apikey": "k"}) == {"apikey": "k", "status": "all", "limit": 100}
    for bad in ({"apikey": "k", "status": "fired"}, {"apikey": "k", "limit": 0},
                {"apikey": "k", "limit": 201}, {}):
        with pytest.raises(ValidationError):
            schema.load(bad)

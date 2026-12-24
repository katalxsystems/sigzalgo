"""Single-condition price alerts (Flow), exposed over the apikey-authenticated
/api/v1/ surface -- the same relationship price_breach_service.py has to
/api/v1/pricebreach/*, but for one plain "notify me when price does X"
watch instead of the paired stop-loss/target + entry-recross model that
module builds. See docs/api/market-data/pricealert.md.

Unlike pricebreach's two-workflow, apikey-loopback deactivate dance (needed
because pricebreach's sl_target and entry_recross workflows must tear each
other down together), a single alert workflow needs no auto-cleanup node at
all: Flow already deactivates a `trigger: "once"` alert's whole workflow the
instant it fires (see docs/prompt/flow-import-format.md, "One-shot triggers
deactivate the workflow when they fire"). An `every_time` alert is meant to
keep watching indefinitely (until its `expiration` or a manual deactivate),
which also needs no extra node. So the graph here is just
`priceAlert -> httpRequest`, and workflow.deactivate_one() (this module's own
sibling in price_breach_service.py, already generic over any workflow_id) is
reused as-is for manual/operator cancellation rather than duplicated.
"""

import json
from datetime import UTC, datetime
from typing import Any

from database.flow_db import activate_workflow as db_activate_workflow
from database.flow_db import create_workflow as db_create_workflow
from database.flow_db import (
    get_price_breach_workflow_ids,
    get_workflow_executions,
    get_workflows_for_account,
    owner_for_api_key,
    update_workflow,
)
from services.flow_price_monitor_service import FlowPriceMonitor, get_flow_price_monitor
from utils.logging import get_logger

logger = get_logger(__name__)

# Every workflow create_and_activate() builds carries this description
# prefix; list_for_api_key() uses it to tell those apart from the other
# priceAlert-triggered workflows an account may have built in the Flow editor.
DESCRIPTION_PREFIX = "Price alert: "

# Executions looked at per alert when counting how often it fired.
_EXECUTIONS_COUNTED = 50


def create_and_activate(
    api_key: str,
    symbol: str,
    exchange: str,
    condition: str,
    price: float,
    webhook_url: str,
    trigger: str = "once",
    expiration: str = "none",
    message: str | None = None,
    name: str | None = None,
) -> tuple[bool, dict[str, Any], int]:
    """Create, wire up and arm one price-alert Flow workflow.

    Returns (success, response_data, status_code), the convention every
    other service function in this codebase follows (see
    price_breach_service.create_and_activate()).
    """
    display_name = name or f"{symbol} {condition} {price}"
    display_message = message or f"{symbol} {exchange} {condition} {price}"

    account_id, owner_username = owner_for_api_key(api_key)

    # Pass 1: create an empty row to get a real id -- the notify node's own
    # body has nothing that depends on the workflow's id, so unlike
    # price_breach_service (whose deactivate nodes loop back with the id),
    # this could technically be built in one pass. Kept as two passes anyway
    # to match that module's shape and because a workflow row always needs
    # to exist before update_workflow() can target it.
    workflow = db_create_workflow(
        name=display_name,
        description=f"{DESCRIPTION_PREFIX}{symbol}@{exchange} {condition} {price}",
        nodes=[],
        edges=[],
        account_id=account_id,
        owner_username=owner_username,
    )
    if not workflow:
        return False, {"status": "error", "message": "Failed to create workflow"}, 500

    trigger_data = {
        "symbol": symbol,
        "exchange": exchange,
        "condition": condition,
        "price": price,
        "trigger": trigger,
        "expiration": expiration,
        "message": display_message,
    }

    notify_body = {
        "symbol": symbol,
        "exchange": exchange,
        "condition": condition,
        "price": price,
        "message": display_message,
        "breach_price": "{{webhook.trigger_price}}",
        "triggered_at": "{{webhook.triggered_at}}",
    }

    nodes = [
        {"id": "trigger", "type": "priceAlert", "position": {"x": 0, "y": 0}, "data": trigger_data},
        {
            "id": "notify",
            "type": "httpRequest",
            "position": {"x": 0, "y": 150},
            "data": {
                "method": "POST",
                "url": webhook_url,
                "headers": json.dumps({"Content-Type": "application/json"}),
                "body": json.dumps(notify_body),
                "timeout": 10000,
                "outputVariable": "notifyResp",
            },
        },
    ]
    edges = [{"id": "edge-trigger-notify", "source": "trigger", "target": "notify"}]

    update_workflow(workflow.id, nodes=nodes, edges=edges)

    # Pass 2: register the live watch and flip is_active -- same order
    # price_breach_service.create_and_activate() uses (add_alert() before
    # db_activate_workflow(), since the watch is what actually matters and
    # the DB flag is bookkeeping for the UI).
    price_monitor = get_flow_price_monitor()
    price_monitor.add_alert(
        workflow_id=workflow.id,
        symbol=symbol,
        exchange=exchange,
        condition=condition,
        target_price=float(price),
        api_key=api_key,
        trigger=trigger,
        expiration=expiration,
    )
    db_activate_workflow(workflow.id, api_key=api_key)

    logger.info(
        f"Price alert {workflow.id}: watching {symbol}@{exchange} {condition} {price} "
        f"(trigger: {trigger}, expires: {expiration})"
    )

    return (
        True,
        {
            "status": "success",
            "workflow_id": workflow.id,
            "name": display_name,
            "watching": f"{symbol}@{exchange} {condition} {price}",
            "message": (
                "Alert created and armed. It will POST to your webhook_url when the "
                "condition is met."
            ),
        },
        201,
    )


def _iso(value: datetime | None) -> str | None:
    """A DB timestamp as ISO-8601 UTC. SQLite hands back naive datetimes for
    timezone-aware columns; those were written as UTC (func.now())."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _alert_status(workflow, trigger: str, expiration: str, fired: int, now: datetime) -> str:
    """One of: active, expired, triggered, cancelled.

    - active:    still armed and inside its expiration window.
    - expired:   is_active is still set, but the window has passed -- the price
                 monitor drops an expired watch without touching the DB flag.
    - triggered: a one-shot alert that fired (Flow switches those off itself).
    - cancelled: switched off with no fire, or an every_time alert stopped by
                 hand (whether or not it fired before that).
    """
    if workflow.is_active:
        window = FlowPriceMonitor._EXPIRATION_WINDOWS.get(expiration)
        created = workflow.created_at
        if window is not None and created is not None:
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            if now - created >= window:
                return "expired"
        return "active"
    if trigger == "once" and fired:
        return "triggered"
    return "cancelled"


def list_for_api_key(
    api_key: str, status: str = "all", limit: int = 100
) -> tuple[bool, dict[str, Any], int]:
    """The price alerts create_and_activate() made for this apikey's account,
    newest first.

    Scoped to the caller's account -- the same boundary deactivate_one()
    enforces, since a workflow runs with (and is checked against) its
    account's current key. Only workflows this module built are listed
    (DESCRIPTION_PREFIX plus a priceAlert trigger), never price-breach
    watches or anything built by hand in the Flow editor.

    status: "active" (still armed only) or "all".
    Returns (success, response_data, status_code).
    """
    account_id, _owner = owner_for_api_key(api_key)
    if not account_id:
        return False, {"status": "error", "message": "Invalid openalgo apikey"}, 403

    breach_ids = set(get_price_breach_workflow_ids() or [])
    now = datetime.now(UTC)
    alerts = []

    workflows = sorted(
        get_workflows_for_account(account_id), key=lambda wf: wf.id, reverse=True
    )
    for wf in workflows:
        if len(alerts) >= limit:
            break
        if wf.id in breach_ids or not (wf.description or "").startswith(DESCRIPTION_PREFIX):
            continue
        trigger_node = next(
            (n for n in (wf.nodes or []) if n.get("type") == "priceAlert"), None
        )
        if not trigger_node:
            continue

        data = trigger_node.get("data") or {}
        trigger = data.get("trigger") or "once"
        expiration = data.get("expiration") or "none"

        executions = get_workflow_executions(wf.id, limit=_EXECUTIONS_COUNTED)
        fired = len(executions)
        last = executions[0] if executions else None

        alert_status = _alert_status(wf, trigger, expiration, fired, now)
        if status == "active" and alert_status != "active":
            continue

        try:
            price = float(data.get("price"))
        except (TypeError, ValueError):
            price = None

        alerts.append(
            {
                "workflow_id": wf.id,
                "name": wf.name,
                "symbol": data.get("symbol", ""),
                "exchange": data.get("exchange", ""),
                "condition": data.get("condition", ""),
                "price": price,
                "trigger": trigger,
                "expiration": expiration,
                "message": data.get("message", ""),
                "status": alert_status,
                "is_active": bool(wf.is_active),
                "trigger_count": fired,
                "last_triggered_at": _iso(
                    (last.started_at or last.completed_at) if last else None
                ),
                "last_trigger_status": last.status if last else None,
                "created_at": _iso(wf.created_at),
            }
        )

    return True, {"status": "success", "data": alerts}, 200

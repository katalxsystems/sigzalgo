"""
Record, read and correct the trades made for a basket.

The ledger is how a basket knows what it holds. Trades are reported here
whoever placed them: OpenAlgo, another platform, or the user by hand. Holdings
the user already had before the ledger existed go in as ``source="opening"``
buys at their average price.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from database import basket_db
from utils.logging import get_logger

logger = get_logger(__name__)

NOT_FOUND = {"status": "error", "message": "Basket not found"}
FAILED = {
    "status": "error",
    "message": "Could not update this basket's trades. Please try again in a minute.",
}


def _normalise(entry: dict[str, Any], today: date) -> dict[str, Any]:
    trade_date = entry.get("trade_date") or today
    if isinstance(trade_date, str):
        trade_date = date.fromisoformat(trade_date)
    return {
        "trade_date": trade_date,
        "symbol": str(entry["symbol"]).strip().upper(),
        "exchange": str(entry.get("exchange") or "NSE").strip().upper(),
        "side": str(entry["side"]).strip().upper(),
        "quantity": int(entry["quantity"]),
        "price": float(entry["price"]),
        "charges": float(entry.get("charges") or 0.0),
        "external_id": (str(entry["external_id"]).strip() or None)
        if entry.get("external_id")
        else None,
        "order_id": str(entry["order_id"]).strip() if entry.get("order_id") else None,
        "source": entry.get("source") or "external",
        "note": entry.get("note"),
    }


def record_trades(
    user_id: str, basket_id: int, entries: list[dict[str, Any]], *, today: date | None = None
) -> tuple[bool, dict[str, Any], int]:
    """Add trades to a basket's ledger. All are recorded or none are."""
    today = today or date.today()
    normalised = [_normalise(e, today) for e in entries]
    future = [e["symbol"] for e in normalised if e["trade_date"] > today]
    if future:
        return (
            False,
            {
                "status": "error",
                "message": "A trade date is in the future for " + ", ".join(future) + ".",
            },
            400,
        )

    result, error = basket_db.record_ledger_entries(user_id, basket_id, normalised)
    if error == "not_found":
        return False, NOT_FOUND, 404
    if error == "error":
        return False, FAILED, 500
    if error:
        return False, {"status": "error", "message": error}, 409
    return True, {"status": "success", "basket_id": basket_id, **result}, 200


def get_ledger(user_id: str, basket_id: int) -> tuple[bool, dict[str, Any], int]:
    """A basket's trades and the holdings they add up to."""
    try:
        ledger = basket_db.get_ledger(user_id, basket_id)
    except Exception:
        return False, FAILED, 500
    if ledger is None:
        return False, NOT_FOUND, 404
    return True, {"status": "success", "basket_id": basket_id, **ledger}, 200


def delete_trade(user_id: str, basket_id: int, entry_id: int) -> tuple[bool, dict[str, Any], int]:
    """Remove one trade recorded in error."""
    result, error = basket_db.delete_ledger_entry(user_id, basket_id, entry_id)
    if error == "not_found":
        return False, NOT_FOUND, 404
    if error == "entry_not_found":
        return False, {"status": "error", "message": "Trade not found in this basket"}, 404
    if error == "error":
        return False, FAILED, 500
    if error:
        return False, {"status": "error", "message": error}, 409
    return True, {"status": "success", "basket_id": basket_id, **result}, 200

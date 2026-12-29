"""
A basket's holdings, folded from the trades recorded against it.

A demat account holds everything a user owns, across every basket and outside
them, so broker holdings cannot say which shares belong to which basket. The
ledger can: each basket records the buys and sells made for it, wherever they
were placed, and its holdings are whatever those trades add up to.

Positions are keyed by symbol, not by (symbol, exchange): a share bought on NSE
and sold on BSE is one holding. The exchange shown is the one last bought on.

Pure: no database, no clock. ``database/basket_db.py`` uses it to refuse an
entry that would leave a holding negative, and the services use it to read.
"""

from __future__ import annotations

from typing import Any

_EPSILON = 1e-9


class LedgerError(ValueError):
    """A sequence of entries that sells more than it holds at some point."""

    def __init__(self, symbol: str, trade_date: str, held: int, selling: int):
        self.symbol = symbol
        self.trade_date = trade_date
        self.held = held
        self.selling = selling
        super().__init__(
            f"Selling {selling} {symbol} on {trade_date} is more than the "
            f"{held} this basket holds at that point."
        )


def sort_key(entry: dict[str, Any]) -> tuple:
    """Trade date first, then the order entries were recorded in."""
    return (str(entry["trade_date"]), entry.get("seq", 0))


def fold_ledger(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Holdings, average cost and realised P&L from a basket's trades.

    Each entry is ``{"symbol", "exchange", "side", "quantity", "price",
    "charges", "trade_date"}`` plus an optional ``seq`` that breaks ties within
    a day. Charges on a buy are added to its cost; on a sell they reduce the
    proceeds. A sell is costed at the average price of what is held.

    Raises:
        LedgerError: an entry sells more than the basket holds at that point.
    """
    book: dict[str, dict[str, Any]] = {}
    realised: dict[str, float] = {}

    for entry in sorted(entries, key=sort_key):
        symbol = str(entry["symbol"]).upper()
        side = str(entry["side"]).upper()
        quantity = int(entry["quantity"])
        price = float(entry["price"])
        charges = float(entry.get("charges") or 0.0)
        row = book.setdefault(
            symbol, {"symbol": symbol, "exchange": entry["exchange"], "quantity": 0, "cost": 0.0}
        )

        if side == "BUY":
            row["quantity"] += quantity
            row["cost"] += quantity * price + charges
            row["exchange"] = entry["exchange"]
        elif side == "SELL":
            if quantity > row["quantity"]:
                raise LedgerError(symbol, str(entry["trade_date"]), row["quantity"], quantity)
            average = row["cost"] / row["quantity"]
            realised[symbol] = realised.get(symbol, 0.0) + (
                quantity * price - charges - quantity * average
            )
            row["quantity"] -= quantity
            row["cost"] = 0.0 if row["quantity"] == 0 else row["cost"] - quantity * average
        else:
            raise ValueError(f"unknown side {side!r}")

    positions = []
    for symbol in sorted(book):
        row = book[symbol]
        if row["quantity"] <= 0:
            continue
        positions.append(
            {
                "symbol": symbol,
                "exchange": row["exchange"],
                "quantity": row["quantity"],
                "average_price": round(row["cost"] / row["quantity"], 4),
                "invested": round(row["cost"], 2),
                "realised_pnl": round(realised.get(symbol, 0.0), 2),
            }
        )
    closed = [
        {"symbol": s, "realised_pnl": round(v, 2)}
        for s, v in sorted(realised.items())
        if book[s]["quantity"] <= 0
    ]
    return {
        "positions": positions,
        "closed": closed,
        "realised_pnl": round(sum(realised.values()), 2),
    }

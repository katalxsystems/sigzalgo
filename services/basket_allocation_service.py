"""
How many shares of each basket holding a given amount buys.

Quantities are whole shares at the current market price, rounded down, so the
total never exceeds the amount. What rounding leaves over is reported as cash.
With ``fill_leftover``, that cash buys one more share of any holding left
furthest below its target weight, but only where the extra share brings the
holding closer to its target than it was.

Equity only (NSE/BSE, as baskets are), so the lot size is one share.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import datetime
from typing import Any

from database import basket_db
from services.quotes_service import get_multiquotes
from utils.logging import get_logger

logger = get_logger(__name__)

# Absorbs float error in amount * weight / price: weights 1 and 0.6 on 1000 at
# a price of 1 give 374.99999999999994, which must be 375 shares, not 374.
_EPSILON = 1e-9


def allocate_quantities(
    holdings: list[dict[str, Any]],
    prices: dict[tuple[str, str], float],
    amount: float,
    *,
    fill_leftover: bool = False,
) -> dict[str, Any]:
    """Split ``amount`` across ``holdings`` by weight at ``prices``.

    ``holdings`` are ``{"symbol", "exchange", "weight"}``; weights may be
    percentages or fractions, only their ratio matters. ``prices`` maps
    ``(symbol, exchange)`` to a positive price.
    """
    total_weight = sum(float(h["weight"]) for h in holdings)
    rows = []
    for holding in holdings:
        key = (holding["symbol"], holding["exchange"])
        price = float(prices[key])
        share = float(holding["weight"]) / total_weight
        target_value = amount * share
        quantity = math.floor(target_value / price + _EPSILON)
        rows.append(
            {
                "symbol": holding["symbol"],
                "exchange": holding["exchange"],
                "target_weight": share * 100.0,
                "target_value": target_value,
                "price": price,
                "quantity": quantity,
            }
        )

    cash = amount - sum(r["quantity"] * r["price"] for r in rows)

    if fill_leftover:
        # After rounding down, each holding is short of its target by less than
        # one share. One more share helps only if the shortfall is over half a
        # share; past that it overshoots by more than it was short. So at most
        # one extra share each, the largest shortfall (as a share of price)
        # first, while the cash lasts.
        def shortfall(row):
            return row["target_value"] - row["quantity"] * row["price"]

        for row in sorted(rows, key=lambda r: shortfall(r) / r["price"], reverse=True):
            if shortfall(row) > row["price"] / 2 and row["price"] <= cash + _EPSILON:
                row["quantity"] += 1
                cash -= row["price"]

    invested = amount - cash
    holdings_out = []
    for row in rows:
        value = row["quantity"] * row["price"]
        holdings_out.append(
            {
                "symbol": row["symbol"],
                "exchange": row["exchange"],
                "target_weight": round(row["target_weight"], 4),
                "price": round(row["price"], 2),
                "quantity": row["quantity"],
                "value": round(value, 2),
                "actual_weight": round(value / invested * 100.0, 4) if invested > 0 else 0.0,
            }
        )

    return {
        "amount": round(amount, 2),
        "invested": round(invested, 2),
        "cash_left": round(max(cash, 0.0), 2),
        "holdings": holdings_out,
        "not_affordable": [
            {"symbol": h["symbol"], "exchange": h["exchange"], "price": h["price"]}
            for h in holdings_out
            if h["quantity"] == 0
        ],
    }


def select_version(basket: dict[str, Any], version_number: int | None) -> dict[str, Any] | None:
    """The named version of a basket, or its latest when none is named."""
    versions = basket.get("versions") or []
    if version_number is None:
        return versions[-1] if versions else None
    return next((v for v in versions if v["version_number"] == version_number), None)


def live_prices(
    holdings: list[dict[str, Any]], api_key: str, fetch_quotes: Callable
) -> tuple[dict[tuple[str, str], float] | None, tuple[dict[str, Any], int] | None]:
    """Last traded prices from the caller's broker, or a trader-facing error."""
    ok, payload, status = fetch_quotes(
        [{"symbol": h["symbol"], "exchange": h["exchange"]} for h in holdings], api_key=api_key
    )
    if not ok:
        logger.warning("basket allocation quotes failed [%s]: %s", status, payload.get("message"))
        if status == 403:
            message = "Your broker is not connected. Log in to your broker to get live prices."
        else:
            message = "Could not get live prices from your broker. Please try again in a minute."
        return None, ({"status": "error", "message": message}, 403 if status == 403 else 502)

    prices: dict[tuple[str, str], float] = {}
    for item in payload.get("results") or []:
        data = item.get("data") or {}
        try:
            ltp = float(data.get("ltp"))
        except (TypeError, ValueError):
            continue
        if math.isfinite(ltp) and ltp > 0:
            prices[(str(item.get("symbol")), str(item.get("exchange")))] = ltp

    missing = [h["symbol"] for h in holdings if (h["symbol"], h["exchange"]) not in prices]
    if missing:
        return None, (
            {
                "status": "error",
                "message": "Live prices are not available for "
                + ", ".join(missing)
                + ". Check that these scripts are still listed, then try again.",
                "symbols": missing,
            },
            422,
        )
    return prices, None


def allocate_basket(
    user_id: str,
    basket_id: int,
    amount: float,
    *,
    api_key: str,
    version_number: int | None = None,
    fill_leftover: bool = False,
    fetch_quotes: Callable = get_multiquotes,
) -> tuple[bool, dict[str, Any], int]:
    """Quantities ``amount`` buys of a basket version, at live prices.

    The latest version unless ``version_number`` names another.
    """
    basket = basket_db.get_basket(user_id, basket_id)
    if basket is None:
        return False, {"status": "error", "message": "Basket not found"}, 404

    version = select_version(basket, version_number)
    if version is None:
        return False, {"status": "error", "message": "Basket version not found"}, 404

    holdings = [
        {
            "symbol": h["symbol"],
            "exchange": h.get("exchange") or "NSE",
            "weight": float(h["weight"]),
        }
        for h in version["holdings"]
        if float(h.get("weight") or 0) > 0
    ]
    if not holdings:
        return False, {"status": "error", "message": "This basket version holds nothing."}, 422

    prices, error = live_prices(holdings, api_key, fetch_quotes)
    if error:
        body, status = error
        return False, body, status

    result = allocate_quantities(holdings, prices, amount, fill_leftover=fill_leftover)
    return (
        True,
        {
            "status": "success",
            "basket_id": basket["id"],
            "name": basket["name"],
            "version_number": version["version_number"],
            "effective_date": version["effective_date"],
            "price_type": "ltp",
            "priced_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "fill_leftover": fill_leftover,
            **result,
        },
        200,
    )

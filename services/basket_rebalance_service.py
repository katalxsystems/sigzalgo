"""
Preview the orders that rebalance or repair a basket. Places nothing.

Every input the plan needs can come from the caller, because not every user
has them inside OpenAlgo:

- **holdings**: from the basket's ledger, or a list the caller sends
- **open orders**: sent by the caller; they count as already done
- **prices**: sent by the caller, or live last traded prices for the rest
- **charges**: the basket's saved cost settings, with any field overridden

The plan itself is ``portfolio.basket_plan.plan_rebalance``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from database import basket_db
from portfolio.basket_plan import PlanError, plan_rebalance
from portfolio.costs import CostSchedule
from services.basket_allocation_service import live_prices, select_version
from services.portfolio_service import _build_costs
from services.quotes_service import get_multiquotes
from utils.logging import get_logger

logger = get_logger(__name__)

COST_FIELDS = (
    "cost_model",
    "brokerage_pct",
    "cost_exchange",
    "charges",
    "gst_rate",
    "cost_bps",
    "slippage",
)


def _error(message: str, status: int, **extra) -> tuple[bool, dict[str, Any], int]:
    return False, {"status": "error", "message": message, **extra}, status


def charges_estimator(cost_config: dict[str, Any]) -> Callable[[float, float, int], dict]:
    """``(buy_value, sell_value, orders) -> breakdown`` from a basket cost config."""
    costs = _build_costs(
        cost_model=cost_config.get("cost_model", "indian_equity"),
        brokerage_pct=cost_config.get("brokerage_pct", 0.0) or 0.0,
        cost_exchange=cost_config.get("cost_exchange", "NSE") or "NSE",
        charge_overrides=cost_config.get("charges"),
        gst_rate=cost_config.get("gst_rate"),
        cost_bps=cost_config.get("cost_bps", 0.0) or 0.0,
        slippage=cost_config.get("slippage", 0.0) or 0.0,
    )
    if isinstance(costs, CostSchedule):
        return costs.breakdown

    def flat(buy: float, sell: float, _orders: int) -> dict[str, float]:
        return {"total": (buy + sell) * costs.total}

    return flat


def _by_symbol(rows: list[dict[str, Any]], quantity_key: str = "quantity") -> dict[str, dict]:
    out: dict[str, dict] = {}
    for row in rows:
        symbol = str(row["symbol"]).strip().upper()
        entry = out.setdefault(
            symbol, {"exchange": str(row.get("exchange") or "NSE").upper(), "quantity": 0}
        )
        entry["quantity"] += int(row[quantity_key])
    return out


def preview_rebalance(
    user_id: str,
    basket_id: int,
    *,
    api_key: str,
    mode: str = "rebalance",
    version_number: int | None = None,
    cash: float = 0.0,
    holdings: list[dict[str, Any]] | None = None,
    open_orders: list[dict[str, Any]] | None = None,
    prices: list[dict[str, Any]] | None = None,
    cost_config: dict[str, Any] | None = None,
    drift_band: float = 0.0,
    min_trade_value: float = 0.0,
    fetch_quotes: Callable = get_multiquotes,
) -> tuple[bool, dict[str, Any], int]:
    """The orders that take a basket to its target version, without placing them."""
    basket = basket_db.get_basket(user_id, basket_id)
    if basket is None:
        return _error("Basket not found", 404)
    version = select_version(basket, version_number)
    if version is None:
        return _error("Basket version not found", 404)

    targets = [
        {
            "symbol": str(h["symbol"]).upper(),
            "exchange": (h.get("exchange") or "NSE").upper(),
            "weight": float(h["weight"]),
        }
        for h in version["holdings"]
        if float(h.get("weight") or 0) > 0
    ]
    if not targets:
        return _error("This basket version holds nothing.", 422)

    warnings = []
    if holdings is not None:
        current = _by_symbol(holdings)
        holdings_source = "request"
    else:
        try:
            ledger = basket_db.get_ledger(user_id, basket_id)
        except Exception:
            return _error("Could not read this basket's trades. Please try again in a minute.", 500)
        positions = (ledger or {}).get("positions") or []
        current = {
            p["symbol"]: {"exchange": p["exchange"], "quantity": p["quantity"]} for p in positions
        }
        holdings_source = "ledger"
        if not (ledger or {}).get("entries"):
            warnings.append(
                "No trades are recorded for this basket, so the plan treats it as holding "
                "nothing. Record its trades, or send the holdings with this request."
            )

    pending: dict[str, int] = {}
    for order in open_orders or []:
        symbol = str(order["symbol"]).strip().upper()
        sign = 1 if str(order["side"]).upper() == "BUY" else -1
        pending[symbol] = pending.get(symbol, 0) + sign * int(order["quantity"])
        current.setdefault(
            symbol, {"exchange": str(order.get("exchange") or "NSE").upper(), "quantity": 0}
        )

    # Every symbol the plan touches needs a price.
    exchange_of = {t["symbol"]: t["exchange"] for t in targets}
    for symbol, row in current.items():
        exchange_of.setdefault(symbol, row["exchange"])

    price_of: dict[str, float] = {}
    price_source: dict[str, str] = {}
    for row in prices or []:
        symbol = str(row["symbol"]).strip().upper()
        if symbol in exchange_of:
            price_of[symbol] = float(row["price"])
            price_source[symbol] = "request"

    to_fetch = [{"symbol": s, "exchange": e} for s, e in exchange_of.items() if s not in price_of]
    if to_fetch:
        quoted, error = live_prices(to_fetch, api_key, fetch_quotes)
        if error:
            body, status = error
            if status == 403:
                body = {
                    **body,
                    "message": body["message"] + " Or send the prices with this request.",
                }
            return False, body, status
        for (symbol, _exchange), ltp in quoted.items():
            price_of[symbol] = ltp
            price_source[symbol] = "ltp"

    merged_costs = dict(basket.get("cost_config") or {})
    merged_costs.update({k: v for k, v in (cost_config or {}).items() if v is not None})
    try:
        estimate = charges_estimator(merged_costs)
    except ValueError:
        logger.warning("basket %s: unusable cost settings %s", basket_id, merged_costs)
        return _error("The charges settings could not be used. Check the rates sent.", 400)

    try:
        plan = plan_rebalance(
            targets,
            current,
            price_of,
            mode=mode,
            cash=cash,
            pending=pending,
            charges=estimate,
            drift_band=drift_band,
            min_trade_value=min_trade_value,
        )
    except PlanError as err:
        return _error(str(err), 422)

    return (
        True,
        {
            "status": "success",
            "basket_id": basket["id"],
            "name": basket["name"],
            "version_number": version["version_number"],
            "effective_date": version["effective_date"],
            "holdings_source": holdings_source,
            "price_source": price_source,
            "priced_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "cost_config": {k: merged_costs.get(k) for k in COST_FIELDS if k in merged_costs},
            "warnings": warnings,
            **plan,
        },
        200,
    )

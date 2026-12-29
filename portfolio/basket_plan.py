"""
The orders that move a basket's current holdings to its target weights.

Two modes, both selling every holding the target version no longer has:

- ``rebalance`` resets every holding to its target weight: overweight holdings
  are trimmed, underweight ones topped up, out of the whole value of the basket
  plus any cash added (or less any withdrawn).
- ``repair`` leaves overweight holdings alone. It buys what is missing or short
  of target with the cash available, which is the cash given plus what the
  dropped holdings sell for. Use it to finish a rebalance that only partly
  went through, or to put a dropped stock's money back to work.

Quantities are whole shares and never cost more than the cash there is once
estimated charges are paid. Sells come first in the order list because the
buys are sized on their proceeds.

Pure: every input is an argument, including the charges estimate, so the
same plan comes out for the same inputs and it can be tested without a broker.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

_EPSILON = 1e-9
#: Charges change with the plan, and the plan with the charges. They settle
#: within two or three passes; this only bounds a pathological schedule.
_MAX_PASSES = 8

MODES = ("rebalance", "repair")

ChargesFn = Callable[[float, float, int], dict[str, float]]


class PlanError(ValueError):
    """Inputs that cannot produce a plan; the message is written for a trader."""


def _floor_shares(value: float, price: float) -> int:
    return max(math.floor(value / price + _EPSILON), 0)


def _weights(targets: list[dict[str, Any]]) -> dict[str, float]:
    total = sum(float(t["weight"]) for t in targets)
    return {t["symbol"]: float(t["weight"]) / total for t in targets}


def plan_rebalance(
    targets: list[dict[str, Any]],
    holdings: dict[str, dict[str, Any]],
    prices: dict[str, float],
    *,
    mode: str = "rebalance",
    cash: float = 0.0,
    pending: dict[str, int] | None = None,
    charges: ChargesFn | None = None,
    drift_band: float = 0.0,
    min_trade_value: float = 0.0,
) -> dict[str, Any]:
    """Plan the orders for one basket.

    Args:
        targets: ``[{"symbol", "exchange", "weight"}]`` from the basket version.
        holdings: ``{symbol: {"exchange", "quantity"}}`` the basket holds now.
        prices: ``{symbol: price}`` for every target and held symbol.
        mode: ``rebalance`` or ``repair``.
        cash: money available besides the holdings. Negative withdraws that
            much, and only ``rebalance`` can raise it.
        pending: ``{symbol: signed quantity}`` of orders already placed and not
            yet filled, buys positive. They count as done, so a rerun does not
            order the same shares twice.
        charges: ``(buy_value, sell_value, orders) -> breakdown with "total"``.
        drift_band: percentage points. A holding this close to its target
            weight is not traded.
        min_trade_value: an order worth less than this is skipped. Selling a
            dropped holding is never skipped.

    Raises:
        PlanError: the inputs cannot produce a plan.
    """
    if mode not in MODES:
        raise PlanError(f"Unknown mode '{mode}'. Use 'rebalance' or 'repair'.")
    if not targets:
        raise PlanError("This basket version holds nothing.")
    if mode == "repair" and cash < 0:
        raise PlanError("Repair does not sell holdings to raise cash. Use rebalance to withdraw.")

    pending = pending or {}
    charges = charges or (lambda _b, _s, _o: {"total": 0.0})
    weights = _weights(targets)
    target_exchange = {t["symbol"]: t["exchange"] for t in targets}

    symbols = list(target_exchange)
    for symbol in sorted(set(holdings) | set(pending)):
        if symbol not in target_exchange:
            symbols.append(symbol)

    missing = [s for s in symbols if not (prices.get(s) or 0) > 0]
    if missing:
        raise PlanError("No price for " + ", ".join(missing) + ".")

    held = {s: int((holdings.get(s) or {}).get("quantity") or 0) for s in symbols}
    current = {s: max(held[s] + int(pending.get(s, 0)), 0) for s in symbols}
    holdings_value = sum(current[s] * prices[s] for s in symbols)
    total_value = holdings_value + cash
    if total_value <= _EPSILON:
        raise PlanError("There is nothing to rebalance: the basket and the cash add up to zero.")

    dropped = [s for s in symbols if s not in weights]
    dropped_sells = {s: current[s] for s in dropped if current[s] > 0}
    dropped_value = sum(q * prices[s] for s, q in dropped_sells.items())

    skipped: dict[str, str] = {}

    def trade_allowed(symbol: str, delta: int) -> bool:
        current_weight = current[symbol] * prices[symbol] / total_value * 100.0
        if drift_band > 0 and abs(current_weight - weights[symbol] * 100.0) < drift_band:
            skipped[symbol] = "within_drift_band"
            return False
        if abs(delta) * prices[symbol] < min_trade_value:
            skipped[symbol] = "below_min_trade_value"
            return False
        return True

    def rebalance_deltas(investable: float) -> dict[str, int]:
        deltas = {}
        for symbol in weights:
            want = _floor_shares(investable * weights[symbol], prices[symbol])
            delta = want - current[symbol]
            if delta and trade_allowed(symbol, delta):
                deltas[symbol] = delta
        return deltas

    def repair_deltas(available: float) -> dict[str, int]:
        short = {}
        for symbol in weights:
            want = _floor_shares(total_value * weights[symbol], prices[symbol])
            if want > current[symbol]:
                short[symbol] = want - current[symbol]
        need = sum(q * prices[s] for s, q in short.items())
        if need > available + _EPSILON:
            # Not enough for every shortfall: share what there is in
            # proportion to each one, never past it.
            scale = max(available, 0.0) / need if need > 0 else 0.0
            short = {
                s: min(q, _floor_shares(q * prices[s] * scale, prices[s])) for s, q in short.items()
            }
        return {s: q for s, q in short.items() if q and trade_allowed(s, q)}

    def costed(deltas: dict[str, int]) -> tuple[dict[str, int], dict[str, float], float]:
        orders = dict(deltas)
        orders.update({s: -q for s, q in dropped_sells.items()})
        buy = sum(q * prices[s] for s, q in orders.items() if q > 0)
        sell = sum(-q * prices[s] for s, q in orders.items() if q < 0)
        breakdown = charges(buy, sell, sum(1 for q in orders.values() if q))
        return orders, breakdown, cash + sell - buy - breakdown["total"]

    budget = total_value if mode == "rebalance" else cash + dropped_value
    for _ in range(_MAX_PASSES):
        skipped.clear()
        deltas = rebalance_deltas(budget) if mode == "rebalance" else repair_deltas(budget)
        orders, breakdown, cash_after = costed(deltas)
        if cash_after >= -_EPSILON:
            break
        budget += cash_after  # short by -cash_after: shrink the budget by that much
    else:
        orders, breakdown, cash_after = costed(deltas)

    # Rounding can still leave the plan a little short. Drop single buy shares,
    # most overweight-after first, until it is paid for.
    while cash_after < -_EPSILON:
        buys = [s for s, q in orders.items() if q > 0]
        if not buys:
            raise PlanError(
                "The cash and sale proceeds do not cover the charges on these orders. "
                "Add cash or lower the charges."
            )
        after_value = total_value - breakdown["total"]
        excess = {s: (current[s] + orders[s]) * prices[s] / after_value - weights[s] for s in buys}
        trim = max(buys, key=excess.__getitem__)
        orders[trim] -= 1
        if orders[trim] == 0:
            del orders[trim]
        deltas = {s: q for s, q in orders.items() if s not in dropped_sells}
        orders, breakdown, cash_after = costed(deltas)

    return _result(
        symbols=symbols,
        weights=weights,
        target_exchange=target_exchange,
        holdings=holdings,
        held=held,
        current=current,
        pending=pending,
        prices=prices,
        orders=orders,
        breakdown=breakdown,
        cash=cash,
        cash_after=cash_after,
        holdings_value=holdings_value,
        mode=mode,
        skipped=skipped,
    )


def _result(
    *,
    symbols,
    weights,
    target_exchange,
    holdings,
    held,
    current,
    pending,
    prices,
    orders,
    breakdown,
    cash,
    cash_after,
    holdings_value,
    mode,
    skipped,
) -> dict[str, Any]:
    after_value = sum((current[s] + orders.get(s, 0)) * prices[s] for s in symbols)
    before_value = holdings_value

    def exchange_of(symbol: str) -> str:
        if symbol in target_exchange and orders.get(symbol, 0) >= 0:
            return target_exchange[symbol]
        return (holdings.get(symbol) or {}).get("exchange") or target_exchange.get(symbol, "NSE")

    rows = []
    for symbol in symbols:
        delta = orders.get(symbol, 0)
        after = current[symbol] + delta
        if symbol not in weights:
            status = "dropped"
        elif current[symbol] == 0:
            status = "new"
        else:
            status = "held"
        rows.append(
            {
                "symbol": symbol,
                "exchange": exchange_of(symbol),
                "status": status,
                "price": round(prices[symbol], 2),
                "held_quantity": held[symbol],
                "pending_quantity": int(pending.get(symbol, 0)),
                "current_weight": _pct(current[symbol] * prices[symbol], before_value),
                "target_weight": round(weights.get(symbol, 0.0) * 100.0, 4),
                "order_quantity": delta,
                "quantity_after": after,
                "weight_after": _pct(after * prices[symbol], after_value),
                "skipped": skipped.get(symbol),
            }
        )

    def reason(symbol: str, delta: int) -> str:
        if symbol not in weights:
            return "dropped"
        if current[symbol] == 0:
            return "new"
        return "underweight" if delta > 0 else "overweight"

    order_list = [
        {
            "symbol": symbol,
            "exchange": exchange_of(symbol),
            "action": "SELL" if delta < 0 else "BUY",
            "quantity": abs(delta),
            "price": round(prices[symbol], 2),
            "value": round(abs(delta) * prices[symbol], 2),
            "product": "CNC",
            "pricetype": "MARKET",
            "reason": reason(symbol, delta),
        }
        for symbol, delta in orders.items()
        if delta
    ]
    order_list.sort(key=lambda o: (o["action"] != "SELL", o["symbol"]))

    buy_value = sum(o["value"] for o in order_list if o["action"] == "BUY")
    sell_value = sum(o["value"] for o in order_list if o["action"] == "SELL")
    return {
        "mode": mode,
        "summary": {
            "holdings_value": round(before_value, 2),
            "cash": round(cash, 2),
            "sell_value": round(sell_value, 2),
            "buy_value": round(buy_value, 2),
            "estimated_charges": round(breakdown["total"], 2),
            "cash_after": round(max(cash_after, 0.0), 2),
            "holdings_value_after": round(after_value, 2),
        },
        "charges": {k: round(v, 2) for k, v in breakdown.items() if k != "orders"},
        "orders": order_list,
        "holdings": rows,
    }


def _pct(value: float, total: float) -> float:
    return round(value / total * 100.0, 4) if total > _EPSILON else 0.0

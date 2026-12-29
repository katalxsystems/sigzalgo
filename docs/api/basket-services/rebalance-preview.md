# Basket Rebalance Preview

The orders that take a basket from what it holds to its target version. **Nothing is placed.** Execute the orders wherever you choose, then record the fills in the [ledger](./ledger.md).

```http
POST http://127.0.0.1:5000/api/v1/basket/rebalance/preview
```

## Modes

Both modes sell every holding the target version no longer has.

| Mode | What it does |
|---|---|
| `rebalance` | Resets every holding to its target weight: trims overweight holdings and tops up underweight ones, using the basket's whole value plus `cash` |
| `repair` | Leaves overweight holdings alone. Buys what is missing or short of target with `cash` plus what the dropped holdings sell for. Use it to finish a rebalance that only partly went through, or to put a dropped stock's money back to work |

In `repair`, if the money does not cover every shortfall, each holding gets the same fraction of its shortfall.

## Every input can come from you

| Input | Default | To supply it yourself |
|---|---|---|
| Holdings | The basket's ledger | `holdings`: `[{"symbol", "exchange", "quantity"}]` |
| Open orders | None | `open_orders`: `[{"symbol", "exchange", "side", "quantity"}]` |
| Prices | Live last traded price from your broker | `prices`: `[{"symbol", "price"}]`; only the missing ones are fetched |
| Charges | The basket's saved cost settings | `cost_config`: any of the fields below |

- **Holdings:** sending `holdings` replaces the ledger for this preview.
- **Open orders:** these are placed but not yet filled, and they count as done, so running the preview again does not order the same shares twice. Send only the unfilled quantity.
- **Prices:** when you send every price, the broker does not need to be logged in.

`cost_config` fields:

| Field | Description |
|---|---|
| `cost_model` | `indian_equity` (itemised STT, stamp duty, exchange and SEBI fees, brokerage, GST) or `flat_bps` |
| `charges` | Per-line overrides, e.g. `{"brokerage": {"flat": 20}, "stt": {"rate": 0.001}}`. Lines: `brokerage`, `stt`, `exchange_txn`, `sebi`, `stamp_duty`. Each takes `rate`, `flat` or `cap` |
| `gst_rate` | GST on brokerage and fees, e.g. `0.18` |
| `brokerage_pct`, `cost_exchange`, `cost_bps`, `slippage` | As in the basket's own settings |

## Request

```bash
curl -X POST http://127.0.0.1:5000/api/v1/basket/rebalance/preview \
  -H "Content-Type: application/json" \
  -d '{
    "apikey": "YOUR_OPENALGO_API_KEY",
    "basket_id": 7,
    "mode": "rebalance",
    "cash": 25000,
    "open_orders": [{"symbol": "TCS", "side": "BUY", "quantity": 2}],
    "prices": [{"symbol": "INFY", "price": 1502.5}],
    "cost_config": {"charges": {"brokerage": {"flat": 20}}},
    "drift_band": 1.0,
    "min_trade_value": 1000
  }'
```

| Parameter | Required | Default | Description |
|---|---|---|---|
| `apikey`, `basket_id` | Yes | - | |
| `mode` | No | `rebalance` | `rebalance` or `repair` |
| `version_number` | No | latest | Target version |
| `cash` | No | `0` | Money to add. Negative withdraws that much; only `rebalance` can withdraw |
| `holdings`, `open_orders`, `prices`, `cost_config` | No | see above | |
| `drift_band` | No | `0` | Percentage points. A holding this close to its target weight is not traded |
| `min_trade_value` | No | `0` | Orders worth less are skipped. Selling a dropped holding is never skipped |

## Response

```json
{
  "status": "success",
  "basket_id": 7,
  "name": "Core",
  "version_number": 3,
  "mode": "rebalance",
  "holdings_source": "ledger",
  "price_source": {"INFY": "request", "TCS": "ltp", "SBIN": "ltp", "ITC": "ltp"},
  "warnings": [],
  "summary": {
    "holdings_value": 150210.0,
    "cash": 25000.0,
    "sell_value": 8420.0,
    "buy_value": 33180.0,
    "estimated_charges": 61.3,
    "cash_after": 178.7,
    "holdings_value_after": 174970.0
  },
  "charges": {"brokerage": 0.0, "stt": 41.6, "exchange_txn": 1.28, "sebi": 0.04, "stamp_duty": 4.98, "tax": 0.24, "slippage": 0.0, "total": 61.3},
  "orders": [
    {"symbol": "ITC", "exchange": "NSE", "action": "SELL", "quantity": 20, "price": 421.0, "value": 8420.0, "product": "CNC", "pricetype": "MARKET", "reason": "dropped"},
    {"symbol": "INFY", "exchange": "NSE", "action": "BUY", "quantity": 12, "price": 1502.5, "value": 18030.0, "product": "CNC", "pricetype": "MARKET", "reason": "underweight"}
  ],
  "holdings": [
    {"symbol": "INFY", "exchange": "NSE", "status": "held", "price": 1502.5, "held_quantity": 40, "pending_quantity": 0,
     "current_weight": 40.01, "target_weight": 45.0, "order_quantity": 12, "quantity_after": 52, "weight_after": 44.65, "skipped": null}
  ]
}
```

- **`orders`** lists sells first: the buys are sized on the sale proceeds, so place the sells and let them fill before buying. The fields match [basket order](../order-management/basketorder.md), but basket order places buys before sells.
- **`reason`** is `dropped` (not in the target version), `new`, `underweight` or `overweight`.
- **`skipped`** on a holding is `within_drift_band` or `below_min_trade_value`.
- **Quantities** are whole shares, and `buy_value + estimated_charges` never exceeds `cash + sell_value`.
- **`warnings`** says when the basket has no recorded trades, so the plan treats it as holding nothing.

## After executing

Record each fill with [ledger/record](./ledger.md), using an `external_id` per fill. If some orders did not fill, run the preview again in `repair` mode. It works from what the ledger now says, and from any orders still open that you send.

## Errors

| HTTP | When |
|---|---|
| 400 | A field is invalid, or the charges settings cannot be used |
| 403 | Invalid API key, or the broker is not logged in and some prices were not sent |
| 404 | Basket or version not found, or not yours |
| 422 | The plan is impossible: no price for a symbol, nothing to rebalance, a withdrawal in `repair` mode, or charges larger than the money available |
| 502 | The broker did not return prices; try again |

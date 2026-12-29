# Basket Ledger

The trades made for a basket. A basket's holdings are what its recorded trades add up to, not what the demat account holds, because the account also holds shares bought outside the basket or for other baskets.

Record every fill made for the basket, wherever the order was placed: through OpenAlgo, another platform, or by hand. [Rebalance preview](./rebalance-preview.md) reads these holdings by default.

All three endpoints are `POST`. A basket that is not yours returns 404.

| Path | Purpose |
|---|---|
| `/api/v1/basket/ledger/record` | Add trades |
| `/api/v1/basket/ledger/get` | Trades and the holdings they add up to |
| `/api/v1/basket/ledger/delete` | Remove a trade recorded in error |

## Record trades

```bash
curl -X POST http://127.0.0.1:5000/api/v1/basket/ledger/record \
  -H "Content-Type: application/json" \
  -d '{
    "apikey": "YOUR_OPENALGO_API_KEY",
    "basket_id": 7,
    "entries": [
      {"symbol": "INFY", "exchange": "NSE", "side": "BUY", "quantity": 33, "price": 1498.2,
       "charges": 52.1, "trade_date": "2026-12-29", "external_id": "fill-8812", "order_id": "2512290001"},
      {"symbol": "TCS", "side": "BUY", "quantity": 10, "price": 3002.0, "external_id": "fill-8813"}
    ]
  }'
```

| Entry field | Required | Default | Description |
|---|---|---|---|
| `symbol` | Yes | - | OpenAlgo symbol |
| `exchange` | No | `NSE` | `NSE` or `BSE` |
| `side` | Yes | - | `BUY` or `SELL` |
| `quantity` | Yes | - | Shares filled, a whole number above zero |
| `price` | Yes | - | Average fill price |
| `charges` | No | `0` | Everything paid on the trade: brokerage, STT, fees, GST, stamp duty |
| `trade_date` | No | today | `YYYY-MM-DD`. Cannot be in the future |
| `external_id` | No | - | Your own id for this fill. Recording the same id again is skipped and listed under `duplicates`, so retrying is safe |
| `order_id` | No | - | The broker's order id, kept for reference |
| `source` | No | `external` | `openalgo`, `external`, `opening` or `adjustment` |
| `note` | No | - | Free text |

Up to 500 entries per call. **Either all are recorded or none are.** The call is refused with 409, recording nothing, if any entry would sell more than the basket holds at that point, counting trades in date order.

**Shares held before the ledger existed:** record them once as `BUY` entries with `source: "opening"` at their average buy price.

**A partly filled order:** record the filled part here, and send the unfilled part as an open order to the preview.

## Holdings and history

```bash
curl -X POST http://127.0.0.1:5000/api/v1/basket/ledger/get \
  -H "Content-Type: application/json" \
  -d '{"apikey": "YOUR_OPENALGO_API_KEY", "basket_id": 7}'
```

```json
{
  "status": "success",
  "basket_id": 7,
  "positions": [
    {"symbol": "INFY", "exchange": "NSE", "quantity": 33, "average_price": 1499.7788, "invested": 49492.7, "realised_pnl": 0.0}
  ],
  "closed": [{"symbol": "SBIN", "realised_pnl": 1820.5}],
  "realised_pnl": 1820.5,
  "entries": [{"id": 41, "trade_date": "2026-12-29", "symbol": "INFY", "side": "BUY", "quantity": 33, "price": 1498.2, "charges": 52.1, "external_id": "fill-8812", "source": "external", "...": "..."}]
}
```

- A holding is keyed by symbol, so shares bought on NSE and sold on BSE are one holding.
- Buy charges are part of the average price.
- A sale is costed at the average price, and its charges reduce `realised_pnl`.
- `closed` lists symbols sold out completely.

## Remove a trade

```bash
curl -X POST http://127.0.0.1:5000/api/v1/basket/ledger/delete \
  -H "Content-Type: application/json" \
  -d '{"apikey": "YOUR_OPENALGO_API_KEY", "basket_id": 7, "entry_id": 41}'
```

Refused with 409 if the remaining trades would sell more than they hold, for example removing a buy that a later sell depends on. Remove the sell first.

## Errors

| HTTP | When |
|---|---|
| 400 | A field is missing or invalid, or a trade date is in the future |
| 403 | Invalid API key |
| 404 | Basket, or trade, not found |
| 409 | The trades would sell more than the basket holds |

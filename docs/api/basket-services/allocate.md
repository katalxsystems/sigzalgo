# Basket Allocate

Works out how many shares of each holding in a saved basket a given amount buys, split by the basket's target weights at live prices. Nothing is ordered: the response is a plan you can review, or pass to [basket order](../order-management/basketorder.md).

## Endpoint URL

```http
Local Host   :  POST http://127.0.0.1:5000/api/v1/basket/allocate
Ngrok Domain :  POST https://<your-ngrok-domain>.ngrok-free.app/api/v1/basket/allocate
Custom Domain:  POST https://<your-custom-domain>/api/v1/basket/allocate
```

## Request Body

```json
{
  "apikey": "<your_app_apikey>",
  "basket_id": 7,
  "amount": 100000
}
```

| Parameter | Required | Default | Description |
|---|---|---|---|
| `apikey` | Yes | - | Your OpenAlgo API key |
| `basket_id` | Yes | - | The basket to allocate |
| `amount` | Yes | - | Amount to invest, in rupees. Must be above zero |
| `version_number` | No | latest | A basket version other than the latest |
| `fill_leftover` | No | `false` | Spend the cash left after rounding on one more share of holdings that are well below target (see below) |

## How quantities are worked out

1. Each holding's target is `amount x weight / total weight`. Weights can be percentages or fractions; only their ratio matters.
2. The quantity is the target divided by the last traded price, **rounded down** to whole shares. The total never exceeds `amount`.
3. What rounding leaves is returned as `cash_left`.
4. With `fill_leftover: true`, the leftover cash buys **at most one more share** of a holding, starting with the holding furthest below its target. A share is added only when the holding is more than half a share short of target; past that, the extra share would overshoot by more than it closes. It stops when the cash runs out. The total still never exceeds `amount`.

Prices are last traded prices from the broker session behind the API key, so the broker must be logged in. Baskets are NSE/BSE cash equity, so one share is the smallest quantity.

## Sample Response

```json
{
  "status": "success",
  "basket_id": 7,
  "name": "Core",
  "version_number": 2,
  "effective_date": "2026-06-01",
  "price_type": "ltp",
  "priced_at": "2026-12-29T11:42:05+05:30",
  "fill_leftover": false,
  "amount": 100000.0,
  "invested": 99500.0,
  "cash_left": 500.0,
  "holdings": [
    {"symbol": "INFY", "exchange": "NSE", "target_weight": 50.0, "price": 1500.0, "quantity": 33, "value": 49500.0, "actual_weight": 49.7487},
    {"symbol": "TCS", "exchange": "NSE", "target_weight": 30.0, "price": 3000.0, "quantity": 10, "value": 30000.0, "actual_weight": 30.1508},
    {"symbol": "SBIN", "exchange": "BSE", "target_weight": 20.0, "price": 800.0, "quantity": 25, "value": 20000.0, "actual_weight": 20.1005}
  ],
  "not_affordable": []
}
```

| Field | Description |
|---|---|
| `invested` | Total of `quantity x price` across holdings |
| `cash_left` | `amount - invested` |
| `target_weight` / `actual_weight` | Weight asked for, and the weight the whole-share quantities actually give, in percent |
| `not_affordable` | Holdings that got zero shares because their share of the amount is below one share's price. Increase the amount to include them |

## Errors

| HTTP | When |
|---|---|
| 400 | A field is missing or invalid, for example `amount` is zero or negative |
| 403 | Invalid API key, or the broker is not logged in (no live prices) |
| 404 | The basket or version does not exist, or belongs to someone else |
| 422 | The version holds nothing, or a live price is missing for some holdings; `symbols` lists them |
| 502 | The broker did not return prices; try again |

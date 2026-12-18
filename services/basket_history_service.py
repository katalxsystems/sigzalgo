# services/basket_history_service.py
"""Make sure Historify holds the daily bars a basket's performance needs.

Performance is always calculated from Historify. This fills what is missing
first: it compares the stored bars with the basket's window, downloads only the
missing part from the broker, and stores it. The next run reads it locally.

Only completed sessions are fetched. A daily bar taken while the market is open
is a partial one, and an incremental download never revisits a stored day, so
it would stay wrong.
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta

import pytz
from cachetools import TTLCache

from utils.logging import get_logger

logger = get_logger(__name__)

INTERVAL = "D"
IST = pytz.timezone("Asia/Kolkata")

#: From this hour (IST) today's daily bar is taken as final.
SESSION_FINAL_HOUR = 18

#: The caller is a web request, and the CMS gives up after 90 seconds. What does
#: not fit is left to the background sync.
FETCH_BUDGET_SECONDS = 45

#: Ranges the broker has already answered, so a holiday or a share listed after
#: the basket started is not asked for again on every view.
_answered: TTLCache = TTLCache(maxsize=4096, ttl=6 * 3600)


def last_completed_day(now: datetime | None = None) -> date:
    """The latest weekday whose daily bar is final."""
    now = now or datetime.now(IST)
    day = now.date()
    if now.hour < SESSION_FINAL_HOUR:
        day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def _stored_ranges(pairs: list[tuple[str, str]]) -> dict[tuple[str, str], tuple[date, date]]:
    from database.historify_db import get_connection
    from portfolio.data import SESSION_SQL

    where = " or ".join("(symbol = ? and exchange = ?)" for _ in pairs)
    params: list[object] = [INTERVAL]
    for pair in pairs:
        params.extend(pair)
    with get_connection() as conn:
        rows = conn.execute(
            f"select symbol, exchange, min({SESSION_SQL}), max({SESSION_SQL}) "
            f"from market_data where interval = ? and ({where}) group by symbol, exchange",
            params,
        ).fetchall()
    return {(r[0], r[1]): (r[2], r[3]) for r in rows}


def _missing_ranges(
    stored: tuple[date, date] | None, start: date, end: date
) -> list[tuple[date, date]]:
    """The parts of start..end outside the stored range."""
    if stored is None:
        return [(start, end)]
    first, last = stored
    gaps = []
    if start < first:
        gaps.append((start, min(end, first - timedelta(days=1))))
    if end > last:
        # From the last stored day, not the one after: it may have been stored
        # mid-session, and fetching it again replaces it.
        gaps.append((max(start, last), end))
    return gaps


def weekdays(start: date, end: date) -> int:
    """Weekdays from start to end, counting no further than one week."""
    span = range(min((end - start).days + 1, 7))
    return sum((start + timedelta(days=i)).weekday() < 5 for i in span)


def _connected_api_key(api_key: str | None) -> str | None:
    """The caller's key if its broker is connected, else the one Historify uses."""
    from database.auth_db import get_auth_token_broker
    from services.basket_watchlist_sync_service import _api_key

    for candidate in dict.fromkeys((api_key, _api_key())):
        if candidate and get_auth_token_broker(candidate)[0]:
            return candidate
    return None


def ensure_daily_history(
    symbols: list[tuple[str, str]], start: date, end: date, api_key: str | None = None
) -> list[str]:
    """Download and store whatever ``symbols`` lack between start and end.

    Returns the symbols that still have no bars in that window. Never raises for a
    broker problem: stored history is still worth calculating from.
    """
    from services.historify_service import download_data

    end = min(end, last_completed_day())
    pairs = list(dict.fromkeys((s.upper(), e.upper()) for s, e in symbols))
    if not pairs or end < start:
        return []

    stored = _stored_ranges(pairs)
    todo = [
        (pair, gap)
        for pair in pairs
        for gap in _missing_ranges(stored.get(pair), start, end)
        if weekdays(*gap) and (pair, gap) not in _answered
    ]
    if todo:
        # Scripts with nothing stored first: without them there is no result.
        todo.sort(key=lambda item: item[0] in stored)
        key = _connected_api_key(api_key)
        if key is None:
            logger.warning(
                f"Basket history: {len(todo)} range(s) missing and no broker is connected"
            )
        else:
            deadline = time.monotonic() + FETCH_BUDGET_SECONDS
            saved = 0
            for done, (pair, gap) in enumerate(todo):
                if time.monotonic() > deadline:
                    logger.warning(
                        f"Basket history: {len(todo) - done} range(s) left for the background sync"
                    )
                    break
                ok, response, _status = download_data(
                    symbol=pair[0],
                    exchange=pair[1],
                    interval=INTERVAL,
                    start_date=gap[0].isoformat(),
                    end_date=gap[1].isoformat(),
                    api_key=key,
                )
                if ok:
                    _answered[(pair, gap)] = True
                    saved += response.get("records", 0)
                else:
                    logger.warning(
                        f"Basket history: {pair[1]}:{pair[0]} not downloaded: "
                        f"{response.get('message')}"
                    )
            logger.info(f"Basket history: stored {saved} bar(s) for {len(todo)} missing range(s)")
            if saved:
                stored = _stored_ranges(pairs)

    def covered(pair):
        return pair in stored and stored[pair][0] <= end and stored[pair][1] >= start

    return [pair[0] for pair in pairs if not covered(pair)]

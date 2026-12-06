"""Accept a broker's own symbol name where an OpenAlgo symbol is expected.

The CMS builds option symbols from Angel One's instrument file, so Flow nodes
receive Angel's names (``SENSEX26D0384000CE``, year + month code + day) instead
of OpenAlgo's (``SENSEX03DEC2684000CE``). Every lookup keys on the OpenAlgo
symbol, so the contract - which exists - was reported as "not found".

``resolve_symbol`` maps such a name to the OpenAlgo symbol through each
master contract's ``brsymbol`` column. It searches every broker held on this
instance, not just the one serving the request: the name may come from Angel
while the workflow's account is on another broker, and the OpenAlgo symbol is
the same everywhere. It never guesses: a name that maps to more than one
OpenAlgo symbol is left unresolved.
"""

from __future__ import annotations

from cachetools import TTLCache

from utils.logging import get_logger

logger = get_logger(__name__)

# (name, exchange) -> OpenAlgo symbol, or "" for "no broker knows this name".
# Bounded: the key space is whatever callers send. An hour is well inside a
# master contract's daily lifetime.
_ALIASES: TTLCache = TTLCache(maxsize=4096, ttl=3600)


def _lookup_across_brokers(name: str, exchange: str) -> str:
    from database.symbol import SymToken, db_session

    try:
        rows = (
            db_session.query(SymToken.symbol)
            .filter(SymToken.brsymbol == name, SymToken.exchange == exchange)
            .execution_options(all_brokers=True)
            .distinct()
            .limit(2)
            .all()
        )
    finally:
        db_session.remove()
    return rows[0][0] if len(rows) == 1 else ""


def resolve_symbol(symbol: str, exchange: str) -> str | None:
    """The OpenAlgo symbol for ``symbol``, if it is a broker's own name for it.

    Returns None when ``symbol`` is not a known broker name (or is ambiguous).
    Callers try it only after the symbol failed to resolve as given, so an
    OpenAlgo symbol never reaches this.
    """
    if not symbol or not exchange:
        return None
    key = (symbol.strip().upper(), exchange.strip().upper())
    cached = _ALIASES.get(key)
    if cached is None:
        try:
            cached = _lookup_across_brokers(*key)
        except Exception:
            logger.exception("Broker symbol lookup failed")
            return None
        _ALIASES[key] = cached
    return cached or None


def canonical_symbol(symbol: str, exchange: str) -> str:
    """``symbol`` as the current broker's master contract knows it.

    Unchanged when it is already valid, or when no broker name matches;
    the caller's own "not found" check then reports it as before.
    """
    from database.token_db import get_token

    exchange_upper = (exchange or "").upper()
    if not symbol or get_token(symbol, exchange_upper) is not None:
        return symbol
    alias = resolve_symbol(symbol, exchange_upper)
    if alias and alias != symbol and get_token(alias, exchange_upper) is not None:
        logger.info(f"Using OpenAlgo symbol {alias} for broker symbol {symbol} ({exchange_upper})")
        return alias
    return symbol


def clear_aliases() -> None:
    """Forget cached mappings (after a master contract download)."""
    _ALIASES.clear()

# database/basket_db.py
"""
Persistence for saved Portfolio Baskets.

A basket is a named, versioned allocation: the initial composition is version
1, and each manual rebalance a user records -- add a stock, drop one, reweight
-- becomes a new version with its own effective date. Unlike the stateless
Portfolio Backtester (one POST, one analysis, nothing kept), a basket is meant
to be revisited and built up over months, so it lives here rather than in the
browser.

Mirrors database/watchlist_db.py:
- SQLite via database.engine_factory.create_db_engine() (NullPool, project-wide
  pooling policy -- see CLAUDE.md)
- Rows scoped by ``user_id``, the *platform* username (Auth.owner_username),
  not a broker account_id -- a basket is shared across every broker account
  the user owns, the same way a watchlist is.
"""

import json
import threading
from datetime import date, datetime

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import relationship, scoped_session, sessionmaker

from database.engine_factory import create_db_engine
from utils.logging import get_logger

logger = get_logger(__name__)

engine = create_db_engine()
db_session = scoped_session(sessionmaker(autocommit=False, autoflush=False, bind=engine))
Base = declarative_base()
Base.query = db_session.query_property()

#: A basket is a deliberate allocation, not a symbol dump -- same reasoning as
#: MAX_SYMBOLS in services/portfolio_service.py, which this cap matches.
MAX_SYMBOLS_PER_VERSION = 50

#: Per platform user. Sized for an integration account (e.g. the Signalz CMS's
#: shared key) that holds baskets on behalf of many advisers, not just one
#: person's strategies.
MAX_BASKETS_PER_USER = 500

#: A basket rebalanced weekly for four years is still under this.
MAX_VERSIONS_PER_BASKET = 200

_EPSILON = 1e-9


class PortfolioBasket(Base):
    """One named, saved basket."""

    __tablename__ = "portfolio_basket"

    id = Column(Integer, primary_key=True)
    user_id = Column(String(80), nullable=False, index=True)
    name = Column(String(120), nullable=False)
    benchmark = Column(String(40), nullable=True)
    benchmark_exchange = Column(String(20), nullable=True)
    initial_capital = Column(Float, nullable=False, default=100_000.0)
    #: JSON: cost_model, brokerage_pct, cost_exchange, charges, gst_rate,
    #: cost_bps, slippage -- the same override shape PortfolioBacktestSchema
    #: already accepts, kept opaque here so this table does not need a column
    #: for every field the cost model ever grows.
    cost_config_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    versions = relationship(
        "PortfolioBasketVersion",
        back_populates="basket",
        cascade="all, delete-orphan",
        order_by="PortfolioBasketVersion.version_number",
    )
    # Never read through this; it exists so deleting a basket deletes its
    # ledger, as it does its versions, without relying on SQLite enforcing
    # the foreign key.
    ledger_entries = relationship(
        "PortfolioBasketLedgerEntry",
        back_populates="basket",
        cascade="all, delete-orphan",
    )

    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_basket_user_name"),)


class PortfolioBasketVersion(Base):
    """One rebalance: the basket's composition from ``effective_date`` on."""

    __tablename__ = "portfolio_basket_version"

    id = Column(Integer, primary_key=True)
    basket_id = Column(
        Integer,
        ForeignKey("portfolio_basket.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_number = Column(Integer, nullable=False)
    effective_date = Column(Date, nullable=False)
    #: JSON list[{"symbol", "exchange", "weight"}] -- symbols held from this
    #: date on. A symbol from the previous version simply absent here has
    #: been sold out entirely; see portfolio.engine.normalise_schedule_weights.
    holdings_json = Column(Text, nullable=False)
    #: JSON {"added": [...], "removed": [...], "reweighted": [{"symbol","from","to"}]},
    #: computed once at write time against the previous version and stored --
    #: not recomputed on every read, and it survives even if an earlier
    #: version is ever pruned.
    change_summary_json = Column(Text, nullable=False, default="{}")
    note = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    basket = relationship("PortfolioBasket", back_populates="versions")

    __table_args__ = (
        UniqueConstraint("basket_id", "version_number", name="uq_basket_version_number"),
    )


class PortfolioBasketLedgerEntry(Base):
    """One trade made for a basket: what the basket actually holds is their sum.

    Broker holdings cover the whole demat account, so they cannot say which
    shares are a basket's. These rows can, wherever the order was placed:
    through OpenAlgo, at another broker, or by hand, and reported here.
    """

    __tablename__ = "portfolio_basket_ledger"

    id = Column(Integer, primary_key=True)
    basket_id = Column(
        Integer,
        ForeignKey("portfolio_basket.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    trade_date = Column(Date, nullable=False)
    symbol = Column(String(64), nullable=False)
    exchange = Column(String(16), nullable=False)
    #: BUY or SELL.
    side = Column(String(4), nullable=False)
    quantity = Column(Integer, nullable=False)
    price = Column(Float, nullable=False)
    #: Everything paid on the trade: brokerage, STT, fees, GST, stamp duty.
    charges = Column(Float, nullable=False, default=0.0)
    #: The caller's own id for this trade, so reporting it twice records it
    #: once. Unique per basket when given.
    external_id = Column(String(100), nullable=True)
    #: The broker's order id, for reference only.
    order_id = Column(String(100), nullable=True)
    #: openalgo, external, opening (holdings brought in) or adjustment.
    source = Column(String(20), nullable=False, default="external")
    note = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    basket = relationship("PortfolioBasket", back_populates="ledger_entries")

    __table_args__ = (
        UniqueConstraint("basket_id", "external_id", name="uq_basket_ledger_external_id"),
    )


LEDGER_SOURCES = ("openalgo", "external", "opening", "adjustment")

#: Per call, so one request cannot hold the write lock for long.
MAX_LEDGER_ENTRIES_PER_CALL = 500

#: Recording checks the whole history, so two calls must not interleave
#: between that check and the commit. Only greenlets (or, on the dev server,
#: request threads) take it, never a real thread under eventlet.
_ledger_lock = threading.Lock()


def init_db():
    """Create the basket tables."""
    from database.db_init_helper import init_db_with_logging

    init_db_with_logging(Base, engine, "Portfolio Basket DB", logger)


def ensure_basket_tables_exists():
    """Alias to match the app.py init pattern."""
    init_db()


def _normalise_holdings(holdings: list[dict]) -> list[dict]:
    """Validate and clean a holdings list into {"symbol","exchange","weight"} dicts."""
    out = []
    for h in holdings or []:
        symbol = str(h.get("symbol", "")).strip().upper()
        if not symbol:
            continue
        exchange = str(h.get("exchange", "NSE")).strip().upper()
        weight = float(h.get("weight", 0) or 0)
        out.append({"symbol": symbol, "exchange": exchange, "weight": weight})
    return out


def _diff_holdings(previous: list[dict], current: list[dict]) -> dict:
    """
    Added / removed / reweighted, comparing two holdings lists by symbol.

    A symbol's weight is compared as given (percentage or fraction, whichever
    the caller used consistently) -- this is a display diff, not a normalised
    one, so it shows the user's own numbers back to them.
    """
    prev_by_symbol = {h["symbol"]: h["weight"] for h in previous}
    curr_by_symbol = {h["symbol"]: h["weight"] for h in current}

    added = sorted(s for s in curr_by_symbol if s not in prev_by_symbol)
    removed = sorted(s for s in prev_by_symbol if s not in curr_by_symbol)
    reweighted = [
        {"symbol": s, "from": prev_by_symbol[s], "to": curr_by_symbol[s]}
        for s in sorted(curr_by_symbol)
        if s in prev_by_symbol and abs(curr_by_symbol[s] - prev_by_symbol[s]) > _EPSILON
    ]
    return {"added": added, "removed": removed, "reweighted": reweighted}


def _serialize_version(version: PortfolioBasketVersion) -> dict:
    try:
        holdings = json.loads(version.holdings_json)
    except json.JSONDecodeError:
        holdings = []
    try:
        change_summary = json.loads(version.change_summary_json)
    except json.JSONDecodeError:
        change_summary = {"added": [], "removed": [], "reweighted": []}
    return {
        "id": version.id,
        "version_number": version.version_number,
        "effective_date": version.effective_date.isoformat(),
        "holdings": holdings,
        "change_summary": change_summary,
        "note": version.note,
        "created_at": version.created_at.isoformat() if version.created_at else None,
    }


def _serialize_basket(basket: PortfolioBasket, *, with_versions: bool = True) -> dict:
    try:
        cost_config = json.loads(basket.cost_config_json)
    except json.JSONDecodeError:
        cost_config = {}
    out = {
        "id": basket.id,
        "name": basket.name,
        "benchmark": basket.benchmark,
        "benchmark_exchange": basket.benchmark_exchange,
        "initial_capital": basket.initial_capital,
        "cost_config": cost_config,
        "version_count": len(basket.versions),
        "created_at": basket.created_at.isoformat() if basket.created_at else None,
        "updated_at": basket.updated_at.isoformat() if basket.updated_at else None,
    }
    if with_versions:
        out["versions"] = [_serialize_version(v) for v in basket.versions]
    else:
        latest = basket.versions[-1] if basket.versions else None
        out["latest_effective_date"] = latest.effective_date.isoformat() if latest else None
    return out


def list_baskets(user_id: str) -> list[dict]:
    """Every basket for a user, newest first, without their full version history."""
    try:
        rows = (
            db_session.query(PortfolioBasket)
            .filter_by(user_id=user_id)
            .order_by(PortfolioBasket.updated_at.desc())
            .all()
        )
        return [_serialize_basket(row, with_versions=False) for row in rows]
    except Exception:
        logger.exception("Could not list baskets for %s", user_id)
        db_session.rollback()
        return []


def get_basket(user_id: str, basket_id: int) -> dict | None:
    """One basket with its full version history, or None if missing/not owned."""
    try:
        basket = db_session.query(PortfolioBasket).filter_by(id=basket_id, user_id=user_id).first()
        return _serialize_basket(basket) if basket else None
    except Exception:
        logger.exception("Could not read basket %s for %s", basket_id, user_id)
        db_session.rollback()
        return None


def create_basket(
    user_id: str,
    name: str,
    holdings: list[dict],
    effective_date: date,
    *,
    benchmark: str | None = None,
    benchmark_exchange: str | None = "NSE_INDEX",
    cost_config: dict | None = None,
    initial_capital: float = 100_000.0,
    note: str | None = None,
) -> dict | None:
    """Create a basket with its first version. None on a taken name, empty
    holdings, or the per-user cap -- the caller turns that into a 409/400."""
    name = (name or "").strip()
    holdings = _normalise_holdings(holdings)[:MAX_SYMBOLS_PER_VERSION]
    if not name or not holdings:
        return None

    try:
        existing = db_session.query(PortfolioBasket).filter_by(user_id=user_id, name=name).first()
        if existing:
            return None

        count = db_session.query(PortfolioBasket).filter_by(user_id=user_id).count()
        if count >= MAX_BASKETS_PER_USER:
            logger.warning("Basket cap reached for %s (%d baskets)", user_id, count)
            return None

        basket = PortfolioBasket(
            user_id=user_id,
            name=name,
            benchmark=(benchmark or None),
            benchmark_exchange=(benchmark_exchange or "NSE_INDEX"),
            initial_capital=float(initial_capital),
            cost_config_json=json.dumps(cost_config or {}),
        )
        db_session.add(basket)
        db_session.flush()  # assign the id the version needs

        version = PortfolioBasketVersion(
            basket_id=basket.id,
            version_number=1,
            effective_date=effective_date,
            holdings_json=json.dumps(holdings),
            change_summary_json=json.dumps(_diff_holdings([], holdings)),
            note=note,
        )
        db_session.add(version)
        db_session.commit()
        return _serialize_basket(basket)
    except Exception:
        logger.exception("Could not create basket %s for %s", name, user_id)
        db_session.rollback()
        return None


def add_version(
    user_id: str,
    basket_id: int,
    holdings: list[dict],
    effective_date: date,
    *,
    note: str | None = None,
) -> dict | None:
    """
    Record a manual rebalance as a new version.

    None when the basket is missing/not owned, holdings are empty, the cap is
    reached, or ``effective_date`` is before the latest version -- manual
    rebalances are a timeline, not a free-form edit. A date equal to the latest
    version's replaces that version's holdings in place (``"amended": True``).
    """
    holdings = _normalise_holdings(holdings)[:MAX_SYMBOLS_PER_VERSION]
    if not holdings:
        return None

    try:
        basket = db_session.query(PortfolioBasket).filter_by(id=basket_id, user_id=user_id).first()
        if not basket:
            return None

        latest = (
            db_session.query(PortfolioBasketVersion)
            .filter_by(basket_id=basket.id)
            .order_by(PortfolioBasketVersion.version_number.desc())
            .first()
        )
        if latest and effective_date == latest.effective_date:
            # A second change on the same day corrects that day's composition:
            # two versions cannot share a date, and refusing it left the CMS's
            # edit silently unsaved (its new symbols never reached Historify).
            before = (
                db_session.query(PortfolioBasketVersion)
                .filter_by(basket_id=basket.id, version_number=latest.version_number - 1)
                .first()
            )
            previous_holdings = json.loads(before.holdings_json) if before else []
            latest.holdings_json = json.dumps(holdings)
            latest.change_summary_json = json.dumps(_diff_holdings(previous_holdings, holdings))
            if note is not None:
                latest.note = note
            basket.updated_at = datetime.utcnow()
            db_session.commit()
            logger.info(
                "Basket %s: updated version %s (%s) in place, same-day rebalance",
                basket_id,
                latest.version_number,
                effective_date,
            )
            return {**_serialize_version(latest), "amended": True}

        if latest and effective_date < latest.effective_date:
            logger.warning(
                "Rebalance date %s is before basket %s's latest version (%s)",
                effective_date,
                basket_id,
                latest.effective_date,
            )
            return None

        # After the same-day case: an in-place update adds no version.
        count = db_session.query(PortfolioBasketVersion).filter_by(basket_id=basket.id).count()
        if count >= MAX_VERSIONS_PER_BASKET:
            logger.warning("Version cap reached for basket %s (%d versions)", basket_id, count)
            return None

        previous_holdings = json.loads(latest.holdings_json) if latest else []
        version = PortfolioBasketVersion(
            basket_id=basket.id,
            version_number=(latest.version_number + 1) if latest else 1,
            effective_date=effective_date,
            holdings_json=json.dumps(holdings),
            change_summary_json=json.dumps(_diff_holdings(previous_holdings, holdings)),
            note=note,
        )
        db_session.add(version)
        basket.updated_at = datetime.utcnow()
        db_session.commit()
        return _serialize_version(version)
    except Exception:
        logger.exception("Could not add a version to basket %s for %s", basket_id, user_id)
        db_session.rollback()
        return None


def update_basket(user_id: str, basket_id: int, **fields) -> dict | None:
    """Rename a basket or change its benchmark/cost/capital settings.

    ``fields`` may include ``name``, ``benchmark``, ``benchmark_exchange``,
    ``cost_config`` (dict, replaces the stored one), ``initial_capital``.
    """
    try:
        basket = db_session.query(PortfolioBasket).filter_by(id=basket_id, user_id=user_id).first()
        if not basket:
            return None

        if "name" in fields:
            name = (fields["name"] or "").strip()
            if not name:
                return None
            clash = (
                db_session.query(PortfolioBasket)
                .filter(
                    PortfolioBasket.user_id == user_id,
                    PortfolioBasket.name == name,
                    PortfolioBasket.id != basket_id,
                )
                .first()
            )
            if clash:
                return None
            basket.name = name

        if "benchmark" in fields:
            basket.benchmark = fields["benchmark"] or None
        if "benchmark_exchange" in fields:
            basket.benchmark_exchange = fields["benchmark_exchange"] or "NSE_INDEX"
        if "cost_config" in fields:
            basket.cost_config_json = json.dumps(fields["cost_config"] or {})
        if "initial_capital" in fields and fields["initial_capital"]:
            basket.initial_capital = float(fields["initial_capital"])

        basket.updated_at = datetime.utcnow()
        db_session.commit()
        return _serialize_basket(basket, with_versions=False)
    except Exception:
        logger.exception("Could not update basket %s for %s", basket_id, user_id)
        db_session.rollback()
        return None


def create_conflict_reason(user_id: str, name: str) -> str:
    """Why create_basket() refused ``name`` for ``user_id``: ``"name_taken"``,
    ``"limit"`` (MAX_BASKETS_PER_USER reached), or ``"unknown"``. Read after
    the fact so create_basket() keeps its plain ``dict | None`` contract."""
    try:
        name = (name or "").strip()
        if name and db_session.query(PortfolioBasket).filter_by(user_id=user_id, name=name).first():
            return "name_taken"
        if (
            db_session.query(PortfolioBasket).filter_by(user_id=user_id).count()
            >= MAX_BASKETS_PER_USER
        ):
            return "limit"
    except Exception:
        logger.exception("Could not work out why basket %s was refused for %s", name, user_id)
        db_session.rollback()
    return "unknown"


def transfer_basket(
    from_user_id: str,
    to_user_id: str,
    basket_id: int,
    *,
    name: str | None = None,
) -> tuple[dict | None, str | None]:
    """Move a basket, with its whole version history, to another platform user.

    Ownership is the single ``user_id`` column, so this keeps the basket's id,
    versions and timestamps. ``name`` optionally renames it on the way, for
    when its current name is already taken in the target account.

    Returns ``(basket, None)`` on success, or ``(None, reason)`` with reason
    ``"not_found"`` (missing, or not owned by ``from_user_id``),
    ``"name_taken"``, ``"limit"`` (target at MAX_BASKETS_PER_USER) or
    ``"error"``. Moving to the current owner is a no-op success.
    """
    try:
        basket = (
            db_session.query(PortfolioBasket).filter_by(id=basket_id, user_id=from_user_id).first()
        )
        if not basket:
            return None, "not_found"

        new_name = (name or "").strip() or basket.name

        if from_user_id == to_user_id:
            if new_name == basket.name:
                return _serialize_basket(basket, with_versions=False), None
            # Same owner, only a rename: the clash check below still applies.

        clash = (
            db_session.query(PortfolioBasket)
            .filter(
                PortfolioBasket.user_id == to_user_id,
                PortfolioBasket.name == new_name,
                PortfolioBasket.id != basket_id,
            )
            .first()
        )
        if clash:
            return None, "name_taken"

        if from_user_id != to_user_id:
            count = db_session.query(PortfolioBasket).filter_by(user_id=to_user_id).count()
            if count >= MAX_BASKETS_PER_USER:
                return None, "limit"

        basket.user_id = to_user_id
        basket.name = new_name
        basket.updated_at = datetime.utcnow()
        db_session.commit()
        logger.info("Basket %s transferred from %s to %s", basket_id, from_user_id, to_user_id)
        return _serialize_basket(basket, with_versions=False), None
    except Exception:
        logger.exception(
            "Could not transfer basket %s from %s to %s", basket_id, from_user_id, to_user_id
        )
        db_session.rollback()
        return None, "error"


def delete_basket(user_id: str, basket_id: int) -> bool:
    """Remove a basket and every version in it."""
    try:
        basket = db_session.query(PortfolioBasket).filter_by(id=basket_id, user_id=user_id).first()
        if not basket:
            return False
        db_session.delete(basket)
        db_session.commit()
        return True
    except Exception:
        logger.exception("Could not delete basket %s for %s", basket_id, user_id)
        db_session.rollback()
        return False


# ---- ledger: the trades made for a basket ----


def _serialize_ledger_entry(entry: PortfolioBasketLedgerEntry) -> dict:
    return {
        "id": entry.id,
        "seq": entry.id,
        "trade_date": entry.trade_date.isoformat(),
        "symbol": entry.symbol,
        "exchange": entry.exchange,
        "side": entry.side,
        "quantity": entry.quantity,
        "price": entry.price,
        "charges": entry.charges or 0.0,
        "external_id": entry.external_id,
        "order_id": entry.order_id,
        "source": entry.source,
        "note": entry.note,
        "created_at": entry.created_at.isoformat() if entry.created_at else None,
    }


def _owned_basket(user_id: str, basket_id: int) -> PortfolioBasket | None:
    return db_session.query(PortfolioBasket).filter_by(id=basket_id, user_id=user_id).first()


def _ledger_entries(basket_id: int) -> list[dict]:
    rows = (
        db_session.query(PortfolioBasketLedgerEntry)
        .filter_by(basket_id=basket_id)
        .order_by(PortfolioBasketLedgerEntry.trade_date, PortfolioBasketLedgerEntry.id)
        .all()
    )
    return [_serialize_ledger_entry(row) for row in rows]


def get_ledger(user_id: str, basket_id: int) -> dict | None:
    """A basket's trades and the holdings they add up to, or None if not owned."""
    from portfolio.ledger import fold_ledger

    try:
        if _owned_basket(user_id, basket_id) is None:
            return None
        entries = _ledger_entries(basket_id)
        return {"entries": entries, **fold_ledger(entries)}
    except Exception:
        logger.exception("Could not read the ledger of basket %s for %s", basket_id, user_id)
        db_session.rollback()
        raise


def record_ledger_entries(
    user_id: str, basket_id: int, entries: list[dict]
) -> tuple[dict | None, str | None]:
    """Add trades to a basket's ledger, all or none.

    ``entries`` are already validated: symbol and exchange upper-case, side
    BUY or SELL, positive whole quantity, positive price, ``trade_date`` a
    date. An entry whose ``external_id`` is already recorded, or repeats one
    earlier in the same call, is skipped and reported, not recorded twice.

    Returns ``(result, None)`` or ``(None, reason)``: ``"not_found"``,
    ``"error"``, or a trader-facing message when an entry would sell more than
    the basket holds at that point.
    """
    from portfolio.ledger import LedgerError, fold_ledger

    with _ledger_lock:
        try:
            if _owned_basket(user_id, basket_id) is None:
                return None, "not_found"

            existing = _ledger_entries(basket_id)
            seen = {e["external_id"] for e in existing if e["external_id"]}
            fresh, duplicates = [], []
            for entry in entries:
                external_id = entry.get("external_id")
                if external_id and external_id in seen:
                    duplicates.append(external_id)
                    continue
                if external_id:
                    seen.add(external_id)
                fresh.append(entry)

            # New rows sort after every recorded one on the same day, as they
            # will once they have ids.
            last = max((e["seq"] for e in existing), default=0)
            trial = existing + [
                {**e, "seq": last + i + 1, "trade_date": e["trade_date"].isoformat()}
                for i, e in enumerate(fresh)
            ]
            try:
                folded = fold_ledger(trial)
            except LedgerError as err:
                return None, str(err)

            rows = [
                PortfolioBasketLedgerEntry(
                    basket_id=basket_id,
                    trade_date=e["trade_date"],
                    symbol=e["symbol"],
                    exchange=e["exchange"],
                    side=e["side"],
                    quantity=e["quantity"],
                    price=e["price"],
                    charges=e.get("charges") or 0.0,
                    external_id=e.get("external_id"),
                    order_id=e.get("order_id"),
                    source=e.get("source") or "external",
                    note=e.get("note"),
                )
                for e in fresh
            ]
            db_session.add_all(rows)
            db_session.commit()
            return {
                "recorded": [_serialize_ledger_entry(r) for r in rows],
                "duplicates": duplicates,
                **folded,
            }, None
        except Exception:
            logger.exception("Could not record ledger entries for basket %s", basket_id)
            db_session.rollback()
            return None, "error"


def delete_ledger_entry(
    user_id: str, basket_id: int, entry_id: int
) -> tuple[dict | None, str | None]:
    """Remove one trade recorded in error.

    Refused when the trades left would sell more than they hold, for example
    removing the buy a later sell depends on. Same return shape as
    ``record_ledger_entries``, with ``"entry_not_found"`` for an unknown id.
    """
    from portfolio.ledger import LedgerError, fold_ledger

    with _ledger_lock:
        try:
            if _owned_basket(user_id, basket_id) is None:
                return None, "not_found"
            row = (
                db_session.query(PortfolioBasketLedgerEntry)
                .filter_by(id=entry_id, basket_id=basket_id)
                .first()
            )
            if row is None:
                return None, "entry_not_found"

            remaining = [e for e in _ledger_entries(basket_id) if e["id"] != entry_id]
            try:
                folded = fold_ledger(remaining)
            except LedgerError as err:
                return None, (
                    f"Removing this trade would leave the basket selling more than it holds. {err}"
                )

            removed = _serialize_ledger_entry(row)
            db_session.delete(row)
            db_session.commit()
            return {"removed": removed, **folded}, None
        except Exception:
            logger.exception("Could not delete ledger entry %s of basket %s", entry_id, basket_id)
            db_session.rollback()
            return None, "error"

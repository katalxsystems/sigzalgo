"""A broker's own symbol name is accepted where an OpenAlgo symbol is expected.

The CMS sent Angel's SENSEX26D0384000CE to a Flow candleScan node and got
"Symbol ... not found" for a contract that exists as SENSEX03DEC2684000CE.
"""

import pytest
from sqlalchemy.orm import scoped_session, sessionmaker

import database.symbol as symbol
import database.symbol_alias as alias
from database.broker_context import broker_scope
from database.engine_factory import create_db_engine

ANGEL = "SENSEX26D0384000CE"
OPENALGO = "SENSEX03DEC2684000CE"


@pytest.fixture
def masters(tmp_path, monkeypatch):
    engine = create_db_engine(f"sqlite:///{tmp_path / 'openalgo.db'}")
    symbol.SymToken.__table__.create(engine)
    session = scoped_session(sessionmaker(bind=engine))
    monkeypatch.setattr(symbol, "db_session", session)
    alias.clear_aliases()

    def add(broker, sym, brsym, exchange="BFO", token="1"):
        with broker_scope(broker):
            symbol.insert_symtokens_in_batches(
                [{"symbol": sym, "brsymbol": brsym, "exchange": exchange, "token": token}]
            )

    add("angel", OPENALGO, ANGEL)
    add("zerodha", OPENALGO, "SENSEX2612384000CE")
    yield add
    session.remove()
    engine.dispose()
    alias.clear_aliases()


def test_an_angel_name_resolves_on_any_broker(masters):
    with broker_scope("zerodha"):
        assert alias.resolve_symbol(ANGEL, "BFO") == OPENALGO


def test_lowercase_and_other_exchanges(masters):
    with broker_scope("angel"):
        assert alias.resolve_symbol(ANGEL.lower(), "bfo") == OPENALGO
        assert alias.resolve_symbol(ANGEL, "NFO") is None


def test_an_unknown_name_stays_unknown(masters):
    with broker_scope("angel"):
        assert alias.resolve_symbol("NOSUCH26D0384000CE", "BFO") is None


def test_an_ambiguous_name_is_not_guessed(masters):
    masters("fivepaisa", "SENSEX10DEC2684000CE", ANGEL, token="2")
    alias.clear_aliases()
    with broker_scope("angel"):
        assert alias.resolve_symbol(ANGEL, "BFO") is None


def test_canonical_symbol_maps_only_when_the_name_is_not_found(masters, monkeypatch):
    import database.token_db as token_db

    known = {(OPENALGO, "BFO")}
    monkeypatch.setattr(token_db, "get_token", lambda s, e: "1" if (s, e) in known else None)
    with broker_scope("zerodha"):
        assert alias.canonical_symbol(ANGEL, "BFO") == OPENALGO
        assert alias.canonical_symbol(OPENALGO, "BFO") == OPENALGO
        assert alias.canonical_symbol("NOSUCH", "BFO") == "NOSUCH"


def test_history_accepts_the_broker_name(masters, monkeypatch):
    import pandas as pd

    import database.token_db as token_db
    import services.history_service as hs

    known = {(OPENALGO, "BFO")}
    monkeypatch.setattr(token_db, "get_token", lambda s, e: "1" if (s, e) in known else None)
    monkeypatch.setattr(hs, "get_token", lambda s, e: "1" if (s, e) in known else None)
    asked = []

    class Data:
        def __init__(self, *a):
            pass

        def get_history(self, sym, exch, interval, start, end):
            asked.append(sym)
            return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])

    monkeypatch.setattr(hs, "import_broker_module", lambda b: type("M", (), {"BrokerData": Data}))
    ok, _resp, _status = hs.get_history_with_auth(
        "tok", None, "angel", ANGEL, "BFO", "1m", "2026-11-30", "2026-11-30"
    )
    assert ok and asked == [OPENALGO]

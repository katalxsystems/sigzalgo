"""Every broker's master contract download must touch only its own symtoken rows.

symtoken holds every broker's contracts side by side, told apart by the broker
column. Sahi's plugin defined its own copy of the model with its own engine,
outside the scoping in database.symbol, so its download ran DELETE FROM
symtoken with no filter: a Sahi login erased every other broker's master
contract, and expiry, option chain and order symbol lookups failed for all of
them until each re-downloaded.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PLUGINS = sorted(REPO.glob("broker/*/database/master_contract_db.py"))


@pytest.mark.parametrize("path", PLUGINS, ids=lambda p: p.parts[-3])
def test_each_plugin_uses_the_shared_symtoken_model(path):
    assert "from database.symbol import" in path.read_text(encoding="utf-8")


_SCRIPT = """
import sys
from sqlalchemy import text
from database import symbol
from database.broker_context import invalidate_present_brokers
symbol.SymToken.metadata.create_all(symbol.engine)
with symbol.engine.begin() as conn:
    for broker in ("angel", "fivepaisa", "sahi"):
        conn.execute(text("insert into symtoken (symbol, brsymbol, exchange, broker) "
                          "values ('NIFTY', 'x', 'NFO', :b)"), {"b": broker})
invalidate_present_brokers()
import pandas as pd
from broker.sahi.database import master_contract_db as sahi
sahi.delete_symtoken_table()
sahi.copy_from_dataframe(pd.DataFrame([{"symbol": "SBIN", "brsymbol": "SBIN", "exchange": "NSE"}]))
with symbol.engine.connect() as conn:
    rows = conn.execute(text("select broker, symbol from symtoken order by broker, symbol")).fetchall()
print("ROWS", [tuple(r) for r in rows])
"""


def test_a_sahi_download_keeps_other_brokers_symbols(tmp_path):
    # A fresh interpreter, so the real modules bind to the scratch database
    # exactly as they bind to openalgo.db at startup -- no patched wiring.
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{(tmp_path / 'openalgo.db').as_posix()}"}
    done = subprocess.run(
        [sys.executable, "-c", _SCRIPT], cwd=REPO, env=env, capture_output=True, text=True,
        timeout=120,
    )
    line = next((row for row in done.stdout.splitlines() if row.startswith("ROWS ")), None)
    assert line, done.stderr[-2000:]
    assert line == "ROWS " + repr(
        [("angel", "NIFTY"), ("fivepaisa", "NIFTY"), ("sahi", "SBIN")]
    )

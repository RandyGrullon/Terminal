"""The MT5 bridge (app.broker.mt5_bridge): its config file, its source read from the database and its login gate."""
from __future__ import annotations

import asyncio
import json

from app.broker import mt5_bridge as B


def test_load_config(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"accounts": [{"account_id": 3, "path": "C:/mt5/terminal64.exe", "login": 7}]}))
    assert B.load_config(p) == [{"account_id": 3, "path": "C:/mt5/terminal64.exe", "login": 7, "max_lots": 1.0}]


def test_the_login_gate_blocks_another_account():
    m = B.BridgeMirror(B.BridgeRuntime(None, None, 3), {"account_id": 3, "path": "x", "login": 7, "max_lots": 1.0})
    ok = {"login": 7, "kind": "demo", "connected": True, "trade_allowed": True, "terminal_trade_allowed": True}
    assert m.permission(ok, m._cfg()) is None
    assert "no se envía nada" in m.permission({**ok, "login": 8}, m._cfg())
    # a real account keeps the mirror's own gate (never authorized by the bridge)
    assert "REAL" in m.permission({**ok, "kind": "real"}, m._cfg())
    assert m.STATE_KEY == "broker.mt5_mirror.3" and m.source_account() == 3


def test_db_paper_reads_the_open_positions(runtime_factory):
    async def scenario():
        async with runtime_factory() as rt:
            await rt.db.execute(
                "INSERT INTO paper_positions(account_id, symbol, tf, side, qty, qty_open, entry_price, entry_time, sl, "
                "status, meta) VALUES (3, 'BINANCE:XAUUSDT.P', '5m', 'long', 2, 2, 4000, 1, 3990, 'open', ?)",
                (json.dumps({"instrument": {"kind": "perp"}}),))
            paper = B.DbPaper(rt.db, 3)
            await paper.refresh()
            (pos,) = paper.open_positions()
            assert (pos["symbol"], pos["qty"], pos["instrument"], pos["hold"]) == ("BINANCE:XAUUSDT.P", 2.0,
                                                                                    {"kind": "perp"}, False)
            assert "meta" not in pos

    asyncio.run(scenario())

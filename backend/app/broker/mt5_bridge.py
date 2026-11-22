"""MT5 bridge: every NEXUS account copied, 1:1, into its own MetaTrader 5 terminal on this Windows PC.

NEXUS automática runs elsewhere (the Xiaomi, on the shared Supabase PostgreSQL); MetaTrader 5 only runs on Windows and
its Python package talks to ONE terminal per process. So this PC runs one small process per account:

    python -m app.broker.mt5_bridge                 # reads data/mt5_puente.json, starts one child per account
    python -m app.broker.mt5_bridge --account 3     # one account (what each child runs)

data/mt5_puente.json (machine-specific, not in git):

    {"accounts": [{"account_id": 3, "path": "D:/.../terminal64.exe", "login": 346610312, "max_lots": 1.0}, ...]}

Each child reuses the MT5 mirror (app.broker.mt5_mirror: deterministic ids, partial exits, closes, slippage vs the
simulation) with three differences:
- its source is that one NEXUS account, read straight from the database (open rows of paper_positions);
- its terminal is that portable install, and its account must be the `login` written in the file: another account
  logged in there means no order at all (never on someone else's account);
- its state goes to meta `broker.mt5_mirror.<id>` and a snapshot of the real account (balance, equity, margin…) to
  meta `broker.mt5_bridge.<id>`, which the app reads to show the broker's numbers next to the simulation.

REAL accounts keep the mirror's own gate (broker.mt5_allow_real + broker.mt5_real_login, switched on only by the
user): nothing here turns it on. It never stores or types an MT5 password: the user logs in to each terminal.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


def load_env(path: Path) -> None:
    """The repo's .env (NEXUS_DATABASE_URL, NEXUS_DB_SCHEMA…), read before app.config is imported."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() and not key.strip().startswith("#"):
            os.environ.setdefault(key.strip(), value.strip().strip('"'))


if __name__ == "__main__":
    load_env(Path(__file__).resolve().parents[3] / ".env")
    os.environ.setdefault("NEXUS_PG_POOL_MAX", "2")

from app.broker import mt5 as mt5lib  # noqa: E402
from app.broker.common import BrokerError  # noqa: E402
from app.broker.mt5_mirror import Mt5MirrorService  # noqa: E402
from app.sim.common import json_dumps  # noqa: E402
from app.util import now_ms  # noqa: E402

CONFIG_NAME = "mt5_puente.json"
SNAPSHOT_KEY = "broker.mt5_bridge.{aid}"
STATE_KEY = "broker.mt5_mirror.{aid}"
SYNC_S = 10.0
SETTINGS_RELOAD_S = 60.0
POSITION_FIELDS = "id, account_id, symbol, tf, side, qty, qty_open, entry_price, entry_time, sl, tp1, tp2, tp3, trail, " \
                  "tp_hits, status, exit_price, exit_time, pnl, pnl_pct, r_multiple, exit_reason, origin, gate_verdict, " \
                  "gate_score, meta"


def load_config(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for a in data.get("accounts") or []:
        aid, term = int(a["account_id"]), str(a["path"]).strip()
        if not term:
            raise ValueError(f"cuenta {aid}: falta path")
        out.append({"account_id": aid, "path": term, "login": int(a.get("login") or 0),
                    "max_lots": float(a.get("max_lots", 1.0))})
    return out


class PortableClient(mt5lib.Mt5Client):
    """The client attached to one portable terminal (its data lives next to terminal64.exe)."""

    def _connect(self) -> Any:
        mt5 = self._mt5 or self._loader()
        if self._mt5 is None or mt5.terminal_info() is None:
            if not mt5.initialize(path=self.path, portable=True, timeout=20000):
                raise BrokerError(f"No se pudo conectar con el MT5 de {self.path}: ábrelo e inicia sesión "
                                  f"({mt5.last_error()}).")
            self._mt5 = mt5
        return mt5


class DbPaper:
    """The part of the paper engine the mirror reads, from the database: one account's open positions."""

    def __init__(self, db: Any, account_id: int) -> None:
        self.db, self.account_id = db, account_id
        self._open: list[dict] = []

    async def refresh(self) -> None:
        from app.sim.paper import _pos_from_row

        rows = await self.db.fetchall(f"SELECT {POSITION_FIELDS} FROM paper_positions WHERE account_id=? AND "
                                      "status='open' ORDER BY id", (self.account_id,))
        out = []
        for r in rows:
            p = _pos_from_row(dict(r))
            meta = p["meta"]
            out.append({**{k: v for k, v in p.items() if k != "meta"},
                        "instrument": meta.get("instrument"), "hold": bool(meta.get("hold"))})
        self._open = out

    def open_positions(self, account_id: int = 0, symbol: str | None = None) -> list[dict]:
        return [p for p in self._open if symbol is None or p["symbol"] == symbol.upper()]

    def twin_id(self) -> int:
        return self.account_id


class Bus:
    def emit(self, level: str, source: str, message: str, data: Any = None) -> None:
        print(time.strftime("%H:%M:%S"), level.upper(), message, flush=True)


class BridgeMirror(Mt5MirrorService):
    """The MT5 mirror for one NEXUS account and one terminal."""

    def __init__(self, rt: Any, account: dict) -> None:
        super().__init__(rt)
        self.account = account
        self.STATE_KEY = STATE_KEY.format(aid=account["account_id"])
        self.TASK_NAME = f"mt5-bridge-{account['account_id']}"

    def _cfg(self) -> dict[str, Any]:
        cfg = super()._cfg()
        cfg.update({"enabled": True, "ready": cfg["configured"], "path": self.account["path"],
                    "max_lots": self.account["max_lots"], "source": str(self.account["account_id"])})
        return cfg

    def _client(self, cfg: dict[str, Any]) -> mt5lib.Mt5Client:
        if self._mt5 is None:
            self._mt5 = PortableClient(self.account["path"])
        return self._mt5

    def source_account(self, cfg: dict | None = None) -> int | None:
        return self.account["account_id"]

    def permission(self, acct: dict, cfg: dict) -> str | None:  # type: ignore[override]
        want = self.account["login"]
        if want and int(acct.get("login") or 0) != want:
            return (f"en ese MT5 está la cuenta {acct.get('login')} y no la {want} de mt5_puente.json: no se envía "
                    "nada")
        return Mt5MirrorService.permission(acct, cfg)

    async def snapshot(self) -> dict:
        cfg = self._cfg()
        snap: dict[str, Any] = {"account_id": self.account["account_id"], "at": now_ms(), "error": self._error}
        try:
            acct = await self._read_account(cfg, refresh=True)
            snap.update({k: acct.get(k) for k in ("login", "server", "company", "currency", "balance", "equity",
                                                   "margin_free", "leverage", "kind", "connected",
                                                   "terminal_trade_allowed")})
            snap["blocked"] = self.permission(acct, cfg)
        except BrokerError as exc:
            snap["error"] = str(exc)
        snap["stats"] = self.stats()
        snap["open"] = [self._public(e) for e in self._entries.values()]
        snap["closed"] = [self._public(e) for e in list(self._closed)[-20:]]
        await self.rt.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                                 (SNAPSHOT_KEY.format(aid=self.account["account_id"]), json_dumps(snap)))
        return snap


class BridgeRuntime:
    def __init__(self, db: Any, settings: Any, account_id: int) -> None:
        self.db, self.settings, self.bus = db, settings, Bus()
        self.paper = DbPaper(db, account_id)


async def run_one(account: dict) -> None:
    from app import config
    from app.db import open_database
    from app.settings import SettingsStore

    if not config.DATABASE_URL:
        raise SystemExit("falta NEXUS_DATABASE_URL (la base de datos compartida)")
    db = await open_database()
    settings = SettingsStore(db)
    await settings.load()
    rt = BridgeRuntime(db, settings, account["account_id"])
    mirror = BridgeMirror(rt, account)
    await mirror._load()
    print(f"puente MT5: cuenta NEXUS {account['account_id']} → {account['path']} (login {account['login']})",
          flush=True)
    loaded = time.monotonic()
    while True:
        try:
            if time.monotonic() - loaded > SETTINGS_RELOAD_S:
                await settings.load()
                loaded = time.monotonic()
            await rt.paper.refresh()
            await mirror.sync()
            snap = await mirror.snapshot()
            if snap.get("error") and mirror._log.should_log("snap", 300):
                rt.bus.emit("warn", "broker", f"cuenta {account['account_id']}: {snap['error']}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the bridge must survive anything
            if mirror._log.should_log("loop", 300):
                rt.bus.emit("error", "broker", f"cuenta {account['account_id']}: {type(exc).__name__}: {exc}")
        await asyncio.sleep(SYNC_S)


def main() -> None:
    root = Path(__file__).resolve().parents[3]
    from app import config

    parser = argparse.ArgumentParser(description="Puente NEXUS → MetaTrader 5 (una terminal por cuenta)")
    parser.add_argument("--account", type=int, help="solo esta cuenta NEXUS (lo que corre cada proceso hijo)")
    parser.add_argument("--config", default=str(config.DATA_DIR / CONFIG_NAME))
    args = parser.parse_args()
    accounts = load_config(Path(args.config))
    if args.account is not None:
        match = [a for a in accounts if a["account_id"] == args.account]
        if not match:
            raise SystemExit(f"la cuenta {args.account} no está en {args.config}")
        asyncio.run(run_one(match[0]))
        return
    procs = {a["account_id"]: None for a in accounts}
    print(f"puente MT5: {len(procs)} cuentas ({', '.join(map(str, procs))})", flush=True)
    while True:  # one child per account, restarted if it dies
        for aid, proc in list(procs.items()):
            if proc is None or proc.poll() is not None:
                procs[aid] = subprocess.Popen([sys.executable, "-m", "app.broker.mt5_bridge", "--account", str(aid),
                                               "--config", args.config], cwd=str(root / "backend"))
        time.sleep(15)


if __name__ == "__main__":
    main()

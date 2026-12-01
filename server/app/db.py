"""SQLite persistence. One connection, serialized by a lock — plenty for an MVP."""

import json
import sqlite3
import threading
import time
from typing import Any

from .config import settings

SCHEMA = """
-- total account value over time, for the profile chart (one row per ~5 min while the app is open)
CREATE TABLE IF NOT EXISTS equity_snapshots (
    user_id INTEGER NOT NULL,
    t REAL NOT NULL,
    equity REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS equity_snapshots_user_t ON equity_snapshots(user_id, t);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    address TEXT UNIQUE NOT NULL,          -- embedded-wallet EOA, lowercase
    email TEXT,
    created_at REAL NOT NULL
);
-- gasless deposits: what each one really cost vs what the user was charged.
-- SUM(cost - charged) per address is carried into that user's next fee, so
-- over all deposits a user pays exactly the gas they used.
CREATE TABLE IF NOT EXISTS gas_fees (
    id INTEGER PRIMARY KEY,
    address TEXT NOT NULL,                 -- lowercase
    tx_hash TEXT UNIQUE NOT NULL,
    charged REAL NOT NULL,                 -- USDC taken by the forwarder
    cost_eth REAL NOT NULL,                -- gasUsed x effectiveGasPrice (incl. L1 data)
    eth_usd REAL NOT NULL,                 -- ETH price when it was mined
    cost REAL NOT NULL,                    -- cost_eth x eth_usd
    created_at REAL NOT NULL
);
-- Privy webhook deliveries (privy_webhook.py), one row per svix-id
CREATE TABLE IF NOT EXISTS privy_events (
    id INTEGER PRIMARY KEY,
    svix_id TEXT UNIQUE NOT NULL,
    type TEXT NOT NULL,
    privy_user TEXT,
    payload TEXT NOT NULL,
    received_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS login_nonces (
    address TEXT PRIMARY KEY, nonce TEXT NOT NULL, created_at REAL NOT NULL
);
-- one row per user per venue: hidden venue account + onboarding state
CREATE TABLE IF NOT EXISTS venue_accounts (
    user_id INTEGER NOT NULL,
    venue TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'none',   -- none | funded | ready
    agent_address TEXT,
    agent_key_enc TEXT,                    -- trade-only key, encrypted at rest
    meta TEXT NOT NULL DEFAULT '{}',       -- venue specifics (lighter account_index, ...)
    updated_at REAL NOT NULL,
    PRIMARY KEY (user_id, venue)
);
-- every movement of money, for reconciliation (brief section 8)
CREATE TABLE IF NOT EXISTS moves (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    src TEXT NOT NULL, dst TEXT NOT NULL,  -- 'cash' | venue id | 'external'
    amount REAL NOT NULL, fee REAL NOT NULL DEFAULT 0,
    rail TEXT NOT NULL, status TEXT NOT NULL,  -- pending | done | failed
    ref TEXT, meta TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL, done_at REAL
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL, job_id TEXT,
    venue TEXT NOT NULL, asset TEXT NOT NULL, side TEXT NOT NULL,
    size REAL, notional REAL, avg_px REAL, fee REAL, builder_fee REAL,
    reduce_only INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL, venue_ref TEXT, error TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,          -- running | action_required | done | failed
    data TEXT NOT NULL,            -- full job state (plan, steps, pending action)
    created_at REAL NOT NULL, updated_at REAL NOT NULL
);
-- cash earmarked by a running job before its transaction is sent
CREATE TABLE IF NOT EXISTS reservations (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL, amount REAL NOT NULL, job_id TEXT,
    status TEXT NOT NULL,          -- active | consumed | released | expired
    created_at REAL NOT NULL
);
-- paper mode only: simulated cash + venue ledgers
CREATE TABLE IF NOT EXISTS paper_balances (
    user_id INTEGER NOT NULL, venue TEXT NOT NULL,   -- venue 'cash' = hub balance
    collateral REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, venue)
);
CREATE TABLE IF NOT EXISTS paper_positions (
    user_id INTEGER NOT NULL, venue TEXT NOT NULL, asset TEXT NOT NULL,
    size REAL NOT NULL, entry REAL NOT NULL, leverage REAL NOT NULL,
    PRIMARY KEY (user_id, venue, asset)
);
"""


class DB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.lock = threading.RLock()
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(users)")}
        if "solana_address" not in cols:   # Pacifica account owner (Privy Solana wallet)
            self.conn.execute("ALTER TABLE users ADD COLUMN solana_address TEXT")
        if "username" not in cols:         # chosen display name, unique ignoring case
            self.conn.execute("ALTER TABLE users ADD COLUMN username TEXT")
            self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_username ON users(lower(username)) "
                              "WHERE username IS NOT NULL")
        if "avatar" not in cols:           # profile picture, a small data: URL (resized in the app)
            self.conn.execute("ALTER TABLE users ADD COLUMN avatar TEXT")
        if "privy_id" not in cols:         # Privy user DID (did:privy:...), from the verified token
            self.conn.execute("ALTER TABLE users ADD COLUMN privy_id TEXT")
            self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_privy_id ON users(privy_id) "
                              "WHERE privy_id IS NOT NULL")
        ocols = {r["name"] for r in self.conn.execute("PRAGMA table_info(orders)")}
        if "leverage" not in ocols:         # position leverage at the time of the fill
            self.conn.execute("ALTER TABLE orders ADD COLUMN leverage REAL")

    def q(self, sql: str, args: tuple = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql: str, args: tuple = ()) -> dict | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql: str, args: tuple = ()) -> int:
        with self.lock:
            cur = self.conn.execute(sql, args)
            return cur.lastrowid

    def tx(self):
        """Context manager for a multi-statement atomic block."""
        db = self

        class _Tx:
            def __enter__(self):
                db.lock.acquire()
                db.conn.execute("BEGIN IMMEDIATE")
                return db

            def __exit__(self, et, ev, tb):
                try:
                    db.conn.execute("ROLLBACK" if et else "COMMIT")
                finally:
                    db.lock.release()

        return _Tx()

    # ---- helpers -----------------------------------------------------------
    def venue_account(self, user_id: int, venue: str) -> dict:
        row = self.one("SELECT * FROM venue_accounts WHERE user_id=? AND venue=?",
                       (user_id, venue))
        if row is None:
            self.x("INSERT OR IGNORE INTO venue_accounts(user_id, venue, updated_at) VALUES (?,?,?)",
                   (user_id, venue, time.time()))
            row = self.one("SELECT * FROM venue_accounts WHERE user_id=? AND venue=?",
                           (user_id, venue))
        row["meta"] = json.loads(row["meta"] or "{}")
        return row

    def update_venue_account(self, user_id: int, venue: str, **fields: Any) -> None:
        self.venue_account(user_id, venue)
        if "meta" in fields:
            fields["meta"] = json.dumps(fields["meta"])
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.x(f"UPDATE venue_accounts SET {cols} WHERE user_id=? AND venue=?",
               (*fields.values(), user_id, venue))


db = DB(settings.db_path)

#!/usr/bin/env python3
"""BBC block explorer: read-only indexer + web server for a Blazar Bot Chain node.

Pure standard library (Python 3.9+). It only calls READ methods on the node's
JSON-RPC endpoint and only serves GET requests. It never holds keys and never
relays transactions, so the explorer node should run with rpc_allow_writes = false.

    python explorer.py --node http://127.0.0.1:8645 --port 8080

Layout:  node (RPC, loopback)  ->  indexer thread  ->  SQLite  ->  GET-only HTTP API + static UI
"""
import argparse
import json
import os
import sqlite3
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
DECIMALS = 18
# Chain parameters (docs: SPEC / bbc-consensus emission.rs). Display-only math.
INITIAL_REWARD = 2_500_000_000_000_000_000
HALVING_INTERVAL = 4_200_000
SLOW_START = 86_400
TARGET_BLOCK_SECS = 30
HRPS = {"mainnet": "bbc", "testnet": "tbbc", "regtest": "rbbc"}

# --------------------------------------------------------------------------- bech32m
_CS = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_GEN = [0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]


def _polymod(values):
    chk = 1
    for v in values:
        b = chk >> 25
        chk = (chk & 0x1FFFFFF) << 5 ^ v
        for i in range(5):
            chk ^= _GEN[i] if ((b >> i) & 1) else 0
    return chk


def _hrp_expand(hrp):
    return [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]


def _convertbits(data, frombits, tobits, pad=True):
    acc = bits = 0
    out = []
    maxv = (1 << tobits) - 1
    for v in data:
        acc = (acc << frombits) | v
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            out.append((acc >> bits) & maxv)
    if pad and bits:
        out.append((acc << (tobits - bits)) & maxv)
    return out


def bech32m_encode(hrp, raw32):
    """Address = bech32m(hrp, version byte 0 || 32 bytes) (bbc-crypto address.rs)."""
    data = _convertbits(bytes([0]) + raw32, 8, 5)
    values = _hrp_expand(hrp) + data
    pm = _polymod(values + [0] * 6) ^ 0x2BC830A3
    checksum = [(pm >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(_CS[d] for d in data + checksum)


def looks_like_address(s):
    s = s.lower()
    if "1" not in s or len(s) < 40 or len(s) > 100:
        return False
    hrp, _, rest = s.rpartition("1")
    return hrp in HRPS.values() and all(c in _CS for c in rest)


# --------------------------------------------------------------------------- helpers
def fmt_bbc(units):
    units = int(units)
    whole, frac = divmod(units, 10 ** DECIMALS)
    frac_s = str(frac).rjust(DECIMALS, "0").rstrip("0")
    return f"{whole}.{frac_s}" if frac_s else str(whole)


def block_reward(height):
    if height == 0:
        return 0
    era = (height - 1) // HALVING_INTERVAL
    full = 0 if era >= 128 else INITIAL_REWARD >> era
    if height < SLOW_START:
        return full * height // SLOW_START
    return full


def total_issued(height):
    """Sum of block subsidies for heights 1..height (closed form per era)."""
    total = 0
    h = 1
    while h <= height and h < SLOW_START:
        total += block_reward(h)
        h += 1
    while h <= height:
        era = (h - 1) // HALVING_INTERVAL
        era_end = min((era + 1) * HALVING_INTERVAL, height)
        r = block_reward(h)
        if r == 0:
            break
        total += r * (era_end - h + 1)
        h = era_end + 1
    return total


def expected_hashes(target_hex):
    """Expected hashes per block = 2^256 / (target + 1) (valid iff pow_value <= target)."""
    t = int(target_hex, 16)
    return (1 << 256) // (t + 1)


def short_hr(h):
    for unit, div in (("GH/s", 1e9), ("MH/s", 1e6), ("kH/s", 1e3)):
        if h >= div:
            return f"{h / div:.2f} {unit}"
    return f"{h:.0f} H/s"


class TxDecodeError(Exception):
    pass


def decode_tx(raw_hex, hrp):
    """Decode TxBody from canonical bytes (docs/ENCODING.md). Witness is ignored."""
    b = bytes.fromhex(raw_hex)
    try:
        chain_id, = struct.unpack_from("<I", b, 0)
        sender = b[4:36]
        nonce, valid_until, gas_limit = struct.unpack_from("<QQQ", b, 36)
        max_fee = int.from_bytes(b[60:76], "little")
        max_tip = int.from_bytes(b[76:92], "little")
        tag = b[92]
        o = 93
        to = amount = None
        extra = {}
        if tag == 0:
            to = b[o:o + 32]
            amount = int.from_bytes(b[o + 32:o + 48], "little")
        elif tag == 3:
            to = b[o:o + 32]
            amount = int.from_bytes(b[o + 32:o + 48], "little")
            o += 48
            elen, = struct.unpack_from("<I", b, o)
            extra["entry"] = b[o + 4:o + 4 + min(elen, 64)].decode("ascii", "replace")
        elif tag == 4:
            module, method = struct.unpack_from("<II", b, o)
            extra["module"], extra["method"] = module, method
        return {
            "chain_id": chain_id, "sender": bech32m_encode(hrp, sender), "nonce": nonce,
            "valid_until": valid_until, "gas_limit": gas_limit, "max_fee": str(max_fee),
            "max_tip": str(max_tip), "action": tag,
            "to": bech32m_encode(hrp, to) if to else None,
            "amount": str(amount) if amount is not None else None, "extra": extra,
        }
    except (struct.error, IndexError, ValueError) as e:  # never trust chain bytes
        raise TxDecodeError(str(e))


ACTION_NAMES = {0: "Transfer", 1: "RotateKey", 2: "DeployContract", 3: "CallContract", 4: "Native"}


# --------------------------------------------------------------------------- node client
class NodeError(Exception):
    def __init__(self, code, msg):
        super().__init__(f"{code}: {msg}")
        self.code = code


class Node:
    """Minimal JSON-RPC client, throttled below the node's per-client rate limit."""

    def __init__(self, url, rps):
        self.url = url.rstrip("/") + "/rpc"
        self.gap = 1.0 / rps
        self.last = 0.0
        self.lock = threading.Lock()
        self.id = 0

    def call(self, method, **params):
        with self.lock:
            wait = self.last + self.gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self.last = time.monotonic()
            self.id += 1
            rid = self.id
        body = json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}).encode()
        req = urllib.request.Request(self.url, body, {"content-type": "application/json"})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    out = json.loads(r.read())
            except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as e:
                raise NodeError(-1, f"node unreachable: {e}")
            if "error" in out:
                e = out["error"]
                if e.get("code") == -32005:  # rate limited: back off, retry
                    time.sleep(min(2.0, (e.get("data") or {}).get("retry_after_ms", 500) / 1000))
                    continue
                raise NodeError(e.get("code", -1), e.get("message", "error"))
            return out["result"]
        raise NodeError(-32005, "rate limited")


# --------------------------------------------------------------------------- database
SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS blocks(
  height INTEGER PRIMARY KEY, id TEXT UNIQUE, prev_id TEXT, ts INTEGER, base_fee TEXT,
  gas_used INTEGER, gas_limit INTEGER, ntx INTEGER, target TEXT, nonce TEXT,
  miner TEXT, paid TEXT, subsidy TEXT, tips TEXT);
CREATE TABLE IF NOT EXISTS coinbase(height INTEGER, idx INTEGER, address TEXT, amount TEXT,
  PRIMARY KEY(height, idx));
CREATE INDEX IF NOT EXISTS coinbase_addr ON coinbase(address, height DESC);
CREATE TABLE IF NOT EXISTS txs(
  txid TEXT PRIMARY KEY, height INTEGER, idx INTEGER, sender TEXT, to_addr TEXT, action INTEGER,
  amount TEXT, nonce INTEGER, status TEXT, gas_used INTEGER, fee_pool TEXT, fee_vault TEXT,
  tip TEXT, contract_address TEXT, info TEXT);
CREATE INDEX IF NOT EXISTS txs_height ON txs(height DESC, idx);
CREATE TABLE IF NOT EXISTS addr_tx(address TEXT, height INTEGER, idx INTEGER, txid TEXT, role TEXT);
CREATE INDEX IF NOT EXISTS addr_tx_a ON addr_tx(address, height DESC, idx DESC);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""


def open_db(path):
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


# --------------------------------------------------------------------------- indexer
class Indexer(threading.Thread):
    def __init__(self, node, db_path, poll):
        super().__init__(daemon=True)
        self.node, self.db_path, self.poll = node, db_path, poll
        self.state = {"best_height": None, "node_ok": False, "error": None, "chain": None,
                      "last_reorg": None, "reorgs": 0}

    def run(self):
        db = open_db(self.db_path)
        while True:
            try:
                self.step(db)
            except NodeError as e:
                self.state.update(node_ok=False, error=str(e))
                time.sleep(5)
            except Exception as e:  # keep the explorer alive; surface the error in /api/status
                self.state.update(error=f"indexer: {e!r}")
                time.sleep(5)

    def tip(self, db):
        r = db.execute("SELECT height,id FROM blocks ORDER BY height DESC LIMIT 1").fetchone()
        return (r["height"], r["id"]) if r else (-1, None)

    def step(self, db):
        info = self.node.call("bbc_chainInfo")
        self.state.update(node_ok=True, error=None, chain=info, best_height=info["best_height"])
        stored = db.execute("SELECT v FROM meta WHERE k='genesis'").fetchone()
        if stored and stored["v"] != info["genesis_id"]:
            raise RuntimeError("database belongs to a different chain; delete the .db file")
        if not stored:
            db.execute("INSERT INTO meta VALUES('genesis',?)", (info["genesis_id"],))
            db.commit()
        best = info["best_height"]
        h, tid = self.tip(db)
        # Reorg check: is our tip still on the node's chain? Walk back to a common block.
        start_h, rolled = h, False
        while h >= 0:
            if h > best:  # node is behind our tip (resync or deep reorg)
                self.rollback(db, best)
                rolled = True
                h, tid = self.tip(db)
                continue
            if self.node.call("bbc_getBlock", id_or_height=h)["id"] == tid:
                break
            self.rollback(db, h - 1)
            rolled = True
            h, tid = self.tip(db)
        if rolled:
            self.state["reorgs"] += 1
            self.state["last_reorg"] = {"fork_height": h + 1, "depth": start_h - h,
                                        "time": int(time.time())}
        for height in range(h + 1, best + 1):
            self.index_block(db, height)
            if height % 50 == 0 or height == best:
                db.commit()
        db.commit()
        time.sleep(self.poll)

    def rollback(self, db, height):
        db.execute("DELETE FROM blocks WHERE height>?", (height,))
        db.execute("DELETE FROM coinbase WHERE height>?", (height,))
        db.execute("DELETE FROM txs WHERE height>?", (height,))
        db.execute("DELETE FROM addr_tx WHERE height>?", (height,))
        db.commit()

    def index_block(self, db, height):
        hrp = HRPS.get(self.state["chain"]["network"], "bbc")
        b = self.node.call("bbc_getBlock", id_or_height=height)
        hd = b.get("header") or {}
        cb = b.get("coinbase") or {"outputs": [], "paid": "0", "subsidy": "0", "tips": "0"}
        outs = cb["outputs"]
        miner = outs[0]["address"] if outs else None
        # parent link must match what we stored, else the chain moved while we synced
        if height > 0:
            p = db.execute("SELECT id FROM blocks WHERE height=?", (height - 1,)).fetchone()
            if p and p["id"] != b["prev_id"]:
                raise NodeError(-1, "chain moved during sync; retrying")
        db.execute("INSERT OR REPLACE INTO blocks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            height, b["id"], b["prev_id"], b["timestamp"], b["base_fee"], b["gas_used"],
            hd.get("gas_limit", 0), len(b["tx_ids"]), hd.get("target", "f" * 64), str(hd.get("nonce", 0)),
            miner, cb["paid"], cb["subsidy"], cb["tips"]))
        for i, o in enumerate(outs):
            db.execute("INSERT OR REPLACE INTO coinbase VALUES(?,?,?,?)",
                       (height, i, o["address"], o["amount"]))
        for idx, txid in enumerate(b["tx_ids"]):
            self.index_tx(db, hrp, height, idx, txid)

    def index_tx(self, db, hrp, height, idx, txid):
        t = self.node.call("bbc_getTransaction", txid=txid)
        r = self.node.call("bbc_getReceipt", txid=txid)
        try:
            d = decode_tx(t["raw"], hrp)
        except TxDecodeError:
            d = {"sender": None, "to": None, "amount": None, "nonce": None, "action": -1, "extra": {}}
        fees = [r.get("base_fee_to_miner_pool", r.get("base_fee_to_miner", "0")),
                r.get("base_fee_to_vault", "0"), r.get("tip_to_miner", "0")]
        db.execute("INSERT OR REPLACE INTO txs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            txid, height, idx, d["sender"], d["to"], d["action"], d["amount"], d["nonce"],
            r.get("status"), r.get("gas_used"), fees[0], fees[1], fees[2],
            r.get("contract_address"), json.dumps(d["extra"])))
        for addr, role in ((d["sender"], "from"), (d["to"], "to"), (r.get("contract_address"), "created")):
            if addr:
                db.execute("INSERT INTO addr_tx VALUES(?,?,?,?,?)", (addr, height, idx, txid, role))


# --------------------------------------------------------------------------- queries
def block_row(r):
    return {
        "height": r["height"], "id": r["id"], "prev_id": r["prev_id"], "timestamp": r["ts"],
        "ntx": r["ntx"], "gas_used": r["gas_used"], "miner": r["miner"],
        "reward": fmt_bbc(r["paid"]), "base_fee": r["base_fee"],
    }


def tx_row(r):
    return {
        "txid": r["txid"], "height": r["height"], "from": r["sender"], "to": r["to_addr"],
        "action": ACTION_NAMES.get(r["action"], "Unknown"),
        "amount": fmt_bbc(r["amount"]) if r["amount"] is not None else None,
        "status": r["status"], "gas_used": r["gas_used"],
    }


class Api:
    def __init__(self, node, indexer, db_path):
        self.node, self.ix, self.db_path = node, indexer, db_path
        self.local = threading.local()
        self.cache = OrderedDict()
        self.cache_lock = threading.Lock()

    @property
    def db(self):
        if not hasattr(self.local, "db"):
            self.local.db = open_db(self.db_path)
        return self.local.db

    def cached(self, key, ttl, fn):
        now = time.time()
        with self.cache_lock:
            hit = self.cache.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
        val = fn()
        with self.cache_lock:
            self.cache[key] = (now, val)
            while len(self.cache) > 2000:
                self.cache.popitem(last=False)
        return val

    # -- routes
    def status(self):
        db = self.db
        tip = db.execute("SELECT * FROM blocks ORDER BY height DESC LIMIT 1").fetchone()
        s = self.ix.state
        out = {"node_ok": s["node_ok"], "error": s["error"], "best_height": s["best_height"],
               "indexed_height": tip["height"] if tip else None, "reorgs_seen": s["reorgs"],
               "last_reorg": s["last_reorg"]}
        if s["chain"]:
            c = s["chain"]
            out.update(network=c["network"], chain_id=c["chain_id"], genesis_id=c["genesis_id"],
                       ticker=c["ticker"], target_block_time=c["target_block_time_secs"],
                       recommended_confirmations=(c.get("finality") or {}).get("recommended_confirmations"))
        if tip:
            rows = db.execute("SELECT ts FROM blocks ORDER BY height DESC LIMIT 101").fetchall()
            ts = [r["ts"] for r in rows]
            avg = (ts[0] - ts[-1]) / (len(ts) - 1) if len(ts) > 1 and ts[0] > ts[-1] else None
            exp = expected_hashes(tip["target"])
            out.update(difficulty=exp, avg_block_time=avg,
                       hashrate=(exp / avg) if avg else None,
                       hashrate_text=short_hr(exp / avg) if avg else None,
                       supply=self.supply(), tip=block_row(tip),
                       current_reward=fmt_bbc(block_reward(tip["height"] + 1)
                                              if out.get("network") == "mainnet" else int(tip["subsidy"])))
            day = db.execute("SELECT COUNT(DISTINCT address) n FROM coinbase WHERE height>?",
                             (tip["height"] - 2880,)).fetchone()
            out["miners_24h"] = day["n"]
        return out

    def supply(self):
        def calc():
            return fmt_bbc(sum(int(r[0]) for r in self.db.execute("SELECT subsidy FROM blocks")))
        return self.cached("supply", 30, calc)

    def blocks(self, q):
        limit = max(1, min(100, int(q.get("limit", ["25"])[0])))
        before = q.get("before", [None])[0]
        sql, args = "SELECT * FROM blocks", []
        if before is not None:
            sql += " WHERE height<?"
            args.append(int(before))
        rows = self.db.execute(sql + " ORDER BY height DESC LIMIT ?", args + [limit]).fetchall()
        return {"blocks": [block_row(r) for r in rows]}

    def ribbon(self, n=60):
        rows = self.db.execute("SELECT height,ts,ntx,gas_used,miner FROM blocks ORDER BY height DESC LIMIT ?",
                               (n + 1,)).fetchall()
        out = []
        for a, b in zip(rows, rows[1:]):
            out.append({"height": a["height"], "dt": max(0, a["ts"] - b["ts"]), "ntx": a["ntx"],
                        "miner": a["miner"]})
        return {"blocks": list(reversed(out))}

    def block(self, ref):
        db = self.db
        r = (db.execute("SELECT * FROM blocks WHERE height=?", (int(ref),)).fetchone() if ref.isdigit()
             else db.execute("SELECT * FROM blocks WHERE id=?", (ref.lower(),)).fetchone())
        if not r:
            return None
        b = block_row(r)
        prev = db.execute("SELECT ts FROM blocks WHERE height=?", (r["height"] - 1,)).fetchone()
        b.update(target=r["target"], nonce=r["nonce"], gas_limit=r["gas_limit"],
                 subsidy=fmt_bbc(r["subsidy"]), tips=fmt_bbc(r["tips"]),
                 interval=(r["ts"] - prev["ts"]) if prev else None,
                 expected_hashes=expected_hashes(r["target"]))
        b["coinbase"] = [{"address": o["address"], "amount": fmt_bbc(o["amount"])} for o in
                         db.execute("SELECT * FROM coinbase WHERE height=? ORDER BY idx", (r["height"],))]
        b["txs"] = [tx_row(t) for t in db.execute(
            "SELECT * FROM txs WHERE height=? ORDER BY idx", (r["height"],))]
        tip = self.ix.state["best_height"]
        b["confirmations"] = (tip - r["height"] + 1) if tip is not None else None
        return b

    def tx(self, txid):
        txid = txid.lower()
        r = self.db.execute("SELECT * FROM txs WHERE txid=?", (txid,)).fetchone()
        if r:
            t = tx_row(r)
            t.update(nonce=r["nonce"], fee_to_miner_pool=fmt_bbc(r["fee_pool"] or 0),
                     fee_to_vault=fmt_bbc(r["fee_vault"] or 0), tip=fmt_bbc(r["tip"] or 0),
                     contract_address=r["contract_address"], info=json.loads(r["info"] or "{}"))
            tip = self.ix.state["best_height"]
            t["confirmations"] = (tip - r["height"] + 1) if tip is not None else None
            return t
        try:  # maybe pending or not indexed yet: ask the node (read-only)
            n = self.node.call("bbc_getTransaction", txid=txid)
        except NodeError:
            return None
        hrp = HRPS.get((self.ix.state["chain"] or {}).get("network", "mainnet"), "bbc")
        t = {"txid": txid, "height": n.get("height"), "confirmations": n.get("confirmations", 0),
             "status": "pending" if n.get("height") is None else "not yet indexed"}
        try:
            d = decode_tx(n["raw"], hrp)
            t.update({"from": d["sender"], "to": d["to"], "nonce": d["nonce"],
                      "action": ACTION_NAMES.get(d["action"], "Unknown"),
                      "amount": fmt_bbc(d["amount"]) if d["amount"] else None})
        except TxDecodeError:
            pass
        return t

    def address(self, addr, q):
        addr = addr.lower()
        if not looks_like_address(addr):
            return None
        try:
            acct = self.cached(("acct", addr), 3, lambda: self.node.call("bbc_getAccount", address=addr))
        except NodeError:
            return None
        db = self.db
        page = max(0, int(q.get("page", ["0"])[0]))
        rows = db.execute(
            "SELECT t.*, a.role FROM addr_tx a JOIN txs t ON t.txid=a.txid WHERE a.address=? "
            "ORDER BY a.height DESC, a.idx DESC LIMIT 26 OFFSET ?", (addr, page * 25)).fetchall()
        mined = db.execute("SELECT COUNT(DISTINCT height) n, COALESCE(MAX(height),NULL) last "
                           "FROM coinbase WHERE address=?", (addr,)).fetchone()
        recent = db.execute("SELECT c.height, c.amount, b.ts FROM coinbase c JOIN blocks b USING(height) "
                            "WHERE c.address=? ORDER BY c.height DESC LIMIT 10", (addr,)).fetchall()
        out = {
            "address": addr, "balance": fmt_bbc(acct["balance"]), "locked": fmt_bbc(acct["locked"]),
            "spendable": fmt_bbc(acct["spendable"]), "nonce": acct["nonce"],
            "is_contract": acct.get("code_hash") is not None, "code_hash": acct.get("code_hash"),
            "blocks_mined": mined["n"], "last_mined": mined["last"],
            "recent_mined": [{"height": r["height"], "amount": fmt_bbc(r["amount"]), "timestamp": r["ts"]}
                             for r in recent],
            "txs": [dict(tx_row(r), role=r["role"]) for r in rows[:25]], "more_txs": len(rows) > 25,
            "page": page,
        }
        return out

    def tokens(self, addr, q):
        addr = addr.lower()
        if not looks_like_address(addr):
            return None
        cursor = q.get("cursor", [None])[0]
        params = {"address": addr, "limit": 50}
        if cursor:
            params["cursor"] = cursor[:96]
        try:
            return self.cached(("tok", addr, cursor), 5, lambda: self.node.call("bbc_getTokenBalances", **params))
        except NodeError:
            return None

    def miners(self, q):
        window = max(10, min(20000, int(q.get("window", ["1000"])[0])))
        tip = self.db.execute("SELECT MAX(height) h FROM blocks").fetchone()["h"] or 0
        rows = self.db.execute(
            "SELECT address, COUNT(DISTINCT height) blocks, SUM(CAST(amount AS REAL)) paid "
            "FROM coinbase WHERE height>? GROUP BY address ORDER BY blocks DESC LIMIT 100",
            (tip - window,)).fetchall()
        total = sum(r["blocks"] for r in rows) or 1
        return {"window": window, "miners": [
            {"address": r["address"], "blocks": r["blocks"], "share": r["blocks"] / total,
             "paid": fmt_bbc(int(r["paid"] or 0))} for r in rows]}

    def search(self, term):
        term = term.strip().lower()
        if term.isdigit():
            return {"type": "block", "ref": term} if self.block(term) else None
        if looks_like_address(term):
            return {"type": "address", "ref": term}
        if len(term) == 64 and all(c in "0123456789abcdef" for c in term):
            if self.db.execute("SELECT 1 FROM blocks WHERE id=?", (term,)).fetchone():
                return {"type": "block", "ref": term}
            return {"type": "tx", "ref": term} if self.tx(term) else None
        return None


# --------------------------------------------------------------------------- http server
class Limiter:
    """Small per-client token bucket in front of the API."""

    def __init__(self, per_sec, burst):
        self.per_sec, self.burst, self.b, self.lock = per_sec, burst, {}, threading.Lock()

    def ok(self, key):
        now = time.monotonic()
        with self.lock:
            if len(self.b) > 20000:
                self.b.clear()
            tokens, last = self.b.get(key, (self.burst, now))
            tokens = min(self.burst, tokens + (now - last) * self.per_sec)
            if tokens < 1:
                self.b[key] = (tokens, now)
                return False
            self.b[key] = (tokens - 1, now)
            return True


CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
       "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def make_handler(api, limiter, trust_proxy):
    static = {"/": ("index.html", "text/html; charset=utf-8"),
              "/app.js": ("app.js", "application/javascript; charset=utf-8")}

    class H(BaseHTTPRequestHandler):
        server_version = "bbc-explorer"
        sys_version = ""

        def log_message(self, *a):
            pass

        def client(self):
            if trust_proxy:
                xff = self.headers.get("X-Forwarded-For", "")
                if xff:
                    return xff.split(",")[-1].strip()  # right-most entry, as the node docs advise
            return self.client_address[0]

        def send(self, code, body, ctype, cache="no-store"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def json(self, obj, code=200, cache="no-store"):
            self.send(code, json.dumps(obj).encode(), "application/json", cache)

        def method_not_allowed(self):
            self.send(405, b'{"error":"read-only explorer: GET only"}', "application/json")

        do_POST = do_PUT = do_DELETE = do_PATCH = method_not_allowed

        def do_HEAD(self):
            self.send(200, b"", "text/plain")

        def do_GET(self):
            u = urlparse(self.path)
            path, q = u.path, parse_qs(u.query)
            if path in static:
                f, ct = static[path]
                with open(os.path.join(HERE, "static", f), "rb") as fh:
                    return self.send(200, fh.read(), ct, "no-cache")
            if not path.startswith("/api/"):
                return self.json({"error": "not found"}, 404)
            if not limiter.ok(self.client()):
                return self.json({"error": "rate limited"}, 429)
            try:
                parts = path[5:].strip("/").split("/")
                r = self.route(parts, q)
            except (ValueError, KeyError):
                return self.json({"error": "bad request"}, 400)
            except NodeError:
                return self.json({"error": "node unavailable"}, 503)
            if r is None:
                return self.json({"error": "not found"}, 404)
            self.json(r)

        def route(self, p, q):
            if p == ["status"]:
                return api.cached("status", 2, api.status)
            if p == ["blocks"]:
                return api.blocks(q)
            if p == ["ribbon"]:
                return api.cached("ribbon", 5, api.ribbon)
            if len(p) == 2 and p[0] == "block":
                return api.block(p[1])
            if len(p) == 2 and p[0] == "tx":
                return api.tx(p[1])
            if len(p) == 2 and p[0] == "address":
                return api.address(p[1], q)
            if len(p) == 3 and p[0] == "address" and p[2] == "tokens":
                return api.tokens(p[1], q)
            if p == ["miners"]:
                return api.cached(("miners", q.get("window", ["1000"])[0]), 10, lambda: api.miners(q))
            if p == ["search"]:
                return api.search(q.get("q", [""])[0][:128])
            return None

    return H


def start_explorer(node_url, db_path, host="127.0.0.1", port=8080, rps=12, poll=3,
                   trust_proxy=False, port_tries=1):
    """Start indexer thread + HTTP server (not yet serving). Returns (server, indexer, api)."""
    node = Node(node_url, rps)
    ix = Indexer(node, db_path, poll)
    api = Api(node, ix, db_path)
    handler = make_handler(api, Limiter(30, 90), trust_proxy)
    last = None
    for p in range(port, port + port_tries):
        try:
            srv = ThreadingHTTPServer((host, p), handler)
            break
        except OSError as e:
            last = e
    else:
        raise last
    ix.start()
    return srv, ix, api


def main():
    ap = argparse.ArgumentParser(description="Read-only BBC block explorer")
    ap.add_argument("--node", default="http://127.0.0.1:8645", help="node RPC base URL (loopback)")
    ap.add_argument("--db", default="explorer.db")
    ap.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 only behind a reverse proxy")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--rps", type=float, default=12, help="max node calls/s (node default limit is 20/s)")
    ap.add_argument("--poll", type=float, default=3, help="seconds between head checks")
    ap.add_argument("--trust-proxy", action="store_true", help="key rate limits on right-most X-Forwarded-For")
    a = ap.parse_args()
    srv, _, _ = start_explorer(a.node, a.db, a.host, a.port, a.rps, a.poll, a.trust_proxy)
    print(f"BBC explorer on http://{a.host}:{srv.server_address[1]}  (node {a.node}, db {a.db})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())

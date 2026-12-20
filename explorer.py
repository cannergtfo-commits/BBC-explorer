#!/usr/bin/env python3
"""BBC block explorer: read-only indexer + web server for a Blazar Bot Chain node.

Pure standard library (Python 3.9+). It only calls READ methods on the node's
JSON-RPC endpoint and only serves GET requests. It never holds keys and never
relays transactions, so the explorer node should run with rpc_allow_writes = false.

    python explorer.py --node http://127.0.0.1:8645 --port 8080

Layout:  node (RPC, loopback)  ->  indexer thread  ->  SQLite  ->  GET-only HTTP API + static UI
"""
import argparse
import hashlib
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
            o += 8
            if o + 4 <= len(b):
                alen, = struct.unpack_from("<I", b, o)
                args = b[o + 4:o + 4 + min(alen, 65536)]
                extra["native"] = decode_native(module, method, args, hrp)
        return {
            "chain_id": chain_id, "sender": bech32m_encode(hrp, sender), "nonce": nonce,
            "valid_until": valid_until, "gas_limit": gas_limit, "max_fee": str(max_fee),
            "max_tip": str(max_tip), "action": tag,
            "to": bech32m_encode(hrp, to) if to else None,
            "amount": str(amount) if amount is not None else None, "extra": extra,
            "sender_raw": sender.hex(),
        }
    except (struct.error, IndexError, ValueError) as e:  # never trust chain bytes
        raise TxDecodeError(str(e))


ACTION_NAMES = {0: "Transfer", 1: "RotateKey", 2: "DeployContract", 3: "CallContract", 4: "Native"}
TOKEN_METHODS = {1: "CREATE", 2: "MINT", 3: "BURN", 4: "TRANSFER", 5: "APPROVE",
                 6: "TRANSFER_FROM", 7: "SET_FROZEN", 8: "BALANCE_OF", 9: "INFO", 10: "ALLOWANCE"}
NFT_METHODS = {1: "MINT", 2: "OWNER_OF", 3: "CREATE_COLLECTION", 4: "MINT_TO", 5: "TRANSFER",
               6: "BURN", 7: "SET_METADATA", 8: "LOCK", 9: "UNLOCK", 10: "OFFER",
               11: "CANCEL_OFFER", 12: "ACCEPT_OFFER", 13: "BALANCE_OF", 14: "ITEM", 15: "COLLECTION"}
SCHEMA_VERSION = "2"
ZERO32 = bytes(32)
HEX64 = set("0123456789abcdef")


def tagged_hash(tag, *parts):
    """SHA3-256(len(tag) || tag || parts) — BBC tagged_hash."""
    tb = tag.encode("ascii")
    h = hashlib.sha3_256()
    h.update(bytes([min(len(tb), 255)]))
    h.update(tb[:255])
    for p in parts:
        h.update(p)
    return h.digest()


def topic32(name):
    b = name.encode("ascii")[:32]
    return (b + bytes(32 - len(b))).hex()


TOPIC_TRANSFER = topic32("Transfer")
TOPIC_NFT_TRANSFER = topic32("NftTransfer")


def addr_of(hrp, raw):
    return bech32m_encode(hrp, raw if isinstance(raw, (bytes, bytearray)) else bytes.fromhex(raw))


def proto_addr(hrp, tag):
    return bech32m_encode(hrp, tagged_hash(tag))


def token_id_of(creator_raw, salt):
    return tagged_hash("BBC/v1/token-id", creator_raw, salt).hex()


def collection_id_of(creator_raw, salt):
    return tagged_hash("BBC/v1/collection-id", creator_raw, salt).hex()


def offer_id_of(maker_raw, salt):
    return tagged_hash("BBC/v1/swap-offer-id", maker_raw, salt).hex()


def _u8(b, o):
    return b[o], o + 1


def _u16(b, o):
    return int.from_bytes(b[o:o + 2], "little"), o + 2


def _u32(b, o):
    return int.from_bytes(b[o:o + 4], "little"), o + 4


def _u64(b, o):
    return int.from_bytes(b[o:o + 8], "little"), o + 8


def _u128(b, o):
    return int.from_bytes(b[o:o + 16], "little"), o + 16


def _b32(b, o):
    return b[o:o + 32], o + 32


def _short(b, o):
    n = b[o]
    return b[o + 1:o + 1 + n], o + 1 + n


def _ascii(raw):
    return raw.decode("ascii", "replace")


def decode_asset(b, o, hrp):
    tag, o = _u8(b, o)
    if tag == 1:
        tid, o = _b32(b, o)
        amt, o = _u128(b, o)
        return {"kind": "token", "id": tid.hex(), "amount": str(amt)}, o
    if tag == 2:
        coll, o = _b32(b, o)
        iid, o = _u64(b, o)
        amt, o = _u128(b, o)
        return {"kind": "item", "collection": coll.hex(), "item_id": str(iid), "amount": str(amt)}, o
    if tag == 3:
        amt, o = _u128(b, o)
        return {"kind": "bbc", "amount": str(amt)}, o
    raise TxDecodeError("bad asset")


def decode_native(module, method, args, hrp):
    """Best-effort decode of native module 1/2 args. Never raises to the indexer."""
    out = {"module": module, "method": method,
           "method_name": (TOKEN_METHODS if module == 1 else NFT_METHODS if module == 2 else {}).get(method)}
    try:
        b, o = args, 0
        if module == 1:
            if method == 1:
                salt, o = _b32(b, o)
                dec, o = _u8(b, o)
                mx, o = _u128(b, o)
                init, o = _u128(b, o)
                flags, o = _u8(b, o)
                period, o = _u64(b, o)
                cap, o = _u128(b, o)
                name, o = _short(b, o)
                symbol, o = _short(b, o)
                out.update(salt=salt.hex(), decimals=dec, max_supply=str(mx), initial=str(init),
                           flags=flags, period_blocks=period, period_cap=str(cap),
                           name=_ascii(name), symbol=_ascii(symbol))
            elif method == 2:
                tid, o = _b32(b, o)
                to, o = _b32(b, o)
                amt, o = _u128(b, o)
                out.update(id=tid.hex(), to=addr_of(hrp, to), amount=str(amt))
            elif method == 3:
                tid, o = _b32(b, o)
                amt, o = _u128(b, o)
                out.update(id=tid.hex(), amount=str(amt))
            elif method == 4:
                tid, o = _b32(b, o)
                to, o = _b32(b, o)
                amt, o = _u128(b, o)
                out.update(id=tid.hex(), to=addr_of(hrp, to), amount=str(amt))
            elif method == 5:
                tid, o = _b32(b, o)
                sp, o = _b32(b, o)
                amt, o = _u128(b, o)
                exp, o = _u64(b, o)
                out.update(id=tid.hex(), spender=addr_of(hrp, sp), amount=str(amt), expires_at=exp)
            elif method == 6:
                tid, o = _b32(b, o)
                owner, o = _b32(b, o)
                to, o = _b32(b, o)
                amt, o = _u128(b, o)
                out.update(id=tid.hex(), owner=addr_of(hrp, owner), to=addr_of(hrp, to), amount=str(amt))
            elif method == 7:
                tid, o = _b32(b, o)
                acct, o = _b32(b, o)
                fr, o = _u8(b, o)
                out.update(id=tid.hex(), account=addr_of(hrp, acct), frozen=bool(fr))
        elif module == 2:
            if method == 1:
                to, o = _b32(b, o)
                iid, o = _u64(b, o)
                out.update(to=addr_of(hrp, to), item_id=str(iid))
            elif method == 3:
                salt, o = _b32(b, o)
                flags, o = _u8(b, o)
                roy, o = _u16(b, o)
                meta, o = _b32(b, o)
                name, o = _short(b, o)
                out.update(salt=salt.hex(), flags=flags, royalty_bps=roy,
                           metadata=meta.hex(), name=_ascii(name))
            elif method == 4:
                coll, o = _b32(b, o)
                to, o = _b32(b, o)
                iid, o = _u64(b, o)
                amt, o = _u128(b, o)
                meta, o = _b32(b, o)
                out.update(collection=coll.hex(), to=addr_of(hrp, to), item_id=str(iid),
                           amount=str(amt), metadata=meta.hex())
            elif method == 5:
                coll, o = _b32(b, o)
                iid, o = _u64(b, o)
                to, o = _b32(b, o)
                amt, o = _u128(b, o)
                out.update(collection=coll.hex(), item_id=str(iid), to=addr_of(hrp, to), amount=str(amt))
            elif method == 6:
                coll, o = _b32(b, o)
                iid, o = _u64(b, o)
                amt, o = _u128(b, o)
                out.update(collection=coll.hex(), item_id=str(iid), amount=str(amt))
            elif method == 7:
                coll, o = _b32(b, o)
                iid, o = _u64(b, o)
                meta, o = _b32(b, o)
                fr, o = _u8(b, o)
                out.update(collection=coll.hex(), item_id=str(iid), metadata=meta.hex(), freeze=bool(fr))
            elif method == 8:
                coll, o = _b32(b, o)
                iid, o = _u64(b, o)
                locker, o = _b32(b, o)
                until, o = _u64(b, o)
                out.update(collection=coll.hex(), item_id=str(iid), locker=addr_of(hrp, locker), until=until)
            elif method == 9:
                owner, o = _b32(b, o)
                coll, o = _b32(b, o)
                iid, o = _u64(b, o)
                out.update(owner=addr_of(hrp, owner), collection=coll.hex(), item_id=str(iid))
            elif method == 10:
                salt, o = _b32(b, o)
                give, o = decode_asset(b, o, hrp)
                want, o = decode_asset(b, o, hrp)
                taker, o = _b32(b, o)
                exp, o = _u64(b, o)
                out.update(salt=salt.hex(), give=give, want=want,
                           taker=None if taker == ZERO32 else addr_of(hrp, taker), expires_at=exp)
            elif method in (11, 12):
                oid, o = _b32(b, o)
                out.update(offer=oid.hex())
    except (IndexError, ValueError, TxDecodeError, struct.error):
        out["decode_error"] = True
    return out


def parse_transfer_event(ev, hrp):
    """Contract Transfer / NftTransfer events (example token/NFT contracts)."""
    topic = (ev.get("topic") or "").lower()
    try:
        data = bytes.fromhex(ev.get("data") or "")
    except ValueError:
        return None
    contract = ev.get("contract")
    if topic == TOPIC_TRANSFER and len(data) >= 80:
        frm, to = data[0:32], data[32:64]
        amt = int.from_bytes(data[64:80], "little")
        return {"kind": "token", "token_id": contract, "from": None if frm == ZERO32 else addr_of(hrp, frm),
                "to": None if to == ZERO32 else addr_of(hrp, to), "amount": str(amt),
                "contract": contract}
    if topic == TOPIC_NFT_TRANSFER and len(data) >= 72:
        frm, to = data[0:32], data[32:64]
        iid = int.from_bytes(data[64:72], "little")
        return {"kind": "nft", "collection": contract, "item_id": str(iid),
                "from": None if frm == ZERO32 else addr_of(hrp, frm),
                "to": None if to == ZERO32 else addr_of(hrp, to), "amount": "1",
                "contract": contract}
    return None


def looks_like_hex64(s):
    s = (s or "").lower()
    return len(s) == 64 and all(c in HEX64 for c in s)


def page_args(q, default=25, cap=100):
    page = max(0, int(q.get("page", ["0"])[0]))
    limit = max(1, min(cap, int(q.get("limit", [str(default)])[0])))
    return page, limit


def fmt_units(amount, decimals):
    amount, decimals = int(amount), max(0, min(18, int(decimals or 0)))
    if decimals == 0:
        return str(amount)
    whole, frac = divmod(amount, 10 ** decimals)
    frac_s = str(frac).rjust(decimals, "0").rstrip("0")
    return f"{whole}.{frac_s}" if frac_s else str(whole)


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
CREATE TABLE IF NOT EXISTS holders(address TEXT PRIMARY KEY, balance TEXT NOT NULL, updated_height INTEGER);
CREATE TABLE IF NOT EXISTS holder_delta(height INTEGER, seq INTEGER, address TEXT, delta TEXT,
  PRIMARY KEY(height, seq, address));
CREATE INDEX IF NOT EXISTS holder_delta_h ON holder_delta(height);
CREATE TABLE IF NOT EXISTS tokens(
  id TEXT PRIMARY KEY, kind TEXT, symbol TEXT, name TEXT, decimals INTEGER, creator TEXT,
  total_supply TEXT, max_supply TEXT, flags INTEGER, period_blocks INTEGER, period_cap TEXT,
  created_height INTEGER, created_txid TEXT, holders INTEGER);
CREATE TABLE IF NOT EXISTS token_bal(token_id TEXT, address TEXT, balance TEXT,
  PRIMARY KEY(token_id, address));
CREATE INDEX IF NOT EXISTS token_bal_a ON token_bal(address);
CREATE TABLE IF NOT EXISTS token_xfer(
  height INTEGER, idx INTEGER, seq INTEGER, txid TEXT, token_id TEXT, from_addr TEXT, to_addr TEXT,
  amount TEXT, kind TEXT, PRIMARY KEY(height, idx, seq));
CREATE INDEX IF NOT EXISTS token_xfer_t ON token_xfer(token_id, height DESC, idx DESC);
CREATE TABLE IF NOT EXISTS collections(
  id TEXT PRIMARY KEY, kind TEXT, name TEXT, creator TEXT, flags INTEGER, royalty_bps INTEGER,
  metadata TEXT, created_height INTEGER, created_txid TEXT, items INTEGER);
CREATE TABLE IF NOT EXISTS nft_items(
  collection TEXT, item_id TEXT, supply TEXT, metadata TEXT, frozen INTEGER, owner TEXT,
  created_height INTEGER, PRIMARY KEY(collection, item_id));
CREATE TABLE IF NOT EXISTS nft_hold(
  collection TEXT, item_id TEXT, address TEXT, amount TEXT,
  PRIMARY KEY(collection, item_id, address));
CREATE INDEX IF NOT EXISTS nft_hold_a ON nft_hold(address);
CREATE TABLE IF NOT EXISTS nft_xfer(
  height INTEGER, idx INTEGER, seq INTEGER, txid TEXT, collection TEXT, item_id TEXT,
  from_addr TEXT, to_addr TEXT, amount TEXT, kind TEXT, PRIMARY KEY(height, idx, seq));
CREATE INDEX IF NOT EXISTS nft_xfer_c ON nft_xfer(collection, item_id, height DESC);
CREATE TABLE IF NOT EXISTS nft_offers(
  id TEXT PRIMARY KEY, maker TEXT, taker TEXT, expires_at INTEGER, give TEXT, want TEXT,
  height INTEGER, txid TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS asset_ops(height INTEGER, seq INTEGER, payload TEXT,
  PRIMARY KEY(height, seq));
"""


def _table_cols(db, table):
    return {r[1] for r in db.execute(f"PRAGMA table_info({table})")}


def migrate_db(db):
    """Add new tables/columns on an existing explorer.db without dropping indexed blocks."""
    cols = _table_cols(db, "txs")
    if cols and "events" not in cols:
        db.execute("ALTER TABLE txs ADD COLUMN events TEXT")
    db.executescript(SCHEMA)
    ver = db.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()
    has_blocks = db.execute("SELECT 1 FROM blocks LIMIT 1").fetchone()
    if (not ver or ver["v"] != SCHEMA_VERSION) and has_blocks:
        db.execute("INSERT OR REPLACE INTO meta VALUES('need_backfill','1')")
    db.execute("INSERT OR REPLACE INTO meta VALUES('schema_version',?)", (SCHEMA_VERSION,))
    db.commit()


def open_db(path):
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    migrate_db(db)
    return db


# --------------------------------------------------------------------------- asset index
def _meta_get(db, k, default=None):
    r = db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r["v"] if r else default


def _meta_set(db, k, v):
    db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, str(v)))


def holder_apply(db, height, seq, address, delta):
    if not address or not delta:
        return seq
    delta = int(delta)
    if delta == 0:
        return seq
    row = db.execute("SELECT balance FROM holders WHERE address=?", (address,)).fetchone()
    bal = (int(row["balance"]) if row else 0) + delta
    if bal > 0:
        db.execute("INSERT OR REPLACE INTO holders VALUES(?,?,?)", (address, str(bal), height))
    else:
        db.execute("DELETE FROM holders WHERE address=?", (address,))
    db.execute("INSERT OR REPLACE INTO holder_delta VALUES(?,?,?,?)",
               (height, seq, address, str(delta)))
    return seq + 1


def holder_rollback(db, height):
    rows = db.execute("SELECT height, seq, address, delta FROM holder_delta WHERE height>? "
                      "ORDER BY height DESC, seq DESC", (height,)).fetchall()
    for r in rows:
        row = db.execute("SELECT balance FROM holders WHERE address=?", (r["address"],)).fetchone()
        bal = (int(row["balance"]) if row else 0) - int(r["delta"])
        if bal > 0:
            db.execute("INSERT OR REPLACE INTO holders VALUES(?,?,?)",
                       (r["address"], str(bal), height))
        else:
            db.execute("DELETE FROM holders WHERE address=?", (r["address"],))
    db.execute("DELETE FROM holder_delta WHERE height>?", (height,))


def _token_row(db, tid):
    return db.execute("SELECT * FROM tokens WHERE id=?", (tid,)).fetchone()


def _ensure_token(db, tid, **kw):
    if _token_row(db, tid):
        return
    db.execute("INSERT INTO tokens VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
        tid, kw.get("kind", "native"), kw.get("symbol") or "", kw.get("name") or "",
        int(kw.get("decimals") or 0), kw.get("creator"), kw.get("total_supply") or "0",
        kw.get("max_supply") or "0", int(kw.get("flags") or 0), int(kw.get("period_blocks") or 0),
        kw.get("period_cap") or "0", kw.get("created_height"), kw.get("created_txid"), 0))


def _token_credit(db, tid, address, amount):
    if not address or int(amount) == 0:
        return
    row = db.execute("SELECT balance FROM token_bal WHERE token_id=? AND address=?",
                     (tid, address)).fetchone()
    bal = (int(row["balance"]) if row else 0) + int(amount)
    if bal > 0:
        db.execute("INSERT OR REPLACE INTO token_bal VALUES(?,?,?)", (tid, address, str(bal)))
    else:
        db.execute("DELETE FROM token_bal WHERE token_id=? AND address=?", (tid, address))


def _token_holders(db, tid):
    n = db.execute("SELECT COUNT(*) n FROM token_bal WHERE token_id=?", (tid,)).fetchone()["n"]
    db.execute("UPDATE tokens SET holders=? WHERE id=?", (n, tid))


def _nft_credit(db, coll, item_id, address, amount):
    if not address or int(amount) == 0:
        return
    row = db.execute("SELECT amount FROM nft_hold WHERE collection=? AND item_id=? AND address=?",
                     (coll, item_id, address)).fetchone()
    bal = (int(row["amount"]) if row else 0) + int(amount)
    if bal > 0:
        db.execute("INSERT OR REPLACE INTO nft_hold VALUES(?,?,?,?)",
                   (coll, item_id, address, str(bal)))
    else:
        db.execute("DELETE FROM nft_hold WHERE collection=? AND item_id=? AND address=?",
                   (coll, item_id, address))
    owners = db.execute("SELECT address, amount FROM nft_hold WHERE collection=? AND item_id=?",
                        (coll, item_id)).fetchall()
    owner = owners[0]["address"] if len(owners) == 1 and owners[0]["amount"] == "1" else None
    db.execute("UPDATE nft_items SET owner=? WHERE collection=? AND item_id=?",
               (owner, coll, item_id))


def apply_asset_op(db, op):
    kind = op.get("op")
    if kind == "token_create":
        _ensure_token(db, op["id"], kind=op.get("kind", "native"), symbol=op.get("symbol"),
                      name=op.get("name"), decimals=op.get("decimals"), creator=op.get("creator"),
                      total_supply="0", max_supply=op.get("max_supply") or "0",
                      flags=op.get("flags"), period_blocks=op.get("period_blocks"),
                      period_cap=op.get("period_cap"), created_height=op.get("height"),
                      created_txid=op.get("txid"))
        _token_holders(db, op["id"])
    elif kind == "token_move":
        _ensure_token(db, op["id"], kind=op.get("kind", "native"), creator=op.get("from") or op.get("to"),
                      created_height=op.get("height"), created_txid=op.get("txid"),
                      name=op.get("name"), symbol=op.get("symbol"), decimals=op.get("decimals"))
        if op.get("from"):
            _token_credit(db, op["id"], op["from"], -int(op["amount"]))
        if op.get("to"):
            _token_credit(db, op["id"], op["to"], op["amount"])
        supply = int((_token_row(db, op["id"]) or {"total_supply": "0"})["total_supply"] or 0)
        if not op.get("from") and op.get("to"):
            supply += int(op["amount"])
        elif op.get("from") and not op.get("to"):
            supply = max(0, supply - int(op["amount"]))
        summed = sum(int(r[0]) for r in db.execute("SELECT balance FROM token_bal WHERE token_id=?", (op["id"],)))
        db.execute("UPDATE tokens SET total_supply=? WHERE id=?", (str(summed), op["id"]))
        db.execute("INSERT OR REPLACE INTO token_xfer VALUES(?,?,?,?,?,?,?,?,?)", (
            op["height"], op["idx"], op["seq"], op["txid"], op["id"], op.get("from"), op.get("to"),
            op["amount"], op.get("kind_xfer") or kind))
        _token_holders(db, op["id"])
    elif kind == "coll_create":
        if not db.execute("SELECT 1 FROM collections WHERE id=?", (op["id"],)).fetchone():
            db.execute("INSERT INTO collections VALUES(?,?,?,?,?,?,?,?,?,?)", (
                op["id"], op.get("kind", "native"), op.get("name") or "", op.get("creator"),
                int(op.get("flags") or 0), int(op.get("royalty_bps") or 0), op.get("metadata") or "",
                op.get("height"), op.get("txid"), 0))
    elif kind == "nft_mint":
        if not db.execute("SELECT 1 FROM collections WHERE id=?", (op["collection"],)).fetchone():
            db.execute("INSERT INTO collections VALUES(?,?,?,?,?,?,?,?,?,?)", (
                op["collection"], op.get("kind", "native"), op.get("name") or "", op.get("creator"),
                int(op.get("flags") or 0), 0, "", op.get("height"), op.get("txid"), 0))
        item = db.execute("SELECT supply FROM nft_items WHERE collection=? AND item_id=?",
                          (op["collection"], op["item_id"])).fetchone()
        supply = (int(item["supply"]) if item else 0) + int(op["amount"])
        if item:
            db.execute("UPDATE nft_items SET supply=?, metadata=COALESCE(?, metadata) WHERE collection=? AND item_id=?",
                       (str(supply), op.get("metadata"), op["collection"], op["item_id"]))
        else:
            db.execute("INSERT INTO nft_items VALUES(?,?,?,?,?,?,?)", (
                op["collection"], op["item_id"], str(supply), op.get("metadata") or "", 0, None,
                op.get("height")))
            n = db.execute("SELECT COUNT(*) n FROM nft_items WHERE collection=?",
                           (op["collection"],)).fetchone()["n"]
            db.execute("UPDATE collections SET items=? WHERE id=?", (n, op["collection"]))
        _nft_credit(db, op["collection"], op["item_id"], op.get("to"), op["amount"])
        db.execute("INSERT OR REPLACE INTO nft_xfer VALUES(?,?,?,?,?,?,?,?,?,?)", (
            op["height"], op["idx"], op["seq"], op["txid"], op["collection"], op["item_id"],
            None, op.get("to"), op["amount"], "mint"))
    elif kind == "nft_move":
        if op.get("from"):
            _nft_credit(db, op["collection"], op["item_id"], op["from"], -int(op["amount"]))
        if op.get("to"):
            _nft_credit(db, op["collection"], op["item_id"], op["to"], op["amount"])
        if op.get("from") and not op.get("to"):
            item = db.execute("SELECT supply FROM nft_items WHERE collection=? AND item_id=?",
                              (op["collection"], op["item_id"])).fetchone()
            if item:
                db.execute("UPDATE nft_items SET supply=? WHERE collection=? AND item_id=?",
                           (str(max(0, int(item["supply"]) - int(op["amount"]))),
                            op["collection"], op["item_id"]))
        db.execute("INSERT OR REPLACE INTO nft_xfer VALUES(?,?,?,?,?,?,?,?,?,?)", (
            op["height"], op["idx"], op["seq"], op["txid"], op["collection"], op["item_id"],
            op.get("from"), op.get("to"), op["amount"], op.get("kind_xfer") or "transfer"))
    elif kind == "nft_meta":
        db.execute("UPDATE nft_items SET metadata=?, frozen=? WHERE collection=? AND item_id=?",
                   (op.get("metadata") or "", 1 if op.get("freeze") else 0,
                    op["collection"], op["item_id"]))
    elif kind == "offer":
        db.execute("INSERT OR REPLACE INTO nft_offers VALUES(?,?,?,?,?,?,?,?,?)", (
            op["id"], op.get("maker"), op.get("taker"), op.get("expires_at"),
            json.dumps(op.get("give") or {}), json.dumps(op.get("want") or {}),
            op.get("height"), op.get("txid"), "open"))
    elif kind == "offer_close":
        db.execute("UPDATE nft_offers SET status=? WHERE id=?", (op.get("status") or "closed", op["id"]))


def record_op(db, height, seq, op):
    op = dict(op, height=height, seq=seq)
    db.execute("INSERT OR REPLACE INTO asset_ops VALUES(?,?,?)", (height, seq, json.dumps(op)))
    apply_asset_op(db, op)
    return seq + 1


def rebuild_assets(db):
    for t in ("tokens", "token_bal", "token_xfer", "collections", "nft_items", "nft_hold",
              "nft_xfer", "nft_offers"):
        db.execute(f"DELETE FROM {t}")
    for r in db.execute("SELECT payload FROM asset_ops ORDER BY height, seq"):
        apply_asset_op(db, json.loads(r["payload"]))


def rebuild_holders_from_index(db, hrp):
    """Recompute native BBC holder balances from already stored blocks/txs (upgrade path)."""
    db.execute("DELETE FROM holders")
    db.execute("DELETE FROM holder_delta")
    pool, vault = proto_addr(hrp, "BBC/v1/miner-pool"), proto_addr(hrp, "BBC/v1/vault")
    for b in db.execute("SELECT height, miner, tips FROM blocks ORDER BY height"):
        seq = 0
        for o in db.execute("SELECT address, amount FROM coinbase WHERE height=? ORDER BY idx",
                            (b["height"],)):
            seq = holder_apply(db, b["height"], seq, o["address"], int(o["amount"]))
        tip_paid = 0
        for t in db.execute("SELECT * FROM txs WHERE height=? ORDER BY idx", (b["height"],)):
            fee = int(t["fee_pool"] or 0) + int(t["fee_vault"] or 0) + int(t["tip"] or 0)
            seq = holder_apply(db, b["height"], seq, t["sender"], -fee)
            seq = holder_apply(db, b["height"], seq, pool, int(t["fee_pool"] or 0))
            seq = holder_apply(db, b["height"], seq, vault, int(t["fee_vault"] or 0))
            tip_paid += int(t["tip"] or 0)
            if t["status"] == "success":
                if t["action"] == 0 and t["amount"]:
                    seq = holder_apply(db, b["height"], seq, t["sender"], -int(t["amount"]))
                    seq = holder_apply(db, b["height"], seq, t["to_addr"], int(t["amount"]))
                elif t["action"] == 3 and t["amount"] and int(t["amount"]):
                    seq = holder_apply(db, b["height"], seq, t["sender"], -int(t["amount"]))
                    seq = holder_apply(db, b["height"], seq, t["to_addr"], int(t["amount"]))
        if tip_paid and int(b["tips"] or 0) == 0:
            seq = holder_apply(db, b["height"], seq, b["miner"], tip_paid)


# --------------------------------------------------------------------------- indexer
class Indexer(threading.Thread):
    def __init__(self, node, db_path, poll):
        super().__init__(daemon=True)
        self.node, self.db_path, self.poll = node, db_path, poll
        self.state = {"best_height": None, "node_ok": False, "error": None, "chain": None,
                      "last_reorg": None, "reorgs": 0}
        self._hseq = self._aseq = 0

    def run(self):
        db = open_db(self.db_path)
        while True:
            try:
                self.maybe_backfill(db)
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
        holder_rollback(db, height)
        db.execute("DELETE FROM blocks WHERE height>?", (height,))
        db.execute("DELETE FROM coinbase WHERE height>?", (height,))
        db.execute("DELETE FROM txs WHERE height>?", (height,))
        db.execute("DELETE FROM addr_tx WHERE height>?", (height,))
        db.execute("DELETE FROM asset_ops WHERE height>?", (height,))
        rebuild_assets(db)
        db.commit()

    def maybe_backfill(self, db):
        if _meta_get(db, "need_backfill") != "1":
            return
        if not self.state.get("chain"):
            try:
                self.state["chain"] = self.node.call("bbc_chainInfo")
            except NodeError:
                return
        hrp = HRPS.get(self.state["chain"]["network"], "bbc")
        rebuild_holders_from_index(db, hrp)
        db.execute("DELETE FROM asset_ops")
        for t in ("tokens", "token_bal", "token_xfer", "collections", "nft_items", "nft_hold",
                  "nft_xfer", "nft_offers"):
            db.execute(f"DELETE FROM {t}")
        heights = [r["height"] for r in db.execute("SELECT height FROM blocks ORDER BY height")]
        for height in heights:
            self.reindex_assets_at(db, hrp, height)
            if height % 50 == 0:
                db.commit()
        _meta_set(db, "need_backfill", "0")
        db.commit()

    def reindex_assets_at(self, db, hrp, height):
        """Re-read stored txs (and the node, for native args/events) to fill asset tables."""
        self._aseq = 0
        rows = db.execute("SELECT * FROM txs WHERE height=? ORDER BY idx", (height,)).fetchall()
        for t in rows:
            extra = json.loads(t["info"] or "{}")
            events = json.loads(t["events"] or "[]") if "events" in t.keys() and t["events"] else []
            raw_ok = extra.get("native") or extra.get("module") is None
            if t["action"] == 4 and not extra.get("native"):
                try:
                    n = self.node.call("bbc_getTransaction", txid=t["txid"])
                    d = decode_tx(n["raw"], hrp)
                    extra = d["extra"]
                    db.execute("UPDATE txs SET info=? WHERE txid=?", (json.dumps(extra), t["txid"]))
                except (NodeError, TxDecodeError):
                    pass
            if not events:
                try:
                    rec = self.node.call("bbc_getReceipt", txid=t["txid"])
                    events = rec.get("events") or []
                    if rec.get("events_available") is False:
                        events = self.logs_for_tx(height, t["txid"])
                    db.execute("UPDATE txs SET events=? WHERE txid=?", (json.dumps(events), t["txid"]))
                except NodeError:
                    events = []
            d = {"sender": t["sender"], "to": t["to_addr"], "amount": t["amount"],
                 "action": t["action"], "extra": extra, "sender_raw": None}
            if t["sender"]:
                # token/collection ids hash the 32-byte sender; recover it from the tx when possible
                try:
                    n = self.node.call("bbc_getTransaction", txid=t["txid"])
                    d = decode_tx(n["raw"], hrp)
                except (NodeError, TxDecodeError):
                    pass
            self.index_assets(db, hrp, height, t["idx"], t["txid"], d,
                              {"status": t["status"], "events": events,
                               "contract_address": t["contract_address"]})

    def logs_for_tx(self, height, txid):
        out, cursor = [], None
        for _ in range(20):
            params = {"from_height": height, "to_height": height, "limit": 100}
            if cursor:
                params["cursor"] = cursor
            page = self.node.call("bbc_getLogs", **params)
            for it in page.get("items") or []:
                if it.get("txid") == txid:
                    out.append(it)
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return out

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
        self._hseq = 0
        self._aseq = 0
        for i, o in enumerate(outs):
            db.execute("INSERT OR REPLACE INTO coinbase VALUES(?,?,?,?)",
                       (height, i, o["address"], o["amount"]))
            self._hseq = holder_apply(db, height, self._hseq, o["address"], int(o["amount"]))
        tip_sum = 0
        for idx, txid in enumerate(b["tx_ids"]):
            tip_sum += self.index_tx(db, hrp, height, idx, txid) or 0
        if tip_sum and int(cb.get("tips") or 0) == 0 and miner:
            self._hseq = holder_apply(db, height, self._hseq, miner, tip_sum)
        # If receipts omitted events, fill from bbc_getLogs in a <=1000-block-safe span of 1.
        missing = db.execute("SELECT txid FROM txs WHERE height=? AND (events IS NULL OR events='')",
                             (height,)).fetchall()
        if missing:
            try:
                logs = []
                cursor = None
                for _ in range(20):
                    params = {"from_height": height, "to_height": height, "limit": 100}
                    if cursor:
                        params["cursor"] = cursor
                    page = self.node.call("bbc_getLogs", **params)
                    logs.extend(page.get("items") or [])
                    cursor = page.get("next_cursor")
                    if not cursor:
                        break
                by_tx = {}
                for it in logs:
                    by_tx.setdefault(it.get("txid"), []).append(it)
                for row in missing:
                    ev = by_tx.get(row["txid"], [])
                    db.execute("UPDATE txs SET events=? WHERE txid=?", (json.dumps(ev), row["txid"]))
            except NodeError:
                pass

    def index_tx(self, db, hrp, height, idx, txid):
        t = self.node.call("bbc_getTransaction", txid=txid)
        r = self.node.call("bbc_getReceipt", txid=txid)
        try:
            d = decode_tx(t["raw"], hrp)
        except TxDecodeError:
            d = {"sender": None, "to": None, "amount": None, "nonce": None, "action": -1, "extra": {},
                 "sender_raw": None}
        fees = [r.get("base_fee_to_miner_pool", r.get("base_fee_to_miner", "0")),
                r.get("base_fee_to_vault", "0"), r.get("tip_to_miner", "0")]
        events = r.get("events") or []
        events_ok = r.get("events_available", True)
        db.execute("INSERT OR REPLACE INTO txs(txid,height,idx,sender,to_addr,action,amount,nonce,status,"
                   "gas_used,fee_pool,fee_vault,tip,contract_address,info,events) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            txid, height, idx, d["sender"], d["to"], d["action"], d["amount"], d["nonce"],
            r.get("status"), r.get("gas_used"), fees[0], fees[1], fees[2],
            r.get("contract_address"), json.dumps(d["extra"]),
            json.dumps(events) if events_ok else None))
        for addr, role in ((d["sender"], "from"), (d["to"], "to"), (r.get("contract_address"), "created")):
            if addr:
                db.execute("INSERT INTO addr_tx VALUES(?,?,?,?,?)", (addr, height, idx, txid, role))
        pool, vault = proto_addr(hrp, "BBC/v1/miner-pool"), proto_addr(hrp, "BBC/v1/vault")
        fee = int(fees[0] or 0) + int(fees[1] or 0) + int(fees[2] or 0)
        self._hseq = holder_apply(db, height, self._hseq, d["sender"], -fee)
        self._hseq = holder_apply(db, height, self._hseq, pool, int(fees[0] or 0))
        self._hseq = holder_apply(db, height, self._hseq, vault, int(fees[1] or 0))
        if r.get("status") == "success":
            if d["action"] == 0 and d["amount"]:
                self._hseq = holder_apply(db, height, self._hseq, d["sender"], -int(d["amount"]))
                self._hseq = holder_apply(db, height, self._hseq, d["to"], int(d["amount"]))
            elif d["action"] == 3 and d["amount"] and int(d["amount"]):
                self._hseq = holder_apply(db, height, self._hseq, d["sender"], -int(d["amount"]))
                self._hseq = holder_apply(db, height, self._hseq, d["to"], int(d["amount"]))
            dep = r.get("storage_deposit") or r.get("storage_deposit_needed")
            if dep and int(dep):
                self._hseq = holder_apply(db, height, self._hseq, d["sender"], -int(dep))
        if events_ok:
            self.index_assets(db, hrp, height, idx, txid, d, r)
        return int(fees[2] or 0)

    def index_assets(self, db, hrp, height, idx, txid, d, receipt):
        extra = d.get("extra") or {}
        native = extra.get("native") or {}
        sender = d.get("sender")
        sender_raw = bytes.fromhex(d["sender_raw"]) if d.get("sender_raw") else None
        ok = receipt.get("status") == "success"
        if ok and d.get("action") == 4 and native and not native.get("decode_error"):
            self.apply_native(db, hrp, height, idx, txid, sender, sender_raw, native)
        if ok:
            events = receipt.get("events") or []
            for ev in events:
                parsed = parse_transfer_event(ev, hrp)
                if not parsed:
                    continue
                if parsed["kind"] == "token":
                    self._aseq = record_op(db, height, self._aseq, {
                        "op": "token_move", "id": parsed["token_id"], "from": parsed["from"],
                        "to": parsed["to"], "amount": parsed["amount"], "idx": idx, "txid": txid,
                        "kind": "contract", "kind_xfer": "event",
                        "name": parsed["contract"], "symbol": "", "decimals": 0})
                elif parsed["kind"] == "nft":
                    if not parsed["from"] and parsed["to"]:
                        self._aseq = record_op(db, height, self._aseq, {
                            "op": "nft_mint", "collection": parsed["collection"],
                            "item_id": parsed["item_id"], "to": parsed["to"], "amount": "1",
                            "idx": idx, "txid": txid, "kind": "contract",
                            "creator": parsed["contract"], "name": parsed["contract"]})
                    else:
                        self._aseq = record_op(db, height, self._aseq, {
                            "op": "nft_move", "collection": parsed["collection"],
                            "item_id": parsed["item_id"], "from": parsed["from"], "to": parsed["to"],
                            "amount": parsed["amount"], "idx": idx, "txid": txid,
                            "kind_xfer": "burn" if parsed["from"] and not parsed["to"] else "transfer"})

    def apply_native(self, db, hrp, height, idx, txid, sender, sender_raw, n):
        module, method = n.get("module"), n.get("method")
        seq = self._aseq
        if module == 1 and sender_raw:
            if method == 1:
                tid = token_id_of(sender_raw, bytes.fromhex(n["salt"]))
                seq = record_op(db, height, seq, {
                    "op": "token_create", "id": tid, "kind": "native", "symbol": n.get("symbol"),
                    "name": n.get("name"), "decimals": n.get("decimals"), "creator": sender,
                    "supply": "0", "max_supply": n.get("max_supply"),
                    "flags": n.get("flags"), "period_blocks": n.get("period_blocks"),
                    "period_cap": n.get("period_cap"), "txid": txid})
                if int(n.get("initial") or 0):
                    seq = record_op(db, height, seq, {
                        "op": "token_move", "id": tid, "from": None, "to": sender,
                        "amount": n["initial"], "idx": idx, "txid": txid, "kind_xfer": "create"})
            elif method == 2:
                seq = record_op(db, height, seq, {
                    "op": "token_move", "id": n["id"], "from": None, "to": n.get("to"),
                    "amount": n["amount"], "idx": idx, "txid": txid, "kind_xfer": "mint"})
            elif method == 3:
                seq = record_op(db, height, seq, {
                    "op": "token_move", "id": n["id"], "from": sender, "to": None,
                    "amount": n["amount"], "idx": idx, "txid": txid, "kind_xfer": "burn"})
            elif method == 4:
                seq = record_op(db, height, seq, {
                    "op": "token_move", "id": n["id"], "from": sender, "to": n.get("to"),
                    "amount": n["amount"], "idx": idx, "txid": txid, "kind_xfer": "transfer"})
            elif method == 6:
                seq = record_op(db, height, seq, {
                    "op": "token_move", "id": n["id"], "from": n.get("owner"), "to": n.get("to"),
                    "amount": n["amount"], "idx": idx, "txid": txid, "kind_xfer": "transfer_from"})
        elif module == 2 and sender_raw:
            if method == 1:
                coll = collection_id_of(sender_raw, ZERO32)
                seq = record_op(db, height, seq, {
                    "op": "nft_mint", "collection": coll, "item_id": n["item_id"], "to": n.get("to"),
                    "amount": "1", "idx": idx, "txid": txid, "creator": sender, "kind": "native"})
            elif method == 3:
                cid = collection_id_of(sender_raw, bytes.fromhex(n["salt"]))
                seq = record_op(db, height, seq, {
                    "op": "coll_create", "id": cid, "kind": "native", "name": n.get("name"),
                    "creator": sender, "flags": n.get("flags"), "royalty_bps": n.get("royalty_bps"),
                    "metadata": n.get("metadata"), "txid": txid})
            elif method == 4:
                seq = record_op(db, height, seq, {
                    "op": "nft_mint", "collection": n["collection"], "item_id": n["item_id"],
                    "to": n.get("to"), "amount": n["amount"], "metadata": n.get("metadata"),
                    "idx": idx, "txid": txid, "creator": sender, "kind": "native"})
            elif method == 5:
                seq = record_op(db, height, seq, {
                    "op": "nft_move", "collection": n["collection"], "item_id": n["item_id"],
                    "from": sender, "to": n.get("to"), "amount": n["amount"],
                    "idx": idx, "txid": txid, "kind_xfer": "transfer"})
            elif method == 6:
                seq = record_op(db, height, seq, {
                    "op": "nft_move", "collection": n["collection"], "item_id": n["item_id"],
                    "from": sender, "to": None, "amount": n["amount"],
                    "idx": idx, "txid": txid, "kind_xfer": "burn"})
            elif method == 7:
                seq = record_op(db, height, seq, {
                    "op": "nft_meta", "collection": n["collection"], "item_id": n["item_id"],
                    "metadata": n.get("metadata"), "freeze": n.get("freeze")})
            elif method == 10:
                oid = offer_id_of(sender_raw, bytes.fromhex(n["salt"]))
                seq = record_op(db, height, seq, {
                    "op": "offer", "id": oid, "maker": sender, "taker": n.get("taker"),
                    "expires_at": n.get("expires_at"), "give": n.get("give"), "want": n.get("want"),
                    "txid": txid})
            elif method == 11:
                seq = record_op(db, height, seq, {
                    "op": "offer_close", "id": n["offer"], "status": "cancelled"})
            elif method == 12:
                offer = db.execute("SELECT * FROM nft_offers WHERE id=?", (n.get("offer"),)).fetchone()
                seq = record_op(db, height, seq, {
                    "op": "offer_close", "id": n["offer"], "status": "accepted"})
                if offer:
                    give, want = json.loads(offer["give"] or "{}"), json.loads(offer["want"] or "{}")
                    seq = self.apply_swap_leg(db, height, idx, txid, seq, give, offer["maker"], sender)
                    seq = self.apply_swap_leg(db, height, idx, txid, seq, want, sender, offer["maker"])
        self._aseq = seq

    def apply_swap_leg(self, db, height, idx, txid, seq, asset, frm, to):
        kind = (asset or {}).get("kind")
        if kind == "token":
            return record_op(db, height, seq, {
                "op": "token_move", "id": asset["id"], "from": frm, "to": to,
                "amount": asset["amount"], "idx": idx, "txid": txid, "kind_xfer": "swap"})
        if kind == "item":
            return record_op(db, height, seq, {
                "op": "nft_move", "collection": asset["collection"], "item_id": asset["item_id"],
                "from": frm, "to": to, "amount": asset["amount"], "idx": idx, "txid": txid,
                "kind_xfer": "swap"})
        if kind == "bbc":
            self._hseq = holder_apply(db, height, self._hseq, frm, -int(asset["amount"]))
            self._hseq = holder_apply(db, height, self._hseq, to, int(asset["amount"]))
        return seq


# --------------------------------------------------------------------------- queries
def block_row(r):
    return {
        "height": r["height"], "id": r["id"], "prev_id": r["prev_id"], "timestamp": r["ts"],
        "ntx": r["ntx"], "gas_used": r["gas_used"], "miner": r["miner"],
        "reward": fmt_bbc(r["paid"]), "base_fee": r["base_fee"],
    }


def tx_row(r):
    action = ACTION_NAMES.get(r["action"], "Unknown")
    info = {}
    try:
        info = json.loads(r["info"] or "{}")
    except (TypeError, ValueError, KeyError):
        info = {}
    native = info.get("native") or {}
    if r["action"] == 4 and native.get("method_name"):
        mod = "Token" if info.get("module") == 1 else "NFT" if info.get("module") == 2 else "Native"
        action = f"{mod} {native['method_name']}"
    return {
        "txid": r["txid"], "height": r["height"], "from": r["sender"], "to": r["to_addr"],
        "action": action,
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
            out["holder_count"] = db.execute("SELECT COUNT(*) n FROM holders").fetchone()["n"]
            out["token_count"] = db.execute("SELECT COUNT(*) n FROM tokens").fetchone()["n"]
            out["nft_collections"] = db.execute("SELECT COUNT(*) n FROM collections").fetchone()["n"]
            out["nft_items"] = db.execute("SELECT COUNT(*) n FROM nft_items").fetchone()["n"]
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
        h = db.execute("SELECT balance FROM holders WHERE address=?", (addr,)).fetchone()
        if h:
            rank = db.execute(
                "SELECT COUNT(*) n FROM holders WHERE length(balance)>length(?) OR "
                "(length(balance)=length(?) AND balance>?)",
                (h["balance"], h["balance"], h["balance"])).fetchone()["n"] + 1
            held = sum(int(r[0]) for r in db.execute("SELECT balance FROM holders")) or 1
            out.update(indexed_balance=fmt_bbc(h["balance"]), holder_rank=rank,
                       holder_count=db.execute("SELECT COUNT(*) n FROM holders").fetchone()["n"],
                       share=int(h["balance"]) / held)
        else:
            out.update(indexed_balance="0", holder_rank=None,
                       holder_count=db.execute("SELECT COUNT(*) n FROM holders").fetchone()["n"],
                       share=0)
        out["token_holdings"] = [self._token_hold_row(r) for r in db.execute(
            "SELECT b.token_id, b.balance, t.symbol, t.name, t.decimals, t.kind FROM token_bal b "
            "JOIN tokens t ON t.id=b.token_id WHERE b.address=? ORDER BY t.kind, t.id LIMIT 50",
            (addr,))]
        out["nft_holdings"] = [self._nft_hold_row(r) for r in db.execute(
            "SELECT h.collection, h.item_id, h.amount, c.name, i.owner FROM nft_hold h "
            "LEFT JOIN collections c ON c.id=h.collection "
            "LEFT JOIN nft_items i ON i.collection=h.collection AND i.item_id=h.item_id "
            "WHERE h.address=? ORDER BY h.collection, CAST(h.item_id AS INTEGER) LIMIT 50",
            (addr,))]
        return out

    def _supply_units(self):
        return sum(int(r[0]) for r in self.db.execute("SELECT subsidy FROM blocks")) or 0

    def _token_hold_row(self, r):
        return {"id": r["token_id"], "kind": r["kind"], "symbol": r["symbol"], "name": r["name"],
                "decimals": r["decimals"], "balance": fmt_units(r["balance"], r["decimals"]),
                "balance_units": r["balance"]}

    def _nft_hold_row(self, r):
        return {"collection": r["collection"], "item_id": r["item_id"], "amount": r["amount"],
                "name": r["name"], "owner": r["owner"]}

    def holders(self, q):
        db = self.db
        page, limit = page_args(q, 50, 100)
        term = (q.get("q", [""])[0] or "").strip().lower()[:128]
        held = sum(int(r[0]) for r in db.execute("SELECT balance FROM holders")) or 1
        count = db.execute("SELECT COUNT(*) n FROM holders").fetchone()["n"]
        if term:
            if looks_like_address(term):
                rows = db.execute("SELECT address, balance FROM holders WHERE address=?", (term,)).fetchall()
            else:
                rows = db.execute("SELECT address, balance FROM holders WHERE address LIKE ? "
                                  "ORDER BY length(balance) DESC, balance DESC LIMIT ? OFFSET ?",
                                  (f"%{term}%", limit, page * limit)).fetchall()
        else:
            rows = db.execute("SELECT address, balance FROM holders "
                              "ORDER BY length(balance) DESC, balance DESC LIMIT ? OFFSET ?",
                              (limit, page * limit)).fetchall()
        out = []
        for i, r in enumerate(rows):
            rank = page * limit + i + 1
            if term and looks_like_address(term):
                rank = db.execute(
                    "SELECT COUNT(*) n FROM holders WHERE length(balance)>length(?) OR "
                    "(length(balance)=length(?) AND balance>?)",
                    (r["balance"], r["balance"], r["balance"])).fetchone()["n"] + 1
            out.append({"rank": rank, "address": r["address"], "balance": fmt_bbc(r["balance"]),
                        "balance_units": r["balance"], "share": int(r["balance"]) / held})
        return {"holder_count": count, "page": page, "limit": limit, "holders": out,
                "more": (page + 1) * limit < (1 if term and looks_like_address(term) else count)}

    def token_list(self, q):
        db = self.db
        page, limit = page_args(q, 50, 100)
        term = (q.get("q", [""])[0] or "").strip().lower()[:128]
        sql, args = "SELECT * FROM tokens", []
        if term:
            sql += " WHERE id=? OR creator=? OR lower(symbol) LIKE ? OR lower(name) LIKE ?"
            args = [term, term, f"%{term}%", f"%{term}%"]
        total = db.execute("SELECT COUNT(*) n FROM (" + sql + ")", args).fetchone()["n"]
        rows = db.execute(sql + " ORDER BY created_height DESC, id LIMIT ? OFFSET ?",
                          args + [limit, page * limit]).fetchall()
        return {"count": total, "page": page, "limit": limit, "more": (page + 1) * limit < total,
                "tokens": [self._token_pub(r) for r in rows]}

    def _token_pub(self, r):
        return {"id": r["id"], "kind": r["kind"], "symbol": r["symbol"], "name": r["name"],
                "decimals": r["decimals"], "creator": r["creator"],
                "total_supply": fmt_units(r["total_supply"], r["decimals"]),
                "total_supply_units": r["total_supply"],
                "max_supply": fmt_units(r["max_supply"], r["decimals"]) if r["max_supply"] not in (None, "0") else r["max_supply"],
                "max_supply_units": r["max_supply"], "flags": r["flags"],
                "holders": r["holders"], "created_height": r["created_height"],
                "created_txid": r["created_txid"]}

    def token(self, tid):
        tid = tid.lower()
        r = self.db.execute("SELECT * FROM tokens WHERE id=?", (tid,)).fetchone()
        return self._token_pub(r) if r else None

    def token_holders(self, tid, q):
        tid = tid.lower()
        tok = self.db.execute("SELECT * FROM tokens WHERE id=?", (tid,)).fetchone()
        if not tok:
            return None
        page, limit = page_args(q, 50, 100)
        total = self.db.execute("SELECT COUNT(*) n FROM token_bal WHERE token_id=?", (tid,)).fetchone()["n"]
        rows = self.db.execute(
            "SELECT address, balance FROM token_bal WHERE token_id=? "
            "ORDER BY length(balance) DESC, balance DESC LIMIT ? OFFSET ?",
            (tid, limit, page * limit)).fetchall()
        supply = sum(int(r[0]) for r in self.db.execute(
            "SELECT balance FROM token_bal WHERE token_id=?", (tid,))) or 1
        holders = [{"rank": page * limit + i + 1, "address": r["address"],
                    "balance": fmt_units(r["balance"], tok["decimals"]),
                    "balance_units": r["balance"], "share": int(r["balance"]) / supply}
                   for i, r in enumerate(rows)]
        return {"token": self._token_pub(tok), "count": total, "page": page, "limit": limit,
                "more": (page + 1) * limit < total, "holders": holders}

    def token_transfers(self, tid, q):
        tid = tid.lower()
        if not self.db.execute("SELECT 1 FROM tokens WHERE id=?", (tid,)).fetchone():
            return None
        page, limit = page_args(q, 50, 100)
        total = self.db.execute("SELECT COUNT(*) n FROM token_xfer WHERE token_id=?", (tid,)).fetchone()["n"]
        rows = self.db.execute(
            "SELECT * FROM token_xfer WHERE token_id=? ORDER BY height DESC, idx DESC, seq DESC "
            "LIMIT ? OFFSET ?", (tid, limit, page * limit)).fetchall()
        tok = self.db.execute("SELECT decimals FROM tokens WHERE id=?", (tid,)).fetchone()
        dec = tok["decimals"] if tok else 0
        return {"count": total, "page": page, "limit": limit, "more": (page + 1) * limit < total,
                "transfers": [{"txid": r["txid"], "height": r["height"], "from": r["from_addr"],
                               "to": r["to_addr"], "amount": fmt_units(r["amount"], dec),
                               "amount_units": r["amount"], "kind": r["kind"]} for r in rows]}

    def nft_list(self, q):
        db = self.db
        page, limit = page_args(q, 50, 100)
        term = (q.get("q", [""])[0] or "").strip().lower()[:128]
        sql, args = "SELECT * FROM collections", []
        if term:
            sql += " WHERE id=? OR creator=? OR lower(name) LIKE ?"
            args = [term, term, f"%{term}%"]
        total = db.execute("SELECT COUNT(*) n FROM (" + sql + ")", args).fetchone()["n"]
        rows = db.execute(sql + " ORDER BY created_height DESC, id LIMIT ? OFFSET ?",
                          args + [limit, page * limit]).fetchall()
        return {"count": total, "page": page, "limit": limit, "more": (page + 1) * limit < total,
                "collections": [self._coll_pub(r) for r in rows]}

    def _coll_pub(self, r):
        return {"id": r["id"], "kind": r["kind"], "name": r["name"], "creator": r["creator"],
                "flags": r["flags"], "royalty_bps": r["royalty_bps"], "metadata": r["metadata"],
                "items": r["items"], "created_height": r["created_height"],
                "created_txid": r["created_txid"],
                "semi_fungible": bool(r["flags"] & 1), "soulbound": bool(r["flags"] & 2)}

    def nft_collection(self, cid, q):
        cid = cid.lower()
        r = self.db.execute("SELECT * FROM collections WHERE id=?", (cid,)).fetchone()
        if not r:
            return None
        page, limit = page_args(q, 50, 100)
        total = self.db.execute("SELECT COUNT(*) n FROM nft_items WHERE collection=?", (cid,)).fetchone()["n"]
        items = self.db.execute(
            "SELECT * FROM nft_items WHERE collection=? ORDER BY CAST(item_id AS INTEGER) LIMIT ? OFFSET ?",
            (cid, limit, page * limit)).fetchall()
        out = self._coll_pub(r)
        out.update(page=page, limit=limit, more=(page + 1) * limit < total, item_count=total,
                   item_list=[{"item_id": i["item_id"], "supply": i["supply"], "owner": i["owner"],
                               "metadata": i["metadata"], "frozen": bool(i["frozen"])} for i in items])
        return out

    def nft_item(self, cid, item_id, q):
        cid = cid.lower()
        item_id = str(int(item_id))
        coll = self.db.execute("SELECT * FROM collections WHERE id=?", (cid,)).fetchone()
        item = self.db.execute("SELECT * FROM nft_items WHERE collection=? AND item_id=?",
                               (cid, item_id)).fetchone()
        if not coll or not item:
            return None
        holds = self.db.execute(
            "SELECT address, amount FROM nft_hold WHERE collection=? AND item_id=? "
            "ORDER BY length(amount) DESC, amount DESC", (cid, item_id)).fetchall()
        page, limit = page_args(q, 50, 100)
        xfers = self.db.execute(
            "SELECT * FROM nft_xfer WHERE collection=? AND item_id=? "
            "ORDER BY height DESC, idx DESC, seq DESC LIMIT ? OFFSET ?",
            (cid, item_id, limit, page * limit)).fetchall()
        total = self.db.execute("SELECT COUNT(*) n FROM nft_xfer WHERE collection=? AND item_id=?",
                                (cid, item_id)).fetchone()["n"]
        return {"collection": self._coll_pub(coll),
                "item": {"item_id": item["item_id"], "supply": item["supply"], "owner": item["owner"],
                         "metadata": item["metadata"], "frozen": bool(item["frozen"]),
                         "created_height": item["created_height"]},
                "holders": [{"address": h["address"], "amount": h["amount"]} for h in holds],
                "transfers": [{"txid": x["txid"], "height": x["height"], "from": x["from_addr"],
                               "to": x["to_addr"], "amount": x["amount"], "kind": x["kind"]}
                              for x in xfers],
                "page": page, "more": (page + 1) * limit < total}

    def nft_transfers(self, cid, q):
        cid = cid.lower()
        if not self.db.execute("SELECT 1 FROM collections WHERE id=?", (cid,)).fetchone():
            return None
        page, limit = page_args(q, 50, 100)
        total = self.db.execute("SELECT COUNT(*) n FROM nft_xfer WHERE collection=?", (cid,)).fetchone()["n"]
        rows = self.db.execute(
            "SELECT * FROM nft_xfer WHERE collection=? ORDER BY height DESC, idx DESC, seq DESC "
            "LIMIT ? OFFSET ?", (cid, limit, page * limit)).fetchall()
        return {"count": total, "page": page, "limit": limit, "more": (page + 1) * limit < total,
                "transfers": [{"txid": r["txid"], "height": r["height"], "item_id": r["item_id"],
                               "from": r["from_addr"], "to": r["to_addr"], "amount": r["amount"],
                               "kind": r["kind"]} for r in rows]}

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
            if self.db.execute("SELECT 1 FROM tokens WHERE id=?", (term,)).fetchone():
                return {"type": "token", "ref": term}
            if self.db.execute("SELECT 1 FROM collections WHERE id=?", (term,)).fetchone():
                return {"type": "nft", "ref": term}
            return {"type": "tx", "ref": term} if self.tx(term) else None
        if self.db.execute("SELECT 1 FROM tokens WHERE id=?", (term,)).fetchone():
            return {"type": "token", "ref": term}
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
            if p == ["holders"]:
                return api.holders(q)
            if p == ["tokens"]:
                return api.token_list(q)
            if len(p) == 2 and p[0] == "token":
                return api.token(p[1])
            if len(p) == 3 and p[0] == "token" and p[2] == "holders":
                return api.token_holders(p[1], q)
            if len(p) == 3 and p[0] == "token" and p[2] == "transfers":
                return api.token_transfers(p[1], q)
            if p == ["nfts"]:
                return api.nft_list(q)
            if len(p) == 2 and p[0] == "nft":
                return api.nft_collection(p[1], q)
            if len(p) == 3 and p[0] == "nft" and p[2] == "transfers":
                return api.nft_transfers(p[1], q)
            if len(p) == 3 and p[0] == "nft":
                return api.nft_item(p[1], p[2], q)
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

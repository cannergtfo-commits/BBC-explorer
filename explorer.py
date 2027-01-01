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
SCHEMA_VERSION = "3"  # 3: contract-driven Module-2 NFT events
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


# ---------------------------------------------------------------------------
# Contract-driven native Module-2 NFTs.
#
# Native modules emit no events of their own, so when a contract calls Module 2
# (create collection, mint, transfer, ...) the receipt only carries the events the
# contract chose to emit. The BBC NFT launchpad (`bbc-nft-mint`, e.g. Imperial
# Tesserae) and the BBC NFT marketplace (`bbc-nft-market`) emit the events below;
# layouts match `bbc-nft-indexer` codec.rs. Topics are ASCII names, zero padded.
# ---------------------------------------------------------------------------
TOPIC_MINT_CONFIGURED = topic32("MintConfigured")
TOPIC_COLLECTION_CREATED = topic32("CollectionCreated")
TOPIC_MINTED = topic32("Minted")
TOPIC_LISTING_CREATED = topic32("ListingCreated")
TOPIC_LISTING_CANCELLED = topic32("ListingCancelled")
TOPIC_ITEM_SOLD = topic32("ItemSold")
TOPIC_AUCTION_CREATED = topic32("AuctionCreated")
TOPIC_AUCTION_CANCELLED = topic32("AuctionCancelled")
TOPIC_AUCTION_SETTLED = topic32("AuctionSettled")
TOPIC_OFFER_MADE = topic32("OfferMade")
TOPIC_OFFER_INTENT_SET = topic32("OfferIntentSet")
TOPIC_OFFER_INTENT_CANCELLED = topic32("OfferIntentCancelled")
TOPIC_OFFER_ACCEPTED = topic32("OfferAccepted")


def _event_contract(ev, hrp):
    """Emitting contract as a bech32m address (RPC sends bech32m; raw hex accepted too)."""
    c = (ev.get("contract") or "").strip()
    if looks_like_hex64(c):
        return addr_of(hrp, bytes.fromhex(c))
    return c if looks_like_address(c.lower()) else None


def _ascii_tail(b, o, n):
    raw = b[o:o + n]
    if len(raw) != n:
        raise ValueError("short")
    return raw.decode("ascii")


def parse_module2_contract_event(ev, hrp):
    """Decode launchpad / marketplace events that reflect native Module-2 state changes.

    Returns a dict with "ev" naming the decoded event, or None. Never raises.
    """
    topic = (ev.get("topic") or "").lower()
    contract = _event_contract(ev, hrp)
    if not contract:
        return None
    try:
        d = bytes.fromhex(ev.get("data") or "")
    except ValueError:
        return None
    a = lambda raw: None if raw == ZERO32 else addr_of(hrp, raw)
    try:
        if topic == TOPIC_MINT_CONFIGURED and len(d) == 186:
            # treasury[32] coll[32] price u128 max_supply u64 royalty_bps u16 seed[32] provenance[32] salt[32]
            return {"ev": "mint_configured", "contract": contract, "treasury": addr_of(hrp, d[0:32]),
                    "collection": d[32:64].hex(),
                    "royalty_bps": int.from_bytes(d[88:90], "little")}
        if topic == TOPIC_COLLECTION_CREATED and len(d) >= 35:
            # coll[32] name_len u8 name base_uri_len u16 base_uri
            nl = d[32]
            name = _ascii_tail(d, 33, nl)
            o = 33 + nl
            ul = int.from_bytes(d[o:o + 2], "little")
            if o + 2 + ul != len(d) or len(d) < o + 2:
                return None
            uri = d[o + 2:]
            # the launchpad stores hash(base_uri) as the collection metadata
            return {"ev": "collection_created", "contract": contract, "collection": d[0:32].hex(),
                    "name": name, "base_uri": uri.decode("ascii", "replace"),
                    "metadata": hashlib.sha3_256(uri).hexdigest()}
        if topic == TOPIC_MINTED and len(d) >= 98:
            # coll[32] id u64 minter[32] price u128 remaining u64 uri_len u16 uri
            ul = int.from_bytes(d[96:98], "little")
            if 98 + ul != len(d):
                return None
            uri = d[98:]
            return {"ev": "minted", "contract": contract, "collection": d[0:32].hex(),
                    "item_id": str(int.from_bytes(d[32:40], "little")),
                    "to": a(d[40:72]), "metadata": hashlib.sha3_256(uri).hexdigest(),
                    "metadata_uri": uri.decode("ascii", "replace")}
        if topic in (TOPIC_LISTING_CREATED, TOPIC_AUCTION_CREATED):
            # listing: id u64 seller[32] coll[32] item u64 price u128 (96)
            # auction: id u64 seller[32] coll[32] item u64 reserve u128 min_inc u16 start u64 end u64 (114)
            if len(d) != (96 if topic == TOPIC_LISTING_CREATED else 114):
                return None
            return {"ev": "escrow_open", "contract": contract,
                    "kind": "listing" if topic == TOPIC_LISTING_CREATED else "auction",
                    "ref": str(int.from_bytes(d[0:8], "little")), "seller": a(d[8:40]),
                    "collection": d[40:72].hex(), "item_id": str(int.from_bytes(d[72:80], "little"))}
        if topic == TOPIC_OFFER_MADE and len(d) == 104:
            # offer_id u64 buyer[32] coll[32] item u64 amount u128 expires u64
            return {"ev": "escrow_open", "contract": contract, "kind": "offer",
                    "ref": str(int.from_bytes(d[0:8], "little")), "seller": None,
                    "collection": d[40:72].hex(), "item_id": str(int.from_bytes(d[72:80], "little"))}
        if topic == TOPIC_OFFER_INTENT_SET and len(d) == 40:
            # offer_id u64 seller[32]
            return {"ev": "escrow_seller", "contract": contract, "kind": "offer",
                    "ref": str(int.from_bytes(d[0:8], "little")), "seller": a(d[8:40])}
        if topic in (TOPIC_LISTING_CANCELLED, TOPIC_AUCTION_CANCELLED, TOPIC_OFFER_INTENT_CANCELLED):
            if len(d) != 8:
                return None
            kind = {TOPIC_LISTING_CANCELLED: "listing", TOPIC_AUCTION_CANCELLED: "auction",
                    TOPIC_OFFER_INTENT_CANCELLED: "offer"}[topic]
            return {"ev": "escrow_cancel", "contract": contract, "kind": kind,
                    "ref": str(int.from_bytes(d[0:8], "little"))}
        if topic in (TOPIC_ITEM_SOLD, TOPIC_AUCTION_SETTLED, TOPIC_OFFER_ACCEPTED) and len(d) == 192:
            # id u64 seller[32] buyer/winner[32] coll[32] item u64 price u128 royalty u128 fee u128 creator[32]
            return {"ev": "escrow_settled", "contract": contract,
                    "ref": str(int.from_bytes(d[0:8], "little")), "seller": a(d[8:40]),
                    "buyer": a(d[40:72]), "collection": d[72:104].hex(),
                    "item_id": str(int.from_bytes(d[104:112], "little"))}
    except (ValueError, IndexError, struct.error):
        return None
    return None


def looks_like_hex64(s):
    s = (s or "").lower()
    return len(s) == 64 and all(c in HEX64 for c in s)


MAX_PAGE = 100_000  # public hardening: bounds OFFSET scans and oversized integers


def page_num(v):
    """Parse a page index, clamped to [0, MAX_PAGE]; rejects absurdly long numbers early."""
    v = str(v).strip()
    if len(v) > 12:
        raise ValueError("page too large")
    return max(0, min(MAX_PAGE, int(v)))


def page_args(q, default=25, cap=100):
    page = page_num(q.get("page", ["0"])[0])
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
CREATE TABLE IF NOT EXISTS real_balance(address TEXT PRIMARY KEY, balance TEXT,
  checked_height INTEGER, checked_at INTEGER, touched INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS payout_scan(txid TEXT PRIMARY KEY, n INTEGER);
CREATE TABLE IF NOT EXISTS internal_xfer(
  txid TEXT, seq INTEGER, height INTEGER, idx INTEGER, from_addr TEXT, to_addr TEXT,
  amount TEXT, kind TEXT, batch_id TEXT, PRIMARY KEY(txid, seq));
CREATE INDEX IF NOT EXISTS internal_xfer_to ON internal_xfer(to_addr, height DESC, idx DESC);
CREATE INDEX IF NOT EXISTS internal_xfer_from ON internal_xfer(from_addr, height DESC, idx DESC);
CREATE INDEX IF NOT EXISTS internal_xfer_h ON internal_xfer(height);
CREATE TABLE IF NOT EXISTS internal_scan(txid TEXT PRIMARY KEY, height INTEGER, n INTEGER, ok INTEGER);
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
CREATE TABLE IF NOT EXISTS nft_escrow(
  contract TEXT, kind TEXT, ref TEXT, collection TEXT, item_id TEXT, seller TEXT,
  PRIMARY KEY(contract, kind, ref));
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


def _schema_current(db):
    try:
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"blocks", "txs", "holders", "real_balance", "payout_scan", "asset_ops"} <= names:
            return False
        if "events" not in _table_cols(db, "txs"):
            return False
        ver = db.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()
        if not ver or ver[0] != SCHEMA_VERSION:
            return False
        for r in db.execute("PRAGMA table_info(real_balance)"):
            if r[1] == "balance" and r[3]:
                return False
        return True
    except sqlite3.Error:
        return False


def _ensure_internal_tables(db):
    """Additive tables for internal (contract-executed) payments; never triggers a rebuild."""
    have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if {"internal_xfer", "internal_scan", "token_event_scan", "contract_token_meta", "real_token_bal"} <= have:
        return
    db.executescript("""
CREATE TABLE IF NOT EXISTS internal_xfer(
  txid TEXT, seq INTEGER, height INTEGER, idx INTEGER, from_addr TEXT, to_addr TEXT,
  amount TEXT, kind TEXT, batch_id TEXT, PRIMARY KEY(txid, seq));
CREATE INDEX IF NOT EXISTS internal_xfer_to ON internal_xfer(to_addr, height DESC, idx DESC);
CREATE INDEX IF NOT EXISTS internal_xfer_from ON internal_xfer(from_addr, height DESC, idx DESC);
CREATE INDEX IF NOT EXISTS internal_xfer_h ON internal_xfer(height);
CREATE TABLE IF NOT EXISTS internal_scan(txid TEXT PRIMARY KEY, height INTEGER, n INTEGER, ok INTEGER);
CREATE TABLE IF NOT EXISTS token_event_scan(txid TEXT PRIMARY KEY, height INTEGER, n INTEGER, ok INTEGER);
CREATE TABLE IF NOT EXISTS contract_token_meta(
  contract TEXT, ref TEXT, token_id TEXT, extra TEXT, PRIMARY KEY(contract, ref));
CREATE TABLE IF NOT EXISTS real_token_bal(
  token_id TEXT, address TEXT, balance TEXT, checked_height INTEGER, checked_at INTEGER,
  PRIMARY KEY(token_id, address));
CREATE INDEX IF NOT EXISTS ix_txfer_txid ON token_xfer(txid);
CREATE INDEX IF NOT EXISTS ix_txfer_from ON token_xfer(from_addr, height DESC, idx DESC);
CREATE INDEX IF NOT EXISTS ix_txfer_to ON token_xfer(to_addr, height DESC, idx DESC);
CREATE INDEX IF NOT EXISTS ix_rtbal_tok ON real_token_bal(token_id);
CREATE INDEX IF NOT EXISTS ix_rtbal_addr ON real_token_bal(address);
""")
    db.commit()


def open_db(path):
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    if _schema_current(db):
        _ensure_internal_tables(db)
        return db  # read-only check; avoids competing for the write lock on every new request thread
    db.executescript(SCHEMA)
    migrate_db(db)
    # real_balance.balance must be nullable: a discovered address has no balance until checked.
    for r in db.execute("PRAGMA table_info(real_balance)").fetchall():
        if r[1] == "balance" and r[3]:
            db.executescript("ALTER TABLE real_balance RENAME TO real_balance_old;"
                             "CREATE TABLE real_balance(address TEXT PRIMARY KEY, balance TEXT,"
                             " checked_height INTEGER, checked_at INTEGER, touched INTEGER NOT NULL DEFAULT 0);"
                             "INSERT INTO real_balance SELECT * FROM real_balance_old;"
                             "DROP TABLE real_balance_old;")
            db.commit()
    _ensure_internal_tables(db)
    return db


# --------------------------------------------------------------------------- real balances
# The holders list is ranked by the node's own account balances (bbc_getAccount, the same
# source the address page uses), not by the derived holders/holder_delta index. The derived
# index misses value moved inside contracts (pool payout batches pay workers internally) and
# transactions missing from the index, so its ordering drifts from the chain.
REAL_REFRESH_SECS = 60      # every known address is re-read from the node about this often
REAL_CYCLE_PAUSE = 5        # pause between full refresh passes
REAL_TOUCH_BATCH = 40       # addresses touched by new blocks are re-read promptly


def payout_recipients(raw_hex, hrp):
    """Recipients of a pool payout-batch call (contract call, entry 'distribute').

    Call args: u64 batch id, then N * (32-byte recipient || u128 amount)."""
    b = bytes.fromhex(raw_hex)
    if len(b) < 93 or b[92] != 3:
        return []
    o = 93 + 48
    elen, = struct.unpack_from("<I", b, o)
    o += 4
    if b[o:o + elen] != b"distribute":
        return []
    o += elen
    alen, = struct.unpack_from("<I", b, o)
    args = b[o + 4:o + 4 + alen]
    out = []
    p = 8
    while p + 48 <= len(args):
        out.append(bech32m_encode(hrp, args[p:p + 32]))
        p += 48
    return out


# --------------------------------------------------------------------------- internal payments
# Pool payout batches are contract calls: the operator sends the batch total to the payout
# contract, and the contract forwards each share with an internal transfer. The node exposes
# no traces, internal transfers or historical balances (bbc_simulate only runs against the
# current head and rejects old transactions as Expired), and the receipt's PayoutBatch event
# carries only batch id, recipient count and total. The per-recipient payments are therefore
# recovered from the call arguments, and cross-checked against the PayoutBatch event and the
# attached call value (the contract requires sum(amounts) == value).
POOL_CONTRACTS = {
    "bbc1qzw2mqmtsu49xgawxea2ccysukvzdmve5vm4llqftq86lz4cqu5axfcrwca": "Pool #1",
    "bbc1qr8t7mg5r3nlmj083ahze76sut36wm35gvn7sjmy2f86fw6f9edd7e6n2lk": "Pool #2",
}
TOPIC_PAYOUT_BATCH = topic32("PayoutBatch")
INTERNAL_BACKFILL_BATCH = 24   # historical payout txs fetched per indexer loop (node rps is shared)


def payout_batch_events(events):
    """PayoutBatch events: (contract, batch_id, recipient_count, total)."""
    out = []
    for ev in events or []:
        if (ev.get("topic") or "").lower() != TOPIC_PAYOUT_BATCH:
            continue
        try:
            d = bytes.fromhex(ev.get("data") or "")
        except ValueError:
            continue
        if len(d) < 28:
            continue
        out.append((ev.get("contract"), int.from_bytes(d[0:8], "little"),
                    int.from_bytes(d[8:12], "little"), int.from_bytes(d[12:28], "little")))
    return out


def decode_distribute(raw_hex, hrp):
    """(batch_id, [(recipient, amount)]) from a pool 'distribute' call, or None."""
    b = bytes.fromhex(raw_hex)
    if len(b) < 93 or b[92] != 3:
        return None
    o = 93 + 48
    elen, = struct.unpack_from("<I", b, o)
    o += 4
    if elen > 64 or b[o:o + elen] != b"distribute":
        return None
    o += elen
    alen, = struct.unpack_from("<I", b, o)
    args = b[o + 4:o + 4 + alen]
    if len(args) != alen or len(args) < 8 + 48 or (len(args) - 8) % 48:
        return None
    batch = int.from_bytes(args[:8], "little")
    out = []
    for p in range(8, len(args), 48):
        out.append((bech32m_encode(hrp, args[p:p + 32]), int.from_bytes(args[p + 32:p + 48], "little")))
    return batch, out


def pool_payout_transfers(raw_hex, hrp, to_addr, value, status, events):
    """Internal BBC payments made by a pool payout call.

    Returns (payments, None) or (None, reason). payments is a list of dicts."""
    try:
        dec = decode_distribute(raw_hex, hrp)
    except (struct.error, IndexError, ValueError):
        return None, "undecodable"
    if dec is None:
        return None, "not a distribute call"
    if status != "success":
        return [], None
    batch, recs = dec
    total = sum(a for _, a in recs)
    if value is not None and int(value) != total:
        return None, "call value differs from recipient total"
    evs = payout_batch_events(events)
    if evs:
        match = [e for e in evs if e[1] == batch and e[2] == len(recs) and e[3] == total
                 and (not e[0] or not to_addr or e[0] == to_addr)]
        if not match:
            return None, "PayoutBatch event differs from call arguments"
    elif to_addr not in POOL_CONTRACTS:
        return None, "no PayoutBatch event"
    return [{"seq": i, "from": to_addr, "to": a, "amount": str(amt), "kind": "pool_payout",
             "batch_id": str(batch)} for i, (a, amt) in enumerate(recs)], None


def is_payout_candidate(action, entry, to_addr, events):
    if action != 3 or entry != "distribute":
        return False
    return to_addr in POOL_CONTRACTS or bool(payout_batch_events(events))


KNOWN_ADDRESSES = {
    "bbc1qzw2mqmtsu49xgawxea2ccysukvzdmve5vm4llqftq86lz4cqu5axfcrwca": {
        "label": "Pool #1 Payout Contract", "category": "pool", "url": "https://pool.blazarforce.net",
    },
    "bbc1qzrdhym0rqwmwf53mhqfhpt7kg3dlg5utuqmzf5m323qfsjl96hysqtaem4": {
        "label": "Pool #1 Payout Wallet", "category": "pool", "url": "https://pool.blazarforce.net",
    },
    "bbc1qr8t7mg5r3nlmj083ahze76sut36wm35gvn7sjmy2f86fw6f9edd7e6n2lk": {
        "label": "Pool #2 Payout Contract", "category": "pool", "url": "https://pool2.blazarforce.net",
    },
    "bbc1qqr3padpy5kt3wa03qrwajxx52mw03mhydf3jy7wxt2r2r4p55jfgf0cjzc": {
        "label": "Pool #2 Payout Wallet", "category": "pool", "url": "https://pool2.blazarforce.net",
    },
    "bbc1qz4v3tjuhjyy35e2amnmgy2yfn5j0mk7xgnr33y0mprujx5qq8gnukj2ygx": {
        "label": "Staking Rewards Contract", "category": "staking", "url": "https://staking.blazarforce.net",
    },
    "bbc1qr3yp5stldzelhz56vkqy409dysfv08eh3qm9aks3y4fsk5ltqehz603sje": {
        "label": "Staking Publisher", "category": "staking", "url": "https://staking.blazarforce.net",
    },
    "bbc1qq55qnd0agznxverlg7j87egwtcg6dss0cvwcn9f9l0c3skm36e3cz82pl4": {
        "label": "QK Rewards Claim Contract", "category": "contract",
    },
    "bbc1qrt53ctqh6vvzpea9rhmu555df8jv0jvm4vjq8lrz6aalcvvlkwtsrx5l0h": {
        "label": "BBC DEX Contract", "category": "contract",
    },
    "bbc1qzutl5ahtwr637jdyz7htdr0cpvwufldtd35ej8vyfur707y50ydumcxyjw": {
        "label": "QK Treasury / Creator", "category": "treasury",
    },
    "bbc1qp4j2e9eejpff4cltx9lmtkqnmnndjnt0sd0wca5qrzz2fcejkc0zz7kt4g": {
        "label": "NFT Launchpad Contract", "category": "contract",
    },
    "bbc1qprvyfjg42js69gmz4pm44apf4shkth3zwvra2x2nedp4na45muecf0aqxr": {
        "label": "NFT Marketplace Contract", "category": "contract",
    },
    "bbc1qq489j5y9ee57g85psuj0n39fwzrnxpc93g9qfkfnd820055hhyy22lkpmu": {
        "label": "NFT Collection Offers", "category": "contract",
    },
    "bbc1qpwczfg2hunmlzql29t9l2m39qtzg4n0ar4xs4t0trwdxqefxw977c42uss": {
        "label": "HTLC Bridge Contract", "category": "contract",
    },
}

ZERO32_HEX = "00" * 32
TOPIC_CAMPAIGN_OPENED = topic32("CampaignOpened")
TOPIC_REWARD_CLAIMED = topic32("RewardClaimed")
TOPIC_CLAIM_INIT = topic32("Init")
TOPIC_CLAIM = topic32("Claim")
TOPIC_DEX_SWAP = topic32("Swap")
TOPIC_DEX_MINT = topic32("Mint")
TOPIC_DEX_BURN = topic32("Burn")
TOKEN_BACKFILL_BATCH = 200
TOKEN_EVENT_SEQ_BASE = 1000

_MAINNET_CONTRACT_TOKEN_FALLBACK = {
    ("bbc1qz4v3tjuhjyy35e2amnmgy2yfn5j0mk7xgnr33y0mprujx5qq8gnukj2ygx", "campaign:1"):
        "4382b24a92d2b295d1799f6c1aae4dc1a0e39b8e25468cc643ec1ef9a24dd298",
    ("bbc1qq55qnd0agznxverlg7j87egwtcg6dss0cvwcn9f9l0c3skm36e3cz82pl4", "token"):
        "4382b24a92d2b295d1799f6c1aae4dc1a0e39b8e25468cc643ec1ef9a24dd298",
}


def dex_pool_id(token_id_hex):
    """BBC DEX pool id = tagged_hash('BBC/v1/contract-hash', ZERO32 || token_id)."""
    return tagged_hash("BBC/v1/contract-hash", bytes(32), bytes.fromhex(token_id_hex)).hex()


def _meta_token_get(db, contract, ref):
    r = db.execute("SELECT token_id FROM contract_token_meta WHERE contract=? AND ref=?",
                   (contract, ref)).fetchone()
    if r and r["token_id"]:
        return r["token_id"]
    return _MAINNET_CONTRACT_TOKEN_FALLBACK.get((contract, ref))


def _meta_token_set(db, contract, ref, token_id, extra=""):
    db.execute("INSERT OR REPLACE INTO contract_token_meta VALUES(?,?,?,?)",
               (contract, ref, token_id.lower(), extra))


def dex_pool_token(db, contract, pool_id_hex):
    """Resolve a BBC DEX pool_id to its non-BBC module-1 token_id."""
    pool_id_hex = pool_id_hex.lower()
    cached = _meta_token_get(db, contract, f"pool:{pool_id_hex}")
    if cached:
        return cached
    for r in db.execute("SELECT id FROM tokens"):
        tid = (r["id"] or "").lower()
        if looks_like_hex64(tid):
            try:
                if dex_pool_id(tid) == pool_id_hex:
                    _meta_token_set(db, contract, f"pool:{pool_id_hex}", tid)
                    return tid
            except ValueError:
                continue
    return None


def _decode_dex_pair_args(raw_hex):
    """Extract (asset_a_hex, asset_b_hex) from DEX add_liquidity/remove_liquidity calldata."""
    if not raw_hex:
        return None
    try:
        b = bytes.fromhex(raw_hex)
        o = 1 + 4 + 32 + 8 + 8 + 16 + 16 + 8 + 16
        if o >= len(b) or b[o] != 3:
            return None
        o += 1 + 32 + 16
        elen = struct.unpack_from("<H", b, o)[0]
        o += 2 + elen
        alen = struct.unpack_from("<I", b, o)[0]
        o += 4
        if alen < 64 or o + 64 > len(b):
            return None
        return b[o:o + 32].hex(), b[o + 32:o + 64].hex()
    except Exception:
        return None


def decode_contract_token_events(db, hrp, sender, to_addr, tx_amount, status, events, raw_hex=None):
    """Decode contract-emitted module-1 token movements (Staking, QK Claim, BBC DEX)."""
    if status != "success" or not events:
        return []
    out = []
    pair_args = None
    for ev in events:
        topic = (ev.get("topic") or "").lower()
        contract = _event_contract(ev, hrp)
        if not contract:
            continue
        try:
            d = bytes.fromhex(ev.get("data") or "")
        except ValueError:
            continue
        if topic == TOPIC_CAMPAIGN_OPENED and len(d) >= 88:
            cid, o = _u64(d, 0)
            sponsor_raw, o = _b32(d, o)
            tid_raw, o = _b32(d, o)
            budget, o = _u128(d, o)
            tid = tid_raw.hex()
            if tid != ZERO32_HEX:
                _meta_token_set(db, contract, f"campaign:{cid}", tid)
                if budget > 0:
                    out.append({
                        "token_id": tid, "from": addr_of(hrp, sponsor_raw),
                        "to": contract, "amount": str(budget), "kind": "campaign_fund",
                    })
        elif topic == TOPIC_REWARD_CLAIMED and len(d) >= 64:
            cid, o = _u64(d, 0)
            _epoch, o = _u64(d, o)
            claimer_raw, o = _b32(d, o)
            amount, o = _u128(d, o)
            tid = _meta_token_get(db, contract, f"campaign:{cid}")
            if tid and amount > 0:
                out.append({
                    "token_id": tid, "from": contract,
                    "to": addr_of(hrp, claimer_raw), "amount": str(amount), "kind": "reward_claim",
                })
        elif topic == TOPIC_CLAIM_INIT and len(d) == 64:
            tid = d[32:64].hex()
            if tid != ZERO32_HEX:
                _meta_token_set(db, contract, "token", tid)
        elif topic == TOPIC_CLAIM and len(d) >= 48:
            recip_raw, o = _b32(d, 0)
            amount, o = _u128(d, o)
            tid = _meta_token_get(db, contract, "token")
            if tid and amount > 0:
                out.append({
                    "token_id": tid, "from": contract,
                    "to": addr_of(hrp, recip_raw), "amount": str(amount), "kind": "reward_claim",
                })
        elif topic == TOPIC_DEX_SWAP and len(d) >= 128:
            pool_id = d[0:32].hex()
            asset_in = d[32:64].hex()
            amount_in, _ = _u128(d, 64)
            amount_out, _ = _u128(d, 80)
            recip = addr_of(hrp, d[96:128])
            if asset_in != ZERO32_HEX and amount_in > 0:
                _meta_token_set(db, contract, f"pool:{pool_id}", asset_in)
                out.append({
                    "token_id": asset_in, "from": sender,
                    "to": contract, "amount": str(amount_in), "kind": "swap_in",
                })
            elif asset_in == ZERO32_HEX and amount_out > 0:
                tid = dex_pool_token(db, contract, pool_id)
                if tid:
                    out.append({
                        "token_id": tid, "from": contract,
                        "to": recip, "amount": str(amount_out), "kind": "swap_out",
                    })
        elif topic in (TOPIC_DEX_MINT, TOPIC_DEX_BURN) and len(d) >= 96:
            pool_id = d[0:32].hex()
            owner = addr_of(hrp, d[32:64])
            amt_a, _ = _u128(d, 64)
            amt_b, _ = _u128(d, 80)
            shares = _u128(d, 96)[0] if len(d) >= 112 else 0
            tid = dex_pool_token(db, contract, pool_id)
            if not tid:
                continue
            if pair_args is None and raw_hex:
                pair_args = _decode_dex_pair_args(raw_hex) or ()
            tok_amt = None
            if pair_args and len(pair_args) == 2:
                a_hex, b_hex = pair_args
                if a_hex == tid:
                    tok_amt = amt_a
                elif b_hex == tid:
                    tok_amt = amt_b
            if tok_amt is None and topic == TOPIC_DEX_MINT:
                bbc_sent = int(tx_amount or 0)
                if amt_a == bbc_sent and amt_b != bbc_sent:
                    tok_amt = amt_b
                elif amt_b == bbc_sent and amt_a != bbc_sent:
                    tok_amt = amt_a
                elif bbc_sent > 0 and amt_a <= bbc_sent < amt_b:
                    tok_amt = amt_b
                elif bbc_sent > 0 and amt_b <= bbc_sent < amt_a:
                    tok_amt = amt_a
            if tok_amt and tok_amt > 0:
                if topic == TOPIC_DEX_MINT:
                    out.append({
                        "token_id": tid, "from": sender,
                        "to": contract, "amount": str(tok_amt), "kind": "liquidity_add",
                    })
                else:
                    out.append({
                        "token_id": tid, "from": contract,
                        "to": owner, "amount": str(tok_amt), "kind": "liquidity_remove",
                    })
            if shares > 0:
                out.append({
                    "token_id": pool_id,
                    "from": None if topic == TOPIC_DEX_MINT else owner,
                    "to": owner if topic == TOPIC_DEX_MINT else None,
                    "amount": str(shares),
                    "kind": "lp_mint" if topic == TOPIC_DEX_MINT else "lp_burn",
                    "_lp": {"dex": contract, "pair_token_id": tid},
                })
    return out


def _ensure_lp_token(db, dex_contract, pool_id, pair_tid, height, txid):
    """Register or update a BBC DEX LP share token in the tokens table."""
    base = db.execute("SELECT symbol, name, decimals FROM tokens WHERE id=?", (pair_tid,)).fetchone()
    sym_base = (base["symbol"] if base and base["symbol"] else pair_tid[:8].upper())
    name_base = (base["name"] if base and base["name"] else sym_base)
    lp_sym = f"{sym_base}/BBC LP"
    lp_name = f"{name_base} / BBC LP Shares"
    row = db.execute("SELECT created_height, created_txid FROM tokens WHERE id=?", (pool_id,)).fetchone()
    if not row:
        db.execute(
            "INSERT INTO tokens VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pool_id, "lp", lp_sym, lp_name, 18, dex_contract, "0", "0", 0, 0, "0", height, txid, 0),
        )
    elif row["created_height"] is None or height < row["created_height"]:
        db.execute(
            "UPDATE tokens SET created_height=?, created_txid=?, symbol=?, name=? WHERE id=?",
            (height, txid, lp_sym, lp_name, pool_id),
        )
    _meta_token_set(db, dex_contract, f"pool:{pool_id}", pair_tid,
                    extra=json.dumps({"pair_token_id": pair_tid, "pair_symbol": sym_base, "dex": dex_contract}))


def _recompute_lp_token_state(db, pool_id):
    """Idempotently recompute LP token_bal, holders, and total_supply from token_xfer (order-independent)."""
    bals = {}
    supply = 0
    for r in db.execute(
        "SELECT from_addr, to_addr, amount FROM token_xfer WHERE token_id=? ORDER BY height ASC, idx ASC, seq ASC",
        (pool_id,),
    ):
        amt = int(r["amount"] or 0)
        frm, to = r["from_addr"], r["to_addr"]
        if not frm and to:
            supply += amt
            bals[to] = bals.get(to, 0) + amt
        elif frm and not to:
            supply = max(0, supply - amt)
            bals[frm] = max(0, bals.get(frm, 0) - amt)
        elif frm and to:
            bals[frm] = max(0, bals.get(frm, 0) - amt)
            bals[to] = bals.get(to, 0) + amt
    db.execute("DELETE FROM token_bal WHERE token_id=?", (pool_id,))
    holders = 0
    for addr, bal in bals.items():
        if bal > 0:
            db.execute("INSERT INTO token_bal VALUES(?,?,?)", (pool_id, addr, str(bal)))
            holders += 1
    db.execute("UPDATE tokens SET total_supply=?, holders=? WHERE id=?", (str(supply), holders, pool_id))


def record_contract_token_transfers(db, hrp, height, idx, txid, sender, to_addr, tx_amount,
                                    status, events, raw_hex=None):
    """Persist decoded contract-emitted token transfers idempotently."""
    xfers = decode_contract_token_events(db, hrp, sender, to_addr, tx_amount, status, events, raw_hex)
    db.execute("DELETE FROM token_xfer WHERE txid=? AND seq>=?", (txid, TOKEN_EVENT_SEQ_BASE))
    lp_touched = set()
    for i, x in enumerate(xfers):
        lp = x.get("_lp")
        if lp:
            _ensure_lp_token(db, lp["dex"], x["token_id"], lp["pair_token_id"], height, txid)
            lp_touched.add(x["token_id"])
        db.execute(
            "INSERT OR REPLACE INTO token_xfer VALUES(?,?,?,?,?,?,?,?,?)",
            (height, idx, TOKEN_EVENT_SEQ_BASE + i, txid, x["token_id"],
             x["from"], x["to"], x["amount"], x["kind"]),
        )
    for pool_id in lp_touched:
        _recompute_lp_token_state(db, pool_id)
    db.execute(
        "INSERT OR REPLACE INTO token_event_scan VALUES(?,?,?,?)",
        (txid, height, len(xfers), 1),
    )
    return len(xfers)


def record_internal(db, hrp, height, idx, txid, raw_hex, to_addr, value, status, events):
    pays, why = pool_payout_transfers(raw_hex, hrp, to_addr, value, status, events)
    db.execute("DELETE FROM internal_xfer WHERE txid=?", (txid,))
    if pays is None:
        db.execute("INSERT OR REPLACE INTO internal_scan VALUES(?,?,?,0)", (txid, height, 0))
        print(f"internal: payout tx {txid[:12]} at {height} not indexed: {why}", flush=True)
        return 0
    for p in pays:
        db.execute("INSERT OR REPLACE INTO internal_xfer VALUES(?,?,?,?,?,?,?,?,?)",
                   (txid, p["seq"], height, idx, p["from"], p["to"], p["amount"], p["kind"], p["batch_id"]))
    db.execute("INSERT OR REPLACE INTO internal_scan VALUES(?,?,?,1)", (txid, height, len(pays)))
    return len(pays)


def known_addresses_sql():
    return """
    INSERT OR IGNORE INTO real_balance(address) SELECT address FROM coinbase WHERE address IS NOT NULL AND address != '';
    INSERT OR IGNORE INTO real_balance(address) SELECT sender FROM txs WHERE sender IS NOT NULL AND sender != '';
    INSERT OR IGNORE INTO real_balance(address) SELECT to_addr FROM txs WHERE to_addr IS NOT NULL AND to_addr != '';
    INSERT OR IGNORE INTO real_balance(address) SELECT contract_address FROM txs WHERE contract_address IS NOT NULL AND contract_address != '';
    INSERT OR IGNORE INTO real_balance(address) SELECT address FROM addr_tx WHERE address IS NOT NULL AND address != '';
    INSERT OR IGNORE INTO real_balance(address) SELECT address FROM holders;
    INSERT OR IGNORE INTO real_balance(address) SELECT miner FROM blocks WHERE miner IS NOT NULL AND miner != '';
    """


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
        db.execute("UPDATE tokens SET total_supply=? WHERE id=?", (str(supply), op["id"]))
        db.execute("INSERT OR REPLACE INTO token_xfer VALUES(?,?,?,?,?,?,?,?,?)", (
            op["height"], op["idx"], op["seq"], op["txid"], op["id"], op.get("from"), op.get("to"),
            op["amount"], op.get("kind_xfer") or kind))
        _token_holders(db, op["id"])
    elif kind == "coll_create":
        row = db.execute("SELECT * FROM collections WHERE id=?", (op["id"],)).fetchone()
        if not row:
            db.execute("INSERT INTO collections VALUES(?,?,?,?,?,?,?,?,?,?)", (
                op["id"], op.get("kind", "native"), op.get("name") or "", op.get("creator"),
                int(op.get("flags") or 0), int(op.get("royalty_bps") or 0), op.get("metadata") or "",
                op.get("height"), op.get("txid"), 0))
        elif op.get("fill"):
            # contract-created collection announced by several events (e.g. MintConfigured
            # carries the royalty, CollectionCreated the name): fill fields still unknown.
            sets, vals = [], []
            for col in ("name", "metadata"):
                if not row[col] and op.get(col):
                    sets.append(f"{col}=?")
                    vals.append(op[col])
            if not row["royalty_bps"] and op.get("royalty_bps"):
                sets.append("royalty_bps=?")
                vals.append(int(op["royalty_bps"]))
            if sets:
                db.execute(f"UPDATE collections SET {', '.join(sets)} WHERE id=?", vals + [op["id"]])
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
    elif kind == "escrow_set":
        db.execute("INSERT OR REPLACE INTO nft_escrow VALUES(?,?,?,?,?,?)", (
            op["contract"], op["escrow_kind"], op["ref"], op.get("collection"), op.get("item_id"),
            op.get("seller")))
    elif kind == "escrow_seller":
        db.execute("UPDATE nft_escrow SET seller=? WHERE contract=? AND kind=? AND ref=?", (
            op.get("seller"), op["contract"], op["escrow_kind"], op["ref"]))
    elif kind == "offer_close":
        db.execute("UPDATE nft_offers SET status=? WHERE id=?", (op.get("status") or "closed", op["id"]))


def record_op(db, height, seq, op):
    op = dict(op, height=height, seq=seq)
    db.execute("INSERT OR REPLACE INTO asset_ops VALUES(?,?,?)", (height, seq, json.dumps(op)))
    apply_asset_op(db, op)
    return seq + 1


def rebuild_assets(db):
    for t in ("tokens", "token_bal", "token_xfer", "collections", "nft_items", "nft_hold",
              "nft_xfer", "nft_offers", "nft_escrow"):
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
                db.rollback()  # drop a half-indexed block instead of committing it later
                self.state.update(node_ok=False, error=str(e))
                time.sleep(5)
            except Exception as e:  # keep the explorer alive; surface the error in /api/status
                db.rollback()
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
            db.commit()
            self.index_block(db, height)
            db.commit()
            if height % 50 == 0 or height == best:
                db.commit()
        db.commit()
        try:
            self.backfill_internal(db)
        except NodeError:
            raise
        except Exception as e:
            db.rollback()
            print(f"internal backfill failed: {e!r}", flush=True)
        try:
            self.backfill_tokens(db)
        except NodeError:
            raise
        except Exception as e:
            db.rollback()
            print(f"token backfill failed: {e!r}", flush=True)
        now = time.monotonic()
        if now - getattr(self, "_last_check", 0) > 300:
            self._last_check = now
            try:
                self.repair_missing_txs(db)
            except NodeError:
                raise
            except Exception as e:
                db.rollback()
                print(f"consistency check failed: {e!r}", flush=True)
        time.sleep(self.poll)

    def rollback(self, db, height):
        try:
            db.execute("UPDATE real_balance SET touched=1 WHERE address IN ("
                       "SELECT address FROM coinbase WHERE height>? UNION "
                       "SELECT sender FROM txs WHERE height>? UNION "
                       "SELECT to_addr FROM txs WHERE height>?)", (height, height, height))
        except sqlite3.Error:
            pass
        holder_rollback(db, height)
        db.execute("DELETE FROM blocks WHERE height>?", (height,))
        db.execute("DELETE FROM coinbase WHERE height>?", (height,))
        db.execute("DELETE FROM txs WHERE height>?", (height,))
        db.execute("DELETE FROM addr_tx WHERE height>?", (height,))
        db.execute("DELETE FROM asset_ops WHERE height>?", (height,))
        try:
            db.execute("DELETE FROM internal_xfer WHERE height>?", (height,))
            db.execute("DELETE FROM internal_scan WHERE height>?", (height,))
            db.execute("DELETE FROM token_event_scan WHERE height>?", (height,))
        except sqlite3.Error:
            pass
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
                  "nft_xfer", "nft_offers", "nft_escrow"):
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

    def backfill_internal(self, db, budget=INTERNAL_BACKFILL_BATCH):
        """Fetch historical pool payout calls a few at a time and record their payments."""
        if not self.state.get("chain"):
            return 0
        rows = db.execute(
            "SELECT txid, height, idx, to_addr, amount, status, events FROM txs WHERE action=3 "
            "AND json_extract(info,'$.entry')='distribute' "
            "AND txid NOT IN (SELECT txid FROM internal_scan) ORDER BY height DESC LIMIT ?",
            (budget,)).fetchall()
        left_sql = ("SELECT COUNT(*) n FROM txs WHERE action=3 AND json_extract(info,'$.entry')='distribute' "
                    "AND txid NOT IN (SELECT txid FROM internal_scan)")
        if not rows:
            if self.state.get("internal_backfill_left") != 0:
                self.state["internal_backfill_left"] = 0
            return 0
        hrp = HRPS.get(self.state["chain"]["network"], "bbc")
        done = 0
        for r in rows:
            db.commit()
            t = self.node.call("bbc_getTransaction", txid=r["txid"])
            events = json.loads(r["events"]) if r["events"] else []
            record_internal(db, hrp, r["height"], r["idx"], r["txid"], t["raw"], r["to_addr"],
                            r["amount"], r["status"], events)
            db.commit()
            done += 1
        left = db.execute(left_sql).fetchone()["n"]
        prev = self.state.get("internal_backfill_left")
        self.state["internal_backfill_left"] = left
        if prev is None or left == 0 or done and left // 500 != (left + done) // 500:
            print(f"internal backfill: {done} payout txs processed, {left} left", flush=True)
        return done

    def backfill_tokens(self, db, budget=TOKEN_BACKFILL_BATCH):
        """Newest-first background scan of contract txs for token movements."""
        hrp = HRPS.get((self.state["chain"] or {}).get("network", "mainnet"), "bbc")
        rows = db.execute(
            "SELECT txid, height, idx, sender, to_addr, amount, status, events FROM txs "
            "WHERE action IN (2, 3) AND events IS NOT NULL AND length(events) > 2 "
            "AND txid NOT IN (SELECT txid FROM token_event_scan) "
            "ORDER BY height DESC, idx DESC LIMIT ?", (budget,),
        ).fetchall()
        if not rows:
            return 0
        for r in rows:
            events = json.loads(r["events"] or "[]")
            raw_hex = None
            if any((e.get("topic") or "").lower() == TOPIC_DEX_BURN for e in events):
                try:
                    raw_hex = self.node.call("bbc_getTransaction", txid=r["txid"]).get("raw")
                except NodeError:
                    raw_hex = None
            record_contract_token_transfers(
                db, hrp, r["height"], r["idx"], r["txid"], r["sender"],
                r["to_addr"], r["amount"], r["status"], events, raw_hex=raw_hex,
            )
        db.commit()
        return len(rows)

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
            db.commit()
            tip_sum += self.index_tx(db, hrp, height, idx, txid) or 0
        try:
            db.execute("UPDATE real_balance SET touched=1 WHERE address IN ("
                       "SELECT address FROM coinbase WHERE height=? UNION "
                       "SELECT sender FROM txs WHERE height=? UNION "
                       "SELECT to_addr FROM txs WHERE height=? UNION "
                       "SELECT contract_address FROM txs WHERE height=?)",
                       (height, height, height, height))
        except sqlite3.Error:
            pass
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

    def tx_count_mismatches(self, db):
        return [(r["height"], r["ntx"], r["c"]) for r in db.execute(
            "SELECT b.height, b.ntx, (SELECT COUNT(*) FROM txs t WHERE t.height=b.height) c "
            "FROM blocks b") if r["ntx"] != r["c"]]

    def repair_missing_txs(self, db, limit=20):
        """Consistency check: re-index transactions missing from blocks whose indexed tx
        count differs from the block's tx count (e.g. a block half-indexed before an error)."""
        bad = self.tx_count_mismatches(db)
        self.state["tx_index_mismatches"] = [{"height": h, "block_txs": n, "indexed_txs": c}
                                             for h, n, c in bad]
        if not bad or not self.state.get("chain"):
            return 0
        hrp = HRPS.get(self.state["chain"]["network"], "bbc")
        repaired = 0
        for height, ntx, have in bad[:limit]:
            stored = db.execute("SELECT id FROM blocks WHERE height=?", (height,)).fetchone()
            b = self.node.call("bbc_getBlock", id_or_height=height)
            if not stored or b["id"] != stored["id"] or len(b["tx_ids"]) != ntx:
                continue  # chain moved; the reorg check will rewrite this block
            present = {r["idx"] for r in db.execute("SELECT idx FROM txs WHERE height=?", (height,))}
            row = db.execute("SELECT COALESCE(MAX(seq),-1) m FROM holder_delta WHERE height=?",
                             (height,)).fetchone()
            self._hseq = int(row["m"]) + 1
            self._aseq = int(db.execute("SELECT COALESCE(MAX(seq),-1) m FROM asset_ops WHERE height=?",
                                        (height,)).fetchone()["m"]) + 1
            try:
                for idx, txid in enumerate(b["tx_ids"]):
                    if idx in present:
                        continue
                    other = db.execute("SELECT height FROM txs WHERE txid=?", (txid,)).fetchone()
                    if other:
                        continue
                    self.index_tx(db, hrp, height, idx, txid)
                    repaired += 1
                db.commit()
            except Exception:
                db.rollback()
                raise
            print(f"consistency: block {height} had {have}/{ntx} txs indexed; re-indexed missing ones",
                  flush=True)
        bad = self.tx_count_mismatches(db)
        self.state["tx_index_mismatches"] = [{"height": h, "block_txs": n, "indexed_txs": c}
                                             for h, n, c in bad]
        return repaired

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
        if is_payout_candidate(d["action"], (d.get("extra") or {}).get("entry"), d["to"], events):
            try:
                record_internal(db, hrp, height, idx, txid, t["raw"], d["to"], d["amount"],
                                r.get("status"), events)
            except sqlite3.Error as e:
                print(f"internal: could not record payout {txid[:12]}: {e!r}", flush=True)
        if d["action"] in (2, 3) and events:
            try:
                record_contract_token_transfers(
                    db, hrp, height, idx, txid, d["sender"], d["to"],
                    d["amount"], r.get("status"), events, raw_hex=t.get("raw"),
                )
            except sqlite3.Error as e:
                print(f"token_xfer: could not record {txid[:12]}: {e!r}", flush=True)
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
                    if d.get("action") != 4:  # direct CallNative is applied by apply_native
                        cev = parse_module2_contract_event(ev, hrp)
                        if cev:
                            self.apply_module2_contract_event(db, height, idx, txid, cev)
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


    def _nft_holds(self, db, coll, item_id, address):
        if not address:
            return 0
        r = db.execute("SELECT amount FROM nft_hold WHERE collection=? AND item_id=? AND address=?",
                       (coll, item_id, address)).fetchone()
        return int(r["amount"]) if r else 0

    def _escrow_lookup(self, db, contract, kind, ref):
        return db.execute("SELECT * FROM nft_escrow WHERE contract=? AND kind=? AND ref=?",
                          (contract, kind, ref)).fetchone()

    def _escrow_release(self, db, height, idx, txid, coll, item_id, contract, to, kind_xfer):
        """Record a Module-2 transfer made by a marketplace contract out of its escrow.

        Only applied when the contract currently holds the item, because cancels and
        no-bid settlements emit their event even when the NFT was never deposited.
        """
        if not to or self._nft_holds(db, coll, item_id, contract) <= 0:
            return
        self._aseq = record_op(db, height, self._aseq, {
            "op": "nft_move", "collection": coll, "item_id": item_id, "from": contract,
            "to": to, "amount": "1", "idx": idx, "txid": txid, "kind_xfer": kind_xfer})

    def apply_module2_contract_event(self, db, height, idx, txid, e):
        """Index native Module-2 collections/items created or moved by contracts."""
        kind = e["ev"]
        contract = e["contract"]
        if kind in ("mint_configured", "collection_created"):
            # The collection creator is the contract that called CREATE_COLLECTION.
            op = {"op": "coll_create", "id": e["collection"], "kind": "native", "creator": contract,
                  "flags": 0, "txid": txid, "fill": True}
            if kind == "mint_configured":
                op["royalty_bps"] = e["royalty_bps"]
            else:
                op["name"] = e["name"]
                op["metadata"] = e["metadata"]
            self._aseq = record_op(db, height, self._aseq, op)
        elif kind == "minted":
            if not e["to"]:
                return
            self._aseq = record_op(db, height, self._aseq, {
                "op": "nft_mint", "collection": e["collection"], "item_id": e["item_id"],
                "to": e["to"], "amount": "1", "metadata": e["metadata"], "idx": idx,
                "txid": txid, "creator": contract, "kind": "native"})
            # bbc-nft-mint freezes each item's metadata right after minting it.
            self._aseq = record_op(db, height, self._aseq, {
                "op": "nft_meta", "collection": e["collection"], "item_id": e["item_id"],
                "metadata": e["metadata"], "freeze": True})
        elif kind == "escrow_open":
            self._aseq = record_op(db, height, self._aseq, {
                "op": "escrow_set", "contract": contract, "escrow_kind": e["kind"],
                "ref": e["ref"], "collection": e["collection"], "item_id": e["item_id"],
                "seller": e["seller"]})
        elif kind == "escrow_seller":
            self._aseq = record_op(db, height, self._aseq, {
                "op": "escrow_seller", "contract": contract, "escrow_kind": e["kind"],
                "ref": e["ref"], "seller": e["seller"]})
        elif kind == "escrow_cancel":
            row = self._escrow_lookup(db, contract, e["kind"], e["ref"])
            if row:
                self._escrow_release(db, height, idx, txid, row["collection"], row["item_id"],
                                     contract, row["seller"], "transfer")
        elif kind == "escrow_settled":
            # winner/buyer == zero address: auction ended with no bids, NFT goes back to seller
            to = e["buyer"] or e["seller"]
            self._escrow_release(db, height, idx, txid, e["collection"], e["item_id"],
                                 contract, to, "transfer" if not e["buyer"] else "sale")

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


class BalanceRefresher(threading.Thread):
    """Keeps real_balance filled with bbc_getAccount balances for every address seen on chain."""

    def __init__(self, node, indexer, db_path):
        super().__init__(daemon=True)
        self.node, self.ix, self.db_path = node, indexer, db_path
        self.state = {"last_full_refresh": None, "addresses": 0, "error": None, "payout_scan_left": None}

    def hrp(self):
        c = self.ix.state.get("chain") or {}
        return HRPS.get(c.get("network"), "bbc")

    def height(self, db):
        r = db.execute("SELECT MAX(height) h FROM blocks").fetchone()
        return r["h"] if r and r["h"] is not None else 0

    def run(self):
        db = open_db(self.db_path)
        while True:
            try:
                self.cycle(db)
                self.state["error"] = None
            except NodeError as e:
                db.rollback()
                self.state["error"] = str(e)
                time.sleep(10)
            except Exception as e:
                db.rollback()
                self.state["error"] = repr(e)
                time.sleep(10)

    def discover(self, db):
        before = db.total_changes
        db.executescript(known_addresses_sql())
        db.commit()
        return db.total_changes - before

    def scan_payouts(self, db, budget=400):
        """Read pool payout batches once each and remember their recipients."""
        rows = db.execute("SELECT txid FROM txs WHERE action=3 AND status='success' AND info LIKE '%distribute%' "
                          "AND txid NOT IN (SELECT txid FROM payout_scan) ORDER BY height DESC LIMIT ?",
                          (budget,)).fetchall()
        hrp = self.hrp()
        for i, r in enumerate(rows):
            db.commit()
            t = self.node.call("bbc_getTransaction", txid=r["txid"])
            try:
                rc = payout_recipients(t["raw"], hrp)
            except (struct.error, IndexError, ValueError):
                rc = []
            for a in rc:
                db.execute("INSERT OR IGNORE INTO real_balance(address, touched) VALUES(?,1)", (a,))
            db.execute("INSERT OR REPLACE INTO payout_scan VALUES(?,?)", (r["txid"], len(rc)))
            db.commit()
        left = db.execute("SELECT COUNT(*) n FROM txs WHERE action=3 AND status='success' AND info LIKE '%distribute%' "
                          "AND txid NOT IN (SELECT txid FROM payout_scan)").fetchone()["n"]
        self.state["payout_scan_left"] = left
        return len(rows)

    def refresh(self, db, addresses):
        h = self.height(db)
        n = 0
        for a in addresses:
            db.commit()  # no open write transaction while the node call is in flight
            try:
                acct = self.node.call("bbc_getAccount", address=a)
            except NodeError as e:
                if e.code == -1 or e.code == -32005:
                    raise
                continue  # node rejected this address; leave the previous value
            bal = int(acct.get("balance") or 0)
            db.execute("UPDATE real_balance SET balance=?, checked_height=?, checked_at=?, touched=0 WHERE address=?",
                       (str(bal), h, int(time.time()), a))
            db.commit()
            n += 1
        return n

    def refresh_token_balances(self, db, budget=10):
        """Gently refresh authoritative module-1 token balances via bbc_getTokenBalances."""
        now = int(time.time())
        h = self.height(db)
        rows = db.execute(
            "SELECT DISTINCT a FROM ("
            "  SELECT from_addr a FROM token_xfer WHERE from_addr IS NOT NULL AND from_addr != '' "
            "  UNION SELECT to_addr a FROM token_xfer WHERE to_addr IS NOT NULL AND to_addr != '' "
            "  UNION SELECT address a FROM token_bal WHERE address IS NOT NULL AND address != ''"
            ") WHERE a NOT IN (SELECT address FROM real_token_bal WHERE checked_at > ?) "
            "LIMIT ?", (now - 300, budget),
        ).fetchall()
        addrs = [r[0] for r in rows if looks_like_address(r[0])]
        if not addrs:
            return
        for addr in addrs:
            try:
                res = self.node.call("bbc_getTokenBalances", address=addr, limit=100)
            except NodeError:
                return
            items = (res or {}).get("items") or []
            seen = set()
            for it in items:
                if it.get("module") != 1:
                    continue
                tid = (it.get("asset") or "").lower()
                amt = str(it.get("amount") or "0")
                if not looks_like_hex64(tid):
                    continue
                seen.add(tid)
                if amt != "0":
                    db.execute(
                        "INSERT OR REPLACE INTO real_token_bal VALUES(?,?,?,?,?)",
                        (tid, addr, amt, h, now),
                    )
                else:
                    db.execute("DELETE FROM real_token_bal WHERE token_id=? AND address=?", (tid, addr))
                if it.get("symbol") or it.get("decimals") is not None:
                    tok = db.execute("SELECT symbol, decimals FROM tokens WHERE id=?", (tid,)).fetchone()
                    if tok and not tok["symbol"] and it.get("symbol"):
                        db.execute("UPDATE tokens SET symbol=?, decimals=? WHERE id=?",
                                   (it.get("symbol"), int(it.get("decimals") or 0), tid))
            if seen:
                placeholders = ",".join("?" for _ in seen)
                db.execute(
                    f"DELETE FROM real_token_bal WHERE address=? AND token_id NOT IN ({placeholders})",
                    [addr, *seen],
                )
            else:
                db.execute("DELETE FROM real_token_bal WHERE address=?", (addr,))
            db.commit()

    def cycle(self, db):
        self.discover(db)
        # prompt refresh for addresses touched by new blocks or reorgs
        touched = [r["address"] for r in db.execute(
            "SELECT address FROM real_balance WHERE touched=1 LIMIT ?", (REAL_TOUCH_BATCH,))]
        if touched:
            self.refresh(db, touched)
        self.scan_payouts(db)
        addrs = [r["address"] for r in db.execute("SELECT address FROM real_balance ORDER BY address")]
        self.state["addresses"] = len(addrs)
        start = time.monotonic()
        self.refresh(db, addrs)
        self.state["last_full_refresh"] = int(time.time())
        self.refresh_token_balances(db)
        # touched addresses: check frequently while waiting for the next full pass
        while time.monotonic() - start < REAL_REFRESH_SECS:
            self.discover(db)
            touched = [r["address"] for r in db.execute(
                "SELECT address FROM real_balance WHERE touched=1 OR balance IS NULL LIMIT ?",
                (REAL_TOUCH_BATCH,))]
            if touched:
                self.refresh(db, touched)
            if self.scan_payouts(db, budget=100):
                continue
            time.sleep(REAL_CYCLE_PAUSE)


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
        # Public hardening: never echo raw node/indexer exception text (may contain local paths
        # or socket details) to visitors; report a generic state instead.
        err = None if not s["error"] else ("node unreachable" if not s["node_ok"] else "indexer error")
        out = {"node_ok": s["node_ok"], "error": err, "best_height": s["best_height"],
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
            out["indexed_holder_count"] = db.execute("SELECT COUNT(*) n FROM holders").fetchone()["n"]
            out["holder_count"] = out["indexed_holder_count"]
            try:
                out["real_holder_count"] = db.execute(
                    "SELECT COUNT(*) n FROM real_balance WHERE balance IS NOT NULL AND balance != '0'").fetchone()["n"]
                if self._real_ready(db):
                    out["holder_count"] = out["real_holder_count"]
                out["tx_index_mismatches"] = s.get("tx_index_mismatches")
            except sqlite3.Error:
                pass
            out["token_count"] = db.execute("SELECT COUNT(*) n FROM tokens").fetchone()["n"]
            out["token_transfer_count"] = db.execute("SELECT COUNT(*) n FROM token_xfer").fetchone()["n"]
            out["tx_count"] = db.execute("SELECT COUNT(*) n FROM txs").fetchone()["n"]
            try:
                out["token_backfill_left"] = db.execute(
                    "SELECT COUNT(*) n FROM txs WHERE action IN (2, 3) AND events IS NOT NULL "
                    "AND length(events) > 2 AND txid NOT IN (SELECT txid FROM token_event_scan)"
                ).fetchone()["n"]
            except sqlite3.Error:
                out["token_backfill_left"] = 0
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
            blk = self.db.execute("SELECT ts FROM blocks WHERE height=?", (r["height"],)).fetchone()
            t["ts"] = blk["ts"] if blk else None
            info = json.loads(r["info"] or "{}")
            t.update(nonce=r["nonce"], fee_to_miner_pool=fmt_bbc(r["fee_pool"] or 0),
                     fee_to_vault=fmt_bbc(r["fee_vault"] or 0), tip=fmt_bbc(r["tip"] or 0),
                     contract_address=r["contract_address"], info=info)
            tip = self.ix.state["best_height"]
            t["confirmations"] = (tip - r["height"] + 1) if tip is not None else None
            t.update(self.internal_for_tx(r))
            t["token_transfers"] = self._token_transfers_for_tx(r["txid"])
            t["token_approval"] = self._token_approval_for_tx(r["sender"], info)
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

    def labels(self):
        return KNOWN_ADDRESSES

    def _decimals_known(self, tok):
        if not tok:
            return False
        if tok["decimals"] is None:
            return False
        if tok["kind"] == "contract" and tok["decimals"] == 0 and not tok["symbol"]:
            return False
        return True

    def _token_transfers_for_tx(self, txid):
        rows = self.db.execute(
            "SELECT x.token_id, x.from_addr, x.to_addr, x.amount, x.kind, "
            "t.symbol, t.name, t.decimals, t.kind AS tkind "
            "FROM token_xfer x LEFT JOIN tokens t ON t.id=x.token_id "
            "WHERE x.txid=? ORDER BY x.seq ASC", (txid,),
        ).fetchall()
        out = []
        for r in rows:
            dec = r["decimals"] if r["decimals"] is not None else 0
            known = r["decimals"] is not None and not (r["tkind"] == "contract" and dec == 0 and not r["symbol"])
            out.append({
                "token_id": r["token_id"], "symbol": r["symbol"] or "", "name": r["name"] or "",
                "decimals": dec, "decimals_known": known,
                "from": r["from_addr"], "to": r["to_addr"],
                "amount": fmt_units(r["amount"], dec) if known else str(r["amount"]),
                "amount_units": r["amount"], "kind": r["kind"],
            })
        return out

    def _token_approval_for_tx(self, sender, info):
        native = (info or {}).get("native") or {}
        if native.get("module") == 1 and native.get("method") == 5 and native.get("id"):
            tid = str(native["id"]).lower()
            tok = self.db.execute("SELECT symbol, name, decimals, kind FROM tokens WHERE id=?", (tid,)).fetchone()
            dec = tok["decimals"] if tok and tok["decimals"] is not None else 0
            known = bool(tok) and self._decimals_known(tok)
            amt_u = str(native.get("amount") or "0")
            return {
                "token_id": tid, "symbol": tok["symbol"] if tok else "", "name": tok["name"] if tok else "",
                "decimals": dec, "decimals_known": known, "owner": sender,
                "spender": native.get("spender"),
                "amount": fmt_units(amt_u, dec) if known else amt_u,
                "amount_units": amt_u, "expires_at": native.get("expires_at"),
            }
        return None

    def txs(self, q):
        """Recent transactions across the chain, with token-transfer & payout summaries."""
        db = self.db
        page, limit = page_args(q, 20, 100)
        total = db.execute("SELECT COUNT(*) n FROM txs").fetchone()["n"]
        rows = db.execute(
            "SELECT t.*, b.ts FROM txs t LEFT JOIN blocks b ON b.height=t.height "
            "ORDER BY t.height DESC, t.idx DESC LIMIT ? OFFSET ?",
            (limit, page * limit),
        ).fetchall()
        out = []
        for r in rows:
            t = tx_row(r)
            t["ts"] = r["ts"]
            info = json.loads(r["info"] or "{}")
            t["entry"] = info.get("entry")
            xfers = self._token_transfers_for_tx(r["txid"])
            t["token_transfers"] = xfers[:3]
            t["token_transfer_count"] = len(xfers)
            t["pool_payout"] = r["to_addr"] in POOL_CONTRACTS
            out.append(t)
        return {"count": total, "page": page, "limit": limit,
                "more": (page + 1) * limit < total, "txs": out}

    def internal_for_tx(self, r):
        db = self.db
        out = {}
        try:
            info = json.loads(r["info"] or "{}")
        except (TypeError, ValueError):
            info = {}
        events = json.loads(r["events"]) if r["events"] else []
        if is_payout_candidate(r["action"], info.get("entry"), r["to_addr"], events):
            out["pool_payout"] = True
            out["pool"] = POOL_CONTRACTS.get(r["to_addr"], "Pool")
            scanned = db.execute("SELECT ok, n FROM internal_scan WHERE txid=?", (r["txid"],)).fetchone()
            out["internal_indexed"] = bool(scanned)
            rows = db.execute("SELECT seq, from_addr, to_addr, amount, kind, batch_id FROM internal_xfer "
                              "WHERE txid=? ORDER BY seq", (r["txid"],)).fetchall()
            out["internal_transfers"] = [{
                "index": x["seq"], "from": x["from_addr"], "to": x["to_addr"],
                "amount": fmt_bbc(x["amount"]), "kind": x["kind"], "batch_id": x["batch_id"]} for x in rows]
            if rows:
                out["batch_id"] = rows[0]["batch_id"]
            out["internal_total"] = fmt_bbc(sum(int(x["amount"]) for x in rows))
        return out

    def payouts(self, q):
        """Recent pool payout batches (one row per distribute call)."""
        limit = min(max(page_num(q.get("limit", ["25"])[0]) or 25, 1), 100)
        pool = (q.get("pool", [""])[0] or "").lower()
        db = self.db
        args = []
        where = ""
        if pool:
            where = "WHERE x.from_addr=?"
            args.append(pool)
        rows = db.execute(
            "SELECT x.txid, x.height, x.idx, x.from_addr, x.batch_id, COUNT(*) n, b.ts, t.status "
            "FROM internal_xfer x JOIN blocks b ON b.height=x.height JOIN txs t ON t.txid=x.txid "
            + where + " GROUP BY x.txid ORDER BY x.height DESC, x.idx DESC LIMIT ?", args + [limit]).fetchall()
        items = []
        for x in rows:
            total = sum(int(v[0]) for v in db.execute("SELECT amount FROM internal_xfer WHERE txid=?", (x["txid"],)))
            items.append({"txid": x["txid"], "height": x["height"], "timestamp": x["ts"],
                          "batch_id": x["batch_id"], "pool": POOL_CONTRACTS.get(x["from_addr"], "Pool"),
                          "pool_contract": x["from_addr"], "recipients": x["n"],
                          "total": fmt_bbc(total), "status": x["status"]})
        left = db.execute("SELECT COUNT(*) n FROM txs WHERE action=3 AND json_extract(info,'$.entry')='distribute' "
                          "AND txid NOT IN (SELECT txid FROM internal_scan)").fetchone()["n"]
        return {"items": items, "backfill_left": left}

    def address(self, addr, q):
        addr = addr.lower()
        if not looks_like_address(addr):
            return None
        try:
            acct = self.cached(("acct", addr), 3, lambda: self.node.call("bbc_getAccount", address=addr))
        except NodeError:
            return None
        db = self.db
        page = page_num(q.get("page", ["0"])[0])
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
        ih = db.execute("SELECT balance FROM holders WHERE address=?", (addr,)).fetchone()
        base = int(ih["balance"]) if ih else 0
        try:
            pp = page_num(q.get("payouts", ["0"])[0])
            got = db.execute(
                "SELECT x.txid, x.height, x.seq, x.from_addr, x.amount, x.batch_id, b.ts FROM internal_xfer x "
                "JOIN blocks b ON b.height=x.height WHERE x.to_addr=? "
                "ORDER BY x.height DESC, x.idx DESC, x.seq LIMIT 26 OFFSET ?", (addr, pp * 25)).fetchall()
            sent = db.execute(
                "SELECT x.txid, x.height, x.from_addr, x.batch_id, COUNT(*) n, SUM(CAST(0 AS INTEGER)) z, b.ts "
                "FROM internal_xfer x JOIN blocks b ON b.height=x.height WHERE x.from_addr=? "
                "GROUP BY x.txid ORDER BY x.height DESC, x.idx DESC LIMIT 26 OFFSET ?", (addr, pp * 25)).fetchall()
            in_sum = sum(int(v[0]) for v in db.execute("SELECT amount FROM internal_xfer WHERE to_addr=?", (addr,)))
            out_sum = sum(int(v[0]) for v in db.execute("SELECT amount FROM internal_xfer WHERE from_addr=?", (addr,)))
            in_n = db.execute("SELECT COUNT(*) n FROM internal_xfer WHERE to_addr=?", (addr,)).fetchone()["n"]
            out["internal_received_total"] = fmt_bbc(in_sum)
            out["internal_received_count"] = in_n
            out["internal_sent_total"] = fmt_bbc(out_sum)
            out["indexed_balance_top_level"] = fmt_bbc(base)
            out["indexed_balance"] = fmt_bbc(base + in_sum - out_sum)
            out["payouts_received"] = [{
                "txid": x["txid"], "height": x["height"], "timestamp": x["ts"], "index": x["seq"],
                "from": x["from_addr"], "pool": POOL_CONTRACTS.get(x["from_addr"], "Pool"),
                "batch_id": x["batch_id"], "amount": fmt_bbc(x["amount"])} for x in got[:25]]
            out["more_payouts_received"] = len(got) > 25
            batches = []
            for x in sent[:25]:
                tot = sum(int(v[0]) for v in db.execute("SELECT amount FROM internal_xfer WHERE txid=?", (x["txid"],)))
                batches.append({"txid": x["txid"], "height": x["height"], "timestamp": x["ts"],
                                "batch_id": x["batch_id"], "recipients": x["n"], "total": fmt_bbc(tot)})
            out["payout_batches_sent"] = batches
            out["more_payout_batches_sent"] = len(sent) > 25
            out["payout_page"] = pp
            out["internal_backfill_left"] = db.execute(
                "SELECT COUNT(*) n FROM txs WHERE action=3 AND json_extract(info,'$.entry')='distribute' "
                "AND txid NOT IN (SELECT txid FROM internal_scan)").fetchone()["n"]
        except sqlite3.Error:
            out["indexed_balance"] = fmt_bbc(base)
        out["indexed_holder_count"] = db.execute("SELECT COUNT(*) n FROM holders").fetchone()["n"]
        real = self._real_ready(db)
        table = "real_balance" if real else "holders"
        h = db.execute(f"SELECT balance FROM {table} WHERE address=?", (addr,)).fetchone()
        count = db.execute(f"SELECT COUNT(*) n FROM {table} WHERE balance IS NOT NULL AND balance != '0'").fetchone()["n"]
        if h and h["balance"] is not None and int(h["balance"]) > 0:
            rank = db.execute(
                f"SELECT COUNT(*) n FROM {table} WHERE balance IS NOT NULL AND balance != '0' AND "
                "(length(balance)>length(?) OR (length(balance)=length(?) AND balance>?))",
                (h["balance"], h["balance"], h["balance"])).fetchone()["n"] + 1
            held = sum(int(r[0]) for r in db.execute(
                f"SELECT balance FROM {table} WHERE balance IS NOT NULL AND balance != '0'")) or 1
            out.update(holder_rank=rank, holder_count=count, share=int(h["balance"]) / held)
        else:
            out.update(holder_rank=None, holder_count=count, share=0)
        out["label_info"] = KNOWN_ADDRESSES.get(addr)
        out["token_transfer_count"] = db.execute(
            "SELECT COUNT(*) n FROM token_xfer WHERE from_addr=? OR to_addr=?", (addr, addr)
        ).fetchone()["n"]
        real_toks = {r["token_id"]: r for r in db.execute(
            "SELECT b.token_id, b.balance, t.symbol, t.name, t.decimals, t.kind FROM real_token_bal b "
            "JOIN tokens t ON t.id=b.token_id WHERE b.address=? AND b.balance != '0'",
            (addr,),
        ).fetchall()}
        idx_toks = db.execute(
            "SELECT b.token_id, b.balance, t.symbol, t.name, t.decimals, t.kind FROM token_bal b "
            "JOIN tokens t ON t.id=b.token_id WHERE b.address=? ORDER BY t.kind, t.id LIMIT 50",
            (addr,),
        ).fetchall()
        merged = dict(real_toks)
        for r in idx_toks:
            # Always keep LP/contract tokens from indexed token_bal; use real_token_bal when available for native tokens
            if r["token_id"] not in merged and (r["kind"] != "native" or not real_toks):
                merged[r["token_id"]] = r
        out["token_holdings"] = [self._token_hold_row(r) for r in sorted(merged.values(), key=lambda x: (x["kind"], x["token_id"]))[:50]]
        out["token_balance_source"] = "node bbc_getTokenBalances + indexed LP" if real_toks else "indexed"
        out["nft_holdings"] = [self._nft_hold_row(r) for r in db.execute(
            "SELECT h.collection, h.item_id, h.amount, c.name, i.owner FROM nft_hold h "
            "LEFT JOIN collections c ON c.id=h.collection "
            "LEFT JOIN nft_items i ON i.collection=h.collection AND i.item_id=h.item_id "
            "WHERE h.address=? ORDER BY h.collection, CAST(h.item_id AS INTEGER) LIMIT 50",
            (addr,))]
        return out

    def address_token_transfers(self, addr, q):
        addr = addr.lower()
        if not looks_like_address(addr):
            return None
        db = self.db
        page, limit = page_args(q, 25, 100)
        total = db.execute(
            "SELECT COUNT(*) n FROM token_xfer WHERE from_addr=? OR to_addr=?", (addr, addr)
        ).fetchone()["n"]
        rows = db.execute(
            "SELECT x.*, t.symbol, t.name, t.decimals, t.kind AS tkind, b.ts "
            "FROM token_xfer x LEFT JOIN tokens t ON t.id=x.token_id "
            "LEFT JOIN blocks b ON b.height=x.height "
            "WHERE x.from_addr=? OR x.to_addr=? "
            "ORDER BY x.height DESC, x.idx DESC, x.seq DESC LIMIT ? OFFSET ?",
            (addr, addr, limit, page * limit),
        ).fetchall()
        out = []
        for r in rows:
            dec = r["decimals"] if r["decimals"] is not None else 0
            known = r["decimals"] is not None and not (r["tkind"] == "contract" and dec == 0 and not r["symbol"])
            frm, to = r["from_addr"], r["to_addr"]
            direction = "self" if frm == addr and to == addr else ("out" if frm == addr else "in")
            out.append({
                "txid": r["txid"], "height": r["height"], "ts": r["ts"],
                "token_id": r["token_id"], "symbol": r["symbol"] or "", "name": r["name"] or "",
                "decimals": dec, "decimals_known": known,
                "from": frm, "to": to,
                "amount": fmt_units(r["amount"], dec) if known else str(r["amount"]),
                "amount_units": r["amount"], "kind": r["kind"], "direction": direction,
            })
        return {"address": addr, "count": total, "page": page, "limit": limit,
                "more": (page + 1) * limit < total, "transfers": out}

    def _supply_units(self):
        return sum(int(r[0]) for r in self.db.execute("SELECT subsidy FROM blocks")) or 0

    def _token_hold_row(self, r):
        return {"id": r["token_id"], "kind": r["kind"], "symbol": r["symbol"], "name": r["name"],
                "decimals": r["decimals"], "balance": fmt_units(r["balance"], r["decimals"]),
                "balance_units": r["balance"]}

    def _nft_hold_row(self, r):
        return {"collection": r["collection"], "item_id": r["item_id"], "amount": r["amount"],
                "name": r["name"], "owner": r["owner"]}

    def _real_ready(self, db):
        try:
            return db.execute("SELECT 1 FROM real_balance WHERE balance IS NOT NULL LIMIT 1").fetchone() is not None
        except sqlite3.Error:
            return False

    def holders(self, q):
        db = self.db
        page, limit = page_args(q, 50, 100)
        term = (q.get("q", [""])[0] or "").strip().lower()[:128]
        real = self._real_ready(db)
        # Real on-chain balances from bbc_getAccount once the refresher has filled them;
        # the derived index is only a fallback before the first refresh completes.
        src = ("(SELECT address, balance FROM real_balance WHERE balance IS NOT NULL AND balance != '0')"
               if real else "(SELECT address, balance FROM holders)")
        held = sum(int(r[0]) for r in db.execute(f"SELECT balance FROM {src}")) or 1
        count = db.execute(f"SELECT COUNT(*) n FROM {src}").fetchone()["n"]
        if term:
            if looks_like_address(term):
                rows = db.execute(f"SELECT address, balance FROM {src} WHERE address=?", (term,)).fetchall()
            else:
                rows = db.execute(f"SELECT address, balance FROM {src} WHERE address LIKE ? "
                                  "ORDER BY length(balance) DESC, balance DESC LIMIT ? OFFSET ?",
                                  (f"%{term}%", limit, page * limit)).fetchall()
        else:
            rows = db.execute(f"SELECT address, balance FROM {src} "
                              "ORDER BY length(balance) DESC, balance DESC LIMIT ? OFFSET ?",
                              (limit, page * limit)).fetchall()
        out = []
        for i, r in enumerate(rows):
            rank = page * limit + i + 1
            if term and looks_like_address(term):
                rank = db.execute(
                    f"SELECT COUNT(*) n FROM {src} WHERE length(balance)>length(?) OR "
                    "(length(balance)=length(?) AND balance>?)",
                    (r["balance"], r["balance"], r["balance"])).fetchone()["n"] + 1
            out.append({"rank": rank, "address": r["address"], "balance": fmt_bbc(r["balance"]),
                        "balance_units": r["balance"], "share": int(r["balance"]) / held})
        indexed_count = db.execute("SELECT COUNT(*) n FROM holders").fetchone()["n"]
        res = {"holder_count": count, "indexed_holder_count": indexed_count,
               "page": page, "limit": limit, "holders": out,
               "more": (page + 1) * limit < (1 if term and looks_like_address(term) else count),
               "balance_source": "node bbc_getAccount" if real else "indexed"}
        if real:
            r = db.execute("SELECT MIN(checked_height) h, MIN(checked_at) t FROM real_balance "
                           "WHERE balance IS NOT NULL").fetchone()
            res.update(balances_height=r["h"], balances_updated=r["t"])
        return res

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
        try:
            backfill_left = db.execute(
                "SELECT COUNT(*) n FROM txs WHERE action IN (2, 3) AND events IS NOT NULL "
                "AND length(events) > 2 AND txid NOT IN (SELECT txid FROM token_event_scan)"
            ).fetchone()["n"]
        except sqlite3.Error:
            backfill_left = 0
        return {"count": total, "page": page, "limit": limit, "more": (page + 1) * limit < total,
                "backfill_left": backfill_left, "tokens": [self._token_pub(r) for r in rows]}

    def _token_pub(self, r):
        db = self.db
        tid = r["id"]
        dec = r["decimals"] if r["decimals"] is not None else 0
        known = self._decimals_known(r)
        xfer_count = db.execute("SELECT COUNT(*) n FROM token_xfer WHERE token_id=?", (tid,)).fetchone()["n"]
        real_cnt = db.execute(
            "SELECT COUNT(*) n FROM real_token_bal WHERE token_id=? AND balance != '0'", (tid,)
        ).fetchone()["n"]
        idx_cnt = db.execute("SELECT COUNT(*) n FROM token_bal WHERE token_id=?", (tid,)).fetchone()["n"]
        holders = real_cnt if (r["kind"] == "native" and real_cnt >= idx_cnt and real_cnt > 0) else (idx_cnt or r["holders"])
        # Protocol invariant (bbc-runtime native/tokens.rs): total_supply = sum(mints) - sum(burns) <= max_supply.
        # Derive directly from token_xfer mint/burn records so historical clamped token_bal drift cannot inflate supply.
        mints = sum(int(x[0]) for x in db.execute(
            "SELECT amount FROM token_xfer WHERE token_id=? AND (from_addr IS NULL OR from_addr='') "
            "AND to_addr IS NOT NULL AND to_addr != ''", (tid,)))
        burns = sum(int(x[0]) for x in db.execute(
            "SELECT amount FROM token_xfer WHERE token_id=? AND from_addr IS NOT NULL AND from_addr != '' "
            "AND (to_addr IS NULL OR to_addr='')", (tid,)))
        if mints > 0 or burns > 0:
            supply_units = str(max(0, mints - burns))
        else:
            supply_units = str(r["total_supply"] or "0")
        max_u = r["max_supply"]
        if max_u not in (None, "", "0") and int(supply_units) > int(max_u):
            supply_units = str(max_u)
        pair = None
        if r["kind"] == "lp":
            pm = db.execute("SELECT token_id, extra FROM contract_token_meta WHERE ref=? LIMIT 1",
                            (f"pool:{tid}",)).fetchone()
            if pm:
                try:
                    ex = json.loads(pm["extra"] or "{}")
                except ValueError:
                    ex = {}
                pair = {"token_id": pm["token_id"], "symbol": ex.get("pair_symbol") or "",
                        "quote": "BBC", "dex": ex.get("dex") or r["creator"]}
        return {"id": tid, "kind": r["kind"], "symbol": r["symbol"], "name": r["name"],
                "decimals": dec, "decimals_known": known, "creator": r["creator"],
                "total_supply": fmt_units(supply_units, dec) if known else supply_units,
                "total_supply_units": supply_units,
                "max_supply": (fmt_units(max_u, dec) if known else str(max_u)) if max_u not in (None, "0") else max_u,
                "max_supply_units": max_u, "flags": r["flags"],
                "holders": holders, "transfer_count": xfer_count,
                "created_height": r["created_height"], "created_txid": r["created_txid"],
                "pair": pair}

    def token(self, tid):
        tid = tid.lower()
        r = self.db.execute("SELECT * FROM tokens WHERE id=?", (tid,)).fetchone()
        return self._token_pub(r) if r else None

    def token_holders(self, tid, q):
        tid = tid.lower()
        tok = self.db.execute("SELECT * FROM tokens WHERE id=?", (tid,)).fetchone()
        if not tok:
            return None
        db = self.db
        page, limit = page_args(q, 50, 100)
        real_total = db.execute(
            "SELECT COUNT(*) n FROM real_token_bal WHERE token_id=? AND balance != '0'", (tid,)
        ).fetchone()["n"]
        idx_total = db.execute("SELECT COUNT(*) n FROM token_bal WHERE token_id=?", (tid,)).fetchone()["n"]
        use_real = tok["kind"] == "native" and real_total >= idx_total and real_total > 0
        tbl = "real_token_bal" if use_real else "token_bal"
        where = "token_id=? AND balance != '0'" if use_real else "token_id=?"
        total = real_total if use_real else db.execute(f"SELECT COUNT(*) n FROM {tbl} WHERE {where}", (tid,)).fetchone()["n"]
        rows = db.execute(
            f"SELECT address, balance FROM {tbl} WHERE {where} "
            "ORDER BY length(balance) DESC, balance DESC LIMIT ? OFFSET ?",
            (tid, limit, page * limit)).fetchall()
        pub = self._token_pub(tok)
        supply = int(pub["total_supply_units"] or 0) or sum(
            int(r[0]) for r in db.execute(f"SELECT balance FROM {tbl} WHERE {where}", (tid,))) or 1
        dec = tok["decimals"] if tok["decimals"] is not None else 0
        known = self._decimals_known(tok)
        holders = [{"rank": page * limit + i + 1, "address": r["address"],
                    "balance": fmt_units(r["balance"], dec) if known else r["balance"],
                    "balance_units": r["balance"], "share": int(r["balance"]) / supply}
                   for i, r in enumerate(rows)]
        return {"token": pub, "count": total, "page": page, "limit": limit,
                "more": (page + 1) * limit < total, "holders": holders,
                "balance_source": "node bbc_getTokenBalances" if use_real else "indexed"}

    def token_transfers(self, tid, q):
        tid = tid.lower()
        tok = self.db.execute("SELECT * FROM tokens WHERE id=?", (tid,)).fetchone()
        if not tok:
            return None
        page, limit = page_args(q, 50, 100)
        total = self.db.execute("SELECT COUNT(*) n FROM token_xfer WHERE token_id=?", (tid,)).fetchone()["n"]
        rows = self.db.execute(
            "SELECT x.*, b.ts FROM token_xfer x LEFT JOIN blocks b ON b.height=x.height "
            "WHERE x.token_id=? ORDER BY x.height DESC, x.idx DESC, x.seq DESC "
            "LIMIT ? OFFSET ?", (tid, limit, page * limit)).fetchall()
        dec = tok["decimals"] if tok["decimals"] is not None else 0
        known = self._decimals_known(tok)
        return {"count": total, "page": page, "limit": limit, "more": (page + 1) * limit < total,
                "transfers": [{"txid": r["txid"], "height": r["height"], "ts": r["ts"],
                               "from": r["from_addr"], "to": r["to_addr"],
                               "symbol": tok["symbol"] or "", "decimals": dec, "decimals_known": known,
                               "amount": fmt_units(r["amount"], dec) if known else r["amount"],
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
        if not term:
            return None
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
        tok = self.db.execute("SELECT id FROM tokens WHERE lower(symbol)=? LIMIT 1", (term,)).fetchone()
        if tok:
            return {"type": "token", "ref": tok["id"]}
        tok = self.db.execute(
            "SELECT id FROM tokens WHERE lower(symbol) LIKE ? OR lower(name) LIKE ? "
            "ORDER BY length(symbol) ASC LIMIT 1", (f"%{term}%", f"%{term}%"),
        ).fetchone()
        if tok:
            return {"type": "token", "ref": tok["id"]}
        for addr, meta in KNOWN_ADDRESSES.items():
            if term in (meta.get("label") or "").lower():
                return {"type": "address", "ref": addr}
        coll = self.db.execute(
            "SELECT id FROM collections WHERE lower(name) LIKE ? LIMIT 1", (f"%{term}%",),
        ).fetchone()
        if coll:
            return {"type": "nft", "ref": coll["id"]}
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
              "/app.js": ("app.js", "application/javascript; charset=utf-8"),
              "/bbc-coin-icon.png": ("bbc-coin-icon.png", "image/png"),
              "/favicon.ico": ("bbc-coin-icon.png", "image/png")}

    class H(BaseHTTPRequestHandler):
        server_version = "bbc-explorer"
        sys_version = ""
        timeout = 20  # seconds; drop slow/idle clients (slowloris)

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
            except (ValueError, KeyError, OverflowError):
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
            if p == ["labels"]:
                return api.cached("labels", 300, api.labels)
            if p == ["txs"]:
                return api.txs(q)
            if p == ["payouts"]:
                return api.payouts(q)
            if len(p) == 2 and p[0] == "address":
                return api.address(p[1], q)
            if len(p) == 3 and p[0] == "address" and p[2] == "tokens":
                return api.tokens(p[1], q)
            if len(p) == 3 and p[0] == "address" and p[2] == "token-transfers":
                return api.address_token_transfers(p[1], q)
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


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a hard cap on concurrent request threads and socket timeouts,
    so slow or numerous clients cannot exhaust threads/memory on a small host."""
    daemon_threads = True
    request_queue_size = 64
    max_threads = 64

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._slots = threading.BoundedSemaphore(self.max_threads)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n"
                                b"Connection: close\r\nRetry-After: 2\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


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
            srv = BoundedThreadingHTTPServer((host, p), handler)
            break
        except OSError as e:
            last = e
    else:
        raise last
    ix.start()
    BalanceRefresher(node, ix, db_path).start()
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

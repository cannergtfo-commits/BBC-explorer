#!/usr/bin/env python3
"""Tiny fake BBC node for testing the explorer (JSON-RPC at /rpc, read methods only).
Run:  python tools/mock_node.py 8645      then trigger a reorg:  curl localhost:8645/_reorg
"""
import hashlib, json, struct, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path.insert(0, __file__.rsplit("tools", 1)[0])
from explorer import (bech32m_encode, tagged_hash, token_id_of, collection_id_of, topic32,
                      TOPIC_TRANSFER, TOPIC_NFT_TRANSFER)

def raw(n): return hashlib.sha256(b"a%d" % n).digest()
def addr(n): return bech32m_encode("bbc", raw(n))
def h(*p): return hashlib.sha256(b"|".join(str(x).encode() for x in p)).hexdigest()
def short(s):
    b = s.encode("ascii")
    return bytes([len(b)]) + b
BASE_TS = int(time.time()) - 300 * 30 - 20
MINERS = [addr(i) for i in range(1, 4)]
CHAIN = []  # list of blocks
TXS = {}
RECEIPTS = {}
fork = [0]
TOKEN_SALT = hashlib.sha256(b"tok").digest()
COLL_SALT = hashlib.sha256(b"nft").digest()
TOKEN_ID = token_id_of(raw(10), TOKEN_SALT)
COLL_ID = collection_id_of(raw(10), COLL_SALT)
CONTRACT = addr(20)
XSS_NAME = "Demo<script>"
XSS_SYMBOL = "<img>"

def tx_prefix(sender_n, nonce, height):
    sender = raw(sender_n)
    body = struct.pack("<I", 3149922305) + sender + struct.pack("<QQQ", nonce, height + 100, 21000)
    body += (10).to_bytes(16, "little") + (1).to_bytes(16, "little")
    return sender, body

def finish(body, height, receipt):
    txid = hashlib.sha256(body).hexdigest()
    TXS[txid] = {"raw": (body + b"\x00" * 40).hex(), "height": height}
    RECEIPTS[txid] = receipt
    return txid

def receipt(status="success", events=None, contract=None):
    return {"status": status, "gas_used": 21000, "base_fee_to_miner_pool": "10500000",
            "base_fee_to_vault": "10500000", "tip_to_miner": "0", "events": events or [],
            "events_available": True, "contract_address": contract}

def make_transfer(i, height):
    sender, body = tx_prefix(i % 3 + 10, i, height)
    to = raw(1)
    body += bytes([0]) + to + (5 * 10**17 + i).to_bytes(16, "little") + (0).to_bytes(16, "little")
    return finish(body, height, receipt())

def make_native(sender_n, nonce, height, module, method, args, status="success"):
    _, body = tx_prefix(sender_n, nonce, height)
    body += bytes([4]) + struct.pack("<II", module, method) + struct.pack("<I", len(args)) + args
    body += (0).to_bytes(16, "little")
    return finish(body, height, receipt(status))

def make_call_event(height):
    _, body = tx_prefix(12, 9000 + height, height)
    body += bytes([3]) + raw(20) + (0).to_bytes(16, "little")
    entry = b"transfer"
    body += struct.pack("<I", len(entry)) + entry
    body += struct.pack("<I", 0)
    body += (0).to_bytes(16, "little")
    data = raw(12) + raw(11) + (250).to_bytes(16, "little")
    ev = {"index": 0, "contract": CONTRACT, "topic": TOPIC_TRANSFER, "data": data.hex()}
    nft = bytes(32) + raw(11) + (7).to_bytes(8, "little")
    ev2 = {"index": 1, "contract": CONTRACT, "topic": TOPIC_NFT_TRANSFER, "data": nft.hex()}
    return finish(body, height, receipt(events=[ev, ev2]))

def token_create_args():
    return (TOKEN_SALT + bytes([6]) + (1_000_000).to_bytes(16, "little") + (1000).to_bytes(16, "little")
            + bytes([1]) + (0).to_bytes(8, "little") + (0).to_bytes(16, "little")
            + short(XSS_NAME) + short(XSS_SYMBOL))

def extra_txs(height, branch):
    out = []
    if height == 14:
        out.append(make_native(10, 100, height, 1, 1, token_create_args()))
    elif height == 15:
        args = bytes.fromhex(TOKEN_ID) + raw(11) + (250).to_bytes(16, "little")
        out.append(make_native(10, 101, height, 1, 4, args))
    elif height == 16:
        args = bytes.fromhex(TOKEN_ID) + raw(12) + (100).to_bytes(16, "little")
        out.append(make_native(10, 102, height, 1, 2, args))
    elif height == 17:
        args = bytes.fromhex(TOKEN_ID) + (10).to_bytes(16, "little")
        out.append(make_native(11, 103, height, 1, 3, args))
    elif height == 20:
        args = (COLL_SALT + bytes([0]) + (0).to_bytes(2, "little") + bytes(32) + short("Relics"))
        out.append(make_native(10, 104, height, 2, 3, args))
    elif height == 21:
        args = (bytes.fromhex(COLL_ID) + raw(11) + (1).to_bytes(8, "little")
                + (1).to_bytes(16, "little") + hashlib.sha256(b"meta1").digest())
        out.append(make_native(10, 105, height, 2, 4, args))
    elif height == 22:
        args = (bytes.fromhex(COLL_ID) + (1).to_bytes(8, "little") + raw(12)
                + (1).to_bytes(16, "little"))
        out.append(make_native(11, 106, height, 2, 5, args))
    elif height == 28:
        args = bytes.fromhex(TOKEN_ID) + raw(12) + (999999).to_bytes(16, "little")
        out.append(make_native(11, 107, height, 1, 4, args, status="failed"))
    elif height == 35:
        out.append(make_call_event(height))
    elif height == 297 and branch == 0:
        args = bytes.fromhex(TOKEN_ID) + raw(1) + (5).to_bytes(16, "little")
        out.append(make_native(10, 200, height, 1, 2, args))
    elif height == 298 and branch:
        args = bytes.fromhex(TOKEN_ID) + raw(2) + (7).to_bytes(16, "little")
        out.append(make_native(10, 201, height, 1, 2, args))
    return out

def build(height, prev, branch):
    ntx = 2 if height % 7 == 0 else 0
    txids = [make_transfer(height * 10 + k, height) for k in range(ntx)]
    txids += extra_txs(height, branch)
    miner = MINERS[(height + branch) % 3]
    reward = 2_500_000_000_000_000_000 * height // 86400
    return {"id": h(height, prev, branch), "height": height, "prev_id": prev,
            "timestamp": BASE_TS + height * 30 + (height * 7919) % 25, "base_fee": "1000",
            "gas_used": 21000 * len(txids), "tx_ids": txids,
            "header": {"gas_limit": 30000000, "nonce": height, "target": "%064x" % ((1 << 256) // 11_300_000_000 - 1)},
            "coinbase": {"outputs": [{"address": miner, "amount": str(reward)}], "paid": str(reward),
                         "subsidy": str(reward), "tips": "0"}}

def grow(n, branch=0):
    for _ in range(n):
        prev = CHAIN[-1]["id"] if CHAIN else "00" * 32
        CHAIN.append(build(len(CHAIN), prev, branch))
grow(300)

def holdings_for(address):
    """Replay successful native ops + contract events for bbc_getTokenBalances."""
    from explorer import decode_tx
    bals, nfts = {}, {}
    live = {b["height"] for b in CHAIN}
    for txid, t in TXS.items():
        if t["height"] not in live:
            continue
        rec = RECEIPTS.get(txid) or {}
        if rec.get("status") != "success":
            continue
        try:
            d = decode_tx(t["raw"], "bbc")
        except Exception:
            continue
        n = (d.get("extra") or {}).get("native") or {}
        sender = d.get("sender")
        if d.get("action") == 4 and n and not n.get("decode_error"):
            if n.get("module") == 1:
                tid = n.get("id") or TOKEN_ID
                if n.get("method") == 1:
                    bals[(sender, TOKEN_ID)] = bals.get((sender, TOKEN_ID), 0) + int(n.get("initial") or 0)
                elif n.get("method") == 2:
                    bals[(n["to"], tid)] = bals.get((n["to"], tid), 0) + int(n["amount"])
                elif n.get("method") == 3:
                    bals[(sender, tid)] = bals.get((sender, tid), 0) - int(n["amount"])
                elif n.get("method") == 4:
                    bals[(sender, tid)] = bals.get((sender, tid), 0) - int(n["amount"])
                    bals[(n["to"], tid)] = bals.get((n["to"], tid), 0) + int(n["amount"])
            elif n.get("module") == 2:
                if n.get("method") == 4:
                    key = (n["to"], n["collection"], n["item_id"])
                    nfts[key] = nfts.get(key, 0) + int(n["amount"])
                elif n.get("method") == 5:
                    key_f = (sender, n["collection"], n["item_id"])
                    key_t = (n["to"], n["collection"], n["item_id"])
                    nfts[key_f] = nfts.get(key_f, 0) - int(n["amount"])
                    nfts[key_t] = nfts.get(key_t, 0) + int(n["amount"])
        for ev in rec.get("events") or []:
            data = bytes.fromhex(ev.get("data") or "")
            if ev.get("topic") == TOPIC_TRANSFER and len(data) >= 80:
                frm, to = bech32m_encode("bbc", data[0:32]), bech32m_encode("bbc", data[32:64])
                amt = int.from_bytes(data[64:80], "little")
                bals[(frm, ev["contract"])] = bals.get((frm, ev["contract"]), 0) - amt
                bals[(to, ev["contract"])] = bals.get((to, ev["contract"]), 0) + amt
            elif ev.get("topic") == TOPIC_NFT_TRANSFER and len(data) >= 72:
                frm, to = bech32m_encode("bbc", data[0:32]), bech32m_encode("bbc", data[32:64])
                iid = str(int.from_bytes(data[64:72], "little"))
                nfts[(frm, ev["contract"], iid)] = nfts.get((frm, ev["contract"], iid), 0) - 1
                nfts[(to, ev["contract"], iid)] = nfts.get((to, ev["contract"], iid), 0) + 1
    items = []
    for (who, tid), amt in bals.items():
        if who == address and amt > 0:
            items.append({"module": 1, "asset": tid, "amount": str(amt),
                          "symbol": XSS_SYMBOL if tid == TOKEN_ID else "TOK"})
    for (who, coll, iid), amt in nfts.items():
        if who == address and amt > 0:
            items.append({"module": 2, "asset": f"{coll}:{iid}", "amount": str(amt), "symbol": "Relics"})
    return items

def logs_page(p):
    frm = int(p.get("from_height") or 0)
    to = int(p.get("to_height") if p.get("to_height") is not None else (len(CHAIN) - 1))
    if to - frm + 1 > 1000:
        raise ValueError("range")
    limit = min(256, int(p.get("limit") or 100))
    items = []
    for b in CHAIN:
        if b["height"] < frm or b["height"] > to:
            continue
        for idx, txid in enumerate(b["tx_ids"]):
            rec = RECEIPTS.get(txid) or {}
            for ev in rec.get("events") or []:
                if p.get("topic") and ev.get("topic") != p.get("topic"):
                    continue
                if p.get("contract") and ev.get("contract") != p.get("contract"):
                    continue
                items.append({"height": b["height"], "block_id": b["id"], "txid": txid, "tx_index": idx,
                              "index": ev.get("index", 0), "contract": ev.get("contract"),
                              "topic": ev.get("topic"), "data": ev.get("data")})
    cursor = p.get("cursor")
    start = int(cursor) if cursor and str(cursor).isdigit() else 0
    page = items[start:start + limit]
    nxt = str(start + limit) if start + limit < len(items) else None
    return {"items": page, "next_cursor": nxt, "from_height": frm, "to_height": min(to, len(CHAIN) - 1)}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path == "/_reorg":
            del CHAIN[-5:]; fork[0] += 1; grow(8, fork[0]); return self.reply(b"ok")
        if self.path == "/_grow":
            grow(3, fork[0]); return self.reply(b"ok")
        if self.path == "/_info":
            body = json.dumps({"token_id": TOKEN_ID, "collection_id": COLL_ID, "contract": CONTRACT,
                               "creator": addr(10), "holder": addr(11), "name": XSS_NAME,
                               "symbol": XSS_SYMBOL, "best_height": len(CHAIN) - 1}).encode()
            return self.reply(body)
        self.reply(b"mock")
    def reply(self, b): self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        m, p = req["method"], req.get("params") or {}
        def err(c, msg): return {"jsonrpc": "2.0", "id": req["id"], "error": {"code": c, "message": msg}}
        try:
            if m == "bbc_chainInfo":
                r = {"chain_id": 3149922305, "network": "mainnet", "genesis_id": CHAIN[0]["id"], "best_height": len(CHAIN) - 1,
                     "best_id": CHAIN[-1]["id"], "ticker": "BBC", "decimals": 18, "block_gas_limit": 30000000,
                     "target_block_time_secs": 30, "finality": {"recommended_confirmations": 40}}
            elif m == "bbc_getBlock":
                v = p["id_or_height"]
                b = CHAIN[int(v)] if str(v).isdigit() and int(v) < len(CHAIN) else next((x for x in CHAIN if x["id"] == v), None)
                if not b: return self.out(err(-32004, "not found"), req)
                r = b
            elif m == "bbc_getTransaction":
                t = TXS.get(p["txid"]);
                if not t: return self.out(err(-32004, "not found"), req)
                r = {"txid": p["txid"], "height": t["height"], "confirmations": len(CHAIN) - t["height"], "raw": t["raw"]}
            elif m == "bbc_getReceipt":
                rec = RECEIPTS.get(p["txid"]) or receipt()
                r = dict(rec, txid=p["txid"])
            elif m == "bbc_getLogs":
                r = logs_page(p)
            elif m == "bbc_getAccount":
                r = {"address": p["address"], "balance": "89080229410000000000", "nonce": 3, "next_nonce": 3, "key_scheme": 1,
                     "storage_deposit": "0", "locked": "1450145020000000000", "spendable": "87630084390000000000", "code_hash": None}
            elif m == "bbc_getTokenBalances":
                r = {"items": holdings_for(p["address"]), "next_cursor": None}
            else: return self.out(err(-32601, "method not found"), req)
        except Exception as e: return self.out(err(-32603, "internal"), req)
        self.out({"jsonrpc": "2.0", "id": req["id"], "result": r}, req)
    def out(self, o, req): b = json.dumps(o).encode(); self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 8645), H).serve_forever()

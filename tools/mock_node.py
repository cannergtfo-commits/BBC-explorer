#!/usr/bin/env python3
"""Tiny fake BBC node for testing the explorer (JSON-RPC at /rpc, read methods only).
Run:  python tools/mock_node.py 8645      then trigger a reorg:  curl localhost:8645/_reorg
"""
import hashlib, json, struct, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path.insert(0, __file__.rsplit("tools", 1)[0])
from explorer import bech32m_encode

def addr(n): return bech32m_encode("bbc", hashlib.sha256(b"a%d" % n).digest())
def h(*p): return hashlib.sha256(b"|".join(str(x).encode() for x in p)).hexdigest()
BASE_TS = int(time.time()) - 300 * 30 - 20
MINERS = [addr(i) for i in range(1, 4)]
CHAIN = []  # list of blocks
TXS = {}
fork = [0]

def make_tx(i, height):
    sender, to = hashlib.sha256(b"a%d" % (i % 3 + 10)).digest(), hashlib.sha256(b"a1").digest()
    body = struct.pack("<I", 3149922305) + sender + struct.pack("<QQQ", i, height + 100, 21000)
    body += (10).to_bytes(16, "little") + (1).to_bytes(16, "little")
    body += bytes([0]) + to + (5 * 10**17 + i).to_bytes(16, "little") + (0).to_bytes(16, "little")
    txid = hashlib.sha256(body).hexdigest()
    TXS[txid] = {"raw": (body + b"\x00" * 40).hex(), "height": height}
    return txid

def build(height, prev, branch):
    ntx = 2 if height % 7 == 0 else 0
    txids = [make_tx(height * 10 + k, height) for k in range(ntx)]
    miner = MINERS[(height + branch) % 3]
    reward = 2_500_000_000_000_000_000 * height // 86400
    return {"id": h(height, prev, branch), "height": height, "prev_id": prev,
            "timestamp": BASE_TS + height * 30 + (height * 7919) % 25, "base_fee": "1000",
            "gas_used": 21000 * ntx, "tx_ids": txids,
            "header": {"gas_limit": 30000000, "nonce": height, "target": "%064x" % ((1 << 256) // 11_300_000_000 - 1)},
            "coinbase": {"outputs": [{"address": miner, "amount": str(reward)}], "paid": str(reward),
                         "subsidy": str(reward), "tips": "0"}}

def grow(n, branch=0):
    for _ in range(n):
        prev = CHAIN[-1]["id"] if CHAIN else "00" * 32
        CHAIN.append(build(len(CHAIN), prev, branch))
grow(300)

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path == "/_reorg":
            del CHAIN[-5:]; fork[0] += 1; grow(8, fork[0]); return self.reply(b"ok")
        if self.path == "/_grow":
            grow(3, fork[0]); return self.reply(b"ok")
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
                r = {"txid": p["txid"], "status": "success", "gas_used": 21000, "base_fee_to_miner_pool": "10500000",
                     "base_fee_to_vault": "10500000", "tip_to_miner": "0", "events": [], "events_available": True, "contract_address": None}
            elif m == "bbc_getAccount":
                r = {"address": p["address"], "balance": "89080229410000000000", "nonce": 3, "next_nonce": 3, "key_scheme": 1,
                     "storage_deposit": "0", "locked": "1450145020000000000", "spendable": "87630084390000000000", "code_hash": None}
            elif m == "bbc_getTokenBalances":
                r = {"items": [{"module": 1, "asset": "ab" * 32, "amount": "1000", "symbol": "<img src=x onerror=alert(1)>"}], "next_cursor": None}
            else: return self.out(err(-32601, "method not found"), req)
        except Exception as e: return self.out(err(-32603, "internal"), req)
        self.out({"jsonrpc": "2.0", "id": req["id"], "result": r}, req)
    def out(self, o, req): b = json.dumps(o).encode(); self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 8645), H).serve_forever()

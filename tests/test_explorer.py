#!/usr/bin/env python3
"""Automated tests for BBC Explorer holders, tokens, NFTs, pagination and reorgs."""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import explorer as ex  # noqa: E402


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http_json(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


def wait_http(url, timeout=20):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            return http_json(url)
        except Exception as e:
            last = e
            time.sleep(0.1)
    raise AssertionError(f"timeout waiting for {url}: {last}")


class DecodeTests(unittest.TestCase):
    def test_tagged_hash_and_ids(self):
        creator = bytes.fromhex("11" * 32)
        salt = bytes.fromhex("22" * 32)
        tid = ex.token_id_of(creator, salt)
        self.assertEqual(len(tid), 64)
        self.assertEqual(tid, ex.tagged_hash("BBC/v1/token-id", creator, salt).hex())
        self.assertNotEqual(tid, ex.collection_id_of(creator, salt))

    def test_topic_padding(self):
        self.assertEqual(ex.topic32("Transfer"), (b"Transfer" + bytes(24)).hex())
        self.assertEqual(len(ex.TOPIC_NFT_TRANSFER), 64)

    def test_fmt_units(self):
        self.assertEqual(ex.fmt_units(1500000, 6), "1.5")
        self.assertEqual(ex.fmt_units(42, 0), "42")


class ExplorerNodeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node_port = free_port()
        cls.http_port = free_port()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = os.path.join(cls.tmp.name, "explorer.db")
        cls.mock = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "tools", "mock_node.py"), str(cls.node_port)],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_http(f"http://127.0.0.1:{cls.node_port}/_info")
        cls.info = http_json(f"http://127.0.0.1:{cls.node_port}/_info")
        cls.srv, cls.ix, cls.api = ex.start_explorer(
            f"http://127.0.0.1:{cls.node_port}", cls.db, "127.0.0.1", cls.http_port,
            rps=200, poll=0.2)
        import threading
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.http_port}"
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                st = http_json(cls.base + "/api/status")
                if st.get("indexed_height") == st.get("best_height") == 299:
                    break
            except Exception:
                pass
            time.sleep(0.2)
        else:
            raise AssertionError("explorer did not catch up to mock tip")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.srv.shutdown()
        except Exception:
            pass
        cls.mock.terminate()
        cls.mock.wait(timeout=5)
        cls.tmp.cleanup()

    def get(self, path):
        return http_json(self.base + path)

    def test_status_counts(self):
        st = self.get("/api/status")
        self.assertGreaterEqual(st["holder_count"], 3)
        self.assertGreaterEqual(st["token_count"], 1)
        self.assertGreaterEqual(st["nft_collections"], 1)
        self.assertGreaterEqual(st["nft_items"], 1)

    def test_holders_pagination_and_search(self):
        a = self.get("/api/holders?limit=2&page=0")
        b = self.get("/api/holders?limit=2&page=1")
        self.assertEqual(len(a["holders"]), 2)
        self.assertTrue(a["more"])
        self.assertNotEqual(a["holders"][0]["address"], b["holders"][0]["address"])
        self.assertEqual(a["holders"][0]["rank"], 1)
        self.assertGreater(a["holders"][0]["share"], 0)
        self.assertLessEqual(a["holders"][0]["share"], 1)
        addr = a["holders"][0]["address"]
        found = self.get("/api/holders?q=" + addr)
        self.assertEqual(found["holders"][0]["address"], addr)
        self.assertEqual(found["holders"][0]["rank"], 1)

    def test_token_index_and_failed_tx(self):
        tid = self.info["token_id"]
        tok = self.get("/api/token/" + tid)
        self.assertEqual(tok["id"], tid)
        self.assertEqual(tok["symbol"], self.info["symbol"])
        self.assertEqual(tok["name"], self.info["name"])
        self.assertEqual(tok["kind"], "native")
        # CREATE 1000 + MINT 100 - BURN 10 + mint 5 at 297 = 1095; failed transfer ignored
        self.assertEqual(tok["total_supply_units"], "1095")
        holders = self.get(f"/api/token/{tid}/holders?limit=10")
        self.assertGreaterEqual(holders["count"], 2)
        addrs = {h["address"] for h in holders["holders"]}
        self.assertIn(self.info["holder"], addrs)
        xfer = self.get(f"/api/token/{tid}/transfers?limit=50")
        kinds = {t["kind"] for t in xfer["transfers"]}
        self.assertIn("create", kinds)
        self.assertIn("transfer", kinds)
        self.assertIn("mint", kinds)
        self.assertIn("burn", kinds)
        self.assertFalse(any(t["amount_units"] == "999999" for t in xfer["transfers"]))

    def test_token_pagination(self):
        tid = self.info["token_id"]
        page0 = self.get(f"/api/token/{tid}/transfers?limit=2&page=0")
        page1 = self.get(f"/api/token/{tid}/transfers?limit=2&page=1")
        self.assertEqual(len(page0["transfers"]), 2)
        self.assertTrue(page0["more"])
        self.assertNotEqual(page0["transfers"][0]["txid"], page1["transfers"][0]["txid"])
        listed = self.get("/api/tokens?limit=1&page=0")
        self.assertEqual(len(listed["tokens"]), 1)
        self.assertGreaterEqual(listed["count"], 1)

    def test_nfts_collection_item_and_address(self):
        cid = self.info["collection_id"]
        coll = self.get("/api/nft/" + cid)
        self.assertEqual(coll["name"], "Relics")
        self.assertGreaterEqual(coll["item_count"], 1)
        item = self.get(f"/api/nft/{cid}/1")
        self.assertEqual(item["item"]["item_id"], "1")
        owners = {h["address"] for h in item["holders"]}
        self.assertTrue(owners)
        self.assertNotIn(self.info["holder"], owners)
        kinds = {t["kind"] for t in item["transfers"]}
        self.assertIn("mint", kinds)
        self.assertIn("transfer", kinds)
        addr = self.get("/api/address/" + self.info["holder"])
        self.assertIn("holder_rank", addr)
        self.assertTrue(any(h["id"] == self.info["token_id"] for h in addr["token_holdings"]))
        listed = self.get("/api/nfts?limit=10")
        self.assertGreaterEqual(listed["count"], 1)

    def test_contract_events_indexed(self):
        contract = self.info["contract"]
        tok = self.get("/api/token/" + contract)
        self.assertEqual(tok["kind"], "contract")
        xfer = self.get(f"/api/token/{contract}/transfers")
        self.assertTrue(any(t["amount_units"] == "250" for t in xfer["transfers"]))
        coll = self.get("/api/nft/" + contract)
        self.assertEqual(coll["kind"], "contract")
        item = self.get(f"/api/nft/{contract}/7")
        self.assertEqual(item["item"]["supply"], "1")

    def test_search_token_and_collection(self):
        t = self.get("/api/search?q=" + self.info["token_id"])
        self.assertEqual(t, {"type": "token", "ref": self.info["token_id"]})
        n = self.get("/api/search?q=" + self.info["collection_id"])
        self.assertEqual(n, {"type": "nft", "ref": self.info["collection_id"]})

    def test_address_live_tokens_escape_payload_is_json(self):
        tok = self.get("/api/address/" + self.info["creator"] + "/tokens")
        self.assertTrue(tok["items"])
        self.assertIn("<", tok["items"][0]["symbol"])

    def test_missing_entities_404(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(self.base + "/api/token/" + "ab" * 32)
        self.assertEqual(cm.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(self.base + "/api/holders?page=nope")
        self.assertEqual(cm.exception.code, 400)

class ReorgTests(unittest.TestCase):
    def test_reorg_rolls_back_assets(self):
        node_port, http_port = free_port(), free_port()
        tmp = tempfile.TemporaryDirectory()
        db = os.path.join(tmp.name, "explorer.db")
        mock = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "tools", "mock_node.py"), str(node_port)],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            info = wait_http(f"http://127.0.0.1:{node_port}/_info")
            srv, ix, api = ex.start_explorer(
                f"http://127.0.0.1:{node_port}", db, "127.0.0.1", http_port, rps=200, poll=0.2)
            import threading
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{http_port}"
            deadline = time.time() + 60
            while time.time() < deadline:
                try:
                    st = http_json(base + "/api/status")
                    if st.get("indexed_height") == 299 and st.get("best_height") == 299:
                        break
                except Exception:
                    pass
                time.sleep(0.2)
            else:
                self.fail("explorer did not catch up before reorg")
            tid = info["token_id"]
            before = http_json(base + "/api/token/" + tid)
            self.assertEqual(before["total_supply_units"], "1095")
            urllib.request.urlopen(f"http://127.0.0.1:{node_port}/_reorg").read()
            after = None
            deadline = time.time() + 30
            while time.time() < deadline:
                tok = http_json(base + "/api/token/" + tid)
                tip = ix.state.get("best_height")
                indexed = api.db.execute("SELECT MAX(height) h FROM blocks").fetchone()["h"]
                if tip is not None and indexed == tip and tip >= 302 and tok["total_supply_units"] == "1097":
                    after = tok
                    break
                time.sleep(0.2)
            self.assertIsNotNone(after, "reorg did not reindex token supply")
            self.assertEqual(after["total_supply_units"], "1097")
            holders = http_json(base + "/api/holders?limit=5")
            self.assertGreaterEqual(holders["holder_count"], 3)
            self.assertGreaterEqual(ix.state["reorgs"], 1)
            srv.shutdown()
        finally:
            mock.terminate()
            mock.wait(timeout=5)
            tmp.cleanup()


class MigrationTests(unittest.TestCase):
    def test_upgrade_old_schema_sets_backfill(self):
        tmp = tempfile.TemporaryDirectory()
        path = os.path.join(tmp.name, "old.db")
        db = sqlite3.connect(path)
        db.executescript("""
        CREATE TABLE blocks(
          height INTEGER PRIMARY KEY, id TEXT UNIQUE, prev_id TEXT, ts INTEGER, base_fee TEXT,
          gas_used INTEGER, gas_limit INTEGER, ntx INTEGER, target TEXT, nonce TEXT,
          miner TEXT, paid TEXT, subsidy TEXT, tips TEXT);
        CREATE TABLE coinbase(height INTEGER, idx INTEGER, address TEXT, amount TEXT,
          PRIMARY KEY(height, idx));
        CREATE TABLE txs(
          txid TEXT PRIMARY KEY, height INTEGER, idx INTEGER, sender TEXT, to_addr TEXT, action INTEGER,
          amount TEXT, nonce INTEGER, status TEXT, gas_used INTEGER, fee_pool TEXT, fee_vault TEXT,
          tip TEXT, contract_address TEXT, info TEXT);
        CREATE TABLE addr_tx(address TEXT, height INTEGER, idx INTEGER, txid TEXT, role TEXT);
        CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
        """)
        miner = ex.bech32m_encode("bbc", b"\x01" * 32)
        db.execute("INSERT INTO blocks VALUES(1,'aa','00',1,'1',0,1,0,'ff','0',?, '1000','1000','0')", (miner,))
        db.execute("INSERT INTO coinbase VALUES(1,0,?, '1000')", (miner,))
        db.execute("INSERT INTO meta VALUES('genesis','aa')")
        db.commit()
        db.close()
        opened = ex.open_db(path)
        tables = {r[0] for r in opened.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for name in ("holders", "tokens", "collections", "nft_items", "asset_ops"):
            self.assertIn(name, tables)
        cols = {r[1] for r in opened.execute("PRAGMA table_info(txs)")}
        self.assertIn("events", cols)
        self.assertEqual(opened.execute("SELECT v FROM meta WHERE k='need_backfill'").fetchone()["v"], "1")
        opened.close()
        tmp.cleanup()

    def test_holder_rebuild_from_old_index(self):
        tmp = tempfile.TemporaryDirectory()
        path = os.path.join(tmp.name, "old.db")
        db = ex.open_db(path)
        miner = ex.bech32m_encode("bbc", b"\x02" * 32)
        db.execute("INSERT INTO blocks VALUES(1,'bb','00',1,'1',0,1,0,'ff','0',?, '5000','5000','0')", (miner,))
        db.execute("INSERT INTO coinbase VALUES(1,0,?, '5000')", (miner,))
        db.commit()
        ex.rebuild_holders_from_index(db, "bbc")
        row = db.execute("SELECT balance FROM holders WHERE address=?", (miner,)).fetchone()
        self.assertEqual(row["balance"], "5000")
        db.close()
        tmp.cleanup()


class HolderCountTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "holders.db")
        miner = ex.bech32m_encode("bbc", b"\x01" * 32)
        self.addrs = [ex.bech32m_encode("bbc", bytes([i]) * 32) for i in range(1, 7)]
        self.db = ex.open_db(self.path)
        self.db.execute("INSERT INTO blocks VALUES(1,'aa','00',1,'1',0,1,0,'ff','0',?, '1000','1000','0')",
                        (miner,))
        # The derived index disagrees with the node's actual balances.
        self.db.execute("INSERT INTO holders VALUES(?, '9000', 1)", (self.addrs[0],))
        self.db.execute("INSERT INTO holders VALUES(?, '1000', 1)", (self.addrs[1],))
        self.db.commit()

        class Node:
            def call(inner, method, **params):
                if method == "bbc_getAccount":
                    row = self.db.execute("SELECT balance FROM real_balance WHERE address=?",
                                          (params["address"],)).fetchone()
                    balance = (row["balance"] if row else None) or "0"
                    return {"balance": balance, "locked": "0", "spendable": balance, "nonce": 0}
                raise AssertionError(method)

        node = Node()
        self.api = ex.Api(node, ex.Indexer(node, self.path, 1), self.path)

    def tearDown(self):
        self.api.db.close()
        self.db.close()
        self.tmp.cleanup()

    def assert_counts(self, expected):
        status = self.api.status()
        holders = self.api.holders({})
        self.assertEqual(status["holder_count"], expected)
        self.assertEqual(holders["holder_count"], expected)
        for response in (status, holders):
            self.assertEqual(response["indexed_holder_count"], 2)
        for addr in self.addrs:
            detail = self.api.address(addr, {})
            self.assertEqual(detail["holder_count"], expected)
            self.assertEqual(detail["indexed_holder_count"], 2)
        return status, holders

    def test_counts_use_actual_balances(self):
        a = self.addrs
        self.db.executemany("INSERT INTO real_balance(address, balance) VALUES(?,?)", [
            (a[0], "0"), (a[1], "300"), (a[2], "500"), (a[3], "100"),
            (a[4], None), (a[5], "0")])
        self.db.commit()
        status, holders = self.assert_counts(3)
        self.assertEqual(status["real_holder_count"], 3)
        self.assertEqual([h["address"] for h in holders["holders"]], [a[2], a[1], a[3]])
        self.assertEqual(self.api.address(a[1], {})["holder_rank"], 2)
        self.assertIsNone(self.api.address(a[0], {})["holder_rank"])

    def test_fallback_before_first_balance_refresh(self):
        self.assert_counts(2)
        self.db.execute("INSERT INTO real_balance(address, balance) VALUES(?,NULL)", (self.addrs[0],))
        self.db.execute("INSERT INTO real_balance(address, balance) VALUES(?,NULL)", (self.addrs[1],))
        self.db.commit()
        self.assert_counts(2)

    def test_all_actual_balances_zero(self):
        self.db.executemany("INSERT INTO real_balance(address, balance) VALUES(?, '0')",
                            [(a,) for a in self.addrs])
        self.db.commit()
        status, holders = self.assert_counts(0)
        self.assertEqual(status["real_holder_count"], 0)
        self.assertEqual(holders["holders"], [])


if __name__ == "__main__":
    unittest.main()

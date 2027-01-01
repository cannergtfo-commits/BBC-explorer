import json
import os
import struct
import tempfile
import unittest

import explorer as ex

QK_ID = "4382b24a92d2b295d1799f6c1aae4dc1a0e39b8e25468cc643ec1ef9a24dd298"
QK_CREATOR = "bbc1qzutl5ahtwr637jdyz7htdr0cpvwufldtd35ej8vyfur707y50ydumcxyjw"
USER_ADDR = "bbc1qpkjtn0u6d9f4kq5qyfvpy5zavv865a5y7pgfvtrnvuej9t0jn66uygv9uw"
STAKING_ADDR = "bbc1qz4v3tjuhjyy35e2amnmgy2yfn5j0mk7xgnr33y0mprujx5qq8gnukj2ygx"
CLAIM_ADDR = "bbc1qq55qnd0agznxverlg7j87egwtcg6dss0cvwcn9f9l0c3skm36e3cz82pl4"
DEX_ADDR = "bbc1qrt53ctqh6vvzpea9rhmu555df8jv0jvm4vjq8lrz6aalcvvlkwtsrx5l0h"
POOL_ID = "e9479d98ad8c313edd48692fad44d026c025e5ed9a5c324cc549a8d43485704e"


class _DummyIx:
    state = {"best_height": 54656, "chain": {"network": "mainnet"}, "node_ok": True, "error": None, "reorgs": 0, "last_reorg": None}


class TokenTrackerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = ex.open_db(self.tmp.name)
        self.api = ex.Api(None, _DummyIx(), self.tmp.name)
        # Seed QK token exactly as on mainnet (10^33 base units = 1,000,000,000,000,000 QK, 18 decimals)
        ex.apply_asset_op(self.db, {
            "op": "token_create", "id": QK_ID, "kind": "native", "symbol": "QK",
            "name": "QuantumKitty", "decimals": 18, "creator": QK_CREATOR,
            "max_supply": "1000000000000000000000000000000000", "flags": 0,
            "period_blocks": 0, "period_cap": "0", "height": 3509,
            "txid": "bbde5ca9dde5075fea722c3c0b6f539eb6af6e16ab93aaddc6be88fde6055cdd",
        })
        ex.apply_asset_op(self.db, {
            "op": "token_move", "id": QK_ID, "from": None, "to": QK_CREATOR,
            "amount": "1000000000000000000000000000000000", "height": 3509, "idx": 0, "seq": 0,
            "txid": "bbde5ca9dde5075fea722c3c0b6f539eb6af6e16ab93aaddc6be88fde6055cdd",
            "kind": "native", "kind_xfer": "create",
        })
        self.db.commit()

    def tearDown(self):
        self.db.close()
        if hasattr(self.api.local, "db"):
            self.api.local.db.close()
        os.unlink(self.tmp.name)

    def test_qk_total_supply_never_exceeds_max_supply(self):
        """Regression test for live explorer bug where clamped negative balances inflated QK total_supply."""
        # Simulate an address with 0 indexed balance transferring 3,000.000000000000222395 QK
        # (exactly what happened at mainnet height 41358 after an unindexed contract claim).
        ex.apply_asset_op(self.db, {
            "op": "token_move", "id": QK_ID,
            "from": "bbc1qr8e7kh5w2vztgkzf0ghvuekeql88z6gqvr4s9435fn77p783hvnzvydza8",
            "to": "bbc1qrn35mqc7tq4awrvl9sa6ew0nzur3fuxjqanfl0aqexpt5k2vuywx5hlmdl",
            "amount": "3000000000000000222395", "height": 41358, "idx": 0, "seq": 0,
            "txid": "63ef75da96feefffa97b19b609af0cc33f054c0381fd1bb0cf490bca0a25f149",
            "kind": "native", "kind_xfer": "transfer",
        })
        self.db.commit()
        tok = self.api.token(QK_ID)
        self.assertEqual(tok["total_supply_units"], "1000000000000000000000000000000000")
        self.assertEqual(tok["max_supply_units"], "1000000000000000000000000000000000")
        self.assertEqual(tok["total_supply"], "1000000000000000")
        self.assertEqual(tok["max_supply"], "1000000000000000")
        self.assertLessEqual(int(tok["total_supply_units"]), int(tok["max_supply_units"]))

    def test_staking_reward_claimed_decoding_mainnet_fixture(self):
        """Decode exact mainnet RewardClaimed event from user's Dec 31 QK claim tx."""
        ev = {
            "contract": STAKING_ADDR,
            "topic": ex.TOPIC_REWARD_CLAIMED,
            "data": "010000000000000000000000000000006d25cdfcd34a9ad8140112c09282eb187d53b4278284b1639b3999156f94f5aebae8a2919f9925628026000000000000",
        }
        n = ex.record_contract_token_transfers(
            self.db, "bbc", 52979, 0, "f41c38ea0b239aceb95422bd219bdbb5f3d4b3a287c4c2b03d25ce63cb2ea092",
            USER_ADDR, STAKING_ADDR, "0", "success", [ev],
        )
        self.db.commit()
        self.assertEqual(n, 1)
        xfers = self.api._token_transfers_for_tx("f41c38ea0b239aceb95422bd219bdbb5f3d4b3a287c4c2b03d25ce63cb2ea092")
        self.assertEqual(len(xfers), 1)
        self.assertEqual(xfers[0]["symbol"], "QK")
        self.assertEqual(xfers[0]["from"], STAKING_ADDR)
        self.assertEqual(xfers[0]["to"], USER_ADDR)
        self.assertEqual(xfers[0]["kind"], "reward_claim")
        self.assertTrue(int(xfers[0]["amount_units"]) > 0)

    def test_dex_pool_id_and_lp_share_indexing(self):
        """Verify BBC DEX pool_id hash, Swap decoding, and QK/BBC LP share token discovery."""
        self.assertEqual(ex.dex_pool_id(QK_ID), POOL_ID)
        # Mainnet Mint event from block 6013 (1 BBC + QK -> LP shares)
        mint_ev = {
            "contract": DEX_ADDR,
            "topic": ex.TOPIC_DEX_MINT,
            "data": "e9479d98ad8c313edd48692fad44d026c025e5ed9a5c324cc549a8d43485704e6d25cdfcd34a9ad8140112c09282eb187d53b4278284b1639b3999156f94f5ae000064a7b3b6e00d0000000000000000000000e4d20cc8dcd2b752000000000018fc3fb2bac9e0191e02000000000000",
        }
        n = ex.record_contract_token_transfers(
            self.db, "bbc", 6013, 0, "11a4fae5d4f05400000000000000000000000000000000000000000000000000",
            USER_ADDR, DEX_ADDR, "1000000000000000000", "success", [mint_ev],
        )
        self.db.commit()
        self.assertEqual(n, 2)  # QK liquidity_add + QK/BBC LP lp_mint
        lp = self.api.token(POOL_ID)
        self.assertIsNotNone(lp)
        self.assertEqual(lp["kind"], "lp")
        self.assertEqual(lp["symbol"], "QK/BBC LP")
        self.assertEqual(lp["holders"], 1)
        self.assertEqual(lp["pair"]["token_id"], QK_ID)
        self.assertEqual(lp["pair"]["symbol"], "QK")

        # Mainnet Swap event (BBC -> QK)
        swap_ev = {
            "contract": DEX_ADDR,
            "topic": ex.TOPIC_DEX_SWAP,
            "data": "e9479d98ad8c313edd48692fad44d026c025e5ed9a5c324cc549a8d43485704e00000000000000000000000000000000000000000000000000000000000000000000c16ff286230000000000000000009c0aa18eb4f0bbf109d10000000000006d25cdfcd34a9ad8140112c09282eb187d53b4278284b1639b3999156f94f5ae",
        }
        ns = ex.record_contract_token_transfers(
            self.db, "bbc", 12527, 0, "4f355870f167c400000000000000000000000000000000000000000000000000",
            USER_ADDR, DEX_ADDR, "10000000000000000", "success", [swap_ev],
        )
        self.db.commit()
        self.assertEqual(ns, 1)
        sxf = self.api._token_transfers_for_tx("4f355870f167c400000000000000000000000000000000000000000000000000")
        self.assertEqual(sxf[0]["kind"], "swap_out")
        self.assertEqual(sxf[0]["symbol"], "QK")
        self.assertEqual(sxf[0]["to"], USER_ADDR)

    def test_universal_search_symbols_and_labels(self):
        self.assertEqual(self.api.search("QK"), {"type": "token", "ref": QK_ID})
        self.assertEqual(self.api.search("quantumkitty"), {"type": "token", "ref": QK_ID})
        self.assertEqual(
            self.api.search("Pool #1"),
            {"type": "address", "ref": "bbc1qzw2mqmtsu49xgawxea2ccysukvzdmve5vm4llqftq86lz4cqu5axfcrwca"},
        )
        self.assertEqual(self.api.search("Staking Rewards"), {"type": "address", "ref": STAKING_ADDR})


if __name__ == "__main__":
    unittest.main()

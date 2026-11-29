"""Tests for wallet.py (balance on the pool + fiat value) and its server seams.

No network: every fetch goes through an injected `get`. The addresses here are placeholders, never a real
wallet. import_config runs against the temp config of test_server_misc (tests/_artifacts/), never against the
production config.json, and restores it in tearDown.
"""
import importlib.util as ilu
import os
import time
import unittest
from pathlib import Path

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = ilu.spec_from_file_location("cdp_wallet", os.path.join(REPO, "wallet.py"))
wallet = ilu.module_from_spec(_spec)
_spec.loader.exec_module(wallet)

ADDR = "PLACEHOLDERaddress0123456789"
CFG = {"enabled": True, "address": ADDR, "pool_api": "https://pool.example/api",
       "chain_api": "https://chain.example/api/explorer", "coingecko_id": "pearl-2"}
CHAIN = {"address": ADDR, "balance": 50227426, "txCount": 1}
STATS = {"config": {"coinUnits": 100000000, "symbol": "PEARL"}}
ADDR_STATS = {"stats": {"balance": "1234500000", "paid": 250000000}}
PRICE = {"pearl-2": {"eur": 1.49, "usd": 1.63, "last_updated_at": 1795956408}}


def fake_get(calls, stats=STATS, addr=ADDR_STATS, price=PRICE, chain=CHAIN, fail=()):
    def get(url):
        calls.append(url)
        if "chain.example" in url:
            if "chain" in fail:
                raise OSError("down")
            return chain
        if "coingecko" in url:
            if "price" in fail:
                raise OSError("down")
            return price
        if "pool" in fail:
            raise OSError("down")
        return addr if "stats_address" in url else stats
    return get


class ValidateTests(unittest.TestCase):
    def test_empty_address_is_a_value_and_switches_off(self):
        cfg, errs = wallet.validate({"enabled": True, "address": ""})
        self.assertEqual(errs, [])
        self.assertFalse(cfg["enabled"])

    def test_bad_address_pool_and_coin_are_rejected(self):
        _, errs = wallet.validate({"address": "bad address!", "pool_api": "http://x", "coingecko_id": "Pearl 2"})
        self.assertEqual(sorted(errs), ["srv.wallet_address_invalid", "srv.wallet_coin_invalid",
                                        "srv.wallet_pool_invalid"])

    def test_defaults_fill_missing_fields(self):
        cfg, errs = wallet.validate({"enabled": True, "address": ADDR})
        self.assertEqual(errs, [])
        self.assertEqual(cfg["pool_api"], wallet.DEFAULTS["pool_api"])
        self.assertEqual(cfg["coingecko_id"], "pearl-2")

    def test_mask(self):
        self.assertEqual(wallet.mask(ADDR), "PLACEH…6789")


class ParseTests(unittest.TestCase):
    def test_balance_in_coins_from_atomic_units_and_string_counters(self):
        pool, err = wallet.parse_pool(STATS, ADDR_STATS)
        self.assertIsNone(err)
        self.assertAlmostEqual(pool["balance"], 12.345)
        self.assertAlmostEqual(pool["paid"], 2.5)
        self.assertEqual(pool["symbol"], "PEARL")

    def test_pool_error_is_named_not_zero(self):
        pool, err = wallet.parse_pool(STATS, {"error": "Invalid address"})
        self.assertIsNone(pool)
        self.assertEqual(err, "wallet.pool_error")

    def test_missing_unit_is_not_guessed(self):
        self.assertEqual(wallet.parse_pool({"config": {}}, ADDR_STATS), (None, "wallet.no_units"))

    def test_price(self):
        price, err = wallet.parse_price(PRICE, "pearl-2")
        self.assertEqual((price["eur"], price["usd"], err), (1.49, 1.63, None))
        self.assertEqual(wallet.parse_price({}, "pearl-2"), (None, "wallet.price_failed"))


class FetchTests(unittest.TestCase):
    def test_address_goes_to_the_pool_only(self):
        calls = []
        out = wallet.fetch(CFG, get=fake_get(calls))
        self.assertEqual(out["errors"], [])
        self.assertAlmostEqual(out["balance"] * out["eur"], 12.345 * 1.49)
        self.assertTrue(all("pool.example" in u or "chain.example" in u for u in calls if ADDR in u))
        self.assertFalse(any(ADDR in u for u in calls if "coingecko" in u))

    def test_each_source_fails_on_its_own(self):
        out = wallet.fetch(CFG, get=fake_get([], fail=("price",)))
        self.assertAlmostEqual(out["balance"], 12.345)
        self.assertIsNone(out["eur"])
        self.assertEqual(out["errors"], ["wallet.price_failed"])
        out = wallet.fetch(CFG, get=fake_get([], fail=("pool",)))
        self.assertIsNone(out["balance"])
        self.assertEqual(out["eur"], 1.49)
        self.assertEqual(out["errors"], ["wallet.pool_failed"])

    def test_partial_pool_answer_keeps_the_last_good_balance(self):
        """Crosscheck (Maya) bug: "paid" without "balance" dropped the kept balance, total went to "-" silently."""
        good = wallet._merge(None, wallet.fetch(CFG, get=fake_get([])))
        partial = dict(good, balance=None, paid=99.0, at=good["at"] + 300)
        merged = wallet._merge(good, partial)
        self.assertAlmostEqual(merged["balance"], 12.345)
        self.assertEqual(merged["paid"], 99.0)                     # the new field is taken
        self.assertEqual(merged["pool_at"], good["pool_at"])       # the balance keeps its own age

    def test_failed_refetch_keeps_the_last_good_value_with_its_age(self):
        good = wallet._merge(None, wallet.fetch(CFG, get=fake_get([])))
        later = wallet.fetch(CFG, get=fake_get([], fail=("pool", "price")))
        merged = wallet._merge(good, later)
        self.assertAlmostEqual(merged["balance"], 12.345)
        self.assertEqual(merged["eur"], 1.49)
        self.assertEqual(merged["pool_at"], good["pool_at"])       # the age of the kept value, not "now"
        self.assertEqual(merged["errors"], ["wallet.pool_failed", "wallet.price_failed"])


class ChainTests(unittest.TestCase):
    def test_chain_balance_in_coins(self):
        chain, err = wallet.parse_chain(CHAIN, ADDR)
        self.assertIsNone(err)
        self.assertAlmostEqual(chain["chain"], 0.50227426)   # same value as the official explorer shows

    def test_answer_for_another_address_is_not_taken(self):
        self.assertEqual(wallet.parse_chain({**CHAIN, "address": "prl1other"}, ADDR), (None, "wallet.chain_failed"))

    def test_empty_chain_api_is_a_valid_choice(self):
        cfg, errs = wallet.validate({"enabled": True, "address": ADDR, "chain_api": ""})
        self.assertEqual((cfg["chain_api"], errs), ("", []))
        calls = []
        wallet.fetch(cfg, get=fake_get(calls))
        self.assertFalse(any("chain" in u for u in calls))

    def test_http_chain_api_is_rejected(self):
        self.assertIn("srv.wallet_chain_invalid", wallet.validate({"address": ADDR, "chain_api": "http://x"})[1])


class StatusTests(unittest.TestCase):
    def setUp(self):
        self._fetch = wallet.fetch
        wallet._STATE.update(at=0.0, busy=False, key=None, data=None)

    def tearDown(self):
        wallet.fetch = self._fetch
        wallet._STATE.update(at=0.0, busy=False, key=None, data=None)

    def test_disabled_says_nothing_else(self):
        self.assertEqual(wallet.status({"enabled": False, "address": ADDR}), {"enabled": False})

    def test_first_call_is_pending_and_never_carries_the_address(self):
        wallet.fetch = lambda cfg, get=None: self._fetch(cfg, get=fake_get([]))
        out = wallet.status(CFG)
        self.assertTrue(out["pending"])
        self.assertNotIn(ADDR, repr(out))
        for _ in range(100):                     # background refresh with a fake source: done in ms
            if not wallet._STATE["busy"]:
                break
            time.sleep(0.01)
        out = wallet.status(CFG)
        self.assertFalse(out["pending"])
        self.assertAlmostEqual(out["balance"], 12.345)
        self.assertAlmostEqual(out["total"], 12.345 + 0.50227426)
        self.assertNotIn(ADDR, repr(out))
        self.assertEqual(out["address_mask"], wallet.mask(ADDR))

    def test_missing_chain_part_gives_no_total(self):
        wallet.fetch = lambda cfg, get=None: self._fetch(cfg, get=fake_get([], fail=("chain",)))
        wallet.status(CFG)
        for _ in range(100):
            if not wallet._STATE["busy"]:
                break
            time.sleep(0.01)
        out = wallet.status(CFG)
        self.assertAlmostEqual(out["balance"], 12.345)
        self.assertIsNone(out["total"])                     # a smaller sum must not look complete
        self.assertIn("wallet.chain_failed", out["errors"])


class ServerSeamTests(unittest.TestCase):
    """apply_config validates the wallet block through wallet.validate (one definition of the rules)."""

    @classmethod
    def setUpClass(cls):
        from tests.test_server_misc import server
        cls.server = server
        assert Path(server.CFG_PATH).resolve() != Path(REPO, "config.json").resolve(), "production config"

    def setUp(self):
        self.saved_cfg = dict(self.server.CFG)
        self.saved_file = Path(self.server.CFG_PATH).read_text()

    def tearDown(self):
        self.server.CFG.clear()
        self.server.CFG.update(self.saved_cfg)
        Path(self.server.CFG_PATH).write_text(self.saved_file)
        bak = Path(str(self.server.CFG_PATH) + ".bak")
        if bak.exists():
            bak.unlink()

    def export(self, **kw):
        return {"machines": [{"host": "127.0.0.1", "name": "local"}], "scan_ports": "8080-8081",
                "engines": {}, "timeout_s": 4.0, "poll_s": 2.0, "rediscover_s": 30, "allowed_hosts": [], **kw}

    def test_valid_wallet_is_stored(self):
        ok, msgs, _ = self.server.import_config(self.export(wallet={"enabled": True, "address": ADDR}), True)
        self.assertTrue(ok, msgs)
        self.assertEqual(self.server.CFG["wallet"]["address"], ADDR)
        self.assertEqual(self.server.CFG["wallet"]["coingecko_id"], "pearl-2")

    def test_invalid_address_is_rejected(self):
        ok, msgs, _ = self.server.import_config(self.export(wallet={"enabled": True, "address": "x y"}), True)
        self.assertFalse(ok)
        self.assertIn("srv.wallet_address_invalid", [m[0] for m in msgs])


if __name__ == "__main__":
    unittest.main()

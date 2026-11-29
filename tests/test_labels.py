"""Hardware labels per machine: each graph shows its own resource (GPU / CPU / RAM) instead of the machine name.

Labels are derived from what a machine reports and can be overridden per machine in the config. Pure functions
plus the apply_config seam; no network, the test config only (never the production config.json).
"""
import json
import unittest
from pathlib import Path

from tests.test_server_misc import server


def node(host, gpus=(), cpu=None, ram=None, online=True, machine=None):
    return {"host": host, "online": online, "machine": machine or host, "cpu_name": cpu, "ram_total": ram,
            "gpus": [{"name": g} for g in gpus]}


class ShortNameTests(unittest.TestCase):
    def test_gpu_names_lose_vendor_and_marketing_words(self):
        cases = {"NVIDIA GeForce RTX 3090": "RTX 3090", "AMD Radeon RX 7900 XTX": "RX 7900 XTX",
                 "Intel(R) Arc(TM) A770 Graphics": "Arc A770", "NVIDIA RTX A6000": "RTX A6000"}
        for raw, want in cases.items():
            self.assertEqual(server.gpu_short(raw), want, raw)

    def test_cpu_names_keep_the_model(self):
        cases = {"Intel(R) Core(TM) i9-9900K CPU @ 3.60GHz": "i9-9900K",
                 "AMD Ryzen 9 7945HX with Radeon Graphics": "Ryzen 9 7945HX",
                 "AMD EPYC 7763 64-Core Processor": "EPYC 7763",
                 "Intel(R) Xeon(R) Gold 6248 CPU @ 2.50GHz": "Xeon Gold 6248",
                 "13th Gen Intel(R) Core(TM) i7-13700K": "i7-13700K",
                 "Intel(R) Core(TM) Ultra 9 285K": "Core Ultra 9 285K",
                 "AMD Ryzen Threadripper PRO 7995WX 96-Cores": "Ryzen Threadripper PRO 7995WX",
                 "Apple M2 Max": "Apple M2 Max"}
        for raw, want in cases.items():
            self.assertEqual(server.cpu_short(raw), want, raw)

    def test_ram_is_the_installed_size_not_the_visible_one(self):
        # the OS keeps a few GiB: 124.7 GiB visible on a 128 GB machine, 94.7 GiB on 96 GB
        self.assertEqual(server.ram_label(133914247168), "128 GB")
        self.assertEqual(server.ram_label(101701447680), "96 GB")
        self.assertEqual(server.ram_label(70 * 2 ** 30), "70 GB")      # no usual size within 15 %: rounded GiB
        self.assertIsNone(server.ram_label(None))
        self.assertIsNone(server.ram_label(0))

    def test_gpus_are_counted_and_mixed_cards_kept_in_order(self):
        self.assertEqual(server.gpu_label([{"name": "NVIDIA GeForce RTX 3090"}] * 2), "2× RTX 3090")
        self.assertEqual(server.gpu_label([{"name": "NVIDIA GeForce RTX 3090"}, {"name": "NVIDIA GeForce RTX 3060"}]),
                         "RTX 3090 + RTX 3060")
        self.assertIsNone(server.gpu_label([]))
        self.assertIsNone(server.gpu_label([{"name": None}]))      # nothing reported, nothing guessed


class MachineLabelTests(unittest.TestCase):
    def test_derived_labels_per_machine(self):
        nodes = [node("192.0.2.76", ["NVIDIA GeForce RTX 3090"] * 2, "Intel(R) Core(TM) i9-9900K CPU @ 3.60GHz",
                      133914247168)]
        server.hw_labels(nodes, [{"host": "192.0.2.76", "name": "rig"}])
        self.assertEqual(nodes[0]["labels"], {"gpu": "2× RTX 3090", "cpu": "i9-9900K", "ram": "128 GB"})

    def test_override_wins_and_an_empty_field_means_automatic(self):
        nodes = [node("192.0.2.76", ["NVIDIA GeForce RTX 3090"] * 2, "Intel(R) Core(TM) i9-9900K CPU", 133914247168)]
        server.hw_labels(nodes, [{"host": "192.0.2.76", "labels": {"gpu": "2× 3090 FE", "cpu": "", "ram": "128 GB DDR4"}}])
        self.assertEqual(nodes[0]["labels"], {"gpu": "2× 3090 FE", "cpu": "i9-9900K", "ram": "128 GB DDR4"})

    def test_same_label_on_two_machines_gets_the_machine_name(self):
        """Two Ryzen 9 7945HX machines with 96 GB must not be two identical rows in one graph."""
        cpu = "AMD Ryzen 9 7945HX with Radeon Graphics"
        nodes = [node("192.0.2.6", ["NVIDIA GeForce RTX 5090"], cpu, 101701447680),
                 node("192.0.2.60", ["NVIDIA GeForce RTX 5080"], cpu, 102775193600)]
        server.hw_labels(nodes, [{"host": "192.0.2.6", "name": "pc-6"}, {"host": "192.0.2.60", "name": "pc-60"}])
        a, b = nodes[0]["labels"], nodes[1]["labels"]
        self.assertEqual((a["gpu"], b["gpu"]), ("RTX 5090", "RTX 5080"))       # different: left as they are
        # told apart by the resource that differs (the GPU), not by the machine name
        self.assertEqual((a["cpu"], b["cpu"]), ("Ryzen 9 7945HX · RTX 5090", "Ryzen 9 7945HX · RTX 5080"))
        self.assertEqual((a["ram"], b["ram"]), ("96 GB · RTX 5090", "96 GB · RTX 5080"))

    def test_identical_machines_fall_back_to_a_short_machine_name(self):
        """Seen live: the machine name was the long text the labels replace. Only when no resource differs is the
        name used, and then shortened."""
        cpu, gpu, ram = "AMD Ryzen 9 7945HX", ["NVIDIA GeForce RTX 5090"], 101701447680
        nodes = [node("192.0.2.6", gpu, cpu, ram), node("192.0.2.7", gpu, cpu, ram)]
        server.hw_labels(nodes, [{"host": "192.0.2.6", "name": "R9 7945HX, RTX 5090 FE, 96GB RAM DDR5"},
                                 {"host": "192.0.2.7", "name": "spare"}])
        self.assertEqual(nodes[0]["labels"]["gpu"], "RTX 5090 · R9 7945HX, RTX 5090…")
        self.assertEqual(nodes[1]["labels"]["gpu"], "RTX 5090 · spare")

    def test_rows_that_stay_identical_get_a_number(self):
        """Same free-text name and no differing resource: the last guard numbers the rows."""
        gpu = ["NVIDIA GeForce RTX 5090"]
        nodes = [node("192.0.2.6", gpu, "Ryzen 9 7945HX", 101701447680), node("192.0.2.7", gpu, "Ryzen 9 7945HX", 101701447680)]
        server.hw_labels(nodes, [{"host": "192.0.2.6", "name": "rig"}, {"host": "192.0.2.7", "name": "rig"}])
        self.assertEqual({n["labels"]["gpu"] for n in nodes}, {"RTX 5090 · rig #1", "RTX 5090 · rig #2"})

    def test_placeholder_gpu_name_is_no_label_and_w_slash_is_cut(self):
        self.assertIsNone(server.gpu_label([{"name": "GPU"}]))          # the collector's placeholder, not a model
        self.assertEqual(server.cpu_short("AMD Ryzen 7 8845U w/ Radeon 780M Graphics"), "Ryzen 7 8845U")
        self.assertEqual(server.ram_label(13.5 * 2 ** 30), "16 GB")      # reserved memory on a 16 GB machine
        self.assertIsNone(server.ram_label(0.2 * 2 ** 30))

    def test_removed_machine_leaves_the_placeholders(self):
        server.hw_labels([node("192.0.2.80", ["NVIDIA GeForce RTX 3090"], "i9-9900K", 64 * 2 ** 30)], [])
        server.hw_labels([node("192.0.2.81", ["NVIDIA GeForce RTX 3090"], "i9-9900K", 64 * 2 ** 30)], [])
        self.assertEqual(sorted(server.LABELS_AUTO), ["192.0.2.81"])

    def test_two_engines_on_one_machine_share_its_labels(self):
        # the offline engine comes first: the online one must still be the source of the machine's labels
        nodes = [node("192.0.2.76", [], None, None, online=False),
                 node("192.0.2.76", ["NVIDIA GeForce RTX 3090"] * 2, "i9-9900K", 133914247168)]
        server.hw_labels(nodes, [])
        for n in nodes:
            self.assertEqual(n["labels"], {"gpu": "2× RTX 3090", "cpu": "i9-9900K", "ram": "128 GB"})

    def test_no_data_stays_none_for_the_fallback(self):
        nodes = [node("192.0.2.9")]
        server.hw_labels(nodes, [])
        self.assertEqual(nodes[0]["labels"], {"gpu": None, "cpu": None, "ram": None})


class ConfigSeamTests(unittest.TestCase):
    """Overrides go through apply_config: trimmed, capped, empty fields not stored. Test config only."""

    @classmethod
    def setUpClass(cls):
        # a real check, not an assert: `python -O` strips asserts, and this guard keeps the repo config untouched
        if Path(server.CFG_PATH).resolve() == (Path(__file__).resolve().parents[1] / "config.json").resolve():
            raise RuntimeError("test would write the production config.json")

    def setUp(self):
        self.saved_cfg = dict(server.CFG)
        self.saved_file = Path(server.CFG_PATH).read_text()

    def tearDown(self):
        server.CFG.clear()
        server.CFG.update(self.saved_cfg)
        Path(server.CFG_PATH).write_text(self.saved_file)
        bak = Path(str(server.CFG_PATH) + ".bak")
        if bak.exists():
            bak.unlink()

    def test_labels_are_stored_trimmed_capped_and_without_empty_fields(self):
        new = {k: v for k, v in server.CFG.items() if k != "auth"}
        new["machines"] = [{"host": "127.0.0.1", "name": "local",
                            "labels": {"gpu": "  2× RTX 3090  ", "cpu": "", "ram": "x" * 80}},
                           {"host": "127.0.0.2", "name": "other", "labels": {"gpu": "", "cpu": "", "ram": ""}}]
        res = server.apply_config(new)
        self.assertTrue(res[0], res)
        saved = json.loads(Path(server.CFG_PATH).read_text())["machines"]
        self.assertEqual(saved[0]["labels"], {"gpu": "2× RTX 3090", "ram": "x" * server.LABEL_MAX})
        self.assertNotIn("labels", saved[1])                  # nothing set: nothing stored

    def test_public_config_carries_the_derived_labels(self):
        server.LABELS_AUTO.clear()
        server.hw_labels([node("192.0.2.76", ["NVIDIA GeForce RTX 3090"], "i9-9900K", 64 * 2 ** 30)], [])
        # the test environment maps `engines` to the HTTP mocks, which have no catalog; the catalog is not what is
        # tested here, so a minimal one stands in and is restored
        saved = server.engines
        server.engines = type("E", (), {"ORDER": [], "DEFAULTS": {}, "PORTS": {}})()
        try:
            self.assertEqual(server.public_config()["labels_auto"]["192.0.2.76"]["gpu"], "RTX 3090")
        finally:
            server.engines = saved


if __name__ == "__main__":
    unittest.main()

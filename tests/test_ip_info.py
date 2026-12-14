from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import vpn_utils
from test_proxy_health import ManagerTestCase, manager


class IPInfoCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data_dir = Path(temp.name)
        self.cache_file = self.data_dir / "ip_cache.json"
        for name, value in (("DATA_DIR", self.data_dir), ("IP_CACHE_FILE", self.cache_file)):
            patcher = mock.patch.object(vpn_utils, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.node = {"ip": "192.0.2.10"}

    def cached_info(self, **updates):
        info = {
            "owner": "Example ISP", "asn": "AS64500", "as_name": "EXAMPLE",
            "location": "Japan Tokyo", "ip_type": "residential", "quality": "normal",
            "version": vpn_utils.IP_INFO_CACHE_VERSION, "cached_at": time.time(),
        }
        info.update(updates)
        return info

    def response(self, **updates):
        item = {
            "status": "success", "query": self.node["ip"], "isp": "Example ISP",
            "org": "Example Network", "as": "AS64500 Example", "asname": "EXAMPLE",
            "country": "Japan", "regionName": "Tokyo", "city": "Chiyoda",
            "hosting": False, "proxy": True, "mobile": False,
        }
        item.update(updates)
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps([item]).encode()
        return response

    def test_cache_only_restores_expired_info_without_network_request(self) -> None:
        cached = self.cached_info(cached_at=time.time() - 8 * 86400)
        vpn_utils.save_ip_cache({self.node["ip"]: cached})
        with mock.patch.object(vpn_utils.urllib.request, "urlopen") as query:
            vpn_utils.enrich_ip_info([self.node], cache_only=True)
        query.assert_not_called()
        self.assertEqual(self.node["owner"], "Example ISP")
        self.assertEqual(self.node["ip_type"], "residential")
        self.assertEqual(vpn_utils.load_ip_cache()[self.node["ip"]]["cached_at"], cached["cached_at"])

    def test_fresh_complete_cache_avoids_query(self) -> None:
        vpn_utils.save_ip_cache({self.node["ip"]: self.cached_info()})
        with mock.patch.object(vpn_utils.urllib.request, "urlopen") as query:
            vpn_utils.enrich_ip_info([self.node])
        query.assert_not_called()
        self.assertEqual(self.node["owner"], "Example ISP")

    def test_failed_refresh_preserves_expired_cache(self) -> None:
        vpn_utils.save_ip_cache({self.node["ip"]: self.cached_info(cached_at=time.time() - 8 * 86400)})
        with mock.patch.object(vpn_utils.urllib.request, "urlopen", side_effect=OSError("DNS failure")):
            vpn_utils.enrich_ip_info([self.node])
        self.assertEqual(self.node["owner"], "Example ISP")
        self.assertEqual(self.node["ip_type"], "residential")

    def test_empty_cache_fields_do_not_erase_existing_node_info(self) -> None:
        self.node.update(owner="Known ISP", ip_type="mobile")
        vpn_utils.save_ip_cache({self.node["ip"]: self.cached_info(owner="", ip_type="")})
        with mock.patch.object(vpn_utils.urllib.request, "urlopen", side_effect=OSError("unavailable")) as query:
            vpn_utils.enrich_ip_info([self.node])
        query.assert_called_once()
        self.assertEqual(self.node["owner"], "Known ISP")
        self.assertEqual(self.node["ip_type"], "mobile")

    def test_proxy_flag_does_not_turn_residential_network_into_hosting(self) -> None:
        with mock.patch.object(vpn_utils.urllib.request, "urlopen", return_value=self.response()):
            vpn_utils.enrich_ip_info([self.node])
        self.assertEqual(self.node["ip_type"], "residential")
        self.assertEqual(self.node["quality"], "proxy")
        cached = vpn_utils.load_ip_cache()[self.node["ip"]]
        self.assertFalse(cached["hosting"])
        self.assertTrue(cached["proxy"])
        self.assertEqual(cached["version"], vpn_utils.IP_INFO_CACHE_VERSION)

    def test_hosting_and_mobile_flags_still_classify_the_network(self) -> None:
        for flags, expected in (({"hosting": True}, "hosting"), ({"mobile": True}, "mobile")):
            with self.subTest(flags=flags):
                vpn_utils.save_ip_cache({})
                node = {"ip": self.node["ip"]}
                with mock.patch.object(vpn_utils.urllib.request, "urlopen", return_value=self.response(**flags)):
                    vpn_utils.enrich_ip_info([node])
                self.assertEqual(node["ip_type"], expected)

    def test_legacy_classification_is_refreshed_even_with_a_recent_timestamp(self) -> None:
        legacy = self.cached_info(ip_type="hosting", quality="proxy")
        legacy.pop("version")
        vpn_utils.save_ip_cache({self.node["ip"]: legacy})
        with mock.patch.object(vpn_utils.urllib.request, "urlopen", return_value=self.response()) as query:
            vpn_utils.enrich_ip_info([self.node])
        query.assert_called_once()
        self.assertEqual(self.node["ip_type"], "residential")

    def test_incomplete_provider_flags_do_not_invent_a_residential_type(self) -> None:
        self.node.update(owner="Known ISP", ip_type="hosting")
        with mock.patch.object(vpn_utils.urllib.request, "urlopen", return_value=self.response(hosting=None)):
            vpn_utils.enrich_ip_info([self.node])
        self.assertEqual(self.node["ip_type"], "hosting")
        self.assertEqual(vpn_utils.load_ip_cache(), {})

    def test_duplicate_ips_are_queried_once_and_both_nodes_are_enriched(self) -> None:
        second = {"ip": self.node["ip"]}
        with mock.patch.object(vpn_utils.urllib.request, "urlopen", return_value=self.response()) as query:
            vpn_utils.enrich_ip_info([self.node, second])
        self.assertEqual(json.loads(query.call_args.args[0].data), [self.node["ip"]])
        self.assertEqual(second["owner"], self.node["owner"])
        self.assertEqual(second["ip_type"], "residential")

    def test_malformed_cache_entries_are_ignored(self) -> None:
        self.cache_file.write_text(json.dumps({"192.0.2.1": [], self.node["ip"]: self.cached_info()}))
        with mock.patch.object(vpn_utils.urllib.request, "urlopen") as query:
            vpn_utils.enrich_ip_info([self.node])
        query.assert_not_called()
        self.assertEqual(self.node["owner"], "Example ISP")
        self.cache_file.write_text("[]")
        self.assertEqual(vpn_utils.load_ip_cache(), {})


class NodeMetadataPersistenceTests(ManagerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.patch(vpn_utils, "DATA_DIR", self.data_dir)
        self.patch(vpn_utils, "IP_CACHE_FILE", self.data_dir / "ip_cache.json")
        self.patch(manager, "run_openvpn_until_ready", mock.Mock(return_value=(True, "ready", None)))
        self.ip_info = {
            "owner": "Known ISP", "asn": "AS64500", "as_name": "EXAMPLE",
            "location": "Japan Tokyo", "ip_type": "residential", "quality": "proxy",
            "version": vpn_utils.IP_INFO_CACHE_VERSION, "cached_at": time.time(),
        }

    def test_cached_metadata_is_visible_before_the_remaining_probes_finish(self) -> None:
        vpn_utils.save_ip_cache({"192.0.2.1": self.ip_info})
        slow_started = threading.Event()
        release_slow = threading.Event()
        published = threading.Event()
        snapshot = {}
        original_write = manager.write_json
        failures = []

        def initialize(config_file, **kwargs):
            if ".test_good_" in config_file:
                slow_started.set()
                if not release_slow.wait(5):
                    raise RuntimeError("test probe release timed out")
            return True, "ready", None

        def record_write(path, data):
            original_write(path, data)
            if path == manager.NODES_FILE:
                node = next((n for n in data if n["id"] == "bad" and n.get("probe_status") == "available"), None)
                if node is not None:
                    snapshot.update(node)
                    published.set()

        def run_batch():
            try:
                manager.test_multiple_nodes(["bad", "good"])
            except Exception as exc:
                failures.append(exc)

        self.patch(manager, "run_openvpn_until_ready", mock.Mock(side_effect=initialize))
        self.patch(manager, "write_json", record_write)
        # Avoid confusing the initial available record with the completed probe.
        nodes = manager.read_nodes()
        for node in nodes:
            if node["id"] in ("bad", "good"):
                node["probe_status"] = "not_checked"
        original_write(manager.NODES_FILE, nodes)
        worker = threading.Thread(target=run_batch)
        worker.start()
        try:
            self.assertTrue(slow_started.wait(2))
            self.assertTrue(published.wait(2))
            self.assertTrue(worker.is_alive())
            self.assertEqual(snapshot["owner"], "Known ISP")
            self.assertEqual(snapshot["ip_type"], "residential")
        finally:
            release_slow.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])

    def test_batch_query_failure_preserves_known_metadata(self) -> None:
        nodes = manager.read_nodes()
        for node in nodes:
            vpn_utils.copy_ip_info(node, self.ip_info)
        manager.write_json(manager.NODES_FILE, nodes)
        with mock.patch.object(vpn_utils.urllib.request, "urlopen", side_effect=OSError("lookup unavailable")):
            manager.test_multiple_nodes(["bad", "good"])
        for node in manager.read_nodes():
            self.assertEqual(node["owner"], "Known ISP")
            self.assertEqual(node["ip_type"], "residential")

    def test_single_probe_query_failure_preserves_known_metadata(self) -> None:
        nodes = manager.read_nodes()
        for node in nodes:
            vpn_utils.copy_ip_info(node, self.ip_info)
        manager.write_json(manager.NODES_FILE, nodes)
        with mock.patch.object(vpn_utils.urllib.request, "urlopen", side_effect=OSError("lookup unavailable")):
            result = manager.test_node_by_id("bad")
        self.assertEqual(result["owner"], "Known ISP")
        self.assertEqual(result["ip_type"], "residential")
        self.assertEqual(result["location"], "Japan Tokyo")

    def test_failed_probe_does_not_erase_metadata(self) -> None:
        nodes = manager.read_nodes()
        for node in nodes:
            vpn_utils.copy_ip_info(node, self.ip_info)
        manager.write_json(manager.NODES_FILE, nodes)
        manager.run_openvpn_until_ready.return_value = (False, "timeout", None)
        manager.test_multiple_nodes(["bad"])
        result = next(n for n in manager.read_nodes() if n["id"] == "bad")
        self.assertEqual(result["probe_status"], "unavailable")
        self.assertEqual(result["owner"], "Known ISP")
        self.assertEqual(result["ip_type"], "residential")


if __name__ == "__main__":
    unittest.main()

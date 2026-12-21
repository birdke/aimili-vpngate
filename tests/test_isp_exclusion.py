from __future__ import annotations

import http.client
import json
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

import vpn_utils
from test_proxy_health import ManagerTestCase, manager


class NormalizeAndMatchExcludedIspTests(unittest.TestCase):
    def test_normalize_preserves_commas_inside_isp_names_and_deduplicates(self) -> None:
        raw = [
            "  GMO Internet, Inc.  ",
            "SoftEther Telecommunication Research Institute, LLC",
            "gmo internet, inc.",
            "Softbank; KDDI CORPORATION；AS36599\nSoftBank",
        ]
        self.assertEqual(
            manager.normalize_excluded_isps(raw),
            [
                "GMO Internet, Inc.",
                "SoftEther Telecommunication Research Institute, LLC",
                "Softbank",
                "KDDI CORPORATION",
                "AS36599",
            ],
        )

    def test_normalize_strict_validation(self) -> None:
        with self.assertRaises(ValueError):
            manager.normalize_excluded_isps(123, strict=True)
        with self.assertRaises(ValueError):
            manager.normalize_excluded_isps([123], strict=True)
        with self.assertRaises(ValueError):
            manager.normalize_excluded_isps(["x" * (manager.MAX_EXCLUDED_ISP_LENGTH + 1)], strict=True)
        too_many = [f"ISP-{idx}" for idx in range(manager.MAX_EXCLUDED_ISPS + 1)]
        with self.assertRaises(ValueError):
            manager.normalize_excluded_isps(too_many, strict=True)

    def test_matched_excluded_isp_checks_owner_as_name_and_asn(self) -> None:
        node = {
            "owner": "GMO Internet, Inc.",
            "as_name": "GMO-INTERNET",
            "asn": "AS7506",
        }
        self.assertEqual(manager.matched_excluded_isp(node, ["gmo internet"]), "gmo internet")
        self.assertEqual(manager.matched_excluded_isp(node, ["GMO-INTERNET"]), "GMO-INTERNET")
        self.assertEqual(manager.matched_excluded_isp(node, ["as7506"]), "as7506")
        self.assertIsNone(manager.matched_excluded_isp(node, ["SoftEther", "AS36599"]))
        self.assertIsNone(manager.matched_excluded_isp({"ip": "192.0.2.99"}, ["SoftEther"]))


class _IspExclusionBase(ManagerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.patch(vpn_utils, "DATA_DIR", self.data_dir)
        self.patch(vpn_utils, "IP_CACHE_FILE", self.data_dir / "ip_cache.json")
        self.patch(manager, "active_sessions", {})
        self.write_test_nodes()

    def write_test_nodes(self) -> None:
        manager.write_json(
            manager.NODES_FILE,
            [
                {
                    "id": "old",
                    "active": True,
                    "probe_status": "available",
                    "latency_ms": 5,
                    "score": 1000,
                    "country": "Japan",
                    "ip": "192.0.2.1",
                    "remote_port": 443,
                    "config_file": str(self.config_dir / "old.ovpn"),
                    "config_text": "client\n",
                    "owner": "SoftEther Corporation",
                    "as_name": "SOFTETHER",
                    "asn": "AS36599",
                    "ip_type": "residential",
                },
                {
                    "id": "bad",
                    "active": False,
                    "probe_status": "available",
                    "latency_ms": 10,
                    "score": 900,
                    "country": "Japan",
                    "ip": "192.0.2.2",
                    "remote_port": 443,
                    "config_file": str(self.config_dir / "bad.ovpn"),
                    "config_text": "client\n",
                    "owner": "GMO Internet, Inc.",
                    "as_name": "GMO-INTERNET",
                    "asn": "AS7506",
                    "ip_type": "residential",
                },
                {
                    "id": "good",
                    "active": False,
                    "probe_status": "available",
                    "latency_ms": 20,
                    "score": 800,
                    "country": "Japan",
                    "ip": "192.0.2.3",
                    "remote_port": 443,
                    "config_file": str(self.config_dir / "good.ovpn"),
                    "config_text": "client\n",
                    "owner": "KDDI CORPORATION",
                    "as_name": "KDDI",
                    "asn": "AS2516",
                    "ip_type": "residential",
                },
            ],
        )


class IspExclusionRoutingTests(_IspExclusionBase):
    def test_load_ui_config_and_get_state_expose_excluded_isps(self) -> None:
        self.save_config(excluded_isps=["SoftEther", "  AS7506  ", "softether"])
        cfg = manager.load_ui_config()
        self.assertEqual(cfg["excluded_isps"], ["SoftEther", "AS7506"])
        state = manager.get_state()
        self.assertEqual(state["excluded_isps"], ["SoftEther", "AS7506"])

    def test_apply_routing_filters_excludes_matching_isps(self) -> None:
        nodes = manager.read_nodes()
        ui_cfg = manager.load_ui_config()
        ui_cfg["excluded_isps"] = ["SoftEther", "GMO Internet, Inc."]
        filtered = manager.apply_routing_filters(nodes, ui_cfg)
        self.assertEqual([n["id"] for n in filtered], ["good"])

    def test_connect_node_blocks_excluded_isp_including_from_cache(self) -> None:
        self.save_config(excluded_isps=["GMO Internet, Inc."])
        nodes = manager.read_nodes()
        for item in nodes:
            if item["id"] == "bad":
                item.pop("owner", None)
                item.pop("as_name", None)
                item.pop("asn", None)
        manager.write_json(manager.NODES_FILE, nodes)
        vpn_utils.save_ip_cache(
            {
                "192.0.2.2": {
                    "owner": "GMO Internet, Inc.",
                    "asn": "AS7506",
                    "as_name": "GMO-INTERNET",
                    "location": "Japan Tokyo",
                    "ip_type": "residential",
                    "quality": "normal",
                    "version": vpn_utils.IP_INFO_CACHE_VERSION,
                    "cached_at": time.time(),
                }
            }
        )
        run_mock = self.patch(manager, "run_openvpn_until_ready", mock.Mock())
        with self.assertRaisesRegex(RuntimeError, "GMO Internet, Inc."):
            manager.connect_node("bad")
        run_mock.assert_not_called()

    def test_auto_switch_skips_excluded_isp_and_picks_allowed_node(self) -> None:
        self.save_config(excluded_isps=["GMO"])
        connected: list[str] = []

        def fake_connect(node_id: str) -> str:
            connected.append(node_id)
            return "ok"

        self.patch(manager, "connect_node", mock.Mock(side_effect=fake_connect))
        manager.auto_switch_node()
        self.assertEqual(connected, ["good"])

    def test_enforce_active_node_disconnects_and_switches_when_isp_excluded(self) -> None:
        self.save_config(excluded_isps=["SoftEther"])
        ui_cfg = manager.load_ui_config()
        auto_switch = self.patch(manager, "auto_switch_node", mock.Mock())
        message = manager.enforce_active_node_allowed_by_routing(ui_cfg, "ISP 排除规则已更新")
        self.assertIsNotNone(message)
        self.assertIn("SoftEther", message)
        self.assertEqual(manager.active_openvpn_node_id, "")
        auto_switch.assert_called_once()


class IspExclusionApiTests(_IspExclusionBase):
    def setUp(self) -> None:
        super().setUp()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), manager.Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.shutdown_server)
        self.session_token = "test-session-token"
        manager.active_sessions[self.session_token] = time.time() + 3600
        self.secret_path = manager.load_ui_config().get("secret_path", "admin")

    def shutdown_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def post_json(self, endpoint: str, payload: dict) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers = {
                "Content-Type": "application/json",
                "Cookie": f"session={self.session_token}",
            }
            conn.request("POST", f"/{self.secret_path}{endpoint}", body=json.dumps(payload), headers=headers)
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            return resp.status, body
        finally:
            conn.close()

    def test_update_routing_updates_excluded_isps_only_without_clobbering_mode(self) -> None:
        self.save_config(routing_mode="fixed_region", force_country="Japan", routing_ip_type="residential")
        auto_switch = self.patch(manager, "auto_switch_node", mock.Mock())
        status, body = self.post_json("/api/update_routing", {"excluded_isps": ["SoftEther", "GMO Internet, Inc."]})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["excluded_isps"], ["SoftEther", "GMO Internet, Inc."])
        cfg = manager.load_ui_config()
        self.assertEqual(cfg["routing_mode"], "fixed_region")
        self.assertEqual(cfg["force_country"], "Japan")
        self.assertEqual(cfg["routing_ip_type"], "residential")
        self.assertEqual(cfg["excluded_isps"], ["SoftEther", "GMO Internet, Inc."])
        auto_switch.assert_called_once()

    def test_update_routing_omitting_excluded_isps_preserves_existing_rules(self) -> None:
        self.save_config(excluded_isps=["Softbank"])
        status, body = self.post_json(
            "/api/update_routing",
            {"routing_mode": "auto", "force_country": "", "routing_ip_type": "all"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["excluded_isps"], ["Softbank"])
        self.assertEqual(manager.load_ui_config()["excluded_isps"], ["Softbank"])

    def test_update_settings_validates_and_saves_excluded_isps(self) -> None:
        cfg = manager.load_ui_config()
        status, body = self.post_json(
            "/api/update_settings",
            {
                "proxy_port": cfg["proxy_port"],
                "tun_interface": cfg["tun_interface"],
                "routing_mode": "auto",
                "force_country": "",
                "routing_ip_type": "all",
                "excluded_isps": "Softbank\nAS7506",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["excluded_isps"], ["Softbank", "AS7506"])
        self.assertEqual(manager.load_ui_config()["excluded_isps"], ["Softbank", "AS7506"])

        bad_status, bad_body = self.post_json(
            "/api/update_settings",
            {
                "proxy_port": cfg["proxy_port"],
                "tun_interface": cfg["tun_interface"],
                "routing_mode": "auto",
                "force_country": "",
                "routing_ip_type": "all",
                "excluded_isps": ["x" * (manager.MAX_EXCLUDED_ISP_LENGTH + 5)],
            },
        )
        self.assertEqual(bad_status, 400)
        self.assertFalse(bad_body["ok"])

    def test_index_html_contains_isp_exclusion_controls(self) -> None:
        for marker in (
            'id="btn_isp_exclude"',
            'id="isp_exclude_panel"',
            'id="isp_exclude_input"',
            'id="isp_excluded_tags"',
            'id="isp_quick_picks"',
            'id="net_excluded_isps"',
            "function getMatchedExcludedIsp(",
            "async function saveExcludedIsps(",
        ):
            self.assertIn(marker, manager.INDEX_HTML)


if __name__ == "__main__":
    unittest.main()

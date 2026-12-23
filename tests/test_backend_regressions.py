"""离线检查安装清单和节点地区，使用临时数据库，模拟所有地区查询。"""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, mock_open, patch

import test_panel
from test_panel import T

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server as vt


class AgentPinTests(unittest.TestCase):
    def test_invalid_pin_types_do_not_abort_panel_startup(self):
        pin = json.loads(Path("agent_pin.json").read_text(encoding="utf8"))
        invalid = [None, [], "invalid"]
        invalid.extend(dict(pin, **{field: 1})
                       for field in ("repo", "commit", "install_sha256", "agent_sha256", "local_only"))
        with patch.dict(os.environ, VT_AGENT_REPO="", VT_AGENT_COMMIT="", VT_AGENT_INSTALL_SHA256=""):
            for bad in invalid:
                with self.subTest(bad=bad), patch("builtins.open", mock_open(read_data=json.dumps(bad))):
                    self.assertIsNone(vt._load_agent_pin())


class GeoTests(unittest.TestCase):
    clean_test_files = staticmethod(test_panel.PanelTests.clean_test_files)
    summary = test_panel.PanelTests.summary

    def setUp(self):
        # test_panel 的 vt 已禁用异步查询；这里改为收集待执行任务，模拟响应乱序。
        module = patch.object(test_panel, "vt", vt)
        module.start()
        self.addCleanup(module.stop)
        test_panel.PanelTests.setUp(self)
        self.jobs = []
        for stub in (patch.object(vt.time, "time", return_value=T),
                     patch.object(vt, "_geo_query", side_effect={"1.1.1.1": "AU", "8.8.8.8": "US"}.get),
                     patch.object(vt.threading, "Thread")):
            stub.start()
            self.addCleanup(stub.stop)
        vt.threading.Thread.side_effect = lambda target, **kw: self.jobs.append(target) or Mock()
        self.addCleanup(vt._GEO_BUSY.clear)

    def set_country(self, country):
        status, _ = vt.Handler._server_result("PUT", "/api/servers/1", {}, T, {"country": country})
        self.assertEqual(status, 200)

    def report(self, ip, ip_only=False):
        self.assertEqual(vt.handle_report(self.token, {"ip_only": ip_only}, ip)[0], 200)

    def test_manual_country_stops_lookups_but_keeps_addresses(self):
        self.set_country("CN")
        self.report("1.1.1.1")
        self.report("2606:4700:4700::1111", True)
        summary = self.summary(T)
        self.assertEqual((summary["country"], summary["ip4"], summary["ip6"]),
                         ("CN", "1.1.1.1", "2606:4700:4700::1111"))
        self.assertEqual(len(self.jobs), 0)
        self.set_country("")
        self.report("1.1.1.1")
        self.jobs.pop()()
        self.assertEqual(self.summary(T)["country"], "AU")

    def test_change_address_and_ignore_stale_lookup(self):
        self.report("1.1.1.1")
        self.report("8.8.8.8", True)
        self.jobs.pop()()
        self.jobs.pop()()
        self.assertEqual(self.summary(T)["country"], "US")
        self.report("1.1.1.1")
        self.assertEqual(self.summary(T)["country"], "")
        self.set_country("CN")
        self.jobs.pop()()
        self.assertEqual(self.summary(T)["country_auto"], "")
        vt._geo_query.assert_called_once_with("8.8.8.8")

    def test_lookup_already_in_progress_cannot_overwrite_new_result(self):
        def query(ip):
            if ip == "1.1.1.1":
                # 旧地址的外部请求尚未返回时，新地址已上报并完成识别。
                self.report("8.8.8.8")
                self.jobs.pop()()
                return "AU"
            return "US"

        vt._geo_query.side_effect = query
        self.report("1.1.1.1")
        self.jobs.pop()()
        self.assertEqual(self.summary(T)["country_auto"], "US")


if __name__ == "__main__":
    unittest.main(verbosity=2)

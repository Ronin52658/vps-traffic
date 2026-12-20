"""Run from the repository root. Simulate failures without sending messages or querying real IPs."""
import sqlite3
import unittest
from unittest.mock import patch

import test_panel
from test_panel import T, vt


class LocalRequest:
    api_groups = vt.Handler.api_groups
    api_latency = vt.Handler.api_latency

    def __init__(self):
        self.io = []

    def read_json(self):
        self.io.append(("read", vt.DB_LOCK.locked()))
        return {"name":"new", "host":"new.example"}

    def send_json(self, code, payload):
        self.io.append(("send", vt.DB_LOCK.locked()))
        return code


class CommitTests(unittest.TestCase):
    clean_test_files = staticmethod(test_panel.PanelTests.clean_test_files)
    report = test_panel.PanelTests.report
    summary = test_panel.PanelTests.summary

    def setUp(self):
        test_panel.PanelTests.setUp(self)
        vt._RECOVERED.clear()
        self.addCleanup(vt._RECOVERED.clear)
        with vt.txn() as db:
            db.execute("UPDATE servers SET quota_gb=1")
        self.report(T, sys={"cpu":20})
        vt.check_alive(T+200)
        self.assertFalse(self.summary(T+200)["online"])

    def submit(self, t):
        body = {"rx":2**30, "stream":"a"*32, "samples":[[1,T,t,2**30,0]], "sys":{"cpu":40}}
        with patch.object(vt.time, "time", return_value=t):
            return vt.handle_report(self.token, body, "192.0.2.1")

    @staticmethod
    def failed_connection(connect=vt.db):
        # 让 SQLite 拒绝 COMMIT，前面的 INSERT 和 UPDATE 仍正常执行。
        conn = connect()
        conn.set_authorizer(lambda action, op, *args: sqlite3.SQLITE_DENY
                            if action == sqlite3.SQLITE_TRANSACTION and op == "COMMIT"
                            else sqlite3.SQLITE_OK)
        return conn

    def test_management_commit_failure_never_acknowledged(self):
        for path in ("/api/servers", "/api/servers/1/reset", "/api/groups", "/api/latency"):
            with self.subTest(path=path), patch.object(vt.time, "time", return_value=T+201):
                request = LocalRequest()
                with patch.object(vt, "db", side_effect=self.failed_connection), self.assertRaises(sqlite3.DatabaseError):
                    vt.Handler.api(request, "POST", path, {})
                self.assertNotIn("send", [op for op, _ in request.io])

    def test_failed_commit_keeps_interval_settings(self):
        with patch.object(vt, "db", side_effect=self.failed_connection), self.assertRaises(sqlite3.DatabaseError):
            vt.save_settings({"interval": 300, "idle_interval": 300, "offline_notify": False})
        self.assertTrue(vt.OFFLINE_NOTIFY)
        self.assertEqual(self.report(T+201)["interval"], 3)
        self.assertFalse(self.summary(T+401)["online"])

    def test_no_client_io_inside_db_lock(self):
        for base in ("/api/servers", "/api/groups", "/api/latency"):
            for method, suffix in (("GET",""), ("POST",""), ("PUT","/1"), ("DELETE","/1")):
                with self.subTest(path=base+suffix, method=method):
                    request = LocalRequest()
                    self.assertEqual(vt.Handler.api(request, method, base+suffix, {}), 200)
                    reads = [("read", False)] if method in ("PUT", "POST") else []
                    self.assertEqual(request.io, reads + [("send", False)])

    def test_failed_commit_and_retry(self):
        with patch.object(vt,"tg_send") as notify, patch.object(vt,"geo_lookup_async") as lookup:
            with patch.object(vt,"db",side_effect=self.failed_connection), self.assertRaises(sqlite3.DatabaseError):
                self.submit(T+201)
            self.assertEqual(self.summary(T+201)["cycle"]["rx"], 0)
            with vt.txn() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM report_cursor").fetchone()[0],0)
            vt.flush_recovered()
            self.assertEqual((notify.call_count,lookup.call_count,len(vt.RECENT[1]),vt.LAST_REPORT[1]-T),
                             (0,0,1,0))
            self.assertEqual(self.submit(T+201)[0],200)
            self.assertEqual(self.submit(T+201)[0],200)
            vt.flush_recovered()
            self.assertEqual(self.summary(T+201)["cycle"]["rx"],2**30)
            self.assertEqual((notify.call_count,lookup.call_count,len(vt.RECENT[1])),(2,1,2))
            self.assertIn("100.0%", notify.call_args_list[0].args[0])
            self.assertIn("恢复上线", notify.call_args_list[1].args[0])

    def test_failed_legacy_report_preserves_speed_baseline(self):
        with patch.object(vt, "probes_for", side_effect=sqlite3.OperationalError("temporary error")):
            with self.assertRaises(sqlite3.OperationalError):
                self.report(T+201,2010,sys={"cpu":40})
        self.report(T+210,2100,sys={"cpu":50})
        self.assertEqual(self.summary(T+210)["rate_rx"],10)
        self.assertEqual([p["cpu"] for p in vt.RECENT[1]], [20,50])
        self.assertEqual(len(vt._RECOVERED),1)

    def test_notification_dispatch_error_does_not_fail_ingestion(self):
        with patch.object(vt,"tg_send",side_effect=RuntimeError("thread unavailable")), patch("builtins.print"):
            self.assertEqual(self.submit(T+201)[0],200)
        self.assertEqual(self.summary(T+201)["cycle"]["rx"],2**30)
        self.assertEqual(vt.LAST_REPORT[1],T+201)


if __name__ == "__main__":
    unittest.main(verbosity=2)

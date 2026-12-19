"""Run from the repository root. Simulate failures without sending messages or querying real IPs."""
import sqlite3
import unittest
from unittest.mock import patch

import test_panel
from test_panel import T, vt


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

    def test_failed_commit_and_retry(self):
        # 让 SQLite 拒绝 COMMIT，前面的 INSERT 和 UPDATE 仍正常执行。
        original = vt.db
        def failed_connection():
            conn = original()
            conn.set_authorizer(lambda action, op, *args: sqlite3.SQLITE_DENY
                                if action == sqlite3.SQLITE_TRANSACTION and op == "COMMIT"
                                else sqlite3.SQLITE_OK)
            return conn

        with patch.object(vt,"tg_send") as notify, patch.object(vt,"geo_lookup_async") as lookup:
            with patch.object(vt,"db",side_effect=failed_connection), self.assertRaises(sqlite3.DatabaseError):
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

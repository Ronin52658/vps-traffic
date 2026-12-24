"""Run from the repository root. All reports, notifications and DB files are local to the test."""
import unittest
from datetime import date, timedelta
from unittest.mock import patch

import test_panel
from test_panel import T, vt


class UsageTests(unittest.TestCase):
    setUp = test_panel.PanelTests.setUp
    clean_test_files = staticmethod(test_panel.PanelTests.clean_test_files)
    report = test_panel.PanelTests.report
    batch = test_panel.PanelTests.batch
    summary = test_panel.PanelTests.summary

    def test_first_backfill_spans_manual_reset(self):
        """Agent 起点比首个已知周期早一秒，仍按手动重置点切分，重发不能重复计量。"""
        with vt.txn() as db:
            db.execute("UPDATE servers SET reset_type='manual',created_at=?", (T+11,))
        self.summary(T+11)
        self.assertEqual(vt.Handler._server_result("POST", "/api/servers/1/reset", {}, T+20, None)[0], 200)
        sample = [1, T+10, T+30, 200, 100]
        self.batch(T+30, sample)
        self.batch(T+31, sample)
        with vt.txn() as db:
            rows = db.execute("SELECT rx,tx FROM cycles ORDER BY id").fetchall()
            self.assertEqual([tuple(r) for r in rows], [(100,50), (100,50)])
        # 全段早于历史，或恰好止于首个起点，沿用原本的当前周期兜底。
        self.batch(T+32, [2,T+3,T+6,11,7], [3,T+6,T+11,19,13])
        view = self.summary(T+32)
        self.assertEqual((view["cycle"]["rx"],view["cycle"]["tx"]), (130,70))
        self.assertEqual(view["total"], {"rx":230, "tx":120})

    def test_backfill_skips_empty_cycles_and_preserves_hourly_bytes(self):
        """跨午夜、同秒结算和多次重置。首个小时没有已知周期也归入首个实际相交周期。"""
        with vt.txn() as db:
            db.execute("UPDATE servers SET reset_type='manual',created_at=?", (T+1,))
        self.report(T+1, 1)
        for when in (T+1, T+5, T+8):
            self.assertEqual(vt.Handler._server_result("POST", "/api/servers/1/reset", {}, when, None)[0], 200)
        sample = [1,T-10,T+10,201,101]
        self.batch(T+10, sample)
        self.batch(T+11, sample)
        with vt.txn() as db:
            rows = db.execute("SELECT rx,tx FROM cycles ORDER BY id").fetchall()
            self.assertEqual([tuple(r) for r in rows], [(1,0), (150,75), (30,15), (21,11)])
            hours = db.execute("SELECT ts,rx,tx FROM traffic_hourly ORDER BY ts").fetchall()
            self.assertEqual([tuple(r) for r in hours], [(T-3600,100,50), (T,102,51)])
        self.assertEqual(self.summary(T+11)["total"], {"rx":202, "tx":101})

    def test_alert_each_cycle_once_after_backfill(self):
        """跨月补报以每个周期自己的规则判定，重试不重复通知。"""
        gib = 1 << 30
        with vt.txn() as db:
            db.execute("UPDATE servers SET quota_gb=1, billing='in'")
        self.report(T - 3, 79 * gib // 100)
        vt.Handler._server_result("PUT", "/api/servers/1", {}, T, {"billing": "out"})
        a = [1, T - 3, T + 1, gib // 10, 0]
        b = [2, T + 1, T + 4, 0, gib]
        with patch.object(vt, "tg_send") as send:
            self.batch(T + 4, a, b)
            self.batch(T + 7, a, b)
        self.assertEqual(send.call_count, 2)
        old, new = [c.args[0] for c in send.call_args_list]
        self.assertIn("已结周期", old)
        self.assertIn("2026-11-01", old)
        self.assertIn("86.5%", old)
        self.assertIn("本周期", new)
        self.assertIn("100.0%", new)
        with vt.txn() as db:
            levels = db.execute("SELECT alert_level FROM cycles ORDER BY id").fetchall()
            self.assertEqual([r[0] for r in levels], [80, 100])

    def test_precise_speed_and_dedup(self):
        """恒定 100 Mbps，整秒差为 2/4 秒。重叠样本仍按原数组位置读取时长。"""
        first = [1, T, T + 2, 37_375_000, 299]
        second = [2, T + 2, T + 6, 37_625_000, 301]
        self.report(T + 2, first[3], tx=299, stream="a"*32, samples=[first],
                    elapsed_cs=[299], sys={"cpu": 10})
        self.assertEqual(self.summary(T + 2)["rate_rx"], 12_500_000)
        self.report(T + 6, 75_000_000, tx=600, stream="a"*32, samples=[first, second],
                    elapsed_cs=[299, 301], sys={"cpu": 20})
        view = self.summary(T + 6)
        self.assertEqual(view["total"], {"rx": 75_000_000, "tx": 600})
        self.assertEqual((view["rate_rx"], view["peak_rx"]), (12_500_000, 12_500_000))
        self.assertEqual(view["peak_tx"], 100)
        with vt.txn() as db:
            self.assertEqual(vt.network_trend(db, 0, 1, T+6)["points"], [[T, 12_500_000, 100]])
            self.assertEqual(vt.metrics_series(db, 1, "1h", T+6)[0]["rx_rate"], 12_500_000)

    def test_precision_does_not_move_billing_boundary(self):
        self.report(T-2)
        self.report(T+1, 200, stream="a"*32, samples=[[1,T-1,T+1,200,0]],
                    elapsed_cs=[250])
        s = self.summary(T+1)
        self.assertEqual((s["rate_rx"], s["cycle"]["rx"], s["total"]["rx"]), (80, 100, 200))
        # 同一个日历秒内仍可能存在有效的单调时钟间隔。
        self.report(T+1, 90, stream="a"*32, samples=[[2,T+1,T+1,90,0]], elapsed_cs=[90])
        self.assertEqual(self.summary(T+1)["rate_rx"], 100)

    def test_optional_precision_fallback(self):
        for i, durations in enumerate(([0], [-1], [True], [360001], ["200"], [100, 200], None), 1):
            at = T + i * 3
            self.report(at, 300, stream="a"*32, samples=[[i, at-3, at, 300, 0]],
                        elapsed_cs=durations)
            self.assertEqual(self.summary(at)["rate_rx"], 100)
        self.assertEqual(self.summary(at)["peak_rx"], 100)

    def test_late_samples_only_affect_bills_peaks_and_history(self):
        """断网一小时后开始清空队列，旧测速不能覆盖实时读数。"""
        vt.set_notify(after=180)
        vt.set_intervals(3, 3)
        now = T + 3600
        first = [[1,T,T+3,3000,600]]
        self.report(now,3000,tx=600,stream="b"*32,samples=first,sys={"cpu":25})
        s = self.summary(now)
        self.assertTrue(s["online"])
        self.assertEqual((s["rate_rx"],s["rate_tx"]), (None,None))
        self.assertEqual((s["peak_rx"],s["peak_tx"]), (1000,200))
        with vt.txn() as db:
            point = vt.metrics_series(db,1,"live",now)[-1]
            self.assertEqual((point["cpu"],point["rx_rate"],point["tx_rate"]), (25,None,None))
        # 重送第一条和另外两条新序号。仅最后一条是近期测速。
        mixed = first + [[2,T+3,T+6,3000,600],[3,now,now+3,300,60]]
        for t in (now+3,now+4):
            self.report(t,6300,tx=1260,stream="b"*32,samples=mixed,sys={"cpu":30})
        s = self.summary(now+4)
        self.assertEqual((s["rate_rx"],s["rate_tx"]), (100,20))
        self.assertEqual(s["total"], {"rx":6300,"tx":1260})
        with vt.txn() as db:
            live = vt.metrics_series(db,1,"live",now+4)
            self.assertEqual(len(live),2)
            self.assertEqual((live[-1]["rx_rate"],live[-1]["tx_rate"]), (100,20))
            history = vt.metrics_series(db,1,"1h",now+4)[-1]
            self.assertEqual((history["rx_rate"],history["tx_rate"]), (700,140))
            hours = vt.hourly_stats(db,1,"2026-12-01",now+4)
            self.assertEqual([(p["rx"],p["tx"]) for p in hours[:2]], [(6000,1200),(300,60)])

    def test_late_rate_expires_from_sample_end(self):
        vt.set_notify(after=180)
        vt.set_intervals(3, 3)
        self.batch(T+179, (1,T-3,T,30,0))
        self.assertEqual(self.summary(T+180)["rate_rx"],10)
        self.assertTrue(self.summary(T+181)["online"])
        self.assertIsNone(self.summary(T+181)["rate_rx"])

    def test_live_rate_uses_current_window_after_interval_change(self):
        vt.set_notify(after=180)
        vt.set_intervals(3,300)
        self.assertEqual(self.report(T)["interval"],300)
        vt.set_intervals(3,3)
        self.assertTrue(self.summary(T+599)["online"])
        self.report(T+600,3300,stream="b"*32,samples=[
            [1,T+297,T+300,3000,0],[2,T+597,T+600,300,0]],sys={"cpu":3})
        view = self.summary(T+600)
        self.assertEqual((view["rate_rx"],view["peak_rx"]),(100,1000))
        self.assertEqual(vt.RECENT[1][-1]["rx_rate"],100)

    def test_duplicate_heartbeat_does_not_extend_rate(self):
        full = [[i,T+3*i-3,T+3*i,37_500_000,0] for i in range(1,129)]
        at = T + 384
        body = dict(stream="a"*32, samples=full, rx=4_800_000_000)
        self.report(at, **body, sys={"cpu": 10})
        self.report(at+60, **body, sys={"cpu": 20})
        self.assertEqual(self.summary(at+60)["rate_rx"], 12_500_000)
        self.assertTrue(self.summary(at+181)["online"])
        self.assertIsNone(self.summary(at+181)["rate_rx"])
        # 重启发生在重复心跳有效、但原始测速已过期的窗口内。
        vt.LAST_REPORT.clear()
        self.assertTrue(self.summary(at+181)["online"])
        self.assertIsNone(self.summary(at+181)["rate_rx"])
        self.report(at+1800, **body, sys={"cpu": 25})
        view = self.summary(at+1800)
        self.assertTrue(view["online"])
        self.assertEqual(view["sys"]["cpu"], 25)
        self.assertEqual(view["total"]["rx"], 4_800_000_000)
        self.assertIsNone(view["rate_rx"])
        # 即便面板重启，旧速率也不能从数据库里复活。
        vt.LAST_REPORT.clear()
        self.assertIsNone(self.summary(at+1801)["rate_rx"])
        self.batch(at+1803, [129, at+1800, at+1803, 0, 0])
        self.assertEqual(self.summary(at+1803)["rate_rx"], 0)

    def test_clock_rollback_does_not_publish_future_rates(self):
        sample = [1, T+997, T+1000, 6000, 3000]
        self.batch(T+1000.75, sample)
        view = self.summary(T+1000)
        self.assertTrue(view["online"])
        self.assertEqual(view["rate_rx"], 2000)
        view = self.summary(T+500)
        self.assertFalse(view["online"])
        self.assertIsNone(view["rate_rx"])
        self.assertIsNone(view["rate_tx"])
        # 校时后重发同一批只能恢复心跳，下一次新采样才恢复实时网速。
        self.batch(T+501, sample)
        view = self.summary(T+501)
        self.assertTrue(view["online"])
        self.assertIsNone(view["rate_rx"])
        self.batch(T+504, [2, T+501, T+504, 300, 0])
        self.assertEqual(self.summary(T+504)["rate_rx"], 100)

    def test_expired_dates_and_in_range_zero(self):
        self.report(T, 123 * 2**30)
        now = T + 402 * 86400
        with vt.txn() as db:
            db.execute("DELETE FROM traffic_hourly WHERE ts<?", (now - vt.HOURLY_KEEP_DAYS*86400,))
        start, end = vt.parse_range({"days": ["400"]}, now)
        self.assertEqual(start, date(2026,12,4))
        for last in (start-timedelta(days=1), start+timedelta(days=5)):
            query = {"start": ["2026-12-01"], "end": [last.isoformat()]}
            with self.assertRaisesRegex(ValueError, "已过期"):
                vt.parse_range(query, now)
            with self.assertRaisesRegex(ValueError, "已过期"):
                vt.Handler._server_result("GET", "/api/servers/1/daily", query, now, None)
        with patch.object(vt.time, "time", return_value=now), self.assertRaisesRegex(ValueError, "已过期"):
            vt.Handler._server_result("GET", "/api/servers/1/hourly", {"date":["2026-12-01"]}, now, None)
        self.assertEqual(vt.parse_range({"start":[start.isoformat()], "end":[end.isoformat()]}, now),
                         (start, end))
        with vt.txn() as db:
            self.assertEqual(vt.daily_stats(db, 1, start, start)[0]["rx"], 0)
            self.assertEqual(vt.hourly_stats(db, 1, start.isoformat(), now)[0]["rx"], 0)
        self.assertEqual(self.summary(now)["total"]["rx"], 123 * 2**30)

    def test_address_expiry_includes_public_ip(self):
        with patch.object(vt.time, "time", return_value=T):
            vt.handle_report(self.token, {"rx":1}, "192.0.2.10")
        with patch.object(vt.time, "time", return_value=T+3):
            vt.handle_report(self.token, {"ip_only":1}, "2001:db8::7")
        self.assertEqual(self.summary(T+86400)["ip"], "192.0.2.10")
        s = self.summary(T+86401)
        self.assertEqual((s["ip"],s["ip4"],s["ip6"]), ("","","2001:db8::7"))
        s = self.summary(T+86404)
        self.assertEqual((s["ip"],s["ip4"],s["ip6"]), ("","",""))


if __name__ == "__main__":
    unittest.main(verbosity=2)

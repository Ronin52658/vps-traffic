"""区间边界、小时清理与跨夏令时补报，仅操作测试临时库。"""
from datetime import date, timedelta
import json
import sqlite3
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import test_panel
from test_panel import T, vt


class RetentionTests(unittest.TestCase):
    setUp = test_panel.PanelTests.setUp
    clean_test_files = staticmethod(test_panel.PanelTests.clean_test_files)
    report = test_panel.PanelTests.report
    batch = test_panel.PanelTests.batch
    summary = test_panel.PanelTests.summary

    def test_clock_rollback_keeps_hourly_daily_and_range_in_sync(self):
        from test_enroll import Request
        self.report(T-100, 40, tx=4)
        self.report(T+100, 100, tx=10, sys={"cpu":10})
        self.report(T+3700, 500, tx=50, sys={"cpu":20})

        def get(path):
            response = Request("/api/"+path, method="GET", admin=True)
            self.assertEqual(response.status, 200, response.data)
            return json.loads(response.data)

        for now, amount, cpu in [(T+200,100,[10]),(T+3700,600,[10,20])]:
            with self.subTest(now=now), patch.object(vt, "PUBLIC_HOST", "panel.example"), \
                    patch.object(vt.time, "time", return_value=now):
                node = get("servers")[0]
                days = get("servers/1/daily?days=2")
                hours = get("servers/1/hourly?date=2026-12-01")
                span = get("range?days=2")
                for key, divisor in (("rx",1),("tx",10)):
                    self.assertEqual(node["today"][key], amount//divisor)
                    self.assertEqual(node["month"][key], amount//divisor)
                    self.assertEqual([d[key] for d in days], [40//divisor,amount//divisor])
                    self.assertEqual(sum(h[key] for h in hours), amount//divisor)
                    self.assertEqual(span[key], (40+amount)//divisor)
                    self.assertEqual(node["total"][key], 640//divisor)
                self.assertEqual([p["cpu"] for p in get("servers/1/metrics?range=live")],cpu)

    def test_live_does_not_fall_back_to_future_minute_data(self):
        self.report(T+50, 10, sys={"cpu":27})
        with vt.txn() as db:
            self.assertEqual(vt.metrics_series(db,1,"live",T+10), [])
            self.assertEqual(vt.metrics_series(db,1,"live",T+49)[0]["cpu"],27)

    def test_list_returns_panel_time_without_changing_rows(self):
        from test_enroll import Request
        with patch.object(vt, "PUBLIC_HOST", "panel.example"), patch.object(vt.time, "time", return_value=T):
            response = Request("/api/servers", method="GET", admin=True)
            self.assertEqual(response.status,200)
            self.assertEqual(response.response.get("X-VT-Now"), str(T))
            self.assertIsInstance(json.loads(response.data),list)

    def test_empty_dates_do_not_select_a_default_period(self):
        from test_enroll import Request
        with patch.object(vt, "PUBLIC_HOST", "panel.example"), patch.object(vt.time, "time", return_value=T):
            for path in ("/api/range?start=&end=", "/api/servers/1/daily?end=", "/api/servers/1/hourly?date="):
                with self.subTest(path=path):
                    self.assertEqual(Request(path, method="GET", admin=True).status, 400)
            self.assertEqual(Request("/api/servers/1/daily", method="GET", admin=True).status, 200)

    def test_strict_calendar_days_and_both_bounds(self):
        today = date(2026, 12, 1)
        for qs in ({"start": ["2026-11-30"]}, {"end": ["2026-12-01"]},
                   {"start": [], "end": ["2026-12-01"], "days": ["30"]}):
            with self.subTest(query=qs), self.assertRaisesRegex(ValueError, "同时提供"):
                vt.parse_range(qs, T)
        for day in ("2026-W48-1", "20261130", "2026-11-31", "2026-12-02"):
            with self.subTest(day=day):
                with self.assertRaises(ValueError):
                    vt.parse_range({"start": [day], "end": [day]}, T)
                with self.assertRaises(ValueError):
                    vt.Handler._server_result("GET", "/api/servers/1/hourly", {"date": [day]}, T, None)
        with self.assertRaisesRegex(ValueError, "晚于"):
            vt.Handler._server_result("GET", "/api/servers/1/daily",
                                      {"start": ["2026-11-30"], "end": ["2026-12-02"]}, T, None)
        self.assertEqual(vt.parse_range({}, T), (today - timedelta(days=29), today))
        self.assertEqual(vt.parse_range({"days": ["400"]}, T), (today - timedelta(days=399), today))
        self.assertEqual(vt.parse_range({"start": ["2026-12-01"], "end": ["2026-12-01"]}, T), (today, today))

    def check_window(self, now, today):
        first = today - timedelta(days=399)
        cutoff = vt.local_midnight(first)
        self.assertEqual(vt.parse_range({"start": [first.isoformat()], "end": [today.isoformat()]}, now),
                         (first, today))
        with self.assertRaisesRegex(ValueError, "已过期"):
            vt.Handler._server_result("GET", "/api/servers/1/hourly",
                                      {"date": [(first - timedelta(days=1)).isoformat()]}, now, None)
        self.report(cutoff-5, 900)
        self.report(cutoff+20, 1234)
        # 执行真实清理循环一轮，到等待下一轮时中止。
        with patch.object(vt.time, "time", return_value=now), patch.object(vt.time, "sleep", side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                vt.maintenance_loop()
        with vt.txn() as db:
            self.assertEqual(db.execute("SELECT MIN(ts) FROM traffic_hourly").fetchone()[0], cutoff)
            self.assertEqual(vt.hourly_stats(db, 1, first.isoformat(), now)[0]["rx"], 1234)
        # 早一秒的补报归接收日，恰在零点和之后的样本归可查首日。
        rows = [(1, cutoff-4, cutoff-1, 17, 7), (2, cutoff, cutoff, 23, 2), (3, cutoff+5, cutoff+8, 8765, 3)]
        self.batch(now, *rows)
        self.batch(now, *rows)
        with vt.txn() as db:
            daily = vt.daily_stats(db, 1, first, today)
            self.assertEqual((daily[0]["rx"], daily[0]["tx"]), (1234+23+8765, 5))
            self.assertEqual((daily[-1]["rx"], daily[-1]["tx"]), (17, 7))
            self.assertEqual(vt.range_totals(db, first, today)[0]["rx"], 1234+23+8765+17)
        self.assertEqual(self.summary(now)["total"], {"rx": 900+1234+23+8765+17, "tx": 12})

    def test_previous_day_is_removed_at_panel_midnight(self):
        self.check_window(T, date(2026, 12, 1))

    def test_fall_back_keeps_first_hour_and_late_samples(self):
        try:
            vt.TZ = ZoneInfo("America/New_York")
        except ZoneInfoNotFoundError:
            self.skipTest("缺少系统时区数据")
        today = date(2026, 12, 1)
        now = vt.local_midnight(today) + 23*3600 + 1800
        self.check_window(now, today)

    def test_large_hourly_aggregates_across_days_and_nodes(self):
        first, last = date(2026, 12, 1), date(2026, 12, 2)
        midnight = T + 86400
        high = 2**62
        with vt.txn() as db:
            db.executemany("INSERT INTO servers(name,token,billing,created_at) VALUES(?,?,?,?)",
                           [(name, name, mode, T) for name, mode in
                            (("up", "out"), ("limit", "max"), ("empty", "in"))])
            # 下行和上行分别溢出，其他节点保留上限值或没有流量。相邻日期不能混入。
            db.executemany("INSERT INTO traffic_hourly(server_id,ts,rx,tx) VALUES(?,?,?,?)", [
                (1, T-3600, 100, 200), (1, T, 11, 7),
                (1, midnight, high, 47), (1, midnight+3600, high+1, 33),
                (1, midnight+86400, 100, 200),
                (2, T, 9, high), (2, midnight, 3, high+3),
                (3, T, high, 0), (3, midnight, high-1, 0)])
            totals = {r["id"]: (r["rx"], r["tx"], r["used"]) for r in vt.range_totals(db, first, last)}
            self.assertEqual(totals, {1: (2**63+12, 87, 2**63+99), 2: (12, 2**63+3, 2**63+3),
                                      3: (2**63-1, 0, 2**63-1), 4: (0, 0, 0)})
            self.assertEqual(vt.daily_stats(db, 1, first, last)[1]["rx"], 2**63+1)
        _, rows = vt.Handler._server_result("GET", "/api/servers", {}, midnight+3600, None)
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(by_id[1]["today"], {"rx": 2**63+1, "tx": 80})
        self.assertEqual(by_id[1]["month"], {"rx": 2**63+12, "tx": 87})
        self.assertEqual(by_id[2]["today"], {"rx": 3, "tx": high+3})
        self.assertEqual(by_id[2]["month"], {"rx": 12, "tx": 2**63+3})
        self.assertEqual(by_id[3]["month"], {"rx": 2**63-1, "tx": 0})
        self.assertEqual(by_id[4]["month"], {"rx": 0, "tx": 0})
        self.assertEqual(by_id[1]["cycle"]["used"], 0)

    def test_other_aggregation_errors_are_not_suppressed(self):
        with vt.txn() as db:
            class FailingAggregate:
                def execute(self, sql, args):
                    if "SUM(" in sql:
                        raise sqlite3.OperationalError("simulated I/O error")
                    return db.execute(sql, args)
            srv = db.execute("SELECT * FROM servers WHERE id=1").fetchone()
            vt.ensure_cycle(db, srv, T)
            with self.assertRaisesRegex(sqlite3.OperationalError, "I/O error"):
                vt.server_summary(FailingAggregate(), srv, T)
            with self.assertRaisesRegex(sqlite3.OperationalError, "I/O error"):
                vt.range_totals(FailingAggregate(), date(2026, 12, 1), date(2026, 12, 1))


if __name__ == "__main__":
    unittest.main(verbosity=2)

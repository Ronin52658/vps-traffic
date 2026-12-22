"""在仓库根目录执行 python3 tests/test_panel.py。使用临时数据库，不联网。"""
import importlib.util
import os
import secrets
import socket
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

sys.dont_write_bytecode = True
root = Path.cwd()
if not all((root / f).is_file() for f in ("server.py", "agent_pin.json", "index.html")):
    sys.exit("请在 vps-traffic 仓库根目录运行本脚本。")
spec = importlib.util.spec_from_file_location("panel_under_test", root / "server.py")
vt = importlib.util.module_from_spec(spec)
with patch.dict(os.environ, VT_TZ="Asia/Shanghai", VT_TG_CHAT="", VT_TG_TOKEN=""):
    spec.loader.exec_module(vt)
vt.tg_send = lambda *args: None
vt.geo_lookup_async = lambda *args: None
BASE_TZ = timezone(timedelta(hours=8))
T = int(datetime(2026, 12, 1, 0, 0, tzinfo=BASE_TZ).timestamp())


class TimezoneTests(unittest.TestCase):
    def test_invalid_timezone_reports_fixed_utc_plus_eight_to_browser(self):
        panel = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, VT_TZ="Invalid/Zone", VT_TG_CHAT="", VT_TG_TOKEN=""):
            spec.loader.exec_module(panel)
        self.assertEqual(panel.TZ_NAME, "Etc/GMT-8")
        self.assertEqual(panel.TZ.utcoffset(None), timedelta(hours=8))


class PanelTests(unittest.TestCase):
    def setUp(self):
        folder = Path(tempfile.gettempdir()) / ("vt-test-" + secrets.token_hex(12))
        folder.mkdir(mode=0o755 if os.name == "nt" else 0o700)
        self.addCleanup(self.clean_test_files, folder)
        vt.DB_PATH = str(folder / "test.db")
        vt.TZ = BASE_TZ
        vt.RECENT.clear()
        vt.LAST_REPORT.clear()
        vt._RECOVERED.clear()
        vt.LAST_VIEW = 0
        vt.START_TIME = T - 86400
        self.token = secrets.token_urlsafe(24)
        with patch.dict(os.environ, VT_PASSWORD=secrets.token_urlsafe(16)):
            vt.init_db()
        with vt.txn() as db:
            db.execute("INSERT INTO servers(name,token,created_at) VALUES(?,?,?)",
                       ("sample", self.token, T - 86400))

    @staticmethod
    def clean_test_files(folder):
        for item in folder.iterdir():
            if item.is_file():
                item.unlink()
        folder.rmdir()

    def report(self, ts, rx=0, **extra):
        with patch.object(vt.time, "time", return_value=ts):
            code, response = vt.handle_report(self.token, dict(rx=rx, **extra))
        self.assertEqual(code, 200, response)
        return response

    def summary(self, ts):
        with vt.txn() as db:
            row = db.execute("SELECT * FROM servers WHERE id=1").fetchone()
            return vt.server_summary(db, row, ts)

    def test_01_normal(self):
        """常规计量、跨月换期和地址更新"""
        self.report(T - 60, 120)
        self.report(T + 1, 30, tx=15)
        self.report(T + 2, ip_only=1)
        self.assertEqual(self.summary(T + 2)["cycle"]["used"], 45)
        with vt.txn() as db:
            self.assertEqual(db.execute("SELECT rx FROM cycles WHERE closed=1").fetchone()[0], 120)
            self.assertEqual(vt.range_totals(db, date(2026,11,30), date(2026,12,1))[0]["used"], 165)

    def test_02_billing(self):
        """四种计费公式、闰年短月"""
        self.assertEqual([vt.billed(7, 3, k) for k in ("sum","in","out","max")], [10,7,3,7])
        self.assertEqual(vt.month_boundary(2024,2,31), vt.local_midnight(date(2024,2,29)))

    def test_03_false_offline(self):
        """按允许的 300 秒实时、60 秒空闲上报，下一次上报前应在线"""
        vt.set_intervals(300, 60)
        wait = self.report(T)["interval"]
        self.assertEqual(wait, 300)
        vt.check_alive(T + 181)
        self.assertTrue(self.summary(T + 181)["online"], f"判离线阈值 {vt.offline_after()}s，上报间隔 {wait}s")

    def test_04_history_speed(self):
        """300 秒匀速接收 300000 字节，历史速率应与实时值相符"""
        vt.set_intervals(3, 300)
        self.assertEqual(self.report(T, sys={"cpu":5})["interval"], 300)
        self.report(T + 300, 300000, sys={"cpu":5})
        self.assertEqual(self.summary(T + 300)["rate_rx"], 1000)
        with vt.txn() as db:
            history = vt.metrics_series(db, 1, "1h", T + 300)
        self.assertEqual(history[-1]["rx_rate"], 1000)

    def test_clock_skew_rates(self):
        """时钟快一秒、慢一秒和整段都在未来，峰值与实时、历史和总览使用相同时长。"""
        for i, skew in enumerate((1, -1, 4), 1):
            now = T + i * 60
            end = now + skew
            sample = [i, end-3, end, 3000, 600]
            with self.subTest(skew=skew):
                self.report(now, 3000, tx=600, stream="a"*32, samples=[sample], sys={"cpu":50})
                self.batch(now+1, sample)
                view = self.summary(now+1)
                self.assertEqual(view["cycle"]["used"], i * 3600)
                self.assertEqual((view["rate_rx"],view["rate_tx"]), (1000,200))
                self.assertEqual((view["peak_rx"],view["peak_tx"]), (1000,200))
                with vt.txn() as db:
                    hist = vt.metrics_series(db, 1, "1h", now+1)[-1]
                    self.assertEqual((hist["rx_rate"],hist["tx_rate"]), (1000,200))
                    self.assertEqual(vt.network_trend(db, 0, 1, now+1)["points"][-1], [now,1000,200])

    def test_batch_duration_and_billing(self):
        """无时长的字节仍计费，速度只用有效样本的总字节除以总时长。"""
        self.report(T-10)
        samples = [[1,T-2,T+2,400,40], [2,T+2,T+2,5000,500], [3,T+2,T+3,600,60]]
        self.report(T+3,6000,tx=600,stream="b"*32,samples=samples,sys={"cpu":20})
        view = self.summary(T+3)
        self.assertEqual((view["rate_rx"],view["rate_tx"]), (200,20))
        self.assertEqual((view["peak_rx"],view["peak_tx"]), (600,60))
        self.assertEqual(view["cycle"]["used"], 6380)
        with vt.txn() as db:
            self.assertEqual(db.execute("SELECT SUM(rx+tx) FROM cycles").fetchone()[0],6600)
            self.assertEqual(db.execute("SELECT SUM(rx+tx) FROM traffic_hourly").fetchone()[0],6600)
            self.assertEqual(vt.network_trend(db,0,1,T+3)["points"], [[T,200,20]])

    def test_cpu_missing_and_zero(self):
        self.report(T+5,sys={"cpu":80})
        self.report(T+8,sys={"mem":[1024,128]})
        with vt.txn() as db:
            self.assertEqual(vt.metrics_series(db,1,"1h",T+8)[0]["cpu"],80)
            self.assertEqual(vt.network_trend(db,0,1,T+8)["cpu"],[[T,80,80]])
        self.report(T+10,sys={"cpu":0})
        self.report(T+60,sys={"mem":[1024,256]})
        self.report(T+120,sys={"cpu":0})
        with vt.txn() as db:
            points = vt.metrics_series(db,1,"1h",T+120)
            self.assertEqual([p["cpu"] for p in points], [40,None,0])
            self.assertEqual(points[1]["mem_used"],256)
            self.assertEqual(vt.network_trend(db,0,1,T+120)["cpu"],[[T,40,40],[T+120,0,0]])

    def test_active_window(self):
        vt.LAST_VIEW = T
        for live, window in ((1,90),(60,90),(90,120),(120,150),(299,329)):
            vt.set_intervals(live,300)
            for offset, expected in ((live,live),(window-1,live),(window,300)):
                with self.subTest(live=live, offset=offset), patch.object(vt.time,"time",return_value=T+offset):
                    self.assertEqual(vt.current_interval(),expected)

    def test_05_backup_values(self):
        """正常导出再还原后，最近一份内存、Swap、磁盘快照应保持原值"""
        self.report(T, 10, sys={"mem":[8000,3000,4000,1000],"disk":[50000,20000]})
        before = self.summary(T)["sys"]
        vt.restore_backup(vt.export_backup())
        after = self.summary(T)["sys"]
        keys = ("mem_total","mem_used","swap_total","swap_used","disk_total","disk_used")
        self.assertEqual([after[k] for k in keys], [before[k] for k in keys])

    def test_card_expiry_date(self):
        """到期日独立于流量重置周期，未填写、部分更新、备份恢复与主动清空。"""
        api = vt.Handler._server_result
        path = "/api/servers"
        self.assertEqual(self.summary(T)["expires_on"], "")
        status, created = api("POST", path, {}, T, {"name": "new", "expires_on": "2028-02-29"})
        self.assertEqual(status, 200)
        node = f"{path}/{created['id']}"
        listed = {s["id"]: s for s in api("GET", path, {}, T, None)[1]}
        self.assertEqual(listed[created["id"]]["expires_on"], "2028-02-29")
        end = listed[created["id"]]["cycle"]["end"]
        api("PUT", node, {}, T, {"name": "renamed"})
        self.assertEqual(api("GET", node, {}, T, None)[1]["expires_on"], "2028-02-29")
        api("PUT", node, {}, T, {"expires_on": "2026-12-15"})
        backup = vt.export_backup()
        api("PUT", node, {}, T, {"expires_on": ""})
        self.assertEqual(api("GET", node, {}, T, None)[1]["expires_on"], "")
        vt.restore_backup(backup)
        restored = api("GET", node, {}, T, None)[1]
        self.assertEqual(restored["expires_on"], "2026-12-15")
        self.assertEqual(restored["cycle"]["end"], end)

    def test_invalid_expiry_is_atomic(self):
        """无效日期不能新增节点，也不能连带修改同一请求中的其他字段。"""
        api = vt.Handler._server_result
        path = "/api/servers"
        for value in ("2027-02-29", "2026-04-31", "20261220", "1999-12-31", "2201-01-01", None, []):
            body = {"name": "invalid", "expires_on": value}
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    api("POST", path, {}, T, body)
                with self.assertRaises(ValueError):
                    api("PUT", path + "/1", {}, T, body)
        self.assertEqual([s["name"] for s in api("GET", path, {}, T, None)[1]], ["sample"])

    def test_06_restore_cache(self):
        """还原后实时曲线不应保留备份之后的样本"""
        self.report(T, sys={"cpu":10})
        path = vt.export_backup()
        self.report(T + 60, sys={"cpu":95})
        vt.restore_backup(path)
        with vt.txn() as db:
            series = vt.metrics_series(db, 1, "live", T + 60)
        self.assertNotIn(95, [p["cpu"] for p in series])

    def test_restore_interval_visible_before_pruning(self):
        """替换库、释放锁后立即到来的上报，应读取备份中的间隔。"""
        self.report(T)
        saved = vt.export_backup()
        vt.set_intervals(300, 300)
        observed = []

        def during_prune():
            observed.append(self.report(T+3)["interval"])

        with patch.object(vt, "prune_safety_copies", side_effect=during_prune):
            vt.restore_backup(saved)
        self.assertEqual(observed, [3])
        self.assertFalse(self.summary(T+200)["online"])

    def test_recent_points_after_clock_rollback(self):
        """面板时钟回拨时只移除实时曲线已失效的后缀，累计用量照常记账。"""
        for i, seconds in enumerate((90, 500, 503, 100, 103), 1):
            self.report(T+seconds, 10, sys={"cpu": i})
        with vt.txn() as db:
            series = vt.metrics_series(db, 1, "live", T+103)
        self.assertEqual([(p["ts"]-T, p["cpu"]) for p in series], [(90,1), (100,4), (103,5)])
        self.assertEqual(self.summary(T+103)["cycle"]["rx"], 50)

    def test_restore_prune_error_does_not_report_failure(self):
        """清理旧快照时目录暂时无法读取，不能把已生效的还原报告成失败。"""
        saved = vt.export_backup()
        vt.set_intervals(300, 300)
        with patch.object(vt.os, "listdir", side_effect=OSError("unavailable")), patch("builtins.print"):
            result = vt.restore_backup(saved)
        self.assertTrue(result["safety_copy"])
        self.assertEqual(self.report(T+3)["interval"], 3)

    def test_07_restore_failure(self):
        """模拟还原过程中的 SQLite 写入错误，原库应仍可直接使用"""
        self.report(T, 100)
        path = vt.export_backup()
        self.report(T + 10, 25)
        with patch.object(vt, "normalize_restored", side_effect=sqlite3.OperationalError("simulated I/O failure")):
            with self.assertRaises(sqlite3.OperationalError):
                vt.restore_backup(path)
        self.assertEqual(self.summary(T + 11)["cycle"]["rx"], 125)

    def test_08_timezone(self):
        """UTC+05:30 的 00:10 收到 100 字节应计入当日"""
        vt.TZ = timezone(timedelta(hours=5, minutes=30))
        day = date(2026,12,1)
        t = vt.local_midnight(day) + 600
        self.report(t, 100)
        self.assertEqual(self.summary(t)["cycle"]["rx"], 100)
        self.assertEqual(self.summary(t)["today"]["rx"], 100)

    def test_non_hour_dst_transitions(self):
        """跨非整点的夏令时跳转，按实际秒数切分并合并重复的本地小时。"""
        cases = [
            ("Australia/Lord_Howe", "2026-10-04T01:55", {1:300, 2:1800, 3:1500}),
            ("Pacific/Chatham", "2026-09-27T02:40", {2:300, 3:900, 4:2400}),
            ("Pacific/Chatham", "2026-04-05T03:40", {2:900, 3:2700}),
            ("America/New_York", "2026-11-01T01:40", {1:3600}),
        ]
        for seq, (zone, local, expected) in enumerate(cases, 1):
            with self.subTest(zone=zone, local=local):
                try:
                    vt.TZ = ZoneInfo(zone)
                except ZoneInfoNotFoundError:
                    self.skipTest("缺少系统时区数据")
                start = int(datetime.fromisoformat(local).replace(tzinfo=vt.TZ).timestamp())
                self.batch(start+3600, (seq,start,start+3600,3600,7200))
                with vt.txn() as db:
                    rows = vt.hourly_stats(db, 1, local[:10])
                self.assertEqual({r["hour"]: r["rx"] for r in rows if r["rx"]}, expected)
                self.assertEqual(sum(r["tx"] for r in rows), 7200)

    def test_09_latency(self):
        """修改目标后，旧目标的在途样本不应归到新目标。仅使用模拟数据"""
        class Local:
            def read_json(self):
                return {"name":"new","host":"new.example","kind":"icmp","servers":[1]}
            def send_json(self, code, payload):
                return code
        with vt.txn() as db:
            db.execute("INSERT INTO latency_tasks(name,host) VALUES('old','old.example')")
            vt.set_task_servers(db, 1, [1])
        self.assertIn("old.example", self.report(T)["probes"])
        self.assertEqual(vt.Handler.api_latency(Local(),"PUT","/api/latency/1",T+5),200)
        # Agent 在此请求的响应中才会知道配置已更改。
        self.assertIn("new.example", self.report(T+60, lat=[[1,5,5,123,2,130]])["probes"])
        with vt.txn() as db:
            data = vt.latency_series(db,1,{},T+60)["tasks"][0]
        self.assertEqual(data["host"], "new.example")
        self.assertIsNone(data["stats"]["last"])

    def batch(self, ts, *items, stream="a" * 32):
        return self.report(ts, sum(i[3] for i in items), tx=sum(i[4] for i in items),
                           stream=stream, samples=[list(i) for i in items])

    def test_10_retry_and_restart(self):
        """丢失确认后重发旧样本和新样本，重启面板后仍去重"""
        a = (1,T,T+10,100,10)
        b = (2,T+10,T+20,20,2)
        self.batch(T+10,a)
        vt.init_db()
        self.batch(T+20,a,b)
        self.batch(T+21,a,b)
        self.assertEqual(self.summary(T+21)["cycle"]["used"],132)
        self.batch(T+22,a,stream="b" * 32)
        self.assertEqual(self.summary(T+22)["cycle"]["used"],242)

    def test_11_backlog(self):
        """旧周期 100 字节，跨月样本 21 字节按时长拆为 10 和 11，最后再记 30"""
        self.report(T-120)
        self.batch(T+60,(1,T-120,T-10,100,0),(2,T-10,T+10,21,0),(3,T+10,T+60,30,0))
        view = self.summary(T+60)
        self.assertEqual(view["cycle"]["rx"],41)
        self.assertEqual(view["today"]["rx"],41)
        self.assertEqual(view["total"], {"rx":151, "tx":0})
        with vt.txn() as db:
            self.assertEqual(db.execute("SELECT rx FROM cycles WHERE closed=1").fetchone()[0],110)
            self.assertEqual(db.execute("SELECT SUM(rx) FROM traffic_hourly").fetchone()[0],151)

    def test_12_long_cycle(self):
        """后端允许 730 天周期，按日查询仍限制 400 天。前端范围见 check_ui.cjs"""
        f = vt.clean_server_input(dict(name="test", reset_type="interval",
                                      interval_days=730, anchor="2026-01-01"))
        self.assertEqual(vt.next_boundary(f,T) - vt.prev_boundary(f,T), 730*86400)
        with self.assertRaises(ValueError):
            vt.parse_range({"start":["2026-01-01"],"end":["2027-12-31"]}, T)
        start,end = vt.parse_range({"start":["2026-01-01"],"end":["2026-12-01"]}, T)
        self.assertEqual((end-start).days,334)

    def test_15_invalid_batch(self):
        """合计不一致时整批拒绝，不能推进游标"""
        rows = [[1,T,T+10,100,0]]
        status,_ = vt.handle_report(self.token,dict(rx=1,stream="c"*32,samples=rows))
        self.assertEqual(status,400)
        self.batch(T+10,*rows,stream="c"*32)
        self.assertEqual(self.summary(T+10)["cycle"]["used"],100)

    def server_api(self, when, method, suffix, body=None):
        class Local:
            def read_json(self):
                return body

            def send_json(self, code, payload):
                return code, payload

        with patch.object(vt.time, "time", return_value=when):
            code, result = vt.Handler.api(Local(), method, "/api/servers/1"+suffix, {})
        self.assertEqual(code, 200)
        return result

    def test_reset_exactly_at_boundary(self):
        """刚自动换期或同秒重试，不能再产生一个零秒的空账单。"""
        self.report(T-2, 5)
        self.server_api(T, "POST", "/reset")
        self.server_api(T, "POST", "/reset")
        rows = self.server_api(T, "GET", "/cycles")
        self.assertEqual([(c["closed"],c["rx"]) for c in rows], [(False,0),(True,5)])
        # 同秒已有新流量时，手动重置仍须按用户要求结算。
        self.report(T, 7)
        self.server_api(T, "POST", "/reset")
        rows = self.server_api(T, "GET", "/cycles")
        self.assertEqual([(c["closed"],c["rx"]) for c in rows], [(False,0),(True,7),(True,5)])
        with self.assertRaisesRegex(ValueError, "时间"):
            self.server_api(T-1, "POST", "/reset")
        self.assertEqual(self.server_api(T, "GET", "/cycles"), rows)

    def test_cycle_rule_change_settles_elapsed_days_first(self):
        """停机两天后先改计费规则再补报，历史按旧规则，当前周期按新规则。"""
        day = 86400
        with vt.txn() as db:
            db.execute("UPDATE servers SET reset_type='interval', interval_days=1, quota_gb=2 WHERE id=1")
        self.report(T+3,100)
        self.server_api(T+2*day,"PUT","",{"reset_type":"manual","billing":"out","quota_gb":5})
        samples = [[1,T+day+3,T+day+5,120,0],[2,T+2*day-1,T+2*day+1,20,6]]
        self.batch(T+2*day+3,*samples)
        self.batch(T+2*day+5,*samples)
        rows = self.server_api(T+2*day+10,"GET","/cycles")
        self.assertEqual([(r["start"],r["end"],r["quota_gb"],r["billing"],r["used"]) for r in rows],
                         [(T+2*day,None,5,"out",3),(T+day,T+2*day,2,"sum",133),(T,T+day,2,"sum",100)])
        self.assertEqual(sum(r["rx"]+r["tx"] for r in rows),246)

    def test_cycles_endpoint_rolls_over_without_reports(self):
        with vt.txn() as db:
            db.execute("UPDATE servers SET reset_type='interval', interval_days=1 WHERE id=1")
        self.report(T,100)
        for days in (2, 504):
            now = T + days*86400
            rows = self.server_api(now,"GET","/cycles")
            self.assertEqual(len(rows),days+1)
            self.assertEqual((rows[0]["start"], rows[0]["end"]), (now, now+86400))
            self.assertEqual(sum(not r["closed"] for r in rows),1)
            self.assertEqual(rows[-1]["rx"],100)

    def test_invalid_cycle_backup_rejected_before_replacement(self):
        self.report(T,100)
        path = vt.export_backup()
        bad = sqlite3.connect(path)
        try:
            with bad:
                bad.execute("UPDATE cycles SET end_ts=start_ts")
        finally:
            bad.close()
        self.report(T+1,30)
        with self.assertRaisesRegex(ValueError, "周期"):
            vt.restore_backup(path)
        self.assertEqual(self.summary(T+2)["cycle"]["rx"],130)

    def test_inconsistent_open_cycle_backup(self):
        """自动周期无结束时间、手动周期有结束时间、同一台多个当前周期，都不能覆盖现库。"""
        self.report(T, 100)
        for sql in ("UPDATE cycles SET end_ts=NULL",
                    "UPDATE servers SET reset_type='manual'",
                    "INSERT INTO cycles(server_id,start_ts,end_ts) SELECT server_id,start_ts,end_ts FROM cycles"):
            with self.subTest(sql=sql):
                path = vt.export_backup()
                backup = sqlite3.connect(path)
                try:
                    with backup:
                        backup.execute(sql)
                finally:
                    backup.close()
                with self.assertRaisesRegex(ValueError, "周期"):
                    vt.restore_backup(path)
        self.server_api(T+1,"PUT","",{"reset_type":"manual"})
        vt.restore_backup(vt.export_backup())
        self.assertIsNone(self.summary(T+2)["cycle"]["end"])
        self.assertEqual(self.summary(T+2)["cycle"]["rx"],100)

    def test_settings_batch_all_or_nothing(self):
        class Local:
            notify_meta = vt.Handler.notify_meta

            def read_json(self):
                return changes

            def send_json(self, code, payload):
                return code, payload

        changes = dict(interval=5, idle_interval=150, site_name="updated", theme="light",
                       offline_notify=False, offline_after=3601)
        with self.assertRaisesRegex(ValueError, "离线"):
            vt.Handler.api(Local(),"POST","/api/settings",{})
        self.assertEqual((vt.REPORT_INTERVAL, vt.IDLE_INTERVAL, vt.OFFLINE_NOTIFY), (3,3,True))
        with vt.txn() as db:
            self.assertTrue(all(vt.get_setting(db,key) is None for key in changes))
        changes["offline_after"] = 240
        code, result = vt.Handler.api(Local(),"POST","/api/settings",{})
        self.assertEqual(code,200)
        self.assertEqual([result[k] for k in changes if k != "theme"], [5,150,"updated",False,240])
        self.assertEqual(vt.get_theme(),"light")

    def test_settings_late_write_failure(self):
        """模拟第二个字段落库失败，已写字段和内存间隔应一起保持原值。"""
        vt.set_intervals(4, 90)
        original = vt.set_setting

        def write(conn, key, value):
            if key == "site_name":
                raise sqlite3.OperationalError("write failed")
            original(conn, key, value)

        with patch.object(vt, "set_setting", side_effect=write):
            with self.assertRaises(sqlite3.OperationalError):
                vt.save_settings({"interval": 7, "site_name": "new"})
        self.assertEqual(vt.REPORT_INTERVAL, 4)
        with vt.txn() as db:
            self.assertEqual(vt.get_setting(db, "interval"), "4")
            self.assertIsNone(vt.get_setting(db, "site_name"))
        for key, bad in (("interval", 1.8), ("idle_interval", True), ("offline_after", 120.4)):
            with self.subTest(field=key), self.assertRaises(ValueError):
                vt.save_settings({key: bad})

    def test_latency_default_name_backup(self):
        """未填别名时显示完整域名，导出再导入也要保留。"""
        host = "asia-" + "x"*38 + ".example.net"
        f, _ = vt.clean_latency_input({"host":host})
        self.assertEqual(vt.clean_latency_input(f)[0]["name"], host)
        self.assertEqual(vt.clean_latency_input(dict(f, name="x"*45))[0]["name"], "x"*40)
        with vt.txn() as db:
            db.execute("INSERT INTO latency_tasks(name,host) VALUES(?,?)",(f["name"],host))
        vt.restore_backup(vt.export_backup())
        with vt.txn() as db:
            self.assertEqual(vt.latency_tasks(db)[0]["name"],host)

    def test_minute_series_bounds_and_stable_grid(self):
        """分桶不能泄漏未来数据，首个桶不越过所选起点，刷新时保留中间桶。"""
        self.add_targets()
        with vt.txn() as db:
            db.executemany("INSERT INTO metrics_minute(server_id,ts,n,cpu_sum) VALUES(1,?,1,?)",
                           [(T+60*i,20 if i <= 361 else 100) for i in range(363)])
            points = vt.metrics_series(db,1,"6h",T+361*60)
            self.assertLessEqual(len(points),241)
            self.assertEqual(points[0]["ts"],T+60)
            self.assertEqual(points[-1]["cpu"],20)
            later = vt.metrics_series(db,1,"6h",T+362*60)
            self.assertEqual(points[1:-1],later[:-2])
            db.executemany("INSERT INTO latency_minute(server_id,task_id,ts,sent,lost) VALUES(1,1,?,1,?)",
                           [(T+60*i,int(i%2==0)) for i in range(582)])
            q = {"range":["custom"],"start":[str(T+60)],"end":[str(T+580*60)]}
            data = vt.latency_series(db,1,q,T+600*60)
            task = data["tasks"][0]
            self.assertEqual(data["bucket"],120)
            self.assertLessEqual(len(task["points"]),301)
            self.assertEqual(task["points"][0][0],data["start"])
            self.assertEqual((task["stats"]["loss"],task["stats"]["last_loss"]),(50,100))

    def test_17_server_order(self):
        """拖动排序提交 ID 列表后，重新读取首页应保持相同顺序。"""
        class Local:
            def read_json(self):
                return {"ids": [2, 3, 1]}

            def send_json(self, code, payload):
                return code, payload

        with vt.txn() as db:
            for name in ("second", "third"):
                db.execute("INSERT INTO servers(name,token,created_at) VALUES(?,?,?)",
                           (name, secrets.token_urlsafe(24), T))
        api = vt.Handler.api
        self.assertEqual(api(Local(), "POST", "/api/order", {})[0], 200)
        vt.init_db()
        code, rows = api(Local(), "GET", "/api/servers", {})
        self.assertEqual(code, 200)
        self.assertEqual([row["id"] for row in rows], [2, 3, 1])

    def test_18_group_order(self):
        """重新加载后保留分组顺序与多组成员关系。"""
        class Local:
            def read_json(self):
                return {"ids": [3, 1, 2]}

            def send_json(self, code, payload):
                return code, payload

        with vt.txn() as db:
            db.executemany("INSERT INTO server_groups(name) VALUES(?)", [("亚洲",), ("北美",), ("中转",)])
            vt.set_server_groups(db, 1, [1, 3])
        api = vt.Handler.api_groups
        self.assertEqual(api(Local(), "POST", "/api/groups/order")[0], 200)
        vt.init_db()
        code, groups = api(Local(), "GET", "/api/groups")
        self.assertEqual(code, 200)
        self.assertEqual([(g["id"], g["servers"]) for g in groups], [(3, [1]), (1, [1]), (2, [])])

    def test_19_mount_totals(self):
        """根盘、挂载盘、重复设备、共享盘和离线挂载点应分开处理。"""
        def mount(dev, path, remote=0):
            return [dev, "nfs4" if remote else "xfs", "/dev/vdb", path.encode().hex(), remote, 1000, 300, 670]
        rows = [mount("8:1", "/"), mount("8:2", "/data 资料"), mount("8:2", "/alias"),
                mount("0:9", "/nas", 1), mount("8:3", "/data 资料"),
                ["8:4", "ext4", "/dev/vdc", "2f6f6666", 0, None, None, None]]
        self.report(T, sys={"disk":[1000,300], "mounts":rows})
        view = self.summary(T)["sys"]
        self.assertEqual([m["path"] for m in view["mounts"]], ["/", "/data 资料", "/nas", "/off"])
        self.assertEqual(view["mounts"][2]["device"], "")
        self.assertIsNone(view["mounts"][3]["total"])
        self.assertEqual((view["disk_total"], view["disk_used"]), (2000,600))
        self.report(T+3, sys={"disk":[1000,300], "mounts":"cached"})
        self.assertEqual(self.summary(T+3)["sys"], view)
        with vt.txn() as db:
            for mode in ("1h","live"):
                sample = vt.metrics_series(db,1,mode,T+3)[-1]
                self.assertEqual((sample["disk_total"],sample["disk_used"]), (2000,600))
        path = vt.export_backup()
        self.report(T+60, sys={"disk":[1000,301], "mounts":[rows[0]]})
        self.assertEqual(self.summary(T+60)["sys"]["disk_total"],1000)
        self.assertEqual(len(self.summary(T+60)["sys"]["mounts"]),1)
        vt.restore_backup(path)
        self.assertEqual(self.summary(T+61)["sys"],view)

    def test_20_mount_fallback(self):
        """不带挂载明细的旧 Agent 和异常记录不能影响流量或根盘。"""
        for n, extra in enumerate(({}, {"mounts":[]}, {"mounts":[None, {}, [1],
                ["8:1","ext4","/dev/test","zz",0,1,0,1],
                ["8:1","ext4","/dev/test","2f",0,5,9,-1]]})):
            self.report(T+n, rx=10, sys={"disk":[500,200],**extra})
            view = self.summary(T+n)
            self.assertEqual((view["sys"]["disk_total"],view["sys"]["disk_used"]),(500,200))
            self.assertEqual(view["cycle"]["rx"],(n+1)*10)

    def test_21_network_trend(self):
        """按每台机器真实采样时长算速率，支持分组、空桶和跨分钟合并。"""
        with vt.txn() as db:
            db.execute("INSERT INTO servers(name,token,created_at) VALUES('second','second',?)", (T,))
            db.execute("INSERT INTO server_groups(name) VALUES('test')")
            vt.set_group_members(db, 1, [2])
            db.executemany("INSERT INTO metrics_minute(server_id,ts,rx,tx,elapsed) VALUES(?,?,?,?,?)",
                           [(1,T,300,60,30), (2,T,120,30,3), (2,T+60,150,30,15),
                            (1,T+180,60,0,6), (2,T-86400,900,900,60)])
            self.assertEqual(vt.network_trend(db, 0, 1, T+180)["points"],
                             [[T,50,12], [T+60,10,2], [T+180,10,0]])
            self.assertEqual(vt.network_trend(db, 1, 6, T+180)["points"], [[T,15,3]])
            self.assertEqual(vt.network_trend(db, 1, 24, T+180)["step"],720)
            self.assertEqual(vt.network_trend(db, 2, 1, T+180)["points"],[])
            with self.assertRaises(ValueError):
                vt.network_trend(db, 0, 0, T)

    def test_25_overview_month(self):
        """面板时区自然月收发独立于今日和仅上行计费。"""
        with vt.txn() as db:
            db.execute("UPDATE servers SET billing='out' WHERE id=1")
        self.report(T-60, 100, tx=15)
        self.report(T+1, 200, tx=20)
        self.report(T+86401, 300, tx=30)
        view = self.summary(T+86402)
        self.assertEqual(view["today"], {"rx":300, "tx":30})
        self.assertEqual(view["month"], {"rx":500, "tx":50})
        self.assertEqual(view["cycle"]["used"], 50)
        self.assertEqual(view["total"], {"rx":600, "tx":65})
        self.assertEqual(self.summary(T+31*86400)["month"], {"rx":0, "tx":0})

    def test_server_total_survives_resets_and_hourly_pruning(self):
        """自动换期和手动重置都保留历史流量，同一节点的补报只累计一次。"""
        self.report(T-10, 100, tx=20)
        self.report(T+1, 30, tx=6)
        self.server_api(T+5, "POST", "/reset")
        self.assertEqual(self.server_api(T+5, "GET", "")["total"], {"rx":130,"tx":26})
        sample = (1,T+2,T+4,11,3)
        self.batch(T+6, sample)
        self.batch(T+7, sample)
        self.report(T+8, 8, tx=1)
        with vt.txn() as db:
            db.execute("DELETE FROM traffic_hourly")
            db.execute("INSERT INTO servers(name,token,created_at) VALUES('second','second',?)", (T,))
        now = T+3600
        view = self.server_api(now, "GET", "")
        self.assertFalse(view["online"])
        self.assertEqual(view["cycle"]["used"], 9)
        self.assertEqual(view["total"], {"rx":149, "tx":30})
        status, rows = vt.Handler._server_result("GET", "/api/servers", {}, now, None)
        self.assertEqual(status, 200)
        self.assertEqual({r["id"]:r["total"] for r in rows}, {1:view["total"], 2:{"rx":0, "tx":0}})

    def test_server_total_large_counters(self):
        """独立周期可正常存储，跨周期求和超出 SQLite 整数范围时仍保留精度。"""
        with vt.txn() as db:
            db.executemany("INSERT INTO cycles(server_id,start_ts,end_ts,rx,tx,closed) VALUES(1,?,?,?,?,1)",
                           [(T-20,T-10,2**62,2**53), (T-10,T,2**62,1)])
        self.report(T+1, 1, tx=2)
        self.assertEqual(self.summary(T+1)["total"], {"rx":2**63+1, "tx":2**53+3})

    def test_26_overview_cpu(self):
        """先求每台节点的采样均值，再求分组平均与最高值。"""
        with vt.txn() as db:
            db.execute("INSERT INTO servers(name,token,created_at) VALUES('second','second',?)", (T,))
            db.execute("INSERT INTO server_groups(name) VALUES('test')")
            vt.set_group_members(db, 1, [1])
            db.executemany("INSERT INTO metrics_minute(server_id,ts,cpu_sum,n) VALUES(?,?,?,?)",
                           [(1,T,90,3), (1,T+60,10,1), (2,T,80,1), (2,T+180,0,0)])
            self.assertEqual(vt.network_trend(db, 0, 1, T+180)["cpu"], [[T,55,80], [T+60,10,10]])
            self.assertEqual(vt.network_trend(db, 0, 6, T+180)["cpu"], [[T,52.5,80]])
            self.assertEqual(vt.network_trend(db, 1, 6, T+180)["cpu"], [[T,25,25]])
            self.assertEqual(vt.network_trend(db, 2, 6, T+180)["cpu"], [])

    def test_22_sample_peaks(self):
        """同批补报逐条取上下行峰值，重复样本和无有效时长的数据不抬高峰值。"""
        self.assertIsNone(self.summary(T)["peak_rx"])
        self.batch(T+10, (1,T,T+2,25000000,200), (2,T+2,T+10,800,4000000))
        self.batch(T+20, (2,T+8,T+9,99999999,99999999), (3,T+10,T+20,1500,1000))
        self.batch(T+21, (4,T+20,T+20,99999999,99999999))
        self.batch(T+22, (5,T+21,T+31,1000,1000000))
        view = self.summary(T+22)
        self.assertEqual((view["peak_rx"], view["peak_tx"]), (12500000,500000))
        path = vt.export_backup()
        self.batch(T+25, (6,T+22,T+25,60000000,9000000))
        self.assertEqual(self.summary(T+25)["peak_rx"],20000000)
        vt.restore_backup(path)
        vt.init_db()
        offline = self.summary(T+86400)
        self.assertFalse(offline["online"])
        self.assertEqual((offline["peak_rx"],offline["peak_tx"]), (12500000,500000))

    def test_23_peak_migration(self):
        """旧库只需扫描一次分钟记录，离线机器保留已有峰值。"""
        with vt.txn() as db:
            db.execute("DROP TABLE servers")
            db.executescript(vt.SCHEMA)
            db.executemany("INSERT INTO servers(name,token,created_at,rate_tx) VALUES(?,?,?,?)",
                           [("first","a",T,420), ("second","b",T,0), ("empty","c",T,0)])
            db.executemany("INSERT INTO metrics_minute(server_id,ts,rx,tx,elapsed) VALUES(?,?,?,?,?)",
                           [(1,T,6000,600,60),(1,T+60,3000,120,5),(1,T+120,9999999,9999999,0),
                            (2,T,30000,15000,3)])
            vt.migrate(db)
            self.assertEqual(db.execute("SELECT expires_on FROM servers WHERE id=1").fetchone()[0], "")
            db.execute("UPDATE servers SET expires_on='2027-01-15' WHERE id=1")
            db.execute("DELETE FROM metrics_minute")
            vt.migrate(db)
            self.assertEqual(db.execute("SELECT expires_on FROM servers WHERE id=1").fetchone()[0], "2027-01-15")
            peaks = [tuple(r) for r in db.execute("SELECT peak_rx,peak_tx FROM servers ORDER BY id")]
            self.assertEqual(peaks, [(600,420),(10000,5000),(None,None)])

    def test_24_legacy_peak(self):
        """旧 Agent 通过上报间隔计算，跨月后保留，实际零网速可与未上报区分。"""
        self.report(T-10,10000)
        self.assertIsNone(self.summary(T-10)["peak_rx"])
        self.report(T-5,500,tx=0)
        self.report(T+1,60,tx=0)
        view = self.summary(T+1)
        self.assertEqual((view["peak_rx"],view["peak_tx"]),(100,0))
        self.assertEqual(view["cycle"]["rx"],60)

    def test_16_legacy_schema(self):
        """旧分钟表自动添加时长字段并保留旧数据"""
        with vt.txn() as db:
            db.execute("DROP TABLE metrics_minute")
            db.execute("CREATE TABLE metrics_minute(server_id INTEGER, ts INTEGER, rx INTEGER)")
            db.execute("INSERT INTO metrics_minute VALUES(1,?,123)", (T,))
            vt.migrate(db)
            vt.migrate(db)
            self.assertEqual(tuple(db.execute("SELECT rx,elapsed FROM metrics_minute").fetchone()),(123,60))

    def test_13_default_intervals(self):
        """默认设置下前台、空闲间隔与离线时间"""
        vt.LAST_VIEW = T
        self.assertEqual(self.report(T)["interval"], 3)
        self.assertEqual(self.report(T+91)["interval"], 3)
        self.assertTrue(self.summary(T+151)["online"])
        self.assertFalse(self.summary(T+272)["online"])

    def test_interval_defaults_upgrade(self):
        """旧默认值迁移一次，自定义组合和新版本主动设置的 3/60 在重启、还原后仍有效。"""
        for live, idle, expected in ((3,60,3), (5,60,60), (5,None,60), (3,120,120)):
            with self.subTest(live=live, idle=idle):
                with vt.txn() as db:
                    db.execute("DELETE FROM settings WHERE k IN ('interval_defaults_v2','idle_interval')")
                    vt.set_setting(db, "interval", str(live))
                    if idle is not None:
                        vt.set_setting(db, "idle_interval", str(idle))
                legacy = vt.export_backup()
                vt.init_db()
                self.assertEqual((vt.REPORT_INTERVAL, vt.IDLE_INTERVAL), (live, expected))
                vt.restore_backup(legacy)
                self.assertEqual((vt.REPORT_INTERVAL, vt.IDLE_INTERVAL), (live, expected))
        vt.set_intervals(3, 60)
        vt.restore_backup(vt.export_backup())
        vt.init_db()
        self.assertEqual((vt.REPORT_INTERVAL, vt.IDLE_INTERVAL), (3,60))

    def test_legacy_idle_grace_period(self):
        """无单机指令记录的旧节点在首次新上报前仍按原 60 秒间隔判定离线。"""
        with vt.txn() as db:
            db.execute("DROP TABLE servers")
            db.executescript(vt.SCHEMA)
            db.execute("DELETE FROM settings WHERE k='interval_defaults_v2'")
            vt.set_setting(db, "offline_after", "60")
            db.execute("INSERT INTO servers(name,token,created_at,last_seen) VALUES(?,?,?,?)",
                       ("sample", self.token, T-100, T))
        vt.init_db()
        self.assertEqual((vt.REPORT_INTERVAL, vt.IDLE_INTERVAL), (3,3))
        self.assertTrue(self.summary(T+100)["online"])
        self.assertEqual(self.report(T+100)["interval"], 3)
        self.assertFalse(self.summary(T+161)["online"])

    def test_14_groups_and_restore(self):
        """正常还原应恢复分组和周期流量"""
        self.report(T,123)
        with vt.txn() as db:
            db.execute("INSERT INTO server_groups(name) VALUES('group1')")
            vt.set_server_groups(db,1,[1])
        path = vt.export_backup()
        self.report(T+60,456)
        with vt.txn() as db:
            vt.set_server_groups(db,1,[])
        vt.restore_backup(path)
        self.assertEqual(self.summary(T+61)["cycle"]["rx"],123)
        with vt.txn() as db:
            self.assertEqual(vt.list_groups(db)[0]["servers"],[1])

    def test_interval_change_survives_restart(self):
        vt.set_intervals(3, 300)
        with patch.object(vt, "tg_send") as notify:
            self.assertEqual(self.report(T)["interval"], 300)
            vt.set_intervals(3, 60)
            vt.init_db()
            vt.check_alive(T+195)
            self.assertTrue(self.summary(T+195)["online"])
            self.assertEqual(self.report(T+300)["interval"], 60)
            vt.flush_recovered()
            notify.assert_not_called()
            self.assertTrue(self.summary(T+480)["online"])
            vt.check_alive(T+481)
            self.assertFalse(self.summary(T+481)["online"])
            self.assertEqual(notify.call_count, 1)
            self.report(T+482)
            vt.flush_recovered()
            self.assertEqual(notify.call_count, 2)

    def test_listen_family(self):
        """模拟套接字创建，不绑定端口。IPv6 实例不影响随后创建的 IPv4 实例。"""
        for host, expected in (("::1",socket.AF_INET6), ("::",socket.AF_INET6),
                               ("127.0.0.1",socket.AF_INET), ("0.0.0.0",socket.AF_INET)):
            with self.subTest(host=host), patch.object(socket, "socket") as create:
                with vt.LimitedServer((host,0),vt.Handler,bind_and_activate=False) as server:
                    self.assertEqual(create.call_args.args[0],expected)
                    self.assertEqual(server.address_family,expected)

    def recover_node(self):
        self.report(T)
        vt.check_alive(T+200)
        self.report(T+201,sys={"cpu":20})
        self.assertEqual(len(vt._RECOVERED),1)

    def test_recovery_respects_notify_switches(self):
        """合并发送前的全局和单机关闭都立即生效，重新打开时不补发。"""
        self.recover_node()
        self.server_api(T+202,"PUT","",{"notify_offline":False})
        with patch.object(vt,"tg_send") as send:
            vt.flush_recovered()
            send.assert_not_called()
        self.server_api(T+203,"PUT","",{"notify_offline":True})
        self.recover_node()
        with patch.object(vt,"tg_send") as send:
            vt.set_notify(False)
            vt.flush_recovered()
            vt.set_notify(True)
            vt.flush_recovered()
            send.assert_not_called()

    def test_recovery_after_rename(self):
        self.recover_node()
        self.server_api(T+202,"PUT","",{"name":"renamed"})
        with patch.object(vt,"tg_send") as send:
            vt.flush_recovered()
            vt.flush_recovered()
            send.assert_called_once()
            self.assertIn("renamed 恢复上线",send.call_args.args[0])

    def test_delete_drops_pending_recovery_and_samples(self):
        self.recover_node()
        self.assertIn(1,vt.RECENT)
        self.assertIn(1,vt.LAST_REPORT)
        self.server_api(T+202,"DELETE","")
        with patch.object(vt,"tg_send") as send:
            vt.flush_recovered()
            send.assert_not_called()
        self.assertNotIn(1,vt.RECENT)
        self.assertNotIn(1,vt.LAST_REPORT)

    def test_long_status_messages_keep_all_nodes(self):
        """离线与恢复消息按完整节点拆分，含 emoji 的长名称也不被截断。"""
        names = [f"{n:03d}-" + "🐧"*60 for n in range(60)]
        tokens = [secrets.token_urlsafe(24) for _ in names]
        with vt.txn() as db:
            db.executemany("""INSERT INTO servers(name,token,created_at,last_seen,alive_state)
                              VALUES(?,?,?,?,'online')""", [(n,t,T,T) for n,t in zip(names,tokens)])
        with patch.object(vt,"tg_send") as send:
            vt.check_alive(T+200)
            offline = [call.args[0] for call in send.call_args_list]
            send.reset_mock()
            with patch.object(vt.time,"time",return_value=T+201):
                for token in tokens:
                    self.assertEqual(vt.handle_report(token,{})[0],200)
            vt.flush_recovered()
            online = [call.args[0] for call in send.call_args_list]
        for messages in (offline,online):
            self.assertGreater(len(messages),1)
            for i, text in enumerate(messages,1):
                self.assertLessEqual(len(text.encode("utf-16-le"))//2,4096)
                self.assertIn(f"（{i}/{len(messages)}）",text)
            actual = [line.split("（",1)[0][2:] for msg in messages for line in msg.splitlines()[1:]]
            self.assertCountEqual(actual,names)

    def test_recovery_delayed_past_offline_threshold(self):
        """合并通知前检查线程休眠过久，不能同时通知恢复和离线。"""
        self.recover_node()
        with patch.object(vt, "tg_send") as send:
            vt.check_alive(T+402)
            self.assertEqual(send.call_count,1)
            self.assertIn("离线", send.call_args.args[0])
            vt.flush_recovered()
            self.assertEqual(send.call_count,1)

    def test_retry_refreshes_acknowledged_metadata(self):
        """流量满批丢确认后，Agent 会携带本次的静态信息和挂载表重试。"""
        rows = [[i,T+i-1,T+i,1,0] for i in range(1,129)]
        report = dict(stream="c"*32, samples=rows)
        self.report(T+128,128,**report,sys={"cpu":11,"disk":[100,50]})
        mounts = [["8:2","xfs","/dev/vdb","2f64617461",0,1000,300,670]]
        self.report(T+131,128,**report,sys={"cpu":33,"disk":[100,50],"mounts":mounts},
                    info={"os":"Debian"})
        view = self.summary(T+131)
        self.assertEqual(view["cycle"]["rx"],128)
        self.assertEqual(view["sys"]["disk_total"],1100)
        self.assertEqual(view["info"]["os"],"Debian")
        self.assertEqual(len(vt.RECENT[1]),1)
        with vt.txn() as db:
            self.assertEqual(tuple(db.execute("SELECT SUM(n), SUM(cpu_sum) FROM metrics_minute").fetchone()),(1,11))
        self.report(T+134,3,stream=report["stream"], samples=[[129,T+128,T+134,3,0]],
                    sys={"disk":[100,50],"mounts":"cached"})
        self.report(T+137,128,**report,sys={"mounts":[]},info={"os":"stale"})
        view = self.summary(T+137)
        self.assertEqual(view["sys"]["disk_total"],1100)
        self.assertEqual(view["info"]["os"],"Debian")

    def test_retry_interval(self):
        a = [1,T,T+3,12,0]
        self.batch(T+3, a)
        vt.set_intervals(3, 300)
        self.assertEqual(self.batch(T+10, a)["interval"], 300)
        vt.set_intervals(3, 60)
        self.assertTrue(self.summary(T+640)["online"])
        self.assertFalse(self.summary(T+641)["online"])
        self.assertEqual(self.summary(T+641)["cycle"]["rx"], 12)

    def test_duration_cutoff_across_month_and_reset(self):
        self.report(T-4000)
        # 结束时刻快一秒。有效的两段在裁剪后均止于月界，超长段按结束点入账。
        rows = [[i,T+1-d,T+1,d,0] for i,d in enumerate((3599,3600,3601),1)]
        self.batch(T, *rows)
        self.batch(T+1, *rows)
        view = self.summary(T+1)
        self.assertEqual((view["month"]["rx"], view["cycle"]["rx"]), (3601,3601))
        with vt.txn() as db:
            srv = db.execute("SELECT * FROM servers WHERE id=1").fetchone()
            cyc = vt.ensure_cycle(db,srv,T+4000)
            vt.close_cycle(db,cyc,"manual",T+4000)
            db.execute("UPDATE cycles SET end_ts=? WHERE id=?", (T+4000,cyc["id"]))
            vt.open_cycle(db,srv,T+4000)
        row = [4,T+400,T+4001,3601,0]
        self.batch(T+4000, row)
        self.batch(T+4001, row)
        self.assertEqual(self.summary(T+4001)["cycle"]["rx"], 3601)
        with vt.txn() as db:
            for table in ("cycles", "traffic_hourly"):
                self.assertEqual(db.execute(f"SELECT SUM(rx) FROM {table}").fetchone()[0],14401)

    def test_no_rate_and_real_zero(self):
        self.report(T,900,sys={"cpu":10})
        self.assertIsNone(self.summary(T)["rate_rx"])
        with vt.txn() as db:
            self.assertEqual(vt.network_trend(db,0,1,T)["points"], [])
            self.assertEqual(vt.network_trend(db,0,1,T)["cpu"], [[T,10,10]])
            for span in ("live","1h"):
                self.assertIsNone(vt.metrics_series(db,1,span,T)[0]["rx_rate"])
        self.report(T+3,0,sys={"cpu":10})
        self.assertEqual(self.summary(T+3)["rate_rx"],0)
        self.assertEqual(self.summary(T+3)["cycle"]["rx"],900)
        self.report(T+60,0,stream="a"*32,samples=[[1,T+60,T+60,0,0]],sys={"cpu":20})
        with vt.txn() as db:
            self.assertEqual(vt.network_trend(db,0,1,T+60)["points"], [[T,0,0]])
            self.assertEqual(vt.network_trend(db,0,1,T+60)["cpu"][-1], [T+60,20,20])
            self.assertIsNone(vt.metrics_series(db,1,"live",T+60)[-1]["rx_rate"])
            self.assertEqual(vt.metrics_series(db,1,"1h",T+60)[0]["rx_rate"],0)

    def add_targets(self, count=1):
        with vt.txn() as db:
            for tid in range(1,count+1):
                db.execute("INSERT INTO latency_tasks(name,host) VALUES(?,?)", (str(tid),f"t{tid}.invalid"))
                vt.set_task_servers(db,tid,[1])

    def test_card_latency_summary(self):
        """区分无目标、等待、部分丢包、全丢包、探测错误及数据陈旧。"""
        def read(now):
            status, rows = vt.Handler._server_result("GET", "/api/servers", {}, now, None)
            self.assertEqual(status, 200)
            return rows[0]["latency"]

        self.assertEqual(read(T), {"count": 0, "tasks": []})
        self.add_targets(4)
        with vt.txn() as db:
            db.execute("UPDATE latency_tasks SET sort=9 WHERE id=1")
        self.report(T)
        pending = read(T)
        self.assertEqual(pending["count"], 4)
        self.assertEqual([t["id"] for t in pending["tasks"]], [2, 3, 4])
        self.assertTrue(all(not t["points"] and t["last"] is None for t in pending["tasks"]))
        self.report(T+5, lat=[[2,5,5,10,1,12]])
        self.report(T+65, lat=[[2,5,4,20,1,25], [3,5,0,0,0,0], [4,0,-1,0,0,0]])
        ok, timeout, error = read(T+65)["tasks"]
        self.assertEqual((ok["last"], ok["last_loss"], ok["error"]), (20, 20, False))
        self.assertEqual([list(p) for p in ok["points"]], [[T,10,0], [T+60,20,20]])
        self.assertEqual((timeout["last"], timeout["last_loss"], timeout["error"]), (None, 100, False))
        self.assertEqual((error["last"], error["last_loss"], error["error"]), (None, None, True))
        self.report(T+360)
        for target in read(T+360)["tasks"]:
            self.assertEqual((target["last"], target["last_loss"], target["error"]), (None, None, False))

    def test_card_latency_matches_latest_detail_without_extending_freshness(self):
        """曲线只展示 15 分钟，过期摘要与默认详情的最近一小时对齐。"""
        self.add_targets(3)

        def read(now):
            self.report(now)  # 只有流量上报，节点仍在线
            rows = vt.Handler._server_result("GET", "/api/servers", {}, now, None)[1]
            return rows[0]["latency"]["tasks"]

        self.report(T+5, lat=[[tid,5,5,10,1,12] for tid in (1,2,3)])
        self.report(T+65, lat=[[1,5,4,24,1,25], [2,5,0,0,0,0], [3,0,-1,0,0,0]])
        latest = T + 60
        self.assertEqual(read(latest+180)[0]["last"], 24)
        for age in (181, 900, 901, 3600):
            now = latest + age
            targets = read(now)
            with vt.txn() as db:
                detail = vt.latency_series(db, 1, {}, now)["tasks"]
            self.assertEqual(len(targets), 3)
            self.assertEqual(len(detail), 3)
            for target, task in zip(targets, detail):
                with self.subTest(age=age, tid=target["id"]):
                    self.assertEqual(target["id"], task["id"])
                    self.assertEqual(bool(target["points"]), age <= 900)
                    self.assertEqual((target["last"], target["last_loss"], target["error"]), (None, None, False))
                    self.assertEqual(target["recent"]["age_min"], age // 60)
                    for field in ("last", "last_loss", "error"):
                        self.assertEqual(target["recent"][field], task["stats"][field])
        for task in read(latest+3601):
            self.assertFalse(task.get("recent"))
            self.assertTrue(task.get("has_history"))

    def test_card_latency_distinguishes_stale_zero_from_unmeasured_and_offline(self):
        self.add_targets(2)
        self.report(T+5, lat=[[1,5,5,0,0,0]])
        self.report(T+300)

        def cards(now):
            return vt.Handler._server_result("GET", "/api/servers", {}, now, None)[1][0]

        stale, pending = cards(T+300)["latency"]["tasks"]
        self.assertEqual(stale["recent"]["last"], 0)
        self.assertFalse(pending.get("recent"))
        self.assertFalse(pending.get("has_history"))
        offline = cards(T+1500)
        self.assertFalse(offline["online"])
        self.assertFalse(offline["latency"]["tasks"][0].get("recent"))
        self.report(T+1505, lat=[[1,5,5,12,0,12]])
        fresh = cards(T+1505)["latency"]["tasks"][0]
        self.assertEqual(fresh["last"], 12)
        self.assertFalse(fresh.get("recent"))

    def test_card_rate_history(self):
        """首页仅返回最近 16 次采样，下行在前、上行在后，离线时不冒充实时曲线。"""
        for i in range(20):
            self.report(T+3*i, rx=3*i, tx=6*i, sys={"cpu": 10})
        def history(now):
            return vt.Handler._server_result("GET", "/api/servers", {}, now, None)[1][0]["rate_history"]
        self.assertEqual([list(p) for p in history(T+60)], [[i,2*i] for i in range(4,20)])
        self.assertEqual(history(T+3600), [])

    def test_stamped_latency_out_of_order_and_retry(self):
        self.add_targets(2)
        ok = [1,5,5,20,1,25]
        a = dict(stream="c"*32,samples=[[1,T,T+3,100,0]])
        # 完全相同的流量批次也可能带新探测，支持同分钟内乱序补报。
        self.report(T+120,100,**a,lat=[ok+[T+59]])
        vt.init_db()
        results = [ok+[T+59],ok+[T+1],[2,5,5,20,1,25,T+59],[1,5,0,0,0,0,T+61]]
        self.report(T+121,100,**a,lat=results)
        backup = vt.export_backup()
        vt.restore_backup(backup)
        a["samples"].append([2,T+3,T+122,50,0])
        self.report(T+122,150,**a,lat=results + [ok+[T+500],ok+[T-31*86400],ok+["invalid"]])
        with vt.txn() as db:
            rows = db.execute("SELECT task_id,ts,sent,lost FROM latency_minute ORDER BY task_id,ts")
            self.assertEqual(list(map(tuple,rows)),[(1,T,10,0),(1,T+60,5,5),(2,T,5,0)])
        self.assertEqual(self.summary(T+122)["cycle"]["rx"],150)

    def test_latency_and_traffic_rollback_together(self):
        self.add_targets()
        data = dict(stream="a"*32,samples=[[1,T,T+3,10,0]],lat=[[1,5,5,20,1,25,T+2]])
        with patch.object(vt, "credit_traffic", side_effect=RuntimeError("failed write")):
            with self.assertRaises(RuntimeError):
                self.report(T+3,10,**data)
        with vt.txn() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM latency_minute").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM report_cursor").fetchone()[0],0)
        self.report(T+5,10,**data)
        self.report(T+6,10,**data)
        with vt.txn() as db:
            self.assertEqual(db.execute("SELECT SUM(sent) FROM latency_minute").fetchone()[0],5)
        self.assertEqual(self.summary(T+6)["cycle"]["rx"],10)

    def test_legacy_latency_retry_prefix(self):
        self.add_targets()
        ok, lost = [1,5,5,20,1,25], [1,5,0,0,0,0]
        a,b,c = [1,T,T+3,100,0],[2,T+3,T+63,150,0],[3,T+63,T+123,0,0]
        self.report(T+3,100,stream="c"*32,samples=[a],lat=[ok])
        vt.init_db()
        self.report(T+63,250,stream="c"*32,samples=[a,b],lat=[ok,lost])
        self.report(T+64,250,stream="c"*32,samples=[a,b],lat=[ok,lost])
        with vt.txn() as db:
            self.assertEqual(vt.latency_series(db,1,{},T+64)["tasks"][0]["stats"]["loss"],50)
        self.report(T+123,0,stream="c"*32,samples=[c],lat=[ok,lost])
        with vt.txn() as db:
            totals = db.execute("SELECT SUM(sent),SUM(lost) FROM latency_minute").fetchone()
            self.assertEqual(tuple(totals),(20,10))

    def test_latency_latest_minute(self):
        self.add_targets()
        self.report(T+5,lat=[[1,5,5,20,1,25]])
        self.report(T+65,lat=[[1,5,0,0,0,0]])
        self.report(T+125,lat=[[1,0,-1,0,0,0]])
        with vt.txn() as db:
            for span in ("1h","24h","30d"):
                def stats(now):
                    return vt.latency_series(db,1,{"range":[span]},now)["tasks"][0]["stats"]
                self.assertEqual(stats(T+5)["last"],20)
                s = stats(T+65)
                self.assertEqual((s["last"],s["last_loss"],s["loss"],s["error"]),(None,100,50,False))
                s = stats(T+125)
                self.assertEqual((s["last_loss"],s["loss"],s["error"]),(None,50,True))


if __name__ == "__main__":
    unittest.main(verbosity=2)

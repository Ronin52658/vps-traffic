"""在仓库根目录执行 python3 tests/test_enroll.py。只使用临时数据库和内存中的 HTTP 请求。"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from io import BytesIO
import json
import os
import sqlite3
from threading import Barrier
import unittest
from unittest.mock import patch

import test_panel
from test_panel import T, vt


class Request(vt.Handler):
    """执行真实路由、会话、CSRF、HTTPS 和响应编码，不监听端口。"""
    def __init__(self, path, body=None, *, method="POST", admin=False, csrf=False,
                 https=True, ip="192.0.2.1", revision="initial"):
        self.path = path
        self.client_address = ("127.0.0.1", 12345)
        raw = json.dumps(body or {}).encode()
        self.headers = {"Host": "panel.example", "Content-Length": str(len(raw)),
                        "Content-Type": "application/json", "X-Forwarded-For": ip,
                        "X-Forwarded-Proto": "https" if https else "http", "X-VT-Revision": revision}
        if admin:
            self.headers["Cookie"] = "vt_session=" + vt.make_session()
        if csrf:
            self.headers[vt.CSRF_HEADER] = "1"
        self.rfile, self.wfile = BytesIO(raw), BytesIO()
        self.response = {}
        self.route(method)
        self.data = self.wfile.getvalue().decode()

    def send_response(self, code):
        self.status = code

    def send_header(self, key, value):
        self.response[key] = value

    def end_headers(self):
        pass


def redeem(code, **kwargs):
    return Request("/api/enroll", {"code": code}, **kwargs)


class EnrollmentTests(unittest.TestCase):
    clean_test_files = staticmethod(test_panel.PanelTests.clean_test_files)

    def setUp(self):
        test_panel.PanelTests.setUp(self)
        globals_patch = patch.multiple(
            vt, PUBLIC_HOST="panel.example", TRUSTED_PROXIES=vt._parse_proxies("127.0.0.1"),
            INSTALL_BASE="https://get.example/vt", AGENT_PIN=dict(vt.AGENT_PIN, local_only=False),
            REPORT_INTERVAL=7)
        vt._ENROLL_ATTEMPTS.clear()
        globals_patch.start()
        self.addCleanup(globals_patch.stop)
        clock = patch.object(vt.time, "time", return_value=T)
        self.now = clock.start()
        self.addCleanup(clock.stop)

    def issue(self, sid=1):
        result = Request(f"/api/servers/{sid}/enroll", admin=True, csrf=True)
        self.assertEqual(result.status, 200, result.data)
        self.assertEqual(result.response["Cache-Control"], "no-store")
        obj = json.loads(result.data)
        self.assertEqual(obj["expires_in"], 600)
        self.assertRegex(obj["code"], r"^[A-Za-z0-9_-]{22}$")
        self.assertNotIn(self.token, result.data)
        return obj["code"]

    def reuse(self, code):
        return Request("/api/servers/1/enroll", {"reuse_code": code}, admin=True, csrf=True)

    def test_copy_reuses_code_without_extending_expiration(self):
        initial = self.reuse("")
        self.assertEqual(initial.status, 200)
        code = json.loads(initial.data)["code"]
        for elapsed in (1, 300, 599):
            self.now.return_value = T + elapsed
            result = self.reuse(code)
            self.assertEqual(result.status, 200)
            self.assertEqual(json.loads(result.data), {"code": code, "expires_in": 600 - elapsed})
        self.now.return_value = T + 600
        expired = self.reuse(code)
        self.assertEqual(expired.status, 200)
        renewal = json.loads(expired.data)
        self.assertEqual(renewal["expires_in"], 600)
        self.assertNotEqual(renewal["code"], code)
        self.assertEqual(redeem(code).status, 403)
        self.assertEqual(redeem(renewal["code"]).status, 200)
        consumed = self.reuse(renewal["code"])
        self.assertEqual(consumed.status, 200)
        replacement = json.loads(consumed.data)["code"]
        self.assertNotEqual(replacement, renewal["code"])
        self.assertEqual(redeem(renewal["code"]).status, 403)
        self.assertEqual(redeem(replacement).status, 200)

    def test_copy_after_clock_rollback_replaces_future_code(self):
        code = self.issue()
        self.now.return_value = T - 3600
        result = self.reuse(code)
        self.assertEqual(result.status, 200)
        replacement = json.loads(result.data)
        self.assertEqual(replacement["expires_in"], 600)
        self.assertNotEqual(replacement["code"], code)
        self.assertEqual(redeem(replacement["code"]).status, 200)
        self.now.return_value = T
        self.assertEqual(redeem(code).status, 403)

    def test_invalid_enrollment_cannot_revive_after_clock_correction(self):
        for invalid_time in (T - 3600, T + 600):
            with self.subTest(invalid_time=invalid_time):
                self.now.return_value = T
                code = self.issue()
                self.now.return_value = invalid_time
                self.assertEqual(redeem(code).status, 403)
                self.now.return_value = T + 585
                self.assertEqual(redeem(code).status, 403)

    def test_copy_never_replaces_another_windows_active_code(self):
        first = self.issue()
        current = self.issue()
        for candidate in ("", first):
            result = self.reuse(candidate)
            self.assertEqual(result.status, 409)
            self.assertEqual(json.loads(result.data), {
                "error": "已有其他有效注册码，请确认后再重新生成。", "enrollment_conflict": True})
        self.assertEqual(redeem(current).status, 200)

    def test_invalid_reuse_code_does_not_issue_or_replace(self):
        code = self.issue()
        for malformed in (None, False, 0, [], {}, " ", "a"*21, "a"*23, "a"*21+";", code+"\n"):
            with self.subTest(malformed=malformed):
                self.assertEqual(self.reuse(malformed).status, 400)
        self.assertEqual(redeem(code).status, 200)

    def test_simultaneous_first_copy_has_one_winner(self):
        barrier = Barrier(3, timeout=10)

        def copy(_):
            barrier.wait()
            return self.reuse("")

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(copy, range(3)))
        self.assertEqual(sorted(r.status for r in results), [200, 409, 409])
        code = next(json.loads(r.data)["code"] for r in results if r.status == 200)
        self.assertEqual(redeem(code).status, 200)

    def test_install_base(self):
        meta = Request("/api/meta", method="GET", admin=True)
        self.assertEqual(json.loads(meta.data)["install_base"], vt.INSTALL_BASE)
        for base in ("", "http://get.example", "https://get.example/vt;id",
                     "https://get.example/$(id)", "https://a@b", "https://get.example/?a=1"):
            with self.subTest(base=base), patch.dict(os.environ, VT_INSTALL_BASE=base):
                self.assertFalse(vt._load_install_base())
        with patch.dict(os.environ, VT_INSTALL_BASE=vt.INSTALL_BASE + "/"):
            self.assertEqual(vt._load_install_base(), vt.INSTALL_BASE)
            with patch.dict(vt.AGENT_PIN, local_only=True):
                self.assertFalse(vt._load_install_base())
        with patch.object(vt, "INSTALL_BASE", ""):
            self.assertEqual(Request("/api/servers/1/enroll", admin=True, csrf=True).status, 404)
            self.assertEqual(redeem("x"*22).status, 404)

    def test_issue_requires_session_csrf_revision_and_https(self):
        path = "/api/servers/1/enroll"
        self.assertEqual(Request(path, csrf=True).status, 401)
        self.assertEqual(Request(path, admin=True).status, 403)
        self.assertEqual(Request(path, admin=True, csrf=True, revision="stale").status, 409)
        code = self.issue()
        with patch.object(vt, "REQUIRE_HTTPS", False):
            self.assertEqual(Request(path, admin=True, csrf=True, https=False).status, 403)
            self.assertEqual(redeem(code, https=False).status, 403)
        self.assertNotEqual(redeem(code, method="GET").status, 200)
        self.assertEqual(redeem(code).status, 200)

    def test_reissue_is_scoped_to_one_server(self):
        other = Request("/api/servers", {"name": "other"}, admin=True, csrf=True)
        node = json.loads(other.data)
        first, independent, second = self.issue(), self.issue(node["id"]), self.issue()
        self.assertNotEqual(first, second)
        self.assertEqual(redeem(first).status, 403)
        self.assertEqual(redeem(independent).data.split()[0], node["token"])
        r = redeem(second)
        self.assertEqual(r.status, 200)
        self.assertTrue(r.response["Content-Type"].startswith("text/plain"))
        self.assertEqual(r.response["Cache-Control"], "no-store")
        self.assertEqual(r.data, f"{self.token} 7 {vt.AGENT_PIN['commit']} {vt.AGENT_PIN['install_sha256']}\n")
        self.assertEqual(redeem(second).status, 403)

    def test_only_one_concurrent_exchange_succeeds(self):
        code, barrier = self.issue(), Barrier(6, timeout=10)
        def exchange(_):
            barrier.wait()
            return redeem(code).status
        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(sorted(pool.map(exchange, range(6))), [200] + [403]*5)

    def test_wrong_install_version_does_not_consume_code(self):
        code = self.issue()
        version = {key: vt.AGENT_PIN[key] for key in ("commit", "install_sha256")}
        for fields in ({"commit": version["commit"]}, {"install_sha256": version["install_sha256"]},
                       dict(version, commit="invalid"), dict(version, install_sha256="invalid"),
                       {"commit": None, "install_sha256": None}):
            with self.subTest(fields=fields):
                r = Request("/api/enroll", {"code": code, **fields})
                self.assertEqual(r.status, 409)
                self.assertNotIn(self.token, r.data)
        self.assertEqual(Request("/api/enroll", {"code": code, **version}).status, 200)
        self.assertEqual(redeem(code).status, 403)

    def test_expiration_rotation_and_deletion(self):
        code = self.issue()
        self.now.return_value += 600
        self.assertEqual(redeem(code).status, 403)
        code = self.issue()
        self.assertEqual(Request("/api/servers/1/token", admin=True, csrf=True).status, 200)
        self.assertEqual(redeem(code).status, 403)
        code = self.issue()
        self.assertEqual(Request("/api/servers/1", method="DELETE", admin=True, csrf=True).status, 200)
        self.assertEqual(redeem(code).status, 403)

    def test_restore_never_reactivates_codes(self):
        before = self.issue()
        digest = hashlib.sha256(before.encode()).digest()
        with vt.txn() as db:
            self.assertEqual(db.execute("SELECT digest FROM enrollments").fetchone()[0], digest)
        backup = vt.export_backup()
        db = sqlite3.connect(backup)
        try:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM enrollments").fetchone()[0], 0)
            # 模拟旧备份仍含未过期的注册记录，还原不能重新激活它。
            db.execute("INSERT INTO enrollments(server_id,digest,expires) VALUES(1,?,?)", (digest, T + 600))
            db.commit()
        finally:
            db.close()
        self.assertEqual(redeem(before).status, 200)
        after = self.issue()
        vt.restore_backup(backup)
        for code in (before, after):
            self.assertEqual(redeem(code).status, 403)

    def test_rate_limit_is_scoped_by_ip(self):
        code = self.issue()
        for _ in range(20):
            self.assertEqual(redeem("x"*22).status, 403)
        self.assertEqual(redeem(code).status, 429)
        self.assertEqual(redeem(code, ip="192.0.2.2").status, 200)
        with patch.object(vt.time, "monotonic", return_value=vt.time.monotonic() + 61):
            self.assertEqual(redeem(self.issue()).status, 200)


if __name__ == "__main__":
    unittest.main()

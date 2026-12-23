"""Offline regression tests for edits, DB replacement and Agent probe queues."""
import unittest
from unittest.mock import patch

import test_panel
from test_panel import T, vt


class Request:
    """Run the management router with a local request body, without opening a socket."""
    api = vt.Handler.api
    api_groups = vt.Handler.api_groups
    api_latency = vt.Handler.api_latency
    notify_meta = vt.Handler.notify_meta

    def __init__(self, path, revision=None, body=None):
        self.path = path
        self.headers = {} if revision is None else {"X-VT-Revision": revision}
        self.body = body

    def transport_ok(self):
        return None

    def forwarded_https(self):
        return True

    def csrf_ok(self):
        return True

    def authed(self):
        return True

    def base_url(self):
        return "https://example.invalid"

    def read_json(self):
        return self.body

    def send_json(self, code, body):
        return code, body

    def run(self, method):
        with patch.object(vt.time, "time", return_value=T):
            return vt.Handler.route(self, method)


class RestoreTests(unittest.TestCase):
    setUp = test_panel.PanelTests.setUp
    clean_test_files = staticmethod(test_panel.PanelTests.clean_test_files)
    report = test_panel.PanelTests.report
    summary = test_panel.PanelTests.summary

    def revision(self):
        return Request("/api/meta").run("GET")[1]["db_revision"]

    def probe(self, host):
        return vt.Handler._latency_result("POST", "/api/latency", T,
                                          {"host": host, "servers": [1]})[1]["id"]

    def test_stale_tab_after_restore(self):
        old = self.revision()
        snapshot = vt.export_backup()
        edit = Request("/api/servers/1", old, {"name": "previous"})
        self.assertEqual(edit.run("PUT")[0], 200)
        vt.restore_backup(snapshot)
        new = self.revision()
        self.assertNotEqual(old, new)
        self.assertEqual(edit.run("PUT")[0], 409)
        self.assertEqual(Request("/api/servers/1").run("DELETE")[0], 409)
        self.assertEqual(self.summary(T)["name"], "sample")
        vt.init_db()
        self.assertEqual(new, self.revision())
        self.assertEqual(Request("/api/servers/1", new, {"name": "current"}).run("PUT")[0], 200)
        self.assertEqual(self.summary(T)["name"], "current")
        # A second restore that started uploading before the first completed is also stale.
        key = vt.WRITE_REVISION.set(old)
        try:
            with self.assertRaises(vt.StaleRevision):
                vt.restore_backup(snapshot)
        finally:
            vt.WRITE_REVISION.reset(key)
        self.assertEqual(new, self.revision())

    def test_renaming_preserves_members_and_empty_list_clears(self):
        rev = self.revision()
        for path, fields in (("/api/groups", {}), ("/api/latency", {"host": "a.invalid"})):
            body = dict(fields, name="one", servers=[1])
            item = Request(path, rev, body).run("POST")[1]["id"]
            edit = Request(f"{path}/{item}", rev, dict(fields, name="two"))
            self.assertEqual(edit.run("PUT")[0], 200)
            def members():
                data = Request(path).run("GET")[1]
                return (data if not fields else data["tasks"])[0]["servers"]
            self.assertEqual(members(), [1])
            if fields:
                edit.body["host"] = "b.invalid"
                updated = edit.run("PUT")[1]["id"]
                self.assertNotEqual(item, updated)
                self.assertEqual(members(), [1])
                edit.path = f"{path}/{updated}"
            edit.body["servers"] = []
            self.assertEqual(edit.run("PUT")[0], 200)
            self.assertEqual(members(), [])

    def test_old_results_do_not_reach_new_target(self):
        snapshot = vt.export_backup()
        old = self.probe("old.invalid")
        vt.restore_backup(snapshot)
        new = self.probe("new.invalid")
        self.assertNotEqual(old, new)
        self.report(T+40, lat=[[old,5,5,87.5,0,88,T+30], [old,5,5,87.5,0,88]])
        with vt.txn() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM latency_minute").fetchone()[0], 0)
        self.report(T+60, lat=[[new,5,5,10,0,10,T+55]])
        with vt.txn() as db:
            self.assertEqual(vt.latency_series(db,1,{},T+60)["tasks"][0]["stats"]["last"], 10)

    def test_conflicting_target_preserves_restored_history(self):
        old = self.probe("snapshot.invalid")
        self.report(T+20, lat=[[old,5,5,10,0,10,T+15]])
        snapshot = vt.export_backup()
        with vt.txn() as db:
            db.execute("UPDATE latency_tasks SET host='other.invalid' WHERE id=?", (old,))
        vt.restore_backup(snapshot)
        self.report(T+80, lat=[[old,5,5,91,0,91,T+77]])
        with vt.txn() as db:
            task = vt.latency_series(db,1,{},T+80)["tasks"][0]
            self.assertNotEqual(task["id"], old)
            self.assertEqual(task["host"], "snapshot.invalid")
            self.assertEqual(task["stats"]["last"], 10)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_scoped_address_does_not_cancel_other_targets(self):
        self.probe("a.invalid")
        with self.assertRaisesRegex(ValueError, "IPv6"):
            self.probe("fe80::1%eth0")
        with vt.txn() as db:
            db.execute("INSERT INTO latency_tasks(name,host) VALUES('legacy','fe80::1%eth0')")
            vt.set_task_servers(db,2,[1])
        vt.restore_backup(vt.export_backup())
        self.assertEqual(self.report(T)["probes"], "1,icmp,a.invalid,0,60")


if __name__ == "__main__":
    unittest.main(verbosity=2)

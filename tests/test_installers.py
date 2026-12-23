"""提取安装器逻辑，使用临时服务文件并模拟 systemd，不接触系统配置。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import secrets
import tempfile
import unittest

SHELL = [os.environ["BUSYBOX"], "sh"] if os.getenv("BUSYBOX") else ["sh"]
PANEL = Path("install_panel.sh").read_text(encoding="utf8")
AGENT = Path("install.sh").read_text(encoding="utf8")
MOCK = r"""
set -e
systemctl() {
  case "$1" in
    daemon-reload|enable) return 0 ;;
    restart) return "$RESTART_RC" ;;
    is-active) echo "$STATUS"; [ "$STATUS" = active ] ;;
    *) exit 90 ;;
  esac
}
sleep() { :; }
journalctl() { echo "MOCK journal: $*"; return 1; }
"""

def run_shell(commands, **env):
    result = subprocess.run(SHELL, input=commands.encode("utf8"), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, timeout=10, env=dict(os.environ, **env))
    return result.returncode, result.stdout.decode("utf8", "replace")


class InstallerTests(unittest.TestCase):
    def launch(self, source, state="active", restart=0):
        tail = source[source.rindex("\nsystemctl daemon-reload\n"):]
        return run_shell(MOCK + tail, STATUS=state, RESTART_RC=str(restart), PASSWORD="")

    def test_start_success(self):
        for script in (PANEL, AGENT):
            status, log = self.launch(script)
            self.assertEqual(status, 0, log)
            self.assertIn("active", log)
            self.assertNotIn("MOCK journal", log)

    def test_failed_start_is_an_error_with_diagnostics(self):
        for script, unit in [(PANEL, "vps-traffic-panel"), (AGENT, "vps-traffic-agent")]:
            for state, restart in [("failed", 0), ("activating", 0), ("inactive", 1)]:
                with self.subTest(unit=unit, state=state):
                    status, log = self.launch(script, state, restart)
                    self.assertNotEqual(status, 0, log)
                    self.assertIn("MOCK journal: -u " + unit, log)
                    self.assertNotIn("完成，状态", log)

    def panel_args(self, **changes):
        block = PANEL[PANEL.index("PORT=${PORT:-8080}"):PANEL.index("# 专用系统用户")]
        params = dict(DOMAIN="traffic.test", PORT="8080", LISTEN="127.0.0.1", TZNAME="UTC", PASSWORD="",
                      PROXIES="127.0.0.1,::1,172.16.0.0/12", CF="off", PY=Path(sys.executable).as_posix())
        params.update(changes)
        return run_shell('set -e\npython3() { "$PY" "$@"; }\n' + block, **params)

    def test_valid_panel_settings(self):
        for addr in ("0.0.0.0", "::", "::1"):
            status, log = self.panel_args(LISTEN=addr, PORT="65535", DOMAIN="traffic.test:8443")
            self.assertEqual(status, 0, log)

    def install_site(self, *steps, old_unit=None, **overrides):
        # 在同一路径反复运行参数解析、读取旧配置和生成服务文件三段，验证设置能跨升级保留。
        src = Path(tempfile.gettempdir()) / ("vt-install-site-" + secrets.token_hex(8))
        src.mkdir(mode=0o755 if os.name == "nt" else 0o700)
        self.addCleanup(shutil.rmtree, src)
        for filename in ("server.py", "vps-traffic-panel.service"):
            shutil.copyfile(filename, src / filename)
        pin = json.loads(Path("agent_pin.json").read_text(encoding="utf8"))
        pin.update(repo="Ronin52658/vps-traffic", local_only=False)
        pin.update(overrides)
        (src / "agent_pin.json").write_text(json.dumps(pin), encoding="utf8")
        unit = src / "installed.service"
        if old_unit is not None:
            unit.write_text(old_unit, encoding="utf8")
        parser = PANEL[PANEL.index("set -e\n"):PANEL.index('[ "$(id -u)"')]
        settings = PANEL[PANEL.index("# 升级时沿用原来的端口"):PANEL.index("PORT=${PORT:-8080}")]
        render = PANEL[PANEL.index("# systemd 服务：按模板生成"):PANEL.index('chmod 644 "$SVC"')]
        script = ('python3() { "$PY" "$@"; }\n'
                  'unset VT_AGENT_REPO VT_AGENT_COMMIT VT_AGENT_INSTALL_SHA256 VT_INSTALL_BASE\n'
                  'set --\nif [ -n "$SITE" ]; then set -- --install-base "$SITE"; fi\n'
                  + parser + settings + render)
        for value, expected in steps:
            with self.subTest(value=value, expected=expected, pin=overrides):
                rc, log = run_shell(script, PY=Path(sys.executable).as_posix(),
                                    SRC=src.as_posix(), SVC=unit.as_posix(), SITE=value)
                if expected is None:
                    self.assertNotEqual(rc, 0, log)
                    self.assertFalse(unit.exists())
                    continue
                self.assertEqual(rc, 0, log)
                self.assertIn("Environment=VT_INSTALL_BASE=" + expected,
                              unit.read_text(encoding="utf8").splitlines())

    def test_install_site_defaults_and_upgrade(self):
        pages = "https://ronin52658.github.io/vps-traffic"
        self.install_site(("", pages), ("", pages))
        for previous in ("[Service]\n", "[Service]\nEnvironment=VT_INSTALL_BASE=\n"):
            self.install_site(("", pages), old_unit=previous)

    def test_install_site_validation(self):
        custom = "https://get.example.org/vt"
        self.install_site((custom + "/", custom), ("", custom), ("off", "off"),
                          ("", "off"), (custom, custom))
        self.install_site(("http://get.example.org", None), ("https://get.example.org/&", None))

    def test_no_automatic_pages_for_unpublished_or_different_agent(self):
        for pin in (dict(local_only=True), dict(repo="someone/other"), dict(commit="invalid"),
                    dict(agent_sha256="")):
            self.install_site(("", ""), **pin)
        previous = "[Service]\nEnvironment=VT_INSTALL_BASE=https://ronin52658.github.io/vps-traffic\n"
        self.install_site(("", ""), old_unit=previous, local_only=True)

    def test_invalid_settings_stop_before_install(self):
        for key, value in [("PORT","0"), ("PORT","65536"), ("DOMAIN","traffic.test:99999"),
                           ("DOMAIN",".."), ("DOMAIN","-bad.example"), ("DOMAIN","api..test"),
                           ("DOMAIN","a"*64 + ".example"), ("DOMAIN",".example.com"),
                           ("LISTEN","123.456.789.1"), ("PROXIES","10.0.0.0/72"),
                           ("TZNAME","Wrong/Timezone"), ("PASSWORD","abc1234"), ("PASSWORD","12345678\nx")]:
            with self.subTest(key=key, value=value):
                status, log = self.panel_args(**{key:value})
                self.assertNotEqual(status, 0, log)

    def test_password_prompt_restores_echo_on_eof(self):
        parser = PANEL[PANEL.index("set -e\n"):PANEL.index('[ "$(id -u)"')]
        block = 'stty() { echo "stty $1"; }\nset -- --ask-password\n{\n' + parser + '} < /dev/null\n'
        status, log = run_shell(block)
        self.assertNotEqual(status, 0, log)
        self.assertIn("stty -echo", log)
        self.assertIn("stty echo", log)

    def test_agent_interval(self):
        block = AGENT[AGENT.index("printf '%s' \"$INTERVAL\""):AGENT.index('if [ -n "$AGENT_FILE" ]')]
        for val in ("0","1","300","301","999"):
            status, log = run_shell("set -e\n"+block, INTERVAL=val)
            self.assertEqual(status == 0, 1 <= int(val) <= 300, (val,log))

    def test_old_panel_migration_stops_before_moving_live_database(self):
        base = Path(tempfile.gettempdir()) / ("vt-panel-move-" + secrets.token_hex(8))
        base.mkdir(mode=0o755 if os.name == "nt" else 0o700)
        self.addCleanup(base.rmdir)
        for folder in (base / "old", base / "data"):
            folder.mkdir(mode=0o755)
            self.addCleanup(folder.rmdir)
        old, data = base / "old", base / "data"
        for name in ("traffic.db", "traffic.db-wal"):
            (old / name).write_bytes(b"fixture")
            self.addCleanup((old / name).unlink, missing_ok=True)
            self.addCleanup((data / name).unlink, missing_ok=True)
        block = PANEL[PANEL.index("# 旧版数据库在"):PANEL.index('chown -R "$USR:$USR"')]
        script = 'set -e\nsystemctl() { echo "CALL $*"; return "$STOP_RC"; }\n' + block
        env = dict(DIR=old.as_posix(), DATA=data.as_posix(), SVC=(old / "traffic.db").as_posix())
        status, log = run_shell(script, STOP_RC="1", **env)
        self.assertNotEqual(status, 0, log)
        self.assertIn("CALL stop vps-traffic-panel", log)
        self.assertEqual(list(data.iterdir()), [])
        self.assertEqual((old / "traffic.db").read_bytes(), b"fixture")
        status, log = run_shell(script, STOP_RC="0", **env)
        self.assertEqual(status, 0, log)
        self.assertEqual((data / "traffic.db-wal").read_bytes(), b"fixture")
        self.assertEqual((data / "traffic.db").read_bytes(), b"fixture")
        # 如果再次出现同名旧库，不覆盖现有库或上次的归档。
        for contents in (b"legacy1", b"legacy2"):
            (old / "traffic.db").write_bytes(contents)
            previous = set(data.glob("legacy-*"))
            status, log = run_shell(script, STOP_RC="0", **env)
            self.assertEqual(status, 0, log)
            archive, = set(data.glob("legacy-*")) - previous
            self.addCleanup(archive.rmdir)
            self.addCleanup((archive / "traffic.db").unlink)
            self.assertEqual((archive / "traffic.db").read_bytes(), contents)
            self.assertEqual((data / "traffic.db").read_bytes(), b"fixture")

    def test_upgrade_preserves_legacy_queue(self):
        # 只运行升级前检查，所有目录都在临时夹具内，拦截删除和服务操作。
        base = Path(tempfile.gettempdir()) / ("vt-legacy-" + secrets.token_hex(8))
        base.mkdir(mode=0o755 if os.name == "nt" else 0o700)
        self.addCleanup(base.rmdir)
        for folder in (base / "vps-traffic", base / "private"):
            folder.mkdir(mode=0o755)
            self.addCleanup(folder.rmdir)
        legacy = base / "vps-traffic" / "state"
        legacy.write_bytes(b"pending bytes")
        self.addCleanup(legacy.unlink)
        start = AGENT.index("\n", AGENT.index('echo "agent.sh 校验通过'))
        check = AGENT[start:AGENT.index("mkdir -p /etc/vps-traffic", start)]
        script = 'set -e\nrm() { exit 79; }\nsystemctl() { exit 80; }\n' + check.replace("/var/lib/", '"$BASE"/')
        status, log = run_shell(script, BASE=base.as_posix())
        self.assertEqual(status, 0, log)
        private = base / "private" / "vps-traffic"
        private.mkdir(mode=0o755)
        self.addCleanup(private.rmdir)
        status, log = run_shell(script, BASE=base.as_posix())
        self.assertEqual(status, 1, log)
        self.assertIn("同时存在", log)
        self.assertEqual(legacy.read_bytes(), b"pending bytes")


if __name__ == "__main__":
    unittest.main(verbosity=2)

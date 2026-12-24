"""生成真实静态安装站，用模拟的 HTTPS 和安装入口测试引导脚本，不操作系统服务。"""
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest

SHELL = [os.environ["BUSYBOX"], "sh"] if os.getenv("BUSYBOX") else ["sh"]
BASE = "https://get.example.test/vt"
PIN = json.loads(Path("agent_pin.json").read_text(encoding="utf8"))
MOCK = r'''
exec 3>&2
id() { echo 0; }
stty() {
  case "$1" in
    -g) echo saved ;;
    -echo|saved) echo "TTY $1" >&2 ;;
    *) exit 81 ;;
  esac
}
systemctl() {
  [ "$*" = "is-active --quiet vps-traffic-agent" ] || exit 88
  echo ACTIVE
  [ "$MODE" != stopped ]
}
curl() { [ "$VT_DOWNLOADER" != wget ] || exit 91; request "$@"; }
wget() { request "$@"; }
request() {
  out='' body=''
  while [ "$#" -gt 0 ]; do
    case "$1" in
      -o|-O) shift; out=$1 ;;
      --data-binary) shift; body=${1#@} ;;
      --post-file=*) body=${1#*=} ;;
      https://*) url=$1 ;;
    esac
    shift
  done
  echo "GET $url" >&3
  case "$url" in
    https://panel.test:8443/api/enroll)
      [ "$(cat "$body")" = "$(printf '{"code":"0123456789abcdefghij_-","commit":"%s","install_sha256":"%s"}' "$REF" "$SHA")" ] || exit 82
      if [ "$MODE" = conflict ]; then
        echo '  HTTP/1.1 409 Conflict' >&2
        echo 409; return 8
      fi
      if [ "$MODE" = refused ]; then return 22; fi
      if [ "$MODE" = mismatch ]; then REF=wrong; fi
      echo "PRIVATE_agent_token_123 7 $REF $SHA" > "$out"
      echo 200; return 0 ;;
    */install.sh|*/agent.sh|*/panel-*.tar.gz) [ -z "$body" ] || exit 89 ;;
    *) exit 80 ;;
  esac
  case "$MODE:$url" in
    corrupt:*|fallback:https://get.*) echo broken > "$out"; return 0 ;;
    fallback:https://raw.*) return 6 ;;
    switch:https://gh-proxy.com/*) echo broken > "$out"; return 0 ;;
    switch:https://ghproxy.net/*/agent.sh) return 6 ;;
    switch:https://raw.*) return 28 ;;
    badagent:*/agent.sh) echo broken > "$out"; return 0 ;;
  esac
  cp "$SITE/${url##*/}" "$out"
}
sh() {
  if [ "$1" = "$d/install.sh" ]; then
    [ "$#" -eq 4 ] && [ "$2" = --agent-file ] && [ "$4" = --upgrade ] || exit 87
    cmp "$1" install.sh && cmp "$3" agent.sh || exit 85
    echo UPGRADE
    return "$RC"
  fi
  [ -s "$1" ] && [ -f "$d/icons/favicon.svg" ] && [ -s "$d/server.py" ] || exit 83
  cmp "$d/install_panel.sh" install_panel.sh || exit 84
  shift; echo "PANEL $*"
}
probe_agent() {
  cmp "$d/install.sh" install.sh && cmp "$2" agent.sh || exit 85
  [ "$3" = --server ] && [ "$4" = https://panel.test:8443 ] &&
    [ "$5" = --token ] && [ "$6" = PRIVATE_agent_token_123 ] &&
    [ "$7" = --interval ] && [ "$8" = 7 ] || exit 86
  if [ -n "$EXPECTED_IFACE" ]; then
    [ "$#" -eq 10 ] && [ "$9" = --iface ] && [ "${10}" = "$EXPECTED_IFACE" ] || exit 92
  else
    [ "$#" -eq 8 ] || exit 93
  fi
  echo AGENT
  return "$RC"
}
'''


class BootstrapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = Path(tempfile.gettempdir()) / ("vt-site-" + secrets.token_hex(8))
        cls.folder.mkdir(mode=0o755 if os.name == "nt" else 0o700)
        cls.addClassCleanup(shutil.rmtree, cls.folder)
        cls.site = cls.folder / "public"
        cls.tmp = cls.folder / "tmp"
        cls.tmp.mkdir(mode=0o755)
        subprocess.run([sys.executable, "tools/build_install_site.py", BASE, "--out", str(cls.site)], check=True)

    def simulate(self, entry, mode="ok", wget=False, rc=0, pairing=None, config=None, iface=""):
        source = (self.site / entry).read_text(encoding="utf8")
        self.assertNotIn("@@", source)
        if entry in ("a", "ma"):
            self.assertIn('. "$d/install.sh"', source)
            source = source.replace('. "$d/install.sh"', 'probe_agent "$@"')
            source = source.replace("/etc/vps-traffic/agent.conf", '"$TEST_CONF"')
            source = source.replace("/sys/class/net/", "$TEST_NET/")
            conf = self.folder / "agent.conf"
            if config is None:
                conf.unlink(missing_ok=True)
            else:
                conf.write_bytes(config.encode())
            args = "panel.test:8443 0123456789abcdefghij_-"
            if pairing is not None:
                (self.folder / "tty").write_bytes(pairing.encode())
                source = source.replace("/dev/tty", '"$TTY"')
                args = ""
        elif entry in ("u", "mu"):
            self.assertNotIn("/api/enroll", source)
            self.assertNotIn("--token", source)
            conf = "no-such-conf" if mode == "uninstalled" else "agent_pin.json"
            current = mode in ("current", "stopped", "force")
            source = source.replace("/etc/vps-traffic/agent.conf", conf)
            source = source.replace("/opt/vps-traffic/agent.sh", "agent.sh" if current else "old-agent")
            args = ""
        else:
            service = self.folder / "test.service"
            service.write_text("Environment=VT_INSTALL_BASE=off\n" if mode == "disabled" else "", encoding="utf8")
            source = source.replace("/etc/systemd/system/vps-traffic-panel.service", '"$TEST_UNIT"')
            args = "--domain panel.test --port 8888"
        script = MOCK + "\nset -- " + args + "\n" + source
        env = dict(os.environ, SITE=self.site.as_posix(), TMPDIR=self.tmp.as_posix(),
                   TEST_CONF=(self.folder / "agent.conf").as_posix(), EXPECTED_IFACE=iface,
                   TEST_NET=(self.folder / "net").as_posix(),
                   TTY=(self.folder / "tty").as_posix(), FORCE="1" if mode == "force" else "0",
                   TEST_UNIT=(self.folder / "test.service").as_posix(), VT_DOWNLOADER="wget" if wget else "",
                   MODE=mode, RC=str(rc), REF=PIN["commit"], SHA=PIN["install_sha256"])
        p = subprocess.run(SHELL, input=script.encode(), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, env=env, timeout=15)
        log = p.stdout.decode("utf8", "replace")
        self.assertEqual(list(self.tmp.iterdir()), [], log)
        self.assertNotIn("PRIVATE_agent_token", log)
        self.assertNotIn("0123456789abcdefghij_-", log)
        if mode in ("ok", "fallback", "switch", "current", "force", "disabled"):
            self.assertEqual(p.returncode, rc, log)
        else:
            self.assertNotEqual(p.returncode, 0, log)
            self.assertNotIn("AGENT", log)
            self.assertNotIn("PANEL", log)
            self.assertNotIn("UPGRADE", log)
        return log

    def test_homepage(self):
        page = (self.site / "index.html").read_text(encoding="utf8")
        self.assertNotIn("@@", page)
        for entry in ("p", "a", "u", "ma", "mu"):
            self.assertIn(f"curl -qfsSm30 {BASE}/{entry})", page)
            self.assertTrue((self.site / entry).read_bytes().startswith(b"#!/bin/sh\n"))

    def test_panel(self):
        for wget in (True, False):
            log = self.simulate("p", wget=wget)
            self.assertIn(f"PANEL --install-base {BASE} --domain panel.test --port 8888", log)
        self.simulate("p", "corrupt")
        self.assertIn("PANEL --domain panel.test --port 8888", self.simulate("p", "disabled"))

    def test_short_agent(self):
        for wget in (True, False):
            self.assertIn("AGENT", self.simulate("a", wget=wget))
            log = self.simulate("a", "fallback", wget=wget)
            self.assertIn("https://gh-proxy.com/", log)
            self.assertEqual(log.count("/api/enroll"), 1)
        self.simulate("a", rc=42)

    def test_repair_preserves_live_interface_for_same_panel_only(self):
        for name in ("eth7.42", "bad+name", "a"*16):
            device = self.folder / "net" / name
            device.mkdir(parents=True)
            (device / "ifindex").write_bytes(b"7\n")
        # 若引导脚本执行配置而非按键读取，下面的 exit 会阻止模拟安装。
        same = 'SERVER="https://panel.test:8443"\nTOKEN="old_token"\nINTERVAL=90\nexit 94\n'
        for entry in ("a", "ma"):
            for config, iface in [
                (None, ""),
                (same + 'IFACE="eth7.42"\n', "eth7.42"),
                ('SERVER="https://panel.test:8443/"\r\nIFACE="eth7.42"  \r\n', "eth7.42"),
                ("SERVER=https://PANEL.test:8443/\nIFACE=eth7.42\n", "eth7.42"),
                ('SERVER="https://other.test:8443"\nIFACE=eth7.42\n', ""),
                ('SERVER="https://panel.test"\nIFACE=eth7.42\n', ""),
                (same + "IFACE=eth9\n", ""),
                (same + "IFACE=bad+name\n", ""),
                (same + "IFACE=" + "a"*16 + "\n", ""),
                (same + "IFACE=auto\n", ""),
            ]:
                with self.subTest(entry=entry, config=config):
                    log = self.simulate(entry, config=config, iface=iface, wget=entry == "ma")
                    self.assertIn("AGENT", log)

    def test_fail_closed(self):
        for wget in (True, False):
            self.assertIn("版本不一致", self.simulate("a", "conflict", wget=wget))
        self.assertNotIn("/api/enroll", self.simulate("a", "corrupt"))
        self.simulate("a", "mismatch")
        self.simulate("a", "refused")

    def test_mirror_first_install_and_upgrade(self):
        raw = f"https://raw.githubusercontent.com/{PIN['repo']}/{PIN['commit']}"
        sources = ["https://gh-proxy.com/" + raw, "https://ghproxy.net/" + raw, raw, BASE]
        for entry, action in (("ma", "AGENT"), ("mu", "UPGRADE")):
            pairing = "panel.test:8443 0123456789abcdefghij_-\n" if entry == "ma" else None
            for wget in (False, True):
                with self.subTest(entry=entry, wget=wget):
                    log = self.simulate(entry, "switch", wget=wget, pairing=pairing)
                    # 第一个文件在第二个镜像校验成功。第二个文件从首选镜像重新开始，最终回退到安装站。
                    expected = [s + "/install.sh" for s in sources[:2]] + [s + "/agent.sh" for s in sources]
                    if pairing:
                        expected.append("https://panel.test:8443/api/enroll")
                    self.assertEqual([s[4:] for s in log.splitlines() if s.startswith("GET ")], expected)
                    self.assertEqual(log.count(action), 1)
            for failure in ("corrupt", "badagent"):
                log = self.simulate(entry, failure)
                self.assertNotIn("/api/enroll", log)
            self.assertEqual(self.simulate(entry, rc=42).count(action), 1)
        self.assertNotIn("GET ", self.simulate("mu", "current"))
        self.assertNotIn("GET ", self.simulate("mu", "uninstalled"))

    def test_interactive_pairing(self):
        for wget in (True, False):
            log = self.simulate("a", wget=wget, pairing="panel.test:8443 0123456789abcdefghij_-\n")
            self.assertIn("TTY -echo", log)
            self.assertIn("TTY saved", log)
            self.assertIn("AGENT", log)
        for invalid in ("", "host\n", "panel.test:8443 0123456789abcdefghij_- extra\n"):
            log = self.simulate("a", mode="invalid", pairing=invalid)
            self.assertIn("TTY saved", log)
            self.assertNotIn("GET ", log)

    def test_upgrade(self):
        for wget in (True, False):
            for mode in ("ok", "fallback", "force"):
                log = self.simulate("u", mode, wget=wget)
                self.assertEqual(log.count("UPGRADE"), 1)
                self.assertNotIn("/api/enroll", log)
        self.simulate("u", rc=42)
        self.simulate("u", "corrupt")
        for mode in ("current", "stopped", "uninstalled"):
            log = self.simulate("u", mode)
            self.assertNotIn("GET ", log)
            self.assertNotIn("UPGRADE", log)
            if mode != "uninstalled":
                self.assertIn("ACTIVE", log)


if __name__ == "__main__":
    unittest.main(verbosity=2)

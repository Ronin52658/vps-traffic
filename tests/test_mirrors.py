"""在仓库根目录执行 python3 tests/test_mirrors.py。模拟下载与安装，不联网、不操作系统服务。"""
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import unittest

SHELL = [os.environ["BUSYBOX"], "sh"] if os.getenv("BUSYBOX") else ["sh"]
PRIMARY = "https://gh-proxy.com/"
BACKUP = "https://ghproxy.net/"
PIN = json.loads(Path("agent_pin.json").read_text(encoding="utf8"))

# 从实际前端生成整段命令，使用假 Token。网络与安装在同一个 shell 中被替换为记录调用的函数。
GENERATOR = """
const html = require("node:fs").readFileSync("index.html", "utf8");
const src = html.slice(html.indexOf("const dlCmd ="),html.indexOf("function altInstallHtml("));
const META = {agent:{...require("./agent_pin.json"),local_only:false},base_url:"https://panel.example",interval:5};
const call = process.argv[2] === "direct" ? "installCmd(token)" : "mirrorCmd(token)";
process.stdout.write(require("node:vm").runInNewContext(src+call,{META,token:process.argv[1]||null}));
"""

def command(token="", method="mirror"):
    return subprocess.check_output(["node", "-e", GENERATOR, token, method], encoding="utf8")

MOCK = r'''
id() { echo 0; }
systemctl() {
  [ "$*" = "is-active --quiet vps-traffic-agent" ] || exit 78
  [ "$MODE" != stopped ]
}
sh() {
  if [ "$#" -eq 1 ]; then
    cmp "$1" update.sh || exit 77
    echo "EXEC update.sh"
    return "$INSTALL_RC"
  fi
  cmp "$1" install.sh || exit 77
  case "$2" in
    --ref) [ "$3" = "$COMMIT" ] || exit 77 ;;
    --agent-file) cmp "$3" agent.sh || exit 77 ;;
    *) exit 77 ;;
  esac
  shift 3
  echo "EXEC $*"
  return "$INSTALL_RC"
}
curl() { request "$@"; }
wget() { request "$@"; }
request() {
  while [ "$1" != -o ] && [ "$1" != -O ]; do shift; done
  out=$2 url=$3
  echo "GET $url"
  case "$url" in
    *agent_pin.json*)
      case "$PIN_MODE:$url" in
        fail:*) return 6 ;;
        api:https://raw.*) echo '<html>error</html>' > "$out"; return 0 ;;
      esac
      cp agent_pin.json "$out"
      return ;;
  esac
  case "$url" in
    https://gh-proxy.com/*) source=primary ;;
    https://ghproxy.net/*) source=backup ;;
    https://raw.githubusercontent.com/*) source=direct ;;
    *) return 6 ;;
  esac
  requested=${url##*/}
  case "$MODE:$source:$requested" in
    partial:*:update.sh) echo 'partial' > "$out"; return 4 ;;
    empty:*:update.sh) : > "$out"; return 0 ;;
    outage:*|split:primary:install.sh|update:direct:*|retry:primary:*) return 6 ;;
    split:backup:agent.sh) return 28 ;;
    badinstall:*:install.sh|split:primary:agent.sh|corrupt:*:agent.sh|update:primary:install.sh)
      echo '<html>error</html>' > "$out"; return 0 ;;
  esac
  cp "$requested" "$out"
}
'''

class MirrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.install = command("mock_token_for_test")
        cls.direct = command("mock_token_for_test", "direct")
        cls.upgrade = command()
        cls.update = Path("update.sh").read_text(encoding="utf8").replace(
            "/etc/vps-traffic/agent.conf", "agent_pin.json")

    def simulate(self, script, mode="ok", pin="ok", current=False, wget=False, rc=0, status=0, mirror=""):
        folder = Path(tempfile.gettempdir()) / ("vt-mirror-" + secrets.token_hex(10))
        folder.mkdir(mode=0o755 if os.name == "nt" else 0o700)
        self.addCleanup(folder.rmdir)
        env = dict(os.environ, TMPDIR=Path(folder).as_posix(), MIRROR=mirror, FORCE="0",
                   MODE=mode, PIN_MODE=pin, INSTALL_RC=str(rc), COMMIT=PIN["commit"])
        script = script.replace("/root/vps-traffic-install.sh", (folder / "install.sh").as_posix())
        script = script.replace("/opt/vps-traffic/agent.sh", "agent.sh" if current else "missing-agent")
        if wget:
            script = script.replace("command -v curl", "false")
        run = subprocess.run(SHELL, input=(MOCK+script+"\n").encode(), env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10)
        output = run.stdout.decode("utf8", "replace")
        self.assertEqual(run.returncode, status, output)
        self.assertEqual(list(Path(folder).iterdir()), [], output)
        self.assertNotIn("mock_token_for_test", "".join(s for s in output.splitlines() if s.startswith("GET ")))
        return output

    def test_direct_install(self):
        url = "https://raw.githubusercontent.com/" + PIN["repo"] + "/" + PIN["commit"] + "/install.sh"
        self.assertEqual(self.direct.count(url), 1)
        for wget in (False, True):
            with self.subTest(wget=wget):
                text = self.simulate(self.direct, wget=wget)
                self.assertIn("GET " + url, text)
                self.assertIn("EXEC --server https://panel.example --token mock_token_for_test --interval 5", text)
        for mode, status in (("outage", 6), ("badinstall", 1)):
            with self.subTest(mode=mode):
                self.assertNotIn("EXEC ", self.simulate(self.direct, mode=mode, status=status))
        self.assertEqual(self.simulate(self.direct, rc=42, status=42).count("EXEC "), 1)

    def test_separate_sources(self):
        text = self.simulate(self.install, mode="split")
        calls = [s for s in text.splitlines() if s.startswith("GET ")]
        raw = "https://raw.githubusercontent.com/" + PIN["repo"] + "/" + PIN["commit"] + "/"
        self.assertEqual(calls, ["GET "+p+raw+"install.sh" for p in (PRIMARY,BACKUP)] +
                         ["GET "+p+raw+"agent.sh" for p in (PRIMARY,BACKUP,"")])
        self.assertIn("EXEC --server https://panel.example --token mock_token_for_test --interval 5", text)

    def test_batch(self):
        text = self.simulate(self.upgrade, wget=True, mode="split")
        self.assertIn("EXEC --upgrade", text)
        self.assertNotIn("--token", text)
        self.assertNotIn("agent_pin.json", text)
        self.assertNotIn("EXEC ", self.simulate(self.upgrade, current=True))

    def test_no_execution(self):
        for script in (self.install, self.upgrade, self.update):
            for mode in ("outage","corrupt"):
                with self.subTest(mode=mode, script=script[:20]):
                    self.assertNotIn("EXEC ", self.simulate(script, mode=mode, status=1))
            self.assertEqual(self.simulate(script, rc=42, status=42).count("EXEC "), 1)

    def test_current_but_stopped(self):
        for script in (self.update, self.upgrade):
            with self.subTest(script=script[:20]):
                log = self.simulate(script, current=True, mode="stopped", status=1)
                self.assertIn("systemctl status vps-traffic-agent", log)
                self.assertNotIn("EXEC ", log)

    def test_update(self):
        text = self.simulate(self.update, pin="api", mode="update")
        self.assertIn("GET https://api.github.com/", text)
        self.assertIn("GET "+BACKUP, text)
        self.assertIn("EXEC --upgrade", text)
        self.assertNotIn("EXEC ", self.simulate(self.update, current=True))
        self.assertNotIn(PRIMARY, self.simulate(self.update, pin="fail", status=1))
        self.assertIn("EXEC --upgrade", self.simulate(self.update, mirror=BACKUP, wget=True))
        text = self.simulate(self.update, mirror=PRIMARY, mode="retry")
        self.assertEqual(text.count("GET "+PRIMARY), 3)
        self.assertIn("EXEC --upgrade", text)

    def test_documented_download(self):
        script = next(line for line in Path("README.md").read_text(encoding="utf8").splitlines()
                      if line.startswith("( ") and "/main/update.sh" in line)
        self.assertIn("#   " + script, Path("update.sh").read_text(encoding="utf8"))
        for mode, code in [("outage",6), ("partial",4), ("empty",1)]:
            with self.subTest(mode=mode):
                self.assertNotIn("EXEC ", self.simulate(script, mode=mode, status=code))
        for code in (0, 42):
            self.assertIn("EXEC update.sh", self.simulate(script, rc=code, status=code))

if __name__ == "__main__":
    unittest.main(verbosity=2)

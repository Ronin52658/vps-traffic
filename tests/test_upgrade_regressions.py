"""离线执行安装站首页实际提供的短命令，下载和安装都由 shell 函数模拟。"""
import html
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

BASE = "https://install.example.test/project"
SHELL = [os.environ["BUSYBOX"], "sh"] if os.getenv("BUSYBOX") else ["sh"]
MOCK = r"""
PATH=/nonexistent
curl() {
  for arg do
    case "$arg" in
      https://*) printf 'GET %s\n' "$arg" >&2 ;;
    esac
  done
  case "$MODE" in
    dns) return 6 ;;
    http) return 22 ;;
    timeout) return 28 ;;
    empty) return 0 ;;
    interrupted) printf 'echo partial\n'; return 18 ;;
    ok) printf '%s\n' '#!/bin/sh' 'echo complete' ;;
  esac
}
sh() {
  echo EXEC >&2
  if [ "$1" = -c ]; then
    [ "$2" = '#!/bin/sh
echo complete' ] || return 95
  else
    IFS= read -r first && IFS= read -r second || return 0
    [ "$first" = '#!/bin/sh' ] && [ "$second" = 'echo complete' ] || return 95
  fi
  return "$INSTALL_RC"
}
"""


class EntryCommands(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(tempfile.gettempdir()) / ("vt-entry-" + os.urandom(8).hex())
        root.mkdir(mode=0o755 if os.name == "nt" else 0o700)
        cls.addClassCleanup(shutil.rmtree, root)
        subprocess.run([sys.executable, "tools/build_install_site.py", BASE, "--out", str(root)],
                       check=True, timeout=20)
        page = (root / "index.html").read_text(encoding="utf8")
        cls.commands = [html.unescape(c) for c in re.findall(r"<code>(.*?)</code>", page, re.S)]

    def test_page_commands(self):
        for entry in ("p", "a", "u", "ma", "mu"):
            url = BASE + "/" + entry
            matches = [c for c in self.commands if re.search(re.escape(url) + r"(?=[\s)'\"]|$)", c)]
            self.assertEqual(len(matches), 1, url)
            for mode, rc in (("dns", 6), ("http", 22), ("timeout", 28), ("empty", None),
                             ("interrupted", 18), ("ok", 0), ("ok", 42)):
                with self.subTest(entry=entry, mode=mode, rc=rc):
                    p = subprocess.run(SHELL, input=(MOCK + matches[0] + "\n").encode(),
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10,
                                       env=dict(os.environ, MODE=mode, INSTALL_RC=str(rc or 0)))
                    out = p.stdout.decode("utf8", "replace")
                    self.assertEqual(out.splitlines().count("GET " + url), 1, out)
                    self.assertEqual(out.splitlines().count("EXEC"), int(mode == "ok"), out)
                    if rc is None:
                        self.assertNotEqual(p.returncode, 0, out)
                    else:
                        self.assertEqual(p.returncode, rc, out)


if __name__ == "__main__":
    unittest.main(verbosity=2)

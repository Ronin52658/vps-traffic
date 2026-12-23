"""生成独立的 HTTPS 安装站。仅打包明确列出的公开文件，不读取数据库或服务配置。"""
import argparse
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[1]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def panel_archive():
    paths = ["install_panel.sh", "server.py", "index.html", "agent_pin.json",
             "vps-traffic-panel.service", "flags/NOTICE.txt", "icons/favicon.svg",
             "icons/favicon.ico", "icons/icon-512.png", "icons/apple-touch-icon.png"]
    paths += sorted(f"flags/{p.name}" for p in (ROOT / "flags").glob("[a-z][a-z].png"))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name in paths:
            path = ROOT / name
            if path.is_symlink() or not path.resolve().is_relative_to(ROOT):
                raise ValueError(name)
            data = path.read_bytes()
            item = tarfile.TarInfo(name)
            item.size = len(data)
            tar.addfile(item, io.BytesIO(data))
    return gzip.compress(buf.getvalue(), mtime=0)


def build(base, dest):
    # 使用与面板完全相同的 URL 白名单，模板的单引号内只填经过验证的值。
    os.environ["VT_INSTALL_BASE"] = base
    sys.path.insert(0, str(ROOT))
    import server
    base = server._load_install_base()
    pin = json.loads((ROOT / "agent_pin.json").read_text(encoding="utf8"))
    if not base or pin.get("local_only") or not re.fullmatch(r"[a-z0-9A-Z_.-]+/[a-z0-9A-Z_.-]+", pin["repo"]) \
            or not re.fullmatch(r"[0-9a-f]{40}", pin["commit"]):
        raise ValueError("需要有效的 HTTPS 安装地址和已发布的 Agent 固定版本")
    files = {}
    for name in ("agent", "install"):
        data = (ROOT / (name + ".sh")).read_bytes()
        if sha(data) != pin[name + "_sha256"]:
            raise ValueError(f"{name}.sh 校验与 agent_pin.json 不一致")
        files[name + ".sh"] = data
    if f'AGENT_SHA256="{pin["agent_sha256"]}"' not in files["install.sh"].decode().splitlines():
        raise ValueError("安装器内置 Agent 校验值不匹配")
    archive = panel_archive()
    digest = sha(archive)
    files[f"panel-{digest}.tar.gz"] = archive
    fields = dict(base=base, panel_sha256=digest, **pin)
    homepage = (ROOT / "tools/install_index.html").read_text(encoding="utf8")
    files["index.html"] = homepage.replace("@@base@@", base).encode()
    common = (ROOT / "tools/bootstrap_common.sh").read_text(encoding="utf8")
    for key in ("a", "u", "p"):
        src = (ROOT / "tools" / f"bootstrap_{key}.sh").read_text(encoding="utf8")
        src = src.replace("# @@common@@", common)
        for entry in ((key,) if key == "p" else (key, "m" + key)):
            fields["mirror_first"] = "1" if entry.startswith("m") else "0"
            files[entry] = re.sub(r"@@(\w+)@@", lambda m: fields[m[1]], src).encode()
    dest.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (dest / name).write_bytes(data)
    print(f'上传 {dest} 中的文件到 {base} 后可执行：\n(s=$(curl -qfsSm30 {base}/p) && sh -c "${{s:?}}")')


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", help="独立安装站地址，如 https://get.example.com")
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    build(args.base, args.out)

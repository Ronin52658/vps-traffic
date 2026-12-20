#!/usr/bin/env python3
"""从正式版 index.html 生成演示站 demo.html（单文件，无需后端）
用法：python3 demo/build_demo.py  → 输出 demo/demo.html
"""
import argparse
import os
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, "..", "index.html"), encoding="utf-8").read()
mock = open(os.path.join(HERE, "mock.js"), encoding="utf-8").read()


def rep(old, new):
    global src
    if src.count(old) != 1:
        raise SystemExit(f"找不到唯一的替换点：{old[:50]!r}")
    src = src.replace(old, new)


rep("<title>VPS 流量</title>", "<title>VPS 流量面板演示</title>")

# 安全区域留白（发布页面要求）；深色模式由页面里的主题脚本处理，也会读取查看器的 data-theme
rep("*{box-sizing:border-box}", """*{box-sizing:border-box}
:root{box-sizing:border-box;padding-top:env(safe-area-inset-top,0px);padding-bottom:env(safe-area-inset-bottom,0px)}
html{scroll-padding-top:env(safe-area-inset-top,0px)}
.demo-note{font-size:12px;color:var(--muted);text-align:center;margin:24px auto 0}
.demo-label{font-size:11px;font-weight:500;letter-spacing:0;border:1px solid var(--line);border-radius:5px;color:var(--muted);padding:2px 6px;white-space:nowrap}""")
rep("  padding:env(safe-area-inset-top,0px) env(safe-area-inset-right,0px) env(safe-area-inset-bottom,0px) env(safe-area-inset-left,0px);\n",
    "  padding:0 env(safe-area-inset-right,0px) 0 env(safe-area-inset-left,0px);\n")

# 提示文字
rep('  <div class="list" id="list"></div>', '  <div class="list" id="list"></div>\n  <p class="demo-note">演示数据仅供预览，刷新后恢复原状。</p>')
rep('</h1></div>\n    <div class="header-tools">', '</h1><span class="demo-label">演示</span></div>\n    <div class="header-tools">')
rep('<p class="hint" style="margin-bottom:18px">请输入面板密码</p>',
    '<p class="hint" style="margin-bottom:18px">请输入面板密码（演示密码：demo）</p>')
rep("会用备份文件<b>完全替换</b>当前所有数据。",
    "演示站只检查文件格式，不会真的替换数据。正式版会用备份文件<b>完全替换</b>当前所有数据。")


# 国旗：演示站不能从 /flags 加载图片，把常用的几面内嵌成 data URI
import base64
FLAG_CODES = "HK JP US SG DE KR TW CN GB FR NL CA".split()
flag_data = {c: "data:image/png;base64," + base64.b64encode(open(os.path.join(HERE, "..", "flags", c.lower() + ".png"), "rb").read()).decode()
             for c in FLAG_CODES}
import json
rep("const flagSrc = cc => `/flags/${cc.toLowerCase()}.png`;",
    "const FLAG_DATA = " + json.dumps(flag_data) + ";\nconst flagSrc = cc => FLAG_DATA[cc] || \"data:,\";")

# 网站图标：演示站没有后端，SVG 图标内嵌成 data URI，其余图标链接去掉
svg = open(os.path.join(HERE, "..", "icons", "favicon.svg"), "rb").read()
rep('<link rel="icon" href="/favicon.svg" type="image/svg+xml">',
    '<link rel="icon" href="data:image/svg+xml;base64,' + base64.b64encode(svg).decode() + '" type="image/svg+xml">')
for line in ('<link rel="icon" href="/favicon.ico" sizes="48x48">\n', '<link rel="apple-touch-icon" href="/apple-touch-icon.png">\n',
             '<link rel="manifest" href="/manifest.webmanifest">\n'):
    rep(line, "")

# 注入模拟后端
rep("<script>\nconst $ =", f"<script>\n{mock}\n</script>\n<script>\nconst $ =")

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--check", action="store_true", help="只比较演示页，不写文件")
out = Path(HERE) / "demo.html"
if parser.parse_args().check:
    if not out.exists() or out.read_text(encoding="utf-8") != src:
        raise SystemExit("演示页与源码不一致，请执行 python3 demo/build_demo.py")
else:
    out.write_bytes(src.encode())
    print(f"已生成 {out}（{len(src.encode()) // 1024} KB）")

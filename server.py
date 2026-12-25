#!/usr/bin/env python3
"""
VPS 流量监控面板 - 服务端（仅用 Python 标准库，Python 3.9+）

环境变量：
  VT_PASSWORD    启动时把面板密码重设为此值（一般不用设，首次启动会自动生成）
  VT_PORT        监听端口，默认 8080
  VT_LISTEN      监听地址，默认 0.0.0.0
  VT_DB          SQLite 路径，默认与本文件同目录的 traffic.db
  VT_TZ          计算日统计与重置点的时区，默认 Asia/Shanghai
  VT_PUBLIC_URL  面板对外地址，例如 https://traffic.example.com。设置后只接受 Host 为该域名的请求
  VT_CLOUDFLARE  域名开了 Cloudflare 代理（橙色云朵）时设为 1，面板才能拿到访客和 Agent 的真实 IP
  VT_REQUIRE_HTTPS 默认 1：只接受经信任反代（VT_TRUSTED_PROXIES）转发、且 X-Forwarded-Proto 为 https
                 的请求，直接用 http://IP:端口 访问一律拒绝（网页和 Agent 上报都是）。
                 设为 0 可临时关闭（不建议）
  VT_AGENT_REPO / VT_AGENT_COMMIT / VT_AGENT_INSTALL_SHA256
                 覆盖 agent_pin.json：Agent 安装脚本所在的 GitHub 仓库、固定提交和 install.sh 的 SHA256
  VT_INSTALL_BASE 独立 HTTPS 引导脚本目录。留空或设为 off 时关闭一次性注册，只提供原有安装命令
  VT_TG_TOKEN    Telegram Bot Token（可选，建议写在 /etc/vps-traffic-panel.env，权限 600）
  VT_TG_CHAT     Telegram Chat ID（可选）
  VT_SESSION_DAYS 登录保持天数，默认 30；期间每天首次访问会自动续期
  VT_TRUSTED_PROXIES 信任的反代地址（逗号分隔的 IP 或网段），只有来自这些地址的请求才读取
                 X-Forwarded-For / X-Real-IP。默认 127.0.0.1,::1；
                 Docker 里的 Nginx Proxy Manager 一般填 172.16.0.0/12

命令行：
  python3 server.py --set-password 新密码   重设面板密码（之后重启服务）
  python3 server.py --set-password -       从标准输入读取新密码（不会出现在进程列表里）
"""
import calendar
import collections
import hashlib
import hmac
import json
import os
import ipaddress
import re
import secrets
import shutil
import socket
import sys
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from datetime import date, datetime, timedelta, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("VT_DB", os.path.join(BASE, "traffic.db"))
LISTEN = os.environ.get("VT_LISTEN", "0.0.0.0")
PORT = int(os.environ.get("VT_PORT", "8080"))
TZ_NAME = os.environ.get("VT_TZ", "Asia/Shanghai")
PUBLIC_URL = os.environ.get("VT_PUBLIC_URL", "").rstrip("/")
REQUIRE_HTTPS = os.environ.get("VT_REQUIRE_HTTPS", "1").strip() != "0"
def _norm_host(h):
    """Host 比较前去掉 https 默认端口和末尾的点"""
    h = (h or "").strip().lower()
    if h.endswith(":443"):
        h = h[:-4]
    return h.rstrip(".")


PUBLIC_HOST = _norm_host(urllib.parse.urlparse(PUBLIC_URL).netloc) if PUBLIC_URL else ""
HSTS_MAX_AGE = 31536000         # 浏览器记住一年：之后自动只用 HTTPS 访问该域名
TG_TOKEN = os.environ.get("VT_TG_TOKEN", "")
TG_CHAT = os.environ.get("VT_TG_CHAT", "")

METRICS_KEEP_DAYS = 7           # 系统监控（CPU/内存等）分钟数据保留天数
LATENCY_KEEP_DAYS = 30          # 延迟监测分钟数据保留天数
LATENCY_INTERVALS = (30, 60, 120, 300)   # 可选的探测间隔（秒）
MAX_LATENCY_TASKS = 50
MAX_GROUPS = 50
MAX_LAT_ITEMS = 300             # 单次上报最多带多少条延迟结果
HOURLY_KEEP_DAYS = 400          # 小时明细保留天数；周期记录永久保留
OFFLINE_AFTER = 180             # 超过几秒没上报视为离线（可在“设置”里改，60–3600 秒）
DEFAULT_OFFLINE_AFTER = 180
OFFLINE_NOTIFY = True           # 离线 / 恢复上线时发 Telegram 通知（可在“设置”里关）
START_TIME = time.time()
MAX_DELTA = 50 * 1024 ** 4      # 单次上报上限 50 TiB，防止异常数据
ALERT_LEVELS = (80, 95, 100)
MAX_RESTORE = 1024 ** 3        # 还原档上限 1 GiB
KEEP_SAFETY_COPIES = 5         # 还原前自动保存的旧库份数
SESSION_TTL = int(os.environ.get("VT_SESSION_DAYS", "30")) * 86400   # 登录保持天数，期间有访问会自动续期
LOGIN_MAX_FAILS = 5             # 同一 IP 连续失败几次后锁定
LOGIN_LOCK_SEC = 900            # 锁定 15 分钟
GLOBAL_FAIL_WINDOW = 600        # 全局限流：10 分钟内
GLOBAL_FAIL_MAX = 30            # 所有 IP 合计失败这么多次，就暂停陌生 IP 的登录
GLOBAL_LOCK_SEC = 900           # 暂停 15 分钟；最近成功登录过的 IP 不受影响
MAX_QUOTA_GB = 1e7              # 额度上限（GB）
MAX_ORDER_IDS = 10000
MAX_CONNECTIONS = 200           # 同时处理的连接上限，超出的直接断开
REQUEST_TIMEOUT = 20            # 单个连接读写超时（秒），防止慢速连接占满线程
MAX_FAIL_ENTRIES = 10000        # 登录失败记录上限，防止内存无限增长
CSRF_HEADER = "X-VT-Request"    # 网页发出的改动请求必须带这个头，跨源页面无法伪造
# 还原备份时，这些设置沿用当前面板的值，不从备份里读（备份可能被人改过）
SECURITY_SETTINGS = ("secret", "password_hash", "revoked_sessions", "login_ips")
RESTORABLE_SETTINGS = ("interval", "idle_interval", "interval_defaults_v2",
                       "site_name", "theme", "offline_notify", "offline_after")


def _parse_proxies(v):
    nets = []
    for part in (v or "").split(","):
        part = part.strip()
        if part:
            try:
                nets.append(ipaddress.ip_network(part, strict=False))
            except ValueError:
                print(f"[warn] VT_TRUSTED_PROXIES 里的 {part} 无效，已忽略")
    return nets


TRUSTED_PROXIES = _parse_proxies(os.environ.get("VT_TRUSTED_PROXIES", "127.0.0.1,::1"))

# 域名开了 Cloudflare 代理（橙色云朵）时：请求经 Cloudflare → NPM → 面板，NPM 在 X-Forwarded-For 末尾追加的是
# Cloudflare 节点的 IP。开启 VT_CLOUDFLARE=1 后，取真实 IP 时把 Cloudflare 的地址也当作“中间一跳”跳过，
# 拿到的就是访客 / Agent 的真实 IP（取 Cloudflare 填的 CF-Connecting-IP）。这些地址只用于识别转发链，不会被当作可直连面板的反代。
# 地址段来自 https://www.cloudflare.com/ips-v4 和 ips-v6；Cloudflare 改了可用 VT_CLOUDFLARE_IPS 覆盖
CF_DEFAULT = ("173.245.48.0/20,103.21.244.0/22,103.22.200.0/22,103.31.4.0/22,141.101.64.0/18,108.162.192.0/18,"
              "190.93.240.0/20,188.114.96.0/20,197.234.240.0/22,198.41.128.0/17,162.158.0.0/15,104.16.0.0/13,"
              "104.24.0.0/14,172.64.0.0/13,131.0.72.0/22,2400:cb00::/32,2606:4700::/32,2803:f800::/32,"
              "2405:b500::/32,2405:8100::/32,2a06:98c0::/29,2c0f:f248::/32")
CLOUDFLARE = os.environ.get("VT_CLOUDFLARE", "0").strip().lower() in ("1", "true", "yes", "on")
CF_NETS = _parse_proxies(os.environ.get("VT_CLOUDFLARE_IPS") or CF_DEFAULT) if CLOUDFLARE else []


def _load_agent_pin():
    """Agent 固定版本及安装方式。未发布的本地包只使用随包脚本。"""
    pin = {}
    try:
        with open(os.path.join(BASE, "agent_pin.json"), encoding="utf-8") as f:
            pin = json.load(f)
    except (OSError, ValueError) as e:
        print(f"[warn] 读取 agent_pin.json 失败：{e}")
    if (not isinstance(pin, dict) or not isinstance(pin.get("local_only", False), bool)
            or any(not isinstance(pin.get(k, ""), str)
                   for k in ("repo", "commit", "install_sha256", "agent_sha256"))):
        print("[warn] agent_pin.json 格式无效，面板不会生成安装命令")
        return None
    repo = os.environ.get("VT_AGENT_REPO") or pin.get("repo", "")
    commit = (os.environ.get("VT_AGENT_COMMIT") or pin.get("commit", "")).lower()
    sha = (os.environ.get("VT_AGENT_INSTALL_SHA256") or pin.get("install_sha256", "")).lower()
    if not (re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo or "")
            and re.fullmatch(r"[0-9a-f]{40}", commit) and re.fullmatch(r"[0-9a-f]{64}", sha)):
        print("[warn] Agent 固定版本无效，面板不会生成安装命令（检查 agent_pin.json）")
        return None
    agent = (pin.get("agent_sha256") or "").lower()
    return {"repo": repo, "commit": commit, "install_sha256": sha,
            "local_only": pin.get("local_only") is True and commit == pin.get("commit"),
            "agent_ver": agent[:12] if re.fullmatch(r"[0-9a-f]{64}", agent) else ""}


AGENT_PIN = _load_agent_pin()


def _load_install_base():
    """此值会直接拼到 shell 命令中。只允许 HTTPS 域名、可选端口和简单路径。"""
    url = os.environ.get("VT_INSTALL_BASE", "").rstrip("/")
    if url in ("", "off") or not AGENT_PIN or AGENT_PIN["local_only"]:
        return ""
    if url == "https://ronin52658.github.io/vps-traffic" and (
            AGENT_PIN["repo"] != "Ronin52658/vps-traffic" or not AGENT_PIN["agent_ver"]):
        return ""
    m = re.fullmatch(r"https://([A-Za-z0-9.-]+)(?::([0-9]{1,5}))?((?:/[A-Za-z0-9._~-]+)*)", url)
    if (not m or len(m[1]) > 253 or not 1 <= int(m[2] or "443") <= 65535
            or any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                   for label in m[1].split("."))
            or any(segment in (".", "..") for segment in m[3].split("/"))):
        print("[warn] VT_INSTALL_BASE 地址无效，已关闭一次性注册")
        return ""
    return url


INSTALL_BASE = _load_install_base()
ENROLL_TTL = 600
DEFAULT_INTERVAL = 3            # 有人在看面板时的上报/刷新间隔（秒）
DEFAULT_IDLE = DEFAULT_INTERVAL # 默认全天按实时间隔上报，仍可单独设置空闲间隔
LEGACY_DEFAULT_IDLE = 60        # 升级前已下发的空闲间隔（秒）
VIEW_ACTIVE_SEC = 90            # 页面活跃窗口下限，长轮询间隔另留 30 秒余量
REPORT_INTERVAL = DEFAULT_INTERVAL
IDLE_INTERVAL = DEFAULT_IDLE
LAST_VIEW = 0.0
MAX_RANGE_DAYS = 400            # 区间查询最长跨度，与小时明细保留天数一致

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(TZ_NAME)
except Exception:
    print(f"[warn] 无法加载时区 {TZ_NAME}，改用 UTC+8")
    # IANA 的 Etc/GMT 符号与 UTC 偏移相反。让浏览器使用与统计相同的固定时区。
    TZ_NAME = "Etc/GMT-8"
    TZ = timezone(timedelta(hours=8))

DB_LOCK = threading.Lock()
WRITE_REVISION = ContextVar("write_revision", default=None)


class StaleRevision(Exception):
    """还原前打开的页面不能再按旧编号修改节点。"""


def check_revision(conn):
    expected = WRITE_REVISION.get()
    if expected is not None and expected != (get_setting(conn, "db_revision") or "initial"):
        raise StaleRevision("面板数据已还原，请刷新页面后重新操作。")


# ---------------------------------------------------------------- 数据库

@contextmanager
def txn(after_commit=()):
    """提交成功后按顺序发布内存状态。回调只做短操作或启动后台任务，不可重入数据库锁。"""
    with DB_LOCK:
        conn = db()
        try:
            # 在持锁、真正使用数据库时核对，覆盖请求上传期间发生还原的情况。
            check_revision(conn)
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        else:
            # 保持提交顺序，防止另一个上报或备份还原先更新缓存。
            for callback in after_commit:
                try:
                    callback()
                except Exception as exc:
                    # 数据已落库，调度失败不能让 Agent 重发，也不能阻止后续回调。
                    print(f"[after_commit] {type(exc).__name__}")
        finally:
            conn.close()


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")   # WAL 下安全且快，适合每几秒一次的上报
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA trusted_schema=OFF")
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS servers(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  token TEXT NOT NULL UNIQUE,
  quota_gb REAL NOT NULL DEFAULT 0,
  billing TEXT NOT NULL DEFAULT 'sum',
  reset_type TEXT NOT NULL DEFAULT 'monthly',
  reset_day INTEGER NOT NULL DEFAULT 1,
  interval_days INTEGER NOT NULL DEFAULT 30,
  anchor TEXT,
  note TEXT NOT NULL DEFAULT '',
  sort INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL,
  last_seen INTEGER NOT NULL DEFAULT 0,
  rate_rx REAL NOT NULL DEFAULT 0,
  rate_tx REAL NOT NULL DEFAULT 0,
  iface TEXT NOT NULL DEFAULT '',
  hostname TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS enrollments(
  server_id INTEGER PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
  digest BLOB NOT NULL UNIQUE,
  expires INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS report_cursor(
  server_id INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
  stream TEXT NOT NULL,
  seq INTEGER NOT NULL,
  PRIMARY KEY(server_id, stream)
);
CREATE TABLE IF NOT EXISTS traffic_hourly(
  server_id INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
  ts INTEGER NOT NULL,
  rx INTEGER NOT NULL DEFAULT 0,
  tx INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(server_id, ts)
);
CREATE TABLE IF NOT EXISTS cycles(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  server_id INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
  start_ts INTEGER NOT NULL,
  end_ts INTEGER,
  rx INTEGER NOT NULL DEFAULT 0,
  tx INTEGER NOT NULL DEFAULT 0,
  quota_gb REAL NOT NULL DEFAULT 0,
  billing TEXT NOT NULL DEFAULT 'sum',
  closed INTEGER NOT NULL DEFAULT 0,
  closed_at INTEGER,
  closed_reason TEXT,
  alert_level INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_cycles_srv ON cycles(server_id, closed, start_ts);
CREATE TABLE IF NOT EXISTS metrics_minute(
  server_id INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
  ts INTEGER NOT NULL,
  cpu_sum REAL NOT NULL DEFAULT 0,
  n INTEGER NOT NULL DEFAULT 0,
  elapsed REAL NOT NULL DEFAULT 60,
  load1 REAL, mem_used INTEGER, mem_total INTEGER, swap_used INTEGER, swap_total INTEGER,
  disk_used INTEGER, disk_total INTEGER, tcp INTEGER, udp INTEGER, procs INTEGER,
  rx INTEGER NOT NULL DEFAULT 0,
  tx INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(server_id, ts)
);
CREATE TABLE IF NOT EXISTS server_groups(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  sort INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS group_members(
  group_id INTEGER NOT NULL REFERENCES server_groups(id) ON DELETE CASCADE,
  server_id INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
  PRIMARY KEY(group_id, server_id)
);
CREATE TABLE IF NOT EXISTS latency_tasks(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'icmp',
  host TEXT NOT NULL,
  port INTEGER NOT NULL DEFAULT 0,
  interval INTEGER NOT NULL DEFAULT 60,
  sort INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS latency_targets(
  task_id INTEGER NOT NULL REFERENCES latency_tasks(id) ON DELETE CASCADE,
  server_id INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
  PRIMARY KEY(task_id, server_id)
);
CREATE TABLE IF NOT EXISTS latency_minute(
  server_id INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
  task_id INTEGER NOT NULL REFERENCES latency_tasks(id) ON DELETE CASCADE,
  ts INTEGER NOT NULL,
  sent INTEGER NOT NULL DEFAULT 0,
  lost INTEGER NOT NULL DEFAULT 0,
  rtt_sum REAL NOT NULL DEFAULT 0,
  rtt_n INTEGER NOT NULL DEFAULT 0,
  jitter_sum REAL NOT NULL DEFAULT 0,
  rtt_max REAL,
  err INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(server_id, task_id, ts)
);
"""

# 旧版数据库或旧备份缺的字段，启动和还原时自动补上
SERVER_COLUMNS = {
    "expires_on": "TEXT NOT NULL DEFAULT ''",
    "last_interval": "INTEGER NOT NULL DEFAULT 0",
    "rate_valid": "INTEGER NOT NULL DEFAULT 0",
    "peak_rx": "REAL",
    "peak_tx": "REAL",
    "notify_offline": "INTEGER NOT NULL DEFAULT 1",
    "alive_state": "TEXT NOT NULL DEFAULT ''",
    "metrics": "TEXT NOT NULL DEFAULT ''",
    "sysinfo": "TEXT NOT NULL DEFAULT ''",
    "public_ip": "TEXT NOT NULL DEFAULT ''",
    "agent_ver": "TEXT NOT NULL DEFAULT ''",
    "ip4": "TEXT NOT NULL DEFAULT ''",
    "ip6": "TEXT NOT NULL DEFAULT ''",
    "ip4_at": "INTEGER NOT NULL DEFAULT 0",
    "ip6_at": "INTEGER NOT NULL DEFAULT 0",
    "country": "TEXT NOT NULL DEFAULT ''",
    "geo_ip": "TEXT NOT NULL DEFAULT ''",
    "geo_country": "TEXT NOT NULL DEFAULT ''",
}


def migrate(conn):
    conn.executescript(SCHEMA)
    have = {r[1] for r in conn.execute("PRAGMA table_info(servers)")}
    for col, decl in SERVER_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE servers ADD COLUMN {col} {decl}")
    if "elapsed" not in {r[1] for r in conn.execute("PRAGMA table_info(metrics_minute)")}:
        conn.execute("ALTER TABLE metrics_minute ADD COLUMN elapsed REAL NOT NULL DEFAULT 60")
    if "seen_seconds" not in {r[1] for r in conn.execute("PRAGMA table_info(latency_minute)")}:
        conn.execute("ALTER TABLE latency_minute ADD COLUMN seen_seconds INTEGER NOT NULL DEFAULT 0")
    if "legacy_lat" not in {r[1] for r in conn.execute("PRAGMA table_info(report_cursor)")}:
        conn.execute("ALTER TABLE report_cursor ADD COLUMN legacy_lat TEXT NOT NULL DEFAULT ''")
    live = _clamp(get_setting(conn, "interval"), DEFAULT_INTERVAL)
    idle = get_setting(conn, "idle_interval")
    if "last_interval" not in have:
        # 升级前没有记录单机指令，沿用升级时的最长间隔直到下次上报。
        prior = max(live, _clamp(idle, LEGACY_DEFAULT_IDLE))
        conn.execute("UPDATE servers SET last_interval=? WHERE last_seen>0", (prior,))
    if get_setting(conn, "interval_defaults_v2") != "1":
        # 旧版保存其他设置时也会写入默认的 3/60。仅迁移一次，之后允许手动改回。
        if live == DEFAULT_INTERVAL and _clamp(idle, LEGACY_DEFAULT_IDLE) == LEGACY_DEFAULT_IDLE:
            conn.execute("DELETE FROM settings WHERE k='idle_interval'")
        elif live != DEFAULT_INTERVAL and idle is None:
            set_setting(conn, "idle_interval", str(LEGACY_DEFAULT_IDLE))
        set_setting(conn, "interval_defaults_v2", "1")
    if "rate_valid" not in have:
        conn.execute("UPDATE servers SET rate_valid=1 WHERE rate_rx>0 OR rate_tx>0")
    if not {"peak_rx", "peak_tx"} <= have:
        # 只在升级旧库时读取已有的分钟记录，后续的峰值不受明细清理和周期重置影响。
        for direction in ("rx", "tx"):
            if "peak_" + direction not in have:
                conn.execute(f"""
                    UPDATE servers SET peak_{direction}=(
                        SELECT MAX(speed) FROM (
                            SELECT rate_{direction} AS speed WHERE rate_{direction}>0
                            UNION ALL
                            SELECT {direction} * 1.0 / MAX(elapsed, 1.0)
                            FROM metrics_minute WHERE server_id=servers.id AND elapsed>0
                        ) WHERE typeof(speed) IN ('real','integer') AND speed BETWEEN 0 AND ?
                    )""", (2 * MAX_DELTA,))
    # 旧版允许填 Infinity 之类的额度，会让网页解析失败：改成不限额
    for t in ("servers", "cycles"):
        conn.execute(f"UPDATE {t} SET quota_gb=0 WHERE NOT (quota_gb BETWEEN 0 AND ?)", (MAX_QUOTA_GB,))


def get_setting(conn, k):
    r = conn.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    return r["v"] if r else None


def set_setting(conn, k, v):
    conn.execute("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))


def hash_pw(pw, salt=None, it=200_000):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), it).hex()
    return f"pbkdf2_sha256${it}${salt}${h}"


def verify_pw(pw, stored):
    try:
        _, it, salt, h = stored.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it)).hex()
        return hmac.compare_digest(calc, h)
    except Exception:
        return False


def init_db():
    """密码只以 PBKDF2 哈希保存在数据库"""
    global SECRET
    with txn() as conn:
        migrate(conn)
        SECRET = get_setting(conn, "secret")
        if not SECRET:
            SECRET = secrets.token_hex(32)
            set_setting(conn, "secret", SECRET)
        env_pw = os.environ.get("VT_PASSWORD")
        legacy = get_setting(conn, "password")          # 旧版明文密码，迁移成哈希
        if env_pw:
            set_setting(conn, "password_hash", hash_pw(env_pw))
        elif not get_setting(conn, "password_hash"):
            pw = legacy or secrets.token_urlsafe(12)
            set_setting(conn, "password_hash", hash_pw(pw))
            if not legacy:
                print(f"[init] 已生成面板密码：{pw}")
        conn.execute("DELETE FROM settings WHERE k='password'")
    load_interval()
    load_revoked()


def _clamp(v, default):
    try:
        return min(300, max(1, int(v)))
    except (TypeError, ValueError):
        return default


def interval_settings(conn):
    try:
        after = min(3600, max(60, int(get_setting(conn, "offline_after") or DEFAULT_OFFLINE_AFTER)))
    except (TypeError, ValueError):
        after = DEFAULT_OFFLINE_AFTER
    return (_clamp(get_setting(conn, "interval"), DEFAULT_INTERVAL),
            _clamp(get_setting(conn, "idle_interval"), DEFAULT_IDLE),
            after, get_setting(conn, "offline_notify") != "0")


def publish_intervals(settings):
    """提交后在数据库锁内切换，防止下一次上报读到旧间隔。"""
    global REPORT_INTERVAL, IDLE_INTERVAL, OFFLINE_AFTER, OFFLINE_NOTIFY
    REPORT_INTERVAL, IDLE_INTERVAL, OFFLINE_AFTER, OFFLINE_NOTIFY = settings


def load_interval():
    with txn() as conn:
        publish_intervals(interval_settings(conn))


def offline_after(last_interval=0):
    """调短间隔后，已下发的休眠指令在下一次上报前仍有效。"""
    return max(OFFLINE_AFTER, max(REPORT_INTERVAL, IDLE_INTERVAL, last_interval) * 2 + 30)


def fresh_report(now, timestamp, limit):
    # 查询时间为整秒，实测速率保留小数。允许一秒取整误差，拒绝校时前的未来时间。
    return timestamp is not None and timestamp > 0 and -1 <= now - timestamp <= limit


def set_notify(enabled=None, after=None):
    changes = {"offline_after": after}
    if enabled is not None:
        changes["offline_notify"] = enabled
    save_settings(changes)


DEFAULT_SITE_NAME = "VPS 流量"


def get_site_name():
    with txn() as conn:
        return get_site_name_conn(conn)


def get_site_name_conn(conn):
    return get_setting(conn, "site_name") or DEFAULT_SITE_NAME


THEMES = ("system", "light", "dark")


def get_theme():
    with txn() as conn:
        t = get_setting(conn, "theme")
    return t if t in THEMES else "dark"


def set_site_name(name):
    save_settings({"site_name": name})


def set_intervals(live=None, idle=None):
    save_settings({"interval": live, "idle_interval": idle})


def save_settings(changes):
    """同一请求内的所有设置一起校验、一起提交，失败时保留原设置。"""
    vals = {}
    for key in ("interval", "idle_interval", "offline_after"):
        v = changes.get(key)
        if v is None:
            continue
        offline = key == "offline_after"
        try:
            n = int(v)
            if isinstance(v, bool) or isinstance(v, float) and n != v:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise ValueError("离线判定时间须为整数" if offline else "间隔须为 1–300 的整数")
        if offline and not 60 <= n <= 3600:
            raise ValueError("离线判定时间须在 1–60 分钟")
        if not offline and not 1 <= n <= 300:
            raise ValueError("间隔须在 1–300 秒")
        vals[key] = str(n)
    if "site_name" in changes:
        name = re.sub(r"[\x00-\x1f<>]", "", str(changes["site_name"])).strip()
        if not 1 <= len(name) <= 40:
            raise ValueError("面板名称须为 1–40 个字符")
        vals["site_name"] = name
    if "theme" in changes:
        if changes["theme"] not in THEMES:
            raise ValueError("主题无效")
        vals["theme"] = changes["theme"]
    if "offline_notify" in changes:
        enabled = changes["offline_notify"]
        if enabled not in (True, False, 0, 1, "0", "1"):
            raise ValueError("通知开关无效")
        vals["offline_notify"] = "1" if enabled in (True, 1, "1") else "0"
    after_commit = []
    with txn(after_commit) as conn:
        for key, value in vals.items():
            set_setting(conn, key, value)
        after_commit.append(partial(publish_intervals, interval_settings(conn)))


def current_interval():
    """有人在看面板时用实时间隔，否则用空闲间隔"""
    if time.time() - LAST_VIEW < max(VIEW_ACTIVE_SEC, REPORT_INTERVAL + 30):
        return REPORT_INTERVAL
    return max(REPORT_INTERVAL, IDLE_INTERVAL)


def set_password(new_pw):
    """改密码并轮换会话密钥，所有已登录的会话失效"""
    global SECRET
    with txn() as conn:
        set_setting(conn, "password_hash", hash_pw(new_pw))
        SECRET = secrets.token_hex(32)
        set_setting(conn, "secret", SECRET)
        set_setting(conn, "revoked_sessions", "{}")     # 换了密钥，旧会话本来就全部失效
    with _REVOKED_LOCK:
        _REVOKED.clear()


def check_password(pw):
    with txn() as conn:
        stored = get_setting(conn, "password_hash") or ""
    return verify_pw(pw, stored)


# 登录失败限流：ip -> [失败次数, 首次失败时间, 锁定到期]
_FAILS = {}
_FAILS_LOCK = threading.Lock()


_GLOBAL_FAILS = collections.deque()
_GLOBAL_LOCK_UNTIL = 0.0
TRUSTED_LOGIN_DAYS = 30


def _trusted_ips():
    """最近 30 天成功登录过的 IP：{ip: 时间戳}，存库，重启后仍有效"""
    with txn() as conn:
        try:
            d = json.loads(get_setting(conn, "login_ips") or "{}")
        except ValueError:
            d = {}
    cut = time.time() - TRUSTED_LOGIN_DAYS * 86400
    return {k: v for k, v in d.items() if v > cut}


def login_locked(ip):
    """返回需要等待的秒数；0 表示可以尝试"""
    now = time.time()
    with _FAILS_LOCK:
        r = _FAILS.get(ip)
        left = int(r[2] - now) if r else 0
        if left > 0:
            return left
        glob = int(_GLOBAL_LOCK_UNTIL - now)
    if glob > 0 and ip not in _trusted_ips():
        return glob
    return 0


def login_failed(ip):
    now = time.time()
    with _FAILS_LOCK:
        if ip not in _FAILS and len(_FAILS) >= MAX_FAIL_ENTRIES:
            prune_fails(now)
            if len(_FAILS) >= MAX_FAIL_ENTRIES:              # 仍然满：丢掉最早的一条
                _FAILS.pop(min(_FAILS, key=lambda k: _FAILS[k][1]))
        r = _FAILS.setdefault(ip, [0, now, 0])
        if now - r[1] > LOGIN_LOCK_SEC:
            r[:] = [0, now, 0]
        r[0] += 1
        if r[0] >= LOGIN_MAX_FAILS:
            r[:] = [0, now, now + LOGIN_LOCK_SEC]
            print(f"[auth] {ip} 连续登录失败，锁定 {LOGIN_LOCK_SEC // 60} 分钟")
        # 全局：防止换很多 IP 轮流猜密码
        global _GLOBAL_LOCK_UNTIL
        _GLOBAL_FAILS.append(now)
        while _GLOBAL_FAILS and _GLOBAL_FAILS[0] < now - GLOBAL_FAIL_WINDOW:
            _GLOBAL_FAILS.popleft()
        if len(_GLOBAL_FAILS) >= GLOBAL_FAIL_MAX and _GLOBAL_LOCK_UNTIL < now:
            _GLOBAL_LOCK_UNTIL = now + GLOBAL_LOCK_SEC
            _GLOBAL_FAILS.clear()
            print(f"[auth] {GLOBAL_FAIL_WINDOW // 60} 分钟内登录失败 {GLOBAL_FAIL_MAX} 次，"
                  f"暂停陌生 IP 登录 {GLOBAL_LOCK_SEC // 60} 分钟")


def prune_fails(now):
    """清掉已经过期的失败记录（调用方持有 _FAILS_LOCK）"""
    for k in [k for k, r in _FAILS.items() if r[2] < now and now - r[1] > LOGIN_LOCK_SEC]:
        del _FAILS[k]


def login_ok(ip):
    with _FAILS_LOCK:
        _FAILS.pop(ip, None)
    d = _trusted_ips()
    d[ip] = time.time()
    d = dict(sorted(d.items(), key=lambda kv: kv[1])[-50:])   # 最多记 50 个
    with txn() as conn:
        set_setting(conn, "login_ips", json.dumps(d))


# ---------------------------------------------------------------- Agent 一次性注册

_ENROLL_LOCK = threading.Lock()
_ENROLL_ATTEMPTS = collections.OrderedDict()


def enroll_limited(ip):
    """单独限流，不让匿名注册请求影响管理员登录。"""
    try:
        ip = str(ipaddress.ip_address(ip.split("%", 1)[0]))
    except ValueError:
        ip = "unknown"
    with _ENROLL_LOCK:
        now = time.monotonic()
        attempts = _ENROLL_ATTEMPTS.setdefault(ip, collections.deque())
        _ENROLL_ATTEMPTS.move_to_end(ip)
        if len(_ENROLL_ATTEMPTS) > MAX_FAIL_ENTRIES:
            _ENROLL_ATTEMPTS.popitem(last=False)
        while attempts and attempts[0] <= now - 60:
            attempts.popleft()
        if len(attempts) >= 20:
            return True
        attempts.append(now)
        return False


def issue_enrollment(conn, sid, body=None):
    """省略 reuse_code 表示主动重发。自动复制时只复用本窗口的有效码，不覆盖其他窗口。"""
    now = int(time.time())
    if body is not None and "reuse_code" in body:
        code = body["reuse_code"]
        if not isinstance(code, str) or (code and not re.fullmatch(r"[A-Za-z0-9_-]{22}", code)):
            raise ValueError("注册码格式无效")
        row = conn.execute("SELECT digest, expires FROM enrollments WHERE server_id=?", (sid,)).fetchone()
        # 剩余时间超过完整有效期意味着时钟已回拨。和过期码一样，在本事务内用新码替换。
        if row and 0 < row["expires"] - now <= ENROLL_TTL:
            if not code or not hmac.compare_digest(row["digest"], hashlib.sha256(code.encode("ascii")).digest()):
                return None
            return {"code": code, "expires_in": row["expires"] - now}
    code = secrets.token_urlsafe(16)
    digest = hashlib.sha256(code.encode("ascii")).digest()
    conn.execute("INSERT INTO enrollments(server_id,digest,expires) VALUES(?,?,?) "
                 "ON CONFLICT(server_id) DO UPDATE SET digest=excluded.digest, expires=excluded.expires",
                 (sid, digest, now + ENROLL_TTL))
    return {"code": code, "expires_in": ENROLL_TTL}


def redeem_enrollment(code):
    if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{22}", code):
        return None
    digest = hashlib.sha256(code.encode("ascii")).digest()
    with txn() as conn:
        # 在同一事务内核销，提交成功之后才能向客户端发送凭证。
        row = conn.execute("SELECT token,expires FROM servers JOIN enrollments ON servers.id=enrollments.server_id "
                           "WHERE digest=?", (digest,)).fetchone()
        if not row:
            return None
        # 已观察到过期或时钟异常的码也从库中删除，之后再校时不能让它重新有效。
        cur = conn.execute("DELETE FROM enrollments WHERE digest=?", (digest,))
        if cur.rowcount != 1 or not 0 < row["expires"] - int(time.time()) <= ENROLL_TTL:
            return None
        return (f"{row['token']} {REPORT_INTERVAL} {AGENT_PIN['commit']} "
                f"{AGENT_PIN['install_sha256']}\n").encode("ascii")


# ---------------------------------------------------------------- 周期计算

def local_midnight(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=TZ).timestamp())


def month_boundary(y, m, day) -> int:
    last = calendar.monthrange(y, m)[1]
    return local_midnight(date(y, m, min(day, last)))


def shift_month(y, m, n):
    m0 = y * 12 + (m - 1) + n
    return m0 // 12, m0 % 12 + 1


def anchor_date(srv) -> date:
    try:
        return date.fromisoformat(srv["anchor"])
    except Exception:
        return datetime.fromtimestamp(srv["created_at"], TZ).date()


def next_boundary(srv, after_ts):
    """严格大于 after_ts 的下一个重置点；手动模式返回 None"""
    t = srv["reset_type"]
    if t == "monthly":
        dt = datetime.fromtimestamp(after_ts, TZ)
        for i in range(0, 3):
            y, m = shift_month(dt.year, dt.month, i)
            b = month_boundary(y, m, srv["reset_day"])
            if b > after_ts:
                return b
    elif t == "interval":
        n = max(1, int(srv["interval_days"]))
        a = anchor_date(srv)
        cur = datetime.fromtimestamp(after_ts, TZ).date()
        k = (cur - a).days // n
        for j in (k, k + 1, k + 2):
            b = local_midnight(a + timedelta(days=j * n))
            if b > after_ts:
                return b
    return None


def prev_boundary(srv, ts):
    """小于等于 ts 的最近重置点；手动模式返回 None"""
    t = srv["reset_type"]
    if t == "monthly":
        dt = datetime.fromtimestamp(ts, TZ)
        for i in range(0, -3, -1):
            y, m = shift_month(dt.year, dt.month, i)
            b = month_boundary(y, m, srv["reset_day"])
            if b <= ts:
                return b
    elif t == "interval":
        n = max(1, int(srv["interval_days"]))
        a = anchor_date(srv)
        cur = datetime.fromtimestamp(ts, TZ).date()
        k = (cur - a).days // n
        for j in (k + 1, k, k - 1):
            b = local_midnight(a + timedelta(days=j * n))
            if b <= ts:
                return b
    return None


def billed(rx, tx, mode):
    if mode == "out":
        return tx
    if mode == "in":
        return rx
    if mode == "max":
        return max(rx, tx)
    return rx + tx


def open_cycle(conn, srv, start_ts):
    cur = conn.execute(
        "INSERT INTO cycles(server_id,start_ts,end_ts,quota_gb,billing) VALUES(?,?,?,?,?)",
        (srv["id"], start_ts, next_boundary(srv, start_ts), srv["quota_gb"], srv["billing"]))
    return conn.execute("SELECT * FROM cycles WHERE id=?", (cur.lastrowid,)).fetchone()


def close_cycle(conn, cyc, reason, at):
    conn.execute("UPDATE cycles SET closed=1, closed_at=?, closed_reason=?, end_ts=COALESCE(end_ts, ?) WHERE id=?",
                 (at, reason, at, cyc["id"]))


def ensure_cycle(conn, srv, now=None):
    """取得当前周期，必要时自动滚动到新周期（旧周期保留）"""
    if now is None:
        now = int(time.time())
    c = conn.execute("SELECT * FROM cycles WHERE server_id=? AND closed=0 ORDER BY id DESC LIMIT 1",
                     (srv["id"],)).fetchone()
    if c is None:
        start = prev_boundary(srv, now)
        return open_cycle(conn, srv, start if start is not None else now)
    # 长期停机后一次补齐历史，不能将尚未结清的旧周期交给改规则、重置或补报操作。
    while c["end_ts"] is not None and now >= c["end_ts"]:
        boundary = c["end_ts"]
        if boundary < 0 or boundary <= c["start_ts"]:
            raise ValueError("当前周期的结束时间无效，请检查周期记录")
        close_cycle(conn, c, "auto", boundary)
        c = open_cycle(conn, srv, boundary)
    return c


# ---------------------------------------------------------------- 通知

def tg_send_now(text):
    """同步发送，失败抛异常（“发送测试消息”用）"""
    data = urllib.parse.urlencode({"chat_id": TG_CHAT, "text": text}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", data, timeout=10).read()
    except urllib.error.HTTPError as e:
        try:
            desc = json.loads(e.read()).get("description", "")
        except Exception:
            desc = ""
        raise RuntimeError(f"Telegram 返回 {e.code} {desc}".strip())   # 不带 URL，免得 Bot Token 出现在日志里
    except Exception as e:
        raise RuntimeError(f"连不上 Telegram：{getattr(e, 'reason', e)}")


def tg_send(text):
    if not (TG_TOKEN and TG_CHAT):
        return

    def run():
        try:
            tg_send_now(text)
        except Exception as e:
            print(f"[tg] 发送失败：{e}")
    threading.Thread(target=run, daemon=True).start()


def fmt_dur(sec):
    sec = max(0, int(sec))
    d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    if d:
        return f"{d} 天 {h} 小时"
    if h:
        return f"{h} 小时 {m} 分钟"
    return f"{max(1, m)} 分钟"


def fmt_time(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M:%S")


def alive_loop():
    """每 15 秒检查一次：在线的机器超过离线判定时间没上报，就标记离线并通知；恢复上线的也在这里发出。多台同时离线或恢复都合并成一条。
    面板刚启动的一段时间内不判定离线：面板停机期间所有机器都没法上报，重启后不应该误报"""
    while True:
        time.sleep(15)
        try:
            check_alive(int(time.time()))
        except Exception as e:
            print(f"[alive] {e}")


_RECOVERED = {}                 # 节点 ID -> 离线秒数。所有更新都在 DB_LOCK 内完成。


def send_status_lines(head, lines):
    """按完整节点分段，避免超过 Telegram 单条 4096 字符的上限。"""
    # 以 UTF-16 码元保守计数，给多段消息的页码留出空间。
    chunks = [[]]
    capacity = 4096 - len(head.encode("utf-16-le")) // 2 - 32
    remaining = capacity
    for line in lines:
        size = 1 + len(line.encode("utf-16-le")) // 2
        if size > remaining:
            chunks.append([])
            remaining = capacity
        chunks[-1].append(line)
        remaining -= size
    for i, chunk in enumerate(chunks, 1):
        page = f"（{i}/{len(chunks)}）" if len(chunks) > 1 else ""
        tg_send(head + page + "\n" + "\n".join(chunk))


def flush_recovered(now=None):
    if not _RECOVERED:
        return
    # 合并期间节点可能改名、关闭通知或被删除。按当前设置和名称重新筛选。
    items = []
    with txn(after_commit=[_RECOVERED.clear]) as conn:
        if not OFFLINE_NOTIFY:
            return
        site = get_site_name_conn(conn)
        for sid, elapsed in _RECOVERED.items():
            row = conn.execute("""SELECT name,last_seen,last_interval FROM servers
                                  WHERE id=? AND notify_offline=1 AND alive_state='online'""", (sid,)).fetchone()
            # 检查线程可能因休眠延迟，数据库中的在线标记此时还未更新。
            if row and (now is None or fresh_report(now, row["last_seen"], offline_after(row["last_interval"]))):
                items.append((row["name"], elapsed))
    if not items:
        return
    if len(items) == 1:
        tg_send(f"🟢 [{site}] {items[0][0]} 恢复上线\n离线时长：{fmt_dur(items[0][1])}")
    else:
        send_status_lines(f"🟢 [{site}] {len(items)} 台 VPS 恢复上线",
                          [f"· {n}（离线 {fmt_dur(d)}）" for n, d in items])


def check_alive(now):
    flush_recovered(now)
    limit = offline_after()
    if now - START_TIME < limit + 15:
        return
    gone = []
    with txn() as conn:
        for r in conn.execute("SELECT id, name, last_seen, notify_offline, last_interval FROM servers "
                              "WHERE alive_state='online' AND last_seen<?", (now - limit,)).fetchall():
            if now - r["last_seen"] <= offline_after(r["last_interval"]):
                continue
            conn.execute("UPDATE servers SET alive_state='offline' WHERE id=?", (r["id"],))
            if r["notify_offline"]:
                gone.append(r)
    if gone and OFFLINE_NOTIFY:
        site = get_site_name()
        lines = [f"· {r['name']}（最后上报 {fmt_time(r['last_seen'])}，{fmt_dur(now - r['last_seen'])}前）" for r in gone]
        head = f"🔴 [{site}] {gone[0]['name']} 离线" if len(gone) == 1 else f"🔴 [{site}] {len(gone)} 台 VPS 离线"
        send_status_lines(head, lines)


def fmt_bytes(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.2f} {u}"
        n /= 1024


def check_alert(conn, srv, cyc, after_commit):
    q = cyc["quota_gb"]
    if q <= 0:
        return
    used = billed(cyc["rx"], cyc["tx"], cyc["billing"])
    pct = used / (q * 1024 ** 3) * 100
    level = max([lv for lv in ALERT_LEVELS if pct >= lv], default=0)
    if level > cyc["alert_level"]:
        conn.execute("UPDATE cycles SET alert_level=? WHERE id=?", (level, cyc["id"]))
        period = (f"已结周期（{fmt_time(cyc['start_ts'])} 至 {fmt_time(cyc['end_ts'])}）补报后"
                  if cyc["closed"] else "本周期")
        message = (f"⚠️ {srv['name']} {period}流量已用 {pct:.1f}%\n"
                   f"已用 {fmt_bytes(used)} / 额度 {q:g} GB")
        after_commit.append(partial(tg_send, message))


# ---------------------------------------------------------------- 业务逻辑

# 新版 Agent 的最近有效采样结束时间，旧版用精确接收时间计算两次上报间隔。
LAST_REPORT = {}
# 每台服务器最近的原始采样（内存），给“实时”图表用
RECENT = collections.defaultdict(lambda: collections.deque(maxlen=240))


def record_recovery(sid, elapsed):
    _RECOVERED[sid] = elapsed


def forget_server(sid):
    """仅在节点删除成功后清理内存采样和未发出的恢复通知。"""
    LAST_REPORT.pop(sid, None)
    RECENT.pop(sid, None)
    _RECOVERED.pop(sid, None)


def publish_sample(sid, timestamp, point):
    LAST_REPORT[sid] = timestamp
    if point is not None:
        # 时钟回拨后，实时图的首尾必须仍是最早和最晚时间，不修改已入账的历史。
        points = RECENT[sid]
        while points and points[-1]["ts"] > point["ts"]:
            points.pop()
        points.append(point)


def _num(v, lo=0.0, hi=1e18):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if lo <= f <= hi and f == f else None


def _clamp_pct(v):
    """CPU 百分比：iowait 计数偶尔倒退会算出 <0 或 >100，夹到 0–100 而不是丢弃"""
    f = _num(v, -1e6, 1e6)
    return None if f is None else min(100.0, max(0.0, f))


def parse_mounts(rows):
    """兼容 Agent 的紧凑记录和备份里的已展开记录，按设备号、路径去重。"""
    if not isinstance(rows, list):
        return []
    mounts = []
    keys, paths = set(), set()
    for row in rows[:32]:
        if isinstance(row, list) and len(row) == 8:
            key, fs, device, encoded, remote, total, used, avail = row
            if not isinstance(encoded, str) or not re.fullmatch(r"(?:[0-9a-f]{2}){1,192}", encoded):
                continue
            path = bytes.fromhex(encoded).decode("utf-8", errors="replace")
        elif isinstance(row, dict):
            key, fs, device, path, remote, total, used, avail = (
                row.get(k) for k in ("id", "fs", "device", "path", "remote", "total", "used", "avail"))
        else:
            continue
        if not (isinstance(key, str) and re.fullmatch(r"[0-9]{1,10}:[0-9]{1,10}", key)
                and isinstance(fs, str) and re.fullmatch(r"[a-zA-Z0-9._+-]{1,32}", fs)
                and isinstance(path, str) and re.fullmatch(r"/[^\x00-\x1f\x7f\ud800-\udfff]{0,191}", path)
                and remote in (0, 1) and key not in keys and path not in paths):
            continue
        if remote or not isinstance(device, str) or not re.fullmatch(r"/dev/[a-zA-Z0-9_+.:/-]{1,91}", device):
            device = ""
        if not (type(total) is int and type(used) is int and 0 < total <= 10**18 and 0 <= used <= total):
            total = used = avail = None
        if type(avail) is not int or total is None or not 0 <= avail <= total:
            avail = None
        keys.add(key)
        paths.add(path)
        mounts.append(dict(id=key, fs=fs, device=device, path=path, remote=bool(remote),
                           total=total, used=used, avail=avail))
    return mounts


def parse_sys(d, previous=None):
    """校验 Agent 送来的系统指标；格式不对的字段丢弃"""
    if not isinstance(d, dict):
        return None
    load = d.get("load") if isinstance(d.get("load"), list) else []
    mem = d.get("mem") if isinstance(d.get("mem"), list) else []
    disk = d.get("disk") if isinstance(d.get("disk"), list) else []
    g = lambda arr, i: _num(arr[i]) if len(arr) > i else None
    out = {
        "cpu": _clamp_pct(d.get("cpu")),
        "load": [g(load, i) for i in range(3)],
        "mem_total": g(mem, 0), "mem_used": g(mem, 1), "swap_total": g(mem, 2), "swap_used": g(mem, 3),
        "disk_total": g(disk, 0), "disk_used": g(disk, 1),
        "tcp": _num(d.get("tcp"), 0, 1e7), "udp": _num(d.get("udp"), 0, 1e7),
        "procs": _num(d.get("procs"), 0, 1e7), "uptime": _num(d.get("uptime"), 0, 1e10),
    }
    for k in ("mem_total", "mem_used", "swap_total", "swap_used", "disk_total", "disk_used", "tcp", "udp", "procs", "uptime"):
        if out[k] is not None:
            out[k] = int(out[k])
    # 只有新版 Agent 明确表示沿用上次采样时才复用。空列表表示已卸载。
    rows = d.get("mounts")
    if rows == "cached" and isinstance(previous, dict):
        rows = previous.get("mounts")
    mounts = parse_mounts(rows)
    if mounts:
        out["mounts"] = mounts
        local = [m for m in mounts if not m["remote"] and m["total"] is not None]
        # 系统盘在挂载表中时只计一次；旧版 disk 字段可在 / 暂时读不到时兜底。
        root = next((m for m in mounts if m["path"] == "/"), None)
        fallback = root is None or (not root["remote"] and root["total"] is None)
        for field in ("total", "used"):
            key = "disk_" + field
            out[key] = sum(m[field] for m in local) + ((out[key] or 0) if fallback else 0)
    return out


# ---- 按 IP 自动识别国家/地区（面板首次看到某个 IP 时查一次，结果存库）
_GEO_BUSY = set()
_GEO_FAIL = {}          # ip -> 下次可重试的时间


def _geo_query(ip):
    """依次尝试两个免费接口（都走 HTTPS），返回两位国家代码或空字符串"""
    for url, is_json in ((f"https://ipinfo.io/{ip}/country", False), (f"https://api.country.is/{ip}", True)):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "vps-traffic-panel"})
            with urllib.request.urlopen(req, timeout=6) as r:
                raw = r.read(512).decode("ascii", "ignore")
            cc = (json.loads(raw).get("country") or "") if is_json else raw
            cc = str(cc).strip().upper()
            if re.fullmatch(r"[A-Z]{2}", cc):
                return cc
        except Exception:
            continue
    return ""


def geo_lookup_async(sid, ip):
    try:
        if not ipaddress.ip_address(ip).is_global:
            return
    except ValueError:
        return
    if ip in _GEO_BUSY or _GEO_FAIL.get(ip, 0) > time.time():
        return
    _GEO_BUSY.add(ip)

    def run():
        try:
            # 任务开始前，节点可能已更换 IP 或切换为手动地区。
            with txn() as conn:
                if not conn.execute("SELECT 1 FROM servers WHERE id=? AND geo_ip=? AND country=''",
                                    (sid, ip)).fetchone():
                    return
            cc = _geo_query(ip)
            if cc:
                with txn() as conn:
                    conn.execute("UPDATE servers SET geo_country=? WHERE id=? AND geo_ip=? AND country=''",
                                 (cc, sid, ip))
            else:
                _GEO_FAIL[ip] = time.time() + 3600
        finally:
            _GEO_BUSY.discard(ip)
    try:
        threading.Thread(target=run, daemon=True).start()
    except RuntimeError:
        _GEO_BUSY.discard(ip)
        raise


def parse_info(d):
    if not isinstance(d, dict):
        return None
    txt = lambda k, n=120: re.sub(r"[\x00-\x1f]", "", str(d.get(k, "")))[:n]
    cores = _num(d.get("cores"), 0, 100000)
    return {"os": txt("os"), "kernel": txt("kernel"), "arch": txt("arch", 32), "cpu_model": txt("cpu_model"),
            "cores": int(cores) if cores is not None else 0, "virt": txt("virt", 32)}


IP_FRESH = 86400                # 双栈机器的 IPv4 / IPv6 超过一天没再见到就不显示（例如 IPv6 被撤掉）


def note_ip(conn, srv, ip, now, after_commit):
    """按地址族分别记下这台机器的公网 IPv4 / IPv6；国旗优先按 IPv4 识别"""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    fam = "ip4" if a.version == 4 else "ip6"
    conn.execute(f"UPDATE servers SET {fam}=?, {fam}_at=? WHERE id=?", (str(a), now, srv["id"]))
    v4 = str(a) if fam == "ip4" else (srv["ip4"] if srv["ip4"] and now - srv["ip4_at"] <= IP_FRESH else "")
    cand = v4 or str(a)
    if cand != srv["geo_ip"]:
        # geo_ip 标记当前待识别或已识别的地址。旧地址的结果不能沿用到新地址。
        conn.execute("UPDATE servers SET geo_ip=?, geo_country='' WHERE id=?", (cand, srv["id"]))
    if not srv["country"] and (cand != srv["geo_ip"] or not srv["geo_country"]):
        after_commit.append(partial(geo_lookup_async, srv["id"], cand))


def report_samples(conn, sid, body, now, rx, tx):
    """返回待入账样本、方向峰值、历史与实时测速数据、处理本批之前的上报游标。"""
    if "samples" not in body:
        return [(now, now, rx, tx)], (None, None), (rx, tx, 0), None, None
    stream, rows = body.get("stream"), body["samples"]
    if not isinstance(stream, str) or not re.fullmatch(r"[a-f0-9]{32}", stream):
        raise ValueError("invalid stream")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 128:
        raise ValueError("invalid samples")
    # 额外时长只用于测速。旧版或精度信息不完整时沿用各行的整秒时间戳。
    elapsed_cs = body.get("elapsed_cs")
    if not isinstance(elapsed_cs, list) or len(elapsed_cs) != len(rows):
        elapsed_cs = None
    cursor = conn.execute("SELECT seq,legacy_lat FROM report_cursor WHERE server_id=? AND stream=?", (sid, stream)).fetchone()
    last = cursor["seq"] if cursor else 0
    result = []
    peak_rx = peak_tx = None
    measured_rx = measured_tx = total_cs = 0
    live_rx = live_tx = live_cs = live_end = 0
    # 本次上报会下发当前间隔，上一轮的休眠保护到此结束。与提交后列表的时限一致。
    live_since = now - offline_after()
    previous = 0
    total_rx = total_tx = 0
    oldest = local_midnight(hourly_window(now)[0])
    for i, row in enumerate(rows):
        if not isinstance(row, list) or len(row) != 5 or any(type(v) is not int for v in row):
            raise ValueError("invalid sample")
        seq, start, end, down, up = row
        if not previous < seq < 2**62 or min(start, end, down, up) < 0:
            raise ValueError("invalid sample values")
        previous = seq
        total_rx += down
        total_tx += up
        if seq <= last:
            continue
        cs = elapsed_cs[i] if elapsed_cs else 0
        if not oldest <= end <= now + 300:
            start = end = now
            cs = 0
        # 测速按单调时钟的百分秒，避免 2.99 秒、3.01 秒被算成 2 秒、4 秒。
        # 分摊账单仍用原始日历时间；无有效时长的流量入账但不混入其他样本的速率。
        duration = end - start
        if type(cs) is not int or not 0 < cs <= 360000:
            cs = duration * 100
        if 0 < cs <= 360000:
            measured_rx += down
            measured_tx += up
            total_cs += cs
            peak_rx = max(peak_rx or 0, down * 100 / cs)
            peak_tx = max(peak_tx or 0, up * 100 / cs)
            # 积压样本仍用于历史平均和峰值。只有最近采集的部分能代表实时带宽。
            if end >= live_since:
                live_rx += down
                live_tx += up
                live_cs += cs
                live_end = max(live_end, min(end, now))
        # 分摊时也不把样本记入未来的小时、周期。
        end = min(end, now)
        # 长期停机时没有中间采样，无法可靠拆分，按采样结束时刻入账。
        if not 0 < duration <= 3600 or start > end:
            start = end
        result.append((start, end, down, up))
    if (total_rx, total_tx) != (rx, tx):
        raise ValueError("sample totals mismatch")
    if result:
        conn.execute("""INSERT INTO report_cursor(server_id,stream,seq) VALUES(?,?,?)
                        ON CONFLICT(server_id,stream) DO UPDATE SET seq=excluded.seq""", (sid, stream, previous))
    history = measured_rx, measured_tx, total_cs / 100
    live = live_rx, live_tx, live_cs / 100, live_end
    return result, (peak_rx, peak_tx), history, live, cursor


def offset_change(lo, hi):
    """在偏移量不同的两个时间戳之间寻找第一个使用新偏移量的秒。"""
    old = datetime.fromtimestamp(lo, TZ).utcoffset()
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if datetime.fromtimestamp(mid, TZ).utcoffset() == old:
            lo = mid
        else:
            hi = mid
    return hi


def hour_slice(start, end):
    dt = datetime.fromtimestamp(start, TZ)
    hour = start - dt.minute * 60 - dt.second
    stop = min(end, hour + 3600)
    # 有些时区在非整点拨钟，或只拨半小时。跳变前后分开记，重复小时由 hourly_stats 合并。
    offset = dt.utcoffset()
    if hour < start and datetime.fromtimestamp(hour, TZ).utcoffset() != offset:
        hour = offset_change(hour, start)
    if stop > start + 1 and datetime.fromtimestamp(stop - 1, TZ).utcoffset() != offset:
        stop = offset_change(start, stop - 1)
    return hour, stop


def credit_traffic(conn, srv, current, sample, touched):
    """按本地小时和实际周期切分，按秒估算边界两侧的份额，整数余量留给最后一段。"""
    start, end, rx, tx = sample
    sid = srv["id"]
    while True:
        hour, stop = hour_slice(start, end)
        cycle = current
        if start < current["start_ts"]:
            cycle = conn.execute("""SELECT * FROM cycles WHERE server_id=? AND closed=1 AND start_ts<=?
                                     AND end_ts>? ORDER BY start_ts DESC,id DESC LIMIT 1""",
                                 (sid, start, start)).fetchone()
            if cycle is None:
                # 样本可能比首个已知周期早。把无归属前缀并入最先相交的非空周期，
                # 仍在该周期末尾切分。全段都不与历史相交时才回退到当前周期。
                cycle = conn.execute("""SELECT * FROM cycles WHERE server_id=? AND closed=1
                                         AND start_ts>? AND start_ts<? AND end_ts>start_ts
                                         ORDER BY start_ts,id LIMIT 1""", (sid, start, end)).fetchone() or current
        if cycle["end_ts"] is not None and cycle["end_ts"] > start:
            stop = min(stop, cycle["end_ts"])
        if stop < end:
            down, up = (n * (stop - start) // (end - start) for n in (rx, tx))
        else:
            down, up = rx, tx
        conn.execute("""INSERT INTO traffic_hourly(server_id,ts,rx,tx) VALUES(?,?,?,?)
                        ON CONFLICT(server_id,ts) DO UPDATE SET rx=rx+excluded.rx, tx=tx+excluded.tx""",
                     (sid, hour, down, up))
        conn.execute("UPDATE cycles SET rx=rx+?, tx=tx+? WHERE id=?", (down, up, cycle["id"]))
        touched.add(cycle["id"])
        if stop >= end:
            break
        start, rx, tx = stop, rx - down, tx - up


def handle_report(token, body, ip=""):
    try:
        rx = int(body.get("rx", 0))
        tx = int(body.get("tx", 0))
    except (TypeError, ValueError):
        return 400, {"error": "bad payload"}
    if rx < 0 or tx < 0 or rx > MAX_DELTA or tx > MAX_DELTA:
        return 400, {"error": "delta out of range"}
    iface = str(body.get("iface", ""))[:32]
    host = str(body.get("hostname", ""))[:64]
    now = int(time.time())
    if not TOKEN_RE.fullmatch(token or ""):
        return 401, {"error": "invalid token"}
    after_commit = []
    with txn(after_commit) as conn:
        srv = conn.execute("SELECT * FROM servers WHERE token=?", (token,)).fetchone()
        if srv is None:
            return 401, {"error": "invalid token"}
        if body.get("ip_only"):
            # 双栈机器的 Agent 每 10 分钟分别用 IPv4、IPv6 各发一次，只用来记地址，不碰流量和在线状态
            note_ip(conn, srv, ip, now, after_commit)
            return 200, {"ok": True}
        try:
            samples, (peak_rx, peak_tx), measured, live, cursor = report_samples(conn, srv["id"], body, now, rx, tx)
        except ValueError as e:
            return 400, {"error": str(e)}
        interval = current_interval()
        record_latency(conn, srv["id"], body, now, cursor)
        if samples:
            cyc = ensure_cycle(conn, srv, now)
            touched = set()
            for sample in samples:
                credit_traffic(conn, srv, cyc, sample, touched)
        if srv["alive_state"] != "online":
            conn.execute("UPDATE servers SET alive_state='online' WHERE id=?", (srv["id"],))
            if srv["alive_state"] == "offline" and srv["notify_offline"] and OFFLINE_NOTIFY:
                after_commit.append(partial(record_recovery, srv["id"], now - srv["last_seen"]))
        # 满批丢确认后重试，Agent 会重采系统快照并把本次响应当作挂载表、静态信息的确认。
        # 只接受最新批次的快照，避免更早的重复请求覆盖新数据；历史指标仍按流量批次去重。
        if samples or body["samples"][-1][0] == cursor["seq"]:
            raw_sys = body.get("sys")
            cached = isinstance(raw_sys, dict) and raw_sys.get("mounts") == "cached"
            sysd = parse_sys(raw_sys, _loads(srv["metrics"]) if cached else None)
            if sysd:
                conn.execute("UPDATE servers SET metrics=? WHERE id=?", (json.dumps(sysd), srv["id"]))
            info = parse_info(body.get("info"))
            if info:
                conn.execute("UPDATE servers SET sysinfo=? WHERE id=?", (json.dumps(info, ensure_ascii=False), srv["id"]))
        if not samples:
            # 重发可刷新心跳，但不能延长旧测速的有效期。重启后若没有测速时间则等待新样本。
            measured_at = LAST_REPORT.get(srv["id"])
            valid = fresh_report(now, measured_at, offline_after(srv["last_interval"]))
            conn.execute("UPDATE servers SET last_seen=?, last_interval=?, rate_valid=? WHERE id=?",
                         (now, interval, srv["rate_valid"] if valid else 0, srv["id"]))
            return 200, {"ok": True, "interval": interval, "probes": probes_for(conn, srv["id"])}
        rx, tx, elapsed = measured
        t = time.time()
        if live is None:
            # 切回旧协议时，上一笔补报的采集时间可能早于实际接收时间。
            gap = t - max(LAST_REPORT.get(srv["id"], 0), srv["last_seen"])
            elapsed = gap if 0.5 <= gap <= 3600 else 0
            if not elapsed:
                rx = tx = 0  # 旧 Agent 首报的流量已入账，不能混入下一次的速率。
            else:
                peak_rx, peak_tx = rx / elapsed, tx / elapsed
            live = rx, tx, elapsed, t
        live_rx, live_tx, live_elapsed, measured_at = live
        rr, rt = (live_rx / live_elapsed, live_tx / live_elapsed) if live_elapsed else (0, 0)
        ver = str(body.get("agent", ""))
        ver = ver if re.fullmatch(r"[0-9a-f]{12}", ver) else ""     # 旧版 Agent 不带版本号
        conn.execute("""UPDATE servers SET last_seen=?, rate_rx=?, rate_tx=?, iface=?, hostname=?, public_ip=?, agent_ver=?,
                          last_interval=?, rate_valid=?, peak_rx=?, peak_tx=? WHERE id=?""",
                     (now, rr, rt, iface, host, ip[:64], ver, interval, int(live_elapsed > 0),
                      srv["peak_rx"] if peak_rx is None else max(peak_rx, srv["peak_rx"] or 0),
                      srv["peak_tx"] if peak_tx is None else max(peak_tx, srv["peak_tx"] or 0), srv["id"]))
        if ip:
            note_ip(conn, srv, ip, now, after_commit)
        point = None
        if sysd:
            m = now - now % 60
            # n 只计有效 CPU 样本。其他指标照常记录，实测 0% 也应计入均值。
            conn.execute("""INSERT INTO metrics_minute(server_id,ts,cpu_sum,n,load1,mem_used,mem_total,swap_used,swap_total,
                              disk_used,disk_total,tcp,udp,procs,rx,tx,elapsed) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(server_id,ts) DO UPDATE SET cpu_sum=cpu_sum+excluded.cpu_sum, n=n+excluded.n,
                              load1=excluded.load1, mem_used=excluded.mem_used, mem_total=excluded.mem_total,
                              swap_used=excluded.swap_used, swap_total=excluded.swap_total, disk_used=excluded.disk_used,
                              disk_total=excluded.disk_total, tcp=excluded.tcp, udp=excluded.udp, procs=excluded.procs,
                              rx=rx+excluded.rx, tx=tx+excluded.tx, elapsed=elapsed+excluded.elapsed""",
                         (srv["id"], m, sysd["cpu"] or 0, int(sysd["cpu"] is not None),
                          sysd["load"][0], sysd["mem_used"], sysd["mem_total"],
                          sysd["swap_used"], sysd["swap_total"], sysd["disk_used"], sysd["disk_total"],
                          sysd["tcp"], sysd["udp"], sysd["procs"], rx, tx, elapsed))
            point = {"ts": round(t, 1), "cpu": sysd["cpu"], "load1": sysd["load"][0],
                     "mem_used": sysd["mem_used"], "mem_total": sysd["mem_total"],
                     "swap_used": sysd["swap_used"], "swap_total": sysd["swap_total"],
                     "disk_used": sysd["disk_used"], "disk_total": sysd["disk_total"],
                     "rx_rate": rr if live_elapsed else None, "tx_rate": rt if live_elapsed else None,
                     "tcp": sysd["tcp"], "udp": sysd["udp"], "procs": sysd["procs"]}
        after_commit.append(partial(publish_sample, srv["id"], measured_at, point))
        # 同批可能跨周期，按最终用量逐周期检查，通知仍在事务提交后发送。
        for cycle_id in sorted(touched):
            cyc = conn.execute("SELECT * FROM cycles WHERE id=?", (cycle_id,)).fetchone()
            check_alert(conn, srv, cyc, after_commit)
        probes = probes_for(conn, srv["id"])
    # Agent 按 interval 调整上报间隔，按 probes 更新延迟探测任务
    return 200, {"ok": True, "interval": interval, "probes": probes}


# ---------------------------------------------------------------- 延迟监测
# 面板只把“探测目标”交给 Agent（类型、主机、端口、间隔），Agent 自己用 ping 或 TCP 连接测量。
# 目标主机严格校验：只能是 IP 或普通域名，不能以 - 开头（防止被当成 ping 的参数）。

HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")


def valid_probe_host(h):
    if not isinstance(h, str) or not h:
        return False
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        return bool(HOSTNAME_RE.match(h))


def clean_latency_input(b, *, restoring=False):
    for k in ("name", "kind", "host", "port", "interval"):
        if isinstance(b.get(k), (dict, list)):
            raise ValueError(f"字段 {k} 格式错误")
    name = re.sub(r"[\x00-\x1f]", "", str(b.get("name") or "")).strip()
    host = str(b.get("host") or "").strip().strip("[]").lower()
    if "%" in host and not restoring:
        raise ValueError("暂不支持带接口标识的 IPv6 地址，请使用无作用域后缀的地址或域名")
    if not valid_probe_host(host):
        raise ValueError("目标须为 IP 或域名，例如 1.1.1.1、2606:4700::1111、example.com")
    # 未填别名时会保存完整域名。编辑或还原时不能将其当作自定义别名截断。
    if name != host:
        name = name[:40]
    kind = b.get("kind") or "icmp"
    if kind not in ("icmp", "tcp"):
        raise ValueError("测试方式无效")
    port = 0
    if kind == "tcp":
        try:
            port = int(b.get("port"))
        except (TypeError, ValueError):
            raise ValueError("TCP 测试需要端口（1–65535）")
        if not 1 <= port <= 65535:
            raise ValueError("端口须在 1–65535")
    try:
        interval = int(b.get("interval") or 60)
    except (TypeError, ValueError):
        raise ValueError("间隔无效")
    if interval not in LATENCY_INTERVALS:
        raise ValueError("间隔须为 " + "、".join(map(str, LATENCY_INTERVALS)) + " 秒之一")
    ids = b.get("servers", [])
    if not isinstance(ids, list) or not all(type(i) is int and 0 < i < 2 ** 62 for i in ids) or len(ids) > 10000:
        raise ValueError("服务器列表无效")
    return {"name": name or host, "kind": kind, "host": host, "port": port, "interval": interval}, sorted(set(ids))


# ---------------------------------------------------------------- 分组（一台服务器可以在多个分组里）

def clean_group_input(b):
    if isinstance(b.get("name"), (dict, list)):
        raise ValueError("分组名称格式错误")
    name = re.sub(r"[\x00-\x1f<>]", "", str(b.get("name") or "")).strip()
    if not 1 <= len(name) <= 20:
        raise ValueError("分组名称须为 1–20 个字符")
    ids = b.get("servers", [])
    if not isinstance(ids, list) or len(ids) > 10000 or not all(type(i) is int and 0 < i < 2 ** 62 for i in ids):
        raise ValueError("服务器列表无效")
    return name, sorted(set(ids))


def list_groups(conn):
    groups = [{"id": r[0], "name": r[1], "servers": []} for r in conn.execute("SELECT id, name FROM server_groups ORDER BY sort, id")]
    idx = {g["id"]: g for g in groups}
    for gid, sid in conn.execute("SELECT group_id, server_id FROM group_members ORDER BY server_id"):
        if gid in idx:
            idx[gid]["servers"].append(sid)
    return groups


def set_group_members(conn, gid, ids):
    conn.execute("DELETE FROM group_members WHERE group_id=?", (gid,))
    conn.executemany("INSERT OR IGNORE INTO group_members(group_id, server_id) SELECT ?, id FROM servers WHERE id=?",
                     [(gid, i) for i in ids])


def set_server_groups(conn, sid, ids):
    if not isinstance(ids, list) or len(ids) > MAX_GROUPS * 2 or not all(type(i) is int and 0 < i < 2 ** 62 for i in ids):
        raise ValueError("分组列表无效")
    conn.execute("DELETE FROM group_members WHERE server_id=?", (sid,))
    conn.executemany("INSERT OR IGNORE INTO group_members(group_id, server_id) SELECT id, ? FROM server_groups WHERE id=?",
                     [(sid, g) for g in set(ids)])


def latency_tasks(conn):
    tasks = [dict(r) for r in conn.execute("SELECT id, name, kind, host, port, interval FROM latency_tasks ORDER BY sort, id")]
    assign = collections.defaultdict(list)
    for r in conn.execute("SELECT task_id, server_id FROM latency_targets"):
        assign[r[0]].append(r[1])
    for t in tasks:
        t["servers"] = sorted(assign.get(t["id"], []))
    return tasks


def set_task_servers(conn, tid, ids):
    conn.execute("DELETE FROM latency_targets WHERE task_id=?", (tid,))
    conn.executemany("INSERT OR IGNORE INTO latency_targets(task_id, server_id) SELECT ?, id FROM servers WHERE id=?",
                     [(tid, i) for i in ids])


def probes_for(conn, sid):
    """下发给 Agent 的探测任务：id,类型,主机,端口,间隔;…（只含安全字符，Agent 不用解析 JSON）"""
    rows = conn.execute("""SELECT t.id, t.kind, t.host, t.port, t.interval FROM latency_tasks t
                           JOIN latency_targets g ON g.task_id=t.id WHERE g.server_id=? ORDER BY t.id""", (sid,)).fetchall()
    # 已保存的带作用域 IPv6 地址保留历史，但不能让它影响同批其他任务。
    return ";".join(f"{r[0]},{r[1]},{r[2]},{r[3]},{r[4]}" for r in rows
                    if valid_probe_host(r[2]) and "%" not in r[2])


def legacy_latency(conn, sid, body, cursor, items):
    """六字段 Agent 没有探测时间。仅在流量序号重叠且队列前缀完全相同时跳过旧前缀。"""
    rows = body.get("samples")
    if not rows:
        return items
    saved = cursor["legacy_lat"] if cursor else ""
    if not items and not saved:
        return []

    def signature(batch):
        if not batch:
            return ""
        raw = json.dumps(batch, separators=(",", ":")).encode()
        return f"{len(batch)}:" + hashlib.sha256(raw).hexdigest()

    skip = 0
    if cursor and rows[0][0] <= cursor["seq"]:
        if rows[-1][0] < cursor["seq"]:
            return []
        if saved:
            count = int(saved.split(":")[0])
            if signature(items[:count]) == saved:
                skip = count
            elif rows[-1][0] == cursor["seq"]:
                return []
    new = signature(items)
    if new != saved:
        conn.execute("UPDATE report_cursor SET legacy_lat=? WHERE server_id=? AND stream=?",
                     (new, sid, body["stream"]))
    return items[skip:]


def record_latency(conn, sid, body, now, cursor):
    """[任务id, 发出, 收到, 平均ms, 抖动ms, 最大ms, 可选的完成秒]，收到为 -1 表示探测出错。"""
    items = body.get("lat")
    items = items[:MAX_LAT_ITEMS] if isinstance(items, list) else []
    legacy = [it for it in items if isinstance(it, list) and len(it) == 6]
    stamped = [it for it in items if isinstance(it, list) and len(it) == 7]
    pending = legacy_latency(conn, sid, body, cursor, legacy) + stamped
    if not pending:
        return
    allowed = {r[0] for r in conn.execute("SELECT task_id FROM latency_targets WHERE server_id=?", (sid,))}
    for it in pending:
        tid = it[0]
        if type(tid) is not int or tid not in allowed:
            continue
        ts = it[6] if len(it) == 7 else now
        if type(ts) is not int or not now - LATENCY_KEEP_DAYS * 86400 <= ts <= now + 300:
            continue
        # Agent 每个任务每秒最多一个文件。分钟内 60 个位标记已入账的秒，随分钟记录一起清理。
        m = ts - ts % 60
        bit = 1 << (ts % 60) if len(it) == 7 else 0
        sent, recv = _num(it[1], 0, 1000), _num(it[2], -1, 1000)
        avg, jit, mx = _num(it[3], 0, 60000), _num(it[4], 0, 60000), _num(it[5], 0, 60000)
        if sent is None or recv is None:
            continue
        sent, recv = int(sent), int(recv)
        err = 1 if recv < 0 else 0
        recv = max(0, min(recv, sent))
        ok = recv > 0 and avg is not None
        conn.execute("""INSERT INTO latency_minute(server_id, task_id, ts, sent, lost, rtt_sum, rtt_n, jitter_sum, rtt_max, err, seen_seconds)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(server_id, task_id, ts) DO UPDATE SET sent=sent+excluded.sent, lost=lost+excluded.lost,
                          rtt_sum=rtt_sum+excluded.rtt_sum, rtt_n=rtt_n+excluded.rtt_n, jitter_sum=jitter_sum+excluded.jitter_sum,
                          rtt_max=MAX(COALESCE(rtt_max, 0), COALESCE(excluded.rtt_max, 0)), err=err+excluded.err,
                          seen_seconds=seen_seconds | excluded.seen_seconds
                        WHERE (seen_seconds & excluded.seen_seconds)=0""",
                     (sid, tid, m, 0 if err else sent, 0 if err else sent - recv, avg if ok else 0, 1 if ok else 0,
                      (jit or 0) if ok else 0, (mx or avg) if ok else None, err, bit))


LAT_RANGES = {"1h": 3600, "6h": 6 * 3600, "12h": 12 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}


def minute_bucket(span, target):
    """向上取整到完整分钟。以固定时间网格分桶，首尾可各有一个不完整桶。"""
    unit = target * 60
    return max(1, (span + unit - 1) // unit) * 60


def latency_series(conn, sid, qs, now):
    """按区间分桶（最多约 300 个点）：每个任务的平均延迟、丢包率、抖动、峰值"""
    rng = qs.get("range", ["1h"])[0]
    if rng == "custom":
        try:
            start, end = int(qs["start"][0]), int(qs["end"][0])
        except (KeyError, ValueError):
            raise ValueError("自定义区间无效")
        start = max(start, now - LATENCY_KEEP_DAYS * 86400)
        end = min(end, now)
        if end - start < 300:
            raise ValueError("自定义区间至少 5 分钟")
    else:
        end = now
        start = now - LAT_RANGES.get(rng, 3600)
    bucket = minute_bucket(end - start, 300)
    tasks = [dict(r) for r in conn.execute("""SELECT t.id, t.name, t.kind, t.host, t.port, t.interval FROM latency_tasks t
                                              JOIN latency_targets g ON g.task_id=t.id WHERE g.server_id=? ORDER BY t.sort, t.id""", (sid,))]
    rows = conn.execute(f"""SELECT task_id, (ts / {bucket}) * {bucket} AS b, SUM(sent) s, SUM(lost) l, SUM(rtt_sum) rs,
                                   SUM(rtt_n) rn, SUM(jitter_sum) js, MAX(rtt_max) mx, SUM(err) e
                            FROM latency_minute WHERE server_id=? AND ts>=? AND ts<=? GROUP BY task_id, b ORDER BY b""",
                        (sid, start, end)).fetchall()
    series = collections.defaultdict(list)
    tot = collections.defaultdict(lambda: [0, 0, 0.0, 0, 0.0])
    for r in rows:
        avg = r["rs"] / r["rn"] if r["rn"] else None
        loss = r["l"] / r["s"] * 100 if r["s"] else None
        jit = r["js"] / r["rn"] if r["rn"] else None
        series[r["task_id"]].append([max(start, r["b"]), avg, loss, jit, r["mx"] if r["rn"] else None, 1 if r["e"] and not r["s"] else 0])
        t = tot[r["task_id"]]
        t[0] += r["s"]; t[1] += r["l"]; t[2] += r["rs"]; t[3] += r["rn"]; t[4] += r["js"]
    for t in tasks:
        pts, s = series.get(t["id"], []), tot.get(t["id"])
        # “当前”始终读区间内最后一分钟，避免长区间的时间桶掩盖最近的超时或探测失败。
        last = conn.execute("""SELECT sent,lost,rtt_sum,rtt_n,err FROM latency_minute
                               WHERE server_id=? AND task_id=? AND ts BETWEEN ? AND ?
                               ORDER BY ts DESC LIMIT 1""", (sid, t["id"], start, end)).fetchone()
        t["points"] = pts
        t["stats"] = {"last": last["rtt_sum"] / last["rtt_n"] if last and last["rtt_n"] else None,
                      "last_loss": last["lost"] / last["sent"] * 100 if last and last["sent"] else None,
                      "avg": s[2] / s[3] if s and s[3] else None,
                      "loss": s[1] / s[0] * 100 if s and s[0] else None,
                      "jitter": s[4] / s[3] if s and s[3] else None,
                      "error": bool(last and last["err"] and not last["sent"])}
    return {"start": start, "end": end, "bucket": bucket, "tasks": tasks}


def today_start(now):
    return local_midnight(datetime.fromtimestamp(now, TZ).date())


def attach_card_metrics(conn, servers, now):
    """首页复用最近的实时采样和已分配的探测结果，不触发新探测。"""
    by_id = {s["id"]: s for s in servers}
    for sid, s in by_id.items():
        s["latency"] = {"count": 0, "tasks": []}
        s["rate_history"] = history = []
        if s["online"]:
            for p in reversed(RECENT.get(sid, ())):
                if p["ts"] < now - 900 or len(history) == 16:
                    break
                if p["ts"] <= now + 1 and p["rx_rate"] is not None and p["tx_rate"] is not None:
                    history.append([round(p["rx_rate"], 2), round(p["tx_rate"], 2)])
            history.reverse()

    # 每个目标按主键定位不晚于当前时间的最后一分钟。若它早于曲线起点，
    # 整个区间也只会读到这一行，无需扫描全部历史。左连接保留从未探测的目标。
    chart_start = now - 900
    rows = conn.execute("""
        WITH targets AS (
            SELECT g.server_id, t.id, t.name, t.interval,
                   COUNT(*) OVER (PARTITION BY g.server_id) AS total,
                   ROW_NUMBER() OVER (PARTITION BY g.server_id ORDER BY t.sort,t.id) AS pos
            FROM latency_targets g JOIN latency_tasks t ON t.id=g.task_id
        )
        SELECT t.*, m.ts, m.sent, m.lost, m.rtt_sum, m.rtt_n, m.err
        FROM targets t LEFT JOIN latency_minute m
          ON m.server_id=t.server_id AND m.task_id=t.id AND m.ts BETWEEN (
              SELECT MIN(p.ts, :chart_start) FROM latency_minute p
              WHERE p.server_id=t.server_id AND p.task_id=t.id AND p.ts<=:now
              ORDER BY p.ts DESC LIMIT 1
          ) AND :now
        WHERE t.pos<=3 ORDER BY t.server_id,t.pos,m.ts DESC
    """, {"chart_start": chart_start, "now": now})
    for row in rows:
        s = by_id[row["server_id"]]
        latency = s["latency"]
        latency["count"] = row["total"]
        tasks = latency["tasks"]
        latest = not tasks or tasks[-1]["id"] != row["id"]
        if latest:
            tasks.append({"id": row["id"], "name": row["name"], "last": None,
                          "last_loss": None, "error": False, "points": []})
        if row["ts"] is None:
            continue
        task = tasks[-1]
        avg = round(row["rtt_sum"] / row["rtt_n"], 2) if row["rtt_n"] else None
        loss = round(100 * row["lost"] / row["sent"], 2) if row["sent"] else None
        if row["ts"] >= chart_start:
            task["points"].insert(0, [row["ts"], avg, loss])  # 还原曲线时间顺序，最多 16 点
        if not latest or not s["online"]:
            continue
        # 与详情页一样只看最后一分钟，包括超时和探测错误。过期结果不参与实时均值。
        age = now - row["ts"]
        error = bool(row["err"] and not row["sent"])
        if age <= 2 * row["interval"] + 60:
            task.update(last=avg, last_loss=loss, error=error)
        elif age <= LAT_RANGES["1h"]:
            task["recent"] = {"last": avg, "last_loss": loss, "error": error, "age_min": age // 60}
        else:
            task["has_history"] = True


def _loads(v):
    try:
        return json.loads(v) if v else None
    except ValueError:
        return None


def server_summary(conn, srv, now):
    cyc = ensure_cycle(conn, srv, now)
    # 小时明细会过期，周期账单永久保留。沿用当前周期读数，按索引取已结周期，
    # 用 Python 整数累加，避免 SQLite SUM 超过有符号 64 位或 TOTAL 损失精度。
    total_rx, total_tx = cyc["rx"], cyc["tx"]
    for rx, tx in conn.execute("SELECT rx, tx FROM cycles WHERE server_id=? AND closed=1", (srv["id"],)):
        total_rx += rx
        total_tx += tx
    t0 = today_start(now)
    m0 = local_midnight(datetime.fromtimestamp(now, TZ).date().replace(day=1))
    bounds = (srv["id"], m0, now)
    try:
        td = conn.execute("""SELECT COALESCE(SUM(CASE WHEN ts>=? THEN rx END),0) rx,
                                    COALESCE(SUM(CASE WHEN ts>=? THEN tx END),0) tx,
                                    COALESCE(SUM(rx),0) mrx, COALESCE(SUM(tx),0) mtx
                             FROM traffic_hourly WHERE server_id=? AND ts BETWEEN ? AND ?""",
                          (t0, t0, *bounds)).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) != "integer overflow":
            raise
        # 保留常规 SQL 聚合性能。仅超出 64 位时用 Python 整数逐行累加，避免浮点舍入。
        td = {"rx": 0, "tx": 0, "mrx": 0, "mtx": 0}
        for ts, rx, tx in conn.execute("SELECT ts,rx,tx FROM traffic_hourly "
                                       "WHERE server_id=? AND ts BETWEEN ? AND ?", bounds):
            td["mrx"] += rx
            td["mtx"] += tx
            if ts >= t0:
                td["rx"] += rx
                td["tx"] += tx
    limit = offline_after(srv["last_interval"])
    online = fresh_report(now, srv["last_seen"], limit)
    # 重发也会更新 last_seen，重启后在收到新测速样本前不能用它代替测速时间。
    measured = online and srv["rate_valid"] and fresh_report(now, LAST_REPORT.get(srv["id"]), limit)
    ip4 = srv["ip4"] if now - srv["ip4_at"] <= IP_FRESH else ""
    ip6 = srv["ip6"] if now - srv["ip6_at"] <= IP_FRESH else ""
    # 兼容字段也遵循双栈地址的过期规则，早期数据库没有分协议时间戳时按上报时间判断。
    legacy_ip = not (srv["ip4_at"] or srv["ip6_at"]) and now - srv["last_seen"] <= IP_FRESH
    ip = srv["public_ip"] if legacy_ip or srv["public_ip"] in (ip4, ip6) else ""
    return {
        "id": srv["id"], "name": srv["name"], "note": srv["note"], "notify_offline": bool(srv["notify_offline"]),
        "quota_gb": srv["quota_gb"], "billing": srv["billing"], "expires_on": srv["expires_on"],
        "reset_type": srv["reset_type"], "reset_day": srv["reset_day"],
        "interval_days": srv["interval_days"], "anchor": srv["anchor"] or anchor_date(srv).isoformat(),
        "online": online, "last_seen": srv["last_seen"],
        "rate_rx": srv["rate_rx"] if measured else None, "rate_tx": srv["rate_tx"] if measured else None,
        "peak_rx": srv["peak_rx"], "peak_tx": srv["peak_tx"],
        "iface": srv["iface"], "hostname": srv["hostname"],
        "ip": ip, "country": srv["country"] or srv["geo_country"],
        "agent_ver": srv["agent_ver"],
        # 上报过、且版本号和面板固定的不一致（旧版不带版本号）就提示更新
        "agent_outdated": bool(srv["last_seen"] and AGENT_PIN and AGENT_PIN["agent_ver"]
                               and srv["agent_ver"] != AGENT_PIN["agent_ver"]),
        "ip4": ip4, "ip6": ip6,
        "country_manual": srv["country"], "country_auto": srv["geo_country"],
        "sys": _loads(srv["metrics"]), "info": _loads(srv["sysinfo"]),
        "today": {"rx": td["rx"], "tx": td["tx"]},
        "month": {"rx": td["mrx"], "tx": td["mtx"]},
        "total": {"rx": total_rx, "tx": total_tx},
        "cycle": {"id": cyc["id"], "start": cyc["start_ts"], "end": cyc["end_ts"],
                  "rx": cyc["rx"], "tx": cyc["tx"], "used": billed(cyc["rx"], cyc["tx"], srv["billing"])},
    }


METRIC_RANGES = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400}


def metrics_series(conn, sid, rng, now):
    """实时：内存里的原始采样；其他：分钟数据按区间分桶，最多约 240 个点"""
    if rng == "live" or rng not in METRIC_RANGES:
        pts = RECENT.get(sid)
        if pts:
            # 回拨后只展示可信时间点。全部在未来时也不回退到可能包含这些点的同一分钟聚合。
            return [p for p in pts if p["ts"] <= now + 1]
        rng = "1h"
    span = METRIC_RANGES[rng]
    start = now - span
    bucket = minute_bucket(span, 240)
    rows = conn.execute(f"""
        SELECT (ts / {bucket}) * {bucket} AS b, SUM(cpu_sum) / NULLIF(SUM(n), 0) AS cpu, AVG(load1) AS load1,
               AVG(mem_used) AS mem_used, MAX(mem_total) AS mem_total, AVG(swap_used) AS swap_used,
               MAX(swap_total) AS swap_total, AVG(disk_used) AS disk_used, MAX(disk_total) AS disk_total,
               AVG(tcp) AS tcp, AVG(udp) AS udp, AVG(procs) AS procs,
               TOTAL(CASE WHEN elapsed>0 THEN rx END) / NULLIF(SUM(elapsed), 0) AS rx_rate,
               TOTAL(CASE WHEN elapsed>0 THEN tx END) / NULLIF(SUM(elapsed), 0) AS tx_rate
        FROM metrics_minute WHERE server_id=? AND ts BETWEEN ? AND ? GROUP BY b ORDER BY b""", (sid, start, now)).fetchall()
    return [{"ts": max(start, r["b"]), **{k: r[k] for k in r.keys() if k != "b"}} for r in rows]


def network_trend(conn, gid, hours, now):
    """每台机器先按自身采样时长求平均速率，再按时间段汇总。"""
    if hours not in (1, 6, 24) or not 0 <= gid < 2 ** 62:
        raise ValueError("时段或分组无效")
    step = {1: 60, 6: 180, 24: 720}[hours]
    end = now - now % step
    start = end - hours * 3600
    # 利用 (server_id, ts) 索引查询，空分组返回空序列。
    ids = "SELECT server_id FROM group_members WHERE group_id=?" if gid else "SELECT id FROM servers"
    rows = conn.execute(f"""
        SELECT b, SUM(down), SUM(up), AVG(cpu), MAX(cpu) FROM (
            SELECT ts / ? * ? AS b, TOTAL(CASE WHEN elapsed>0 THEN rx END) / NULLIF(SUM(elapsed), 0) AS down,
                   TOTAL(CASE WHEN elapsed>0 THEN tx END) / NULLIF(SUM(elapsed), 0) AS up,
                   TOTAL(cpu_sum) / NULLIF(SUM(n), 0) AS cpu
            FROM metrics_minute WHERE server_id IN ({ids}) AND ts BETWEEN ? AND ?
            GROUP BY server_id, b
        ) GROUP BY b ORDER BY b""", (step, step, *((gid,) if gid else ()), start, now))
    points, cpu = [], []
    for t, rx, tx, mean, peak in rows:
        if rx is not None and tx is not None:
            points.append([t, round(rx), round(tx)])
        if mean is not None:
            cpu.append([t, round(mean, 1), round(peak, 1)])
    return {"start": start, "step": step, "points": points, "cpu": cpu}


def _parse_day(v):
    # Python 3.11 起 fromisoformat 也接受紧凑日期和 ISO 周日期，接口只接收日历日期。
    if not isinstance(v, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", v):
        raise ValueError("日期格式须为 YYYY-MM-DD")
    d = date.fromisoformat(v)
    if not 2000 <= d.year <= 2200:
        raise ValueError("日期超出范围")
    return d


def hourly_window(now):
    """查询、清理和补报都按面板时区的日历日计算，夏令时换回时不能提前删掉首小时。"""
    today = datetime.fromtimestamp(now, TZ).date()
    return today - timedelta(days=HOURLY_KEEP_DAYS - 1), today


def check_hourly_retention(start_d, now, end_d=None):
    earliest, today = hourly_window(now)
    if start_d < earliest:
        raise ValueError(f"查询包含已过期的明细，请从 {earliest.isoformat()} 起查询。更早的用量请查看历史周期。")
    if (end_d or start_d) > today:
        raise ValueError(f"查询日期不能晚于面板今天（{today.isoformat()}）")


def parse_range(qs, now):
    """start/end 为 YYYY-MM-DD（含首尾两天）；没给时用 days 往回推"""
    if "start" in qs or "end" in qs:
        if not qs.get("start") or not qs.get("end"):
            raise ValueError("请同时提供开始日期和结束日期")
        start_d = _parse_day(qs["start"][0])
        end_d = _parse_day(qs["end"][0])
        if end_d < start_d:
            raise ValueError("结束日期不能早于开始日期")
        if (end_d - start_d).days + 1 > MAX_RANGE_DAYS:
            raise ValueError(f"区间最长 {MAX_RANGE_DAYS} 天")
        check_hourly_retention(start_d, now, end_d)
        return start_d, end_d
    days = max(1, min(int(qs.get("days", ["30"])[0]), MAX_RANGE_DAYS))
    end_d = datetime.fromtimestamp(now, TZ).date()
    return end_d - timedelta(days=days - 1), end_d


def hourly_bounds(start_d, end_d, now):
    """自然日区间左闭右开。与首页一致，时钟回拨后先隐藏未来小时桶，保留当前秒。"""
    stop = local_midnight(end_d + timedelta(days=1))
    return local_midnight(start_d), min(stop, now + 1) if now is not None else stop


def range_totals(conn, start_d, end_d, now=None):
    t0, t1 = hourly_bounds(start_d, end_d, now)
    try:
        rows = conn.execute("SELECT server_id, COALESCE(SUM(rx),0) rx, COALESCE(SUM(tx),0) tx FROM traffic_hourly "
                            "WHERE ts>=? AND ts<? GROUP BY server_id", (t0, t1)).fetchall()
        sums = {r["server_id"]: (r["rx"], r["tx"]) for r in rows}
    except sqlite3.OperationalError as exc:
        if str(exc) != "integer overflow":
            raise
        sums = {}
        for sid, rx, tx in conn.execute("SELECT server_id,rx,tx FROM traffic_hourly WHERE ts>=? AND ts<?", (t0, t1)):
            down, up = sums.get(sid, (0, 0))
            sums[sid] = down + rx, up + tx
    out = []
    for srv in conn.execute("SELECT id, name, billing FROM servers ORDER BY sort, id").fetchall():
        rx, tx = sums.get(srv["id"], (0, 0))
        out.append({"id": srv["id"], "name": srv["name"], "billing": srv["billing"],
                    "rx": rx, "tx": tx, "used": billed(rx, tx, srv["billing"])})
    return out


def daily_stats(conn, sid, start_d, end_d, now=None):
    days = (end_d - start_d).days + 1
    rows = conn.execute("SELECT ts, rx, tx FROM traffic_hourly WHERE server_id=? AND ts>=? AND ts<?",
                        (sid, *hourly_bounds(start_d, end_d, now))).fetchall()
    agg = {}
    for r in rows:
        d = datetime.fromtimestamp(r["ts"], TZ).date().isoformat()
        a = agg.setdefault(d, [0, 0])
        a[0] += r["rx"]
        a[1] += r["tx"]
    out = []
    for i in range(days):
        d = (start_d + timedelta(days=i)).isoformat()
        rx, tx = agg.get(d, (0, 0))
        out.append({"date": d, "rx": rx, "tx": tx})
    return out


def hourly_stats(conn, sid, day_str, now=None):
    d = _parse_day(day_str)
    if now is not None:
        check_hourly_retention(d, now)
    rows = conn.execute("SELECT ts, rx, tx FROM traffic_hourly WHERE server_id=? AND ts>=? AND ts<?",
                        (sid, *hourly_bounds(d, d, now))).fetchall()
    agg = {}
    for r in rows:
        h = datetime.fromtimestamp(r["ts"], TZ).hour
        a = agg.setdefault(h, [0, 0])
        a[0] += r["rx"]
        a[1] += r["tx"]
    return [{"hour": h, "rx": agg.get(h, (0, 0))[0], "tx": agg.get(h, (0, 0))[1]} for h in range(24)]


VALID_BILLING = {"sum", "out", "in", "max"}
VALID_RESET = {"monthly", "interval", "manual"}


SERVER_FIELDS = ("name", "note", "quota_gb", "billing", "reset_type", "reset_day", "interval_days", "country", "anchor",
                 "notify_offline", "expires_on")


def valid_expiry(value):
    # 到期日只用于展示，与流量重置时间相互独立。
    if value == "":
        return True
    try:
        return isinstance(value, str) and len(value) == 10 and _parse_day(value).isoformat() == value
    except ValueError:
        return False


def clean_server_input(b, partial=False):
    out = {}
    for k in SERVER_FIELDS:                     # 字段只能是字符串、数字、布尔或 null，不能是数组/对象
        if isinstance(b.get(k), (dict, list)):
            raise ValueError(f"字段 {k} 格式错误")
    if "name" in b or not partial:
        name = str(b.get("name", "")).strip()[:64]
        if not name:
            raise ValueError("名称不能为空")
        out["name"] = name
    if "note" in b:
        out["note"] = str(b["note"])[:200]
    if "expires_on" in b:
        if not valid_expiry(b["expires_on"]):
            raise ValueError("到期日期须为 2000–2200 年间的 YYYY-MM-DD，或留空")
        out["expires_on"] = b["expires_on"]
    if "quota_gb" in b or not partial:
        q = float(b.get("quota_gb") or 0)
        if not 0 <= q <= MAX_QUOTA_GB:          # 也挡掉 NaN / Infinity（会让网页无法解析数据）
            raise ValueError(f"额度须在 0–{MAX_QUOTA_GB:g} GB")
        out["quota_gb"] = q
    if "billing" in b or not partial:
        v = b.get("billing", "sum")
        if v not in VALID_BILLING:
            raise ValueError("计费方式无效")
        out["billing"] = v
    if "reset_type" in b or not partial:
        v = b.get("reset_type", "monthly")
        if v not in VALID_RESET:
            raise ValueError("重置方式无效")
        out["reset_type"] = v
    if "reset_day" in b or not partial:
        d = int(b.get("reset_day") or 1)
        if not 1 <= d <= 31:
            raise ValueError("重置日须在 1–31")
        out["reset_day"] = d
    if "interval_days" in b or not partial:
        n = int(b.get("interval_days") or 30)
        if not 1 <= n <= 3650:
            raise ValueError("间隔天数须在 1–3650")
        out["interval_days"] = n
    if "country" in b:
        c = str(b.get("country") or "").strip().upper()
        if c and not re.fullmatch(r"[A-Z]{2}", c):
            raise ValueError("地区请填两位国家代码，例如 SG、HK、US")
        out["country"] = c
    if "notify_offline" in b:
        out["notify_offline"] = 1 if b["notify_offline"] in (True, 1, "1", "on", "true") else 0
    if "anchor" in b:
        a = b.get("anchor") or None
        if a:
            a = _parse_day(str(a)).isoformat()
        out["anchor"] = a
    return out


def apply_rule_change(conn, cyc, now):
    """规则变更后：当前周期保留起点，按新规则重算结束点"""
    srv = conn.execute("SELECT * FROM servers WHERE id=?", (cyc["server_id"],)).fetchone()
    # 额度或计费方式改了：告警等级按新额度重算，调高额度后到 80%/95%/100% 仍会提醒
    level = cyc["alert_level"]
    if srv["quota_gb"] > 0:
        pct = billed(cyc["rx"], cyc["tx"], srv["billing"]) / (srv["quota_gb"] * 1024 ** 3) * 100
        level = min(level, max([lv for lv in ALERT_LEVELS if pct >= lv], default=0))
    else:
        level = 0
    conn.execute("UPDATE cycles SET end_ts=?, quota_gb=?, billing=?, alert_level=? WHERE id=?",
                 (next_boundary(srv, max(now, cyc["start_ts"])), srv["quota_gb"], srv["billing"], level, cyc["id"]))


def prune_latency(now):
    """删除 30 天前的延迟数据：按（服务器, 任务）分别删，走主键索引，不用全表扫描（满载时有上千万行）"""
    cut = now - LATENCY_KEEP_DAYS * 86400
    with txn() as conn:
        # 所有（服务器, 任务）组合都清：取消勾选后留下的旧数据也会按时删掉
        pairs = conn.execute("SELECT s.id, t.id FROM servers s, latency_tasks t").fetchall()
    for sid, tid in pairs:
        with txn() as conn:                     # 每组单独提交，不长时间占着数据库锁
            conn.execute("DELETE FROM latency_minute WHERE server_id=? AND task_id=? AND ts<?", (sid, tid, cut))


def maintenance_loop():
    last_ckpt = 0
    while True:
        try:
            now = int(time.time())
            with txn() as conn:
                for srv in conn.execute("SELECT * FROM servers").fetchall():
                    ensure_cycle(conn, srv, now)
                conn.execute("DELETE FROM traffic_hourly WHERE ts<?", (local_midnight(hourly_window(now)[0]),))
                conn.execute("DELETE FROM metrics_minute WHERE ts<?", (now - METRICS_KEEP_DAYS * 86400,))

            # 每小时收缩一次 WAL 文件并更新查询统计，长期运行也不会越来越大、越来越慢
            if now - last_ckpt >= 3600:
                prune_latency(now)
                with txn() as conn:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    conn.execute("PRAGMA optimize")
                last_ckpt = now
            with _FAILS_LOCK:
                prune_fails(time.time())
            for ip in [ip for ip, t in list(_GEO_FAIL.items()) if t < time.time()]:
                _GEO_FAIL.pop(ip, None)
            prune_revoked()
        except Exception as e:
            print(f"[maint] {e}")
        time.sleep(60)


# ---------------------------------------------------------------- 备份与还原

REQUIRED_TABLES = {
    "servers": {"id", "name", "token", "quota_gb", "billing", "reset_type", "reset_day", "interval_days", "created_at"},
    "cycles": {"id", "server_id", "start_ts", "end_ts", "rx", "tx", "closed"},
    "traffic_hourly": {"server_id", "ts", "rx", "tx"},
}


def copy_db(src_conn, dst_path):
    """用 SQLite 在线备份 API 复制，并转成独立的单文件（非 WAL）"""
    dst = sqlite3.connect(dst_path)
    try:
        src_conn.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")
    finally:
        dst.close()


def export_backup():
    """生成一份一致的数据库快照，返回临时文件路径（调用方负责删除）"""
    fd, path = tempfile.mkstemp(prefix="vt-export-", suffix=".db", dir=os.path.dirname(DB_PATH) or ".")
    os.close(fd)
    with DB_LOCK:
        conn = db()
        try:
            copy_db(conn, path)
        finally:
            conn.close()
    # 备份里去掉会话密钥、密码哈希、登录白名单和吊销表：拿到备份文件的人不能伪造登录，
    # 也不能离线破解密码（还原时这些本来就沿用当前面板的值）
    out = sqlite3.connect(path)
    try:
        ph = ",".join("?" * len(SECURITY_SETTINGS))
        out.execute(f"DELETE FROM settings WHERE k IN ({ph})", SECURITY_SETTINGS)
        out.execute("DELETE FROM enrollments")
        out.commit()
        out.execute("VACUUM")               # 删掉的内容不残留在文件空闲页里
    finally:
        out.close()
    return path


def validate_backup(path):
    with open(path, "rb") as f:
        if f.read(16) != b"SQLite format 3\x00":
            raise ValueError("这不是 SQLite 数据库文件")
    c = sqlite3.connect(path)
    try:
        if c.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("备份文件已损坏（完整性检查未通过）")
        c.execute("PRAGMA trusted_schema=OFF")
        kinds = dict(c.execute("SELECT name, type FROM sqlite_master"))
        for table, cols in REQUIRED_TABLES.items():
            if kinds.get(table) != "table":
                raise ValueError(f"缺少数据表 {table}，这不是本面板的备份")
            have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
            if not have:
                raise ValueError(f"缺少数据表 {table}，这不是本面板的备份")
            missing = cols - have
            if missing:
                raise ValueError(f"数据表 {table} 缺少字段：{', '.join(sorted(missing))}")
        return {
            "servers": c.execute("SELECT COUNT(*) FROM servers").fetchone()[0],
            "cycles": c.execute("SELECT COUNT(*) FROM cycles").fetchone()[0],
            "hourly": c.execute("SELECT COUNT(*) FROM traffic_hourly").fetchone()[0],
        }
    finally:
        c.close()


TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{16,128}")


def _int_in(v, lo, hi, default):
    return v if type(v) is int and lo <= v <= hi else default


def _iso_or_none(v):
    try:
        return date.fromisoformat(v).isoformat() if isinstance(v, str) and len(v) == 10 else None
    except ValueError:
        return None


def _ip_or_empty(v):
    try:
        return str(ipaddress.ip_address(v)) if isinstance(v, str) and v else ""
    except ValueError:
        return ""


def _json_clean(v, parser):
    try:
        d = parser(json.loads(v)) if isinstance(v, str) and v else None
    except (ValueError, TypeError):
        d = None
    return json.dumps(d, ensure_ascii=False) if d else ""


def parse_saved_metrics(d):
    """快照已是展开后的存储格式，兼容早期直接存储的上报格式。"""
    if isinstance(d, dict) and "mem_total" in d:
        # 快照中的 disk_total 已含数据盘，不能再把它作为根盘累加。
        d = dict(d, mem=[d.get(k) for k in ("mem_total", "mem_used", "swap_total", "swap_used")],
                 disk=[d.get(k) for k in ("disk_total", "disk_used")])
        if d.get("mounts"):
            out = parse_sys(dict(d, mounts=[]))
            mounts = parse_mounts(d["mounts"])
            if mounts:
                out["mounts"] = mounts
            return out
    return parse_sys(d)


def normalize_restored(conn):
    """备份文件可能被人改过：还原后把每个字段都校验/修正一遍，
    防止异常类型让页面崩溃，或把 HTML 塞进页面（存储型 XSS）"""
    now = int(time.time())
    seen_tokens = set()
    for r in conn.execute("SELECT * FROM servers").fetchall():
        token = r["token"] if isinstance(r["token"], str) and TOKEN_RE.fullmatch(r["token"]) else ""
        if not token or token in seen_tokens:
            token = secrets.token_urlsafe(24)           # 格式不对或重复：换新的（该机需重装 Agent）
        seen_tokens.add(token)
        q = r["quota_gb"]
        q = float(q) if type(q) in (int, float) and 0 <= q <= MAX_QUOTA_GB else 0.0
        txt = lambda v, n: re.sub(r"[\x00-\x1f]", "", v)[:n] if isinstance(v, str) else ""
        num = lambda v: float(v) if type(v) in (int, float) and 0 <= v < 1e15 else 0.0
        cc = lambda v: v if isinstance(v, str) and re.fullmatch(r"[A-Z]{2}", v) else ""
        name = txt(r["name"], 64).strip() or f"server-{r['id']}"
        conn.execute("""UPDATE servers SET name=?, note=?, token=?, quota_gb=?, billing=?, reset_type=?, reset_day=?,
                          interval_days=?, anchor=?, sort=?, created_at=?, last_seen=?, rate_rx=?, rate_tx=?, iface=?,
                          hostname=?, metrics=?, sysinfo=?, public_ip=?, country=?, geo_ip=?, geo_country=?,
                          ip4=?, ip6=?, ip4_at=?, ip6_at=?, agent_ver=?, peak_rx=?, peak_tx=?,
                          last_interval=?, rate_valid=?, expires_on=? WHERE id=?""",
                     (name, txt(r["note"], 200), token, q,
                      r["billing"] if r["billing"] in VALID_BILLING else "sum",
                      r["reset_type"] if r["reset_type"] in VALID_RESET else "monthly",
                      _int_in(r["reset_day"], 1, 31, 1), _int_in(r["interval_days"], 1, 3650, 30),
                      _iso_or_none(r["anchor"]), _int_in(r["sort"], 0, 2 ** 62, 0),
                      _int_in(r["created_at"], 0, 2 ** 40, now), _int_in(r["last_seen"], 0, 2 ** 40, 0),
                      num(r["rate_rx"]), num(r["rate_tx"]), txt(r["iface"], 32), txt(r["hostname"], 64),
                      _json_clean(r["metrics"], parse_saved_metrics), _json_clean(r["sysinfo"], parse_info),
                      _ip_or_empty(r["public_ip"]), cc(r["country"]), _ip_or_empty(r["geo_ip"]), cc(r["geo_country"]),
                      _ip_or_empty(r["ip4"]), _ip_or_empty(r["ip6"]), _int_in(r["ip4_at"], 0, 2 ** 40, 0), _int_in(r["ip6_at"], 0, 2 ** 40, 0),
                      r["agent_ver"] if isinstance(r["agent_ver"], str) and re.fullmatch(r"[0-9a-f]{12}", r["agent_ver"]) else "",
                      _num(r["peak_rx"], hi=2 * MAX_DELTA), _num(r["peak_tx"], hi=2 * MAX_DELTA),
                      _int_in(r["last_interval"], 0, 300, 0), _int_in(r["rate_valid"], 0, 1, 0),
                      r["expires_on"] if valid_expiry(r["expires_on"]) else "", r["id"]))
    # 离线通知：开关只能是 0/1；在线状态一律清空，等 Agent 重新上报，避免还原后误报离线/上线
    conn.execute("UPDATE servers SET notify_offline=CASE WHEN notify_offline=0 THEN 0 ELSE 1 END, alive_state=''")
    if get_setting(conn, "offline_notify") not in (None, "0", "1"):
        conn.execute("DELETE FROM settings WHERE k='offline_notify'")
    v = get_setting(conn, "offline_after")
    if v is not None and not (str(v).isdigit() and 60 <= int(v) <= 3600):
        conn.execute("DELETE FROM settings WHERE k='offline_after'")
    # 可恢复的普通设置：名称、主题、间隔都按正常修改时的规则校验，不合格就删掉用默认值
    name = get_setting(conn, "site_name")
    if name is not None:
        name = re.sub(r"[\x00-\x1f<>]", "", str(name)).strip()
        if 1 <= len(name) <= 40:
            set_setting(conn, "site_name", name)
        else:
            conn.execute("DELETE FROM settings WHERE k='site_name'")
    if get_setting(conn, "theme") not in (None,) + THEMES:
        conn.execute("DELETE FROM settings WHERE k='theme'")
    for k in ("interval", "idle_interval"):
        v = get_setting(conn, k)
        if v is not None and not (str(v).isdigit() and 1 <= int(v) <= 300):
            conn.execute("DELETE FROM settings WHERE k=?", (k,))
    conn.execute("""DELETE FROM report_cursor WHERE typeof(seq)!='integer' OR seq<0
                     OR typeof(stream)!='text' OR length(stream)!=32 OR server_id NOT IN (SELECT id FROM servers)""")
    for r in conn.execute("SELECT server_id,stream,legacy_lat FROM report_cursor WHERE legacy_lat!=''").fetchall():
        if not isinstance(r["legacy_lat"], str) or not re.fullmatch(r"[1-9][0-9]{0,2}:[0-9a-f]{64}", r["legacy_lat"]):
            conn.execute("UPDATE report_cursor SET legacy_lat='' WHERE server_id=? AND stream=?", (r["server_id"], r["stream"]))
    conn.execute("UPDATE latency_minute SET seen_seconds=0 WHERE typeof(seen_seconds)!='integer' OR seen_seconds<0 OR seen_seconds>=(1<<60)")
    conn.execute("UPDATE metrics_minute SET elapsed=60 WHERE typeof(elapsed) NOT IN ('integer','real') OR elapsed<0")
    # 周期：数值列必须是整数，计费方式/原因/告警等级必须是已知值
    conn.execute("""DELETE FROM cycles WHERE typeof(server_id)!='integer' OR server_id NOT IN (SELECT id FROM servers)
                      OR typeof(start_ts)!='integer' OR typeof(rx)!='integer' OR typeof(tx)!='integer' OR rx<0 OR tx<0
                      OR typeof(end_ts) NOT IN ('integer','null') OR typeof(closed_at) NOT IN ('integer','null')""")
    conn.execute("UPDATE cycles SET quota_gb=0 WHERE typeof(quota_gb) NOT IN ('integer','real') OR NOT (quota_gb BETWEEN 0 AND ?)",
                 (MAX_QUOTA_GB,))
    conn.execute("UPDATE cycles SET billing='sum' WHERE billing NOT IN ('sum','out','in','max')")
    conn.execute("UPDATE cycles SET closed=CASE WHEN closed=1 THEN 1 ELSE 0 END")
    if conn.execute("""SELECT 1 FROM cycles WHERE closed=0 GROUP BY server_id
                       HAVING COUNT(*)>1 LIMIT 1""").fetchone():
        raise ValueError("备份内同一服务器存在多个未结清周期")
    if conn.execute("""SELECT 1 FROM cycles c JOIN servers s ON c.server_id=s.id
                       WHERE c.closed=0 AND ((s.reset_type='manual') != (c.end_ts IS NULL)
                       OR c.end_ts<0 OR c.end_ts<=c.start_ts) LIMIT 1""").fetchone():
        raise ValueError("备份内当前周期的结束时间无效")
    conn.execute("UPDATE cycles SET closed_reason='manual' WHERE closed_reason IS NOT NULL AND closed_reason NOT IN ('auto','manual')")
    conn.execute("UPDATE cycles SET alert_level=0 WHERE alert_level NOT IN (0,80,95,100)")
    conn.execute("""DELETE FROM traffic_hourly WHERE typeof(server_id)!='integer' OR server_id NOT IN (SELECT id FROM servers)
                      OR typeof(ts)!='integer' OR typeof(rx)!='integer' OR typeof(tx)!='integer' OR rx<0 OR tx<0""")
    # 分组：名称按正常新增时的规则校验，成员只能指向存在的分组和服务器
    for r in conn.execute("SELECT id, name, sort FROM server_groups").fetchall():
        try:
            name, _ = clean_group_input({"name": r["name"]})
        except ValueError:
            conn.execute("DELETE FROM server_groups WHERE id=?", (r["id"],))
            continue
        conn.execute("UPDATE server_groups SET name=?, sort=? WHERE id=?", (name, _int_in(r["sort"], 0, 2 ** 62, 0), r["id"]))
    conn.execute("""DELETE FROM group_members WHERE typeof(group_id)!='integer' OR typeof(server_id)!='integer'
                      OR group_id NOT IN (SELECT id FROM server_groups) OR server_id NOT IN (SELECT id FROM servers)""")
    # 延迟监测：任务字段按正常新增时的规则校验，不合格的任务连同数据删除
    for r in conn.execute("SELECT * FROM latency_tasks").fetchall():
        try:
            f, _ = clean_latency_input({k: r[k] for k in ("name", "kind", "host", "port", "interval")}, restoring=True)
        except (ValueError, TypeError):
            conn.execute("DELETE FROM latency_tasks WHERE id=?", (r["id"],))
            continue
        conn.execute("UPDATE latency_tasks SET name=?, kind=?, host=?, port=?, interval=?, sort=?, created_at=? WHERE id=?",
                     (f["name"], f["kind"], f["host"], f["port"], f["interval"], _int_in(r["sort"], 0, 2 ** 62, 0),
                      _int_in(r["created_at"], 0, 2 ** 40, 0), r["id"]))
    conn.execute("""DELETE FROM latency_targets WHERE typeof(task_id)!='integer' OR typeof(server_id)!='integer'
                      OR task_id NOT IN (SELECT id FROM latency_tasks) OR server_id NOT IN (SELECT id FROM servers)""")
    lat_bad = " OR ".join(f"typeof({c}) NOT IN ('integer','real')" for c in ("sent", "lost", "rtt_sum", "rtt_n", "jitter_sum", "err"))
    conn.execute(f"""DELETE FROM latency_minute WHERE typeof(server_id)!='integer' OR typeof(task_id)!='integer'
                      OR typeof(ts)!='integer' OR typeof(rtt_max) NOT IN ('integer','real','null') OR {lat_bad}
                      OR server_id NOT IN (SELECT id FROM servers) OR task_id NOT IN (SELECT id FROM latency_tasks)""")
    cols = ("cpu_sum", "load1", "mem_used", "mem_total", "swap_used", "swap_total", "disk_used", "disk_total",
            "tcp", "udp", "procs", "rx", "tx", "n")
    bad = " OR ".join(f"typeof({c}) NOT IN ('integer','real','null')" for c in cols)
    conn.execute(f"""DELETE FROM metrics_minute WHERE typeof(server_id)!='integer'
                      OR server_id NOT IN (SELECT id FROM servers) OR typeof(ts)!='integer' OR {bad}""")


def prune_safety_copies():
    d = os.path.dirname(DB_PATH) or "."
    base = os.path.basename(DB_PATH) + ".before-restore-"
    old = sorted(f for f in os.listdir(d) if f.startswith(base))
    for f in old[:-KEEP_SAFETY_COPIES]:
        try:
            os.remove(os.path.join(d, f))
        except OSError:
            pass


def reconcile_probe_ids(stage, live):
    """Agent 的离线队列不随面板还原。不能把它仍在使用的编号分配给不同目标。"""
    def last_id(conn):
        row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='latency_tasks'").fetchone()
        return row[0] if row else 0

    # 本机还原保留两份库的高水位（包括已删除任务）。迁移到空面板时，
    # 另选一个编号起点，避开快照导出后旧面板可能分配的连续编号。
    live_max = last_id(live)
    floor = max(last_id(stage), live_max)
    if not live_max:
        floor = max(floor, 10_000_000 + secrets.randbelow(490_000_000))
    if not stage.execute("UPDATE sqlite_sequence SET seq=? WHERE name='latency_tasks'", (floor,)).rowcount:
        stage.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('latency_tasks',?)", (floor,))

    query = "SELECT id,kind,host,port FROM latency_tasks"
    running = {r[0]: tuple(r[1:]) for r in live.execute(query)}
    for tid, kind, host, port in stage.execute(query).fetchall():
        if tid not in running or running[tid] == (kind, host, port):
            continue
        # 只重编号冲突项，连同它在备份内的分配和历史一起迁移。
        new_id = stage.execute("""INSERT INTO latency_tasks(name,kind,host,port,interval,sort,created_at)
            SELECT name,kind,host,port,interval,sort,created_at FROM latency_tasks WHERE id=?""", (tid,)).lastrowid
        stage.execute("UPDATE latency_targets SET task_id=? WHERE task_id=?", (new_id, tid))
        stage.execute("UPDATE latency_minute SET task_id=? WHERE task_id=?", (new_id, tid))
        stage.execute("DELETE FROM latency_tasks WHERE id=?", (tid,))


def restore_backup(upload_path):
    """先在独立库处理整个备份，最后才用 SQLite 的单次备份事务替换当前库。"""
    stats = validate_backup(upload_path)
    stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M%S-%f")
    safety = f"{DB_PATH}.before-restore-{stamp}"
    fd, path = tempfile.mkstemp(prefix="vt-stage-", suffix=".db", dir=os.path.dirname(DB_PATH) or ".")
    os.close(fd)
    try:
        src = sqlite3.connect(upload_path)
        try:
            copy_db(src, path)
        finally:
            src.close()
        with DB_LOCK:
            stage = sqlite3.connect(path)
            stage.row_factory = sqlite3.Row
            try:
                stage.execute("PRAGMA trusted_schema=OFF")
                stage.execute("PRAGMA foreign_keys=ON")
                live = db()
                try:
                    check_revision(live)
                    keep = {k: get_setting(live, k) for k in SECURITY_SETTINGS}
                finally:
                    live.close()
                # 备份里的触发器和视图一律删除：触发器能在下面写回密码时把它改掉
                for name, kind in stage.execute(
                        "SELECT name, type FROM sqlite_master WHERE type IN ('trigger','view')").fetchall():
                    stage.execute(f'DROP {kind.upper()} IF EXISTS "{name.replace(chr(34), chr(34) * 2)}"')
                stage.execute("DROP TABLE IF EXISTS enrollments")  # 不从备份恢复注册码
                migrate(stage)                       # 旧版本备份缺的表、字段或索引补上
                normalize_restored(stage)            # 逐字段校验，被改过的备份也不能塞进异常数据或 HTML
                # 只保留可以从备份恢复的普通设置；密码、会话密钥、登录白名单沿用当前面板
                ph = ",".join("?" * len(RESTORABLE_SETTINGS))
                stage.execute(f"DELETE FROM settings WHERE k NOT IN ({ph})", RESTORABLE_SETTINGS)
                set_setting(stage, "db_revision", secrets.token_hex(16))
                keep["secret"] = SECRET
                for k, v in keep.items():
                    if v is not None:
                        set_setting(stage, k, v)
                left = stage.execute("SELECT COUNT(*) FROM sqlite_master WHERE type IN ('trigger','view')").fetchone()[0]
                if left:
                    raise RuntimeError("还原后仍有触发器或视图")
                live = db()
                try:
                    reconcile_probe_ids(stage, live)
                finally:
                    live.close()
                stage.commit()
                if stage.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("还原后的数据库完整性检查未通过")
                settings = interval_settings(stage)
                live = db()
                try:
                    copy_db(live, safety)
                    # backup 在目标库内原子提交，失败时 SQLite 回滚本次复制。
                    stage.backup(live)
                finally:
                    live.close()
                RECENT.clear()
                LAST_REPORT.clear()
                _RECOVERED.clear()
                publish_intervals(settings)
            finally:
                stage.close()
    finally:
        for suffix in ("", "-journal", "-wal", "-shm"):
            try:
                os.remove(path + suffix)
            except OSError:
                pass
    try:
        prune_safety_copies()
    except OSError as exc:
        # 数据已还原，旧快照在下次还原时再清理。
        print(f"[restore] 清理旧快照失败：{exc}")
    stats["safety_copy"] = os.path.basename(safety)
    return stats


# ---------------------------------------------------------------- 认证

# 会话 Cookie：过期时间.会话ID.签名。续期时会话ID不变，退出登录时把会话ID记入吊销表，
# 这样退出后旧 Cookie（包括被偷走的副本）立即失效，续期也续不回来
_REVOKED = {}            # 会话ID -> 吊销记录保留到的时间
_REVOKED_LOCK = threading.Lock()


def _sign(exp, sid):
    return hmac.new(SECRET.encode(), f"{exp}.{sid}".encode(), hashlib.sha256).hexdigest()


def make_session(sid=None):
    sid = sid or secrets.token_hex(12)
    exp = int(time.time()) + SESSION_TTL
    return f"{exp}.{sid}.{_sign(exp, sid)}"


def parse_session(val):
    """有效时返回 (过期时间戳, 会话ID)，无效返回 None"""
    try:
        exp, sid, sig = val.split(".")
        if not re.fullmatch(r"[0-9a-f]{24}", sid):
            return None
        if hmac.compare_digest(sig, _sign(exp, sid)) and int(exp) > time.time():
            with _REVOKED_LOCK:
                if sid in _REVOKED:
                    return None
            return int(exp), sid
    except Exception:
        pass
    return None


def load_revoked():
    with txn() as conn:
        try:
            d = json.loads(get_setting(conn, "revoked_sessions") or "{}")
        except ValueError:
            d = {}
    with _REVOKED_LOCK:
        _REVOKED.clear()
        _REVOKED.update({k: v for k, v in d.items() if isinstance(v, (int, float))})


def _save_revoked():
    with _REVOKED_LOCK:
        data = json.dumps(_REVOKED)
    with txn() as conn:
        set_setting(conn, "revoked_sessions", data)


def revoke_session(sid):
    with _REVOKED_LOCK:
        _REVOKED[sid] = int(time.time()) + SESSION_TTL + 86400
    _save_revoked()


def prune_revoked():
    now = time.time()
    with _REVOKED_LOCK:
        old = [k for k, v in _REVOKED.items() if v < now]
        for k in old:
            del _REVOKED[k]
    if old:
        _save_revoked()


# ---------------------------------------------------------------- HTTP

FLAG_RE = re.compile(r"^/flags/([a-z]{2})\.png$")

STATIC = {"/": ("index.html", "text/html; charset=utf-8")}   # Agent 脚本改从 GitHub 固定提交下载
# 网站图标：浏览器标签页、收藏夹、手机“添加到主屏幕”
ICONS = {"/favicon.svg": ("icons/favicon.svg", "image/svg+xml"),
         "/favicon.ico": ("icons/favicon.ico", "image/x-icon"),
         "/apple-touch-icon.png": ("icons/apple-touch-icon.png", "image/png"),
         "/icon-512.png": ("icons/icon-512.png", "image/png")}

ROUTE_SRV = re.compile(r"^/api/servers/(\d{1,15})(?:/(daily|hourly|cycles|reset|token|enroll|metrics|latency))?$")
ROUTE_GRP = re.compile(r"^/api/groups/(\d{1,15})$")
ROUTE_LAT = re.compile(r"^/api/latency/(\d{1,15})$")
ROUTE_LAT_SRV = re.compile(r"^/api/latency/server/(\d{1,15})$")


HOST_RE = re.compile(r"^[A-Za-z0-9.-]+(:[0-9]{1,5})?$|^\[[0-9A-Fa-f:.]+\](:[0-9]{1,5})?$")


class Handler(BaseHTTPRequestHandler):
    server_version = "VPSTraffic/1.0"
    timeout = REQUEST_TIMEOUT            # 慢速连接（只发半个请求）超时后断开

    def log_message(self, fmt, *args):
        pass

    def end_headers(self):
        if self.forwarded_https():
            self.send_header("Strict-Transport-Security", f"max-age={HSTS_MAX_AGE}")
        # 禁止被别的页面嵌入（防点击劫持）、禁止猜测类型、不外泄来源地址
        self.send_header("X-Frame-Options", "DENY")
        # 页面不加载任何外部资源：脚本、样式、图片、请求都只许来自面板自己，
        # 即使将来出现注入，也无法加载外部脚本或把数据发到别的网站
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                         "img-src 'self' data:; connect-src 'self'; font-src 'self'; object-src 'none'; "
                         "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def transport_ok(self):
        """强制 HTTPS 反代：返回拒绝原因，空字符串表示放行"""
        if REQUIRE_HTTPS and not self.forwarded_https():
            if not self.from_proxy():
                return "面板只能通过 HTTPS 反代访问，不能直接用 IP:端口 访问"
            return "反代没有使用 HTTPS（X-Forwarded-Proto 不是 https）"
        if PUBLIC_HOST and _norm_host(self.headers.get("Host")) != PUBLIC_HOST:
            return f"请使用 {PUBLIC_URL} 访问"
        return ""

    def reject_transport(self, path, why):
        if path.startswith("/api/"):
            return self.send_json(403, {"error": why})
        link = f'<p><a href="{PUBLIC_URL}/">{PUBLIC_URL}</a></p>' if PUBLIC_URL else ""
        body = (f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
                f'<title>需要 HTTPS</title><body style="font:16px system-ui;padding:40px;max-width:640px">'
                f'<h2>需要 HTTPS</h2><p>{why}。</p>{link}</body>').encode()
        self.send_response(403)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def csrf_ok(self):
        """改动类请求必须来自面板自己的网页：带自定义头（跨源页面带不了，除非通过预检，
        而面板不响应预检），且 Origin（浏览器会带）必须与 Host 一致"""
        if self.headers.get(CSRF_HEADER) != "1":
            return False
        origin = self.headers.get("Origin")
        if origin:
            return _norm_host(urllib.parse.urlparse(origin).netloc) == _norm_host(self.headers.get("Host"))
        return True

    # ---- helpers
    def send_json(self, code, obj, headers=None):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        headers = dict(headers or {})
        if code == 200 and isinstance(obj, list) and urllib.parse.urlparse(self.path).path == "/api/servers":
            headers["X-VT-Now"] = str(int(time.time()))
        if getattr(self, "_renew", False) and "Set-Cookie" not in headers:
            headers["Set-Cookie"] = self.session_cookie(getattr(self, "_sid", None))
            self._renew = False
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n < 0 or n > 65536:
            raise ValueError("body too large")
        raw = self.rfile.read(n) if n else b"{}"
        obj = json.loads(raw or b"{}")
        if not isinstance(obj, dict):
            raise ValueError("请求格式错误")
        return obj

    def session(self):
        try:
            c = SimpleCookie(self.headers.get("Cookie", ""))
        except Exception:
            return None
        return parse_session(c["vt_session"].value) if "vt_session" in c else None

    def authed(self):
        s = self.session()
        if not s:
            return False
        self._sid = s[1]
        # 滑动续期：签发超过一天就换一张新的（会话ID不变），长期有访问就一直保持登录
        if s[0] - time.time() < SESSION_TTL - 86400:
            self._renew = True
        return True

    def from_proxy(self):
        v = self.client_address[0]
        v = v[7:] if v.startswith("::ffff:") else v
        try:
            a = ipaddress.ip_address(v)
        except ValueError:
            return False
        return any(a in n for n in TRUSTED_PROXIES)

    def forwarded_https(self):
        return self.from_proxy() and self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def client_ip(self):
        """真实客户端 IP：只有直连对方是信任的反代时，才读取它转发的头"""
        def norm(v):
            v = v.strip()
            return v[7:] if v.startswith("::ffff:") else v

        def addr(v):
            try:
                return ipaddress.ip_address(v)
            except ValueError:
                return None

        def in_nets(v, nets):
            a = addr(v)
            return a is not None and any(a in n for n in nets)

        ip = norm(self.client_address[0])
        if not self.from_proxy():
            return ip
        # 从右往左跳过信任的反代（NPM 等），第一个不是反代的就是连到反代的那一方
        hop = ""
        for h in reversed([norm(x) for x in self.headers.get("X-Forwarded-For", "").split(",") if x.strip()]):
            if not in_nets(h, TRUSTED_PROXIES):
                hop = h
                break
        if not hop:
            hop = norm(self.headers.get("X-Real-IP", "")) or ip
        # 连到反代的是 Cloudflare 节点：真实 IP 取 Cloudflare 填的 CF-Connecting-IP（Cloudflare 会覆盖客户端自带的同名头）。
        # 不再往左读 X-Forwarded-For：那部分客户端可以随便填（例如通过 Cloudflare Workers 转发时）
        if CF_NETS and in_nets(hop, CF_NETS):
            cip = norm(self.headers.get("CF-Connecting-IP", ""))
            if addr(cip) is not None:
                return cip
        return hop

    def session_cookie(self, sid=None):
        secure = "; Secure" if REQUIRE_HTTPS or self.forwarded_https() else ""
        return f"vt_session={make_session(sid)}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_TTL}{secure}"

    def base_url(self):
        if PUBLIC_URL:
            return PUBLIC_URL
        proto = "https" if REQUIRE_HTTPS or self.forwarded_https() else "http"
        host = self.headers.get("Host") or ""
        if not HOST_RE.match(host):                 # 只接受正常的主机名/IP[:端口]，防止拼进安装命令
            host = f"127.0.0.1:{PORT}"
        return f"{proto}://{host}"

    # ---- dispatch
    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_PUT(self):
        self.route("PUT")

    def do_DELETE(self):
        self.route("DELETE")

    def route(self, method):
        self._renew = False
        self._sid = None
        u = urllib.parse.urlparse(self.path)
        # 明细查询显式传空日期时应提示错误，避免被当作未传参数而展示默认区间。
        date_query = u.path == "/api/range" or u.path.endswith(("/daily", "/hourly"))
        path, qs = u.path, urllib.parse.parse_qs(u.query, keep_blank_values=date_query)
        try:
            why = self.transport_ok()
            if why:
                return self.reject_transport(path, why)
            if method == "GET" and path in STATIC:
                return self.serve_static(*STATIC[path])
            if method == "GET" and path in ICONS:
                return self.serve_static(*ICONS[path], cache=True)
            if method == "GET" and path == "/manifest.webmanifest":
                return self.send_manifest()
            m = FLAG_RE.match(path)
            if method == "GET" and m:
                return self.serve_static(f"flags/{m.group(1)}.png", "image/png", cache=True)
            if method == "GET" and path == "/api/site":
                return self.send_json(200, {"name": get_site_name(), "theme": get_theme()})
            if method == "POST" and path == "/api/report":
                ip = self.client_ip()
                auth = self.headers.get("Authorization", "")
                token = auth[7:] if auth.startswith("Bearer ") else ""
                code, obj = handle_report(token, self.read_json(), ip)
                return self.send_json(code, obj)
            if method == "POST" and path == "/api/enroll":
                return self.api_enroll()
            # Agent 上报和一次性注册均不依赖 Cookie；其余改动请求都要做 CSRF 检查
            if method != "GET" and not self.csrf_ok():
                return self.send_json(403, {"error": "请求来源无效，请刷新页面后重试"})
            if method == "POST" and path == "/api/login":
                ip = self.client_ip()
                left = login_locked(ip)
                if left:
                    return self.send_json(429, {"error": f"登录失败次数过多，请 {left // 60 + 1} 分钟后再试"})
                b = self.read_json()
                if check_password(str(b.get("password", ""))):
                    login_ok(ip)
                    return self.send_json(200, {"ok": True}, {"Set-Cookie": self.session_cookie()})
                login_failed(ip)
                time.sleep(1)
                return self.send_json(401, {"error": "密码错误"})
            if method == "POST" and path == "/api/logout":
                s = self.session()
                if s:
                    revoke_session(s[1])            # 这个会话（含被复制走的 Cookie）立即失效
                return self.send_json(200, {"ok": True}, {"Set-Cookie": "vt_session=; Path=/; Max-Age=0; SameSite=Strict"})
            if not path.startswith("/api/"):
                return self.send_json(404, {"error": "not found"})
            if not self.authed():
                return self.send_json(401, {"error": "未登录"})
            if method == "GET":
                return self.api(method, path, qs)
            token = WRITE_REVISION.set(self.headers.get("X-VT-Revision", "initial"))
            try:
                return self.api(method, path, qs)
            finally:
                WRITE_REVISION.reset(token)
        except StaleRevision as e:
            return self.send_json(409, {"error": str(e)})
        except ValueError as e:
            return self.send_json(400, {"error": str(e)})
        except Exception as e:
            print(f"[http] {method} {path}: {e!r}")
            return self.send_json(500, {"error": "internal error"})

    def api_enroll(self):
        if not INSTALL_BASE:
            return self.send_json(404, {"error": "未启用一次性注册"})
        if not self.forwarded_https():
            return self.send_json(403, {"error": "注册必须使用 HTTPS"})
        if enroll_limited(self.client_ip()):
            return self.send_json(429, {"error": "请求过于频繁，请稍后重试"})
        body = self.read_json()
        # 旧版引导器只提交注册码。新版先核对安装版本，避免兑换后才发现安装站不同步。
        if "commit" in body or "install_sha256" in body:
            if (body.get("commit") != AGENT_PIN["commit"]
                    or body.get("install_sha256") != AGENT_PIN["install_sha256"]):
                return self.send_json(409, {"error": "面板与安装站版本不一致，注册码未兑换"})
        data = redeem_enrollment(body.get("code"))
        if not data:
            return self.send_json(403, {"error": "注册码无效或已过期，请重新生成"})
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_backup(self):
        path = export_backup()
        try:
            size = os.path.getsize(path)
            name = f"vps-traffic-{datetime.now(TZ).strftime('%Y%m%d-%H%M')}.db"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with open(path, "rb") as f:
                shutil.copyfileobj(f, self.wfile, 1024 * 256)
        finally:
            os.remove(path)

    def receive_restore(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return self.send_json(400, {"error": "没有收到文件"})
        if n > MAX_RESTORE:
            return self.send_json(413, {"error": "文件超过 1 GiB 上限"})
        fd, path = tempfile.mkstemp(prefix="vt-restore-", suffix=".db", dir=os.path.dirname(DB_PATH) or ".")
        try:
            with os.fdopen(fd, "wb") as f:
                left = n
                while left > 0:
                    chunk = self.rfile.read(min(left, 1024 * 256))
                    if not chunk:
                        raise ValueError("上传中断，请重试")
                    f.write(chunk)
                    left -= len(chunk)
            try:
                stats = restore_backup(path)
            except sqlite3.DatabaseError as e:
                return self.send_json(400, {"error": f"无法读取备份文件：{e}"})
            print(f"[restore] 已还原：{stats}")
            return self.send_json(200, stats)
        finally:
            for p in (path, path + "-wal", path + "-shm", path + "-journal"):
                if os.path.exists(p):
                    os.remove(p)

    def notify_meta(self):
        return {"offline_notify": OFFLINE_NOTIFY, "offline_after": OFFLINE_AFTER, "offline_effective": offline_after()}

    # 管理接口在事务外读写请求和响应，避免慢连接占住数据库锁，或提交失败时已返回成功。
    def api_groups(self, method, path):
        """分组：首页按分组切换查看；一台服务器可以属于多个分组"""
        body = self.read_json() if method in ("POST", "PUT") else None
        code, result = Handler._group_result(method, path, body)
        return self.send_json(code, result)

    @staticmethod
    def _group_result(method, path, body):
        if path == "/api/groups" and method == "GET":
            with txn() as conn:
                return 200, list_groups(conn)
        if path == "/api/groups" and method == "POST":
            name, ids = clean_group_input(body)
            with txn() as conn:
                if conn.execute("SELECT COUNT(*) FROM server_groups").fetchone()[0] >= MAX_GROUPS:
                    raise ValueError(f"最多 {MAX_GROUPS} 个分组")
                cur = conn.execute("INSERT INTO server_groups(name, sort) VALUES(?, (SELECT COALESCE(MAX(sort),0)+1 FROM server_groups))", (name,))
                set_group_members(conn, cur.lastrowid, ids)
                return 200, {"id": cur.lastrowid}
        if path == "/api/groups/order" and method == "POST":
            ids = body.get("ids")
            if not isinstance(ids, list) or len(ids) > MAX_GROUPS * 2 or not all(type(i) is int and 0 < i < 2 ** 62 for i in ids):
                raise ValueError("排序数据无效")
            with txn() as conn:
                for n, gid in enumerate(ids):
                    conn.execute("UPDATE server_groups SET sort=? WHERE id=?", (n, gid))
            return 200, {"ok": True}
        m = ROUTE_GRP.match(path)
        if m and method in ("PUT", "DELETE"):
            gid = int(m.group(1))
            with txn() as conn:
                if not conn.execute("SELECT 1 FROM server_groups WHERE id=?", (gid,)).fetchone():
                    return 404, {"error": "分组不存在"}
                if method == "DELETE":
                    conn.execute("DELETE FROM server_groups WHERE id=?", (gid,))   # 只删分组，服务器不受影响
                    return 200, {"ok": True}
                name, ids = clean_group_input(body)
                conn.execute("UPDATE server_groups SET name=? WHERE id=?", (name, gid))
                if "servers" in body:
                    set_group_members(conn, gid, ids)
            return 200, {"ok": True}
        return 404, {"error": "not found"}

    def api_latency(self, method, path, now):
        """延迟监测任务管理：任务视图（每个目标选哪些服务器）和服务器视图（每台服务器测哪些目标）"""
        body = self.read_json() if method in ("POST", "PUT") else None
        code, result = Handler._latency_result(method, path, now, body)
        return self.send_json(code, result)

    @staticmethod
    def _latency_result(method, path, now, body):
        if path == "/api/latency" and method == "GET":
            with txn() as conn:
                return 200, {"tasks": latency_tasks(conn), "intervals": LATENCY_INTERVALS}
        if path == "/api/latency" and method == "POST":
            f, ids = clean_latency_input(body)
            with txn() as conn:
                if conn.execute("SELECT COUNT(*) FROM latency_tasks").fetchone()[0] >= MAX_LATENCY_TASKS:
                    raise ValueError(f"最多 {MAX_LATENCY_TASKS} 个测试目标")
                cur = conn.execute("""INSERT INTO latency_tasks(name, kind, host, port, interval, sort, created_at)
                                      VALUES(?,?,?,?,?,(SELECT COALESCE(MAX(sort),0)+1 FROM latency_tasks),?)""",
                                   (f["name"], f["kind"], f["host"], f["port"], f["interval"], now))
                set_task_servers(conn, cur.lastrowid, ids)
                return 200, {"id": cur.lastrowid}
        if path == "/api/latency/order" and method == "POST":
            ids = body.get("ids")
            if (not isinstance(ids, list) or len(ids) > MAX_LATENCY_TASKS * 2
                    or not all(type(i) is int and 0 < i < 2 ** 62 for i in ids)):
                raise ValueError("排序数据无效")
            with txn() as conn:
                for n, tid in enumerate(ids):
                    conn.execute("UPDATE latency_tasks SET sort=? WHERE id=?", (n, tid))
            return 200, {"ok": True}
        m = ROUTE_LAT_SRV.match(path)
        if m and method == "PUT":
            sid = int(m.group(1))
            ids = body.get("tasks")
            if not isinstance(ids, list) or not all(type(i) is int and 0 < i < 2 ** 62 for i in ids):
                raise ValueError("任务列表无效")
            with txn() as conn:
                if not conn.execute("SELECT 1 FROM servers WHERE id=?", (sid,)).fetchone():
                    return 404, {"error": "服务器不存在"}
                conn.execute("DELETE FROM latency_targets WHERE server_id=?", (sid,))
                conn.executemany("INSERT OR IGNORE INTO latency_targets(task_id, server_id) SELECT id, ? FROM latency_tasks WHERE id=?",
                                 [(sid, t) for t in set(ids)])
            return 200, {"ok": True}
        m = ROUTE_LAT.match(path)
        if m and method in ("PUT", "DELETE"):
            tid = int(m.group(1))
            with txn() as conn:
                if not conn.execute("SELECT 1 FROM latency_tasks WHERE id=?", (tid,)).fetchone():
                    return 404, {"error": "测试目标不存在"}
                if method == "DELETE":
                    conn.execute("DELETE FROM latency_tasks WHERE id=?", (tid,))   # 历史数据随之删除
                    return 200, {"ok": True}
                f, ids = clean_latency_input(body)
                old = conn.execute("SELECT * FROM latency_tasks WHERE id=?", (tid,)).fetchone()
                values = (f["name"], f["kind"], f["host"], f["port"], f["interval"])
                if (old["kind"], old["host"], old["port"]) != values[1:4]:
                    # 换目标分配新 ID。旧 Agent 尚未拿到新配置时发回的积压数据会被忽略。
                    if "servers" not in body:
                        ids = [r[0] for r in conn.execute("SELECT server_id FROM latency_targets WHERE task_id=?", (tid,))]
                    conn.execute("DELETE FROM latency_tasks WHERE id=?", (tid,))
                    tid = conn.execute("INSERT INTO latency_tasks(name,kind,host,port,interval,sort,created_at) "
                                       "VALUES(?,?,?,?,?,?,?)", (*values, old["sort"], now)).lastrowid
                    set_task_servers(conn, tid, ids)
                else:
                    conn.execute("UPDATE latency_tasks SET name=?,kind=?,host=?,port=?,interval=? WHERE id=?",
                                 (*values, tid))
                    if "servers" in body:
                        set_task_servers(conn, tid, ids)
            return 200, {"ok": True, "id": tid}
        return 404, {"error": "not found"}

    def send_manifest(self):
        """添加到主屏幕用的应用清单，名称跟随面板“设置”里的名称"""
        name = get_site_name()
        data = json.dumps({
            "name": name, "short_name": name[:12], "start_url": "/", "display": "standalone",
            "background_color": "#0D1014", "theme_color": "#0D1014",
            "icons": [{"src": "/favicon.svg", "sizes": "any", "type": "image/svg+xml"},
                      {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}],
        }, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/manifest+json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def serve_static(self, fname, ctype, cache=False):
        fp = os.path.join(BASE, fname)
        if not os.path.exists(fp):
            return self.send_json(404, {"error": f"{fname} missing"})
        with open(fp, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if cache:
            self.send_header("Cache-Control", "public, max-age=2592000")
        self.end_headers()
        self.wfile.write(data)

    def api(self, method, path, qs):
        global LAST_VIEW
        LAST_VIEW = time.time()          # 有人在用面板，Agent 切到实时间隔
        now = int(time.time())
        if path == "/api/backup" and method == "GET":
            return self.send_backup()
        if path == "/api/restore" and method == "POST":
            return self.receive_restore()
        if path == "/api/trend" and method == "GET":
            gid = int(qs.get("group", ["0"])[0])
            hours = int(qs.get("hours", ["1"])[0])
            with txn() as conn:
                trend = network_trend(conn, gid, hours, now)
            return self.send_json(200, trend)
        if path == "/api/range" and method == "GET":
            start_d, end_d = parse_range(qs, now)
            with txn() as conn:
                items = range_totals(conn, start_d, end_d, now)
            return self.send_json(200, {"start": start_d.isoformat(), "end": end_d.isoformat(), "servers": items,
                                        "rx": sum(i["rx"] for i in items), "tx": sum(i["tx"] for i in items)})
        if path == "/api/password" and method == "POST":
            ip = self.client_ip()
            left = login_locked(ip)
            if left:
                return self.send_json(429, {"error": f"尝试次数过多，请 {left // 60 + 1} 分钟后再试"})
            b = self.read_json()
            if not check_password(str(b.get("old", ""))):
                login_failed(ip)                    # 和登录共用限流，防止拿到会话的人暴力猜原密码
                time.sleep(1)
                return self.send_json(400, {"error": "当前密码不正确"})
            new = str(b.get("new", ""))
            if len(new) < 8:
                return self.send_json(400, {"error": "新密码至少 8 位"})
            set_password(new)
            return self.send_json(200, {"ok": True}, {"Set-Cookie": self.session_cookie()})
        if path == "/api/meta" and method == "GET":
            with txn() as conn:
                revision = get_setting(conn, "db_revision") or "initial"
                name = get_site_name_conn(conn)
                theme = get_setting(conn, "theme")
            return self.send_json(200, {"tz": TZ_NAME, "now": now, "base_url": self.base_url(), "db_revision": revision,
                                        "telegram": bool(TG_TOKEN and TG_CHAT),
                                        "session_days": SESSION_TTL // 86400,
                                        "install_base": INSTALL_BASE if INSTALL_BASE and self.forwarded_https() else "",
                                        "interval": REPORT_INTERVAL, "idle_interval": IDLE_INTERVAL,
                                        "site_name": name, "theme": theme if theme in THEMES else "dark", "agent": AGENT_PIN, **self.notify_meta()})
        if path == "/api/settings" and method == "POST":
            save_settings(self.read_json())
            return self.send_json(200, {"ok": True, "interval": REPORT_INTERVAL, "idle_interval": IDLE_INTERVAL,
                                        "site_name": get_site_name(), **self.notify_meta()})
        if path == "/api/notify/test" and method == "POST":
            if not (TG_TOKEN and TG_CHAT):
                raise ValueError("还没有配置 Telegram：在面板机器的 /etc/vps-traffic-panel.env 里填 VT_TG_TOKEN 和 VT_TG_CHAT，再重启面板")
            try:
                tg_send_now(f"✅ [{get_site_name()}] 测试消息：Telegram 通知配置正常")
            except RuntimeError as e:
                raise ValueError(str(e))
            return self.send_json(200, {"ok": True})
        if path.startswith("/api/latency"):
            return self.api_latency(method, path, now)
        if path.startswith("/api/groups"):
            return self.api_groups(method, path)
        if path == "/api/order" and method == "POST":
            ids = self.read_json().get("ids")
            if (not isinstance(ids, list) or len(ids) > MAX_ORDER_IDS
                    or not all(type(i) is int and 0 < i < 2 ** 62 for i in ids)):
                raise ValueError("排序数据无效")
            with txn() as conn:
                for n, sid in enumerate(ids):
                    conn.execute("UPDATE servers SET sort=? WHERE id=?", (n, sid))
            return self.send_json(200, {"ok": True})
        enroll = method == "POST" and path.endswith("/enroll")
        if enroll and not self.forwarded_https():
            return self.send_json(403, {"error": "注册必须使用 HTTPS"})
        body = self.read_json() if method == "PUT" or enroll or (method == "POST" and path == "/api/servers") else None
        code, result = Handler._server_result(method, path, qs, now, body)
        return self.send_json(code, result)

    @staticmethod
    def _server_result(method, path, qs, now, b):
        if path == "/api/servers":
            if method == "GET":
                with txn() as conn:
                    rows = conn.execute("SELECT * FROM servers ORDER BY sort, id").fetchall()
                    summaries = [server_summary(conn, r, now) for r in rows]
                    attach_card_metrics(conn, summaries, now)
                    return 200, summaries
            if method == "POST":
                f = clean_server_input(b)
                if "groups" in b and not (isinstance(b["groups"], list) and all(type(i) is int and 0 < i < 2 ** 62 for i in b["groups"])):
                    raise ValueError("分组列表无效")
                f.setdefault("anchor", None)
                if f["reset_type"] == "interval" and not f["anchor"]:
                    f["anchor"] = datetime.fromtimestamp(now, TZ).date().isoformat()
                token = secrets.token_urlsafe(24)
                with txn() as conn:
                    cur = conn.execute(
                        "INSERT INTO servers(name,note,token,quota_gb,billing,reset_type,reset_day,interval_days,anchor,created_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (f["name"], f.get("note", ""), token, f["quota_gb"], f["billing"], f["reset_type"],
                         f["reset_day"], f["interval_days"], f["anchor"], now))
                    conn.execute("UPDATE servers SET country=?, notify_offline=?, expires_on=?, sort=(SELECT COALESCE(MAX(sort),0)+1 FROM servers) WHERE id=?",
                                 (f.get("country", ""), f.get("notify_offline", 1), f.get("expires_on", ""), cur.lastrowid))
                    srv = conn.execute("SELECT * FROM servers WHERE id=?", (cur.lastrowid,)).fetchone()
                    ensure_cycle(conn, srv, now)
                    if b.get("groups"):
                        set_server_groups(conn, srv["id"], b["groups"])
                    return 200, {"id": srv["id"], "token": token}
        m = ROUTE_SRV.match(path)
        if not m:
            return 404, {"error": "not found"}
        sid, sub = int(m.group(1)), m.group(2)
        after_commit = []
        with txn(after_commit) as conn:
            srv = conn.execute("SELECT * FROM servers WHERE id=?", (sid,)).fetchone()
            if srv is None:
                return 404, {"error": "服务器不存在"}
            if sub is None and method == "GET":
                d = server_summary(conn, srv, now)
                d["token"] = srv["token"]
                return 200, d
            if sub is None and method == "PUT":
                f = clean_server_input(b, partial=True)
                if f:
                    # 已到期的周期沿用旧规则结算，新规则只从当前周期生效。
                    cyc = ensure_cycle(conn, srv, now)
                    sets = ", ".join(f"{k}=?" for k in f)
                    conn.execute(f"UPDATE servers SET {sets} WHERE id=?", (*f.values(), sid))
                    apply_rule_change(conn, cyc, now)
                if "groups" in b:
                    set_server_groups(conn, sid, b["groups"])
                return 200, {"ok": True}
            if sub is None and method == "DELETE":
                conn.execute("DELETE FROM servers WHERE id=?", (sid,))
                after_commit.append(partial(forget_server, sid))
                return 200, {"ok": True}
            if sub == "daily" and method == "GET":
                return 200, daily_stats(conn, sid, *parse_range(qs, now), now=now)
            if sub == "latency" and method == "GET":
                return 200, latency_series(conn, sid, qs, now)
            if sub == "metrics" and method == "GET":
                return 200, metrics_series(conn, sid, qs.get("range", ["live"])[0], now)
            if sub == "hourly" and method == "GET":
                day = qs.get("date", [datetime.fromtimestamp(now, TZ).date().isoformat()])[0]
                return 200, hourly_stats(conn, sid, day, now)
            if sub == "cycles" and method == "GET":
                ensure_cycle(conn, srv, now)
                rows = conn.execute("SELECT * FROM cycles WHERE server_id=? ORDER BY start_ts DESC, id DESC",
                                    (sid,)).fetchall()
                return 200, [{
                    "id": r["id"], "start": r["start_ts"], "end": r["end_ts"], "rx": r["rx"], "tx": r["tx"],
                    "used": billed(r["rx"], r["tx"], r["billing"]), "quota_gb": r["quota_gb"],
                    "billing": r["billing"], "closed": bool(r["closed"]), "closed_at": r["closed_at"],
                    "reason": r["closed_reason"]} for r in rows]
            if sub == "reset" and method == "POST":
                cyc = ensure_cycle(conn, srv, now)
                if now < cyc["start_ts"]:
                    raise ValueError("当前时间早于周期起点，请先检查面板主机时间")
                if now == cyc["start_ts"] and not (cyc["rx"] or cyc["tx"]):
                    # 恰逢自动换期，或同秒重复点击。空周期已满足重置要求。
                    return 200, {"ok": True}
                close_cycle(conn, cyc, "manual", now)
                conn.execute("UPDATE cycles SET end_ts=? WHERE id=?", (now, cyc["id"]))
                open_cycle(conn, srv, now)
                return 200, {"ok": True}
            if sub == "enroll" and method == "POST":
                if not INSTALL_BASE:
                    return 404, {"error": "未启用一次性注册"}
                result = issue_enrollment(conn, sid, b)
                if result is None:
                    return 409, {"error": "已有其他有效注册码，请确认后再重新生成。", "enrollment_conflict": True}
                return 200, result
            if sub == "token" and method == "POST":
                token = secrets.token_urlsafe(24)
                conn.execute("DELETE FROM enrollments WHERE server_id=?", (sid,))
                conn.execute("UPDATE servers SET token=? WHERE id=?", (token, sid))
                return 200, {"token": token}
        return 405, {"error": "method not allowed"}


class LimitedServer(ThreadingHTTPServer):
    """限制同时处理的连接数，超出的直接断开，防止大量连接耗尽线程和内存"""
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, server_address, *a, **kw):
        # TCPServer 在 __init__ 中就创建套接字，必须先按监听地址选协议族。
        if ":" in server_address[0]:
            self.address_family = socket.AF_INET6
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(server_address, *a, **kw)

    def verify_request(self, request, client_address):
        """强制 HTTPS 时，非信任反代的连接在读取任何数据前直接断开：
        公网直连端口的人既拿不到页面，也占不住连接名额"""
        if not REQUIRE_HTTPS:
            return True
        v = client_address[0]
        v = v[7:] if v.startswith("::ffff:") else v
        try:
            a = ipaddress.ip_address(v)
        except ValueError:
            return False
        return any(a in n for n in TRUSTED_PROXIES)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def main():
    init_db()
    if len(sys.argv) >= 2 and sys.argv[1] == "--set-password":
        pw = sys.argv[2] if len(sys.argv) >= 3 else ""
        if pw == "-":
            pw = sys.stdin.readline().rstrip("\r\n")
        if len(pw) < 8:
            sys.exit("用法：python3 server.py --set-password 新密码（至少 8 位；用 - 表示从标准输入读取）")
        set_password(pw)
        print("密码已更新，请重启服务：systemctl restart vps-traffic-panel")
        return
    threading.Thread(target=maintenance_loop, daemon=True).start()
    threading.Thread(target=alive_loop, daemon=True).start()
    httpd = LimitedServer((LISTEN, PORT), Handler)
    host = f"[{LISTEN}]" if httpd.address_family == socket.AF_INET6 else LISTEN
    print(f"[start] 面板运行于 http://{host}:{PORT}  时区 {TZ_NAME}")
    if REQUIRE_HTTPS:
        print(f"[start] 强制 HTTPS：只接受来自 {os.environ.get('VT_TRUSTED_PROXIES', '127.0.0.1,::1')} "
              f"的 HTTPS 反代请求" + (f"，访问地址 {PUBLIC_URL}" if PUBLIC_URL else ""))
        if CLOUDFLARE:
            print("[start] 已开启 Cloudflare：取真实 IP 时跳过 Cloudflare 节点地址")
        if PUBLIC_URL and not PUBLIC_URL.startswith("https://"):
            sys.exit("[error] 已强制 HTTPS，VT_PUBLIC_URL 必须是 https:// 开头")
    httpd.serve_forever()


if __name__ == "__main__":
    main()

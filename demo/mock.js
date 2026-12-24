/* 演示站模拟后端：拦截 fetch("/api/...")，在浏览器内模拟 server.py 的行为 */
(() => {
  const TZ_OFF = 8 * 3600, H = 3600, D = 86400, GiB = 1024 ** 3, DAYS = 120;
  const nowS = () => Math.floor(Date.now() / 1000);

  // ---- 时间工具（Asia/Shanghai，无夏令时）
  const ld = ts => { const d = new Date((ts + TZ_OFF) * 1000); return {y: d.getUTCFullYear(), m: d.getUTCMonth() + 1, d: d.getUTCDate(), h: d.getUTCHours()}; };
  const lm = (y, m, d) => Date.UTC(y, m - 1, d) / 1000 - TZ_OFF;
  const dim = (y, m) => new Date(Date.UTC(y, m, 0)).getUTCDate();
  const p2 = n => String(n).padStart(2, "0");
  const iso = ts => { const x = ld(ts); return `${x.y}-${p2(x.m)}-${p2(x.d)}`; };
  const fromIso = s => { const [y, m, d] = s.split("-").map(Number); return lm(y, m, d); };
  const dayStart = ts => { const x = ld(ts); return lm(x.y, x.m, x.d); };
  function mb(y, m, day) { while (m > 12) { m -= 12; y++; } while (m < 1) { m += 12; y--; } return lm(y, m, Math.min(day, dim(y, m))); }
  function nextB(s, t) {
    if (s.reset_type === "monthly") { const x = ld(t); for (let i = 0; i < 3; i++) { const b = mb(x.y, x.m + i, s.reset_day); if (b > t) return b; } }
    if (s.reset_type === "interval") { const a = fromIso(s.anchor), n = s.interval_days * D, k = Math.floor((t - a) / n); for (const j of [k, k + 1, k + 2]) { const b = a + j * n; if (b > t) return b; } }
    return null;
  }
  function prevB(s, t) {
    if (s.reset_type === "monthly") { const x = ld(t); for (let i = 0; i > -3; i--) { const b = mb(x.y, x.m + i, s.reset_day); if (b <= t) return b; } }
    if (s.reset_type === "interval") { const a = fromIso(s.anchor), n = s.interval_days * D, k = Math.floor((t - a) / n); for (const j of [k + 1, k, k - 1]) { const b = a + j * n; if (b <= t) return b; } }
    return null;
  }
  const billed = (rx, tx, m) => m === "out" ? tx : m === "in" ? rx : m === "max" ? Math.max(rx, tx) : rx + tx;

  // ---- 可重现的随机数
  let seed = 20261111;
  const rnd = () => { seed |= 0; seed = seed + 0x6D2B79F5 | 0; let t = Math.imul(seed ^ seed >>> 15, 1 | seed); t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t; return ((t ^ t >>> 14) >>> 0) / 4294967296; };
  const tok = () => Array.from({length: 32}, () => "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"[Math.floor(Math.random() * 56)]).join("");

  // 晚间高峰、午间小高峰的日内曲线
  const W = (() => { const w = []; for (let h = 0; h < 24; h++) w.push(0.35 + Math.exp(-((h - 21) ** 2) / 14) + 0.35 * Math.exp(-((h - 13) ** 2) / 8)); const s = w.reduce((a, b) => a + b); return w.map(v => v / s); })();

  const now0 = nowS(), today = dayStart(now0), first = today - (DAYS - 1) * D;
  const SEEDS = [
    {name: "HK-NAT-01", country: "HK", ip: "203.0.113.24", sysSpec: {os: "Debian GNU/Linux 12 (bookworm)", kernel: "6.1.0-27-cloud-amd64", arch: "x86_64", cpu_model: "AMD EPYC 7B13", cores: 1, virt: "lxc", mem: 512, swap: 256, disk: 5, cpu: 18, memF: .34, diskF: .41, tcp: 140, procs: 38, up: 41}, note: "", quota_gb: 1000, billing: "sum", reset_type: "monthly", reset_day: 1, avg: 21, boost: [11, 2.7], rxShare: 0.71, iface: "eth0", hostname: "hk-nat-01"},
    {name: "JP-Tokyo-IIJ", country: "JP", ip: "198.51.100.77", sysSpec: {os: "Debian GNU/Linux 13 (trixie)", kernel: "6.12.38+deb13-cloud-amd64", arch: "x86_64", cpu_model: "Intel(R) Xeon(R) Gold 6148 CPU @ 2.40GHz", cores: 2, virt: "kvm", mem: 2048, disk: 240, mounted: true, cpu: 6, memF: .22, diskF: .58, tcp: 60, procs: 96, up: 87}, quota_gb: 0, billing: "out", reset_type: "monthly", reset_day: 15, avg: 11, rxShare: 0.32, iface: "ens3", hostname: "tyo-iij", manualSplit: 52},
    {name: "US-LA-CN2GIA", country: "US", ip: "198.51.100.140", sysSpec: {os: "Debian GNU/Linux 12 (bookworm)", kernel: "6.1.0-31-amd64", arch: "x86_64", cpu_model: "Intel(R) Xeon(R) CPU E5-2680 v4 @ 2.40GHz", cores: 2, virt: "kvm", mem: 1024, disk: 20, cpu: 12, memF: .41, diskF: .29, tcp: 210, procs: 84, up: 55}, quota_gb: 2000, billing: "max", reset_type: "monthly", reset_day: 1, avg: 34, rxShare: 0.62, iface: "eth0", hostname: "lax-gia"},
    {name: "SG-Relay", country: "SG", ip: "203.0.113.201", sysSpec: {os: "Debian GNU/Linux 11 (bullseye)", kernel: "5.10.0-33-amd64", arch: "x86_64", cpu_model: "AMD EPYC 7543 32-Core Processor", cores: 1, virt: "openvz", mem: 256, disk: 3, cpu: 4, memF: .48, diskF: .52, tcp: 35, procs: 21, up: 12}, quota_gb: 300, billing: "sum", reset_type: "interval", interval_days: 30, anchorDaysAgo: 77, avg: 6.2, rxShare: 0.5, iface: "venet0", hostname: "sg-relay"},
    {name: "DE-Hetzner-AX", country: "DE", ip: "203.0.113.88", sysSpec: {os: "Debian GNU/Linux 12 (bookworm)", kernel: "6.1.0-28-amd64", arch: "x86_64", cpu_model: "AMD Ryzen 5 3600 6-Core Processor", cores: 12, virt: "none", mem: 65536, disk: 1024, cpu: 23, memF: .37, diskF: .63, tcp: 820, procs: 312, up: 203, swap: 4096}, quota_gb: 20480, billing: "out", reset_type: "monthly", reset_day: 5, avg: 260, rxShare: 0.28, iface: "enp7s0", hostname: "fsn-ax41"},
    {name: "KR-NAT-mini", country: "KR", ip: "198.51.100.9", sysSpec: {os: "Debian GNU/Linux 12 (bookworm)", kernel: "6.1.0-25-cloud-amd64", arch: "x86_64", cpu_model: "Intel Core Processor (Broadwell)", cores: 1, virt: "kvm", mem: 512, disk: 10, cpu: 3, memF: .29, diskF: .36, tcp: 18, procs: 44, up: 9}, quota_gb: 200, billing: "sum", reset_type: "manual", avg: 2.4, rxShare: 0.55, iface: "eth0", hostname: "kr-nat", manualAgo: 37, offlineAgo: 3 * H + 1260},
  ];

  let nextId = 1, nextCycle = 1;
  const S = [];
  const expiryDays = [14, 12, 3, null, 30, -2];
  for (const sd of SEEDS) {
    const s = {id: nextId++, note: "", reset_day: 1, interval_days: 30, ...sd, token: tok(), hourly: new Map(), cycles: [], created_at: first, last_seen: now0, rate_rx: 0, rate_tx: 0};
    s.anchor = iso(sd.anchorDaysAgo ? today - sd.anchorDaysAgo * D : first);
    const days = expiryDays[s.id - 1];
    s.expires_on = days == null ? "" : iso(today + days * D);
    if (sd.offlineAgo) s.last_seen = now0 - sd.offlineAgo;
    const stopAt = s.last_seen;
    // 每小时明细
    for (let k = DAYS - 1; k >= 0; k--) {
      const ds = today - k * D;
      const wk = new Date((ds + TZ_OFF) * 1000).getUTCDay();
      let daily = s.avg * (0.72 + 0.56 * rnd()) * (wk === 0 || wk === 6 ? 1.25 : 1);
      if (s.boost && k < s.boost[0]) daily *= s.boost[1];
      for (let h = 0; h < 24; h++) {
        const ts = ds + h * H;
        if (ts >= stopAt) break;
        const frac = ts + H > stopAt ? (stopAt - ts) / H : 1;
        const v = daily * GiB * W[h] * (0.65 + 0.7 * rnd()) * frac;
        const rx = Math.round(v * s.rxShare);
        s.hourly.set(ts, [rx, Math.round(v) - rx]);
      }
    }
    // 周期
    if (s.reset_type === "manual") {
      const t = today - sd.manualAgo * D + 14 * H + 23 * 60;
      s.cycles.push({start: first, end: t, closed: true, reason: "manual"}, {start: t, end: null, closed: false});
    } else {
      let b = nextB(s, first);
      while (b <= now0) { const e = nextB(s, b); s.cycles.push({start: b, end: e, closed: e <= now0, reason: e <= now0 ? "auto" : null}); b = e; }
      if (sd.manualSplit) {
        const t = today - sd.manualSplit * D + 10 * H + 47 * 60;
        const i = s.cycles.findIndex(c => c.start <= t && (c.end === null || t < c.end));
        if (i >= 0) { const c = s.cycles[i]; s.cycles.splice(i, 1, {start: c.start, end: t, closed: true, reason: "manual"}, {...c, start: t}); }
      }
    }
    for (const c of s.cycles) {
      c.id = nextCycle++; c.quota_gb = s.quota_gb; c.billing = s.billing; c.rx = 0; c.tx = 0;
      for (const [ts, [rx, tx]] of s.hourly) if (ts >= c.start && (c.end === null || ts < c.end)) { c.rx += rx; c.tx += tx; }
    }
    S.push(s);
  }

  // ---- 实时模拟：每次请求时补上距离上次的流量
  let lastTick = now0;
  function curCycle(s, now) {
    let c = s.cycles.find(x => !x.closed);
    if (!c) { const st = prevB(s, now) ?? now; c = {id: nextCycle++, start: st, end: nextB(s, st), closed: false, rx: 0, tx: 0, quota_gb: s.quota_gb, billing: s.billing}; s.cycles.push(c); }
    while (c.end !== null && now >= c.end) {
      c.closed = true; c.reason = "auto";
      const n = {id: nextCycle++, start: c.end, end: nextB(s, c.end), closed: false, rx: 0, tx: 0, quota_gb: s.quota_gb, billing: s.billing};
      s.cycles.push(n); c = n;
    }
    return c;
  }
  // ---- 系统指标：按时间生成的平滑曲线（同一时刻结果固定），实时图和历史图都由它而来
  const hash = (t, k) => { const x = Math.sin(t * 12.9898 + k * 78.233) * 43758.5453; return x - Math.floor(x); };
  const smooth = (t, k, period) => { const a = Math.floor(t / period), f = t / period - a, u = f * f * (3 - 2 * f); return hash(a, k) * (1 - u) + hash(a + 1, k) * u; };
  const MB = 1048576;
  function metricAt(s, t) {
    const p = s.sysSpec, k = s.id * 7, h = ld(Math.floor(t)).h;
    const wave = 0.6 + 0.8 * W[h] * 24 / 2.2;
    const cpu = Math.min(100, Math.max(0.2, p.cpu * wave * (0.6 + 0.8 * smooth(t, k, 300)) + 6 * (hash(Math.floor(t / 3), k) - 0.5)));
    const memT = p.mem * MB, diskT = p.disk * 1024 * MB, swapT = (p.swap || 0) * MB;
    const base = s.avg * (s.boost ? s.boost[1] : 1) * GiB * W[h] / H;
    const r = base * (0.6 + 0.8 * smooth(t, k + 1, 120)) * (0.85 + 0.3 * hash(Math.floor(t / 3), k + 2));
    return {
      ts: t, cpu: +cpu.toFixed(1), load1: +(cpu / 100 * p.cores * 1.1 + 0.02).toFixed(2),
      mem_used: Math.round(memT * Math.min(.95, p.memF * (0.92 + 0.16 * smooth(t, k + 3, 1800)))), mem_total: memT,
      swap_used: Math.round(swapT * 0.04 * smooth(t, k + 4, 7200)), swap_total: swapT,
      disk_used: Math.round(diskT * p.diskF * (1 + 0.002 * (t - now0) / 86400)), disk_total: diskT,
      rx_rate: r * s.rxShare, tx_rate: r * (1 - s.rxShare),
      tcp: Math.round(p.tcp * wave * (0.8 + 0.4 * smooth(t, k + 5, 240))), udp: Math.round(p.tcp * 0.08 * (0.5 + smooth(t, k + 6, 400))),
      procs: Math.round(p.procs * (0.95 + 0.1 * smooth(t, k + 7, 900))),
    };
  }
  function sysOf(s, now) {
    if (!s.sysSpec) return null;
    const m = metricAt(s, now), p = s.sysSpec;
    const extra = p.mounted;
    const rootSize = extra ? 40 * GiB : m.disk_total;
    const rootUsed = extra ? 11 * GiB : m.disk_used;
    const mounts = [{id:"252:1",path:"/",device:"/dev/vda1",fs:"ext4",remote:false,
      total:rootSize,used:rootUsed,avail:Math.floor((rootSize - rootUsed) * .96)}];
    if (extra) {
      const used = m.disk_used - rootUsed;
      mounts.push({id:"252:16",path:"/data",device:"/dev/vdb",fs:"xfs",remote:false,
        total:200 * GiB,used,avail:200 * GiB - used});
      mounts.push({id:"0:48",path:"/mnt/备份",device:"",fs:"nfs4",remote:true,
        total:1024 * GiB,used:794 * GiB,avail:230 * GiB});
    }
    return {cpu: m.cpu, load: [m.load1, +(m.load1 * .92).toFixed(2), +(m.load1 * .85).toFixed(2)],
      mem_total: m.mem_total, mem_used: m.mem_used, swap_total: m.swap_total, swap_used: m.swap_used,
      disk_total: m.disk_total, disk_used: m.disk_used, mounts, tcp: m.tcp, udp: m.udp, procs: m.procs,
      uptime: Math.round(p.up * 86400 + (now - now0) + 3600 * 5 + 1234)};
  }
  function metricsSeries(s, rng, now) {
    if (!s.sysSpec) return [];
    const end = s.offlineAgo ? s.last_seen : now;
    const spans = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800};
    const span = spans[rng] || 240, step = rng in spans ? Math.max(60, Math.ceil(span / 240 / 60) * 60) : 3;
    const out = [];
    const start = now - span;
    const first = rng in spans ? start - start % step : start;
    for (let t = first; t <= end; t += step)
      out.push(metricAt(s, Math.max(start, t)));
    return out;
  }

  // 从演示监控曲线初始化历史峰值，再随实时采样更新。
  function updatePeaks(s, m) {
    s.peak_rx = Math.max(s.peak_rx || 0, m.rx_rate);
    s.peak_tx = Math.max(s.peak_tx || 0, m.tx_rate);
  }
  for (const s of S) {
    const end = s.last_seen - s.last_seen % 60;
    for (let t = end - 7 * D; t <= end; t += 60) updatePeaks(s, metricAt(s,t));
    const m = metricAt(s, s.last_seen);
    s.rate_rx = m.rx_rate; s.rate_tx = m.tx_rate;
    updatePeaks(s, m);
  }
  function tick() {
    const now = nowS(), dt = now - lastTick;
    if (dt <= 0) return;
    lastTick = now;
    const h = ld(now).h;
    for (const s of S) {
      if (s.offlineAgo || s.fresh) continue;
      const base = s.avg * (s.boost ? s.boost[1] : 1) * GiB * W[h] / H;
      const mt = metricAt(s, now);
      s.rate_rx = mt.rx_rate; s.rate_tx = mt.tx_rate;
      updatePeaks(s, mt);
      const rx = Math.round(s.rate_rx * Math.min(dt, 600)), tx = Math.round(s.rate_tx * Math.min(dt, 600));
      const hb = now - now % H, cell = s.hourly.get(hb) || [0, 0];
      s.hourly.set(hb, [cell[0] + rx, cell[1] + tx]);
      const c = curCycle(s, now); c.rx += rx; c.tx += tx;
      s.last_seen = now;
    }
  }
  tick();

  // 首页和延迟详情共用同一组分钟样本。中转节点刚启用第一个探测任务。
  function latencyPoints(s, task, start, end, bucket) {
    const points = [], base = (task.base ?? 5) + s.id * 3;
    if (s.id === 4 && task.id === 2) start = Math.max(start, now0 + task.interval);
    const stop = Math.min(end, s.last_seen);
    for (let b = Math.ceil(start / bucket) * bucket; b <= stop; b += bucket) {
      const k = hash(b / 60 + task.id * 7 + s.id, 0);
      const spike = k > .93 ? base * (1 + k * 2) : 0;
      const loss = k < .03 ? 20 : s.id === 1 && task.id === 3 ? 5 : 0;
      const ms = base + hash(b + task.id, 0) * base * .15 + spike;
      points.push([b, ms, loss, base * .05 + hash(b * 3, 0) * 2, base * 1.2 + spike, 0]);
    }
    return points;
  }
  function cardMetrics(s, now, online) {
    const rate_history = [];
    if (online && s.sysSpec) {
      for (let i = Math.min(15, Math.floor(900 / IV.interval)); i >= 0; i--) {
        const m = metricAt(s, s.last_seen - i * IV.interval);
        rate_history.push([+m.rx_rate.toFixed(2), +m.tx_rate.toFixed(2)]);
      }
    }
    const assigned = LT.filter(t => t.servers.includes(s.id));
    const tasks = assigned.slice(0,3).map(t => {
      const points = latencyPoints(s, t, now - 900, now, 60).map(([ts, ms, loss]) => [ts, +ms.toFixed(2), loss]);
      const last = online && points.length ? points[points.length-1] : null;
      return {id:t.id, name:t.name, points, last:last?.[1] ?? null, last_loss:last?.[2] ?? null, error:false};
    });
    return {rate_history, latency:{count:assigned.length, tasks}};
  }
  function summary(s, now) {
    const c = curCycle(s, now), t0 = dayStart(now);
    const total = {rx:0, tx:0};
    for (const cycle of s.cycles) { total.rx += cycle.rx; total.tx += cycle.tx; }
    let rx = 0, tx = 0;
    const m0 = t0 - (ld(now).d - 1) * D, month = {rx:0,tx:0};
    for (const [ts, v] of s.hourly) if (ts >= m0) {
      month.rx += v[0]; month.tx += v[1];
      if (ts >= t0) { rx += v[0]; tx += v[1]; }
    }
    const online = s.last_seen > 0 && now - s.last_seen <= offlineAfter();
    return {
      id: s.id, name: s.name, note: s.note, quota_gb: s.quota_gb, billing: s.billing, reset_type: s.reset_type,
      reset_day: s.reset_day, interval_days: s.interval_days, anchor: s.anchor, online, last_seen: s.last_seen,
      peak_rx: s.peak_rx ?? null, peak_tx: s.peak_tx ?? null,
      notify_offline: s.notify_offline !== false, expires_on: s.expires_on,
      rate_rx: online ? s.rate_rx : null, rate_tx: online ? s.rate_tx : null, iface: s.iface || "", hostname: s.hostname || "",
      ip: s.ip || "", country: s.countryManual || s.country || "", country_manual: s.countryManual || "", country_auto: s.country || "", sys: sysOf(s, online ? now : s.last_seen),
      info: s.sysSpec ? {os: s.sysSpec.os, kernel: s.sysSpec.kernel, arch: s.sysSpec.arch, cpu_model: s.sysSpec.cpu_model, cores: s.sysSpec.cores, virt: s.sysSpec.virt} : null,
      today: {rx, tx}, month, total, cycle: {id: c.id, start: c.start, end: c.end, rx: c.rx, tx: c.tx, used: billed(c.rx, c.tx, s.billing)},
    };
  }

  function clean(b, partial) {
    const o = {};
    if ("expires_on" in b || !partial) {
      const date = "expires_on" in b ? b.expires_on : "";
      if (date !== "" && (typeof date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(date) || date < "2000-01-01" || date > "2200-12-31" ||
          !Number.isFinite(Date.parse(date)) || new Date(date).toISOString().slice(0,10) !== date))
        throw new Error("到期日期无效");
      o.expires_on = date;
    }
    if ("notify_offline" in b) o.notify_offline = !!b.notify_offline;
    if ("name" in b || !partial) { const n = String(b.name || "").trim().slice(0, 64); if (!n) throw new Error("名称不能为空"); o.name = n; }
    if ("quota_gb" in b || !partial) o.quota_gb = Math.max(0, +b.quota_gb || 0);
    if ("billing" in b || !partial) { if (!["sum", "out", "in", "max"].includes(b.billing || "sum")) throw new Error("计费方式无效"); o.billing = b.billing || "sum"; }
    if ("reset_type" in b || !partial) { if (!["monthly", "interval", "manual"].includes(b.reset_type || "monthly")) throw new Error("重置方式无效"); o.reset_type = b.reset_type || "monthly"; }
    if ("reset_day" in b || !partial) { const d = +b.reset_day || 1; if (d < 1 || d > 31) throw new Error("重置日须在 1–31"); o.reset_day = d; }
    if ("interval_days" in b || !partial) { const n = +b.interval_days || 30; if (n < 1 || n > 3650) throw new Error("间隔天数须在 1–3650"); o.interval_days = n; }
    if (b.anchor) o.anchor = b.anchor;
    if ("country" in b) { const c = String(b.country || "").trim().toUpperCase(); if (c && !/^[A-Z]{2}$/.test(c)) throw new Error("地区请填两位国家代码，例如 SG、HK、US"); o.countryManual = c; }
    return o;
  }

  // 演示站同样需要输入密码；登录状态记在本浏览器，关闭后再打开不用重新登录
const LS_KEY = "vt-demo-login";
let loggedIn = false;
  // 演示站记住上一次的主题选择
  let theme0 = "dark"; try { theme0 = localStorage.getItem("vt-theme") || "dark"; } catch (e) {}
  const IV = {interval: 3, idle_interval: 3, site_name: "VPS 流量", theme: theme0, offline_notify: true, offline_after: 180};
  const offlineAfter = () => Math.max(IV.offline_after, Math.max(IV.interval, IV.idle_interval) * 2 + 30);
try { loggedIn = Number(localStorage.getItem(LS_KEY) || 0) > Date.now(); } catch (e) {}
const keepLogin = on => { try { on ? localStorage.setItem(LS_KEY, String(Date.now() + 30 * 86400000)) : localStorage.removeItem(LS_KEY); } catch (e) {} };
  const GR = [
    {id: 1, name: "亚洲", servers: S.filter(s => ["HK","JP","SG","KR"].includes(s.country)).map(s => s.id)},
    {id: 2, name: "北美", servers: S.filter(s => s.country === "US").map(s => s.id)},
    {id: 3, name: "欧洲", servers: S.filter(s => s.country === "DE").map(s => s.id)},
    {id: 4, name: "中转", servers: S.filter(s => ["HK","SG"].includes(s.country)).map(s => s.id)}
  ];
  const LT = [
    {id: 1, name: "1.1.1.1", kind: "icmp", host: "1.1.1.1", port: 0, interval: 60, base: 3, servers:[1,3,5,6]},
    {id: 2, name: "8.8.8.8", kind: "icmp", host: "8.8.8.8", port: 0, interval: 60, base: 2, servers:[1,4]},
    {id: 3, name: "HK-IX", kind: "tcp", host: "hkix.example.com", port: 443, interval: 60, base: 32, servers:[1,5]},
  ];
  const R = (status, obj) => new Response(JSON.stringify(obj), {status, headers: {"Content-Type": "application/json"}});

  function setGroups(sid, groups) {
    if (!Array.isArray(groups)) return;
    for (const g of GR) {
      g.servers = g.servers.filter(id => id !== sid);
      if (groups.includes(g.id)) g.servers.push(sid);
    }
  }

  async function handle(path, method, body, qs) {
    const now = nowS();
    if (path === "/api/site") return R(200, {name: IV.site_name, theme: IV.theme});
    if (path === "/api/login" && method === "POST") {
      if (String(body.password || "") === "demo") { loggedIn = true; keepLogin(true); return R(200, {ok: true}); }
      await new Promise(r => setTimeout(r, 500)); return R(401, {error: "密码错误"});
    }
    if (path === "/api/logout") { loggedIn = false; keepLogin(false); return R(200, {ok: true}); }
    if (!loggedIn) return R(401, {error: "未登录"});
    tick();
    if (path === "/api/range") {
      const [start, days] = parseRange(qs, now), end = start + days * D;
      const servers = S.map(s => { let rx = 0, tx = 0; for (const [ts, v] of s.hourly) if (ts >= start && ts < end) { rx += v[0]; tx += v[1]; }
        return {id: s.id, name: s.name, billing: s.billing, rx, tx, used: billed(rx, tx, s.billing)}; });
      return R(200, {start: iso(start), end: iso(end - D), servers, rx: servers.reduce((a, x) => a + x.rx, 0), tx: servers.reduce((a, x) => a + x.tx, 0)});
    }
    if (path === "/api/password") return R(400, {error: "演示站不能修改密码"});
    if (path === "/api/meta") return R(200, {tz: "Asia/Shanghai", now, base_url: "https://traffic.example.com", install_base: "https://get.example.com", telegram: true, session_days: 30, ...IV, agent: {repo: "Ronin52658/vps-traffic", commit: "0123456789abcdef0123456789abcdef01234567", install_sha256: "0".repeat(64)}, offline_effective: offlineAfter()});
    if (path === "/api/notify/test") return R(400, {error: "演示站不会真的发送 Telegram 消息"});
    if (path === "/api/order" && method === "POST") {
      const ids = body.ids || [];
      S.sort((a, b) => ids.indexOf(a.id) - ids.indexOf(b.id));
      return R(200, {ok: true});
    }
    if (path === "/api/settings" && method === "POST") {
      const next = {};
      if ("theme" in body) {
        if (!["system", "light", "dark"].includes(body.theme)) throw new Error("主题无效");
        next.theme = body.theme;
      }
      if ("site_name" in body) {
        const n = String(body.site_name).replace(/[<>]/g, "").trim();
        if (n.length < 1 || n.length > 40) throw new Error("面板名称须为 1–40 个字符");
        next.site_name = n;
      }
      for (const k of ["interval", "idle_interval"]) if (k in body) {
        const n = +body[k]; if (typeof body[k] === "boolean" || !Number.isInteger(n) || n < 1 || n > 300) throw new Error("间隔须在 1–300 秒"); next[k] = n;
      }
      if ("offline_notify" in body) {
        if (![true,false,1,0,"1","0"].includes(body.offline_notify)) throw new Error("通知开关无效");
        next.offline_notify = !!+body.offline_notify;
      }
      if ("offline_after" in body) { const n = +body.offline_after; if (!Number.isInteger(n) || n < 60 || n > 3600) throw new Error("离线判定时间须在 1–60 分钟"); next.offline_after = n; }
      Object.assign(IV, next);
      return R(200, {ok: true, ...IV, offline_effective: offlineAfter()});
    }
    if (path === "/api/restore" && method === "POST") {
      const head = new Uint8Array(await body.slice(0, 16).arrayBuffer());
      if (String.fromCharCode(...head) !== "SQLite format 3\u0000") return R(400, {error: "这不是 SQLite 数据库文件"});
      const st = iso(now).replaceAll("-", "") + "-" + p2(ld(now).h) + "0000";
      return R(200, {servers: S.length, cycles: S.reduce((a, s) => a + s.cycles.length, 0), hourly: S.reduce((a, s) => a + s.hourly.size, 0), safety_copy: `traffic.db.before-restore-${st}`});
    }
    if (path === "/api/trend") {
      const hours = +qs.get("hours"), gid = +qs.get("group"), g = GR.find(x => x.id === gid);
      const step = {1:60, 6:180, 24:720}[hours], start = now - now % step - hours * 3600, points = [], cpu = [];
      if (!step) throw new Error("时段无效");
      const members = S.filter(s => s.sysSpec && (!gid || g?.servers.includes(s.id)));
      for (let t = start; t <= now; t += step) {
        const active = members.filter(s => !s.offlineAgo || t <= s.last_seen);
        if (!active.length) continue;
        let rx = 0, tx = 0;
        let sum = 0, peak = 0;
        for (const s of active) {
          const m = metricAt(s, t);
          sum += m.cpu;
          peak = Math.max(peak, m.cpu);
          rx += m.rx_rate;
          tx += m.tx_rate;
        }
        points.push([t, rx, tx]);
        cpu.push([t, sum / active.length, peak]);
      }
      return R(200, {start, step, points, cpu});
    }
    if (path === "/api/servers") {
      if (method === "GET") return R(200, S.map(s => {
        const row = summary(s, now);
        return {...row, ...cardMetrics(s, now, row.online)};
      }));
      const f = clean(body);
      const s = {id: nextId++, note: "", ...f, anchor: f.anchor || iso(now), token: tok(), hourly: new Map(), cycles: [], created_at: now, last_seen: 0, rate_rx: 0, rate_tx: 0, avg: 0, rxShare: 0.5, fresh: true};
      curCycle(s, now); S.push(s);
      setGroups(s.id, body.groups);
      return R(200, {id: s.id, token: s.token});
    }
    // ---- 分组
    if (path === "/api/groups" && method === "GET") return R(200, GR);
    if (path === "/api/groups" && method === "POST") {
      const n = String(body.name || "").trim(); if (!n || n.length > 20) return R(400, {error: "分组名称须为 1–20 个字符"});
      const g = {id: GR.reduce((a, x) => Math.max(a, x.id), 0) + 1, name: n, servers: body.servers || []}; GR.push(g); return R(200, {id: g.id});
    }
    if (path === "/api/groups/order") { GR.sort((a, b) => body.ids.indexOf(a.id) - body.ids.indexOf(b.id)); return R(200, {ok: true}); }
    const gm = path.match(/^\/api\/groups\/(\d+)$/);
    if (gm) {
      const i = GR.findIndex(g => g.id === +gm[1]); if (i < 0) return R(404, {error: "分组不存在"});
      if (method === "DELETE") GR.splice(i, 1); else { GR[i].name = String(body.name || "").trim() || GR[i].name; GR[i].servers = body.servers ?? GR[i].servers; }
      return R(200, {ok: true});
    }
    // ---- 延迟监测（演示数据：按任务和时间生成的稳定伪随机曲线）
    if (path === "/api/latency" && method === "GET") return R(200, {tasks: LT, intervals: [30, 60, 120, 300]});
    if (path === "/api/latency" && method === "POST") {
      if (!/^[A-Za-z0-9.:-]+$/.test(body.host || "") || /^-/.test(body.host)) return R(400, {error: "目标须为 IP 或域名"});
      const t = {id: LT.reduce((a, x) => Math.max(a, x.id), 0) + 1, name: body.name || body.host, kind: body.kind, host: body.host,
                 port: body.kind === "tcp" ? +body.port : 0, interval: +body.interval || 60, servers: body.servers || []};
      LT.push(t); return R(200, {id: t.id});
    }
    if (path === "/api/latency/order" && method === "POST") { LT.sort((a, b) => body.ids.indexOf(a.id) - body.ids.indexOf(b.id)); return R(200, {ok: true}); }
    let lm = path.match(/^\/api\/latency\/server\/(\d+)$/);
    if (lm) { LT.forEach(t => { t.servers = t.servers.filter(x => x !== +lm[1]); if (body.tasks.includes(t.id)) t.servers.push(+lm[1]); }); return R(200, {ok: true}); }
    lm = path.match(/^\/api\/latency\/(\d+)$/);
    if (lm) {
      const i = LT.findIndex(t => t.id === +lm[1]); if (i < 0) return R(404, {error: "测试目标不存在"});
      if (method === "DELETE") LT.splice(i, 1);
      else Object.assign(LT[i], {name: body.name || body.host, kind: body.kind, host: body.host, port: body.kind === "tcp" ? +body.port : 0, interval: +body.interval, servers: body.servers ?? LT[i].servers});
      return R(200, {ok: true});
    }
    const m = path.match(/^\/api\/servers\/(\d+)(?:\/(daily|hourly|cycles|reset|token|enroll|metrics|latency))?$/);
    if (!m) return R(404, {error: "not found"});
    const s = S.find(x => x.id === +m[1]), sub = m[2];
    if (!s) return R(404, {error: "服务器不存在"});
    if (!sub && method === "GET") return R(200, {...summary(s, now), token: s.token});
    if (!sub && method === "PUT") {
      const c = curCycle(s, now);
      Object.assign(s, clean(body, true));
      if (body.anchor === null) s.anchor = iso(s.created_at);
      setGroups(s.id, body.groups);
      c.end = nextB(s, now); c.quota_gb = s.quota_gb; c.billing = s.billing;
      return R(200, {ok: true});
    }
    if (!sub && method === "DELETE") {
      setGroups(s.id, []);
      LT.forEach(t => { t.servers = t.servers.filter(id => id !== s.id); });
      S.splice(S.indexOf(s), 1);
      return R(200, {ok: true});
    }
    if (sub === "daily") {
      const [start, days] = parseRange(qs, now), out = [];
      for (let i = 0; i < days; i++) {
        const a = start + i * D; let rx = 0, tx = 0;
        for (let h = 0; h < 24; h++) { const v = s.hourly.get(a + h * H); if (v) { rx += v[0]; tx += v[1]; } }
        out.push({date: iso(a), rx, tx});
      }
      return R(200, out);
    }
    if (sub === "metrics") return R(200, metricsSeries(s, qs.get("range") || "live", now));
    if (sub === "latency") {
      const spans = {"1h": H, "6h": 6 * H, "12h": 12 * H, "24h": D, "7d": 7 * D, "30d": 30 * D};
      const r = qs.get("range") || "1h";
      let start = now - (spans[r] || H), end = now;
      if (r === "custom") { start = Math.max(+qs.get("start"), now - 30 * D); end = Math.min(+qs.get("end"), now); }
      const bucket = Math.max(60, Math.ceil((end - start) / 300 / 60) * 60);
      const tasks = LT.filter(t => t.servers.includes(s.id)).map(t => {
        const pts = latencyPoints(s, t, start, end, bucket);
        const latest = latencyPoints(s, t, Math.max(start, Math.min(s.last_seen, end) - 60), end, 60).at(-1) || [null,null,null];
        const mean = i => pts.length ? pts.reduce((a, p) => a + p[i], 0) / pts.length : null;
        return {id: t.id, name: t.name, kind: t.kind, host: t.host, port: t.port, interval: t.interval, points: pts,
                stats: {last: latest[1], last_loss: latest[2], avg: mean(1), loss: mean(2), jitter: mean(3), error: false}};
      });
      return R(200, {start, end, bucket, tasks});
    }
    if (sub === "hourly") {
      const a = detailDay(qs.get("date") ?? iso(now), now);
      return R(200, Array.from({length: 24}, (_, h) => { const v = s.hourly.get(a + h * H) || [0, 0]; return {hour: h, rx: v[0], tx: v[1]}; }));
    }
    if (sub === "cycles") {
      curCycle(s, now);
      return R(200, [...s.cycles].sort((a, b) => b.start - a.start || b.id - a.id).map(c => ({
        id: c.id, start: c.start, end: c.end, rx: c.rx, tx: c.tx, used: billed(c.rx, c.tx, c.billing), quota_gb: c.quota_gb,
        billing: c.billing, closed: c.closed, closed_at: c.closed ? c.end : null, reason: c.reason || null})));
    }
    if (sub === "reset" && method === "POST") {
      const c = curCycle(s, now); c.closed = true; c.reason = "manual"; c.end = now;
      s.cycles.push({id: nextCycle++, start: now, end: nextB(s, now), closed: false, rx: 0, tx: 0, quota_gb: s.quota_gb, billing: s.billing});
      return R(200, {ok: true});
    }
    if (sub === "token" && method === "POST") {
      delete s.enrollment;
      s.token = tok();
      return R(200, {token: s.token});
    }
    if (sub === "enroll" && method === "POST") {
      if ("reuse_code" in body && s.enrollment?.expires > now && s.enrollment.expires <= now + 600) {
        if (body.reuse_code !== s.enrollment.code)
          return R(409, {error: "已有其他有效注册码", enrollment_conflict: true});
        return R(200, {code:s.enrollment.code, expires_in:s.enrollment.expires - now});
      }
      s.enrollment = {code:tok().slice(0, 22), expires:now + 600};
      return R(200, {code:s.enrollment.code, expires_in:600});
    }
    return R(405, {error: "method not allowed"});
  }
  function detailDay(day, now) {
    if (!/^(?:20\d\d|21\d\d|2200)-\d\d-\d\d$/.test(day) || iso(fromIso(day)) !== day)
      throw new Error("日期格式须为有效的 YYYY-MM-DD");
    const start = fromIso(day), today = dayStart(now);
    if (start > today) throw new Error("查询日期不能晚于面板今天");
    if (start < today - 399 * D) throw new Error("查询包含已过期的明细，请查看历史周期");
    return start;
  }
  function parseRange(qs, now) {
    if (qs.has("start") || qs.has("end")) {
      if (!qs.get("start") || !qs.get("end")) throw new Error("请同时提供开始日期和结束日期");
      const a = detailDay(qs.get("start"), now), b = detailDay(qs.get("end"), now);
      if (b < a) throw new Error("结束日期不能早于开始日期");
      const days = Math.round((b - a) / D) + 1;
      if (days > 400) throw new Error("区间最长 400 天");
      return [a, days];
    }
    const n = qs.get("days") ?? "30";
    if (!/^[+-]?\d+$/.test(n)) throw new Error("天数须为整数");
    const days = Math.max(1, Math.min(+n, 400));
    return [dayStart(now) - (days - 1) * D, days];
  }

  const realFetch = window.fetch.bind(window);
  window.fetch = async (input, opt = {}) => {
    const u = new URL(typeof input === "string" ? input : input.url, location.protocol === "file:" ? "https://demo.invalid/" : location.href);
    if (!u.pathname.startsWith("/api/")) return realFetch(input, opt);
    let body = opt.body;
    if (typeof body === "string") { try { body = JSON.parse(body); } catch { body = {}; } }
    await new Promise(r => setTimeout(r, 60 + Math.random() * 120));
    try { return await handle(u.pathname, (opt.method || "GET").toUpperCase(), body || {}, u.searchParams); }
    catch (e) { return R(400, {error: e.message}); }
  };

  // 下载备份在演示站改为提示
  document.addEventListener("click", e => {
    const a = e.target.closest && e.target.closest('a[href="/api/backup"]');
    if (a) { e.preventDefault(); if (typeof toast === "function") toast("演示站不提供下载，正式部署后即可下载备份"); }
  }, true);
})();

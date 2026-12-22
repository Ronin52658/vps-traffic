// 在 vps-traffic 仓库根目录执行 node tests/check_ui.cjs
// 使用内存里的模拟 DOM 和请求队列。没有实际网络访问或服务器操作。
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const html = fs.readFileSync("index.html", "utf8");
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]);
scripts.forEach(s => new vm.Script(s));
const main = scripts.find(s => s.includes("async function renderDetail()"));
const end = main.indexOf('fetch("/api/site")');
assert.ok(end > 0);
const nodes = new Map();
function element(id) {
  if (!nodes.has(id)) nodes.set(id, {
    style:{}, classList:{add(){},remove(){}}, querySelectorAll(){return []},
    focus(options){ ctx.document.activeElement = this; this.preventScroll = options?.preventScroll; },
    matches(){return false;},
    reset_type:{value:"monthly"},querySelector(){return null}
  });
  return nodes.get(id);
}
const queue = [];
const writes = [];
const fakeApi = (path, options) => {
  if (options?.method) {
    writes.push({path, method:options.method});
    return Promise.resolve({});
  }
  return new Promise(resolve => queue.push({path, resolve}));
};
const ctx = vm.createContext({
  document:{querySelector:element, body:element("body")},
  fakeApi, prompt:()=>"server-A"
});
const run = code => vm.runInContext(code,ctx);
run(main.slice(0,end));
run(`api = fakeApi; refresh = loadGroups = tabMonitor = async () => {};
     toast = () => {}; META.tz = "Asia/Shanghai";`);
function reply(server) {
  const q = queue.shift();
  assert.equal(q.path, "/api/servers/" + server.id);
  q.resolve(server);
}
async function check() {
  const a = {id:1,name:"server-A",cycle:{rx:0,tx:0,used:0},today:{rx:0,tx:0},billing:"sum"};
  const b = {...a,id:2,name:"server-B"};
  const trigger = element(".server-id");
  trigger.isConnected = true;
  trigger.focus();
  const slow = run("openDetail(1)");
  assert.equal(element("#mainView").inert,true);
  assert.equal(ctx.document.activeElement,element("#closeBtn"));
  assert.match(element("#panel").innerHTML,/id="closeBtn"/);
  const pendingA = queue.shift();
  assert.equal(pendingA.path, "/api/servers/1");
  run("closeSheet()");
  assert.equal(element("#mainView").inert,false);
  assert.equal(ctx.document.activeElement,trigger);
  assert.equal(trigger.preventScroll,true);
  const fast = run("openDetail(2)");
  reply(b);
  await fast;
  assert.equal(ctx.document.activeElement,element("#closeBtn"));
  const settings = run('TAB = "settings"; renderDetail()');
  reply(b);
  await settings;
  assert.ok(element("#panel").innerHTML.includes(b.name));
  pendingA.resolve(a);
  await slow;
  const title = element("#panel").innerHTML.includes(a.name) ? a.name : b.name;
  console.log("最后打开服务器 B，A 的旧请求延迟返回。当前标题", title, "当前 CUR", run("CUR"));
  // 仅检查前端生成的请求地址。模拟确认输入 server-A，所有请求止于 fakeApi。
  await element("#delBtn").onclick();
  console.log("模拟输入 server-A 后生成的操作", writes);
  run('META.tz = "Asia/Shanghai"; Date.now = () => Date.parse("2026-12-01T04:00:00Z")');
  const start = Date.parse("2026-01-01T00:00:00+08:00") / 1000;
  const range = run(`cycleRange({start:${start}, end:${start+730*86400}})`);
  assert.equal(range.start,"2026-01-01");
  assert.equal(range.end,"2026-12-01");
  const clipped = run("cycleRange({start: 1704067200, end: null})");
  assert.equal(clipped.clipped,true);
  assert.equal(run("daysBetween('" + clipped.start + "','" + clipped.end + "')"),400);
  console.log("PASS 长周期按当前日期和保留期截断");
  if (title !== b.name || writes.length) {
    console.error("FAIL 旧响应覆盖了当前服务器设置，请检查操作目标。");
    process.exitCode = 1;
  } else console.log("PASS 未发生跨服务器误操作。");
}
async function checkOrder() {
  const requests = [];
  ctx.recordOrder = async (path, opt) => requests.push([path, opt.method, JSON.parse(opt.body).ids]);
  element("#orderList").children = [];
  run("SERVERS = [{id:7},{id:2},{id:15}]; renderOrder = renderList = () => {}; api = recordOrder;");
  await run("moveServer(0, 2)");
  await run("moveServer(1, 1)");
  assert.deepEqual(requests, [["/api/order", "POST", [2,15,7]]]);
  assert.equal(run("SERVERS.map(s => s.id).join()"), "2,15,7");
  run('api = async () => {throw new Error("offline")}');
  await run("moveServer(2, 0)");
  assert.equal(run("SERVERS.map(s => s.id).join()"), "2,15,7");
  assert.equal(run("orderSaving"), false);
  console.log("PASS 拖动提交顺序、原位松开不写入、保存失败回滚");

  element("#groupOrder").children = [];
  element("#groupBar").dataset = {};
  run("api = recordOrder; renderGroupMgr = () => {}; GROUP = 8;");
  run('GROUPS = [{id:8,name:"亚洲",servers:[7,2]},{id:3,name:"欧洲",servers:[15]},{id:6,name:"中转",servers:[2]}]');
  await run("moveGroup(2, 0)");
  assert.deepEqual(requests[1], ["/api/groups/order", "POST", [6,8,3]]);
  assert.equal(run("GROUP"), 8);
  assert.equal(run("visibleServers().map(s=>s.id).join()"), "2,7");
  assert.match(element("#groupBar").innerHTML, /全部.*中转.*亚洲.*欧洲/s);
  const bar = element("#groupBar").innerHTML;
  run('api = async () => {throw new Error("offline")}');
  await run("moveGroup(0, 2)");
  assert.equal(run("GROUPS.map(g=>g.id).join()"), "6,8,3");
  assert.equal(element("#groupBar").innerHTML, bar);
  assert.equal(run("groupSaving"), false);
  assert.equal(run("SERVERS.map(s=>s.id).join()"), "2,15,7");
  console.log("PASS 分组排序、首页分组栏同步、保留选中分组和成员、失败回滚");
}
function checkMounts() {
  const mounts = [
    {device:"/dev/vdb",path:"/data & 资料",fs:"xfs",remote:false,total:100,used:72,avail:26},
    {device:"",path:"/nas",fs:"nfs4",remote:true,total:null,used:null,avail:null}
  ];
  const markup = run(`mountInfo({mounts:${JSON.stringify(mounts)}})`);
  assert.match(markup, /data &amp; 资料/);
  assert.match(markup, /72.0%/);
  assert.match(markup, /可用 26 B/);
  assert.match(markup, /网络或共享 1 项/);
  assert.match(markup, /容量不可用/);
  assert.equal(run("mountInfo({disk_total:100})"), "");
  console.log("PASS 挂载点、可用容量、网络盘与旧版 Agent 显示");
  run('META.agent = {local_only:true, repo:"test/repo", commit:"abc", install_sha256:"00"}');
  const cmd = run('installCmd("sample")');
  assert.match(cmd, /sha256sum -c - && sh \.\/install\.sh --agent-file \.\/agent\.sh/);
  assert.doesNotMatch(cmd, /github|--ref/);
  assert.equal(run('altInstallHtml("sample")'), "");
  run("delete META.agent.local_only");
  assert.match(run('installCmd("sample")'), /raw\.githubusercontent\.com\/test\/repo\/abc\/install\.sh/);
  const alt = run('altInstallHtml("sample")');
  assert.match(alt, /gh-proxy\.com → ghproxy\.net → GitHub/);
  assert.match(alt, /data-copy="altMir"/);
  assert.match(alt, /data-copy="altUpgrade"/);
  assert.doesNotMatch(alt, /ghfast\.top/);
  assert.match(run('mirrorCmd("sample")'), /--agent-file .*--token 'sample'/);
  assert.doesNotMatch(run('mirrorCmd(null)'), /sample|--token|--server/);
  assert.match(run('mirrorCmd(null)'), /--agent-file .*--upgrade/);
  console.log("PASS 本地安装、已发布版本安装命令");
}
function checkResourceUsage() {
  // 只取实际文字，不能仅在 title 或 aria-label 中提供容量。
  const text = markup => markup.replace(/<[^>]*>/g,"").replace(/\s+/g,"");
  const resources = (mem, disk, online=true) => {
    const markup = run(`card({online:${online},cycle:{used:0},sys:{
      mem_used:${mem},mem_total:2*GiB,disk_used:${disk},disk_total:16*GiB
    }})`);
    return text(markup.split('<div class="res">')[1].split('<div class="usage-band">')[0]);
  };
  assert.match(resources("1.5*GiB","GiB/2"),/内存75\.0%1\.5\/2GB硬盘3\.1%512MB\/16GB/);
  assert.match(resources(0,0),/内存0\.0%0B?\/2GB硬盘0\.0%0B?\/16GB/);
  assert.equal(resources("1.5*GiB","GiB/2",false),resources(null,null));
  assert.doesNotMatch(resources(null,null),/GB|MB|0%|NaN|Infinity/);

  // 两台在线机器容量不同，另有缺少已用量和离线但保留旧值的节点。
  ctx.document.documentElement = {dataset:{skin:"classic"}};
  run(`GROUP=0; GROUPS=[]; SERVERS=[
    [true,1,2,1,4], [true,5,6,3,12], [true,null,8,null,32], [false,8,8,32,32]
  ].map(([online,m,mt,d,dt],id)=>({id,online,cycle:{used:0},today:{rx:0,tx:0},
    sys:{mem_used:m==null?null:m*GiB,mem_total:mt*GiB,disk_used:d==null?null:d*GiB,disk_total:dt*GiB}
  }))`);
  for (const [skin,selector] of [["classic","#cluster"],["sand","#skinSummary"]]) {
    ctx.document.documentElement.dataset.skin = skin;
    run("renderTiles(false)");
    const summary = text(element(selector).innerHTML);
    assert.match(summary,/6\/8GB/);
    assert.match(summary,/4\/16GB/);
    assert.match(summary,/75%/);
    assert.match(summary,/25%/);
  }
  ctx.document.documentElement.dataset.skin = "classic";
  console.log("PASS 首页内存和硬盘同时显示百分比与容量，集群仅汇总在线有效样本");
}
function checkNodeCard() {
  const markup=run(`card({id:7,name:"node",online:true,cycle:{used:GiB},quota_gb:0,reset_type:"monthly",
    info:{os:"Debian 13",cpu_model:"A & B",cores:4,virt:"kvm",arch:"x86_64"},
    sys:{load:[0,1.24,2],swap_total:200,swap_used:40,tcp:17,udp:2,procs:101},
    latency:{count:2,tasks:[
      {name:"<a>",last:10,last_loss:0,points:[[1,10,0]]},
      {name:"edge",last:null,last_loss:100,points:[[1,null,100]]}]},
    rate_history:[[100,30],[210,28]]})`);
  assert.match(markup, /<button class="server-id"[^>]*>.*?node<\/span><\/button>.*?class="status"[^>]*>.*?在线/s);
  assert.doesNotMatch(markup, /class="go"|M6 18 18 6M6 6h12v12/);
  assert.match(markup,/Debian 13 · KVM · x86_64.*A &amp; B.*CPU · 4 核.*负载 0\.00 \/ 1\.24 \/ 2\.00.*Swap 20%.*月度流量.*1\.00 GB \/ ∞/s);
  assert.match(markup,/rate-plot.*<svg class="micro".*data-jump="latency".*10 ms.*丢包 50%.*&lt;a&gt;.*超时.*100%.*TCP 17 · UDP 2 · 101 进程/s);
  assert.doesNotMatch(markup,/到期|data-jump="settings"/);
  assert.doesNotMatch(run('card({id:1,cycle:{used:0},expires_on:""})'),/到期|data-jump="settings"/);
  assert.match(run('card({id:1,cycle:{used:0},expires_on:todayIso()})'),/data-jump="settings".*class="due">今天到期/);
  assert.match(markup,/class="row-head".*class="processor".*class="resource-box".*CPU · 4 核.*内存.*硬盘.*月度流量.*class="transfer".*class="probe.*class="node-foot"/s);
  assert.doesNotMatch(markup,/NaN|undefined|<a>|价格/);
  assert.match(run('probeStrip({latency:{tasks:[]}})'), /data-jump="targets".*未配置探测目标/);
  assert.match(run('probeStrip({online:true,latency:{tasks:[{name:"A",last:null,last_loss:null}]}})'), /等待探测/);
  assert.match(run('probeStrip({online:true,latency:{tasks:[{name:"A",error:true}]}})'), /探测失败/);
  assert.equal(run('expiryText(addDays(todayIso(),14))'),"14 天后到期");
  assert.equal(run('expiryText(todayIso())'),"今天到期");
  assert.equal(run('expiryText(addDays(todayIso(),-2))'),"已到期 2 天");
  console.log("PASS 节点卡片字段、网速、丢包、空探测和到期日");
}
function checkCardLatencyHistory() {
  const visible = (tasks, online=true) => run(`probeStrip(${JSON.stringify({online,latency:{tasks,count:tasks.length}})})`)
    .replace(/<[^>]*>/g,"").replace(/\s+/g,"");
  const stale = (name,last,last_loss,error=false) => ({
    name,last:null,last_loss:null,error:false,points:[],recent:{last,last_loss,error,age_min:7}
  });
  const a = stale("A",20,20), b = stale("B",null,100), c = stale("C",null,null,true);
  const history = visible([a,b,c]);
  assert.match(history,/上次20ms/);
  assert.match(history,/A.*20ms.*B.*超时.*C.*探测失败/);
  assert.equal((history.match(/7分钟前/g) || []).length,3);
  assert.doesNotMatch(history,/等待探测|NaN|undefined/);
  assert.match(visible([b]),/上次超时/);
  assert.match(visible([stale("D",0,0)]),/上次0ms/);
  assert.match(visible([{name:"E",has_history:true}]),/暂无新数据/);
  const mixed = visible([a,b,{name:"F",last:11,last_loss:0}]);
  assert.match(mixed,/延迟11ms丢包0%/);
  assert.match(mixed,/A20ms7分钟前/);
  const offline = visible([a,b,c],false);
  assert.match(offline,/离线/);
  assert.doesNotMatch(offline,/20ms|超时|探测失败|分钟前/);
  console.log("PASS 首页延迟显示上次探测和时间，历史值不混入实时汇总");
}
async function checkDashboard() {
  checkNodeCard();
  checkCardLatencyHistory();
  assert.equal(run("bandwidth(null)"), "—");
  assert.equal(run("bandwidth(0)"), "0 Mbps");
  assert.equal(run("bandwidth(12500000)"), "100 Mbps");
  assert.equal(run("bandwidth(125000000)"), "1 Gbps");
  assert.equal(run("bandwidth(12500)"), "100 Kbps");
  assert.equal(run("quotaText(1.5*GiB,2000)"), "1.50 / 2000 GB");
  const offline = run('card({id:4,name:"test",online:false,peak_rx:12500000,peak_tx:1250000,cycle:{used:0,rx:0,tx:0},quota_gb:100,billing:"sum"})');
  assert.match(offline, /usage-band.*周期流量.*最大带宽.*下行峰值 100 Mbps.*上行峰值 10 Mbps.*transfer/s);
  const speeds = html => html.split('<div class="transfer">')[1].split("</div>")[0];
  const online = run('card({id:5,name:"test",online:true,rate_rx:846.5*1024,rate_tx:345.8*1024,cycle:{used:30*GiB,rx:20*GiB,tx:10*GiB},total:{rx:605.4*GiB,tx:247.3*GiB},quota_gb:1000,billing:"sum"})');
  const visible = html => speeds(html).replace(/<[^>]*>/g,"").trim().replace(/\s+/g," ");
  assert.match(online,/周期流量.*30\.00 \/ 1000 GB/s);
  assert.equal(visible(online),"实时网速 846.5 KB/s 345.8 KB/s 总流量 605.4 GB 247.3 GB");
  assert.equal(visible(offline),"实时网速 — — 总流量 — —");
  assert.match(speeds(online),/实时网速下行 846\.5 KB\/s.*实时网速上行 345\.8 KB\/s.*总流量下行 605\.4 GB.*总流量上行 247\.3 GB/s);
  const single = 'rate_rx:0,rate_tx:null,cycle:{used:23,rx:100,tx:23},billing:"out"';
  assert.equal(visible(run('card({online:true,total:{rx:200,tx:45},'+single+'})')),"实时网速 0 B/s — 总流量 200 B 45 B");
  assert.equal(visible(run('card({online:false,total:{rx:200,tx:45},'+single+'})')),"实时网速 — — 总流量 200 B 45 B");
  assert.equal(visible(run('card({online:false,cycle:{used:0},total:{rx:0,tx:null}})')),"实时网速 — — 总流量 0 B —");
  assert.equal(run("usedOf(1.5*GiB,2*GiB)"), "1.5 / 2 GB");
  assert.equal(run("usedOf(GiB/2,2*GiB)"), "512MB / 2GB");
  checkResourceUsage();
  run(`GROUP=0; GROUPS=[]; SERVERS=[{id:3,name:"<Tokyo>",ip6:"2001:db8::7",online:true,rate_rx:1024,
    today:{rx:200,tx:100},cycle:{used:0,rx:0,tx:0},billing:"sum",quota_gb:0}]`);
  element("#search").value = "tokyo";
  run("renderCards();renderTiles()");
  assert.match(element("#list").innerHTML, /&lt;Tokyo&gt;/);
  assert.match(element("#speeds").innerHTML, /KB\/s/);
  // 模拟一张获得焦点的卡片，轮询更新后仍应保留原按钮和文字节点。
  const list = element("#list"), oldHTML = list.innerHTML;
  const textNode = data => ({nodeType:3,nodeName:"#text",data,isEqualNode:n=>n.data===data});
  const speed = textNode("1.00 KB/s");
  const button = {
    nodeName:"BUTTON",dataset:{id:"3"},childNodes:[speed],isEqualNode:()=>false,
    getAttributeNames:()=>[], getAttribute:()=>null, setAttribute(k,v){this[k]=v;},
    focus(){assert.fail("定时刷新不应主动聚焦")}
  };
  list.children = [button];
  ctx.document.activeElement = {closest:()=>button};
  ctx.document.createElement = tag => {
    assert.equal(tag,"template");
    return {set innerHTML(html) {
      assert.match(html,/2\.00 KB\/s/);
      this.content = {children:[{nodeName:"BUTTON",attributes:[{name:"title",value:"新速率"}],
        childNodes:[textNode("2.00 KB/s")]}]};
    }};
  };
  run("SERVERS[0].rate_rx=2048;renderCards()");
  assert.equal(list.innerHTML,oldHTML);
  assert.equal(button.title,"新速率");
  assert.equal(speed.data,"2.00 KB/s");
  delete list.children;
  delete ctx.document.createElement;
  delete ctx.document.activeElement;
  console.log("PASS 自动刷新保留列表、焦点和卡片节点，原位更新数据");
  element("#search").value = "db8";
  run("renderCards()");
  assert.match(element("#list").innerHTML, /data-id="3"/);
  element("#search").value = "Berlin";
  run("renderCards()");
  assert.match(element("#list").innerHTML, /没有匹配/);
  run("api=fakeApi;drawTrend=(box,data)=>box.textContent=data");
  const slow = run("loadTrend()");
  const recent = run('GROUPS=[{id:9,name:"日本",servers:[3]}];GROUP=9;trendHours=24;loadTrend()');
  const first = queue.shift();
  assert.equal(queue[0].path,"/api/trend?group=9&hours=24");
  queue.shift().resolve("new");
  await recent;
  first.resolve("old");
  await slow;
  assert.equal(element("#plot").textContent,"new");
  await run("loadTrend()");
  assert.equal(queue.length,0);
  console.log("PASS 卡片容量、搜索、趋势按分组切换及旧请求隔离");
  run(`GROUP=0; GROUPS=[{id:1,name:"日本",servers:[1]},{id:2,name:"空",servers:[]}];
    SERVERS=[
      {id:1,name:"<Tokyo>",country:"JP",online:true,rate_rx:1024,rate_tx:2048,
       info:{cores:4},sys:{cpu:20,mem_used:9,mem_total:10,disk_used:3,disk_total:10,procs:45,tcp:23,udp:4},
       today:{rx:100,tx:20},month:{rx:GiB,tx:GiB},cycle:{used:2*GiB},quota_gb:10},
      {id:2,name:"Seoul",country:"KR",online:false,rate_rx:90000,sys:{cpu:98},
       today:{rx:120,tx:10},month:{rx:GiB,tx:0},cycle:{used:3*GiB},quota_gb:0}];
    renderTiles()`);
  const content = sel => element("#"+sel).innerHTML.replace(/<[^>]*>/g, " ");
  assert.match(content("onlineTile"), /50\.0%.*1 离线.*2 地区/s);
  assert.match(content("nodeStats"), /地区\s+2.*在线率\s+50\.0%/s);
  assert.match(content("cpuTile"), /峰值 20%.*20\.0%.*&lt;Tokyo&gt;.*4 核 · 45 进程/s);
  assert.match(content("bandTile"), /1\.00 KB\/s.*2\.00 KB\/s.*TCP 23 · UDP 4/s);
  assert.match(content("monthTile"), /3\.00 GB.*今日 250 B/s);
  assert.match(content("highLoad"), /1 高载/);
  assert.match(content("cluster"), /40%.*90%.*内存.*30%.*硬盘.*20%.*流量/s);
  run("GROUP=1;renderTiles()");
  assert.match(content("onlineTile"), /100\.0%.*全在线/s);
  assert.match(content("monthTile"), /2\.00 GB.*今日 120 B/s);
  assert.equal(run("recentStatus.length"), 1);
  ctx.document.documentElement = {dataset:{skin:"classic"}};
  ctx.document.querySelectorAll = () => [];
  for (const skin of ["sky","night","sand"]) {
    ctx.document.documentElement.dataset.skin = skin;
    run("renderTiles(false)");
    assert.match(content("skinSummary"), /今日流量\s+120\s+B.*本月流量\s+2\.00\s+GB/s);
    if (skin === "sky") assert.match(content("skinSummary"), /100\.0%.*平均 CPU\s+20\.0%/s);
    if (skin === "sand") assert.match(content("skinSummary"), /100\.0% 在线.*内存\s+90%.*硬盘\s+30%/s);
    assert.equal(run("recentStatus.length"), 1);
  }
  run("GROUP=2;renderTiles()");
  assert.match(content("skinSummary"), /暂无节点/);
  assert.doesNotMatch(content("skinSummary"), /NaN|Infinity/);
  ctx.document.documentElement.dataset.skin = "classic";
  assert.match(content("onlineTile"), /暂无节点/);
  assert.match(content("cluster"), /未知/);
  assert.doesNotMatch(content("cluster")+content("nodeStats"), /NaN|Infinity/);
  console.log("PASS 总览分组、离线节点、月度流量、峰值名称转义、负载与空数据");
}
async function checkMobileScroll() {
  const list = element("#list"), sheet = element("#sheet"), calls = [];
  let y = 1600, start = 1500, time = 0, resume;
  ctx.window = {
    innerWidth:430, innerHeight:870, get scrollY(){return y;},
    scrollBy(x, dy){ assert.equal(x,0); calls.push(dy); y += dy; }
  };
  ctx.performance = {now:()=>time};
  ctx.setTimeout = (resolve, ms) => { resume = () => { time += ms; resolve(); }; };
  sheet.classList.contains = () => false;
  const row = (id, offset) => ({
    dataset:{id}, isConnected:true,
    getBoundingClientRect() {
      const top = start + offset - y;
      return {top, bottom:top+270};
    }
  });
  list.getBoundingClientRect = () => ({top:start-y-1200});
  list.children = [row("1",0),row("2",280),row("3",560)];
  const position = () => list.children[1].getBoundingClientRect().top;
  ctx.paint = () => { start -= 156; };
  run("keepVisibleServer(paint)");
  assert.equal(position(),180);
  assert.deepEqual(calls,[-156]);
  ctx.paint = () => { start += 156; y += 156; };
  run("keepVisibleServer(paint)");
  assert.deepEqual(calls,[-156], "浏览器已经校正时不能重复补偿");
  ctx.paint = () => {
    list.children[1].isConnected = false;
    list.children = [row("4",0),row("2",328),row("3",608)];
  };
  run("keepVisibleServer(paint)");
  assert.equal(position(),180);
  assert.deepEqual(calls,[-156,48]);
  ctx.paint = () => { start += 32; };
  const pending = run("noteListScroll(); waitForListIdle().then(() => keepVisibleServer(paint))");
  time += 90; y += 70;
  run("noteListScroll()");
  resume();
  await Promise.resolve();
  assert.deepEqual(calls,[-156,48], "惯性滚动期间不能干预位置");
  resume();
  await pending;
  assert.equal(position(),110, "按停止滚动后的位置校正");
  assert.deepEqual(calls,[-156,48,32]);
  sheet.classList.contains = () => true;
  run("keepVisibleServer(paint)");
  sheet.classList.contains = () => false;
  ctx.window.innerWidth = 1200;
  run("keepVisibleServer(paint)");
  ctx.window.innerWidth = 430; y = 0;
  run("keepVisibleServer(paint)");
  assert.deepEqual(calls,[-156,48,32], "弹窗、桌面、页首不主动滚动");
  console.log("PASS 手机列表保持可见服务器位置，兼容惯性滚动、列表重建与浏览器自动补偿");
}
check().then(checkOrder).then(checkMounts).then(checkDashboard).then(checkMobileScroll).catch(e=>{ console.error(e); process.exitCode=2; });

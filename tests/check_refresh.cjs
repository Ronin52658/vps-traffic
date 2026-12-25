// 在仓库根目录运行 node tests/check_refresh.cjs。模拟时间、网络延迟和 DOM。
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const {test} = require("node:test");
const html = fs.readFileSync("index.html","utf8");
const main = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)]
  .map(m=>m[1]).find(s=>s.includes("async function renderDetail()"));
const nextTurn = () => new Promise(resolve=>setImmediate(resolve));
function setup() {
  const nodes = new Map(), queue = [];
  const get = id => {
    if (!nodes.has(id)) nodes.set(id, {
      value:"", style:{}, classList:{add(){},remove(){},contains(){return false;}},
      querySelectorAll(){return [];}, querySelector(){return null;}, focus(){}
    });
    return nodes.get(id);
  };
  const ctx = vm.createContext({
    URLSearchParams,
    document:{querySelector:get,querySelectorAll:()=>[],body:get("body")},
    fakeApi:(path,options)=>new Promise((resolve,reject)=>queue.push({path,options,resolve,reject})),
    setTimeout(){},clearTimeout(){},clearInterval(){},
    setInterval(fn,delay){return delay;}
  });
  const run = src=>vm.runInContext(src,ctx);
  run(main.slice(0,main.indexOf('fetch("/api/site")')));
  run('const realApi=api, realFillAltInstall=fillAltInstall; api=fakeApi; META.tz="Asia/Shanghai"; Date.now=()=>Date.parse("2026-12-15T12:00:00+08:00");');
  const query = day => {
    get("#rStart").value = get("#rEnd").value = day;
    get("#rGo").onclick();
  };
  return {ctx,run,queue,get,query};
}

test("刷新中关闭详情，新列表不能被迟到的旧列表覆盖",async()=>{
  const {run,queue,get} = setup();
  run('renderList=()=>{}; renderOrder=()=>{}; CUR=1;');
  const old = run("refresh(true)");
  run("closeSheet()");
  assert.equal(queue[0].path,"/api/servers");
  assert.equal(queue[1].path,"/api/servers");
  queue[1].resolve([{id:1,name:"after"}]);
  await nextTurn();
  assert.equal(run("SERVERS[0].name"),"after");
  queue[0].resolve([{id:1,name:"before"}]);
  await old;
  assert.equal(run("SERVERS[0].name"),"after");
});

function groupedDashboard() {
  const dashboard = setup();
  const {run,get} = dashboard;
  get("#groupBar").dataset = {};
  run(`updateAtlas = renderGroupMgr = renderOrder = () => {};
    SERVERS = [1,2].map(id=>({id,name:"node"+id,online:true,cycle:{used:0,rx:0,tx:0},
      billing:"sum",today:{rx:0,tx:0},rate_rx:id*1024,rate_tx:0}));
    GROUP=7; metricSort="bandwidth";`);
  return dashboard;
}

test("启动时迟到的公开配置不会覆盖登录后修改的标题和主题",async()=>{
  const {ctx,run} = setup();
  const site = main.slice(main.indexOf('fetch("/api/site")'),main.indexOf("function showLogin()"));
  let resolve, theme = "light";
  ctx.fetch = () => new Promise(done=>{resolve=done;});
  ctx.window = {__theme:{get:()=>theme,set:v=>{theme=v;}}};
  const request = run(site);
  run('META={site_name:"新标题",theme:"light"}; applySiteName(META.site_name)');
  resolve({json:async()=>({name:"旧标题",theme:"dark"})});
  await request;
  assert.equal(ctx.document.title,"新标题");
  assert.equal(theme,"light");
});

test("趋势返回和列表重排不重复采样，失败后下一轮重试，跨日只记录新数据",async()=>{
  const {run,queue,get} = groupedDashboard();
  run('META.tz="Etc/GMT-8"; Date.now=()=>Date.parse("2026-12-31T15:59:59Z"); renderList(true)');
  assert.equal(run("recentStatus[0].day"),"2026-12-31");
  run('Date.now=()=>Date.parse("2026-12-31T16:00:01Z")');
  queue.shift().resolve({points:[]});
  await nextTurn();
  run("renderList()");
  assert.equal(run("recentStatus.length"),1);
  assert.equal(run("recentStatus[0].day"),"2026-12-31");
  const change = run("trendHours=6; loadTrend()");
  queue.shift().reject(new Error("offline"));
  await change;
  assert.match(get("#plot").textContent,/不可用/);
  assert.equal(run("recentStatus[0].day"),"2026-12-31");
  const poll = run("refresh(true)");
  queue.shift().resolve(run("SERVERS"));
  await poll;
  assert.equal(queue[0].path,"/api/trend?group=0&hours=6");
  assert.equal(run("recentStatus.length"),1);
  assert.equal(run("recentStatus[0].day"),"2027-01-01");
  queue.shift().resolve({points:[]});
  await nextTurn();
  assert.match(get("#plot").textContent,/暂无速率记录/);
});

test("首次读取分组失败时列表和趋势都显示全部，恢复后重用已选分组",async()=>{
  const {run,queue,get} = groupedDashboard();
  const pending = run("loadGroups()");
  queue.shift().reject(new Error("offline"));
  await pending;
  run("renderList()");
  assert.match(get("#list").innerHTML,/data-id="2".*data-id="1"/s);
  assert.equal(get("#scope").textContent,"全部服务器");
  const all = queue.shift();
  assert.equal(all.path,"/api/trend?group=0&hours=1");
  const retry = run("loadGroups()");
  queue.shift().resolve([{id:7,name:"亚洲",servers:[1]}]);
  await retry;
  assert.equal(get("#scope").textContent,"亚洲");
  assert.doesNotMatch(get("#list").innerHTML,/data-id="2"/);
  assert.equal(queue[0].path,"/api/trend?group=7&hours=1");
  all.resolve({points:[]});
  await nextTurn();
  assert.equal(run("trendData"),null);
});

test("同步分组后即使服务器轮询失败，排名和汇总也只显示新成员",async()=>{
  const {run,queue,get} = groupedDashboard();
  run('GROUPS=[{id:7,name:"原组",servers:[1]}]; renderList()');
  queue.shift().resolve({points:[]});
  await nextTurn();
  const update = run("loadGroups()");
  queue.shift().resolve([{id:7,name:"新组",servers:[2]}]);
  await update;
  const poll = run("refresh(true)");
  queue.find(q=>q.path==="/api/servers").reject(new Error("offline"));
  await poll;
  assert.match(get("#groupBar").innerHTML,/新组/);
  assert.match(get("#list").innerHTML,/data-id="2"/);
  assert.doesNotMatch(get("#list").innerHTML,/data-id="1"/);
  assert.equal(get("#scope").textContent,"新组");
  assert.match(get("#bandTile").innerHTML,/2\.00 KB\/s/);
  assert.equal(queue[0].path,"/api/trend?group=7&hours=1");
});

for(const type of ["汇总","单台"]) {
  test(type+"区间查询应保留最后选择的日期",async()=>{
    const {run,queue,get,query} = setup();
    const single = type==="单台";
    if(single) {
      const pending = run('CUR=1; tabRange({billing:"sum"})');
      queue.shift().resolve([{start:Date.parse("2026-12-01T00:00:00+08:00")/1000,closed:false}]);
      await pending;
    } else run("openRange()");
    const payload = date=>single?[{date,rx:100,tx:20}]:{servers:[],rx:0,tx:0};
    queue.shift().resolve(payload("2026-12-01"));
    await nextTurn();
    query("2026-12-08");
    query("2026-12-09");
    assert.match(queue[1].path,/start=2026-12-09/);
    const result = get(single?"#rangeResult":"#gResult");
    queue[1].resolve(payload("2026-12-09"));
    await nextTurn();
    assert.match(result.innerHTML,/2026-12-09/);
    queue[0].resolve(payload("2026-12-08"));
    await nextTurn();
    assert.equal(get("#rStart").value,"2026-12-09");
    assert.equal(result.innerHTML.match(/\d{4}-\d\d-\d\d/)[0],"2026-12-09");
  });
}

test("手动换期的两份账单各用实际周期读数和原计费规则，整天查询独立统计",async()=>{
  const {run,ctx,queue,get,query} = setup();
  const chips = [0,1].map(i=>({dataset:{i:String(i)}}));
  ctx.document.querySelectorAll = sel => sel===".chips .chip" ? chips : [];
  const day = "2026-12-15", boundary = Date.parse(day+"T01:00:00+08:00")/1000;
  const current = {id:2,start:boundary,end:null,closed:false,billing:"sum",rx:40,tx:10,used:50};
  const previous = {id:1,start:boundary-90000,end:boundary,closed:true,billing:"out",rx:100,tx:20,used:20};
  const daily = [{date:day,rx:140,tx:30}];
  const cycles = rows => {
    const req = queue.shift();
    assert.equal(req.path,"/api/servers/1/cycles");
    req.resolve(rows);
  };
  const result = async rows => {
    const req = queue.shift();
    assert.match(req.path,/^\/api\/servers\/1\/daily\?/);
    req.resolve(rows);
    await nextTurn();
    return get("#rangeResult").innerHTML.replace(/<[^>]+>/g," ").replace(/\s+/g," ");
  };
  const opening = run('CUR=1; tabRange({billing:"sum"})');
  cycles([current,previous]);
  await opening;
  const first = await result(daily);
  assert.match(first,/40 B.*10 B/);
  assert.match(first,/双向相加.*50 B/);
  assert.match(first,/整天|自然日/);
  // 补报使已结周期上行增加 2 B，切换快捷项时必须重新获取账单。
  chips[1].onclick();
  cycles([current,{...previous,tx:22,used:22}]);
  await nextTurn();
  const updated = [{date:day,rx:140,tx:32}];
  const prior = await result(updated);
  assert.match(prior,/100 B.*22 B/);
  assert.match(prior,/仅上行.*22 B/);
  query(day);
  const custom = await result(updated);
  assert.match(custom,/双向相加.*172 B/);
  assert.doesNotMatch(custom,/仅上行/);
  // 周期查询慢于后发的日期查询时，旧账单不得覆盖新结果或篡改选择的日期。
  chips[0].onclick();
  const pending = queue.shift();
  assert.equal(pending.path,"/api/servers/1/cycles");
  query("2026-12-10");
  const newest = await result([{date:"2026-12-10",rx:11,tx:32}]);
  assert.match(newest,/43 B/);
  pending.resolve([current,previous]);
  await nextTurn();
  assert.equal(queue.length,0);
  assert.equal(get("#rStart").value,"2026-12-10");
  assert.equal(run("DRANGE.start"),"2026-12-10");
});

test("零流量日和小时的峰值是零，绘图分母不会生成无效坐标",()=>{
  const {run} = setup();
  for (const bytes of [0,1,90]) {
    const chart = run('barChart([{rx:0,tx:0},{rx:0,tx:'+bytes+'}],()=>"x",()=>{})');
    assert.ok(chart.includes("峰值 "+bytes+" B"));
    assert.doesNotMatch(chart,/NaN|Infinity/);
  }
});

test("长区间首个日期靠左对齐，避免首位月份被裁掉",()=>{
  const {run} = setup();
  for (const n of [30,90,400]) {
    const chart = run(`barChart(Array(${n}).fill({rx:1,tx:0}),()=>"11-26",()=>{})`);
    assert.match(chart,/<text x="4" [^>]*text-anchor="start"[^>]*>11-26</);
  }
});

test("每日和每小时接口拒绝空图或异常样本，接受零流量和大整数",async()=>{
  const {run,ctx} = setup();
  const daily = Array.from({length:7},(_,i)=>({date:"2026-12-0"+(i+1),rx:0,tx:2**63}));
  const hourly = Array.from({length:24},(_,hour)=>({hour,rx:0,tx:2**63}));
  for (const [path,rows,bad] of [
    ["/api/servers/1/daily?days=7",daily,{date:"bad"}],
    ["/api/servers/1/daily?start=2026-12-01&end=2026-12-07",daily,{date:null}],
    ["/api/servers/1/hourly?date=2026-12-01",hourly,{hour:24}]
  ]) {
    ctx.path=path;
    const reply = data=>{
      ctx.response={ok:true,status:200,json:async()=>data};
      return run("readReply(response,path,false)");
    };
    assert.equal(await reply(rows),rows);
    const duplicate = [rows[0],...rows.slice(0,-1)];
    for (const invalid of [{},[],[null],duplicate]) {
      await assert.rejects(reply(invalid),/数据格式异常/,path);
    }
    await assert.rejects(reply(rows.slice(0,-1)),/数据格式异常/);
    if (path.includes("start=")) {
      const shifted=rows.map(r=>({...r,date:r.date.replace("12-","11-")}));
      await assert.rejects(reply(shifted),/数据格式异常/);
    }
    for (const patch of [bad,{tx:-1},{rx:"1"},{rx:undefined}]) {
      const invalid=rows.map((row,i)=>i===1?{...row,...patch}:row);
      await assert.rejects(reply(invalid),/数据格式异常/,path);
    }
  }
});

test("区间和周期拒绝异常账单，保留手动周期和同秒重置的合法读数",async()=>{
  const {run,ctx} = setup();
  const reply = rows=>{
    ctx.response={ok:true,status:200,json:async()=>rows};
    return run('readReply(response,"/api/servers/1/cycles",false)');
  };
  const t=Date.parse("2026-12-15T01:00:00+08:00")/1000;
  const current={id:2,start:t,end:null,closed:false,billing:"sum",rx:0,tx:0,used:0,quota_gb:0,reason:null,closed_at:null};
  const closed={...current,id:1,end:t,closed:true,billing:"out",rx:31,tx:2,used:2,reason:"manual",closed_at:t};
  const rows=[current,closed];
  assert.equal(await reply(rows),rows);
  for (const invalid of [{},[],[null],[closed],[current,current],[current,{...closed,end:t-1}],[current,{...closed,end:null}]]) {
    await assert.rejects(reply(invalid),/数据格式异常/);
  }
  for (const patch of [{rx:-1},{tx:null},{used:"0"},{billing:"other"},{start:"bad"},{end:t},{start:Number.MAX_SAFE_INTEGER}]) {
    await assert.rejects(reply([{...current,...patch}]),/数据格式异常/);
  }
});

test("浏览器时钟偏快时区间、重置和到期日都以面板为准，跨月后保留手工输入",async()=>{
  const {run,ctx,get} = setup();
  let elapsed=0;
  ctx.performance={now:()=>elapsed};
  const stamp=Date.parse("2026-12-31T23:59:58+08:00")/1000;
  ctx.fetch=async()=>({ok:true,status:200,json:async()=>({interval:3,idle_interval:3,tz:"Asia/Shanghai",now:stamp})});
  run('Date.now=()=>Date.parse("2027-01-01T00:02:00+08:00")');
  await run('realApi("/api/meta").then(meta=>{ META=meta; })');
  assert.equal(run("todayIso()"),"2026-12-31");
  assert.equal(run("lastDays(7).start"),"2026-12-25");
  assert.equal(run('expiryText("2027-01-01")'),"1 天后到期");
  ctx.end=stamp+2;
  assert.equal(run("cycleInfo({cycle:{end,start:end-86400,used:0}}).daysLeft"),1);
  elapsed=3000;
  run("Date.now=()=>0");
  assert.equal(run("monthRange(0).start"),"2027-01-01");
  assert.equal(run("monthRange(-1).end"),"2026-12-31");
  get("#rEnd").value="2026-12-21";
  const list = t=>({ok:true,status:200,json:async()=>[],headers:{get:k=>k==="X-VT-Now"?String(t):null}});
  const pending=[];
  ctx.fetch=()=>new Promise(done=>pending.push(done));
  const old=run('realApi("/api/servers")'), fresh=run('realApi("/api/servers")');
  pending[1](list(stamp+86404)); await fresh;
  pending[0](list(stamp)); await old;
  assert.equal(run("todayIso()"),"2027-01-02");
  assert.equal(get("#rStart").max,"2027-01-02");
  assert.equal(get("#rEnd").max,"2027-01-02");
  assert.equal(get("#rEnd").value,"2026-12-21");
  ctx.fetch=async()=>list(null);
  await run('realApi("/api/servers")');
  assert.equal(run("todayIso()"),"2027-01-02");
});

test("面板时区的夏令时回拨日有 25 小时，卡片与详情仍显示次日重置",()=>{
  const {run} = setup();
  run('META.tz="America/New_York"; Date.now=()=>Date.parse("2026-11-01T00:00:00-04:00");'+
    'const dstNode={billing:"sum",quota_gb:1,cycle:{start:Date.now()/1000,end:Date.parse("2026-11-02T00:00:00-05:00")/1000,used:0,rx:0,tx:0}}');
  assert.equal(run("cycleInfo(dstNode).daysLeft"),1);
  assert.match(run("meter(dstNode)"),/1 天后重置/);
  run('Date.now=()=>Date.parse("2026-11-02T00:00:00-05:00")');
  assert.equal(run("cycleInfo(dstNode).daysLeft"),0);
});

test("每日首次失败仍有日期按钮和原地重试，切换天数失败后只记住上次成功的天数",async()=>{
  const {run,queue,get}=setup();
  const body=get("#tabBody"), button={dataset:{n:"7"}};
  body.querySelectorAll=()=>[button];
  const first=run('CUR=1; TAB="daily"; tabDaily()');
  queue.shift().reject(new Error("<offline>"));
  await first;
  assert.match(body.innerHTML,/&lt;offline&gt;/);
  assert.match(body.innerHTML,/重试/);
  for (const days of [7,30,90]) assert.ok(body.innerHTML.includes('data-n="'+days+'"'));
  const retry=get("#retryDaily").onclick;
  retry();
  assert.match(body.innerHTML,/加载中/);
  const req=queue.shift();
  assert.equal(req.path,"/api/servers/1/daily?days=30");
  req.resolve([{date:"2026-12-08",rx:10,tx:20}]);
  await nextTurn();
  assert.match(body.innerHTML,/近 30 天/);
  button.onclick();
  queue.shift().reject(new Error("failed7"));
  await nextTurn();
  assert.equal(run("RANGE"),30);
  assert.match(body.innerHTML,/failed7/);
  assert.doesNotMatch(body.innerHTML,/<svg/);
  retry();
  assert.equal(queue.length,0);
  get("#retryDaily").onclick();
  const again=queue.shift();
  assert.equal(again.path,"/api/servers/1/daily?days=7");
  again.resolve([{date:"2026-12-08",rx:1,tx:2}]);
  await nextTurn();
  assert.equal(run("RANGE"),7);
  assert.match(body.innerHTML,/近 7 天/);
});

test("每日切换天数立即作废旧小时请求，快速切换后只保留最后一次结果",async()=>{
  const {run,queue,get}=setup();
  const body=get("#tabBody"), buttons=[7,90].map(n=>({dataset:{n:String(n)}}));
  body.querySelectorAll=()=>buttons;
  const opening=run('CUR=1; TAB="daily"; tabDaily()');
  queue.shift().resolve([{date:"2026-12-08",rx:10,tx:20}]);
  await opening;
  const hourly=run('loadHourly("2026-12-08")');
  const oldHour=queue.shift();
  buttons[0].onclick();
  oldHour.resolve([{hour:0,rx:1,tx:0}]);
  await hourly;
  assert.doesNotMatch(get("#hourlyCard").innerHTML,/<svg/);
  buttons[1].onclick();
  assert.deepEqual(queue.map(r=>r.path),["/api/servers/1/daily?days=7","/api/servers/1/daily?days=90"]);
  queue[1].resolve([{date:"2026-12-15",rx:1,tx:2}]);
  await nextTurn();
  queue[0].reject(new Error("迟到的旧错误"));
  await nextTurn();
  assert.equal(run("RANGE"),90);
  assert.match(body.innerHTML,/近 90 天/);
  assert.doesNotMatch(body.innerHTML,/迟到的旧错误/);
});

for (const daily of [true,false]) test((daily?"每日":"区间")+"悬停预览当天流量，移开恢复读数，只在点击时加载小时图",async()=>{
  const {run,ctx,queue,get} = setup();
  const bars = [0,1].map(i=>({dataset:{i:String(i)}}));
  ctx.document.querySelectorAll = sel=>sel.endsWith(" rect.hit") ? bars : [];
  ctx.setTimeout = fn=>fn();
  run('CUR=1');
  const pending = run(daily?'tabDaily()':'tabRange({billing:"sum"})');
  if (!daily) {
    queue.shift().resolve([]);
    await nextTurn();
  }
  queue.shift().resolve([{date:"2026-12-08",rx:4,tx:5},{date:"2026-12-09",rx:0,tx:0}]);
  await pending;
  await nextTurn();
  const readout = get(daily?"#readout":"#rReadout");
  bars[0].onmouseenter();
  assert.equal(queue.length,0);
  assert.equal(bars[0].dataset.selected,undefined);
  assert.match(readout.textContent,/2026-12-08.*↓ 4 B.*↑ 5 B.*合计 9 B/);
  bars[0].onmouseleave();
  assert.match(readout.textContent,/悬停.*点击/);
  bars[0].onclick();
  assert.match(readout.textContent,/2026-12-08.*合计 9 B/);
  assert.equal(queue.length,1);
  assert.equal(queue[0].path,"/api/servers/1/hourly?date=2026-12-08");
  bars[1].onmouseenter();
  assert.equal(queue.length,1);
  assert.match(readout.textContent,/2026-12-09.*↓ 0 B.*↑ 0 B.*合计 0 B/);
  assert.equal(bars[1].dataset.selected,undefined);
  assert.equal(bars[0].dataset.selected,"true");
  bars[1].onmouseleave();
  assert.match(readout.textContent,/2026-12-08.*合计 9 B/);
  assert.equal(bars[0].dataset.selected,"true");
  bars[1].onclick();
  assert.match(readout.textContent,/2026-12-09.*合计 0 B/);
  assert.equal(bars[0].dataset.selected,undefined);
  assert.equal(bars[1].dataset.selected,"true");
  assert.equal(queue[1].path,"/api/servers/1/hourly?date=2026-12-09");
});

for (const daily of [true,false]) test((daily?"每日":"区间")+"切页等待详情时，旧筛选和旧日期柱不能发起新请求",async()=>{
  const {run,ctx,queue,get,query} = setup();
  const bar = {dataset:{i:"0"}}, button = {dataset:{n:"7"}};
  get("#tabBody").querySelectorAll=()=>[button];
  ctx.document.querySelectorAll=sel=>sel.endsWith(" rect.hit")?[bar]:[];
  ctx.setTimeout=fn=>fn();
  run(daily?'CUR=1; TAB="daily"':'CUR=1; TAB="range"');
  const pending=run(daily?'tabDaily()':'tabRange({billing:"sum"})');
  if (!daily) { queue.shift().resolve([]); await nextTurn(); }
  queue.shift().resolve([{date:"2026-12-09",rx:1,tx:2}]);
  await pending;
  await nextTurn();
  // renderDetail 已切换页面序号，新节点详情还没返回，旧 DOM 仍可点击。
  run('TAB="cycles"; renderDetail()');
  assert.equal(queue.shift().path,"/api/servers/1");
  if (daily) button.onclick();
  else query("2026-12-01");
  const readout=get(daily?"#readout":"#rReadout");
  readout.textContent="new";
  bar.onmouseenter();
  assert.equal(readout.textContent,"new");
  bar.onmouseleave();
  assert.equal(readout.textContent,"new");
  bar.onclick();
  assert.equal(bar.dataset.selected,undefined);
  assert.deepEqual(queue.map(q=>q.path),[]);
  assert.equal(run("RANGE"),30);
});

for (const id of ["hourlyCard","rHourly"]) test(id+" 切换日期即显示新加载状态，失败能重试，旧重试不会覆盖新选择",async()=>{
  const {run,queue,get} = setup();
  const card = get("#"+id);
  run("CUR=1");
  const select = day=>run(`loadHourly("2026-12-${day}","${id}")`);
  const first = select("08");
  queue.shift().resolve([{hour:0,rx:1,tx:2}]);
  await first;
  const next = select("09");
  assert.equal(card.style.display,"block");
  assert.match(card.innerHTML,/2026-12-09/);
  assert.match(card.innerHTML,/加载中/);
  assert.doesNotMatch(card.innerHTML,/2026-12-08/);
  queue.shift().reject(new Error("<offline>"));
  await next;
  assert.match(card.innerHTML,/&lt;offline&gt;/);
  const retry = get("#"+id+"Retry").onclick;
  retry();
  const request = queue.shift();
  assert.equal(request.path,"/api/servers/1/hourly?date=2026-12-09");
  request.resolve([{hour:0,rx:2,tx:0}]);
  await nextTurn();
  assert.match(card.innerHTML,/2026-12-09/);
  assert.match(card.innerHTML,/<svg/);
  assert.doesNotMatch(card.innerHTML,/offline/);
  const latest = select("10");
  retry();
  assert.equal(queue.length,1);
  queue.shift().resolve([{hour:0,rx:0,tx:0}]);
  await latest;
  assert.match(card.innerHTML,/2026-12-10/);
});

test("每日明细应保留最后选中的小时图日期",async()=>{
  const {run,queue,get} = setup();
  run('CUR=1;loadHourly("2026-12-08");loadHourly("2026-12-09")');
  const data = [{hour:0,rx:5,tx:3}];
  queue[1].resolve(data);
  await nextTurn();
  assert.match(get("#hourlyCard").innerHTML,/2026-12-09/);
  queue[0].resolve(data);
  await nextTurn();
  assert.equal(get("#hourlyCard").innerHTML.match(/\d{4}-\d\d-\d\d/)[0],"2026-12-09");
});

test("快速切换区间后忽略旧错误，关闭页面后不写回",async()=>{
  const {run,queue,get,query} = setup();
  run("openRange()");
  query("2026-12-09");
  queue[1].resolve({servers:[],rx:100,tx:20});
  await nextTurn();
  queue[0].reject(new Error("old"));
  await nextTurn();
  assert.equal(get("#rErr").textContent,"");
  assert.equal(run("GRANGE.start"),"2026-12-09");
  query("2026-12-10");
  run('openSheet("settings")');
  queue[2].resolve({servers:[],rx:200,tx:30});
  await nextTurn();
  assert.equal(run("GRANGE.start"),"2026-12-09");
});

test("新查询会清空之前的小时图，迟到的小时请求不能重新打开它",async()=>{
  const {run,queue,get,query} = setup();
  const pending = run('CUR=1; tabRange({billing:"sum"})');
  queue.shift().resolve([{start:Date.parse("2026-12-01T00:00:00+08:00")/1000,closed:false}]);
  await pending;
  queue.shift().resolve([{date:"2026-12-08",rx:100,tx:20}]);
  await nextTurn();
  run('loadHourly("2026-12-08","rHourly")');
  query("2026-12-09");
  queue[0].resolve([{hour:0,rx:1,tx:0}]);
  queue[1].resolve([{date:"2026-12-09",rx:10,tx:30}]);
  await nextTurn();
  assert.equal(get("#rHourly").style.display,"none");
  assert.equal(run("DRANGE.start"),"2026-12-09");
});

test("等待手机停止滚动后再次检查请求顺序，忽略过期刷新错误",async()=>{
  const {run,queue,get,ctx} = setup();
  let resume;
  ctx.pause = () => new Promise(resolve=>{resume=resolve;});
  run("renderList=()=>{};renderOrder=()=>{};waitForListIdle=pause");
  const slow = run("refresh(true)");
  queue.shift().resolve([{id:1,name:"old"}]);
  await nextTurn();
  const failed = run("refresh()");
  const latest = run("refresh()");
  queue[1].resolve([{id:1,name:"latest"}]);
  await latest;
  queue[0].reject(new Error("offline"));
  resume();
  await Promise.all([slow,failed]);
  assert.equal(run("SERVERS[0].name"),"latest");
  assert.notEqual(get("#sync").textContent,"更新失败");
});

test("CPU 缺测显示未知，实测零值显示 0.0%",async()=>{
  const {run,queue,get} = setup();
  for (const [cpu,label] of [[null,"—"],[0,"0.0%"]]) {
    const charts = run("CUR=1; loadCharts()");
    queue.shift().resolve([{ts:10,cpu:20},{ts:20,cpu}]);
    await charts;
    const markup = get("#charts").innerHTML.split("</svg>")[0];
    assert.ok(markup.includes(">"+label+"</span>"));
    assert.equal(markup.includes('opacity=".12"'),cpu!==null);
  }
});

test("缺测的负载、容量、连接和进程不伪造为零，真实零值仍可见",async()=>{
  const {run,get,queue}=setup();
  const blank={mem_total:1024,mem_used:null,disk_total:2048,disk_used:null,swap_total:null,load:[null,null,null],tcp:null,udp:null,procs:null};
  for(const valid of [false,true]) {
    const sys=valid?{...blank,load:[0,0,0],mem_used:0,disk_used:0,swap_total:0,tcp:0,udp:0,procs:0}:blank;
    const node={online:true,sys,info:{cpu_model:"model"},cycle:{used:0}};
    const markup=run("monitorInfo("+JSON.stringify(node)+")");
    assert.doesNotMatch(markup,/null|undefined|NaN/);
    assert.ok(markup.includes(valid?"TCP 0，UDP 0":"TCP —，UDP —"));
    assert.equal(markup.includes("未启用"),valid);
    assert.equal(markup.includes("0.0%"),valid);
    const pending=run("CUR=1;loadCharts()");
    queue.shift().resolve([{ts:10},{...sys,ts:20,load1:sys.load[0]}]);
    await pending;
    const labels=[...get("#charts").innerHTML.matchAll(/<b>([^<]+)<\/b><span class="num"[^>]*>([^<]+)<\/span>/g)];
    const heads=Object.fromEntries(labels.map(m=>[m[1],m[2]]));
    assert.equal(heads["负载"],valid?"0.00":"—");
    assert.equal(heads["内存与 Swap"],valid?"0 B / 1.00 KB":"—");
    assert.equal(heads["进程"],valid?"0":"—");
    assert.equal(heads["网络连接"],valid?"TCP 0，UDP 0":"TCP —，UDP —");
  }
});

test("不完整的内存与磁盘采样不会拉低集群使用率",()=>{
  const {run,get}=setup();
  run('const sample=[{sys:{mem_total:1000,disk_total:1000},cycle:{used:0}},{sys:{mem_used:100,mem_total:100,disk_used:90,disk_total:100},cycle:{used:0}}];renderCluster(sample,sample,null)');
  assert.match(get("#cluster").innerHTML,/>95%<\/b>/);
  assert.match(get("#highLoad").innerHTML,/1 高载/);
});

test("网页刷新按设置计时，最快 1 秒，后台暂停",async()=>{
  const {run} = setup();
  run(main.slice(main.indexOf("function startLive()"),main.indexOf('document.addEventListener("visibilitychange"')));
  assert.equal(run("delete META.interval;startLive();timer"),3000);
  for (const n of [1,3,120,300]) assert.equal(run("META.interval="+n+";startLive();timer"),n*1000);
  run("let ticking=false, calls=0; refresh=async()=>{calls++}; loadGroups=async()=>{}");
  await run("document.hidden=true; liveTick()");
  assert.equal(run("calls"),0);
  await run("document.hidden=false; liveTick()");
  assert.equal(run("calls"),1);
  const slow = run("let finish; refresh=()=>new Promise(resolve=>{calls++;finish=resolve});liveTick()");
  await run("liveTick()");
  assert.equal(run("calls"),2);
  run("finish()");
  await slow;
  assert.equal(run("ticking"),false);
});

const latency = (seconds,ms) => ({
  start:1796054400-seconds,end:1796054400,bucket:60,
  tasks:[{id:1,name:"test",kind:"icmp",host:"sample.invalid",interval:60,
    stats:{last:ms,last_loss:0,loss:0,jitter:0,error:false},points:[]}]
});

test("延迟平滑按各目标自己的样本计算，隐藏高频目标不能改变低频目标的曲线",()=>{
  const {run,ctx} = setup();
  const low = [10,10,100,10,10].map((ms,i)=>[i*300,ms,0]);
  const high = Array.from({length:21},(_,i)=>[i*60,30,0]);
  ctx.input = {start:0,end:1200,bucket:60,tasks:[
    {id:1,name:"low",interval:300,points:low},{id:2,name:"high",interval:60,points:high}
  ]};
  run('LAT.data=input; LAT.smooth=true; lineChart=rows=>{if ("l1" in rows[0]) globalThis.mid=rows.find(r=>r.ts===600).l1; return ""}; drawLatency()');
  assert.equal(ctx.mid,10);
  run("LAT.hidden.add(2); drawLatency()");
  assert.equal(ctx.mid,10);
  run("LAT.smooth=false; drawLatency()");
  assert.equal(ctx.mid,100);
});

test("延迟查询切换时段、节点后，旧数据与旧错误均不写回",async()=>{
  const {run,queue,get} = setup();
  const first = run('CUR=1;TAB="latency";loadLatency()');
  const second = run('LAT.range="24h";loadLatency(true)');
  queue[1].resolve(latency(86400,20));
  await second;
  queue[0].resolve(latency(3600,80));
  await first;
  assert.equal(run("LAT.data.end-LAT.data.start"),86400);
  const stale = run("loadLatency()");
  const next = run("++detailSeq;CUR=2;loadLatency()");
  queue[3].resolve(latency(86400,35));
  await next;
  queue[2].reject(new Error("old"));
  await stale;
  assert.match(get("#latBody").innerHTML,/35\.0ms/);
  const latest = run("loadLatency()");
  queue[4].reject(new Error("current"));
  await latest;
  assert.match(get("#latBody").innerHTML,/current/);
});

test("监控图回到同一时段后忽略先前的响应和错误",async()=>{
  const {run,queue,get} = setup();
  const first = run('CUR=1;MRANGE="1h";loadCharts()');
  const middle = run('MRANGE="6h";loadCharts()');
  const last = run('MRANGE="1h";loadCharts()');
  queue[2].resolve([{ts:10,cpu:10},{ts:20,cpu:80}]);
  await last;
  queue[0].resolve([{ts:10,cpu:10},{ts:20,cpu:25}]);
  queue[1].reject(new Error("old"));
  await Promise.all([first,middle]);
  assert.match(get("#charts").innerHTML,/>80\.0%<\/span>/);
  const error = run("loadCharts()");
  queue[3].reject(new Error("current"));
  await error;
  assert.match(get("#charts").innerHTML,/current/);
});

test("速率和丢包率区分缺测与零值",()=>{
  const {run,get} = setup();
  assert.equal(run("splitUnit(fr(null))"),"—");
  assert.equal(run("fr(0)"),"0 B/s");
  for (const loss of [null,0]) {
    const d = latency(3600,20);
    if (loss == null) d.tasks[0].stats = {error:true,loss:null,last:null,last_loss:null,jitter:null};
    d.tasks[0].points = [d.start,d.start+60].map(ts=>[ts,loss,loss,loss,loss,Number(loss==null)]);
    run("LAT.data="+JSON.stringify(d)+";renderLatency()");
    assert.match(get("#lossChart").innerHTML,loss == null ? /无法统计丢包率/ : /没有丢包/);
  }
});

test("夏令时跳过的时间无效，时间重复时取第一次",()=>{
  const {run} = setup();
  const parse = v=>run("fromLocalInput("+JSON.stringify(v)+")");
  assert.equal(parse("2026-03-08T03:30"),Date.parse("2026-03-08T03:30+08:00")/1000);
  run('META.tz="America/New_York"');
  assert.equal(parse("2026-03-08T03:30"),Date.parse("2026-03-08T03:30-04:00")/1000);
  assert.equal(parse("2026-11-01T01:30"),Date.parse("2026-11-01T01:30-04:00")/1000);
  for (const v of ["","2026-02-30T03:30","2026-03-08T02:30"]) assert.ok(Number.isNaN(parse(v)));
});

const submitEvent = {preventDefault(){}};
function serverEditor() {
  const page = setup(), {get,ctx,run} = page;
  const form = get("#srvForm"), button = {}, group = {value:"9",checked:true,defaultChecked:true};
  form.reset_type = {value:"monthly"};
  form.notify_offline = {checked:true};
  form.querySelector = () => button;
  form.querySelectorAll = sel => sel.startsWith("#srvGroups") && (!sel.includes(":checked") || group.checked) ? [group] : [];
  ctx.FormData = class extends Map {
    constructor(f) { super([["name",f.value],["reset_day","1"],["interval_days","30"],["quota_gb","10"]]); }
  };
  run('META.agent={local_only:false}; loadGroups=async()=>{}; fillAltInstall=()=>{}; installCmd=t=>"install-"+t;');
  return {...page,form,button,group};
}

function enrollmentEditor() {
  const page = serverEditor(), {run,ctx} = page;
  const copied = [];
  ctx.confirm = () => true;
  ctx.saveCopy = text => copied.push(text);
  run('copyText=(...args)=>{++copySeq;saveCopy(...args)}; META.install_base="https://get.example.com/vt";'+
    'META.base_url="https://traffic.example.com:8443"; META.agent={local_only:false};');
  return {...page,copied};
}

const enrollment = {code:"Ab-_123456789012345678",expires_in:600};
const pair = "traffic.example.com:8443 " + enrollment.code;
function enrollRequest(queue, id, reuseCode) {
  assert.equal(queue.length,1);
  const req = queue.shift();
  assert.equal(req.path,"/api/servers/"+id+"/enroll");
  assert.equal(req.options.method,"POST");
  if (reuseCode === undefined) assert.ok(!req.options.body);
  else assert.deepEqual(JSON.parse(req.options.body),{reuse_code:reuseCode});
  return req;
}

function checkPairLock(get,locked) {
  for (const id of ["#manualPair","#enrollWget"]) assert.equal(!!get(id).disabled,locked,id);
}

function tokenEditor() {
  const page = enrollmentEditor(), {run,get,copied} = page;
  const box = get("#altBox"), buttons = ["altOff","altMir"].map(copy=>{
    const button = get('[data-copy="'+copy+'"]');
    button.dataset = {copy};
    return button;
  });
  box.querySelector = sel => box.innerHTML ? get(sel) : null;
  box.querySelectorAll = () => buttons;
  run('CUR=7; TAB="settings"; detailHead=()=>""; fillAltInstall=realFillAltInstall;'+
    'offlineInstallCmd=t=>"offline-"+t; mirrorCmd=t=>"mirror-"+t;'+
    'tabSettings({id:7,name:"node",token:"original"},()=>CUR===7)');
  // 模拟浏览器解析设置页模板后已有的三个命令节点。
  for (const [id,prefix] of [["#cmd","install"],["#altOff","offline"],["#altMir","mirror"]])
    get(id).textContent = prefix+"-original";
  function checkCommands(token) {
    const expected = token ? ["install-","offline-","mirror-"].map(prefix=>prefix+token) : [];
    assert.deepEqual(["#cmd","#altOff","#altMir"].map(id=>get(id).textContent),token ? expected : ["","",""]);
    copied.length = 0;
    for (const b of [get("#copyBtn"),...buttons]) if (!b.disabled) b.onclick();
    assert.deepEqual(copied,expected);
  }
  return {...page,checkCommands};
}

test("重置 Token 时撤下三条含凭据的命令，成功后只显示新值",async()=>{
  for (const seen of ["original","local","other"]) {
    const {run,get,queue,checkCommands} = tokenEditor();
    checkCommands("original");
    const rotate = get("#tokenBtn").onclick();
    const post = queue.shift();
    assert.equal(post.path,"/api/servers/7/token");
    checkCommands(null);
    const poll = run("updateDetailHead()");
    queue.shift().resolve({id:7,token:seen});
    await poll;
    checkCommands(null);
    post.resolve({token:"local"});
    if (seen==="other") {
      // 本页和另一窗口都完成轮换，不能凭响应到达顺序猜测最终值。
      await nextTurn();
      const verify = queue.shift();
      assert.equal(verify.path,"/api/servers/7");
      verify.resolve({id:7,token:"other"});
    }
    await rotate;
    assert.equal(queue.length,0);
    checkCommands(seen==="other"?"other":"local");
  }
});

test("重置 Token 响应丢失后先核实，复查也失败时等待下次轮询再允许复制",async()=>{
  for (const failAgain of [false,true]) {
    const {run,get,queue,checkCommands} = tokenEditor();
    const rotate = get("#tokenBtn").onclick();
    queue.shift().reject(Error("offline"));
    await nextTurn();
    checkCommands(null);
    const verify = queue.shift();
    assert.equal(verify.path,"/api/servers/7");
    if (failAgain) verify.reject(Error("offline"));
    else verify.resolve({id:7,token:"confirmed"});
    await rotate;
    if (failAgain) {
      checkCommands(null);
      const poll = run("updateDetailHead()");
      queue.shift().resolve({id:7,token:"confirmed"});
      await poll;
    }
    checkCommands("confirmed");
  }
});

test("仅当前节点详情的 404 可以关闭侧栏，网络错误和旧请求不能关闭新页面",async()=>{
  for (const variant of ["deleted","offline","other"]) {
    const {run,get,queue} = tokenEditor();
    get("#panel").textContent = "active";
    const poll = run("updateDetailHead()");
    if (variant==="other") run('openSheet("other node")');
    const status = variant==="offline" ? 503 : 404;
    queue.shift().reject(Object.assign(Error("failed"),{status}));
    await poll.catch(()=>{});
    assert.equal(get("#panel").textContent,variant==="deleted"?"":"active");
  }
});

test("配对或重置请求超过 20 秒时中止网络请求，释放表单锁和待写入计数",async()=>{
  for (const action of ["#shortInstallCopy","#tokenBtn"]) {
    const {ctx,run,get,copied} = tokenEditor();
    const timers = new Map(), signals = [];
    ctx.AbortController = AbortController;
    ctx.setTimeout = (fn,ms)=>{ timers.set(fn,ms); return fn; };
    ctx.clearTimeout = fn=>timers.delete(fn);
    ctx.fetch = async (path,options)=>{
      if (path==="/api/servers/7") return Response.json({id:7,token:"x".repeat(24),cycle:{},today:{}});
      signals.push(options.signal);
      return new Promise((resolve,reject)=>{
        options.signal?.addEventListener("abort",()=>reject(new DOMException("aborted","AbortError")));
      });
    };
    run("api=realApi");
    const pending = get(action).onclick();
    assert.equal(run("pendingWrites"),1);
    assert.equal(signals.length,1);
    assert.equal(signals[0]?.aborted,false);
    const timeout = [...timers].find(([,ms])=>ms===20000);
    assert.ok(timeout);
    timeout[0]();
    assert.equal(signals[0].aborted,true);
    await pending;
    assert.equal(run("pendingWrites"),0);
    assert.equal(get(action).disabled,false);
    assert.deepEqual(copied,[]);
    checkPairLock(get,false);
  }
});

test("核验已有注册码断网后隐藏命令，联网重试仍带上原码而不与自身冲突",async()=>{
  for (const status of [undefined,503,429]) {
    const {run,get,queue,copied} = enrollmentEditor();
    run('tabSettings({id:7,name:"existing",token:"original"},()=>true)');
    const first = get("#shortInstallCopy").onclick();
    enrollRequest(queue,7,"").resolve(enrollment);
    await first;
    const retry = get("#mirrorInstallCopy").onclick();
    enrollRequest(queue,7,enrollment.code).reject(Object.assign(Error("offline"),{status}));
    await retry;
    checkPairLock(get,false);
    assert.equal(copied.length,1);
    assert.equal(get("#shortInstall").textContent,"");
    assert.equal(get("#mirrorInstall").textContent,"");
    get("#manualPair").checked = true;
    get("#manualPair").onchange();
    assert.equal(get("#pairInfo").textContent,"");
    if (status===429) {
      const retryManual = get("#enrollBtn").onclick();
      enrollRequest(queue,7,enrollment.code).resolve({...enrollment,expires_in:500});
      await retryManual;
      assert.equal(get("#pairInfo").textContent,pair);
      assert.equal(copied.length,1);
    }
    get("#manualPair").checked = false;
    get("#manualPair").onchange();
    const online = get("#shortInstallCopy").onclick();
    enrollRequest(queue,7,enrollment.code).resolve({...enrollment,expires_in:468});
    await online;
    assert.equal(copied.length,2);
    assert.equal(copied[1],copied[0]);
    assert.match(get("#enrollStatus").textContent,/07:48/);
  }
});

test("Agent 固定版本无效时不提供只会复制注释的按钮",()=>{
  const {run,get,copied} = enrollmentEditor();
  run('META.agent=null;tabSettings({id:7,name:"node",token:"original"},()=>true)');
  const markup = get("#tabBody").innerHTML;
  assert.match(markup,/agent_pin\.json/);
  assert.doesNotMatch(markup,/id="copyBtn"/);
  assert.match(markup,/id="tokenBtn"/);
  assert.match(run('installHtml("original",true)'),/id="doneBtn"/);
  get("#copyBtn").onclick?.();
  assert.deepEqual(copied,[]);
});

test("另一页面重置 Token，当前设置页在刷新后更新安装命令并撤下旧配对码",async()=>{
  const {run,get,queue,copied,ctx} = enrollmentEditor();
  ctx.altTokens = [];
  run('CUR=7; TAB="settings"; detailHead=()=>""; fillAltInstall=(el,t)=>altTokens.push(t);'+
    'tabSettings({id:7,name:"node",token:"original"},()=>true)');
  get("#cmd").textContent="install-original";
  const issue = get("#enrollBtn").onclick();
  queue.shift().resolve(enrollment);
  await issue;
  const poll = run("updateDetailHead()");
  queue.shift().resolve({id:7,token:"remote"});
  await poll;
  get("#copyBtn").onclick();
  await get("#pairCopy").onclick();
  assert.deepEqual(copied,["install-remote"]);
  assert.deepEqual(ctx.altTokens,["original","remote"]);
  assert.equal(get("#pairInfo").textContent,"");
  assert.equal(get("#shortInstall").textContent,"");
  assert.equal(get("#mirrorInstall").textContent,"");
  const oldPoll = run("updateDetailHead()");
  const reset = get("#tokenBtn").onclick();
  queue.pop().resolve({token:"local"});
  await reset;
  queue.shift().resolve({id:7,token:"remote"});
  await oldPoll;
  assert.equal(get("#cmd").textContent,"install-local");
  assert.deepEqual(ctx.altTokens,["original","remote","local"]);
});

test("关闭侧栏时清空包含长期安装凭据的内容",()=>{
  const {run,get} = setup();
  get("#panel").textContent="--token old-token";
  run("hideSheet()");
  assert.equal(get("#panel").textContent,"");
});

function expectedEntry(path, wget = false, extra = "") {
  const download = wget ? "wget -qO- -T20 -t1 --max-redirect=0" : "curl -qfsSm30";
  return "(s=$(" + download + " https://get.example.com/vt/" + path + ") && " +
    (wget ? "VT_DOWNLOADER=wget " : "") + 'sh -c "${s:?}"' + extra + ")";
}

test("已有节点首次复制按需生成，普通和镜像安装复用同一码，升级不带配对信息",async()=>{
  for (const first of ["shortInstall","mirrorInstall"]) {
    const {run,get,queue,copied} = enrollmentEditor();
    run('tabSettings({id:7,name:"existing",token:"original"},()=>true)');
    assert.equal(queue.length,0);
    assert.equal(get("#shortInstall").textContent,"");
    const pending = get("#"+first+"Copy").onclick();
    get("#mirrorInstallCopy").onclick();
    get("#tokenBtn").onclick();
    checkPairLock(get,true);
    enrollRequest(queue,7,"").resolve(enrollment);
    await pending;
    checkPairLock(get,false);
    assert.deepEqual(copied,[expectedEntry(first==="shortInstall"?"a":"ma",false," sh "+pair)]);
    for (const wget of [true,false]) {
      get("#enrollWget").checked = wget;
      get("#enrollWget").onchange();
      for (const [id,path] of [["shortInstall","a"],["mirrorInstall","ma"],["shortUpgrade","u"],["mirrorUpgrade","mu"]]) {
        const copy = get("#"+id+"Copy").onclick();
        if (path.endsWith("a")) {
          checkPairLock(get,true);
          enrollRequest(queue,7,enrollment.code).resolve({...enrollment,expires_in:321});
        } else assert.equal(queue.length,0);
        await copy;
        checkPairLock(get,false);
        assert.match(get("#enrollStatus").textContent,/05:21/);
        const expected = expectedEntry(path,wget,path.endsWith("a")?" sh "+pair:"");
        assert.equal(copied.pop(),expected);
        assert.equal(get("#"+id).textContent,expected);
      }
    }
    assert.equal(queue.length,0);
  }
});

test("注册码已核销时只复制服务端签发的新码，直连和镜像同时更新",async()=>{
  const {run,get,queue,copied} = enrollmentEditor();
  run('tabSettings({id:7,name:"existing",token:"original"},()=>true)');
  const first = get("#shortInstallCopy").onclick();
  enrollRequest(queue,7,"").resolve(enrollment);
  await first;
  const next = get("#mirrorInstallCopy").onclick();
  const replacement = "B"+enrollment.code.slice(1);
  enrollRequest(queue,7,enrollment.code).resolve({...enrollment,code:replacement});
  await next;
  const suffix = " sh traffic.example.com:8443 "+replacement;
  assert.deepEqual(copied,[expectedEntry("a",false," sh "+pair),expectedEntry("ma",false,suffix)]);
  assert.equal(get("#shortInstall").textContent,expectedEntry("a",false,suffix));
  assert.equal(get("#mirrorInstall").textContent,expectedEntry("ma",false,suffix));
});

test("另一窗口已生成注册码时撤下本页旧码，只有主动重发才可换码",async()=>{
  const {run,get,queue,copied} = enrollmentEditor();
  run('tabSettings({id:7,name:"existing",token:"original"},()=>true)');
  const first = get("#shortInstallCopy").onclick();
  enrollRequest(queue,7,"").resolve(enrollment);
  await first;
  const checking = get("#mirrorInstallCopy").onclick();
  const err = Object.assign(Error("其他窗口已生成注册码"),{enrollmentConflict:true});
  enrollRequest(queue,7,enrollment.code).reject(err);
  await checking;
  checkPairLock(get,false);
  assert.equal(get("#shortInstall").textContent,"");
  assert.equal(get("#mirrorInstall").textContent,"");
  assert.equal(get("#pairInfo").textContent,"");
  assert.equal(get("#enrollBtn").hidden,false);
  assert.equal(queue.length,0);
  const issue = get("#enrollBtn").onclick();
  const replacement = "B"+enrollment.code.slice(1);
  enrollRequest(queue,7).resolve({...enrollment,code:replacement});
  await issue;
  assert.deepEqual(copied,[expectedEntry("a",false," sh "+pair)]);
  assert.equal(get("#shortInstall").textContent,expectedEntry("a",false," sh traffic.example.com:8443 "+replacement));
});

test("安装配对请求迟到时不得覆盖用户随后复制的升级命令",async()=>{
  for (const [install,upgrade,path] of [["shortInstall","mirrorUpgrade","mu"],["mirrorInstall","shortUpgrade","u"]]) {
    const {run,get,queue,copied} = enrollmentEditor();
    run('tabSettings({id:7,name:"existing",token:"original"},()=>true)');
    const pending = get("#"+install+"Copy").onclick();
    const req = enrollRequest(queue,7,"");
    await get("#"+upgrade+"Copy").onclick();
    req.resolve(enrollment);
    await pending;
    assert.deepEqual(copied,[expectedEntry(path)]);
    checkPairLock(get,false);
  }
});

test("剪贴板延迟拒绝时只允许当前命令回退复制，不能写回已撤下的凭据",async()=>{
  for (const action of ["current","upgrade","rotate","close"]) {
    const {ctx,run,get} = setup();
    const pending = [], fallback = [];
    ctx.window = {isSecureContext:true};
    ctx.navigator = {clipboard:{writeText:text=>new Promise((resolve,reject)=>{
      pending.push({text,resolve,reject});
    })}};
    const ta = {style:{},setAttribute(){},focus(){},select(){},setSelectionRange(){},remove(){}};
    ctx.document.createElement = () => ta;
    ctx.document.body.appendChild = () => {};
    ctx.document.execCommand = op => { assert.equal(op,"copy"); fallback.push(ta.value); return true; };
    const src = get("#shortInstall");
    src.isConnected = true;
    src.textContent = expectedEntry("a",false," sh "+pair);
    run('copyText($("#shortInstall").textContent,$("#shortInstall"))');
    const first = pending.shift();
    assert.equal(first.text,src.textContent);
    if (action === "upgrade") {
      const upgrade = get("#shortUpgrade");
      upgrade.isConnected = true;
      upgrade.textContent = expectedEntry("u");
      run('copyText($("#shortUpgrade").textContent,$("#shortUpgrade"))');
      pending.shift().resolve();
      await nextTurn();
    }
    if (action === "rotate") src.textContent = "";
    if (action === "close") run("hideSheet()");
    first.reject(Error("clipboard denied"));
    await nextTurn();
    assert.deepEqual(fallback,action==="current"?[first.text]:[],action);
  }
});

test("配对请求期间轮询发现其他窗口重置 Token，迟到响应不能重新显示或复制旧码",async()=>{
  const {run,get,queue,copied} = enrollmentEditor();
  run('CUR=7; TAB="settings"; detailHead=()=>""; tabSettings({id:7,name:"node",token:"original"},()=>true)');
  get("#cmd").textContent="install-original";
  const pending = get("#shortInstallCopy").onclick();
  const req = enrollRequest(queue,7,"");
  const poll = run("updateDetailHead()");
  queue.shift().resolve({id:7,token:"remote"});
  await poll;
  req.resolve(enrollment);
  await pending;
  assert.deepEqual(copied,[]);
  assert.equal(get("#cmd").textContent,"install-remote");
  assert.equal(get("#shortInstall").textContent,"");
  assert.equal(get("#mirrorInstall").textContent,"");
  checkPairLock(get,false);
});

test("新增完成页轮询同步其他窗口重置的 Token，离开后不继续查询",async()=>{
  const {run,get,queue,form,copied} = enrollmentEditor();
  run(main.slice(main.indexOf("function startLive()"),main.indexOf('document.addEventListener("visibilitychange"')));
  run('let ticking=false; groupsAt=Date.now(); refresh=async()=>{}; openAdd()');
  get("#sheet").classList.contains = () => true;
  const saved = form.onsubmit(submitEvent);
  queue.shift().resolve({id:9,token:"original"});
  await nextTurn();
  enrollRequest(queue,9).resolve(enrollment);
  await saved;
  get("#cmd").textContent = "install-original";
  assert.equal(get("#shortInstall").textContent,expectedEntry("a",false," sh "+pair));
  await run("liveTick()");
  const req = queue.shift();
  assert.equal(req.path,"/api/servers/9");
  req.resolve({id:9,token:"remote"});
  await nextTurn();
  get("#copyBtn").onclick();
  assert.deepEqual(copied,["install-remote"]);
  assert.equal(get("#shortInstall").textContent,"");
  assert.equal(get("#mirrorInstall").textContent,"");
  run('openSheet("other page")');
  await run("liveTick()");
  assert.equal(queue.length,0);
});

test("系统时钟回拨不能延长注册码倒计时，按实际经过的时间撤下旧码",async()=>{
  const {ctx,run,get,queue} = enrollmentEditor();
  let elapsed = 0;
  ctx.performance = {now:()=>elapsed};
  run('tabSettings({id:7,name:"existing",token:"original"},()=>true)');
  const pending = get("#shortInstallCopy").onclick();
  enrollRequest(queue,7,"").resolve(enrollment);
  await pending;
  run("Date.now=()=>Date.parse('2026-12-15T11:00:00+08:00')");
  elapsed = 599000;
  get("#enrollWget").onchange();
  assert.match(get("#enrollStatus").textContent,/00:01/);
  elapsed = 600000;
  get("#enrollWget").onchange();
  assert.match(get("#enrollStatus").textContent,/过期/);
  assert.equal(get("#shortInstall").textContent,"");
  assert.equal(get("#mirrorInstall").textContent,"");
});

test("仅明确的注册码冲突响应允许提示主动重发",async()=>{
  const {ctx,run} = setup();
  for (const [status,flag,expected] of [[409,true,true],[409,false,false],[503,true,false]]) {
    ctx.reply = {ok:false,status,json:async()=>({error:"conflict",enrollment_conflict:flag})};
    await assert.rejects(run('readReply(reply,"/api/servers/7/enroll",true)'),err=>!!err.enrollmentConflict===expected);
  }
});

test("生成失败或页面切换时不复制空命令、手动命令或过期凭据",async()=>{
  const {run,get,queue,copied} = enrollmentEditor();
  run('tabSettings({id:7,name:"existing",token:"original"},()=>true)');
  const fail = get("#mirrorInstallCopy").onclick();
  queue.shift().reject(Error("offline"));
  await fail;
  checkPairLock(get,false);
  assert.match(get("#enrollStatus").textContent,/offline/);
  const late = get("#shortInstallCopy").onclick();
  run('openSheet("another node")');
  queue.shift().resolve(enrollment);
  await late;
  assert.deepEqual(copied,[]);
});

test("手动配对模式下可复制不带凭据的命令，切换下载工具不生成注册码",async()=>{
  const {run,get,queue,copied} = enrollmentEditor();
  run('tabSettings({id:7,name:"existing",token:"original"},()=>true)');
  get("#manualPair").checked = true;
  get("#manualPair").onchange();
  const markup = get("#tabBody").innerHTML;
  const wget = get("#enrollWget");
  for (const useWget of [false,true,false]) {
    wget.checked = useWget;
    wget.onchange();
    for (const [id,path] of [["shortInstall","a"],["shortUpgrade","u"]]) {
      assert.ok(markup.includes('id="'+id+'"'));
      assert.ok(markup.includes('id="'+id+'Copy"'));
      const cmd = expectedEntry(path,useWget);
      assert.equal(get("#"+id).textContent,cmd);
      await get("#"+id+"Copy").onclick();
      assert.equal(copied.pop(),cmd);
    }
  }
  assert.equal(queue.length,0);
});

test("手动配对模式下镜像安装与升级可复制短命令，配对信息与主入口共享",async()=>{
  const {run,get,queue,copied} = enrollmentEditor();
  run('tabSettings({id:7,name:"existing",token:"original"},()=>true)');
  get("#manualPair").checked = true;
  get("#manualPair").onchange();
  const markup = run('altInstallHtml("original")');
  const wget = get("#enrollWget");
  for (const useWget of [false,true]) {
    wget.checked = useWget;
    wget.onchange();
    for (const [id,path] of [["mirrorInstall","ma"],["mirrorUpgrade","mu"]]) {
      assert.ok(markup.includes('id="'+id+'"'));
      assert.ok(markup.includes('id="'+id+'Copy"'));
      const cmd = expectedEntry(path,useWget);
      assert.equal(get("#"+id).textContent,cmd);
      await get("#"+id+"Copy").onclick();
      assert.equal(copied.pop(),cmd);
    }
  }
  assert.equal(queue.length,0);
  assert.match(markup,/id="mirrorPair"/);
  const issue = get("#enrollBtn").onclick();
  enrollRequest(queue,7).resolve(enrollment);
  await issue;
  const copyPair = get("#mirrorPair").onclick();
  checkPairLock(get,true);
  enrollRequest(queue,7,enrollment.code).resolve({...enrollment,expires_in:582});
  await copyPair;
  checkPairLock(get,false);
  assert.deepEqual(copied,[pair]);
  assert.match(get("#enrollStatus").textContent,/09:42/);
  assert.equal(queue.length,0);
  const reset = get("#tokenBtn").onclick();
  queue.shift().resolve({token:"rotated"});
  await reset;
  get("#mirrorUpgradeCopy").onclick();
  assert.equal(copied.pop(),expectedEntry("mu",true));
  run('META.install_base=""');
  const fallback = run('altInstallHtml("original")');
  assert.doesNotMatch(fallback,/id="mirror(?:Install|Upgrade|Pair)/);
  assert.match(fallback,/id="altMir"/);
  assert.match(fallback,/id="altUpgrade"/);
});

test("新增节点默认单行安装，切换手动模式保留注册码，过期后复制会自动换码",async()=>{
  const {run,get,form,queue,copied} = enrollmentEditor();
  run("openAdd()");
  const saved = form.onsubmit(submitEvent);
  queue.shift().resolve({id:9,token:"long-term"});
  await nextTurn();
  enrollRequest(queue,9).resolve(enrollment);
  await saved;
  assert.match(get("#addBody").innerHTML,/<details[^>]*>[\s\S]*install-long-term/);
  const suffix = " sh " + pair;
  const cmd = get("#shortInstall"), copy = get("#shortInstallCopy"), wget = get("#enrollWget");
  const info = get("#pairInfo"), pairCopy = get("#pairCopy");
  const manual = get("#manualPair");
  assert.equal(cmd.textContent,expectedEntry("a",false,suffix));
  manual.checked = true;
  manual.onchange();
  assert.equal(cmd.textContent,expectedEntry("a"));
  assert.equal(info.textContent,pair);
  const verifiedCopy = async (button,expires_in=600) => {
    const pending = button.onclick();
    checkPairLock(get,true);
    enrollRequest(queue,9,enrollment.code).resolve({...enrollment,expires_in});
    await pending;
    checkPairLock(get,false);
  };
  await verifiedCopy(pairCopy);
  manual.checked = false;
  manual.onchange();
  assert.equal(cmd.textContent,expectedEntry("a",false,suffix));
  assert.match(get("#enrollStatus").textContent,/10:00/);
  await verifiedCopy(copy);
  wget.checked = true;
  wget.onchange();
  await verifiedCopy(copy);
  assert.deepEqual(copied,[pair,expectedEntry("a",false,suffix),expectedEntry("a",true,suffix)]);
  assert.equal(info.textContent,"");
  run("Date.now=()=>Date.parse('2026-12-15T12:09:59+08:00')");
  await verifiedCopy(copy,1);
  assert.match(get("#enrollStatus").textContent,/00:01/);
  assert.match(get("#enrollStatus").textContent,/建议重新生成/);
  run("Date.now=()=>Date.parse('2026-12-15T12:10:00+08:00')");
  const renew = get("#mirrorInstallCopy").onclick();
  assert.equal(copied.length,4);
  assert.equal(info.textContent,"");
  assert.equal(cmd.textContent,"");
  assert.equal(get("#mirrorInstall").textContent,"");
  const replacement = "B"+enrollment.code.slice(1);
  enrollRequest(queue,9,"").resolve({...enrollment,code:replacement});
  await renew;
  assert.equal(copied.pop(),expectedEntry("ma",true,suffix.replace(enrollment.code,replacement)));
  get("#shortUpgradeCopy").onclick();
  assert.equal(copied.pop(),expectedEntry("u",true));
});

test("打开节点设置不自动重发注册码，生成失败可重试，重置 Token 清除短命令",async()=>{
  const {run,get,queue} = enrollmentEditor();
  run('tabSettings({id:7,name:"existing",token:"original"},()=>true)');
  assert.equal(queue.length,0);
  const btn = get("#enrollBtn"), cmd = get("#shortInstall");
  const failed = btn.onclick();
  btn.onclick();
  assert.equal(queue.length,1);
  queue.shift().reject(Error("offline"));
  await failed;
  assert.match(get("#enrollStatus").textContent,/offline/);
  const retry = btn.onclick();
  assert.equal(queue[0].path,"/api/servers/7/enroll");
  queue.shift().resolve(enrollment);
  await retry;
  assert.equal(cmd.textContent,expectedEntry("a",false," sh "+pair));
  assert.equal(get("#mirrorInstall").textContent,expectedEntry("ma",false," sh "+pair));
  const reset = get("#tokenBtn").onclick();
  queue.shift().resolve({token:"rotated"});
  await reset;
  assert.equal(cmd.textContent,"");
  assert.equal(get("#pairInfo").textContent,"");
  assert.equal(get("#cmd").textContent,"install-rotated");
  const late = btn.onclick();
  run('openSheet("another node")');
  queue.shift().resolve(enrollment);
  await late;
  assert.equal(cmd.textContent,"");
  assert.equal(get("#pairInfo").textContent,"");
});

test("不合法的注册码响应被拒绝，未配置安装站或使用本地包时保留完整安装流程",()=>{
  const {run,ctx} = enrollmentEditor();
  ctx.reply = enrollment;
  const valid = () => run('validReply("/api/servers/1/enroll",reply,true)');
  assert.equal(valid(),true);
  for (const fields of [{code:";"+enrollment.code.slice(1)},{expires_in:0},{expires_in:601}]) {
    ctx.reply = {...enrollment,...fields};
    assert.equal(valid(),false);
  }
  run("const originalMeta = {...META}");
  for (const meta of [{install_base:""},{install_base:"https://a;id"},{agent:{local_only:true}}]) {
    ctx.partial = meta;
    const markup = run('Object.assign(META,originalMeta,partial); installHtml("fallback")');
    assert.doesNotMatch(markup,/id="(?:enrollBtn|shortInstall|shortUpgrade|pairInfo)"/);
    assert.match(markup,/install-fallback/);
  }
});

test("新增服务器只提交一次，旧响应不能替换新节点的安装命令",async()=>{
  const {run,form,queue,button,get} = serverEditor();
  run("openAdd()"); form.value = "A";
  const first = form.onsubmit(submitEvent);
  form.onsubmit(submitEvent);
  assert.equal(queue.length,1);
  assert.equal(button.disabled,true);
  assert.deepEqual(JSON.parse(queue[0].options.body).groups,[9]);
  run("openAdd()"); form.value = "B";
  const next = form.onsubmit(submitEvent);
  queue[1].resolve({token:"B"});
  await next;
  queue[0].resolve({token:"A"});
  await first;
  assert.match(get("#addBody").innerHTML,/install-B/);
  assert.doesNotMatch(get("#addBody").innerHTML,/install-A/);
});

for (const selector of ["#tokenBtn","#resetBtn","#delBtn"]) {
  test(selector+" 等待服务器响应时禁止重复操作，失败后显示原因并允许重试", async()=>{
    const {run,get,ctx,form,queue}=serverEditor();
    ctx.confirm=()=>true; ctx.prompt=()=>"node";
    run('renderDetail=()=>{};closeSheet=()=>{};tabSettings({id:1,name:"node"},()=>true)');
    const action=get(selector);
    const first=action.onclick();
    action.onclick(); form.onsubmit(submitEvent);
    assert.equal(queue.length,1);
    assert.equal(action.disabled,true);
    queue[0].reject(new Error("offline"));
    if (selector==="#tokenBtn") {
      await nextTurn();
      const verify=queue.pop();
      assert.equal(verify.path,"/api/servers/1");
      verify.resolve({id:1,token:"verified"});
    }
    await first;
    assert.match(get("#toast").textContent,selector==="#tokenBtn" ? /未能确认重置结果/ : /offline/);
    assert.equal(action.disabled,false);
    const second=action.onclick();
    queue[1].resolve({token:"new"}); await second;
    if(selector==="#tokenBtn") assert.equal(get("#cmd").textContent,"install-new");
  });
}

test("分组和延迟目标的删除、保存互斥，失败后允许重试",async()=>{
  for (const group of [true,false]) {
    const {run,get,ctx,queue}=setup();
    ctx.confirm=()=>true;
    const f=get(group?"#grpForm":"#latForm"), del=get(group?"#gDel":"#latDel");
    Object.assign(f,{name:{value:"test"},host:{value:"example.test"},kind:{value:"icmp"},port:{},interval:{value:"60"}});
    run(group?'GEDIT={id:1};renderGroupForm(document.querySelector("#grpMgr"),GEDIT)':
      'LATM.data={intervals:[60]};LATM.editing={id:1};renderLatForm(document.querySelector("#latMgr"),LATM.editing)');
    const first=del.onclick(); del.onclick(); f.onsubmit(submitEvent);
    assert.equal(queue.length,1);
    queue[0].reject(new Error("offline")); await first;
    assert.match(get(group?"#grpErr":"#latErr").textContent,/offline/);
    const save=f.onsubmit(submitEvent); del.onclick();
    assert.equal(queue.length,2);
    queue[1].reject(new Error("retry")); await save;
    assert.equal(del.disabled,false);
  }
});

test("取消重置不写入，离开详情后旧操作的错误不能传给新页面",async()=>{
  const {run,get,ctx,queue}=serverEditor();
  ctx.confirm=()=>false;
  run('const firstPage=detailSeq; tabSettings({id:1,name:"first"},()=>firstPage===detailSeq)');
  await get("#resetBtn").onclick();
  assert.equal(queue.length,0);
  assert.equal(get("#tokenBtn").disabled,false);
  ctx.confirm=()=>true;
  const pending=get("#tokenBtn").onclick();
  run('openSheet("other")');
  get("#formErr").textContent="different";
  queue[0].reject(new Error("late"));
  await pending;
  assert.equal(get("#formErr").textContent,"different");
  assert.notEqual(get("#toast").textContent,"late");
});

test("新增失败可重试，迟到的错误不能写到其他表单",async()=>{
  const {run,form,queue,button,get} = serverEditor();
  run("openAdd()");
  const first = form.onsubmit(submitEvent);
  queue[0].reject(new Error("failed"));
  await first;
  assert.equal(get("#formErr").textContent,"failed");
  assert.equal(button.disabled,false);
  const retry = form.onsubmit(submitEvent);
  run("openAdd()");
  queue[1].reject(new Error("stale"));
  await retry;
  assert.equal(get("#formErr").textContent,"");
});

test("编辑服务器其他字段保留当前分组，明确取消全选才清空成员关系",async()=>{
  const {run,form,queue,group} = serverEditor();
  run('renderDetail=()=>{}; tabSettings({id:1,name:"node"},()=>true)');
  for (const checked of [true,false]) {
    group.checked = checked;
    const saved = form.onsubmit(submitEvent);
    const request = queue.shift();
    assert.equal(request.path,"/api/servers/1");
    const body = JSON.parse(request.options.body);
    if (checked) assert.equal("groups" in body,false);
    else assert.deepEqual(body.groups,[]);
    request.resolve({});
    await saved;
  }
});

test("只改名称时不把旧额度、通知和重置规则写回",async()=>{
  const {run,form,queue} = serverEditor();
  run('renderDetail=()=>{}; tabSettings({id:1,name:"old",quota_gb:10,reset_day:1,interval_days:30,notify_offline:true},()=>true)');
  form.value="renamed";
  const saved = form.onsubmit(submitEvent);
  const req = queue.shift();
  req.resolve({});
  await saved;
  assert.deepEqual(JSON.parse(req.options.body),{name:"renamed"});
});

test("迟到的分组保存不能退出另一张编辑表单",async()=>{
  const {run,get,queue} = setup();
  run('renderGroupMgr=()=>{};loadGroups=async()=>{};renderList=()=>{}; GEDIT={};renderGroupForm(document.querySelector("#grpMgr"), GEDIT)');
  const f=get("#grpForm"); f.name={value:"first"};
  const save=f.onsubmit(submitEvent);
  run('openSheet("new"); GEDIT={name:"next"}');
  queue[0].resolve({});
  await save;
  assert.equal(run("GEDIT.name"),"next");
});

test("重新打开延迟管理不恢复旧编辑目标，乱序请求只采用最新数据",async()=>{
  const {run,queue} = setup();
  run('SERVERS=[{id:1}];LATM.editing={id:8}');
  const first=run("openLatency()"), latest=run("openLatency()");
  assert.equal(run("LATM.editing"),null);
  queue[1].resolve({tasks:[],status:"new"}); await latest;
  queue[0].resolve({tasks:[],status:"old"}); await first;
  assert.equal(run("LATM.data.status"),"new");
});

function settingsPage() {
  const page=setup(), {ctx,get,run}=page;
  ctx.window={__theme:{get:()=>"dark"}};
  ctx.fetch=ctx.fakeApi;
  ctx.confirm=()=>true;
  const iv=get("#ivForm");
  iv.interval={value:"3"}; iv.idle_interval={value:"60"};
  get("#nameForm").site_name={value:"one"};
  get("#restoreFile").files=[];
  run('startLive=()=>{};openSettings()');
  return page;
}

test("还原进行中重新选择文件或重开设置不能并发还原，失败后解除限制",async()=>{
  const {get,queue,run}=settingsPage();
  const file=get("#restoreFile"), btn=get("#restoreBtn");
  file.files=[{name:"first.db"}]; file.onchange();
  const first=btn.onclick();
  assert.equal(file.disabled,true);
  file.files=[{name:"second.db"}]; file.onchange();
  assert.equal(btn.disabled,true);
  run("openSettings()");
  assert.equal(file.disabled,true);
  btn.onclick();
  assert.equal(queue.length,1);
  queue[0].reject(new Error("offline")); await first;
  assert.equal(file.disabled,false);
  assert.equal(btn.disabled,false);
  assert.equal(get("#restoreErr").textContent,"");
  const retry=btn.onclick();
  queue[1].reject(new Error("try again")); await retry;
  assert.equal(get("#restoreErr").textContent,"try again");
});

test("设置重复提交只写一次，重开后迟到的失败不写到新表单",async()=>{
  const {get,queue,run}=settingsPage();
  const form=get("#ivForm"), event={...submitEvent,target:form};
  const first=form.onsubmit(event); form.onsubmit(event);
  get("#restoreFile").files=[{name:"backup.db"}];
  await get("#restoreBtn").onclick();
  assert.match(get("#restoreErr").textContent,/正在保存设置/);
  assert.equal(queue.length,1);
  run("openSettings()");
  get("#ivErr").textContent="new";
  queue[0].reject(new Error("late")); await first;
  assert.equal(get("#ivErr").textContent,"new");
});

test("重开设置后按提交顺序写入名称，保留后一次的值",async()=>{
  const {get,queue,run,ctx}=settingsPage();
  const form=get("#nameForm"), event={...submitEvent,target:form};
  const first=form.onsubmit(event);
  run("openSettings()");
  form.site_name.value="two";
  const second=form.onsubmit(event);
  assert.equal(queue.length,1);
  queue[0].resolve({site_name:"one"}); await first;
  assert.deepEqual(queue.map(q=>JSON.parse(q.options.body).site_name),["one","two"]);
  queue[1].resolve({site_name:"two"}); await second;
  assert.equal(ctx.document.title,"two");
  assert.equal(run("META.site_name"),"two");
});

test("上一次设置失败不会阻塞重开的表单，已还原的数据不受旧请求影响",async()=>{
  const {get,queue,run}=settingsPage();
  const form=get("#nameForm");
  const first=form.onsubmit(submitEvent);
  run("openSettings()");
  form.site_name.value="two";
  const second=form.onsubmit(submitEvent);
  assert.equal(queue.length,1);
  queue[0].reject(new Error("first failed")); await first;
  assert.equal(queue.length,2);
  run("openSettings()");
  const third=form.onsubmit(submitEvent);
  run('META={site_name:"restored"}');
  queue[1].resolve({site_name:"two"}); await second; await third;
  assert.equal(queue.length,2);
  assert.equal(run("META.site_name"),"restored");
});

test("主题连续切换依次保存，最后一次失败回到成功的选择",async()=>{
  const {get,queue,run,ctx}=settingsPage();
  const buttons=["light","system"].map(themeOpt=>({dataset:{themeOpt},classList:{toggle(){}}}));
  get("#themeSeg").querySelectorAll=()=>buttons;
  let active="dark";
  ctx.window.__theme={get:()=>active,set:v=>{active=v;}};
  run('META.theme="dark";openSettings()');
  const a=buttons[0].onclick(), b=buttons[1].onclick();
  assert.equal(queue.length,1);
  queue[0].resolve({ok:true}); await a;
  assert.equal(active,"system");
  queue[1].reject(new Error("second failed")); await b;
  assert.equal(active,"light");
  assert.equal(run("META.theme"),"light");
});

test("测试通知等待期间只发一次，失败后允许重试",async()=>{
  const {get,queue}=settingsPage();
  const button=get("#ntTest");
  const first=button.onclick(); button.onclick();
  assert.equal(queue.length,1);
  queue[0].reject(new Error("unavailable")); await first;
  assert.equal(get("#ntErr").textContent,"unavailable");
  assert.equal(button.disabled,false);
  const retry=button.onclick();
  queue[1].resolve({}); await retry;
  assert.equal(get("#ntErr").textContent,"");
  assert.match(get("#toast").textContent,/已发送/);
});

test("隐藏的重置参数不参与验证或写入，切换回去恢复编辑",async()=>{
  const {run,form,queue,ctx}=serverEditor();
  const day={value:"32"}, interval={value:"30"};
  const sections=["monthly","interval"].map((key,i)=>({style:{},dataset:{for:key},querySelectorAll:()=>[i?interval:day]}));
  form.querySelectorAll=sel=>sel==="[data-for]"?sections:[];
  ctx.FormData=class extends Map { constructor() { super([["name","node"],["reset_type","interval"],["interval_days","30"]]); } };
  run("openAdd()");
  assert.equal(interval.disabled,true);
  form.reset_type.value="interval";form.reset_type.onchange();
  assert.equal(day.disabled,true);
  assert.equal(interval.disabled,false);
  const pending=form.onsubmit(submitEvent);
  const body=JSON.parse(queue[0].options.body);
  assert.equal("reset_day" in body,false);
  assert.equal(body.interval_days,30);
  queue[0].resolve({token:"test"}); await pending;
});

test("切换到 ICMP 后无效的 TCP 端口不阻塞表单",()=>{
  const {get,run}=setup(), form=get("#latForm");
  form.kind={value:"tcp"}; form.port={value:"65536"};
  run('LATM.data={intervals:[60]};renderLatForm(document.querySelector("#latMgr"),{})');
  form.kind.value="icmp"; form.kind.onchange();
  assert.equal(form.port.disabled,true);
  form.kind.value="tcp"; form.kind.onchange();
  assert.equal(form.port.disabled,false);
});

for (const page of ["tabCycles()", "tabRange({})"]) {
  test(page+" 遇到网络错误可重试，过期请求不显示错误",async()=>{
    const {run,get,queue}=setup();
    run("CUR=1");
    const pending=run(page);
    queue[0].reject(new Error("offline")); await pending;
    assert.match(get("#tabBody").innerHTML,/offline/);
    const next=run(page);
    run("openSheet('other')");
    get("#tabBody").innerHTML="other";
    queue[1].reject(new Error("late")); await next;
    assert.equal(get("#tabBody").innerHTML,"other");
  });
}

function latencyManager(view) {
  const page=setup(), {run,get}=page;
  const boxes=[1,2].map(sid=>{
    const inputs=[1,2,3].map(id=>({value:String(id),checked:false}));
    return {dataset:{sid:String(sid)},inputs,
      querySelectorAll:selector=>selector==="input:checked"?inputs.filter(x=>x.checked):inputs};
  });
  const moves=[0,1].map(i=>({dataset:{i:String(i),mv:"down"}}));
  get("#latMgr").querySelectorAll=sel=>sel===".checks[data-sid]"?boxes:sel==="[data-mv]"?moves:[];
  run('SERVERS=[{id:1,name:"A"},{id:2,name:"B"}]; LATM.view='+JSON.stringify(view)+'; LATM.data={tasks:[1,2,3].map(id=>({id,servers:[],name:"t"+id,kind:"icmp",host:"probe.invalid"}))}; renderLatMgr()');
  return {...page,boxes,moves};
}

test("延迟服务器快速勾选按节点串行写入，只保留最后选择",{timeout:2000},async()=>{
  const {boxes,queue,run}=latencyManager("server");
  const [a,b]=boxes;
  a.inputs[0].checked=true;
  const first=a.onchange();
  a.inputs[1].checked=true; a.onchange();
  a.inputs[0].checked=false; a.onchange();
  b.inputs[2].checked=true;
  const other=b.onchange();
  assert.deepEqual(queue.map(r=>r.path),["/api/latency/server/1","/api/latency/server/2"]);
  assert.deepEqual(JSON.parse(queue[0].options.body),{tasks:[1]});
  queue[1].resolve({}); await other;
  queue[0].resolve({}); await nextTurn();
  assert.equal(queue[2].path,"/api/latency/server/1");
  assert.deepEqual(JSON.parse(queue[2].options.body),{tasks:[2]});
  queue[2].resolve({}); await first;
  assert.equal(run("JSON.stringify(LATM.data.tasks.map(t=>t.servers))"),"[[],[1],[2]]");
  assert.equal(queue[3].path,"/api/latency");
});

test("延迟勾选最后一次写入失败时恢复已确认的勾选",{timeout:2000},async()=>{
  const {boxes,queue,get}=latencyManager("server");
  const [a]=boxes;
  a.inputs[0].checked=true;
  const done=a.onchange();
  a.inputs[1].checked=true; a.onchange();
  queue[0].resolve({}); await nextTurn();
  queue[1].reject(new Error("offline")); await done;
  const html=get("#latMgr").innerHTML;
  assert.match(html,/value="1" checked/);
  assert.doesNotMatch(html,/value="2" checked/);
  assert.match(get("#toast").textContent,/offline/);
});

test("延迟任务连续下移按顺序保存，失败回退到已保存的排序",{timeout:2000},async()=>{
  const {moves,queue,run}=latencyManager("task");
  const first=moves[0].onclick(); moves[1].onclick();
  assert.equal(queue.length,1);
  assert.deepEqual(JSON.parse(queue[0].options.body),{ids:[2,1,3]});
  assert.equal(run("LATM.data.tasks.map(t=>t.id).join()"),"2,3,1");
  queue[0].resolve({}); await nextTurn();
  assert.deepEqual(JSON.parse(queue[1].options.body),{ids:[2,3,1]});
  queue[1].reject(new Error("failed")); await first;
  assert.equal(run("LATM.data.tasks.map(t=>t.id).join()"),"2,1,3");
  queue[2].reject(new Error("offline")); await nextTurn();
  assert.equal(run("LATM.data.tasks.map(t=>t.id).join()"),"2,1,3");
});

test("较早的延迟列表刷新不能覆盖正在保存的取消全选",{timeout:2000},async()=>{
  const {run,boxes,queue}=latencyManager("server");
  const [a]=boxes;
  a.inputs[0].checked=true;
  const one=a.onchange();
  queue[0].resolve({}); await one;
  assert.equal(queue[1].path,"/api/latency");
  a.inputs[0].checked=false;
  const clear=a.onchange();
  assert.deepEqual(JSON.parse(queue[2].options.body),{tasks:[]});
  queue[1].resolve({tasks:[{id:1,name:"old",kind:"icmp",host:"probe.invalid",servers:[1]}]});
  await nextTurn();
  assert.equal(run("LATM.data.tasks[0].servers.length"),0);
  queue[2].resolve({}); await clear;
});

test("延迟管理重开后等旧写入完成再读取，不显示旧提示",{timeout:2000},async()=>{
  const {boxes,run,queue,get}=latencyManager("server");
  boxes[0].inputs[0].checked=true;
  const first=boxes[0].onchange();
  const reopened=run("openLatency()");
  assert.equal(queue.length,1);
  queue[0].resolve({}); await first; await nextTurn();
  assert.equal(queue.length,2);
  assert.equal(queue[1].path,"/api/latency");
  queue[1].resolve({tasks:[],status:"fresh"}); await reopened;
  assert.equal(run("LATM.data.status"),"fresh");
  assert.notEqual(get("#toast").textContent,"已保存");
});

test("详情刷新卡住不影响首页，关闭后继续每一轮刷新",{timeout:2000},async()=>{
  const {run,get,queue}=setup();
  run(main.slice(main.indexOf("function startLive()"),main.indexOf('document.addEventListener("visibilitychange"')));
  get("#sheet").classList.contains=()=>true;
  run('let ticking=false, calls=0; groupsAt=Date.now(); CUR=1; refresh=async()=>{calls++}; updateDetailHead=()=>api("/pending")');
  await run("liveTick()");
  await run("liveTick()");
  assert.equal(queue.length,1);
  assert.equal(run("calls"),2);
  run("closeSheet()");
  for(let i=0;i<30;i++) await run("liveTick()");
  assert.equal(run("calls"),33);
  assert.equal(queue.length,1);
  queue.shift().resolve({});
});

test("详情切换会取消旧读取，写请求携带数据库版本，维护页与空响应不能冒充成功",async()=>{
  const {ctx,run,queue}=setup();
  ctx.AbortController=AbortController;
  ctx.fetch=ctx.fakeApi;
  run(main.slice(main.indexOf("async function api("),main.indexOf("const GiB =")));
  const read=run('META.db_revision="old"; api("/api/servers/1/metrics?range=live")');
  const pending=queue.shift();
  assert.equal(pending.options.signal.aborted,false);
  run("invalidateDetail()");
  assert.equal(pending.options.signal.aborted,true);
  pending.reject(new Error("aborted"));
  await assert.rejects(read,/aborted/);
  for (const path of ["/api/servers","/api/settings","/api/servers/1/token"]) {
    for (const text of ["<html>maintenance</html>",'{}','{"ok":true}']) {
      const save=run('api("'+path+'",{method:"POST"})');
      const request=queue.shift();
      assert.equal(request.options.headers["X-VT-Revision"],"old");
      request.resolve(new Response(text,{status:200}));
      await assert.rejects(save,/无法确认/);
    }
  }
  assert.equal(run("pendingWrites"),0);
});

test("还原期间禁止打开旧节点或关闭，成功后淘汰旧表单和同编号服务器",async()=>{
  const {run,get,queue}=settingsPage();
  run('META.db_revision="old";SERVERS=[{id:1,name:"A"}]; GROUPS=[{id:1,servers:[1]}]; showMain=async()=>{META={db_revision:"new"}}');
  const oldSubmit=get("#nameForm").onsubmit;
  get("#restoreFile").files=[{name:"backup.db"}];
  const restoring=get("#restoreBtn").onclick();
  assert.equal(queue[0].options.headers["X-VT-Revision"],"old");
  assert.equal(get("#panel").inert,true);
  await run('closeSheet();openDetail(1,"settings")');
  assert.equal(queue.length,1);
  queue.shift().resolve(new Response(JSON.stringify({servers:1,cycles:2,hourly:3,safety_copy:"before.db"})));
  await restoring;
  await oldSubmit(submitEvent);
  assert.equal(queue.length,0);
  assert.equal(run("SERVERS.length + GROUPS.length"),0);
  assert.equal(run("META.db_revision"),"new");
  assert.equal(get("#panel").inert,false);
  assert.match(get("#restoreResult").innerHTML,/before\.db/);
});

test("分组和探测目标只改名不重写成员，列表不完整时保留未显示成员",async()=>{
  for (const group of [true,false]) {
    const {run,get,queue}=setup();
    const f=get(group?"#grpForm":"#latForm");
    Object.assign(f,{name:{value:"new"},host:{value:"example.test"},kind:{value:"icmp"},port:{},interval:{value:"60"}});
    let inputs=[];
    f.querySelectorAll=selector=>selector.endsWith("Srv input") ? inputs : [];
    run(group?'GEDIT={id:1,servers:[1,2]};renderGroupForm(document.querySelector("#grpMgr"),GEDIT)':
      'LATM.data={intervals:[60]};LATM.editing={id:1,servers:[1,2]};renderLatForm(document.querySelector("#latMgr"),LATM.editing)');
    const check=async (visible,expected)=>{
      inputs=visible;
      const pending=f.onsubmit(submitEvent), req=queue.shift();
      assert.deepEqual(JSON.parse(req.options.body).servers,expected);
      req.reject(Error("retry")); await pending;
    };
    await check([],[1,2]); // 兼容升级过程中仍在运行的旧服务
    run('META.db_revision="current"');
    await check([],undefined);
    const a={value:"1",checked:true},b={value:"2",checked:false};
    await check([a],undefined);
    a.checked=false;
    await check([a],[2]);
    await check([a,b],[]);
  }
});

test("清空已有周期起算日明确提交 null",async()=>{
  const {ctx,run,queue,form}=serverEditor();
  ctx.FormData=class extends Map {constructor(){super([["anchor",""]]);}};
  run('tabSettings({id:1,anchor:"2026-10-12",notify_offline:true},()=>true)');
  const pending=form.onsubmit(submitEvent), req=queue.shift();
  assert.deepEqual(JSON.parse(req.options.body),{anchor:null});
  req.reject(Error("stop")); await pending;
});

test("区间统计不因分组在查询途中消失而扩大到全站",async()=>{
  const {run,get,queue}=setup();
  run('GROUP=7;GROUPS=[{name:"A组",id:7,servers:[1]}];openRange();GROUPS=[];GROUP=0');
  queue.shift().resolve({servers:[{id:1,name:"A",rx:100,tx:0},{id:2,name:"B",rx:900,tx:0}],rx:1000,tx:0});
  await nextTurn();
  assert.match(get("#gResult").innerHTML,/分组下行.*?100 B/);
  assert.doesNotMatch(get("#gResult").innerHTML,/data-id="2"/);
});

test("双栈地址过期后详情和搜索都不使用旧兼容地址，旧接口仍可使用",()=>{
  const {run,get}=setup();
  get("#search").value="192.0.2.1";
  run('const s={id:1,ip:"192.0.2.1",ip4:"",ip6:"",cycle:{used:0}};SERVERS=[s];renderCards()');
  assert.doesNotMatch(run("monitorInfo(s)"),/192\.0\.2\.1/);
  assert.doesNotMatch(get("#list").innerHTML,/data-id="1"/);
  run("delete s.ip4;delete s.ip6;renderCards()");
  assert.match(run("monitorInfo(s)"),/192\.0\.2\.1/);
  assert.match(get("#list").innerHTML,/data-id="1"/);
});

test("监控详情不跨缺口填色，孤立点可见，允许 300 秒上报和 7 天大桶",()=>{
  const {run}=setup();
  const chart=(times,range="1h")=>run("lineChart("+JSON.stringify(times.map(ts=>({ts,cpu:10})))+
    ',[["cpu","CPU","red"]],String,{area:true},"'+range+'")');
  const gap=chart([0,1800]);
  assert.doesNotMatch(gap,/opacity="\.12"/);
  assert.equal((gap.match(/h\.1/g)||[]).length,2);
  assert.match(chart([10]),/h\.1/);
  assert.match(chart([0,2520],"7d"),/opacity="\.12"/);
  run("META.idle_interval=300");
  assert.match(chart([0,300]),/opacity="\.12"/);
  assert.match(chart([10,310],"live"),/opacity="\.12"/);
});

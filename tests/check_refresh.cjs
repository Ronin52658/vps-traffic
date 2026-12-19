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
      querySelectorAll(){return [];}, querySelector(){return null;}
    });
    return nodes.get(id);
  };
  const ctx = vm.createContext({
    document:{querySelector:get,querySelectorAll:()=>[],body:get("body")},
    fakeApi:path=>new Promise((resolve,reject)=>queue.push({path,resolve,reject})),
    setTimeout(){},clearTimeout(){},clearInterval(){},
    setInterval(fn,delay){return delay;}
  });
  const run = src=>vm.runInContext(src,ctx);
  run(main.slice(0,main.indexOf('fetch("/api/site")')));
  run('api=fakeApi; META.tz="Asia/Shanghai"; Date.now=()=>Date.parse("2026-12-15T12:00:00+08:00");');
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

test("每日明细应保留最后选中的小时图日期",async()=>{
  const {run,ctx,queue,get} = setup();
  ctx.setTimeout = (fn,ms)=>{if(ms===250) fn();};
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
  const {run,queue,get,query,ctx} = setup();
  ctx.setTimeout = (fn,ms)=>{if(ms===250) fn();};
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

test("网页刷新按设置计时，最快 1 秒，后台暂停",async()=>{
  const {run} = setup();
  run(main.slice(main.indexOf("function startLive()"),main.indexOf('document.addEventListener("visibilitychange"')));
  for (const n of [1,3,120,300]) assert.equal(run("META.interval="+n+";startLive();timer"),n*1000);
  run("let ticking=false, calls=0; refresh=async()=>{calls++}; loadGroups=async()=>{}");
  await run("document.hidden=true; liveTick()");
  assert.equal(run("calls"),0);
  await run("document.hidden=false; liveTick()");
  assert.equal(run("calls"),1);
});

const latency = (seconds,ms) => ({
  start:1796054400-seconds,end:1796054400,bucket:60,
  tasks:[{id:1,name:"test",kind:"icmp",host:"sample.invalid",interval:60,
    stats:{last:ms,last_loss:0,loss:0,jitter:0,error:false},points:[]}]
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

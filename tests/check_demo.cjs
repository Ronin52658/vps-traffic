// 验证演示页的模拟接口与正式面板的分组和历史查询行为，禁止实际网络请求。
const fs = require("node:fs");
const vm = require("node:vm");
const {test} = require("node:test");
const assert = require("node:assert/strict");
const source = fs.readFileSync("demo/mock.js","utf8");
function demo(clock = Date) {
  const window = {fetch(){throw new Error("unexpected network request");}};
  vm.runInNewContext(source, {
    window, document:{addEventListener(){}}, location:{protocol:"file:"},
    URL, Response, Date:clock, setTimeout:fn=>fn(), crypto:require("node:crypto").webcrypto
  });
  return async (path,method="GET",body={},status=200) => {
    const r = await window.fetch("/api/"+path,{method,body:JSON.stringify(body)});
    const data = await r.json();
    assert.equal(r.status,status,JSON.stringify(data).slice(0,120));
    return data;
  };
}
test("演示版全天默认每 3 秒上报，可单独调慢空闲上报", async()=>{
  const api = demo();
  await api("login","POST",{password:"demo"});
  const intervals = async () => {
    const {interval,idle_interval} = await api("meta");
    return [interval,idle_interval];
  };
  assert.deepEqual(await intervals(),[3,3]);
  await api("settings","POST",{idle_interval:60});
  assert.deepEqual(await intervals(),[3,60]);
});
test("演示版新增节点保留所选分组，修改其他字段不清空分组，删除后移出分组", async()=>{
  const api = demo();
  await api("login","POST",{password:"demo"});
  const {id} = await api("servers","POST",{name:"sample",groups:[1]});
  const membership = async()=> (await api("groups")).filter(g=>g.servers.includes(id)).map(g=>g.id);
  assert.deepEqual(await membership(),[1]);
  await api("servers/"+id,"PUT",{name:"sample2"});
  assert.deepEqual(await membership(),[1]);
  await api("servers/"+id,"PUT",{groups:[2]});
  assert.deepEqual(await membership(),[2]);
  await api("servers/"+id,"DELETE");
  assert.deepEqual(await membership(),[]);
});
test("演示版列表与详情显示同一到期日，支持保留、修改、校验和清空", async()=>{
  const api = demo();
  await api("login","POST",{password:"demo"});
  const {id} = await api("servers","POST",{name:"sample",expires_on:"2028-02-29"});
  const path = "servers/"+id;
  const check = async date => {
    assert.equal((await api("servers")).find(s=>s.id===id).expires_on,date);
    assert.equal((await api(path)).expires_on,date);
  };
  await check("2028-02-29");
  await api(path,"PUT",{name:"renewed"});
  await check("2028-02-29");
  await api(path,"PUT",{expires_on:"2029-03-01"});
  for (const expires_on of ["2027-02-29","2026-04-31","20261220","1999-12-31","2201-01-01",null,[]]) {
    await api(path,"PUT",{name:"invalid",expires_on},400);
  }
  await check("2029-03-01");
  assert.equal((await api(path)).name,"renewed");
  await api(path,"PUT",{expires_on:""});
  await check("");
});
test("演示版列表和详情均按所有周期累计双向流量，重置保留总量",async()=>{
  const api = demo();
  await api("login","POST",{password:"demo"});
  // 选择不再自动增加流量的离线节点，避免请求跨秒产生额外用量。
  const node = (await api("servers")).find(s=>s.last_seen && !s.online);
  const path = "servers/"+node.id;
  const cycles = await api(path+"/cycles");
  const total = {rx:0,tx:0};
  for (const c of cycles) { total.rx += c.rx; total.tx += c.tx; }
  assert.ok(total.rx > node.cycle.rx && total.tx > node.cycle.tx);
  assert.deepEqual(node.total,total);
  await api(path+"/reset","POST");
  const reset = await api(path);
  assert.equal(reset.cycle.used,0);
  assert.deepEqual(reset.total,total);
});
test("演示版全部周期覆盖最初的小时明细，手动重置按秒分摊，同秒重试不新增空账单",async()=>{
  const api = demo(class extends Date { static now(){ return Date.parse("2026-12-10T10:00:00+08:00"); } });
  await api("login","POST",{password:"demo"});
  const nodes = await api("servers"), range = await api("range?days=120");
  for (const s of nodes) {
    const row = range.servers.find(r=>r.id===s.id);
    assert.deepEqual(s.total,{rx:row.rx,tx:row.tx},s.name);
  }
  const path = "servers/"+nodes.find(s=>s.reset_type==="manual").id;
  const [current] = await api(path+"/cycles");
  const date = new Date((current.start+8*3600)*1000).toISOString().slice(0,10);
  const hourly = await api(path+"/hourly?date="+date);
  const days = await api(path+"/daily?start="+date+"&end=2026-12-10");
  for (const key of ["rx","tx"]) {
    const sum = rows=>rows.reduce((a,r)=>a+r[key],0);
    const before = sum(hourly.slice(0,14)) + Math.floor(hourly[14][key]*23/60);
    assert.equal(current[key],sum(days)-before);
  }
  await api(path+"/reset","POST");
  const once = await api(path+"/cycles");
  await api(path+"/reset","POST");
  assert.deepEqual(await api(path+"/cycles"),once);
});

test("演示版跨月实时增量按前后秒数分别计入日、小时和周期",async()=>{
  let now = Date.parse("2026-11-30T23:59:57+08:00");
  const api = demo(class extends Date { static now(){ return now; } });
  await api("login","POST",{password:"demo"});
  const before = await api("servers/1");
  now += 6000;
  const after = await api("servers/1");
  const [previous,today] = await api("servers/1/daily?days=2");
  const [hour] = await api("servers/1/hourly?date=2026-12-01");
  const [current,closed] = await api("servers/1/cycles");
  for (const key of ["rx","tx"]) {
    const delta = after.total[key]-before.total[key], first = Math.floor(delta/2);
    assert.ok(first>0);
    assert.equal(previous[key]-before.today[key], first);
    assert.equal(closed[key]-before.cycle[key], first);
    for (const r of [today,hour,current,after.today,after.month]) assert.equal(r[key],delta-first);
  }
});

test("演示版校时回拨时，首页、日柱、小时图和区间汇总均排除未来小时",async()=>{
  let now = Date.parse("2026-12-10T10:30:00+08:00");
  const api = demo(class extends Date { static now(){ return now; } });
  await api("login","POST",{password:"demo"});
  const all = (await api("servers/1")).today;
  now -= 3600000;
  const hours = await api("servers/1/hourly?date=2026-12-10");
  const node = (await api("servers"))[0];
  const [day] = await api("servers/1/daily?days=1");
  const row = (await api("range?days=1")).servers.find(s=>s.id===1);
  for (const key of ["rx","tx"]) {
    assert.equal(hours[10][key],0);
    const sum = hours.reduce((a,h)=>a+h[key],0);
    assert.ok(sum>0 && sum<all[key]);
    for (const r of [day,node.today,row]) assert.equal(r[key],sum);
  }
  now += 3600000;
  assert.deepEqual((await api("servers/1")).today,all);
});

test("演示版六小时监控使用与面板一致的分桶", async()=>{
  const api = demo();
  await api("login","POST",{password:"demo"});
  const {id} = (await api("servers")).find(s=>s.online && s.sys);
  const rows = await api("servers/"+id+"/metrics?range=6h");
  assert.ok(rows.length>1 && rows.length<=241, String(rows.length));
});

test("演示版保存单机通知开关，离线和未上报节点没有实时速率", async()=>{
  const api = demo();
  await api("login","POST",{password:"demo"});
  const {id} = await api("servers","POST",{name:"test",notify_offline:false});
  const path = "servers/"+id;
  const node = await api(path);
  assert.equal(node.notify_offline,false);
  assert.equal(node.rate_rx,null);
  assert.deepEqual(node.total,{rx:0,tx:0});
  await api(path,"PUT",{notify_offline:true});
  assert.equal((await api(path)).notify_offline,true);
  await api(path,"PUT",{notify_offline:false});
  await api(path,"PUT",{name:"test2"});
  assert.equal((await api(path)).notify_offline,false);
  const offline = (await api("servers")).find(s=>s.last_seen && !s.online);
  assert.equal(offline.rate_tx,null);
});

test("演示版首页有网速和延迟曲线，未配置目标或离线时不伪造当前值",async()=>{
  const api = demo();
  await api("login","POST",{password:"demo"});
  const rows = await api("servers");
  const online = rows.find(s=>s.online && s.latency.count>=2);
  assert.ok(online);
  assert.equal(online.rate_history.length,16);
  assert.ok(online.rate_history.every(p=>p.length===2 && p.every(Number.isFinite)));
  const task = online.latency.tasks.find(t=>t.points.length);
  assert.ok(task);
  const last = task.points.at(-1);
  assert.equal(last.length,3);
  assert.deepEqual([task.last,task.last_loss],last.slice(1));
  const offline = rows.find(s=>!s.online);
  assert.deepEqual(offline.rate_history,[]);
  assert.ok(offline.latency.tasks.every(t=>t.last===null && t.last_loss===null));
  await api("latency/server/"+online.id,"PUT",{tasks:[]});
  assert.deepEqual((await api("servers")).find(s=>s.id===online.id).latency,{count:0,tasks:[]});
});

test("演示版新增延迟目标有测量值，未上报节点不生成历史",async()=>{
  const api = demo();
  await api("login","POST",{password:"demo"});
  const {id} = (await api("servers")).find(s=>s.online);
  const fresh = await api("servers","POST",{name:"new"});
  const task = await api("latency","POST",{host:"example.com",kind:"icmp",servers:[id,fresh.id]});
  const read = async sid => (await api("servers/"+sid+"/latency?range=1h")).tasks.find(t=>t.id===task.id);
  const active = await read(id), waiting = await read(fresh.id);
  assert.ok(active.points.length && active.points.every(p=>Number.isFinite(p[1])));
  assert.ok(Number.isFinite(active.stats.last) && Number.isFinite(active.stats.avg));
  assert.deepEqual(waiting.points,[]);
  assert.equal(waiting.stats.loss,null);
  assert.equal(waiting.stats.last,null);
  const pending = (await api("servers")).find(s=>s.id===fresh.id);
  assert.equal(pending.expires_on,"");
  assert.equal(pending.latency.count,1);
  assert.equal(pending.latency.tasks[0].last,null);
  assert.deepEqual(pending.latency.tasks[0].points,[]);
});

test("演示版拒绝空日期、无效日期、未来和保留期外的查询",async()=>{
  const api=demo();
  await api("login","POST",{password:"demo"});
  const now=(await api("meta")).now;
  const day=n=>new Date((now+8*3600+n*86400)*1000).toISOString().slice(0,10);
  for (const path of ["range","servers/1/daily"]) {
    for (const query of ["start=&end=","start="+day(0),"start=2026-02-30&end="+day(0),
                           "start="+day(-401)+"&end="+day(0),"start="+day(0)+"&end="+day(1)])
      await api(path+"?"+query,"GET",{},400);
  }
  for (const d of ["",day(1),day(-401)]) await api("servers/1/hourly?date="+d,"GET",{},400);
  assert.equal((await api("servers/1/daily?start="+day(-2)+"&end="+day(0))).length,3);
});

test("演示版设置校验失败后不改变任何字段",async()=>{
  const api = demo();
  await api("login","POST",{password:"demo"});
  const before = await api("meta");
  await assert.rejects(api("settings","POST",{interval:7,offline_after:2}));
  assert.equal((await api("meta")).interval,before.interval);
  await api("settings","POST",{theme:"light"});
  assert.equal((await api("meta")).theme,"light");
});

// 验证演示页的模拟接口与正式面板的分组和历史查询行为，禁止实际网络请求。
const fs = require("node:fs");
const vm = require("node:vm");
const {test} = require("node:test");
const assert = require("node:assert/strict");
const source = fs.readFileSync("demo/mock.js","utf8");
function demo() {
  const window = {fetch(){throw new Error("unexpected network request");}};
  vm.runInNewContext(source, {
    window, document:{addEventListener(){}}, location:{protocol:"file:"},
    URL, Response, setTimeout:fn=>fn(), crypto:require("node:crypto").webcrypto
  });
  return async (path,method="GET",body={}) => {
    const r = await window.fetch("/api/"+path,{method,body:JSON.stringify(body)});
    const data = await r.json();
    assert.equal(r.status,200,JSON.stringify(data).slice(0,120));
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

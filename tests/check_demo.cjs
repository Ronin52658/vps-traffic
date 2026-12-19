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
test("演示版六小时监控使用与面板一致的分桶", async()=>{
  const api = demo();
  await api("login","POST",{password:"demo"});
  const {id} = (await api("servers")).find(s=>s.online && s.sys);
  const rows = await api("servers/"+id+"/metrics?range=6h");
  assert.ok(rows.length>1 && rows.length<=241, String(rows.length));
});

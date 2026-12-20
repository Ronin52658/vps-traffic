// 在仓库根目录执行 node tests/check_sort.cjs。使用首页脚本和模拟数据，不发网络请求。
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const html = fs.readFileSync("index.html", "utf8");
const main = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)]
  .map(m => m[1]).find(s => s.includes("async function renderDetail()"));

function server(id, name, used, rx, tx, load, online = true) {
  return {
    id, name, online, cycle:{used, rx:used, tx:0}, billing:"sum", quota_gb:0,
    rate_rx:rx, rate_tx:tx, peak_rx:10000 - rx, peak_tx:10000 - tx,
    sys:{load:[load, 50 - load, 60 - load], cpu:90 - load}
  };
}

function dashboard() {
  const nodes = new Map();
  function element(selector) {
    if (!nodes.has(selector)) nodes.set(selector, {
      value:"", dataset:{}, style:{}, classList:{add(){},remove(){},toggle(){},contains(){return false;}},
      querySelector(){return null;}, querySelectorAll(){return [];},
      setAttribute(k,v){this[k] = v;}
    });
    return nodes.get(selector);
  }
  const keys = [...html.matchAll(/<button\b[^>]* data-sort="(\w+)"[^>]*>/g)].map(m => m[1]);
  assert.deepEqual(keys, ["traffic","bandwidth","load"]);
  const buttons = keys.map(key => {
    const b = element(key);
    b.dataset.sort = key;
    return b;
  });
  element("#metricSort").querySelectorAll = () => buttons;
  const requests = [];
  const ctx = vm.createContext({
    document:{querySelector:element, body:element("body"), addEventListener(){}},
    fakeApi:async (path, opts) => {requests.push([path,opts?.method]); return ctx.rows;},
    rows:[
      server(8,"Tokyo A",20,7,2,3),
      server(5,"Osaka",80,99,99,99,false),
      server(9,"Paris",null,99,null,null),
      server(2,"Tokyo B",20,5,5,4),
      server(6,"Tokyo C",30,0,10,2),
      server(1,"Taipei",0,0,0,0)
    ]
  });
  const run = code => vm.runInContext(code,ctx);
  run(main.slice(0,main.indexOf('fetch("/api/site")')));
  run(main.slice(main.indexOf('$("#bandTile").onclick'), main.lastIndexOf("showMain().catch")));
  run("api = fakeApi; loadTrend = renderTiles = renderOrder = () => {}; SERVERS = rows; renderCards()");
  function click(key, active = key) {
    element(key).onclick();
    for (const b of buttons) assert.equal(b["aria-pressed"], String(b.dataset.sort === active));
  }
  function ids() {
    return [...element("#list").innerHTML.matchAll(/data-id="(\d+)"/g)].map(m => +m[1]);
  }
  return {ctx,run,element,click,ids,requests};
}

test("按周期用量、实时双向带宽、1 分钟负载降序，平局稳定，零值在缺测之前", () => {
  const {run,click,ids,requests} = dashboard();
  const custom = [8,5,9,2,6,1];
  assert.deepEqual(ids(),custom);
  for (const [key,expected] of [
    ["traffic",   [5,6,8,2,1,9]],
    ["bandwidth", [2,6,8,1,5,9]],
    ["load",      [2,8,6,1,5,9]]
  ]) {
    click(key);
    assert.deepEqual(ids(),expected);
    assert.deepEqual(Array.from(run("SERVERS"),s => s.id),custom);
    click(key,null);
    assert.deepEqual(ids(),custom);
  }
  assert.deepEqual(requests,[]);
});

test("直接切换指标，分组和搜索后仍按当前指标更新，取消时恢复最新自定义顺序", async () => {
  const {ctx,run,element,click,ids,requests} = dashboard();
  run('GROUPS = [{id:7,name:"亚洲",servers:[8,2,6,5]}]; GROUP = 7');
  click("traffic");
  assert.deepEqual(ids(),[5,6,8,2]);
  click("load");
  assert.deepEqual(ids(),[2,8,6,5]);
  element("#search").value = "tokyo";
  element("#search").oninput();
  assert.deepEqual(ids(),[2,8,6]);
  ctx.rows = [server(6,"Tokyo C",30,0,10,2),server(8,"Tokyo A",20,7,2,9),
    server(3,"Tokyo D",50,5,5,15),server(5,"Osaka",80,1,2,10)];
  await run("refresh(true)");
  assert.deepEqual(ids(),[8,6]);
  click("load",null);
  assert.deepEqual(ids(),[6,8]);
  assert.deepEqual(requests,[["/api/servers",undefined]]);
});

test("排名变化时复用原卡片，旧浏览器移动卡片后恢复焦点且不滚动", async () => {
  const {ctx,run,element,click,ids} = dashboard();
  click("load");
  const list = element("#list"), doc = ctx.document;
  const nodes = ids().map(id => ({
    dataset:{id:String(id)}, parentElement:list,
    isEqualNode(next){assert.equal(this.dataset.id,next.dataset.id); return true;},
    focus(options){assert.equal(options.preventScroll,true); doc.activeElement = this;}
  }));
  list.children = [...nodes];
  doc.activeElement = nodes[1];
  list.insertBefore = (node,before) => {
    if (doc.activeElement === node) doc.activeElement = doc.body;
    list.children.splice(list.children.indexOf(node),1);
    list.children.splice(list.children.indexOf(before),0,node);
  };
  doc.createElement = () => ({set innerHTML(markup) {
    this.content = {children:[...markup.matchAll(/data-id="(\d+)"/g)].map(m => ({dataset:{id:m[1]}}))};
  }});
  ctx.rows[0].sys.load[0] = 10;
  await run("refresh(true)");
  assert.equal(list.children[0],nodes[1]);
  assert.equal(list.children[1],nodes[0]);
  assert.equal(doc.activeElement,nodes[1]);
  assert.notEqual(element("#sync").textContent,"更新失败");
});

test("手机自动刷新时不跟随某台 VPS 的排名滚动", () => {
  const {ctx,run,element,click} = dashboard();
  click("load");
  const scrolls = [];
  ctx.window = {innerWidth:390,innerHeight:810,scrollY:800,scrollBy:(...args)=>scrolls.push(args)};
  const list = element("#list");
  list.getBoundingClientRect = () => ({top:-500});
  let top = 120;
  list.children = [{isConnected:true,dataset:{id:"2"},getBoundingClientRect:()=>({top,bottom:top+260})}];
  ctx.swap = () => {top += 520;};
  run("keepVisibleServer(swap)");
  assert.equal(top,640);
  assert.deepEqual(scrolls,[]);
});

// 在页面绘制前运行正式主题脚本。每次 boot 模拟重新打开同一浏览器中的面板。
const fs = require("node:fs");
const vm = require("node:vm");
const {test} = require("node:test");
const assert = require("node:assert/strict");
const html = fs.readFileSync("index.html", "utf8");
const head = html.split("</head>")[0];
const main = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)]
  .map(m => m[1]).find(s => s.includes("function initSkins()"));
const source = [...head.matchAll(/<script>([\s\S]*?)<\/script>/g)]
  .map(m => m[1]).find(s => s.includes("window.__skin"));
assert.ok(source, "首次绘制前应已应用本机主题");

function boot(storage) {
  const root = {dataset:{}, getAttribute(){return null;}};
  const system = new EventTarget();
  system.matches = false;
  const window = new EventTarget();
  window.matchMedia = () => system;
  const ctx = vm.createContext({
    window, Event, matchMedia:window.matchMedia,
    document:{documentElement:root, querySelector:()=>null},
    localStorage:{
      getItem:key=>storage.get(key) ?? null,
      setItem:(key,value)=>storage.set(key,String(value))
    }
  });
  vm.runInContext(source, ctx);
  function expect(skin, mode) {
    assert.equal(window.__skin.get(), skin);
    assert.equal(root.dataset.skin, skin);
    assert.equal(root.dataset.mode, mode);
  }
  return {expect, system, skin:window.__skin, theme:window.__theme, ctx};
}

test("首次使用保留原版，三套主题立即生效，刷新后恢复且不改动原版明暗偏好", () => {
  const storage = new Map([["vt-theme","system"]]);
  const page = boot(storage);
  page.expect("classic","light");
  for (const [skin,mode] of [["sky","light"],["night","dark"],["sand","light"],["classic","light"]]) {
    page.skin.set(skin);
    page.expect(skin,mode);
    assert.equal(storage.get("vt-theme"),"system");
    assert.equal(page.theme.get(),"system");
    boot(storage).expect(skin,mode);
  }
});

test("站点配置延迟加载不会覆盖本机主题，回到原版后继续跟随系统", () => {
  const page = boot(new Map([["vt-skin","night"]]));
  page.theme.set("light");
  page.expect("night","dark");
  page.theme.set("system");
  page.skin.set("sand");
  page.system.matches = true;
  page.system.dispatchEvent(new Event("change"));
  page.expect("sand","light");
  page.skin.set("classic");
  page.expect("classic","dark");
  page.system.matches = false;
  page.system.dispatchEvent(new Event("change"));
  page.expect("classic","light");
});

test("未知的本机主题值回退到原版，保留原有的夜间默认值", () => {
  for (const saved of ["missing","constructor","__proto__"]) {
    boot(new Map([["vt-skin",saved]])).expect("classic","dark");
  }
});

test("浏览器禁止本地存储时仍可在当前页面切换", () => {
  const blocked = () => { throw new Error("Storage disabled"); };
  const page = boot({get:blocked, set:blocked});
  page.expect("classic","dark");
  page.skin.set("sky");
  page.expect("sky","light");
  page.skin.set("night");
  page.expect("night","dark");
});

// 执行首页的事件绑定与筛选逻辑，避开启动请求及图表绘制。
function dashboard(storage) {
  const {ctx} = boot(storage);
  const run = code => vm.runInContext(code,ctx);
  function element(dataset = {}) {
    const classes = new Set();
    return {
      dataset, value:"", hidden:false, buttons:[],
      classList:{
        toggle(k,on){ if (on) classes.add(k); else classes.delete(k); },
        contains:k=>classes.has(k)
      },
      setAttribute(k,v){this[k] = v;},
      querySelector(){return null;},
      querySelectorAll(){return this.buttons;}
    };
  }
  const nodes = new Map();
  function get(key) {
    if (!nodes.has(key)) nodes.set(key,element());
    return nodes.get(key);
  }
  ctx.document.querySelector = get;
  ctx.document.addEventListener = () => {};
  ctx.requestAnimationFrame = () => 1;
  ctx.Option = class {constructor(label,value){this.value=value;}};
  const picker = get("#skinSelect");
  picker.options = [];
  picker.add = option => picker.options.push(option.value);
  get("#layout").buttons = ["grid","compact"].map(layout=>element({layout}));
  get("#mapMode").buttons = ["globe","dots"].map(map=>element({map}));
  get("#metricSort").buttons = [element({sort:"bandwidth"})];
  get("#period").buttons = [element({hours:"6"})];
  run(main.slice(0,main.indexOf('fetch("/api/site")')));
  run("renderTiles = loadTrend = () => {}");
  run(main.slice(main.indexOf("initSkins();"),main.lastIndexOf("showMain().catch")));
  const choose = key => {
    assert.ok(picker.options.includes(key));
    picker.value = key;
    picker.onchange();
    assert.equal(ctx.document.documentElement.dataset.skin,key);
  };
  function expectLayout(mode) {
    assert.equal(get("#list").classList.contains("compact"),mode==="compact");
    for (const b of get("#layout").buttons) assert.equal(b["aria-pressed"],String(b.dataset.layout===mode));
  }
  return {run,get,choose,expectLayout};
}

test("经典沿用原有列表偏好，三套新主题各自恢复视图，重开页面仍有效", () => {
  const storage = new Map([["vt-layout","compact"]]);
  const page = dashboard(storage);
  page.expectLayout("compact");
  page.choose("sky");
  page.expectLayout("grid");
  page.get("#layout").buttons[1].onclick();
  page.choose("night");
  page.expectLayout("compact");
  page.get("#layout").buttons[0].onclick();
  page.choose("sand");
  page.expectLayout("grid");
  assert.equal(storage.get("vt-layout"),"compact");
  const reloaded = dashboard(storage);
  reloaded.expectLayout("grid");
  reloaded.choose("sky");
  reloaded.expectLayout("compact");
  reloaded.choose("night");
  reloaded.expectLayout("grid");
  reloaded.choose("classic");
  reloaded.expectLayout("compact");
});

test("浏览器禁止存储或只读时，当前页面切换主题仍能恢复刚选的布局", () => {
  const blocked = () => { throw new Error("Storage disabled"); };
  for (const get of [blocked, key=>key==="vt-layout-sky" ? "grid" : null]) {
    const page = dashboard({get,set:blocked});
    page.choose("sky");
    page.expectLayout("grid");
    page.get("#layout").buttons[1].onclick();
    page.expectLayout("compact");
    page.choose("sand");
    page.expectLayout("grid");
    page.choose("sky");
    page.expectLayout("compact");
  }
});

test("切换主题时将移出视口的当前分组居中，经典与夜航分别保留地图选择", () => {
  const {run,get,choose} = dashboard(new Map());
  run("initAtlas()");
  const bar = get("#groupBar");
  const active = {offsetWidth:60,getBoundingClientRect:()=>({left:400-bar.scrollLeft})};
  Object.assign(bar, {clientWidth:200,scrollWidth:600,scrollLeft:0,
    getBoundingClientRect:()=>({left:20}),querySelector:key=>key===".on" ? active : null});
  const [globe,dots] = get("#mapMode").buttons;
  dots.onclick();
  choose("night");
  assert.equal(bar.scrollLeft,310);
  assert.equal(dots["aria-pressed"],"true");
  globe.onclick();
  choose("classic");
  assert.equal(dots["aria-pressed"],"true");
  choose("night");
  assert.equal(globe["aria-pressed"],"true");
  assert.equal(bar.scrollLeft,310);
});

test("切换主题保留概览折叠、分组、搜索、带宽排序和趋势时段，再点同一指标恢复自定义顺序", () => {
  const storage = new Map();
  const {run,get,choose} = dashboard(storage);
  run(`GROUP = 1; GROUPS = [{id:1,name:"亚洲",servers:[1,2,3]}];
    SERVERS = ["东京 A","香港","东京 B","东京 C"].map((name,i)=>({
      id:i+1,name,online:true,cycle:{used:0},billing:"sum",rate_rx:i,rate_tx:10
    }))`);
  get("#search").value = "东京";
  get("#search").oninput();
  const sort = get("#metricSort").buttons[0];
  const ids = () => [...get("#list").innerHTML.matchAll(/data-id="(\d+)"/g)].map(m=>+m[1]);
  sort.onclick();
  get("#period").buttons[0].onclick();
  get("#foldOverview").onclick();
  for (const key of ["night","sky","sand","classic"]) {
    choose(key);
    assert.equal(get("#overview").hidden,true);
    assert.equal(get("#foldOverview")["aria-expanded"],"false");
    assert.equal(get("#search").value,"东京");
    assert.equal(sort["aria-pressed"],"true");
    assert.equal(run("trendHours"),6);
    run("renderCards()");
    assert.deepEqual(ids(),[3,1]);
  }
  sort.onclick();
  assert.deepEqual(ids(),[1,3]);
  const reopened = dashboard(storage);
  assert.equal(reopened.get("#overview").hidden,true);
  reopened.get("#foldOverview").onclick();
  assert.equal(dashboard(storage).get("#overview").hidden,false);
});

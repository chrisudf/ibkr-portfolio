import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createContext, runInContext } from "node:vm";

function page() {
  const nodes = {};
  const el = id => nodes[id] ??= {
    textContent: "", innerHTML: "", classList: { toggle() {} },
    appendChild() {}, addEventListener() {}, querySelectorAll() { return []; }, scrollIntoView() { this.scrolled = true; },
  };
  const pages = ["overview", "review", "research"];
  const views = pages.map(page => ({
    dataset: { page }, contains: n => page === "overview" && [el("expiry-panel"), el("holdings")].includes(n),
    getAttribute: () => page,
  }));
  const nav = pages.map(p => ({ hash: "#" + p,
    setAttribute(k, v) { this[k] = v; }, removeAttribute(k) { delete this[k]; } }));
  const ctx = createContext({
    document: {
      getElementById: el, createElement: () => ({}), addEventListener() {},
      querySelectorAll: selector => selector === ".workspace-view" ? views :
        selector === "#page-nav a" ? nav : [],
    },
    window: { scrollTo() {} }, location: { hash: "" },
    localStorage: { getItem(k) { return this[k]; }, setItem(k, v) { this[k] = v; } },
  });
  for (const name of ["dashboard", "risk", "delta", "f13", "views"]) {
    const path = new URL("../static/js/" + name + ".js", import.meta.url);
    runInContext(readFileSync(path, "utf8"), ctx, { filename: name + ".js" });
  }
  const ref = runInContext("currentDataRef", ctx);
  ref.positionSettings = { symbols: {} };
  ref.riskSettings = { accounts: { A: { label: "A户", kind: "cash" }, C: { label: "<丙>", kind: "cash" } } };
  ctx.renderStaleBanner = () => {};
  // The holdings tables share the overview page but are not under test here,
  // and the stub nodes above cannot carry them.
  ctx.drawn = [];
  for (const name of ["renderTreemap", "renderCorePositions", "renderAllocation", "renderHoldings",
                      "renderOptions", "renderDeltaExposure"]) {
    ctx[name] = () => { ctx.drawn.push(name); };
  }
  ctx.switchPage();
  const load = async body => {
    ctx.fetch = async () => ({ ok: true, json: async () => body });
    await ctx.loadPortfolio();
  };
  return { ctx, ref, el, views, nav, load };
}

function payload() {
  const accounts = {};
  const rows = ["A", "B", "C"].map((id, i) => {
    const total = [1100, 1200, 8000][i];
    const as_of = i === 1 ? "2026-01-02" : "2026-01-03";
    accounts[id] = {
      account: { Account: id }, statement: { Period: as_of },
      nav: { total, stock: 0, cash: total, options: 0, twr: 0 }, stocks: [], options: [],
      nav_history: [{ date: "2025-12-31", total: 1000 }, { date: "2026-01-02", total },
                    ...(i === 1 ? [] : [{ date: as_of, total }])],
      cash_flows: [], performance: { realized_total: 0, by_symbol: {} },
    };
    return { id, label: i === 2 ? "<丙>" : id + "户", kind: "cash" };
  });
  return { accounts, target_settings: { symbols: {} },
    target_progress: {}, risk_settings: { accounts: Object.fromEntries(rows.map(r => [r.id, r])) } };
}

test("总账户合计三户，单户可回看，选择记在本地，名称转义", async () => {
  const { ctx, ref, el, load } = page();
  ctx.localStorage["ibkr.selected"] = "ALL";
  await load(payload());
  assert.equal(ref.selected, "ALL");
  assert.equal(el("kpi-nav").textContent, "$10,300");
  assert.match(el("kpi-nav-label").textContent, /各户最新/);
  assert.match(el("common-nav").textContent, /2026-01-02/);
  assert.match(el("account-switcher").innerHTML, /A户 A.*&lt;丙&gt;/);
  assert.doesNotMatch(el("home-risk").innerHTML, /<丙>/);
});

test("记住的账户已不存在，或只剩一户却记着总账户时，回到第一户；存储被禁用也能打开", async () => {
  for (const remembered of ["GONE", "ALL"]) {
    const { ctx, ref, load } = page();
    ctx.localStorage["ibkr.selected"] = remembered;
    const data = payload();
    delete data.accounts.B; delete data.accounts.C;
    await load(data);
    assert.equal(ref.selected, "A");
  }
  const { ctx, ref, load } = page();
  ctx.localStorage = null;
  await load(payload());
  assert.equal(ref.selected, "A");
});

test("较早发出的响应晚到时不能覆盖较新的数据", async () => {
  const { ctx, el, load } = page();
  let finish;
  ctx.fetch = () => new Promise(done => { finish = done; });
  const stale = ctx.loadPortfolio();
  await load(payload());
  const old = payload(); old.accounts.A.nav.total = 1;
  finish({ ok: true, json: async () => old });
  await stale;
  assert.equal(el("kpi-nav").textContent, "$1,100");
});

test("首次深链待数据加载后定位到期日历，未知路由回到总览，切换页面不改账户", async () => {
  const { ctx, el, nav, views, ref, load } = page();
  ctx.location.hash = "#expiry-panel";
  ctx.switchPage();
  assert.equal(ref.page, "overview");
  assert.equal(el("expiry-panel").scrolled, undefined);
  const data = payload();
  data.accounts.A.options.push({ underlying: "ABC", right: "P", strike: 10, expiry: "15JAN27",
    quantity: -2, multiplier: 10, value: -2, unrealized_pl: 0 });
  data.accounts.A.stocks.push({ symbol: "ABC", close_price: 18, quantity: 1, value: 18, unrealized_pl: 0 });
  await load(data);
  assert.equal(el("expiry-panel").scrolled, true);
  assert.match(el("home-expiry").innerHTML, /\$200/);
  ctx.location.hash = "#review";
  ctx.switchPage();
  assert.equal(ref.page, "review");
  ctx.drawn.length = 0;
  ctx.location.hash = "#holdings";
  ctx.switchPage();
  assert.equal(ref.page, "overview");
  assert.equal(el("holdings").scrolled, true);
  assert.equal(ctx.drawn.length, 6);   // holdings are drawn as part of the overview
  ctx.location.hash = "#unknown";
  ctx.switchPage();
  assert.equal(ref.page, "overview");
  assert.equal(ref.selected, "A");
  assert.equal(views.filter(v => !v.hidden).length, 1);
  assert.equal(nav[0]["aria-current"], "page");
  assert.equal(nav[2]["aria-current"], undefined);
});

test("没有历史不画净值曲线，缺持仓、未识别合约和超线账户不会被正常摘要掩盖", () => {
  const { ctx, el } = page();
  ctx.renderNavPreview({ nav_history: [{ total: 1 }] });
  assert.equal(el("nav-preview").innerHTML, "");
  ctx.updateHomeExpiries([], { data_quality: { positions_complete: false } });
  assert.match(el("home-expiry").innerHTML, /持仓不完整/);
  const weeks = Array.from({ length: 4 }, (_, i) => ({ weekStart: i * 604800000, contracts: 2, putNotional: 20 }));
  ctx.updateHomeExpiries([...weeks, { weekStart: Infinity, contracts: 5 }], {});
  assert.match(el("home-expiry").innerHTML, /5 张到期日未识别.*另有 1/s);
  assert.equal((el("home-expiry").innerHTML.match(/\$20/g) || []).length, 3);
  ctx.updateHomeRisk(["ok", "ok", "ok", "red"].map((level, i) =>
    ({ level, label: "户" + i, brief: "<测试>", profitBrief: "未判", missingTargets: ["<ABC>"] })));
  assert.match(el("home-risk").innerHTML, /户3.*超线.*&lt;ABC&gt;.*户0.*全部 4/s);
  assert.doesNotMatch(el("home-risk").innerHTML, /<测试>|<ABC>/);
});

test("研究页多次渲染只发一次请求，缓存读取失败允许重试", async () => {
  const { ctx, el } = page();
  let calls = 0;
  ctx.fetch = async () => ({ ok: ++calls > 1, json: async () => ({ empty: true }) });
  const [failed] = await Promise.all([ctx.showResearch(), ctx.showResearch()]);
  assert.equal(failed, false);
  assert.equal(calls, 1);
  assert.match(el("f13-note").textContent, /失败/);
  assert.equal(await el("f13-retry").onclick(), true);
  await ctx.showResearch();
  assert.equal(calls, 2);
  assert.match(el("f13-body").innerHTML, /还没有 13F 数据/);
});

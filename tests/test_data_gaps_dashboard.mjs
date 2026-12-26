// KPI, history, weekly recap and upload UI with real dashboard functions.
// No network, user statements, browser packages or external D3 required.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createContext, runInContext } from "node:vm";

function dashboard() {
  const elements = {};
  const el = id => elements[id] ??= {
    textContent: "", innerHTML: "", classList: { toggle() {} },
  };
  const ctx = createContext({
    document: { getElementById: el, addEventListener() {} },
    FormData: Map,
  });
  runInContext(readFileSync(new URL("../static/js/dashboard.js", import.meta.url), "utf8"), ctx);
  // Keep the KPI, weekly and raw NAV renderers, bypass unrelated widgets.
  for (const name of ["renderStaleBanner", "computeExposures", "renderCorePositions",
    "renderAllocation", "renderClusters", "renderHoldings", "renderOptions", "renderExpiries",
    "renderDividends", "renderRankings", "renderSuperinvestors", "renderRiskGate", "renderDeltaExposure"]) {
    ctx[name] = () => {};
  }
  const ref = runInContext("currentDataRef", ctx);
  function render(accounts, selected = "A") {
    ref.allAccounts = accounts;
    ref.selected = selected;
    ctx.renderSelected();
  }
  return { el, ctx, render };
}

function account(complete) {
  return {
    account: { Account: "A" }, statement: { Period: "截至 2026-01-07" },
    data_quality: { flows_complete: complete },
    nav: { total: 7000, cash: 6900, stock: 100, options: 0, twr: 0,
      twr_available: false, money_multiplier: { annualized: 0.07, net_gain: 700, gross_in: 10000, days: 365 } },
    stocks: [{ symbol: "ABC", value: 100, close_price: 100, quantity: 1, unrealized_pl: 0 }],
    options: [], performance: { realized_total: 0, by_symbol: {} },
    nav_history: ["2025-12-31", "2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07"]
      .map((date, i) => ({ date, total: i === 4 ? 7000 : 10000 })),
    cash_flows: complete ? [{ date: "2026-01-07", amount: -3000 }] : [],
    snapshots: [{ date: "2025-12-31", nav: 10000, stocks: {}, perf: {} }],
  };
}

test("缺流水保留原始净值，隐藏派生收益，切户后恢复", () => {
  const { render, el } = dashboard();
  const accounts = { A: account(false), B: account(true) };
  accounts.B.account.Account = "B";
  for (const id of ["A", "ALL"]) {
    render(accounts, id);
    assert.equal(el("kpi-ytd-card").hidden, true);
    assert.match(el("kpi-twr").textContent, /流水不完整/);
    assert.match(el("nav-chart").innerHTML, /polyline/);
    assert.match(el("nav-stats").textContent, /未计算/);
    assert.match(el("weekly-summary").innerHTML, /未剔除出入金/);
    assert.doesNotMatch(el("weekly-summary").innerHTML, /期间收益|扣除出入金/);
    assert.match(el("treemap").textContent, /地图加载失败/);
  }
  render(accounts, "B");
  assert.equal(el("kpi-ytd-card").hidden, false);
  assert.match(el("kpi-twr").textContent, /7.0%/);
  assert.match(el("weekly-summary").innerHTML, /扣除出入金/);
  assert.match(el("nav-stats").innerHTML, /最大回撤/);
});

test("明确提供的 0% TWR 优先于估算，旧版缓存非零 TWR 保持可用", () => {
  const { render, el } = dashboard();
  const a = account(false);
  a.nav.twr_available = true;
  render({ A: a });
  assert.match(el("kpi-twr").textContent, /时间加权收益率 0.00%/);
  delete a.nav.twr_available;
  delete a.data_quality;
  a.nav.twr = 0.01;
  render({ A: a });
  assert.match(el("kpi-twr").textContent, /时间加权收益率 1.00%/);
});

test("同一查询既有保存又有跳过时显示部分成功", () => {
  const { ctx } = dashboard();
  ctx.showToast = (kind, title, detail) => {
    assert.equal(kind, "warn");
    assert.equal(title, "部分成功");
    assert.match(detail, /旧报表/);
  };
  assert.equal(ctx.reportRefreshOutcome({ results: [
    { tag: "test", ok: true, accounts: ["A"], skipped: ["B"], error: "旧报表" },
  ] }), true);
});

test("PDF 确认前不保存，取消不重传，确认附带账号和截止日", async () => {
  const { ctx, el } = dashboard();
  const dialog = el("pdf-review");
  let close, choice = "cancel", uploads = 0;
  dialog.addEventListener = (_, fn) => { close = fn; };
  dialog.showModal = () => {
    el("pdf-account").value = "U1";
    el("pdf-date").value = "2026-11-24";
    dialog.returnValue = choice;
    close();
  };
  ctx.fetch = async (_, { body }) => {
    uploads++;
    if (!body.has("account")) return { ok: false, json: () => ({
      preview: { account: "", as_of: "", nav: 123456.78, stocks: 0, options: 0 },
    }) };
    assert.equal(body.get("account"), "U1");
    assert.equal(body.get("as_of"), "2026-11-24");
    return { ok: true, json: () => ({ accounts: ["U1"] }) };
  };
  assert.equal(await ctx.uploadStatement("demo"), null);
  assert.equal(uploads, 1);
  assert.match(el("pdf-summary").textContent, /123,456.78/);
  choice = "save";
  assert.equal((await ctx.uploadStatement("demo")).accounts[0], "U1");
  assert.equal(uploads, 3);
});

// Exercise the browser scripts together without network or live account data.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createContext, runInContext } from "node:vm";

function page() {
  const elements = {};
  const el = id => elements[id] ??= {
    innerHTML: "", textContent: "", value: "", focus() {},
    addEventListener(type, fn) { this[type] = fn; },
  };
  const ctx = createContext({
    document: { getElementById: el, addEventListener() {}, querySelector: el,
                body: { classList: { add() {}, remove() {} } } },
  });
  for (const name of ["dashboard", "risk", "delta"]) {
    const file = new URL("../static/js/" + name + ".js", import.meta.url);
    runInContext(readFileSync(file, "utf8"), ctx, { filename: name + ".js" });
  }
  const ref = runInContext("currentDataRef", ctx);
  ref.selected = "ALL";
  ref.positionSettings = { symbols: {} };
  ref.profitTargets = { symbols: {} };
  ref.riskSettings = { accounts: {} };
  ctx.showToast = () => {};
  let rows;
  ctx.updateHomeRisk = result => { rows = JSON.parse(JSON.stringify(result)); };
  const render = () => { ctx.renderRiskGate(); return rows; };
  return { ref, ctx, render, el };
}

const A = "U1111111", B = "U2222222";
const acct = (id, extra = {}) => ({
  account: { Account: id }, nav: { total: 120000, cash: 10000 },
  stocks: [], options: [], performance: {}, ...extra,
});
const stock = symbol => ({
  symbol, quantity: 10, close_price: 35, cost_basis: 250, value: 350, unrealized_pl: 100,
});

test("首页只接收所选账户，按止盈行和已触发的目标档计数，空组合清除旧值", () => {
  const { ctx, ref, render, el } = page();
  ref.riskSettings = { accounts: { [A]: { label: "个人", kind: "margin" } } };
  ref.allAccounts = {
    [A]: acct(A, { stocks: [stock("METU"), stock("SOXL")] }),
    [B]: acct(B, { data_quality: { positions_complete: false } }),
  };
  ref.profitTargets = { symbols: { METU: { tiers: [{ price: 30 }, { price: 35 }, { price: 40 }] } } };
  ref.targetProgress = { METU: { state: "active", accounts: {
    [A]: [{ reached: true }, { reached: true }, { reached: false }],
  } } };
  const rows = render();
  assert.deepEqual(rows.map(r => r.id), [A, B]);
  assert.deepEqual(rows[0], {
    id: A, label: "个人 U111**11", level: "ok", brief: "线内",
    profitBrief: "2 档到价 · 1 笔到线", profitCount: 3, profitKnown: true, missingTargets: ["SOXL"],
  });
  assert.ok(el("profit-summary").innerHTML.includes(rows[0].profitBrief));
  assert.equal(rows[1].level, "amber");
  assert.match(rows[1].brief, /持仓风险未判/);
  assert.equal(rows[1].profitKnown, false);
  assert.match(rows[1].profitBrief, /止盈未判/);
  ref.selected = B;
  assert.deepEqual(render().map(r => r.id), [B]);
  ref.allAccounts = {};
  assert.deepEqual(render(), []);
});

test("未取得目标价历史时保留普通止盈，不能写成没有提醒", () => {
  const { ref, render, el } = page();
  ref.allAccounts = { [A]: acct(A, { stocks: [stock("METU")] }) };
  ref.profitTargets = { symbols: { METU: { tiers: [{ price: 30 }] } } };
  for (const progress of [null, { METU: { state: "stale" } }]) {
    ref.targetProgress = progress;
    const [row] = render();
    assert.equal(row.profitKnown, false);
    assert.equal(row.profitCount, 1);
    assert.match(row.profitBrief, /1 笔到线.*目标价未判/);
    assert.ok(el("profit-summary").innerHTML.includes(row.profitBrief));
  }
});

test("规则说明、明细和止盈使用实际阈值", () => {
  const { ref, render, el, ctx } = page();
  ref.allAccounts = { [A]: acct(A), [B]: acct(B, {
    options: [{ underlying: "MSFT", quantity: -1, strike: 150, right: "P", expiry: "15JAN27" }],
  }) };
  ref.riskSettings = {
    accounts: { [A]: { kind: "pm" }, [B]: { kind: "cash" } },
    thresholds: { pm_floor: 150000, pm_warn: 0.075, drawdown_days: 23, drawdown_stop: 0.055,
      drawdown_halt: 0.17, profit_take: 0.145, noncore_assigned_max: 0.105, put_close_warn: 1.75,
      put_close_stop: 2.25, stock_drop_warn: 0.165, put_nav_max: 0.95, cluster_nav_max: 1.4,
      single_put_nav_max: 0.3 },
  };
  assert.equal(render()[0].level, "red");
  for (const value of ["US$150,000", "7.5%", "23 条", "5.5%", "17%", "10.5%", "1.75 倍", "2.25 倍",
                       "16.5%", "0.95 倍", "1.4 倍", "0.3 倍", "BOXX + SGOV"]) {
    assert.ok(el("risk-legend").innerHTML.includes(value), value);
  }
  assert.match(el("risk-table").innerHTML, /10\.5%/);
  assert.match(el("risk-note").textContent, /自定义阈值/);
  assert.match(el("risk-cash").innerHTML, /SGOV/);
  assert.equal(el("profit-threshold").textContent, "14.5%");
  assert.match(el("profit-note").textContent, /14\.5%/);
  ref.riskSettings = { accounts: {} };
  render();
  assert.equal(el("profit-threshold").textContent, "10%");
  assert.doesNotMatch(el("risk-legend").innerHTML, /US\$150,000/);
});

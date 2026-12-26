import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createContext, runInContext } from "node:vm";

// Run the browser scripts together, without booting the page or issuing requests.
// Minimal table/card DOM records only the contents these renderers produce.
function page(accounts, selected, closes = {}, kind = "margin") {
  const elements = {};
  const node = () => ({
    innerHTML: "", appendChild(child) { this.innerHTML += child.innerHTML; },
    closest() { return this; }, querySelectorAll() { return []; },
  });
  const ctx = createContext({ console, document: {
    addEventListener() {}, createElement: node,
    getElementById(id) { return elements[id] ??= node(); },
  } });
  for (const name of ["dashboard", "risk", "delta"]) {
    const url = new URL("../static/js/" + name + ".js", import.meta.url);
    runInContext(readFileSync(url, "utf8"), ctx, { filename: name + ".js" });
  }
  Object.assign(runInContext("currentDataRef", ctx), {
    allAccounts: accounts, selected, underlyingCloses: { closes },
    positionSettings: { symbols: {} }, profitTargets: { symbols: {} },
    riskSettings: { accounts: Object.fromEntries(Object.keys(accounts).map(id => [id, { kind }])) },
  });
  const data = selected === "ALL" ? ctx.mergeAccounts(accounts) : accounts[selected];
  ctx.renderExpiries(data, accounts);
  ctx.renderRiskGate();
  ctx.renderOptions(data.options);
  return {
    html: id => elements[id].innerHTML,
    text: id => elements[id].innerHTML.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim(),
    prices: id => ctx.buildPriceBook(accounts, id),
    delta: () => ctx.computeDeltaView(),
    expiryTs: s => ctx.parseExpiryTs(s),
  };
}

const A = "U1111111", B = "U2222222";
const put = { underlying: "NVDA", strike: 100, quantity: -1, right: "P",
  cost_basis: -100, value: -100, unrealized_pl: 0, expiry: "15JAN27" };
const call = { ...put, quantity: 1, right: "C", cost_basis: 100, value: 100 };
const stock = px => ({ symbol: "NVDA", close_price: px, quantity: 1,
  cost_basis: px, value: px, unrealized_pl: 0 });
const acct = (id, extra = {}) => ({
  account: { Account: id }, nav: { total: 100000, cash: 50000 },
  stocks: [], options: [], performance: {}, ...extra,
});
const history = [100000, 100000, 100000, 100000, 75000]
  .map((total, i) => ({ date: "2026-12-" + (14 + i), total }));

test("跨日同标的：交换账号顺序不改价内判断、LEAP 名义和总账户合约所属", () => {
  const a = acct(A, { statement: { Period: "2026-12-21" }, stocks: [stock(110)], options: [put] });
  const b = acct(B, { statement: { Period: "December 22, 2026" }, stocks: [stock(90)], options: [put, call] });
  for (const accounts of [{ [A]: a, [B]: b }, { [B]: b, [A]: a }]) {
    const single = page(accounts, B);
    assert.match(single.text("expiry-body"), / 1$/);
    assert.match(single.html("risk-table"), /LEAP 名义 \$9,000/);
    const merged = page(accounts, "ALL");
    assert.match(merged.text("expiry-body"), /U111\*\*11 .* U222\*\*22 .* 1$/);
    assert.equal((merged.html("risk-table").match(/LEAP 名义 \$9,000/g) || []).length, 2);
    assert.equal(put._expiryOwner, undefined);
  }
  // A previously selected 总账户 can outlive a second account.
  assert.match(page({ [B]: b }, "ALL").text("expiry-body"), / 1$/);
});

test("正股只共享同日收盘价，缺当日报价不可借另一天的价格", () => {
  const day = "2026-12-21";
  const a = acct(A, { statement: { Period: day }, stocks: [stock(110)] });
  const b = acct(B, { statement: { Period: day }, options: [put] });
  const accounts = { [A]: a, [B]: b };
  const closes = { [day]: { NVDA: { close: 70 } }, "2026-12-22": { NVDA: { close: 90 } } };
  assert.equal(page(accounts, B, closes).prices(B).NVDA, 110);
  b.statement.Period = "2026-12-22";
  assert.equal(page(accounts, B, closes).prices(B).NVDA, 90);
  b.statement.Period = "2026-12-23";
  assert.match(page(accounts, B, closes).text("expiry-body"), /价\? 1/);
  a.statement.Period = b.statement.Period = "";
  const undated = page(accounts, B, closes);
  assert.match(undated.text("expiry-body"), /价\? 1/);
  assert.equal(undated.delta().book.totals.unpriced, 1);
});

test("方向未知不能猜成 PUT，展开和收起都提示未判，已知超线仍标红", () => {
  const bad = { ...put, right: "", strike: 0, quantity: -2 };
  const a = acct(A, { options: [bad] });
  const p = page({ [A]: a }, A);
  assert.match(p.text("options-body"), /方向未识别/);
  assert.doesNotMatch(p.text("options-body"), /PUT|CALL|看多|看空|看跌|看涨/);
  for (const id of ["risk-verdict", "risk-summary"]) {
    assert.match(p.text(id), /2 张卖出合约未判/);
    assert.doesNotMatch(p.text(id), /线内|✓/);
  }
  const partial = { ...a, data_quality: { positions_complete: false } };
  assert.match(page({ [A]: partial }, A).text("risk-summary"), /2 张卖出合约未判/);
  a.options.push({ ...put, quantity: -15 });
  const r = page({ [A]: a }, A);
  for (const id of ["risk-verdict", "risk-summary"]) {
    assert.match(r.text(id), /⛔/);
    assert.match(r.text(id), /超线/);
    assert.match(r.text(id), /2 张卖出合约未判/);
  }
});

test("缺流水不触发回撤断路器，总账户也不以缺失流水判回撤", () => {
  const a = acct(A, { nav_history: history, data_quality: { flows_complete: false } });
  const b = acct(B, { nav_history: history.map(h => ({ ...h, total: 10000 })) });
  const p = page({ [A]: a, [B]: b }, "ALL");
  for (const id of ["risk-verdict", "risk-summary"]) {
    assert.match(p.text(id), /缺少出入金流水，回撤未判/);
    assert.doesNotMatch(p.text(id), /只减不加/);
  }
  assert.equal((p.text("risk-table").match(/未判/g) || []).length, 2);
  delete a.data_quality;
  assert.match(page({ [A]: a }, A).text("risk-summary"), /只减不加/);
});

test("持仓与净值缺失时只停对应判断，独立回撤和止损仍报警", () => {
  const a = acct(A, { options: [{ ...put, quantity: -15, value: -300 }],
    nav_history: history, data_quality: { positions_complete: false } });
  const p = page({ [A]: a }, A, {}, "cash");
  assert.match(p.text("risk-summary"), /只减不加.*持仓风险未判/);
  assert.doesNotMatch(p.text("risk-summary"), /超线|止损/);
  assert.match(p.text("risk-cash"), /到期周未判/);
  assert.match(p.text("profit-summary"), /止盈未判/);
  a.data_quality = { nav_present: false };
  const r = page({ [A]: a }, A, {}, "cash");
  assert.match(r.text("risk-summary"), /止损.*净值相关规则未判/);
  assert.doesNotMatch(r.text("risk-summary"), /超线|只减不加|现金不够/);
  a.data_quality = { nav_present: true };
  a.nav_history = history.slice(0, 2);
  assert.match(page({ [A]: a }, A).text("risk-summary"), /净值历史不足，回撤未判/);
});

test("不存在的到期日算未识别，不顺延到下个月", () => {
  const p = page({ [A]: acct(A) }, A);
  assert.equal(p.expiryTs("31FEB27"), null);
  assert.equal(p.expiryTs("26FEB27"), Date.UTC(2027, 1, 26));
});

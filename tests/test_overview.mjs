import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createContext, runInContext } from "node:vm";

function runtime() {
  const elems = {};
  const classes = new Set();
  function node() {
    return {
      dataset: {}, textContent: "", innerHTML: "",
      classList: { add: name => classes.add(name), remove: name => classes.delete(name) },
      before: el => { elems[el.id] = el; }, remove() { delete elems[this.id]; },
      querySelector() { return null; }, querySelectorAll() { return []; },
    };
  }
  const element = key => elems[key] ??= node();
  const ctx = createContext({
    console: { warn() {} },
    document: {
      getElementById: key => key.endsWith("-failure") ? elems[key] : element(key),
      createElement: node, addEventListener() {}, querySelectorAll() { return []; },
    },
  });
  for (const script of ["dashboard", "risk", "delta", "views"]) {
    const src = readFileSync(new URL("../static/js/" + script + ".js", import.meta.url), "utf8");
    runInContext(src, ctx, { filename: script });
  }
  return { ref: runInContext("currentDataRef", ctx), ctx, element, classes, elems };
}

const book = (day, total, history) => ({
  statement: { Period: day }, nav: { total },
  nav_history: history.map(([date, total]) => ({ date, total })),
});

test("异日报表只用各户真实同日观测值，明确列出各户仓位日期，不沿用前一日报价", () => {
  const { ref, ctx, element } = runtime();
  const a = book("2026-11-24", 120, [["2026-11-21", 95], ["2026-11-24", 120]]);
  const b = book("2026-11-23", 200, [["2026-11-21", 190], ["2026-11-23", 200]]);
  ref.selected = "ALL";
  ref.allAccounts = { A: a, B: b };
  element("kpi-twr").hidden = element("kpi-ytd-card").hidden = true;
  ctx.renderValuation({});
  assert.match(element("common-nav").textContent, /2026-11-21.*\$285/);
  assert.match(element("kpi-nav-label").textContent, /最新净值合计/);
  assert.match(element("valuation-details").innerHTML, /11-24.*11-23/);
  b.nav_history = [];
  ctx.renderValuation({});
  assert.match(element("common-nav").textContent, /没有可比/);
  ref.selected = "A";
  ctx.renderValuation(a);
  assert.equal(element("common-nav").hidden, true);
  assert.doesNotMatch(element("valuation-details").innerHTML, /11-23/);
});

const put = expiry => ({ underlying: "ABC", strike: 60, quantity: -2, multiplier: 50, right: "P", expiry });
test("现金一万、连续两周各六千，只报第二周累计缺两千，不共享其他户现金", () => {
  const { ctx, element } = runtime();
  const weeks = ctx.riskCashWeeks([put("15JAN27"), put("22JAN27")], {}, 0, 10000);
  const warning = ctx.cashGapSummary(weeks, 10000);
  assert.match(warning, /继续持有.*2027-01-18.*累计缺 \$2,000/);
  assert.doesNotMatch(warning, /当周缺/);
  const cell = { dataset: { week: String(weeks[1].weekStart) } };
  ctx.document.querySelectorAll = () => [cell];
  ctx.updateCoverage([
    { label: "A", kind: "cash", cashLike: 10000, cashWeeks: weeks },
    { label: "B", kind: "cash", cashLike: 90000, cashWeeks: [] },
  ]);
  assert.match(element("home-coverage").innerHTML, /A.*2,000/);
  assert.doesNotMatch(element("home-coverage").innerHTML, /B/);
  assert.match(cell.innerHTML, /累计 \$12,000.*缺 \$2,000/);
  ctx.updateCoverage([]);
  assert.equal(element("home-coverage").innerHTML, "");
  assert.equal(cell.hidden, true);
});

test("当周超限与累计缺口独立，非法日历日期不能滚入下月", () => {
  const { ctx } = runtime();
  assert.equal(ctx.parseExpiryTs("31FEB27"), null);
  assert.equal(ctx.parseExpiryTs("29FEB28"), Date.UTC(2028, 1, 29));
  const weeks = ctx.riskCashWeeks([put("15JAN27"), put("31FEB27")], {}, 0, 5000);
  const warning = ctx.cashGapSummary(weeks, 5000);
  assert.match(warning, /当周缺 \$1,000.*顺序未判/);
  assert.doesNotMatch(warning, /7,000/);
  assert.match(ctx.cashGapSummary(null, 0), /未判/);
});

test("地图绘制异常只隐藏该面板并提示，其他表可更新，恢复后消除提示", () => {
  const { ctx, element, classes, elems } = runtime();
  ctx.drawPanel("map-panel", () => { throw new Error("no chart"); });
  assert.ok(classes.has("panel-failed"));
  assert.match(elems["map-panel-failure"].textContent, /暂时无法显示/);
  ctx.drawPanel("stocks-panel", () => { element("holdings-body").textContent = "AAA"; });
  assert.equal(element("holdings-body").textContent, "AAA");
  ctx.drawPanel("map-panel", () => {});
  assert.equal(elems["map-panel-failure"], undefined);
});

test("风险计算异常清除旧账户的结论和现金提示，避免残留安全结论", () => {
  const { ctx, element } = runtime();
  element("home-risk").textContent = "线内";
  ctx.drawPanel("risk-panel", () => { throw new Error("bad data"); });
  assert.match(element("home-risk").textContent, /未判/);
  assert.equal(element("profit-panel").hidden, true);
  assert.match(element("home-coverage").textContent, /未判/);
});

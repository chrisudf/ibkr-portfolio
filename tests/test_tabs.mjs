import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createContext, runInContext } from "node:vm";

const read = p => readFileSync(new URL("../" + p, import.meta.url), "utf8");

test("分红、盈亏 Top、13F 在第二个 tab，其余面板都留在总览", () => {
  const html = read("templates/dashboard.html");
  const [main, extra] = html.split('id="tab-main"')[1].split('id="tab-extra"');
  const titles = part => [...part.split("</main>")[0].matchAll(/<h2[^>]*>([^<]+)<\/h2>/g)].map(m => m[1].trim());
  assert.deepEqual(titles(extra), ["分红收入", "盈亏 Top 标的", "13F 对照"]);
  for (const id of ["risk", "profit", "nav-history", "weekly", "delta", "core", "options", "expiry"]) {
    assert.ok(main.includes(`id="${id}-panel"`), id);
  }
  assert.ok(main.includes('class="kpi-grid"') && main.includes('id="treemap"'));
});

test("回到总览时重画：在另一个 tab 换过账户，地图宽度当时是 0", () => {
  const nodes = {};
  const button = tab => ({ dataset: { tab }, on: null, classList: { toggle(_, on) { this.on = on; } }, setAttribute() {} });
  const buttons = [button("main"), button("extra")];
  const ctx = createContext({ document: {
    getElementById: id => nodes[id] ??= {}, addEventListener() {}, querySelectorAll: () => buttons } });
  runInContext(read("static/js/dashboard.js"), ctx);
  let drawn = 0;
  ctx.renderSelected = () => { drawn++; };
  runInContext("currentDataRef", ctx).data = {};
  ctx.showTab("extra");
  assert.deepEqual([nodes["tab-main"].hidden, nodes["tab-extra"].hidden, drawn], [true, false, 0]);
  assert.deepEqual(buttons.map(b => b.classList.on), [false, true]);
  ctx.showTab("main");
  assert.deepEqual([nodes["tab-main"].hidden, nodes["tab-extra"].hidden, drawn], [false, true, 1]);
});

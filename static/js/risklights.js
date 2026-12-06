/* Risk lights for the names held — GET /api/risk/lights (parser/risk_lights.py).
 *
 * Three lights per name, in this order: 回撤 (15% under the 52-week high
 * close), 趋势 (under the 200-day average), 大盘 (VIX > 25 or VIX/VIX3M ≥ 1).
 * ● lit, ○ off, · not enough data (not counted). 0 lit 正常, 1 留意, 2+ 降敞口.
 * Market facts, not per account: the table is the same on every account tab.
 * Deferred after dashboard.js, whose helpers ($, esc) it uses.
 */
const RISK_LIGHTS_EVERY_MS = 30 * 60 * 1000;
const RISK_LIGHT_TONE = { normal: "muted", watch: "amber", reduce: "down" };

const riskLightDot = (on) => (on ? "●" : on === null || on === undefined ? "·" : "○");
const riskLightPct = (v) => (v == null ? "—" : `${v > 0 ? "+" : ""}${v.toFixed(1)}%`);

function renderRiskLights(d) {
  const el = $("risk-lights");
  if (!el) return;
  const rows = (d && d.rows) || [];
  el.hidden = !rows.length && !((d && d.notes) || []).length;
  if (el.hidden) return;
  const m = d.market || {};
  const vix = m.vix
    ? `VIX ${m.vix.vix} · VIX/VIX3M ${m.vix.ratio}` : "VIX 没取到";
  const marketTxt = m.on ? "<b class=\"down\">亮</b>" : m.on === false ? "灭" : "数据不够";
  const body = rows.map(r => `<tr>
      <td><b>${esc(r.symbol)}</b></td>
      <td class="num ${RISK_LIGHT_TONE[r.level] || ""}"><b>${riskLightDot(r.dd52)}${riskLightDot(r.below200)}${riskLightDot(r.market)} ${esc(r.label)}</b></td>
      <td class="num${r.dd52 ? " down" : ""}">${riskLightPct(r.from_52w_high_pct)}</td>
      <td class="num${r.below200 ? " down" : ""}">${riskLightPct(r.vs_sma200_pct)}</td>
      <td class="num muted">${esc(r.as_of || "")}</td>
    </tr>`).join("");
  const notes = (d.notes || []).map(n => `<div class="muted">${esc(n)}</div>`).join("");
  el.innerHTML = `<h3>风险灯 <span class="muted">回撤 / 趋势 / 大盘 · 大盘灯 ${marketTxt}（${esc(vix)}）</span></h3>
    ${rows.length ? `<div class="table-wrap"><table class="holdings">
      <thead><tr><th>标的</th><th class="num">灯</th><th class="num">距 52 周高</th>
        <th class="num">距 200 日线</th><th class="num">日线</th></tr></thead>
      <tbody>${body}</tbody></table></div>` : ""}
    ${notes}
    <div class="muted">● 亮 ○ 灭 · 数据不够（不计数）。亮 1 盏留意，2 盏以上考虑降杠杆 / 卖 put 走远一点。
      2012–2026 回测：之后 20 个交易日跌超 10% 的概率 0/1/2/3 盏 = 14%/23%/29%/37%，平均收益不更低——说的是风险变大、不是要跌，而且是跌了之后才亮，不是清仓或做空的信号。</div>`;
}

function loadRiskLights() {
  fetch("/api/risk/lights")
    .then(r => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))))
    .then(renderRiskLights)
    .catch(exc => renderRiskLights({ rows: [], notes: [`风险灯没取到：${exc.message || exc}`] }));
}

// The first load and every reload after an upload or sync come from
// dashboard.js loadPortfolio(); this only keeps an open page current.
setInterval(loadRiskLights, RISK_LIGHTS_EVERY_MS);

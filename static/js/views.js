// Hash routes keep the page shareable without putting account IDs in URLs.
let pendingPanel = null;
function scrollToPendingPanel() {
  if (!pendingPanel || !currentDataRef.data) return;
  const panel = pendingPanel;
  pendingPanel = null;
  if (!panel.hidden) panel.scrollIntoView({ block: "start" });
  else window.scrollTo(0, 0);
}

function switchPage() {
  const key = location.hash.slice(1);
  const views = [...document.querySelectorAll(".workspace-view")];
  // A hash names a page, or something inside one (#holdings, #expiry-panel).
  const target = key ? $(key) : null;
  const named = views.find(v => v.dataset.page === key);
  const holder = !named && target ? views.find(v => v.contains(target)) : null;
  const view = named || holder || views[0];
  const panel = holder ? target : null;
  const page = view.dataset.page;
  views.forEach(v => { v.hidden = v !== view; });
  document.querySelectorAll("#page-nav a").forEach(a => {
    if (a.hash === "#" + page) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
  document.title = view.getAttribute("aria-label") + " · IBKR Portfolio";
  pendingPanel = panel;
  const changed = page !== currentDataRef.page;
  currentDataRef.page = page;
  if (changed && mapState === "error") mapState = "idle";
  if (changed && currentDataRef.data) renderSelected();
  if (panel) scrollToPendingPanel();
  else window.scrollTo(0, 0);
}

function updateJumpLinks() {
  document.querySelectorAll(".jump-links a").forEach(a => {
    a.hidden = $(a.hash.slice(1)).hidden;
  });
}

function renderLoadError(message) {
  $("account-line").textContent = "读取面板失败";
  showToast("error", "读取面板失败", message, 10000);
}

// Actual funded NAV observations, including deposits. This is never labelled
// as a return. Merged accounts already stop at their common last date.
function renderNavPreview(data) {
  const el = $("nav-preview");
  const pts = fundedSeries(data.nav_history).slice(-30);
  if (pts.length < 2) {
    el.textContent = "查看复盘 →";
    return;
  }
  const values = pts.map(p => p.total);
  const low = Math.min(...values), span = Math.max(...values) - low;
  const line = values.map((v, i) => {
    const y = span ? 45 - (v - low) / span * 40 : 25;
    return `${(i * 200 / (pts.length - 1)).toFixed(1)},${y.toFixed(1)}`;
  }).join(" ");
  const start = pts[0].date, end = pts.at(-1).date;
  const range = start.slice(0, 4) === end.slice(0, 4)
    ? start.slice(5) + " – " + end.slice(5) : start + " – " + end;
  el.innerHTML = `<svg viewBox="0 0 200 50" preserveAspectRatio="none" aria-hidden="true">
    <defs><linearGradient id="nav-fill" x2="0" y2="1">
    <stop stop-color="currentColor" stop-opacity=".28"/><stop offset="1" stop-color="currentColor" stop-opacity="0"/>
    </linearGradient></defs>
    <polygon points="0,50 ${line} 200,50" fill="url(#nav-fill)"/>
    <polyline points="${line}" vector-effect="non-scaling-stroke" stroke="currentColor" stroke-width="2" fill="none"/>
    </svg><span>净值 · ${esc(range)} →</span>`;
}

// A genuine common date must have a value in every account. Never carry a
// stale price forward here (the curve interpolates non-reporting days).
function lastSharedNav(accounts) {
  const histories = accounts.map(account => new Map(fundedSeries(account.nav_history)
    .filter(p => /^\d{4}-\d\d-\d\d$/.test(p.date)).map(p => [p.date, p.total])));
  if (!histories.length) return null;
  const date = [...histories[0].keys()].sort().reverse().find(key => histories.every(h => h.has(key)));
  return date ? { date, total: histories.reduce((sum, h) => sum + h.get(date), 0) } : null;
}

function renderValuation(data) {
  const ref = currentDataRef;
  const ids = ref.selected === "ALL" ? Object.keys(ref.allAccounts) : [ref.selected];
  const accounts = ids.map(id => ref.allAccounts[id]);
  const dates = ids.map((id, i) => deltaAsOf(accounts[i]));
  const mixed = ids.length > 1 && (dates.some(d => !d) || new Set(dates).size > 1);
  const common = mixed ? lastSharedNav(accounts) : null;
  const note = $("common-nav");
  $("kpi-nav-label").textContent = mixed ? "各户最新净值合计" : "总净值";
  note.hidden = !mixed;
  note.textContent = !mixed ? "" : common
    ? `共同日 ${common.date} · ${fmtMoney(common.total)}` : "没有可比的同日净值";
  const lines = accounts.map((a, i) => {
    const period = a.statement?.Period;
    return `<li>${esc(displayOwner(ids[i]))} · 持仓截至 ${esc(dates[i] || "未知")} · 净值 ${Number.isFinite(a.nav.total) ? fmtMoney(a.nav.total) : "未提供"}${period ? " · " + esc(period) : ""}</li>`;
  });
  const explanation = [];
  if (mixed) explanation.push("上方合计与持仓使用各户最新报表。共同日只合计各户均有记录的净值，不推算当日持仓。合并曲线截到各户都已覆盖的日期，期间缺日沿用最近记录。");
  if (!$("kpi-twr").hidden) {
    const twr = data.nav.twr_available ?? !!data.nav.twr;
    explanation.push(twr ? "时间加权收益率来自 IBKR 报表。" :
      data.data_quality?.flows_complete === false ? "缺少完整出入金记录，暂停估算收益率。" :
      "近似年化以期间净收益除以投入金额后按天数折算，合计采用最长期间。");
  }
  if (!$("kpi-ytd-card").hidden) explanation.push("今年盈亏扣除净入金。百分比用修正迪茨法，按每笔出入金的剩余持有时间加权。"
    + $("kpi-ytd-card").title);
  $("valuation-details").innerHTML = `<ul>${lines.join("")}</ul>`
    + explanation.map(line => `<p>${esc(line)}</p>`).join("");
}

// These are the same per-account cash weeks judged by risk.js. Never pool cash
// across accounts or use an undated leg to predict the first deficit date.
function cashGapSummary(weeks, cash) {
  if (!weeks || !Number.isFinite(cash)) return "现金覆盖未判";
  const dated = weeks.filter(w => Number.isFinite(w.weekStart));
  const weekly = dated.find(w => w.over);
  const running = dated.find(w => w.cumOver);
  const monday = w => new Date(w.weekStart).toISOString().slice(0, 10);
  const parts = [];
  if (weekly) parts.push(`${monday(weekly)} 当周缺 ${fmtMoney(weekly.putNotional - cash, 2)}`);
  if (running && (!weekly || running.weekStart !== weekly.weekStart || running.cum !== weekly.putNotional)) {
    parts.push(`若接货后继续持有，${monday(running)} 当周首次累计缺 ${fmtMoney(running.cum - cash, 2)}`);
  }
  if (weeks.length > dated.length) parts.push("部分到期日未识别，累计顺序未判");
  return parts.join(" · ");
}

function renderCoverageLink(c) {
  const gap = cashGapSummary(c.weeks, c.book.cashLike);
  return `<a class="text-link" href="#expiry-panel">${esc(gap || "查看逐周覆盖")} →</a>`;
}

function updateCoverage(rows) {
  const cash = rows.filter(r => r.kind === "cash");
  $("home-coverage").innerHTML = cash.map(r => {
    const gap = cashGapSummary(r.cashWeeks, r.cashLike);
    return gap ? `<p class="amber">${esc(r.label)} · ${esc(gap)}</p>` : "";
  }).join("");
  $("coverage-heading").hidden = !cash.length;
  document.querySelectorAll(".week-coverage").forEach(cell => {
    cell.hidden = !cash.length;
    const week = Number(cell.dataset.week);
    cell.innerHTML = cash.map(r => {
      const w = r.cashWeeks?.find(item => item.weekStart === week);
      if (!w) return r.cashWeeks ? "" : `<div>${esc(r.label)} · 未判</div>`;
      const value = (amount, ratio) => fmtMoney(amount) + (ratio == null ? "" : " / " + fmtPct(ratio, 1));
      const deficit = amount => amount > r.cashLike ? " · 缺 " + fmtMoney(amount - r.cashLike, 2) : "";
      return `<div class="coverage-entry"><b>${esc(r.label)}</b> · 可用 ${fmtMoney(r.cashLike)}
        <div class="${w.over ? "down" : ""}">当周 ${value(w.putNotional, w.ratio)}${deficit(w.putNotional)}</div>
        ${Number.isFinite(week) ? `<div class="${w.cumOver ? "amber" : ""}">累计 ${value(w.cum, w.cumRatio)}${deficit(w.cum)}</div>` : "累计顺序未判"}</div>`;
    }).join("") || "—";
  });
}


function updateHomeRisk(rows, extras = []) {
  rows = rows.map((r,i) => ({ ...r, ...extras[i] }));
  updateCoverage(rows);
  const levels = { red: "超线", amber: "关注", ok: "线内" };
  const priority = { red: 0, amber: 1, ok: 2 };
  const sorted = [...rows].sort((a, b) => priority[a.level] - priority[b.level]);
  const body = sorted.slice(0, 3).map(r => {
    const partial = r.level === "ok" && (!r.kind || !currentDataRef.positionSettings ||
      currentDataRef.positionSettings.read_error);
    const gaps = r.missingTargets?.length ? " · 缺目标价 " + r.missingTargets.join("、") : "";
    return `<div class="risk-item"><strong>${esc(r.label)}</strong>
      <span class="verdict-mark ${partial ? "amber" : r.level}">${partial ? "已判项线内" : levels[r.level]}</span>
      ${r.brief === "线内" ? "" : `<p>${esc(r.brief)}</p>`}<a class="text-link" href="#profit-panel">止盈 · ${esc(r.profitBrief + gaps)} →</a></div>`;
  }).join("");
  const settings = currentDataRef.positionSettings;
  const note = !settings || settings.read_error
    ? '<p class="amber">尚未读取核心持仓规则，非核心线未判</p>' : "";
  $("home-risk").innerHTML = note + body + (rows.length > 3
    ? `<a class="text-link" href="#risk">查看全部 ${rows.length} 个账户 →</a>` : "");
}

function updateHomeExpiries(weeks, data) {
  const el = $("home-expiry");
  $("expiry-link").hidden = !weeks.length;
  const incomplete = data.data_quality?.positions_complete === false;
  const warning = incomplete ? '<p class="amber">持仓不完整，到期数据可能有缺漏</p>' : "";
  if (!weeks.length) {
    el.innerHTML = warning || '<p class="muted">当前没有卖方合约</p>';
    return;
  }
  const unknown = weeks.find(w => !Number.isFinite(w.weekStart));
  const dated = weeks.filter(w => Number.isFinite(w.weekStart));
  const shown = dated.slice(0, 3);
  el.innerHTML = warning + (shown.length ? `<div class="expiry-line muted"><span>周一开始</span><span>卖方张数</span><span>卖 Put 名义</span></div>` : "")
    + shown.map(w => `<div class="expiry-line">
      <span>${new Date(w.weekStart).toISOString().slice(0, 10)}</span>
      <span>${w.contracts} 张</span><strong>${w.putNotional ? fmtMoney(w.putNotional) : "—"}</strong>
      </div>`).join("")
    + (unknown ? `<p class="amber">${unknown.contracts} 张到期日未识别</p>` : "")
    + (dated.length > 3 ? `<span class="muted">另有 ${dated.length - 3} 个到期周</span>` : "");
}

// Only the map depends on D3. Load the pinned local copy on first use.
let mapState = "idle";
function requestMapLibrary() {
  if (mapState !== "idle") return mapState === "loading";
  mapState = "loading";
  const script = document.createElement("script");
  script.src = "/static/vendor/d3-7.9.0.min.js";
  script.onload = script.onerror = () => {
    mapState = typeof d3 === "undefined" ? "error" : "ready";
    script.remove();
    redrawVisibleMap();
  };
  document.head.appendChild(script);
  return true;
}

function redrawVisibleMap() {
  if (currentDataRef.page === "overview" && currentDataRef.data) {
    drawPanel("map-panel", () => renderTreemap(currentDataRef.data.stocks.filter(s => !CASH_EQUIVALENTS.has(s.symbol))));
  }
}

document.addEventListener("DOMContentLoaded", () => {
  window.addEventListener("hashchange", switchPage);
  switchPage();
  if (typeof ResizeObserver !== "undefined") {
    new ResizeObserver(([entry]) => {
      if (entry.contentRect.width) redrawVisibleMap();
    }).observe($("treemap"));
  }
});

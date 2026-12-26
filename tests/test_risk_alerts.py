"""parser/risk_alerts.py — the server-side port of the risk gate.

The test that matters is the parity one: risk.js (run in node, extracted the
way tests/test_risk_gate.mjs extracts it) and the Python port judge the same
randomized books, and every field of the verdict must agree. The two are
separate implementations of one set of rules; this is what keeps a rule
changed on the page from going stale in the notifications, and the other way
round. Skipped without node — run it before merging a change to either side.

Account ids are fake (U1111111 / U2222222): the repo is public.
"""
import json
import random
import shutil
import subprocess
from pathlib import Path

import pytest

import app as app_module
from parser import risk_alerts as ra

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")
A, B = "U1111111", "U2222222"

HARNESS = r"""
import { readFileSync } from "node:fs";
const root = process.argv[2];
const dash = readFileSync(root + "/static/js/dashboard.js", "utf8");
const risk = readFileSync(root + "/static/js/risk.js", "utf8");
function extract(src, name) {
  const m = src.match(new RegExp(`^function ${name}\\s*\\([^)]*\\)\\s*\\{[\\s\\S]*?\\n\\}`, "m"));
  if (!m) throw new Error(`cannot extract function ${name}`);
  return m[0];
}
function extractConst(src, re, what) {
  const m = src.match(re);
  if (!m) throw new Error(`cannot extract ${what}`);
  return m[0];
}
const consts = [
  extractConst(dash, /const fmtPct = [^;]+;/, "fmtPct"),
  extractConst(dash, /const CASH_EQUIVALENTS = [^;]+;/, "CASH_EQUIVALENTS"),
  extractConst(dash, /const CONTRACT_MULTIPLIER = [^;]+;/, "CONTRACT_MULTIPLIER"),
  extractConst(dash, /const MARK_ITM_RATIO = [^;]+;/, "MARK_ITM_RATIO"),
  extractConst(dash, /const FUNDED_MIN_RATIO = [^;]+;/, "FUNDED_MIN_RATIO"),
  extractConst(dash, /const _EXPIRY_MON = \{[\s\S]*?\};/, "_EXPIRY_MON"),
  extractConst(dash, /const DAY_MS = [^;]+;/, "DAY_MS"),
  extractConst(risk, /const RISK_DEFAULTS = \{[\s\S]*?\n\};/, "RISK_DEFAULTS"),
  extractConst(risk, /const RISK_CLUSTER = \[[\s\S]*?\];/, "RISK_CLUSTER"),
  extractConst(risk, /const RISK_WATCH = [^;]+;/, "RISK_WATCH"),
  extractConst(risk, /const RISK_EPS = [^;]+;/, "RISK_EPS"),
].join("\n");
const DASH = ["maskAccountId", "parseExpiryTs", "groupExpiries", "fundedSeries", "navStats",
              "stockMarks", "buildPriceBook", "fetchedCloses"];
const RISK = ["riskConfig", "riskNav", "riskBook", "riskJudge", "riskPmBuffer", "riskDrawdown",
              "riskBreaker", "riskCashWeeks", "riskUnderwater", "riskVerdict", "riskBrief",
              "riskContract"];
const R = new Function("currentDataRef", consts + "\n"
  + DASH.map(n => extract(dash, n)).join("\n") + "\n"
  + RISK.map(n => extract(risk, n)).join("\n") + "\n"
  + "return { RISK_DEFAULTS, RISK_CLUSTER, RISK_WATCH, " + [...DASH, ...RISK].join(", ") + " };");

const cases = JSON.parse(readFileSync(0, "utf8"));
const out = cases.map(c => {
  const ref = { underlyingCloses: c.quotes };
  const r = R(ref);
  const cfg = r.riskConfig(c.risk, c.positions);
  const book = r.buildPriceBook(c.accounts);
  const cols = Object.keys(c.accounts).sort().map(id => {
    const a = c.accounts[id];
    const b = r.riskBook(a, cfg, book);
    const kind = (cfg.accounts[id] || {}).kind || null;
    const judge = r.riskJudge(b, cfg);
    const dd = r.riskDrawdown(a.nav_history, a.cash_flows, cfg.drawdown_days);
    const pm = kind === "pm" ? r.riskPmBuffer(b.nav, cfg.pm_floor, cfg.pm_warn) : null;
    const weeks = kind === "cash" ? r.riskCashWeeks(a.options, book, Date.UTC(2026, 10, 1), b.cashLike) : null;
    const stops = r.riskUnderwater(a, cfg);
    const verdict = r.riskVerdict(judge, dd, pm, weeks, cfg, stops);
    return {
      id: r.maskAccountId(id), kind, verdict, brief: r.riskBrief(verdict, cfg),
      dd: dd ? dd.dd : null, pmPct: pm ? pm.pct : null,
      putRatio: judge.put.ratio, clusterRatio: judge.cluster.ratio,
      singles: [...judge.watch, ...judge.single].filter(s => s.over).map(s => s.u),
      noncore: judge.noncore.filter(n => n.over).map(n => n.u),
      weeksOver: (weeks || []).filter(w => w.over).map(w =>
        w.weekStart === Infinity ? null : new Date(w.weekStart).toISOString().slice(0, 10)),
      putHits: stops.putHits.map(p => [p.level, p.u, r.riskContract(p), p.ratio.toFixed(1)]),
      stockHits: stops.stockHits.map(s => s.u),
    };
  });
  return { cols, defaults: R(ref).RISK_DEFAULTS, cluster: R(ref).RISK_CLUSTER, watch: R(ref).RISK_WATCH };
});
process.stdout.write(JSON.stringify(out));
"""

TICKERS = ["SOXL", "NVDA", "COHR", "GOOG", "MSFT", "RKLB", "LITX", "BOXX", "ORCL", "TSM", "HOOD"]
EXPIRIES = ["20NOV26", "27NOV26", "18DEC26", "15JAN27", "19MAR27", "21JAN28", "??", ""]


def _stock(rng, sym=None):
    sym = sym or rng.choice(TICKERS)
    qty = rng.choice([0, 5, 10, 34, 107, 200, -10])
    cost_px = round(rng.uniform(5, 800), 2)
    # Land some names exactly on the −20% line, and some a hair either side.
    mark = round(cost_px * rng.choice([0.5, 0.79, 0.8, 0.81, 1.0, 1.1, 1.6]), 2)
    return {"symbol": sym, "quantity": qty, "close_price": mark, "cost_price": cost_px,
            "value": round(qty * mark, 2), "cost_basis": round(qty * cost_px, 2),
            "unrealized_pl": round(qty * (mark - cost_px), 2)}


def _option(rng):
    und = rng.choice(TICKERS)
    right = rng.choice(["P", "P", "P", "C", None])
    qty = rng.choice([-10, -4, -2, -1, -1, 1, 2])
    strike = rng.choice([0, 30, 60, 75, 82.5, 150, 220, 380, 579.78])
    premium = round(rng.uniform(0.2, 40), 2)
    # 2× and 3× exactly are the warning and the stop: put some right on them.
    mark = round(premium * rng.choice([0.1, 0.5, 1.0, 1.99, 2.0, 2.5, 3.0, 3.01, 6.0]), 2)
    mult = rng.choice([100, 100, 100, None, 10])
    m = mult or 100
    return {"symbol": f"{und} {strike} {right}", "underlying": und, "right": right,
            "strike": strike or None, "expiry": rng.choice(EXPIRIES), "quantity": qty,
            "multiplier": mult, "value": round(qty * mark * m, 2),
            "cost_basis": round(qty * premium * m, 2) if rng.random() > 0.05 else 0,
            "unrealized_pl": round(qty * (mark - premium) * m, 2)}


def _nav_history(rng, end_total):
    """A funded account: a possible $1 test transfer, a ramp, then a slide that
    lands near the two breaker steps.

    A third of the books are the exact shapes the edges are made of, because a
    random slide never lands ON a line: a flat run and then one row at exactly
    −10% / −20% (the breaker is inclusive, and float noise must not decide
    it), and a one-day collapse past −99% (the clamp).
    """
    shape = rng.random()
    if shape < 0.25:
        base = rng.choice([100_000, 87_500, 250_000])
        drop = rng.choice([0.10, 0.20, 0.05, 0.15, 0.0999, 0.1001, 0.1999, 0.2001])
        rows = [{"date": f"2026-09-{d:02d}", "total": base} for d in range(1, rng.choice([5, 9, 25]))]
        rows.append({"date": "2026-10-01", "total": base * (1 - drop)})
        return rows, []
    if shape < 0.33:
        rows = [{"date": f"2026-09-{d:02d}", "total": 100_000.0} for d in range(1, 8)]
        rows.append({"date": "2026-09-08", "total": rng.choice([400.0, 999.0, 1000.0, 1001.0, 6000.0])})
        rows += [{"date": f"2026-09-{d:02d}", "total": 50_000.0} for d in range(9, 12)]
        return rows, []
    n = rng.choice([3, 12, 45, 80])
    slide = rng.choice([0.0, 0.05, 0.0999, 0.10, 0.1001, 0.15, 0.20, 0.25])
    peak_at = rng.randrange(max(1, n // 2), n) if n > 1 else 0
    rows, flows = [], []
    if rng.random() < 0.3:
        rows += [{"date": f"2026-07-{d:02d}", "total": t} for d, t in ((1, 0), (2, 1.0), (3, 0.65))]
    for i in range(n):
        f = (0.8 + 0.2 * i / max(peak_at, 1)) if i <= peak_at \
            else 1 - slide * (i - peak_at) / max(n - 1 - peak_at, 1)
        rows.append({"date": f"2026-{8 + i // 28:02d}-{1 + i % 28:02d}",
                     "total": round(end_total / max(1 - slide, 0.01) * f, 2)})
    if rng.random() < 0.5 and n > 6:
        # A deposit mid-series: it must not read as a rally.
        k = rng.randrange(2, n - 1)
        amt = round(end_total * rng.choice([0.1, 0.5, -0.2]), 2)
        flows.append({"date": rows[-n + k]["date"], "amount": amt})
        for r in rows[-n + k:]:
            r["total"] = round(r["total"] + amt, 2)
    return rows, flows


def _account(rng):
    stocks = [_stock(rng) for _ in range(rng.randrange(0, 7))]
    if rng.random() < 0.4:
        stocks.append(_stock(rng, "BOXX"))
    options = [_option(rng) for _ in range(rng.randrange(0, 12))]
    total = rng.choice([0, 60_000, 95_000, 100_000, 104_000, 184_000, 420_000])
    hist, flows = _nav_history(rng, total or 1000)
    cash = round(total * rng.choice([0.0, 0.1, 0.5]), 2)
    nav = {"total": total, "cash": cash} if rng.random() > 0.1 \
        else {"cash": cash, "stock": total - cash, "options": 0}
    return {"nav": nav, "stocks": stocks, "options": options,
            "nav_history": hist, "cash_flows": flows}


def _case(rng):
    accounts = {A: _account(rng)}
    if rng.random() < 0.7:
        accounts[B] = _account(rng)
    th = {}
    for key, choices in (("put_nav_max", [0.5, 2.0]), ("single_put_nav_max", [0.1, 0.5]),
                         ("drawdown_stop", [0.05, 0.15]), ("drawdown_days", [10, 60]),
                         ("put_close_warn", [1.5, 4.0]), ("put_close_stop", [2.0, 2.5]),
                         ("stock_drop_warn", [0.1, 0.3]), ("pm_floor", [110_000]),
                         ("noncore_assigned_max", [0.05, 0.3]), ("cluster_nav_max", [0.5])):
        if rng.random() < 0.3:
            th[key] = rng.choice(choices)
    risk = {"thresholds": th,
            "cluster": rng.choice([None, None, ["SOXL", "NVDA"], []]),
            "watch": rng.choice([None, None, ["NVDA", "COHR"], []]),
            "accounts": {acct: {"kind": rng.choice(["pm", "margin", "cash", None]),
                                "label": rng.choice(["", "主账户"])} for acct in accounts}}
    positions = rng.choice([
        None, {"read_error": True, "symbols": {}},
        {"read_error": False, "symbols": {"GOOG": {"core": True}, "MSFT": {"core": True},
                                          "SOXL": {"core": False}}}])
    quotes = rng.choice([None, {"closes": {
        "2026-10-29": {"NVDA": {"close": 190.0}, "ORCL": {"close": 160.0}},
        "2026-10-30": {"NVDA": {"close": 204.64}, "TSM": {"close": 0}}}}])
    return {"accounts": accounts, "risk": risk, "positions": positions, "quotes": quotes}


def _python_view(case):
    cfg = ra.risk_config(case["risk"], case["positions"])
    book = ra.build_price_book(case["accounts"], case["quotes"])
    cols = []
    for acct_id in sorted(case["accounts"]):
        c = ra.account_column(acct_id, case["accounts"][acct_id], cfg, book)
        j, v = c["judge"], c["verdict"]
        cols.append({
            "id": ra.mask_account_id(acct_id), "kind": c["kind"], "verdict": v,
            "brief": ra.risk_brief(v, cfg),
            "dd": c["dd"]["dd"] if c["dd"] else None,
            "pmPct": c["pm"]["pct"] if c["pm"] else None,
            "putRatio": j["put"]["ratio"], "clusterRatio": j["cluster"]["ratio"],
            "singles": [s["u"] for s in [*j["watch"], *j["single"]] if s["over"]],
            "noncore": [n["u"] for n in j["noncore"] if n["over"]],
            "weeksOver": [w["weekStart"].isoformat() if w["weekStart"] else None
                          for w in c["weeks"] or [] if w["over"]],
            "putHits": [[p["level"], p["u"], ra.risk_contract(p), ra.js_fixed(p["ratio"], 1)]
                        for p in c["stops"]["putHits"]],
            "stockHits": [s["u"] for s in c["stops"]["stockHits"]],
        })
    return cols


def _run_node(tmp_path, cases):
    harness = tmp_path / "harness.mjs"
    harness.write_text(HARNESS, encoding="utf-8")
    r = subprocess.run([NODE, str(harness), str(ROOT)], input=json.dumps(cases),
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _same(a, b, path=""):
    """Equal, with floats compared to 1e-9 relative (two languages, one IEEE)."""
    if isinstance(a, float) or isinstance(b, float):
        assert a is not None and b is not None, f"{path}: {a!r} vs {b!r}"
        assert a == pytest.approx(b, rel=1e-9, abs=1e-12), f"{path}: {a!r} vs {b!r}"
    elif isinstance(a, dict):
        assert isinstance(b, dict) and a.keys() == b.keys(), f"{path}: keys {a} vs {b}"
        for k in a:
            _same(a[k], b[k], f"{path}.{k}")
    elif isinstance(a, list):
        assert isinstance(b, list) and len(a) == len(b), f"{path}: {a!r} vs {b!r}"
        for i, (x, y) in enumerate(zip(a, b)):
            _same(x, y, f"{path}[{i}]")
    else:
        assert a == b, f"{path}: {a!r} vs {b!r}"


@pytest.mark.skipif(NODE is None, reason="node not installed — parity with risk.js not checked")
def test_port_agrees_with_risk_js_on_random_books(tmp_path):
    rng = random.Random(20261129)
    cases = [_case(rng) for _ in range(400)]
    js = _run_node(tmp_path, cases)
    seen = {"red": 0, "amber": 0, "ok": 0, "breaker": 0, "pm": 0, "cash": 0, "noncore": 0,
            "putHits": 0, "stockHits": 0, "crossed": 0}
    for i, (case, got) in enumerate(zip(cases, js)):
        mine = _python_view(case)
        _same(got["cols"], mine, f"case[{i}]")
        for c in mine:
            v = c["verdict"]
            seen[v["level"]] += 1
            seen["breaker"] += bool(v["breaker"])
            seen["pm"] += v["pmLevel"] != "ok"
            seen["cash"] += bool(v["cashShort"])
            seen["noncore"] += bool(v["noncoreOver"])
            seen["putHits"] += bool(c["putHits"])
            seen["stockHits"] += bool(c["stockHits"])
            seen["crossed"] += bool(v["crossed"])
    # The random books have to actually reach every rule, or agreement on
    # them proves nothing.
    assert all(n >= 20 for n in seen.values()), seen


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_defaults_match_risk_js(tmp_path):
    js = _run_node(tmp_path, [_case(random.Random(1))])[0]
    assert js["defaults"] == pytest.approx(ra.RISK_DEFAULTS)
    assert js["cluster"] == ra.RISK_CLUSTER and js["watch"] == ra.RISK_WATCH


# --- The port on its own: the edges the page's tests pin, pinned here too ----

def put(und, expiry, strike, qty, premium, mark):
    return {"underlying": und, "right": "P", "strike": strike, "expiry": expiry,
            "quantity": qty, "multiplier": 100, "value": round(qty * mark * 100, 2),
            "cost_basis": round(qty * premium * 100, 2)}


def book(**over):
    data = {"nav": {"total": 100_000, "cash": 20_000}, "stocks": [], "options": [],
            "nav_history": [{"date": f"2026-10-{d:02d}", "total": 100_000} for d in range(1, 11)],
            "cash_flows": []}
    data.update(over)
    return data


def items(data, settings=None, positions=None, acct=A):
    out = ra.evaluate({acct: data}, settings or {}, positions)
    return out["accounts"][0]


def test_clean_book_is_inside_every_line():
    acct = items(book())
    assert acct == {"id": "U111**11", "label": "", "kind": None, "as_of": "2026-10-10",
                    "level": "ok", "brief": "线内", "items": []}


def test_put_at_warning_and_stop_inclusive():
    data = book(options=[put("SOXL", "18DEC26", 80, -2, 5.00, 10.00),     # exactly 2×
                         put("COHR", "27NOV26", 220, -1, 10.00, 30.00),   # exactly 3×
                         put("NVDA", "18DEC26", 150, -1, 5.00, 9.99)])    # just under 2×
    acct = items(data, {"thresholds": {"single_put_nav_max": 9, "put_nav_max": 9}})
    assert acct["level"] == "red" and acct["brief"] == (
        "1 组，共 1 张 put 到止损线 · 1 组，共 2 张 put 到预警线")
    assert [(i["key"], i["tone"]) for i in acct["items"]] == [
        ("put:red:COHR:27NOV26:220", "red"), ("put:amber:SOXL:18DEC26:80", "amber")]
    assert acct["items"][0]["text"] == "COHR 11/27 220P 平仓价是权利金的 3.0 倍（止损线 3.0 倍）"
    assert acct["items"][1]["text"] == "SOXL 12/18 80P ×2 平仓价是权利金的 2.0 倍（预警线 2.0 倍）"


def test_put_moving_from_warning_to_stop_is_a_new_key():
    warn = items(book(options=[put("SOXL", "18DEC26", 80, -1, 5, 12)]),
                 {"thresholds": {"single_put_nav_max": 9}})
    stop = items(book(options=[put("SOXL", "18DEC26", 80, -1, 5, 16)]),
                 {"thresholds": {"single_put_nav_max": 9}})
    assert warn["items"][0]["key"] == "put:amber:SOXL:18DEC26:80"
    assert stop["items"][0]["key"] == "put:red:SOXL:18DEC26:80"


def test_keys_do_not_move_with_the_numbers():
    """The same alarm on two days must diff as "still there": a key carries the
    rule and the position, never a ratio."""
    day1 = items(book(options=[put("SOXL", "18DEC26", 80, -5, 5, 16)]))
    day2 = items(book(nav={"total": 91_000, "cash": 20_000},
                      options=[put("SOXL", "18DEC26", 80, -5, 5, 19)]))
    assert [i["key"] for i in day1["items"]] == [i["key"] for i in day2["items"]] == [
        "line:single:SOXL", "put:red:SOXL:18DEC26:80"]
    assert day1["items"][0]["text"] != day2["items"][0]["text"]      # 0.40x vs 0.44x


def test_lines_are_exclusive_and_ratios_use_js_rounding():
    # 25% of NAV exactly sits ON the single-name line: not over it.
    on = items(book(options=[put("NVDA", "18DEC26", 250, -1, 5, 5)]))
    assert on["items"] == []
    over = items(book(options=[put("NVDA", "18DEC26", 251, -1, 5, 5)]))
    assert over["items"][0] == {"key": "line:single:NVDA", "tone": "red",
                                "text": "NVDA 卖 put 名义 0.25x 净值（线 0.25x）"}
    # toFixed rounds an exact tie up; Python's format would print 0.12x.
    assert ra.js_fixed(0.125, 2) == "0.13" and ra.js_fixed(2.5, 0) == "3"
    assert ra.js_fixed(-0.125, 2) == "-0.13" and ra.fmt_pct(0.2, 0) == "20%"


def test_breaker_steps_and_deposit_is_not_a_rally():
    def hist(*totals):
        return [{"date": f"2026-10-{d:02d}", "total": t} for d, t in enumerate(totals, 1)]
    flat = [100_000] * 5
    step1 = items(book(nav_history=hist(*flat, 90_000)))                 # exactly −10%
    assert step1["brief"] == "停卖 put"
    assert step1["items"] == [{"key": "breaker:1", "tone": "red",
                               "text": "近 30 日回撤 -10.0%，到断路器：停卖 put"}]
    step2 = items(book(nav_history=hist(*flat, 80_000)))
    assert step2["items"][0]["key"] == "breaker:2" and "只减不加" in step2["items"][0]["text"]
    assert items(book(nav_history=hist(*flat, 90_100)))["items"] == []
    # Topping the account back up to its high does not switch the breaker off.
    topped = book(nav_history=hist(*flat, 90_000, 100_000),
                  cash_flows=[{"date": "2026-10-07", "amount": 10_000}])
    assert items(topped)["items"][0]["key"] == "breaker:1"
    # Fewer than five rows: no drawdown to speak of, not a zero one.
    assert items(book(nav_history=hist(100_000, 50_000)))["items"] == []


def test_pm_and_cash_lines_need_the_account_kind():
    data = book(nav={"total": 104_000, "cash": 5_000},
                options=[put("MSFT", "20NOV26", 60, -1, 5, 5),
                         put("GOOG", "18DEC26", 40, -1, 5, 5)])
    wide = {"single_put_nav_max": 9, "put_nav_max": 9}
    assert items(data, {"thresholds": wide})["items"] == []              # kind unknown: not judged
    pm = items(data, {"thresholds": wide, "accounts": {A: {"kind": "pm", "label": "主账户"}}})
    assert pm["label"] == "主账户" and pm["kind"] == "pm" and pm["level"] == "amber"
    assert pm["items"] == [{"key": "pm:amber", "tone": "amber", "text": "距组合保证金线只剩 4%"}]
    under = items(book(nav={"total": 99_000}), {"accounts": {A: {"kind": "pm"}}})
    assert under["items"][0]["key"] == "pm:red"
    cash = items(data, {"thresholds": wide, "accounts": {A: {"kind": "cash"}}})
    assert [i["key"] for i in cash["items"]] == ["cash:2026-11-16"]      # the 60P week: $6k > $5k
    assert cash["items"][0]["text"] == "11/16 那一周到期的卖 put 名义超过现金"


def test_noncore_line_needs_readable_core_settings():
    data = book(options=[put("RKLB", "18DEC26", 60, -2, 5, 5)])
    wide = {"thresholds": {"single_put_nav_max": 9}}
    core = {"read_error": False, "symbols": {"GOOG": {"core": True}}}
    hit = items(data, wide, core)
    assert hit["items"] == [{"key": "noncore:RKLB", "tone": "red",
                             "text": "非核心 RKLB：put 全部行权后仓位 12% 净值（线 10%）"}]
    # A broken settings file must not turn every name red.
    assert items(data, wide, {"read_error": True, "symbols": {}})["items"] == []
    out = ra.evaluate({A: data}, wide, None)
    assert out["notes"] == ["核心持仓没读到，非核心线未判", "1 个账户未设类型，组合保证金线和现金线没判"]


def test_stock_under_cost_line_and_cash_equivalents():
    def stock(sym, cost, mark):
        return {"symbol": sym, "quantity": 100, "close_price": mark, "cost_price": cost,
                "value": 100 * mark, "cost_basis": 100 * cost, "unrealized_pl": 100 * (mark - cost)}
    acct = items(book(stocks=[stock("LITX", 35.0, 28.0), stock("GOOG", 300.0, 241.0),
                              stock("BOXX", 100.0, 50.0)]))
    assert acct["level"] == "amber" and acct["brief"] == "1 只正股跌 ≥ 20%"
    assert acct["items"] == [{"key": "stock:LITX", "tone": "amber", "text": "LITX 正股较成本 -20%"}]


def test_cluster_uses_pooled_prices_and_cached_closes():
    leap = {"underlying": "NVDA", "right": "C", "strike": 100, "expiry": "21JAN28",
            "quantity": 5, "multiplier": 100, "value": 50_000, "cost_basis": 40_000}
    acct = {A: book(options=[leap])}
    assert ra.evaluate(acct, {}, None)["accounts"][0]["items"] == []     # no spot: strike stands in, 0.5x
    cached = {"closes": {"2026-10-10": {"NVDA": {"close": 204.64}}}}
    hit = ra.evaluate(acct, {}, None, cached)["accounts"][0]["items"]
    assert hit == [{"key": "line:cluster", "tone": "red", "text": "AI 硬件簇 1.02x 净值（线 1.00x）"}]
    # A close the cache kept for another statement date is not this book's
    # price: the page only ever holds the loaded statements' (date, name) pairs.
    stale = {"closes": {"2026-10-10": {}, "2026-10-30": {"NVDA": {"close": 204.64}}}}
    assert ra.evaluate(acct, {}, None, stale)["accounts"][0]["items"] == []
    assert ra.pick_closes(stale, acct) == {"closes": {}}
    # A stock mark in the other account prices this account's LEAP.
    other = book(stocks=[{"symbol": "NVDA", "quantity": 1, "close_price": 210.0, "value": 210.0,
                          "cost_basis": 200.0}])
    both = ra.evaluate({A: book(options=[leap]), B: other}, {}, None)
    assert both["accounts"][0]["items"][0]["text"].startswith("AI 硬件簇 1.05x")
    assert [a["id"] for a in both["accounts"]] == ["U111**11", "U222**22"]


def test_nothing_in_the_answer_is_a_dollar_amount_or_a_full_account_id():
    data = book(nav={"total": 87_654.32, "cash": 1_234.56},
                options=[put("SOXL", "18DEC26", 80, -5, 5, 16)])
    text = json.dumps(ra.evaluate({"U98765432": data}, {}, None), ensure_ascii=False)
    assert "U98765432" not in text and "U987***32" in text
    assert "87654" not in text and "87,654" not in text and "1234" not in text and "$" not in text


# --- The endpoint -------------------------------------------------------------

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "UPLOAD_DIR", tmp_path)
    monkeypatch.setattr(app_module, "LEGACY_STATE_FILE", tmp_path / "portfolio.json")
    monkeypatch.setattr(app_module, "RISK_SETTINGS_FILE", tmp_path / ".risk_settings.json")
    monkeypatch.setattr(app_module, "POSITION_SETTINGS_FILE", tmp_path / ".position_settings.json")
    monkeypatch.setattr(app_module, "QUOTES_CACHE", tmp_path / ".quotes_cache.json")
    monkeypatch.setattr(app_module, "MARKET_CACHE", tmp_path / ".market_cache.json")
    return app_module.app.test_client(), tmp_path


def test_endpoint_reads_statements_and_settings(client):
    c, d = client
    empty = c.get("/api/risk/alerts").get_json()
    assert {k: empty[k] for k in ("empty", "as_of", "accounts", "notes")} == {
        "empty": True, "as_of": "", "accounts": [], "notes": []}
    assert empty["market"]["items"] == [] and empty["market"]["notes"]
    (d / f"{A}.json").write_text(json.dumps(
        book(options=[put("SOXL", "18DEC26", 80, -5, 5, 16)])), encoding="utf-8")
    (d / ".risk_settings.json").write_text(json.dumps(
        {"thresholds": {"single_put_nav_max": 0.5}, "accounts": {A: {"kind": "margin"}}}),
        encoding="utf-8")
    out = c.get("/api/risk/alerts").get_json()
    assert out["as_of"] == "2026-10-10" and out["generated_at"]
    acct = out["accounts"][0]
    assert acct["id"] == "U111**11" and acct["kind"] == "margin" and acct["level"] == "red"
    # 0.40x is under the 0.5x line now. No position settings file is a fresh
    # install, not a broken one: nothing is core, as on the page.
    assert [i["key"] for i in acct["items"]] == ["noncore:SOXL", "put:red:SOXL:18DEC26:80"]


def test_endpoint_says_so_when_it_cannot_judge(client, monkeypatch):
    """An empty list would read as "all clear". A failure has to look like one."""
    c, d = client
    (d / f"{A}.json").write_text(json.dumps(book()), encoding="utf-8")
    monkeypatch.setattr(app_module, "evaluate_risk_alerts",
                        lambda *a, **k: (_ for _ in ()).throw(KeyError("shape")))
    r = c.get("/api/risk/alerts")
    assert r.status_code == 500 and "error" in r.get_json() and "accounts" not in r.get_json()

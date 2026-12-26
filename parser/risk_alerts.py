"""The risk gate's verdict, computed on the server.

WHY THIS FILE EXISTS
====================
static/js/risk.js judges every position rule in the browser, which means the
answer exists only while the page is open. A phone notification ("a put just
reached its stop", "the breaker tripped") has to be decided by something that
runs when nobody is looking — so the same verdict is computed here, from the
same saved statements and the same settings files.

This is a PORT, not a second opinion. Every function below mirrors one in
risk.js / dashboard.js under the same name in snake_case, with the same
operators and the same inclusive/exclusive edges, and adds no rule and no
threshold of its own. The lines are whatever the 设置 dialog holds; a blank
box means the default in RISK_DEFAULTS, which must stay equal to risk.js's.

tests/test_risk_alerts.py holds the two to each other: it runs risk.js in
node and this module on the same randomized books and compares the verdicts
field by field. Change a rule on one side and that test says so. It is
skipped where node is missing, so run it before merging a change to either.

What is NOT ported, on purpose:
  - the household ("合并") column: every line is judged per account, and the
    household ratio can never be over a line every account is under
  - 止盈提醒 / 目标价 (riskProfits, riskTargets): reminders to take a gain, not
    alarms. They stay on the page.

WHAT IT RETURNS
===============
evaluate() -> {"as_of", "accounts": [{"id", "label", "kind", "level", "brief",
"items"}], "notes"}. `brief` is riskBrief's one line. `items` is the same
verdict taken apart, one entry per thing that is over a line:

  {"key": "put:red:SOXL:18DEC26:80", "tone": "red", "text": "SOXL 12/18 80P ×2 …"}

The key is what a consumer diffs between two statements to tell "new today"
from "still there": it names the rule and the position, never a number that
moves every day. A put that goes from the warning to the stop gets a new key
(amber -> red), and so does a breaker that goes from step 1 to step 2 —
those are new events, not the old one continuing.

Account ids are masked the way the page masks them (maskAccountId). Nothing
here prints a NAV or a dollar position size: the texts are ratios, contract
names and percentages, fit for a lock screen. Optional `unassessed` records
which inputs are missing independently of any known alerts. The mail planner
uses `_scope` for identity. Strip that private field before serving JSON.
"""
from __future__ import annotations

import hashlib
import math
from collections import Counter
import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from .quotes import needed_closes
from .snapshots import _as_of_date

# Must equal risk.js RISK_DEFAULTS (the parity test compares them).
RISK_DEFAULTS: dict[str, float] = {
    "put_nav_max": 1.0,
    "single_put_nav_max": 0.25,
    "cluster_nav_max": 1.0,
    "pm_floor": 100000,
    "pm_warn": 0.10,
    "drawdown_days": 30,
    "drawdown_stop": 0.10,
    "drawdown_halt": 0.20,
    "put_close_warn": 2.0,
    "put_close_stop": 3.0,
    "stock_drop_warn": 0.20,
    "noncore_assigned_max": 0.10,
    "profit_take": 0.10,
}
RISK_CLUSTER = ["SOXL", "SOXX", "SMH", "NVDA", "NVDL", "AVGO", "COHR",
                "LITE", "LITX", "VRT", "MU", "TSM"]
RISK_WATCH = ["SOXL"]
RISK_EPS = 1e-9
CASH_EQUIVALENTS = {"BOXX", "SGOV"}
CONTRACT_MULTIPLIER = 100
FUNDED_MIN_RATIO = 0.01

_EXPIRY_MON = {"JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
               "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12}
_EXPIRY_RE = re.compile(r"^(\d{1,2})([A-Z]{3})(\d{2})$")


# --- JavaScript's numbers, where they differ from Python's ------------------

def _num(v: Any) -> float:
    """`x || 0` for a number field: missing, null and NaN all read as 0."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return 0.0
    return 0.0 if math.isnan(v) else float(v)


def js_fixed(x: float, digits: int) -> str:
    """Number.prototype.toFixed. JS rounds an exact tie up in magnitude
    (0.125 -> "0.13"); Python's format rounds it to even ("0.12"). The two
    would print a different ratio for the same book on exactly those values."""
    if math.isnan(x) or math.isinf(x):
        return "NaN" if math.isnan(x) else ("Infinity" if x > 0 else "-Infinity")
    q = Decimal(1).scaleb(-digits)
    out = Decimal(x).quantize(q, rounding=ROUND_HALF_UP)
    return f"{out:.{digits}f}"


def fmt_pct(v: float, digits: int = 1) -> str:
    return js_fixed(v * 100, digits) + "%"


def fmt_x(r: float) -> str:
    return js_fixed(r, 2) + "x"


def _strike(v: Any) -> str:
    """`${p.strike || "?"}`: a JS number prints without a trailing .0."""
    n = _num(v)
    if not n:
        return "?"
    return str(int(n)) if n == int(n) else repr(n)


def mask_account_id(acct_id: str) -> str:
    if not acct_id or len(acct_id) < 6:
        return acct_id
    return acct_id[:4] + "*" * max(0, len(acct_id) - 6) + acct_id[-2:]


# --- dashboard.js helpers ----------------------------------------------------

def parse_expiry(s: Any) -> date | None:
    """ "15JAN27" -> date; None on anything unparseable (parseExpiryTs)."""
    m = _EXPIRY_RE.match(str(s or "").strip())
    if not m:
        return None
    mon = _EXPIRY_MON.get(m.group(2))
    if not mon:
        return None
    try:
        return date(2000 + int(m.group(3)), mon, int(m.group(1)))
    except ValueError:
        # Keep invalid dates in the same undated bucket as the dashboard.
        return None


def funded_series(nav_history: list[dict] | None) -> list[dict]:
    pts = [p for p in nav_history or [] if _num(p.get("total")) > 0]
    if not pts:
        return pts
    floor = max(_num(p["total"]) for p in pts) * FUNDED_MIN_RATIO
    i = 0
    while i < len(pts) and _num(pts[i]["total"]) < floor:
        i += 1
    return pts[i:]


def nav_stats(series: list[dict] | None, flows: list[dict] | None) -> dict | None:
    """navStats, the part the breaker reads: the TWR chain's current drawdown
    from its high, with external flows stripped out. A deposit is not a rally."""
    pts = [p for p in series or [] if _num(p.get("total")) > 0]
    if len(pts) < 5:
        return None
    fl = sorted(({"date": str(f.get("date") or ""), "amount": _num(f.get("amount"))}
                 for f in flows or []), key=lambda f: f["date"])
    fi = 0
    while fi < len(fl) and fl[fi]["date"] <= pts[0]["date"]:
        fi += 1
    index, peak, peak_date = 1.0, 1.0, pts[0]["date"]
    for i in range(1, len(pts)):
        dep = wd = 0.0
        while fi < len(fl) and fl[fi]["date"] <= pts[i]["date"]:
            amt = fl[fi]["amount"]
            if amt > 0:
                dep += amt
            else:
                wd += amt
            fi += 1
        denom = _num(pts[i - 1]["total"]) + dep
        r = (_num(pts[i]["total"]) - wd) / denom - 1 if denom > 0 else 0.0
        if r < -0.99:
            r = -0.99
        index *= 1 + r
        if index >= peak:
            peak, peak_date = index, pts[i]["date"]
    return {"curDD": 1 - index / peak, "curPeakDate": peak_date, "last": pts[-1]}


def stock_marks(accounts: dict[str, dict]) -> dict[str, float]:
    px: dict[str, float] = {}
    for a in accounts.values():
        for s in a.get("stocks") or []:
            if _num(s.get("close_price")) > 0 and s.get("symbol") not in px:
                px[s["symbol"]] = _num(s["close_price"])
    return px


def build_price_book(accounts: dict[str, dict], quotes_cache: dict | None) -> dict[str, float]:
    """Stock marks first, then the statement-date closes the delta panel has
    fetched for names held only through options (buildPriceBook). Read from
    the cache file only: this never goes to the network."""
    px = stock_marks(accounts)
    closes = (quotes_cache or {}).get("closes")
    extra: dict[str, float] = {}
    if isinstance(closes, dict):
        for day in sorted(closes):
            for sym, c in (closes[day] or {}).items() if isinstance(closes[day], dict) else ():
                if isinstance(c, dict) and _num(c.get("close")) > 0:
                    extra[sym] = _num(c["close"])
    for sym, close in extra.items():
        px.setdefault(sym, close)
    return px


def pick_closes(quotes_cache: dict | None, accounts: dict[str, dict]) -> dict:
    """The cache cut down to what the page would hold (delta.js deltaPickCloses):
    only the (statement date, name) pairs the loaded statements need.

    The cache file keeps closes for every date it has ever fetched. Read whole,
    a name held only through options could be priced with another statement
    date's close than the option marks beside it — after a refresh, or once an
    account is gone. The page never sees those; neither does this.
    """
    closes = (quotes_cache or {}).get("closes")
    if not isinstance(closes, dict):
        return {"closes": {}}
    _, need = needed_closes(accounts)
    out: dict[str, dict] = {}
    for day, syms in need.items():
        row = closes.get(day)
        if not isinstance(row, dict):
            continue
        for sym in syms:
            c = row.get(sym)
            if isinstance(c, dict) and _num(c.get("close")) > 0:
                out.setdefault(day, {})[sym] = c
    return {"closes": out}


# --- risk.js -----------------------------------------------------------------

def risk_config(stored: dict | None, positions: dict | None) -> dict:
    s = stored or {}
    cfg: dict[str, Any] = dict(RISK_DEFAULTS)
    for k, v in (s.get("thresholds") or {}).items():
        if k in cfg and isinstance(v, (int, float)) and not isinstance(v, bool) \
                and math.isfinite(v):
            cfg[k] = float(v)
    if cfg["put_close_warn"] > cfg["put_close_stop"]:
        cfg["put_close_warn"] = cfg["put_close_stop"]
    cfg["cluster"] = s["cluster"] if isinstance(s.get("cluster"), list) else RISK_CLUSTER
    cfg["watch"] = s["watch"] if isinstance(s.get("watch"), list) else RISK_WATCH
    cfg["accounts"] = s.get("accounts") or {}
    cfg["core"] = (
        {u for u, p in (positions.get("symbols") or {}).items() if p and p.get("core")}
        if positions and not positions.get("read_error") else None)
    return cfg


def risk_nav(data: dict) -> float:
    nav = data.get("nav") or {}
    return (_num(nav.get("total"))
            or (_num(nav.get("cash")) + _num(nav.get("stock")) + _num(nav.get("options")))
            or 0.0)


def risk_book(data: dict, cfg: dict, price_book: dict[str, float]) -> dict:
    members = set(cfg["cluster"])
    by_u: dict[str, float] = {}
    held: dict[str, float] = {}
    put_qty: dict[str, float] = {}
    put_total = unparsed = 0.0
    stock_mv = leap = cluster_put = leap_assumed = 0.0
    for s in data.get("stocks") or []:
        sym = s.get("symbol")
        if sym in members:
            stock_mv += _num(s.get("value"))
        held[sym] = held.get(sym, 0.0) + _num(s.get("value"))
    for o in data.get("options") or []:
        quantity = _num(o.get("quantity"))
        qty = abs(quantity)
        shares = qty * (_num(o.get("multiplier")) or CONTRACT_MULTIPLIER)
        u, right = o.get("underlying"), o.get("right")
        if quantity > 0:
            held[u] = held.get(u, 0.0) + max(_num(o.get("value")), 0.0)
        if quantity < 0:
            if not _num(o.get("strike")) > 0 or right not in ("P", "C"):
                unparsed += qty
                continue
            if right != "P":
                continue
            n = _num(o["strike"]) * shares
            put_total += n
            by_u[u] = by_u.get(u, 0.0) + n
            put_qty[u] = put_qty.get(u, 0.0) + qty
            if u in members:
                cluster_put += n
        elif quantity > 0 and right == "C" and u in members:
            spot = price_book.get(u) or 0.0
            if not spot > 0:
                leap_assumed += qty
            leap += (spot if spot > 0 else _num(o.get("strike"))) * shares
    cash_eq = sum(_num(x.get("value")) for x in data.get("stocks") or []
                  if x.get("symbol") in CASH_EQUIVALENTS)
    return {
        "nav": risk_nav(data), "putTotal": put_total, "byU": by_u, "held": held,
        "putQty": put_qty, "unparsed": unparsed,
        "cluster": {"stockMV": stock_mv, "leap": leap, "put": cluster_put,
                    "leapAssumed": leap_assumed},
        "cashLike": _num((data.get("nav") or {}).get("cash")) + cash_eq,
    }


def risk_judge(book: dict, cfg: dict) -> dict:
    nav = book["nav"]

    def ratio(v: float) -> float | None:
        return v / nav if nav > 0 else None

    def over(r: float | None, line: float) -> bool:
        return r is not None and r > line + RISK_EPS

    watch = set(cfg["watch"])
    single = [{"u": u, "notional": n, "ratio": ratio(n),
               "over": over(ratio(n), cfg["single_put_nav_max"])}
              for u, n in book["byU"].items() if u not in watch]
    single.sort(key=lambda r: (-r["notional"], r["u"]))
    c = book["cluster"]
    cluster_total = c["stockMV"] + c["leap"] + c["put"]
    put_ratio = ratio(book["putTotal"])
    noncore = []
    if cfg["core"] is not None:
        for u, put in book["byU"].items():
            if u in cfg["core"] or u in CASH_EQUIVALENTS:
                continue
            held = book["held"].get(u, 0.0)
            r = ratio(held + put)
            contracts = book["putQty"].get(u, 0.0)
            noncore.append({"u": u, "held": held, "put": put, "contracts": contracts,
                            "total": held + put, "ratio": r,
                            "over": contracts > 1 and over(r, cfg["noncore_assigned_max"])})
        noncore.sort(key=lambda n: (-int(n["over"]), -n["total"], n["u"]))
    return {
        "nav": nav,
        "noncore": noncore,
        "put": {"notional": book["putTotal"], "ratio": put_ratio,
                "over": over(put_ratio, cfg["put_nav_max"])},
        "watch": [{"u": u, "notional": book["byU"].get(u, 0.0),
                   "ratio": ratio(book["byU"].get(u, 0.0)),
                   "over": over(ratio(book["byU"].get(u, 0.0)), cfg["single_put_nav_max"])}
                  for u in cfg["watch"]],
        "single": single,
        "cluster": {**c, "total": cluster_total, "ratio": ratio(cluster_total),
                    "over": over(ratio(cluster_total), cfg["cluster_nav_max"])},
        "unparsed": book["unparsed"],
    }


def risk_pm_buffer(nav: float, floor: float, warn: float) -> dict | None:
    if not nav > 0:
        return None
    gap = nav - floor
    pct = gap / nav
    return {"gap": gap, "pct": pct,
            "level": "red" if gap < 0 else "amber" if pct < warn else "ok"}


def risk_drawdown(nav_history: list[dict] | None, flows: list[dict] | None,
                  days: float) -> dict | None:
    series = funded_series(nav_history)[-int(days):]
    st = nav_stats(series, flows or [])
    if not st:
        return None
    return {"dd": -st["curDD"], "peakDate": st["curPeakDate"],
            "lastDate": st["last"]["date"], "rows": len(series)}


def risk_breaker(dd: dict | None, cfg: dict) -> int:
    if not dd:
        return 0
    if dd["dd"] <= -cfg["drawdown_halt"] + RISK_EPS:
        return 2
    if dd["dd"] <= -cfg["drawdown_stop"] + RISK_EPS:
        return 1
    return 0


def risk_cash_weeks(options: list[dict] | None, cash_like: float) -> list[dict]:
    """riskCashWeeks, the fields the verdict reads: each expiry week's short-put
    notional against cash + BOXX. Monday of the expiry's week keys the bucket;
    an unparseable expiry gets a bucket of its own, last."""
    buckets: dict[Any, float] = {}
    for o in options or []:
        if not _num(o.get("quantity")) < 0 or o.get("right") != "P":
            continue
        exp = parse_expiry(o.get("expiry"))
        key = exp - timedelta(days=exp.weekday()) if exp else None
        buckets.setdefault(key, 0.0)
        if _num(o.get("strike")) > 0:
            buckets[key] += (_num(o["strike"]) * abs(_num(o["quantity"]))
                             * (_num(o.get("multiplier")) or CONTRACT_MULTIPLIER))
    out, cum = [], 0.0
    for key in sorted(buckets, key=lambda k: (k is None, k or date.min)):
        cum += buckets[key]
        out.append({"weekStart": key, "putNotional": buckets[key], "cum": cum,
                    "over": buckets[key] > cash_like, "cumOver": cum > cash_like})
    return out


def risk_underwater(data: dict, cfg: dict) -> dict:
    def level(r: float) -> str:
        if r >= cfg["put_close_stop"] - RISK_EPS:
            return "red"
        return "amber" if r >= cfg["put_close_warn"] - RISK_EPS else "ok"

    puts = []
    for o in data.get("options") or []:
        if not _num(o.get("quantity")) < 0 or o.get("right") != "P" \
                or not _num(o.get("cost_basis")) < 0:
            continue
        premium, close = -_num(o["cost_basis"]), -_num(o.get("value"))
        r = close / premium
        puts.append({"u": o.get("underlying") or o.get("symbol"), "expiry": o.get("expiry"),
                     "strike": o.get("strike"), "qty": -_num(o["quantity"]),
                     "premium": premium, "close": close, "ratio": r, "level": level(r)})
    puts.sort(key=lambda p: (-p["ratio"], p["u"] or ""))
    stocks = []
    for s in data.get("stocks") or []:
        if s.get("symbol") in CASH_EQUIVALENTS or not _num(s.get("quantity")) > 0 \
                or not _num(s.get("cost_basis")) > 0:
            continue
        stocks.append({"u": s["symbol"], "ret": _num(s.get("unrealized_pl")) / _num(s["cost_basis"])})
    stocks.sort(key=lambda s: (s["ret"], s["u"]))
    return {
        "puts": puts, "stocks": stocks,
        "putHits": [p for p in puts if p["level"] != "ok"],
        "stockHits": [s for s in stocks if s["ret"] <= -cfg["stock_drop_warn"] + RISK_EPS],
    }


def risk_verdict(judge: dict, dd: dict | None, pm: dict | None,
                 cash_weeks: list[dict] | None, cfg: dict, stops: dict | None) -> dict:
    crossed = []
    if judge["put"]["over"]:
        crossed.append(f"卖 put {fmt_x(judge['put']['ratio'])}")
    for w in judge["watch"]:
        if w["over"]:
            crossed.append(f"{w['u']} {fmt_x(w['ratio'])}")
    for s in judge["single"]:
        if s["over"]:
            crossed.append(f"{s['u']} {fmt_x(s['ratio'])}")
    if judge["cluster"]["over"]:
        crossed.append(f"AI 硬件簇 {fmt_x(judge['cluster']['ratio'])}")
    breaker = risk_breaker(dd, cfg)
    cash_short = len([w for w in cash_weeks or [] if w["over"]])
    pm_level = pm["level"] if pm else "ok"
    put_stops = len([p for p in stops["putHits"] if p["level"] == "red"]) if stops else 0
    put_warns = len(stops["putHits"]) - put_stops if stops else 0
    stock_drops = len(stops["stockHits"]) if stops else 0
    noncore_over = len([n for n in judge["noncore"] if n["over"]])
    red = breaker or crossed or noncore_over or pm_level == "red" or cash_short or put_stops
    amber = pm_level == "amber" or put_warns or stock_drops
    return {
        "crossed": crossed, "breaker": breaker, "pmLevel": pm_level, "cashShort": cash_short,
        "putStops": put_stops, "putWarns": put_warns, "stockDrops": stock_drops,
        "noncoreOver": noncore_over,
        "level": "red" if red else "amber" if amber else "ok",
    }


def risk_brief(v: dict, cfg: dict, counts: dict | None = None) -> str:
    parts = []
    if v["breaker"] == 2:
        parts.append("只减不加")
    elif v["breaker"] == 1:
        parts.append("停卖 put")
    if v["crossed"]:
        parts.append(f"超线 {len(v['crossed'])} 项")
    if v["noncoreOver"]:
        parts.append(f"{v['noncoreOver']} 只非核心超线")
    if v["pmLevel"] == "red":
        parts.append("PM 线下")
    elif v["pmLevel"] == "amber":
        parts.append("PM 缓冲薄")
    if v["cashShort"]:
        parts.append(f"{v['cashShort']} 周现金不够")
    # putStops / putWarns count rows; one row can be several contracts.
    for field, tone, name in (("putStops", "red", "止损"), ("putWarns", "amber", "预警")):
        if v[field]:
            qty = f"{v[field]} 组，共 {counts[tone]:g} 张" if counts else f"{v[field]} 张"
            parts.append(f"{qty} put 到{name}线")
    if v["stockDrops"]:
        threshold = js_fixed(cfg["stock_drop_warn"] * 100, 6).rstrip("0").rstrip(".")
        parts.append(f"{v['stockDrops']} 只正股跌 ≥ {threshold}%")
    return " · ".join(parts) if parts else "线内"


def risk_contract(p: dict) -> str:
    exp = parse_expiry(p.get("expiry"))
    when = f"{exp.month}/{exp.day}" if exp else (p.get("expiry") or "?")
    qty = _num(p.get("qty"))
    times = f" ×{int(qty) if qty == int(qty) else qty}" if qty > 1 else ""
    return f"{when} {_strike(p.get('strike'))}{p.get('right') or 'P'}{times}"


# --- The verdict, taken apart ------------------------------------------------

def account_column(acct_id: str, data: dict, cfg: dict, price_book: dict[str, float]) -> dict:
    """One account's column, as renderRiskGate builds it."""
    # Only explicit gaps disable rules. Older statements have no coverage flags.
    quality = data.get("data_quality") or {}
    positions_ok = quality.get("positions_complete") is not False
    flows_ok = quality.get("flows_complete") is not False
    nav_ok = quality.get("nav_present") is not False
    positions = data if positions_ok else {"nav": data.get("nav")}
    book = risk_book(positions, cfg, price_book)
    if not nav_ok:
        book["nav"] = 0
    kind = (cfg["accounts"].get(acct_id) or {}).get("kind") or None
    judge = risk_judge(book, cfg)
    dd = (risk_drawdown(data.get("nav_history"), data.get("cash_flows"), cfg["drawdown_days"])
          if nav_ok and flows_ok else None)
    pm = risk_pm_buffer(book["nav"], cfg["pm_floor"], cfg["pm_warn"]) if kind == "pm" else None
    weeks = (risk_cash_weeks(data.get("options"), book["cashLike"])
             if kind == "cash" and positions_ok and nav_ok else None)
    stops = risk_underwater(positions, cfg)
    return {"id": acct_id, "kind": kind, "book": book, "judge": judge, "dd": dd, "pm": pm,
            "weeks": weeks, "stops": stops,
            "verdict": risk_verdict(judge, dd, pm, weeks, cfg, stops)}


def _items(col: dict, cfg: dict) -> list[dict]:
    """Everything over a line in one account, reds first within each rule.

    Keys name the rule and the position, never a figure: the consumer diffs
    them between two statements to tell a new alarm from a standing one.
    """
    out: list[dict] = []

    def add(key: str, tone: str, text: str) -> None:
        out.append({"key": key, "tone": tone, "text": text})

    v, judge, dd = col["verdict"], col["judge"], col["dd"]
    if v["breaker"]:
        what = "只减不加" if v["breaker"] == 2 else "停卖 put"
        days = int(cfg["drawdown_days"])
        add(f"breaker:{v['breaker']}", "red",
            f"近 {days} 日回撤 {fmt_pct(dd['dd'], 1)}，到断路器：{what}")
    if judge["put"]["over"]:
        add("line:put", "red",
            f"卖 put 名义 {fmt_x(judge['put']['ratio'])} 净值（线 {fmt_x(cfg['put_nav_max'])}）")
    for row in [*judge["watch"], *judge["single"]]:
        if row["over"]:
            add(f"line:single:{row['u']}", "red",
                f"{row['u']} 卖 put 名义 {fmt_x(row['ratio'])} 净值"
                f"（线 {fmt_x(cfg['single_put_nav_max'])}）")
    if judge["cluster"]["over"]:
        add("line:cluster", "red",
            f"AI 硬件簇 {fmt_x(judge['cluster']['ratio'])} 净值（线 {fmt_x(cfg['cluster_nav_max'])}）")
    for n in judge["noncore"]:
        if n["over"]:
            add(f"noncore:{n['u']}", "red",
                f"非核心 {n['u']}：put 全部行权后仓位 {fmt_pct(n['ratio'], 0)} 净值"
                f"（线 {fmt_pct(cfg['noncore_assigned_max'], 0)}）")
    if v["pmLevel"] == "red":
        add("pm:red", "red", "净值在组合保证金线下：只能做降低保证金的交易")
    elif v["pmLevel"] == "amber":
        add("pm:amber", "amber", f"距组合保证金线只剩 {fmt_pct(col['pm']['pct'], 0)}")
    for w in col["weeks"] or []:
        if w["over"]:
            start = w["weekStart"]
            label = f"{start.month}/{start.day} 那一周" if start else "到期日未识别的"
            add(f"cash:{start.isoformat() if start else 'unknown'}", "red",
                f"{label}到期的卖 put 名义超过现金")
    for p in col["stops"]["putHits"]:
        red = p["level"] == "red"
        line = cfg["put_close_stop"] if red else cfg["put_close_warn"]
        add(f"put:{p['level']}:{p['u']}:{p['expiry']}:{_strike(p['strike'])}",
            p["level"],
            f"{p['u']} {risk_contract(p)} 平仓价是权利金的 {js_fixed(p['ratio'], 1)} 倍"
            f"（{'止损' if red else '预警'}线 {js_fixed(line, 1)} 倍）")
    for s in col["stops"]["stockHits"]:
        add(f"stock:{s['u']}", "amber", f"{s['u']} 正股较成本 {fmt_pct(s['ret'], 0)}")
    return out


def _unassessed(data: dict, col: dict) -> dict[str, str]:
    quality = data.get("data_quality") or {}
    gaps = {}
    if quality.get("positions_complete") is False:
        gaps["positions"] = "持仓不完整，持仓风险未判"
    if quality.get("flows_complete") is False:
        gaps["flows"] = "缺少出入金流水，回撤未判"
    if quality.get("nav_present") is False:
        gaps["nav"] = "缺少净值，净值相关规则未判"
    if quality and col["dd"] is None and not ("flows" in gaps or "nav" in gaps):
        gaps["history"] = "净值历史不足，回撤未判"
    unparsed = col["judge"]["unparsed"]
    if "positions" in gaps:
        # The exposure calculation skipped the entire incomplete book.
        # Still identify malformed shorts in the report's diagnostic.
        unparsed = sum(-_num(o.get("quantity")) for o in data.get("options") or []
                       if _num(o.get("quantity")) < 0
                       and (o.get("right") not in ("C", "P") or _num(o.get("strike")) <= 0))
    if unparsed:
        gaps["contracts"] = f"{unparsed:g} 张卖出合约未判"
    return gaps


def evaluate(accounts: dict[str, dict], risk_settings: dict | None,
             position_settings: dict | None, quotes_cache: dict | None = None, *,
             internal: bool = False) -> dict:
    """Judge each statement using only marks from its own closing date."""
    cfg = risk_config(risk_settings, position_settings)
    dates = {k: _as_of_date(a) for k, a in accounts.items()}
    # No date means no sharing, even with another undated account.
    groups: dict[tuple[str, str], dict] = {}
    for k, day in dates.items():
        groups.setdefault((day, "" if day else k), {})[k] = accounts[k]
    books = {}
    for group in groups.values():
        prices = build_price_book(group, pick_closes(quotes_cache, group))
        for acct_id in group:
            books[acct_id] = prices

    masks = Counter(mask_account_id(k) for k in accounts)
    out_accounts = []
    for acct_id in sorted(accounts):
        data = accounts[acct_id]
        col = account_column(acct_id, data, cfg, books[acct_id])
        counts = Counter()
        for put in col["stops"]["putHits"]:
            counts[put["level"]] += put["qty"]
        label = (cfg["accounts"].get(acct_id) or {}).get("label") or ""
        masked = mask_account_id(acct_id)
        row = {
            "id": masked,
            "label": label,
            "kind": col["kind"],
            "as_of": dates[acct_id],
            "level": col["verdict"]["level"],
            "brief": risk_brief(col["verdict"], cfg, counts),
            "items": _items(col, cfg),
        }
        gaps = _unassessed(data, col)
        if gaps:
            row["unassessed"] = gaps
            reasons = " · ".join(gaps.values())
            if row["level"] == "ok":
                row["level"], row["brief"] = "amber", reasons
            else:
                row["brief"] += " · " + reasons
        if internal or masks[masked] > 1:
            # A stable local identifier, independent of account order, label
            # and mask collisions. Never include it in messages or public JSON.
            row["_scope"] = hashlib.sha256(acct_id.encode()).hexdigest()[:24]
        out_accounts.append(row)
    notes = []
    if cfg["core"] is None:
        notes.append("核心持仓没读到，非核心线未判")
    unkinded = len([a for a in out_accounts if not a["kind"]])
    if unkinded:
        notes.append(f"{unkinded} 个账户未设类型，组合保证金线和现金线没判")
    as_ofs = sorted({a["as_of"] for a in out_accounts if a["as_of"]})
    return {"as_of": as_ofs[-1] if as_ofs else "", "accounts": out_accounts, "notes": notes}

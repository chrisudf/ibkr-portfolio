"""Where the trend followers stand: a CTA replica, VIX term structure, and which
of three states the index is in.

WHY THIS IS IN THE RISK ALERTS
==============================
CTA selling cannot be seen coming in time, but how much of it is LEFT can:
the model is mechanical, so its position, the price at which each signal
flips, and how loaded it is against its own history are all computable. What
that buys is a rule decided in advance instead of a call made in the moment.
Each index is put in one of three states:

  loaded     (info)  the model's exposure is in the top LOADED_PCTL of its own
             10 years and the price is within LOADED_FLIP_PCT of the next
             signal that would flip. A break from here is where mechanical
             selling is largest and a hedge is cheap, but it is NOT a warning:
             over 2016-2026 the 20 sessions after a loaded day fell 5% or more
             LESS often than after an average day (QQQ 5% vs 24%, SPY 8% vs
             15%) -- a calm, steady uptrend. So it is a note, never an item.
  selling    (red)   VIX is above VIX3M (inverted term structure) and the
             trend has already turned on at least one of the 1/3/6-month
             signals. The key says "selling" but it measures MARKET PANIC,
             not the model's own flow: QQQ 2026-11-17..27 was "selling" while
             the model moved only -0.23 -> -0.24. Puts are expensive by then —
             no new risk, run the stops.
  exhausted  (green) the model is net short (position <= EXHAUSTED_POS),
             realized vol has come off its recent peak by at least VOL_DECLINE,
             and VIX is not inverted: CTA is unlikely to sell much more soon.
             It answers ONLY "will CTA keep selling hard?" -- it is NOT an
             entry signal. Over 2016-2026 the model sold another 0.5 within 10
             sessions after almost none of these days (QQQ 0/209, SPY 1/155)
             and another 0.25 after 17% / 18% (mostly the 2022 bear market;
             positions at 4 decimals, not 2 -- one flip moves ~0.245-0.25).
             But price fell 5% or more within 20 sessions after 44% (QQQ) /
             31% (SPY) of them, MORE often than on an average day (24% / 15%).
             2026-11 is the counterexample: QQQ fired on 11/4 and fell 6.5% the
             next day, fired on 11/12-13 and fell 5.7% on 11/20, while the
             model stayed between -0.17 and -0.24 -- the selling was not CTA.
             Why -0.2 and not -0.5: -0.5 had 0% further 0.25 drops but fires
             ~5 days a year (0 in 2026) and its price record is no better
             (28-29% fell 5%+), so a stricter line only hides the note.
             Before 2026-12-02 this was "percentile <= 20". The model is long
             on ~77% of days, so a FLAT position (0.00) already ranked that
             low, with a whole unit left to sell: 22% of those days turned to
             selling within 10 sessions (2026: SPY 3/11 at 0.00 -> -0.57 by
             3/25).

Only selling and exhausted become alert items; anything else raises nothing. These thresholds are this
module's own (risk.js has no market rules), chosen to match the rules the
cta-replicator report already prints: rule 1 = loaded, rule 2 = exhausted.

THE MODEL
=========
A port of cta-replicator's core (github.com/chrisudf/cta-replicator,
cta_replicator.py build_positions / position_percentile / flip_levels), in
plain Python because this app does not ship pandas:

  signal_L   = sign(close / close L sessions ago - 1), L in 21/63/126/252
  composite  = mean of the four signals
  leverage   = min(TARGET_VOL / EWMA vol, MAX_LEV), EWMA lambda 0.94
  exposure   = composite * leverage        (unclipped, up to +-MAX_LEV)
  position   = clip(exposure, -1, 1)

The percentile ranks the EXPOSURE, not the clipped position: the position
sits at its +1 cap on ~28% (QQQ) / ~50% (SPY) of the last 10 years, so a
mid-rank of the clipped value tops out near 86 / 75 and "loaded" (>= 90) could
never fire. The unclipped exposure separates "just full" from "2x over".
Only loaded uses the percentile; exhausted reads the absolute position
(<= EXHAUSTED_POS), so ranks spread out below -1 do not touch it.

All of it on dividend-adjusted daily closes (cta-replicator uses yfinance auto_adjust),
QQQ standing in for NQ and SPY for ES. The percentile is a mid-rank over the
last PCTL_WINDOW sessions. Checked against cta-replicator's pandas code on
random series (positions, percentile and flip levels agree to 1e-14) and on
the live 2026-11-30 closes; tests/test_cta_state.py pins the arithmetic by
hand so it holds without pandas.

No dollar flow is estimated, and nothing about any account goes into the
requests: only the four index tickers leave the server.
"""
from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from typing import Any, Callable

from .quotes import CHART_URL, QuoteError, _UA

LOOKBACKS = {"1m": 21, "3m": 63, "6m": 126, "12m": 252}
LOOKBACK_ZH = {"1m": "1 个月", "3m": "3 个月", "6m": "6 个月", "12m": "12 个月"}
TARGET_VOL = 0.15
MAX_LEV = 2.0
EWMA_LAMBDA = 0.94
PCTL_WINDOW = 2520            # ~10 years of sessions
MIN_PCTL_SESSIONS = 252

INDEXES = {"QQQ": "纳指 100（NQ 代理）", "SPY": "标普 500（ES 代理）"}
VIX, VIX3M = "^VIX", "^VIX3M"

# The three states' lines (see the module docstring).
LOADED_PCTL = 90.0            # cta-replicator rule 1
LOADED_FLIP_PCT = 3.0         # % above the nearest 1/3/6-month flip level
EXHAUSTED_POS = -0.2          # position at or below = net short; see the docstring
VOL_PEAK_SESSIONS = 63        # "recent peak" = highest EWMA vol in ~3 months
VOL_DECLINE = 0.05            # off that peak by at least 5% of it
VIX_INVERTED = 1.0            # VIX / VIX3M at or above this = inverted
CHEAP_HEDGE_VIX = 15.0        # cta-replicator rule 3: a hedge is cheap below it

# A session's bar is not a close until the closing print settles.
SETTLE_SEC = 15 * 60

# How old the cached market read may be before the alerts stop raising items
# from it: a long weekend plus a holiday is 4 days between closes.
STALE_DAYS = 5


# --- Fetch ------------------------------------------------------------------

def parse_series(payload: dict, now: float, adjusted: bool = True) -> list[tuple[str, float]]:
    """`[(YYYY-MM-DD, close), ...]` of COMPLETED sessions, in date order.

    `adjusted` reads Yahoo's adjclose (dividends folded in, as yfinance's
    auto_adjust does); the VIX has no dividends and is read raw. A bar from a
    session still open — or closed less than SETTLE_SEC ago — is dropped: the
    model is close-to-close, and a live quote read as a close would move every
    signal and flip level with it.
    """
    chart = (payload or {}).get("chart") or {}
    if chart.get("error"):
        err = chart["error"]
        raise QuoteError(f"{err.get('code')}: {err.get('description')}")
    results = chart.get("result") or []
    if not results:
        raise QuoteError("empty chart result")
    res = results[0] or {}
    meta = res.get("meta") or {}
    offset = int(meta.get("gmtoffset") or 0)
    stamps = res.get("timestamp") or []
    ind = res.get("indicators") or {}
    if adjusted:
        series = (((ind.get("adjclose") or [{}])[0]) or {}).get("adjclose")
        if not series:
            raise QuoteError("no adjclose in chart result")
    else:
        series = (((ind.get("quote") or [{}])[0]) or {}).get("close") or []
    regular = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    open_start, open_end = regular.get("start"), regular.get("end")
    rows: dict[str, float] = {}
    for ts, px in zip(stamps, series):
        if px is None or not px > 0:
            continue
        if (open_start is not None and open_end is not None
                and ts >= open_start and now < open_end + SETTLE_SEC):
            continue                     # today's session, not settled yet
        day = datetime.fromtimestamp(ts + offset, timezone.utc).date().isoformat()
        rows[day] = float(px)
    return sorted(rows.items())


def fetch_series(symbol: str, now: float, *, adjusted: bool = True,
                 days: int | None = None, timeout: float = 20) -> list[tuple[str, float]]:
    """Daily bars from `days` ago (None = the whole history) up to now.

    period1/period2, never `range=max`: for "max" Yahoo quietly answers with
    MONTHLY bars even when asked for 1d, and every lookback would then be
    counted in months.
    """
    start = 0 if days is None else int(now - days * 86400)
    query = urllib.parse.urlencode({"period1": start, "period2": int(now) + 86400,
                                    "interval": "1d", "events": "div,split"})
    url = CHART_URL.format(symbol=urllib.parse.quote(symbol)) + "?" + query
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise QuoteError(f"{symbol}: HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        raise QuoteError(f"{symbol}: {getattr(exc, 'reason', None) or exc}") from exc
    return parse_series(payload, now, adjusted=adjusted)


# --- The model --------------------------------------------------------------

def _sign(x: float) -> float:
    return 1.0 if x > 0 else -1.0 if x < 0 else 0.0


def ewma_vols(closes: list[float]) -> list[float | None]:
    """Annualized EWMA vol per session (None for the first, which has no return).

    pandas `ewm(alpha=1-lambda, adjust=False)` seeded with the first squared
    return, as cta-replicator computes it.
    """
    out: list[float | None] = [None]
    var = None
    for prev, cur in zip(closes, closes[1:]):
        r2 = (cur / prev - 1.0) ** 2
        var = r2 if var is None else EWMA_LAMBDA * var + (1 - EWMA_LAMBDA) * r2
        out.append(math.sqrt(var * 252))
    return out


def exposures(closes: list[float]) -> tuple[list[float | None], list[float | None]]:
    """(unclipped exposure, vol) per session. Before 252 sessions the composite
    averages only the signals that exist, as pandas' mean skips NaN."""
    vols = ewma_vols(closes)
    exp: list[float | None] = []
    for i, px in enumerate(closes):
        sigs = [_sign(px / closes[i - lb] - 1.0) for lb in LOOKBACKS.values() if i >= lb]
        vol = vols[i]
        if not sigs or not vol:
            exp.append(None)
            continue
        exp.append(sum(sigs) / len(sigs) * min(TARGET_VOL / vol, MAX_LEV))
    return exp, vols


def positions(closes: list[float]) -> tuple[list[float | None], list[float | None]]:
    """(position, vol) per session: the exposure clipped to [-1, 1]."""
    exp, vols = exposures(closes)
    return [None if e is None else max(-1.0, min(1.0, e)) for e in exp], vols


def percentile(series: list[float | None]) -> float | None:
    """Mid-rank of the last value within the last PCTL_WINDOW (pass exposures)."""
    window = [p for p in series if p is not None][-PCTL_WINDOW:]
    if len(window) < MIN_PCTL_SESSIONS:
        return None
    x = window[-1]
    below = sum(1 for p in window if p < x)
    equal = sum(1 for p in window if p == x)
    return (below + 0.5 * equal) / len(window) * 100


def flip_levels(closes: list[float]) -> dict[str, dict]:
    """The close each signal compares against today: above it the signal is
    long. distance_pct > 0 means the level is BELOW the price (a break would
    turn that signal short)."""
    spot = closes[-1]
    out = {}
    for name, lb in LOOKBACKS.items():
        level = closes[-1 - lb]
        out[name] = {"level": round(level, 2),
                     "distance_pct": round((spot / level - 1.0) * 100, 2),
                     "signal": _sign(spot / level - 1.0)}
    return out


def index_model(rows: list[tuple[str, float]]) -> dict:
    closes = [px for _, px in rows]
    if len(closes) < max(LOOKBACKS.values()) + VOL_PEAK_SESSIONS:
        raise QuoteError("history too short")
    exp, vols = exposures(closes)
    recent = vols[-VOL_PEAK_SESSIONS:]
    peak_i = max(range(len(recent)), key=lambda i: recent[i] or 0.0)
    peak = recent[peak_i] or 0.0
    vol = vols[-1] or 0.0
    return {
        "as_of": rows[-1][0],
        "close": round(closes[-1], 2),
        "position": round(max(-1.0, min(1.0, exp[-1])), 4),
        "exposure": round(exp[-1], 4),
        "percentile": None if (p := percentile(exp)) is None else round(p, 1),
        "vol": round(vol, 4),
        "vol_peak": round(peak, 4),
        "vol_peak_date": rows[len(rows) - VOL_PEAK_SESSIONS + peak_i][0],
        "vol_off_peak": round(1.0 - vol / peak, 4) if peak else 0.0,
        "flips": flip_levels(closes),
    }


# --- The three states -------------------------------------------------------

def classify(m: dict, vix: dict | None) -> dict:
    """{"state", "reason"} for one index. `vix` is {"vix", "vix3m", "ratio"}
    or None when it could not be read; then the two states that need it are
    not decided (a missing VIX must not read as "not inverted")."""
    pct = m["percentile"]
    flips = m["flips"]
    shorts = [n for n in ("1m", "3m", "6m") if flips[n]["signal"] < 0]
    below = [(n, f["distance_pct"]) for n, f in flips.items()
             if n != "12m" and f["distance_pct"] > 0]
    nearest = min(below, key=lambda x: x[1]) if below else None
    ratio = vix["ratio"] if vix else None

    if ratio is not None and ratio >= VIX_INVERTED and shorts:
        return {"state": "selling",
                "reason": f"VIX/VIX3M {ratio:.2f} 倒挂且"
                          f"{'、'.join(LOOKBACK_ZH[n] for n in shorts)}信号已翻空"}
    if pct is not None and pct >= LOADED_PCTL and nearest and nearest[1] < LOADED_FLIP_PCT:
        n, d = nearest
        cheap = (vix is not None and vix["vix"] < CHEAP_HEDGE_VIX)
        return {"state": "loaded",
                "reason": f"敞口第 {pct:.0f} 分位，离{LOOKBACK_ZH[n]}翻转位 "
                          f"{flips[n]['level']:.2f} 只有 {d:.1f}%"
                          + (f"；VIX {vix['vix']:.1f}，对冲便宜" if cheap else "")
                          + "；历史上之后 20 天跌 ≥5% 的概率低于平时，只作提示"}
    low = m["position"] <= EXHAUSTED_POS
    if (low and m["vol_off_peak"] >= VOL_DECLINE
            and ratio is not None and ratio < VIX_INVERTED):
        return {"state": "exhausted",
                "reason": f"仓位 {m['position']:+.2f}（已转空），"
                          f"波动率 {m['vol']:.0%} 比 "
                          f"{m['vol_peak_date'][5:].replace('-', '/')} 的峰值 "
                          f"{m['vol_peak']:.0%} 回落 {m['vol_off_peak']:.0%}，"
                          f"VIX/VIX3M {ratio:.2f} 未倒挂"}
    undecided = ratio is None and (shorts or low)
    return {"state": "unknown" if undecided else "neutral",
            "reason": "VIX 没取到，倒挂和回落判断不了" if undecided else ""}


def compute(now: float | None = None,
            fetch: Callable[..., list[tuple[str, float]]] = fetch_series) -> dict:
    """Fetch, model and classify. Raises QuoteError only when no index could
    be read; a missing VIX or one missing index is reported inside."""
    now = time.time() if now is None else now
    errors: list[str] = []
    vix = None
    try:
        v = dict(fetch(VIX, now, adjusted=False, days=40))
        v3 = dict(fetch(VIX3M, now, adjusted=False, days=40))
        common = sorted(set(v) & set(v3))
        if not common:
            raise QuoteError("VIX 和 VIX3M 没有同一天的收盘")
        d = common[-1]
        vix = {"as_of": d, "vix": round(v[d], 2), "vix3m": round(v3[d], 2),
               "ratio": round(v[d] / v3[d], 3)}
    except QuoteError as exc:
        errors.append(f"VIX: {exc}")
    indexes = {}
    for sym, label in INDEXES.items():
        try:
            m = index_model(fetch(sym, now))
        except QuoteError as exc:
            errors.append(f"{sym}: {exc}")
            continue
        indexes[sym] = {"label": label, **m, **classify(m, vix)}
    if not indexes:
        raise QuoteError("；".join(errors) or "no index read")
    return {"source": "Yahoo Finance", "fetched_at": now,
            "as_of": max(i["as_of"] for i in indexes.values()),
            "vix": vix, "indexes": indexes, "errors": errors}


# --- What the alerts endpoint shows ----------------------------------------

_TONE = {"selling": "red", "exhausted": "green"}     # loaded is a note, not an item
_ACTION = {
    "selling": "市场恐慌中（VIX 倒挂且趋势已转）：不加仓，按止损执行",
    "exhausted": "CTA 短期不会再大量卖；这不是买点，卖盘可能来自别处（2026-11 两次触发后都又跌了 5% 以上）",
}
_LOADED_NOTE = "CTA 满仓、离翻转位近（提示，不是报警）：真破位时机械卖盘最大，现在对冲成本低"


def market_section(market: dict | None, today: date) -> dict:
    """The `market` block of /api/risk/alerts, from the cached read.

    Items follow the account items' shape and key rule (rule + ticker, no
    number), so the same diff tells a new state from a standing one. A read
    older than STALE_DAYS raises no item — an old "exhausted" must not look
    like today's.
    """
    if not market or not market.get("indexes"):
        return {"as_of": "", "state": {}, "items": [],
                "notes": ["还没有市场数据（CTA/VIX），等下一次刷新"]}
    notes = [f"取数失败 {e}" for e in market.get("errors") or []]
    if market.get("last_error") and (market.get("tried_at") or 0) > (market.get("fetched_at") or 0):
        notes.append(f"最近一次刷新失败（{market['last_error']}），用的是上一次的数据")
    try:
        age = (today - date.fromisoformat(market["as_of"])).days
    except (KeyError, ValueError):
        age = STALE_DAYS + 1
    stale = age > STALE_DAYS
    if stale:
        notes.append(f"市场数据停在 {market.get('as_of')}，已过 {age} 天，不据此报警")
    items, state = [], {}
    for sym, m in market["indexes"].items():
        state[sym] = {
            "state": m["state"], "position": m["position"], "exposure": m.get("exposure"),
            "percentile": m["percentile"], "vol": m["vol"],
            "vol_off_peak": m["vol_off_peak"],
            "flips": {n: {"level": f["level"], "distance_pct": f["distance_pct"]}
                      for n, f in m["flips"].items()},
        }
        if m["state"] == "unknown":
            notes.append(f"{sym}: {m['reason']}")
        if m["state"] == "loaded" and not stale:
            notes.append(f"{sym} {_LOADED_NOTE}（{m['reason']}）")
        tone = _TONE.get(m["state"])
        if tone and not stale:
            items.append({"key": f"cta:{m['state']}:{sym}", "tone": tone,
                          "text": f"{sym} {_ACTION[m['state']]}（{m['reason']}）"})
    order = {"red": 0, "green": 1}
    items.sort(key=lambda it: order[it["tone"]])
    return {"as_of": market.get("as_of", ""), "vix": market.get("vix"),
            "state": state, "items": items, "notes": notes}


def needs_refresh(market: dict | None, now: float, ttl: float) -> bool:
    """Whether the cached read is older than `ttl` seconds. A failed attempt
    is stamped in `tried_at` and waits the same ttl/4 before trying again."""
    if not market:
        return True
    last = max(float(market.get("fetched_at") or 0), 0.0)
    tried = float(market.get("tried_at") or 0)
    if tried > last and now - tried < ttl / 4:
        return False
    return now - last >= ttl


def snapshot_for(market: Any) -> dict | None:
    return market if isinstance(market, dict) and market.get("indexes") else None

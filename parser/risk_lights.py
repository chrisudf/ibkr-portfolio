"""Risk lights for what the accounts hold: three yes/no facts per name.

The same three lights, lines and levels as watchlist-scanner's `risk_lights`
(its README, 「风险灯」), so a name reads the same here, in the scanner report
and in the TickerWing app:

  dd52      close is 15% or more under the highest close of the last 252 bars
  below200  close is under its 200-day simple average (None with < 200 bars)
  market    VIX above 25, or VIX/VIX3M at or above 1.0 (inverted); one light
            for every name, read from the CTA market cache (None without VIX)

Lit lights are counted (None is "not enough data" and is not counted):
0 = normal, 1 = watch, 2 or more = reduce.

What it means (watchlist 22 names, 2012-2026 daily): the chance of the
intraday low falling more than 10% within the next 20 trading days was
14% / 23% / 29% / 37% with 0 / 1 / 2 / 3 lights lit, while the average
20-day return was no lower. It says risk is up, not that a fall is coming,
and the lights come on after a decline: it is a cue to cut leverage or sell
puts further out, not to exit or go short.

Prices are Yahoo adjusted daily closes (cta_state.fetch_series); no account
data leaves.
"""
from __future__ import annotations

import math
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from . import cta_state
from .quotes import QuoteError

DD52_PCT = -15.0
DD52_BARS = 252
SMA_BARS = 200
VIX_LINE = 25.0
VIX_RATIO_LINE = 1.0
LEVELS = ("normal", "watch", "reduce")
LABELS = {"normal": "正常", "watch": "留意", "reduce": "降敞口"}
FETCH_DAYS = 400          # calendar days: comfortably more than 252 bars
MAX_SYMBOLS = 60
TTL_SEC = 3 * 3600


def _num(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def market_light(vix: dict | None) -> bool | None:
    """VIX above 25 or inverted; None when the VIX read is missing. A ratio
    that is missing alone does not hide a VIX that is already over 25."""
    if not isinstance(vix, dict):
        return None
    level, ratio = _num(vix.get("vix")), _num(vix.get("ratio"))
    if level is not None and level > VIX_LINE:
        return True
    if ratio is not None and ratio >= VIX_RATIO_LINE:
        return True
    if level is None or ratio is None:
        return None
    return False


def name_facts(rows: list[tuple[str, float]]) -> dict:
    """The per-name inputs from daily closes, oldest first."""
    closes = [c for _, c in rows if _num(c) is not None and c > 0]
    if not closes:
        raise QuoteError("没有收盘价")
    last = closes[-1]
    hi = max(closes[-DD52_BARS:])
    sma = sum(closes[-SMA_BARS:]) / SMA_BARS if len(closes) >= SMA_BARS else None
    return {
        "as_of": rows[-1][0], "close": round(last, 4), "bars": len(closes),
        "from_52w_high_pct": round((last / hi - 1) * 100, 2),
        "vs_sma200_pct": None if sma is None else round((last / sma - 1) * 100, 2),
    }


def lights(facts: dict | None, market: bool | None) -> dict:
    """{dd52, below200, market, count, level, label} for one name."""
    f = facts or {}
    dd = _num(f.get("from_52w_high_pct"))
    vs = _num(f.get("vs_sma200_pct"))
    out = {
        "dd52": None if dd is None else dd <= DD52_PCT,
        "below200": None if vs is None else vs < 0,
        "market": market,
    }
    n = sum(1 for v in out.values() if v)
    level = LEVELS[min(n, 2)]
    return {**out, "count": n, "level": level, "label": LABELS[level]}


def refresh(symbols: list[str], cache: dict | None, now: float | None = None, *,
            fetch: Callable[..., list[tuple[str, float]]] | None = None,
            ttl: float = TTL_SEC) -> dict:
    """The facts cache with every symbol fresh enough. A failed fetch keeps
    the last good facts for that name and records the error beside them."""
    now = time.time() if now is None else now
    fetch = fetch or cta_state.fetch_series
    names = dict((cache or {}).get("names") or {})
    due = [s for s in symbols
           if s not in names or now - float(names[s].get("tried_at") or 0) >= ttl]

    def one(sym: str) -> tuple[str, dict]:
        old = names.get(sym) or {}
        try:
            return sym, {**name_facts(fetch(sym, now, days=FETCH_DAYS)),
                         "tried_at": now, "error": ""}
        except (QuoteError, ValueError) as exc:
            return sym, {**old, "tried_at": now, "error": str(exc)}

    if due:
        with ThreadPoolExecutor(max_workers=min(6, len(due))) as pool:
            names.update(pool.map(one, due))
    return {"names": names}


def section(symbols: list[str], cache: dict | None, vix: dict | None) -> dict:
    """What GET /api/risk/lights answers: one row per held name, worst first."""
    market = market_light(vix)
    names = (cache or {}).get("names") or {}
    rows, notes = [], []
    for sym in symbols:
        f = names.get(sym) or {}
        if f.get("error"):
            notes.append(f"{sym}: {f['error']}" + ("（用上一次的数据）" if "close" in f else ""))
        if "close" not in f:
            continue
        rows.append({"symbol": sym, "as_of": f.get("as_of", ""), "close": f.get("close"),
                     "from_52w_high_pct": f.get("from_52w_high_pct"),
                     "vs_sma200_pct": f.get("vs_sma200_pct"),
                     **lights(f, market)})
    rows.sort(key=lambda r: (-r["count"], r["symbol"]))
    if market is None:
        notes.append("大盘灯：VIX/VIX3M 没取到，不计数（别当成灭）")
    return {"market": {"on": market, "vix": vix}, "rows": rows, "notes": notes,
            "lines": {"dd52_pct": DD52_PCT, "sma_bars": SMA_BARS,
                      "vix": VIX_LINE, "vix_ratio": VIX_RATIO_LINE}}

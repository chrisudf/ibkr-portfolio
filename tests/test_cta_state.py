# -*- coding: utf-8 -*-
"""CTA replica + VIX term structure → the market block of /api/risk/alerts.

No network: every fetch is a fake. The model itself was checked against
cta-replicator's pandas implementation on random series (max difference
1e-14); the tests below pin the same arithmetic by hand so a change shows up
without pandas installed.
"""
from __future__ import annotations

import json
import math
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402
from parser import cta_state as cs  # noqa: E402
from parser.quotes import QuoteError  # noqa: E402

NY_WINTER = -5 * 3600


def _ts(day: str, hour_utc: int) -> int:
    y, m, d = map(int, day.split("-"))
    return int(datetime(y, m, d, hour_utc, tzinfo=timezone.utc).timestamp())


def _chart(rows, adj=None, period=None):
    res = {
        "meta": {"gmtoffset": NY_WINTER},
        "timestamp": [ts for ts, _ in rows],
        "indicators": {"quote": [{"close": [px for _, px in rows]}]},
    }
    if adj is not None:
        res["indicators"]["adjclose"] = [{"adjclose": adj}]
    if period:
        res["meta"]["currentTradingPeriod"] = {"regular": {"start": period[0], "end": period[1]}}
    return {"chart": {"error": None, "result": [res]}}


# --- Parsing ----------------------------------------------------------------

def test_parse_reads_adjclose_and_drops_the_unsettled_session():
    rows = [(_ts("2026-11-27", 14), 100.0), (_ts("2026-11-30", 14), 101.0),
            (_ts("2026-12-01", 14), 99.0)]
    payload = _chart(rows, adj=[90.0, 91.0, 89.0],
                     period=(_ts("2026-12-01", 14), _ts("2026-12-01", 21)))
    during = _ts("2026-12-01", 20)
    assert cs.parse_series(payload, during) == [("2026-11-27", 90.0), ("2026-11-30", 91.0)]
    # Closed, but the print has not settled: still dropped.
    assert len(cs.parse_series(payload, _ts("2026-12-01", 21) + 60)) == 2
    settled = _ts("2026-12-01", 21) + cs.SETTLE_SEC
    assert cs.parse_series(payload, settled)[-1] == ("2026-12-01", 89.0)
    # VIX has no dividends: raw closes.
    assert cs.parse_series(payload, settled, adjusted=False)[-1] == ("2026-12-01", 99.0)


def test_parse_refuses_a_series_without_adjclose():
    with pytest.raises(QuoteError):
        cs.parse_series(_chart([(_ts("2026-11-30", 14), 1.0)]), 0)


# --- The model --------------------------------------------------------------

def test_ewma_is_the_riskmetrics_recursion_seeded_with_the_first_return():
    closes = [100.0, 102.0, 101.0, 104.0]
    r = [c / p - 1 for p, c in zip(closes, closes[1:])]
    var = r[0] ** 2
    want = [None, math.sqrt(var * 252)]
    for x in r[1:]:
        var = 0.94 * var + 0.06 * x ** 2
        want.append(math.sqrt(var * 252))
    assert cs.ewma_vols(closes) == pytest.approx(want)


def test_position_is_signal_times_capped_leverage():
    # A steady 0.1% a day: every signal long, vol ~1.6% -> leverage capped at 2,
    # position clipped at +1. A steady fall is the mirror image.
    up = [100 * 1.001 ** i for i in range(300)]
    pos, vols = cs.positions(up)
    assert pos[-1] == 1.0 and vols[-1] < cs.TARGET_VOL / cs.MAX_LEV
    down = [100 * 0.999 ** i for i in range(300)]
    assert cs.positions(down)[0][-1] == -1.0


def test_position_with_uncapped_leverage_and_mixed_signals():
    # Long-term up, last month down: 3 of 4 signals long -> composite 0.5.
    closes = [100 * 1.004 ** i for i in range(280)]
    closes += [closes[-1] * (0.97 if i % 2 else 1.02) for i in range(1)]
    closes += [closes[-1] * 0.995 ** i for i in range(1, 22)]
    pos, vols = cs.positions(closes)
    sigs = [1 if closes[-1] > closes[-1 - lb] else -1 for lb in cs.LOOKBACKS.values()]
    want = max(-1, min(1, sum(sigs) / 4 * min(cs.TARGET_VOL / vols[-1], cs.MAX_LEV)))
    assert pos[-1] == pytest.approx(want)


def test_exposure_is_unclipped_and_position_is_its_clip():
    up = [100 * 1.001 ** i for i in range(300)]
    exp, vols = cs.exposures(up)
    assert exp[-1] == pytest.approx(cs.MAX_LEV)          # 4/4 long x leverage cap 2
    assert cs.positions(up)[0][-1] == 1.0


def test_loaded_can_fire_when_the_position_sits_at_its_cap_for_long():
    # Half the window clipped at +1 (as SPY): the clipped position's mid-rank
    # tops out near 75 and loaded (>= 90) could never fire; the exposure's can.
    pos_like = [0.0] * 1260 + [1.0] * 1260
    assert cs.percentile(pos_like) < cs.LOADED_PCTL
    exp_like = [0.0] * 1260 + [1.0 + i / 1260 for i in range(1260)]
    assert cs.percentile(exp_like) > 99


def test_percentile_is_mid_rank_over_the_window():
    pos = [None] * 5 + [0.0] * 200 + [1.0] * 100 + [0.5]
    # 200 below, 1 equal (itself), window 301
    assert cs.percentile(pos) == pytest.approx((200 + 0.5) / 301 * 100)
    assert cs.percentile([0.1] * 100) is None
    long = [-1.0] * 3000 + [1.0] * 2520
    assert cs.percentile(long) == pytest.approx(50.0)   # window drops the old -1s


def test_flip_levels_sign_convention():
    closes = [float(i) for i in range(1, 300)]
    f = cs.flip_levels(closes)
    assert f["1m"]["level"] == closes[-22] and f["1m"]["distance_pct"] > 0
    assert f["1m"]["signal"] == 1.0


# --- The three states -------------------------------------------------------

def _model(pct, flips, off_peak=0.0, vol=0.2, pos=0.0):
    names = list(cs.LOOKBACKS)
    return {"percentile": pct, "position": pos, "vol": vol, "vol_peak": vol / (1 - off_peak) if off_peak < 1 else vol,
            "vol_peak_date": "2026-11-23", "vol_off_peak": off_peak,
            "flips": {n: {"level": 100.0, "distance_pct": d, "signal": 1.0 if d > 0 else -1.0}
                      for n, d in zip(names, flips)}}


VIX_OK = {"vix": 18.0, "vix3m": 20.0, "ratio": 0.9}
VIX_INV = {"vix": 30.0, "vix3m": 25.0, "ratio": 1.2}


def test_selling_needs_inversion_and_a_turned_trend():
    m = _model(50, [-2, 3, 5, 10])
    assert cs.classify(m, VIX_INV)["state"] == "selling"
    assert cs.classify(m, VIX_OK)["state"] == "neutral"
    # Inverted but the trend has not turned: vol shock only, not this state.
    assert cs.classify(_model(50, [2, 3, 5, 10]), VIX_INV)["state"] == "neutral"
    # Exactly 1.0 counts as inverted.
    assert cs.classify(m, {**VIX_INV, "ratio": 1.0})["state"] == "selling"


def test_loaded_is_high_percentile_close_above_a_flip():
    assert cs.classify(_model(95, [5, 2.5, 8, 20]), VIX_OK)["state"] == "loaded"
    assert cs.classify(_model(95, [5, 3.0, 8, 20]), VIX_OK)["state"] == "neutral"
    assert cs.classify(_model(89, [5, 2.5, 8, 20]), VIX_OK)["state"] == "neutral"
    # The 12-month flip does not count: it is the slow one.
    assert cs.classify(_model(95, [5, 6, 8, 1]), VIX_OK)["state"] == "neutral"
    cheap = cs.classify(_model(95, [5, 2.5, 8, 20]), {**VIX_OK, "vix": 13.0})
    assert "对冲便宜" in cheap["reason"]


def test_exhausted_needs_a_short_position_vol_off_peak_and_no_inversion():
    ex = cs.classify(_model(12, [-8, -8, -11, 7], 0.07, pos=-0.2), VIX_OK)
    assert ex["state"] == "exhausted" and "仓位 -0.20（已转空）" in ex["reason"]
    assert cs.classify(_model(12, [-8, -8, -11, 7], 0.04, pos=-0.6), VIX_OK)["state"] == "neutral"
    assert cs.classify(_model(12, [-8, -8, -11, 7], 0.07, pos=-0.6), VIX_INV)["state"] == "selling"


def test_flat_position_at_a_low_percentile_is_not_exhausted():
    # 2026-03-11 SPY: position 0.00 ranked low (the model is long ~77% of days)
    # yet sold down to -0.57 by 3/25. A low rank is "not long", not "sold out".
    assert cs.classify(_model(5, [-8, -8, -11, 7], 0.07, pos=0.0), VIX_OK)["state"] == "neutral"
    assert cs.classify(_model(5, [-8, -8, -11, 7], 0.07, pos=-0.19), VIX_OK)["state"] == "neutral"


def test_missing_vix_is_unknown_not_all_clear():
    out = cs.classify(_model(12, [-8, -8, -11, 7], 0.07, pos=-0.6), None)
    assert out["state"] == "unknown" and "VIX" in out["reason"]
    # Loaded does not need the VIX.
    assert cs.classify(_model(95, [5, 2.5, 8, 20]), None)["state"] == "loaded"


# --- compute / market_section -----------------------------------------------

def _rows(closes, start="2016-01-04"):
    d0 = date.fromisoformat(start)
    return [((d0 + timedelta(days=i)).isoformat(), c) for i, c in enumerate(closes)]


def test_compute_reports_a_missing_vix_inside_and_fails_only_with_no_index():
    series = _rows([100 * 1.001 ** i for i in range(400)])

    def fetch(sym, now, **kw):
        if sym.startswith("^"):
            raise QuoteError("HTTP 429")
        return series

    out = cs.compute(0, fetch)
    assert out["vix"] is None and out["errors"] and set(out["indexes"]) == {"QQQ", "SPY"}
    with pytest.raises(QuoteError):
        cs.compute(0, lambda *a, **k: (_ for _ in ()).throw(QuoteError("down")))


def _market(state="exhausted", as_of="2026-11-30"):
    m = {"label": "x", "as_of": as_of, "close": 1, "position": -0.18, "percentile": 12.0,
         "vol": 0.42, "vol_peak": 0.45, "vol_peak_date": "2026-11-23", "vol_off_peak": 0.07,
         "flips": {n: {"level": 1.0, "distance_pct": 1.0, "signal": 1.0} for n in cs.LOOKBACKS},
         "state": state, "reason": "r"}
    return {"as_of": as_of, "fetched_at": 1, "vix": VIX_OK, "errors": [],
            "indexes": {"QQQ": m, "SPY": {**m, "state": "selling"}}}


def test_market_section_keys_tones_and_order():
    sec = cs.market_section(_market(), date(2026, 12, 1))
    assert [(i["key"], i["tone"]) for i in sec["items"]] == [
        ("cta:selling:SPY", "red"), ("cta:exhausted:QQQ", "green")]
    assert sec["state"]["QQQ"]["state"] == "exhausted" and not sec["notes"]


def test_loaded_is_a_note_never_an_item():
    mk = _market()
    mk["indexes"]["QQQ"]["state"] = "loaded"
    sec = cs.market_section(mk, date(2026, 12, 1))
    assert [i["key"] for i in sec["items"]] == ["cta:selling:SPY"]
    assert sec["state"]["QQQ"]["state"] == "loaded"
    assert any(n.startswith("QQQ CTA 满仓") and "不是报警" in n for n in sec["notes"])
    stale = cs.market_section({**mk, "as_of": "2026-11-20"}, date(2026, 12, 1))
    assert not any("满仓" in n for n in stale["notes"])


def test_stale_market_raises_nothing_and_says_why():
    sec = cs.market_section(_market(as_of="2026-11-20"), date(2026, 12, 1))
    assert sec["items"] == [] and any("11-20" in n for n in sec["notes"])
    empty = cs.market_section(None, date(2026, 12, 1))
    assert empty["items"] == [] and empty["notes"]


def test_needs_refresh_ttl_and_backoff_after_a_failure():
    assert cs.needs_refresh(None, 100, 60)
    assert not cs.needs_refresh({"fetched_at": 100}, 150, 60)
    assert cs.needs_refresh({"fetched_at": 100}, 160, 60)
    failed = {"fetched_at": 100, "tried_at": 200}
    assert not cs.needs_refresh(failed, 210, 60)      # within ttl/4 of the failure
    assert cs.needs_refresh(failed, 216, 60)


# --- Endpoints ----------------------------------------------------------------

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "UPLOAD_DIR", tmp_path)
    monkeypatch.setattr(app_module, "LEGACY_STATE_FILE", tmp_path / "portfolio.json")
    monkeypatch.setattr(app_module, "MARKET_CACHE", tmp_path / ".market_cache.json")
    return app_module.app.test_client(), tmp_path


def test_alerts_read_the_cache_and_never_fetch(client, monkeypatch):
    c, d = client
    monkeypatch.setattr(cs, "compute", lambda *a, **k: pytest.fail("alerts must not fetch"))
    today = datetime.now(timezone.utc).date().isoformat()
    (d / ".market_cache.json").write_text(json.dumps(_market(as_of=today)), encoding="utf-8")
    out = c.get("/api/risk/alerts").get_json()
    assert [i["key"] for i in out["market"]["items"]] == ["cta:selling:SPY", "cta:exhausted:QQQ"]


def test_market_endpoint_refreshes_once_and_keeps_last_good_on_failure(client, monkeypatch):
    c, d = client
    calls = []
    today = datetime.now(timezone.utc).date().isoformat()

    def ok(now=None):
        calls.append(now)
        return {**_market(as_of=today), "fetched_at": now}

    monkeypatch.setattr(cs, "compute", ok)
    assert c.get("/api/market/cta").get_json()["state"]["QQQ"]["state"] == "exhausted"
    c.get("/api/market/cta")
    assert len(calls) == 1                         # second call inside the TTL

    monkeypatch.setattr(cs, "compute", lambda *a, **k: (_ for _ in ()).throw(QuoteError("429")))
    app_module._refresh_market(force=True)
    out = c.get("/api/market/cta").get_json()
    assert out["state"]["QQQ"]["state"] == "exhausted"
    assert any("429" in n for n in out["notes"])


# --- Shared golden answers (cta-replicator is the reference) ----------------

GOLDEN = json.loads((Path(__file__).parent / "fixtures" / "cta_golden.json")
                    .read_text(encoding="utf-8"))


@pytest.mark.parametrize("want", GOLDEN["checks"], ids=lambda w: w["date"])
def test_matches_cta_replicator_golden(want):
    """tests/fixtures/cta_golden.json comes from cta-replicator's
    tools/make_cta_golden.py and is the same file in watchlist-scanner. A
    failure here means this copy of the model drifted from the other two. To
    change the model on purpose, regenerate it there and copy the file over."""
    rows = list(zip(GOLDEN["dates"], GOLDEN["closes"]))
    m = cs.index_model(rows[:want["n"]])
    assert cs.classify(m, want["vix"])["state"] == want["state"]
    # index_model rounds to 4 / 1 decimals; tolerances follow that rounding
    for k, tol in (("position", 6e-5), ("exposure", 6e-5),
                   ("percentile", 0.06), ("vol_off_peak", 6e-5)):
        assert m[k] == pytest.approx(want[k], abs=tol), k
    for n, f in want["flips"].items():
        assert m["flips"][n]["level"] == pytest.approx(f["level"], abs=0.006)
        assert m["flips"][n]["distance_pct"] == pytest.approx(f["distance_pct"], abs=0.006)
        assert m["flips"][n]["signal"] == f["signal"]

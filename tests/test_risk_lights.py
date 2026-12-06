"""Risk lights (parser/risk_lights.py) and GET /api/risk/lights.

The lines must match watchlist-scanner's `risk_lights`: 52-week-high close
drawdown <= -15%, close under the 200-day average, VIX > 25 or VIX/VIX3M >= 1.
"""
from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app as app_module  # noqa: E402
from parser import risk_lights as rl  # noqa: E402
from parser.quotes import QuoteError  # noqa: E402


def _rows(closes):
    d0 = date(2025, 1, 1)
    return [((d0 + timedelta(days=i)).isoformat(), float(c)) for i, c in enumerate(closes)]


# --- The lights ---------------------------------------------------------------

@pytest.mark.parametrize("vix,want", [
    ({"vix": 25.0, "ratio": 0.99}, False),     # on the line is not over it
    ({"vix": 25.01, "ratio": 0.8}, True),
    ({"vix": 18.0, "ratio": 1.0}, True),       # inversion at exactly 1.0
    ({"vix": 30.0, "ratio": None}, True),      # a VIX over 25 needs no ratio
    ({"vix": 18.0, "ratio": None}, None),      # cannot rule out inversion
    ({"vix": float("nan"), "ratio": 0.9}, None),
    (None, None),
])
def test_market_light(vix, want):
    assert rl.market_light(vix) is want


def test_name_facts_use_252_bars_and_the_200_day_average():
    # an old high outside the 252-bar window must not count
    closes = [500] + [100] * 260 + [84]
    f = rl.name_facts(_rows(closes))
    assert f["from_52w_high_pct"] == -16.0
    assert f["vs_sma200_pct"] == pytest.approx((84 / ((100 * 199 + 84) / 200) - 1) * 100, abs=0.01)
    assert f["bars"] == 262


def test_short_history_leaves_the_trend_light_undecided():
    f = rl.name_facts(_rows([100] * 150 + [80]))
    out = rl.lights(f, False)
    assert out["dd52"] is True and out["below200"] is None
    assert (out["count"], out["level"], out["label"]) == (1, "watch", "留意")


def test_drawdown_edge_and_levels():
    at_line = {"from_52w_high_pct": -15.0, "vs_sma200_pct": -0.1}
    assert rl.lights(at_line, True) == {"dd52": True, "below200": True, "market": True,
                                        "count": 3, "level": "reduce", "label": "降敞口"}
    calm = {"from_52w_high_pct": -14.99, "vs_sma200_pct": 0.0}
    assert rl.lights(calm, None)["level"] == "normal"
    assert rl.lights(calm, None)["market"] is None      # undecided, not "off"


def test_refresh_keeps_last_good_facts_on_failure_and_honours_ttl():
    calls = []

    def ok(sym, now, days):
        calls.append(sym)
        return _rows([100] * 260)

    c1 = rl.refresh(["AAA", "BBB"], None, now=1000, fetch=ok)
    assert sorted(calls) == ["AAA", "BBB"]
    rl.refresh(["AAA", "BBB"], c1, now=1000 + rl.TTL_SEC - 1, fetch=ok)
    assert len(calls) == 2                                  # inside the TTL

    def boom(sym, now, days):
        raise QuoteError(f"{sym}: HTTP 429")

    c2 = rl.refresh(["AAA"], c1, now=1000 + rl.TTL_SEC, fetch=boom)
    assert c2["names"]["AAA"]["close"] == 100.0
    out = rl.section(["AAA", "CCC"], c2, {"vix": 18, "ratio": 0.9})
    assert [r["symbol"] for r in out["rows"]] == ["AAA"]
    assert any("429" in n and "上一次" in n for n in out["notes"])


def test_section_sorts_worst_first_and_flags_missing_vix():
    cache = {"names": {
        "AAA": {"close": 1, "from_52w_high_pct": -5, "vs_sma200_pct": 3},
        "BBB": {"close": 1, "from_52w_high_pct": -30, "vs_sma200_pct": -9},
    }}
    out = rl.section(["AAA", "BBB"], cache, None)
    assert [r["symbol"] for r in out["rows"]] == ["BBB", "AAA"]
    assert out["market"]["on"] is None
    assert any("不计数" in n for n in out["notes"])


# --- Endpoint -----------------------------------------------------------------

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "UPLOAD_DIR", tmp_path)
    monkeypatch.setattr(app_module, "LEGACY_STATE_FILE", tmp_path / "portfolio.json")
    monkeypatch.setattr(app_module, "MARKET_CACHE", tmp_path / ".market_cache.json")
    monkeypatch.setattr(app_module, "RISK_LIGHTS_CACHE", tmp_path / ".risk_lights_cache.json")
    return app_module.app.test_client(), tmp_path


def test_held_symbols_skip_cash_parking_and_flat_lines():
    accounts = {
        "U1": {"stocks": [{"symbol": "BOXX", "quantity": 10}, {"symbol": "nvda", "quantity": 5},
                          {"symbol": "OLD", "quantity": 0}],
               "options": [{"underlying": "SOXL"}, {"underlying": ""}]},
        "U2": {"stocks": [], "options": [{"underlying": "TQQQ"}, {"underlying": "bad sym!"}]},
    }
    assert app_module._held_symbols(accounts) == ["NVDA", "SOXL", "TQQQ"]


def test_endpoint_lights_held_names_with_the_cached_vix(client, monkeypatch):
    c, d = client
    monkeypatch.setattr(app_module, "_load_all_accounts", lambda **k: {
        "U1": {"stocks": [], "options": [{"underlying": "SOXL"}]}})
    monkeypatch.setattr(app_module, "_refresh_market",
                        lambda force=False: {"vix": {"vix": 27.0, "ratio": 0.95}})
    fetched = []

    def fake(sym, now, days):
        fetched.append((sym, days))
        return _rows([100] * 260 + [80])

    monkeypatch.setattr(rl.cta_state, "fetch_series", fake)
    out = c.get("/api/risk/lights").get_json()
    assert fetched == [("SOXL", rl.FETCH_DAYS)]
    row, = out["rows"]
    assert (row["symbol"], row["dd52"], row["below200"], row["market"]) == ("SOXL", True, True, True)
    assert row["level"] == "reduce" and out["market"]["on"] is True
    # the cache holds prices only, no account data
    cached = json.loads((d / ".risk_lights_cache.json").read_text(encoding="utf-8"))
    assert list(cached["names"]) == ["SOXL"]
    c.get("/api/risk/lights")
    assert len(fetched) == 1                                # cached inside the TTL


def test_names_past_the_cap_are_named_not_dropped_silently(client, monkeypatch):
    c, _ = client
    monkeypatch.setattr(rl, "MAX_SYMBOLS", 1)
    monkeypatch.setattr(app_module, "_load_all_accounts", lambda **k: {
        "U1": {"stocks": [], "options": [{"underlying": "AAA"}, {"underlying": "BBB"}]}})
    monkeypatch.setattr(app_module, "_refresh_market", lambda force=False: None)
    monkeypatch.setattr(rl.cta_state, "fetch_series", lambda sym, now, days: _rows([100] * 260))
    out = c.get("/api/risk/lights").get_json()
    assert [r["symbol"] for r in out["rows"]] == ["AAA"]
    assert any("BBB" in n and "没算" in n for n in out["notes"])

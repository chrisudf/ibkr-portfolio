"""Regression cases for statement coverage, pricing and local mail identity."""
import json

import pytest

import app
from parser import notify
from parser.risk_alerts import evaluate

A, B = "U1230011", "U1239911"  # Same display mask, distinct synthetic accounts
PUT = {"underlying": "ABC", "quantity": -2, "strike": 100, "right": "P",
       "expiry": "15JAN27", "multiplier": 100, "cost_basis": -100, "value": -100}
CALL = {**PUT, "underlying": "NVDA", "quantity": 1, "right": "C"}
CACHE = {"closes": {"2026-11-24": {"NVDA": {"close": 110}}}}


def book(*options, day=24, end=10_000, **quality):
    return {
        "nav": {"total": end, "cash": end},
        "nav_history": [{"date": f"2026-11-{d}", "total": 10_000 if d < day else end}
                        for d in range(day - 4, day + 1)],
        "options": list(options),
        "data_quality": {"nav_present": True, "flows_complete": True,
                         "positions_complete": True, **quality},
    }


def verdict(accounts, cache=None):
    return evaluate(accounts, {}, {"symbols": {}}, cache, internal=True)


def test_sibling_prices_only_apply_on_the_same_report_date():
    older = {**book(day=23), "stocks": [{"symbol": "NVDA", "close_price": 90}]}
    b = book(CALL)
    solo = verdict({B: b}, CACHE)["accounts"][0]
    assert solo["items"][0]["key"] == "line:cluster" and "1.10x" in solo["items"][0]["text"]
    for accounts in ({A: older, B: b}, {B: b, A: older}):
        assert verdict(accounts, CACHE)["accounts"][1] == solo
    # A named statement period can provide the date without an equity curve.
    same = {**older, "nav_history": [], "statement": {"Period": "November 24, 2026"}}
    assert verdict({A: same, B: b}, CACHE)["accounts"][1]["items"] == []
    # Without a reliable date, neither account lends its marks to the other.
    old = {**older, "nav_history": [], "stocks": [{"symbol": "NVDA", "close_price": 120}]}
    assert verdict({A: old, B: {**b, "nav_history": []}}, CACHE)["accounts"][1]["items"] == []


def test_missing_cash_ledger_is_not_an_empty_ledger():
    data = book(end=7000, flows_complete=False)
    row = verdict({A: data})["accounts"][0]
    assert row["items"] == [] and row["level"] == "amber" and "回撤未判" in row["brief"]
    assert verdict({A: book(end=7000)})["accounts"][0]["items"][0]["key"] == "breaker:2"
    data["data_quality"]["flows_complete"] = True
    data["cash_flows"] = [{"date": "2026-11-24", "amount": -3000}]
    assert verdict({A: data})["accounts"][0]["level"] == "ok"


def test_unreadable_shorts_keep_other_hits_and_never_report_all_clear():
    unreadable = {**PUT, "right": ""}
    partial = verdict({A: book(unreadable, positions_complete=False)})
    assert "2 张卖出合约未判" in partial["accounts"][0]["brief"]
    for options in ([unreadable], [PUT, unreadable]):
        row = verdict({A: book(*options)})["accounts"][0]
        assert row["level"] == ("red" if len(options) == 2 else "amber")
        assert "2 张卖出合约未判" in row["brief"] and "线内" not in row["brief"]
        assert len(row["items"]) == (3 if len(options) == 2 else 0)


@pytest.mark.parametrize("partial", [
    book(positions_complete=False),
    book({**PUT, "strike": 0}),
    book(PUT, nav_present=False),
])
def test_unknown_exposure_cannot_clear_or_repeat_a_previous_alarm(partial):
    known = verdict({A: book(PUT)})
    _, state = notify.plan(None, known)
    original = state["keys"]
    assert len(original) == 3
    gap = verdict({A: partial})
    mail, state = notify.plan(state, gap)
    assert "未判" in mail["text"] and not mail["cleared"] and not mail["standing"]
    assert state["keys"] == original and not state["pending_cleared"]
    mail, state = notify.plan(state, gap)
    assert mail is None
    mail, state = notify.plan(state, known)
    assert mail is None and state["keys"] == original
    _, state = notify.plan(state, gap)
    _, state = notify.plan(state, verdict({A: book()}))
    assert state["keys"] == [] and state["pending_cleared"] == original


def test_only_affected_rules_wait_for_recovery():
    _, state = notify.plan(None, verdict({A: book(PUT, end=7000)}))
    mail, state = notify.plan(state, verdict({A: book(flows_complete=False)}))
    assert len(mail["cleared"]) == 3
    assert len(state["keys"]) == 1 and state["keys"][0].endswith("|breaker:2")
    _, state = notify.plan(state, verdict({A: book()}))
    assert state["pending_cleared"][0].endswith("|breaker:2")
    row = verdict({A: book(end=7000, positions_complete=False)})["accounts"][0]
    assert row["level"] == "red" and "持仓" in row["brief"] and "只减不加" in row["brief"]


def test_collisions_keep_separate_stable_keys_even_when_sibling_disappears():
    both = {A: book(PUT), B: book(PUT)}
    assert len(notify.flatten(evaluate(both, {}, {"symbols": {}}))) == 6
    mail, state = notify.plan(None, verdict(both))
    assert len(state["keys"]) == 6
    assert len({r["where"] for r in mail["standing"]}) == 2
    assert all(acct not in json.dumps((mail, state)) for acct in both)
    # Seeing just B does not assert that A recovered.
    mail, state = notify.plan(state, verdict({B: book(PUT)}))
    assert mail is None and not state["pending_cleared"]
    _, state = notify.plan(state, verdict({B: book(PUT), A: book()}))
    assert len(state["pending_cleared"]) == 3
    assert state["keys"] == sorted(notify.flatten(verdict({B: book(PUT)})))
    market = {"items": [{"key": "cta:test", "tone": "amber", "text": "test"}]}
    mail, _ = notify.plan(state, {**verdict({B: book(PUT)}), "market": market})
    assert all("账户 1" in row["where"] for row in mail["cleared"])
    mail, state = notify.plan(state, verdict(both))
    assert len(mail["new"]) == len(mail["standing"]) == 3 and not mail["cleared"]


def test_legacy_masked_state_upgrades_without_replaying_existing_alerts():
    _, legacy = notify.plan(None, evaluate({A: book(PUT)}, {}, {"symbols": {}}))
    assert all(k.startswith("U123**11|") for k in legacy["keys"])
    mail, state = notify.plan(legacy, verdict({A: book(PUT)}))
    assert mail is None and len(state["keys"]) == 3 and not state["pending_cleared"]
    mail, state = notify.plan(legacy, verdict({A: book(PUT), B: book(PUT)}))
    assert len(mail["new"]) == len(mail["standing"]) == 3 and len(state["keys"]) == 6
    assert not mail["cleared"]


def test_notification_scope_is_private(monkeypatch):
    accounts = {A: book(PUT), B: book(PUT)}
    monkeypatch.setattr(app, "_load_all_accounts", lambda **kwargs: accounts)
    for name in ("_read_market_cache", "_read_risk_settings", "_read_position_settings",
                 "_read_quotes_cache"):
        monkeypatch.setattr(app, name, lambda: {})
    alerts, status = app._risk_alerts_payload()
    assert status == 200
    refs = {a["_scope"] for a in alerts["accounts"]}
    assert len(refs) == 2
    public = app.app.test_client().get("/api/risk/alerts").get_data(as_text=True)
    mail, _ = notify.plan(None, alerts)
    for private in [A, B, "_scope", *refs]:
        assert private not in public + mail["text"] + mail["subject"]


def test_actual_dashboard_and_mail_agree_on_dated_and_partial_books():
    """The existing random parity suite covers core maths. Also exercise the
    actual date selection and coverage wrappers on each side of that maths."""
    from pathlib import Path
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("Node required to check dashboard parity")
    older = {**book(day=23), "stocks": [{"symbol": "NVDA", "close_price": 90, "value": 90}]}
    cases = [{A: older, B: b} for b in (
        book(CALL), book(CALL, flows_complete=False, end=7000),
        book(PUT, end=7000), book(end=7000, flows_complete=False),
        book({**PUT, "right": ""}, positions_complete=False), book(),
    )]
    script = """
const fs = require("node:fs"), vm = require("node:vm");
const {cases, quotes} = JSON.parse(fs.readFileSync(0, "utf8"));
const context = vm.createContext({document: {addEventListener() {}, getElementById() { return {}; }}});
for (const name of ["dashboard", "risk", "delta"]) {
  vm.runInContext(fs.readFileSync("static/js/" + name + ".js", "utf8"), context);
}
const ref = vm.runInContext("currentDataRef", context);
const results = [];
context.renderRiskVerdict = cols => results.push([cols[0].verdict.level, cols[0].brief]);
context.renderProfitPanel = context.renderRiskTable = context.renderRiskCash = () => {};
for (const accounts of cases) {
  Object.assign(ref, {allAccounts: accounts, selected: Object.keys(accounts)[1],
    positionSettings: {symbols: {}}, underlyingCloses: quotes});
  context.renderRiskGate();
}
console.log(JSON.stringify(results));
"""
    js = subprocess.run([node, "-e", script], cwd=Path(__file__).resolve().parents[1],
                        input=json.dumps({"cases": cases, "quotes": CACHE}),
                        text=True, encoding="utf-8", check=True, capture_output=True, timeout=15)
    rows = [verdict(accts, CACHE)["accounts"][1] for accts in cases]
    assert json.loads(js.stdout) == [[r["level"], r["brief"]] for r in rows]

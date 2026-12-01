# -*- coding: utf-8 -*-
"""The risk mail: what is new, what mails, what waits, and the Resend call.

No network: the sender is a fake. Account ids and positions are fake (the
repo is public).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402
from parser import notify  # noqa: E402

PUT_AMBER = {"key": "put:amber:XYZ:18DEC26:50", "tone": "amber", "text": "XYZ 12/18 50P 平仓价是权利金的 2.1 倍（预警线 2.0 倍）"}
PUT_RED = {"key": "put:red:XYZ:18DEC26:50", "tone": "red", "text": "XYZ 12/18 50P 平仓价是权利金的 3.2 倍（止损线 3.0 倍）"}
BREAKER = {"key": "breaker:1", "tone": "red", "text": "近 30 日回撤 −12.0%，到断路器：停卖 put"}
CTA = {"key": "cta:exhausted:QQQ", "tone": "green", "text": "QQQ CTA 卖盘基本卖完（…）"}


def alerts(items=(), market=(), acct="U111**11"):
    return {"accounts": [{"id": acct, "label": "", "items": list(items)}],
            "notes": [], "market": {"items": list(market), "notes": []}}


def test_first_look_mails_the_standing_set_as_a_baseline():
    mail, state = notify.plan(None, alerts([PUT_AMBER], [CTA]))
    assert "已开启" in mail["subject"] and "2 条" in mail["subject"]
    assert "XYZ 12/18 50P" in mail["text"] and "QQQ" in mail["text"]
    assert state["keys"] == ["U111**11|put:amber:XYZ:18DEC26:50", "market|cta:exhausted:QQQ"]


def test_nothing_new_is_quiet_and_moving_numbers_do_not_mail():
    _, state = notify.plan(None, alerts([PUT_AMBER]))
    moved = {**PUT_AMBER, "text": PUT_AMBER["text"].replace("2.1", "2.6")}
    mail, state2 = notify.plan(state, alerts([moved]))
    assert mail is None and state2["keys"] == state["keys"]


def test_escalation_is_a_new_key_and_the_red_leads_the_subject():
    _, state = notify.plan(None, alerts([PUT_AMBER]))
    mail, _ = notify.plan(state, alerts([PUT_RED, BREAKER], [CTA]))
    assert mail["subject"].startswith("【风险提醒】🔴")
    assert "等 3 条" in mail["subject"]
    assert [r["key"].split("|")[1] for r in mail["new"]] == [
        "breaker:1", "put:red:XYZ:18DEC26:50", "cta:exhausted:QQQ"]
    # The amber it replaced is listed as cleared, with its last text.
    assert [r["text"] for r in mail["cleared"]] == [PUT_AMBER["text"]]


def test_a_clear_alone_waits_for_the_next_mail():
    _, s = notify.plan(None, alerts([PUT_AMBER, BREAKER]))
    mail, s = notify.plan(s, alerts([BREAKER]))
    assert mail is None and s["pending_cleared"] == ["U111**11|put:amber:XYZ:18DEC26:50"]
    mail, s = notify.plan(s, alerts([BREAKER], [CTA]))
    assert [r["text"] for r in mail["cleared"]] == [PUT_AMBER["text"]]
    assert s["pending_cleared"] == []


def test_a_cleared_key_that_returns_mails_again():
    _, s = notify.plan(None, alerts([PUT_AMBER]))
    _, s = notify.plan(s, alerts([]))
    mail, _ = notify.plan(s, alerts([PUT_AMBER]))
    assert mail and len(mail["new"]) == 1
    # ...and it is no longer listed as cleared.
    assert mail["cleared"] == []


def test_same_item_in_two_accounts_is_two_alarms():
    _, s = notify.plan(None, alerts([PUT_AMBER]))
    two = alerts([PUT_AMBER])
    two["accounts"].append({"id": "U222**22", "label": "SMSF", "items": [PUT_AMBER]})
    mail, _ = notify.plan(s, two)
    assert [r["where"] for r in mail["new"]] == ["SMSF"]


def test_failure_mails_once_then_recovery_mails():
    _, s = notify.plan(None, alerts([PUT_AMBER]))
    mail, s = notify.plan(s, None, "HTTP 500")
    assert "算不出来" in mail["subject"] and s["failing"]
    mail, s = notify.plan(s, None, "HTTP 500")
    assert mail is None
    mail, s = notify.plan(s, alerts([PUT_AMBER]))
    assert "恢复" in mail["subject"] and not s["failing"]


def test_mail_has_no_dollar_amounts_or_full_account_ids():
    mail, _ = notify.plan(None, alerts([PUT_RED, BREAKER], [CTA]))
    assert "$" not in mail["text"] and "U1111111" not in mail["text"]


# --- Resend -----------------------------------------------------------------

class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_send_resend_posts_json_with_bearer_and_ua():
    seen = {}

    def opener(req, timeout):
        seen["req"] = req
        return _Resp()

    notify.send_resend("re_test", "a@x.test", "b@x.test, c@x.test", "s", "t", opener=opener)
    req = seen["req"]
    body = json.loads(req.data)
    assert req.full_url == notify.RESEND_URL and req.get_method() == "POST"
    assert req.get_header("Authorization") == "Bearer re_test"
    assert req.get_header("User-agent").startswith("ibkr-portfolio")
    assert body["to"] == ["b@x.test", "c@x.test"] and body["subject"] == "s"


def test_send_resend_turns_transport_errors_into_notify_error():
    def opener(req, timeout):
        raise OSError("timed out")

    with pytest.raises(notify.NotifyError):
        notify.send_resend("k", "a@x.test", "b@x.test", "s", "t", opener=opener)


# --- The tick in the app ----------------------------------------------------

@pytest.fixture
def tick(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "UPLOAD_DIR", tmp_path)
    monkeypatch.setattr(app_module, "LEGACY_STATE_FILE", tmp_path / "portfolio.json")
    monkeypatch.setattr(app_module, "MARKET_CACHE", tmp_path / ".market_cache.json")
    monkeypatch.setattr(app_module, "NOTIFY_STATE_FILE", tmp_path / ".notify_state.json")
    monkeypatch.setattr(app_module, "NOTIFY_RESEND_API_KEY", "re_test")
    monkeypatch.setattr(app_module, "NOTIFY_EMAIL_TO", "b@x.test")
    monkeypatch.setattr(app_module, "_notify_last", 0.0)
    sent = []
    monkeypatch.setattr(notify, "send_resend", lambda *a, **k: sent.append(a))
    payload = {"value": (alerts([PUT_AMBER]), 200)}
    monkeypatch.setattr(app_module, "_risk_alerts_payload", lambda: payload["value"])
    return sent, payload, tmp_path


def test_tick_is_off_without_config(tick, monkeypatch):
    sent, _, d = tick
    monkeypatch.setattr(app_module, "NOTIFY_RESEND_API_KEY", "")
    assert app_module._notify_tick(10_000) == "" and not sent
    assert not (d / ".notify_state.json").exists()


def test_tick_baseline_then_quiet_then_throttled(tick):
    sent, payload, d = tick
    assert app_module._notify_tick(10_000) == "sent" and len(sent) == 1
    assert (d / ".notify_state.json").exists()
    assert app_module._notify_tick(10_000 + app_module.NOTIFY_EVERY_SEC) == "quiet"
    payload["value"] = (alerts([PUT_RED]), 200)
    assert app_module._notify_tick(10_001 + app_module.NOTIFY_EVERY_SEC) == ""   # not due
    assert app_module._notify_tick(10_000 + 2 * app_module.NOTIFY_EVERY_SEC) == "sent"


def test_tick_keeps_state_when_the_send_fails(tick, monkeypatch):
    sent, _, d = tick

    def boom(*a, **k):
        raise notify.NotifyError("HTTP 403")

    monkeypatch.setattr(notify, "send_resend", boom)
    assert app_module._notify_tick(10_000) == "failed"
    assert not (d / ".notify_state.json").exists()     # the baseline is retried


def test_tick_mails_once_when_the_verdict_fails(tick):
    sent, payload, _ = tick
    app_module._notify_tick(10_000)
    payload["value"] = ({"error": "风险结论计算失败"}, 500)
    assert app_module._notify_tick(20_000) == "sent" and "算不出来" in sent[-1][3]
    assert app_module._notify_tick(30_000) == "quiet"

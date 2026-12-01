"""Mail the risk verdict when something NEW is over a line.

WHAT IT DOES
============
/api/risk/alerts (parser/risk_alerts.py + parser/cta_state.py) says what is
over a line right now. This module is its consumer: it keeps the set of item
keys it last saw (uploads/.notify_state.json), and when the verdict holds a
key that was not there before it sends one mail listing what is new, what is
still standing, and what has cleared since the last mail.

Keys name the rule and the position, never a moving number, so a put whose
close ratio creeps from 3.1x to 3.4x stays one alarm, while one that goes from
the warning to the stop (put:amber:… -> put:red:…) or a breaker that steps
from 1 to 2 is a new key and mails again. A key that clears and comes back
later mails again too: that is a new event.

What does NOT mail on its own:
  - a key clearing. It is listed in the next mail that goes out.
  - the first look after install. It records the standing set and mails it
    once as a baseline, so the mailbox proves the channel works and every
    later mail is a real change.

A failure to compute the verdict mails once ("could not judge") and then
stays quiet until the verdict comes back: silence must not be mistaken for
all clear, and an outage must not mail every few minutes.

THE CHANNEL
===========
Resend's HTTPS API, the same channel watchlist-scanner mails through: the
droplet's outbound SMTP is blocked (DigitalOcean drops 25/465/587/2525), 443
is not. Configured by NOTIFY_RESEND_API_KEY / NOTIFY_EMAIL_FROM /
NOTIFY_EMAIL_TO; with no key nothing is sent and nothing is recorded, so
turning it on later still starts with a baseline mail.

The mail carries what the endpoint carries: ratios, contract names, masked
account ids — no NAV and no dollar position size.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Callable

RESEND_URL = "https://api.resend.com/emails"
SUBJECT_PREFIX = "【风险提醒】"
_TONE_MARK = {"red": "🔴", "amber": "🟡", "green": "🟢"}
_TONE_ORDER = {"red": 0, "amber": 1, "green": 2}


class NotifyError(RuntimeError):
    pass


def flatten(alerts: dict) -> dict[str, dict]:
    """Every item in the verdict as {scoped key: {"tone", "text", "where"}}.

    Account keys are scoped by the masked account id (the same put can be
    over a line in two accounts); market keys are already unique.
    """
    out: dict[str, dict] = {}
    for acct in alerts.get("accounts") or []:
        where = acct.get("label") or acct.get("id") or "?"
        for it in acct.get("items") or []:
            out[f"{acct.get('id')}|{it['key']}"] = {
                "tone": it["tone"], "text": it["text"], "where": where}
    for it in (alerts.get("market") or {}).get("items") or []:
        out[f"market|{it['key']}"] = {"tone": it["tone"], "text": it["text"], "where": "市场"}
    return out


def plan(state: dict | None, alerts: dict | None, error: str | None = None) -> tuple[dict | None, dict]:
    """(mail or None, new state). Pure: no clock, no I/O.

    `alerts` is the endpoint's JSON; `error` is set instead when it could
    not be computed. The mail is {"subject", "text", "new", "standing",
    "cleared"} with lists of item dicts.
    """
    state = state or {}
    if error is not None:
        if state.get("failing"):
            return None, state
        mail = {"subject": f"{SUBJECT_PREFIX}风险结论算不出来",
                "text": f"风险闸门这次没能算出结论（{error}）。\n"
                        "在它恢复之前，没有提醒不代表没事。恢复后会再发一封。\n",
                "new": [], "standing": [], "cleared": []}
        return mail, {**state, "failing": True}

    items = flatten(alerts or {})
    first = "keys" not in state
    prev = set(state.get("keys") or [])
    new = [k for k in items if k not in prev]
    cleared = sorted(prev - set(items))
    new_state = {"keys": sorted(items), "failing": False,
                 "pending_cleared": [], "texts": {k: v["text"] for k, v in items.items()}}
    # Clears that have not been mailed yet ride along with the next mail.
    carried = [k for k in state.get("pending_cleared") or [] if k not in items]
    cleared_all = sorted(set(carried) | set(cleared))
    recovered = bool(state.get("failing"))
    old_texts = state.get("texts") or {}

    if not new and not first and not recovered:
        new_state["pending_cleared"] = cleared_all
        # Keep the cleared items' last texts until the mail that lists them.
        new_state["texts"].update({k: old_texts[k] for k in cleared_all if k in old_texts})
        return None, new_state

    def rows(keys):
        return sorted(({"key": k, **items[k]} for k in keys),
                      key=lambda r: (_TONE_ORDER.get(r["tone"], 9), r["where"], r["key"]))

    new_rows = rows(new) if not first else []
    standing = rows([k for k in items if k in prev] if not first else list(items))
    cleared_rows = [{"key": k, "text": old_texts.get(k, k.split("|", 1)[-1])} for k in cleared_all]

    if first:
        subject = f"{SUBJECT_PREFIX}已开启，当前 {len(standing)} 条在线"
    elif new_rows:
        worst = new_rows[0]
        subject = (f"{SUBJECT_PREFIX}{_TONE_MARK.get(worst['tone'], '')} {worst['where']}："
                   f"{_short(worst['text'])}" + (f" 等 {len(new_rows)} 条" if len(new_rows) > 1 else ""))
    else:
        subject = f"{SUBJECT_PREFIX}结论已恢复，当前 {len(standing)} 条在线"

    lines: list[str] = []
    if first:
        lines.append("风险提醒已开启。以下是现在就在线的条目，之后只有新出现的才会再发邮件。")
    if recovered:
        lines.append("风险结论恢复计算了。")
    if new_rows:
        lines += ["", "新出现："] + [_line(r) for r in new_rows]
    if standing:
        lines += ["", "当前在线：" if first else "一直在线："] + [_line(r) for r in standing]
    if cleared_rows:
        lines += ["", "已解除："] + [f"  ✓ {r['text']}" for r in cleared_rows]
    if alerts and alerts.get("notes"):
        lines += ["", "说明："] + [f"  · {n}" for n in alerts["notes"]]
    market_notes = ((alerts or {}).get("market") or {}).get("notes") or []
    if market_notes:
        lines += [f"  · {n}" for n in market_notes]
    lines += ["", "—— 来自 ibkr-portfolio /api/risk/alerts，不是投资建议。"]
    mail = {"subject": subject, "text": "\n".join(lines).lstrip("\n") + "\n",
            "new": new_rows, "standing": standing, "cleared": cleared_rows}
    return mail, new_state


def _line(r: dict) -> str:
    return f"  {_TONE_MARK.get(r['tone'], '·')} [{r['where']}] {r['text']}"


def _short(text: str, n: int = 40) -> str:
    text = text.split("（", 1)[0]
    return text if len(text) <= n else text[: n - 1] + "…"


def send_resend(api_key: str, sender: str, to: str, subject: str, text: str, *,
                opener: Callable[..., Any] = urllib.request.urlopen,
                timeout: float = 20) -> None:
    body = json.dumps({"from": sender, "to": [t.strip() for t in to.split(",") if t.strip()],
                       "subject": subject, "text": text}).encode("utf-8")
    req = urllib.request.Request(RESEND_URL, data=body, method="POST", headers={
        "Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
        # Resend sits behind Cloudflare, which refuses a bare Python-urllib UA.
        "User-Agent": "ibkr-portfolio-notify/1.0"})
    try:
        with opener(req, timeout=timeout) as resp:
            if not 200 <= getattr(resp, "status", 200) < 300:
                raise NotifyError(f"HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:200]
        raise NotifyError(f"HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise NotifyError(str(getattr(exc, "reason", None) or exc)) from exc

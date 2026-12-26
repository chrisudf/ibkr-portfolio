"""IBKR Portfolio Dashboard — Flask app.

Run:
    pip install -r requirements.txt
    python app.py
Then open http://127.0.0.1:5050/
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Lock

from flask import Flask, jsonify, render_template, request

from parser import parse_ibkr_auto, parse_ibkr_pdf
from parser.flex_fetch import (FLEX_BUDGET_SEC, FLEX_CONFIG_NOTES,
                               FLEX_MAX_POLL_RETRIES, FLEX_MAX_POLLS,
                               FLEX_POLL_INTERVAL, FlexFetchError, fetch_one,
                               parse_accounts_env, poll_statement)
from parser.dataroma import fetch_all as fetch_all_13f
from parser.quotes import needed_closes, refresh_after, resolve_closes
from parser import cta_state, notify
from parser.risk_alerts import evaluate as evaluate_risk_alerts, mask_account_id
from parser.ibkr_flex_csv import describe_sections
from parser.snapshots import MAX_KEEP, _as_of_date, load_snapshots, record_snapshot
from parser.targets import evaluate_targets

BASE_DIR = Path(__file__).parent
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
# Per-account state files: uploads/U1111111.json etc.
# Legacy single-file (last_portfolio.json) is still read for backward compat.
LEGACY_STATE_FILE = UPLOAD_DIR / "last_portfolio.json"

app = Flask(__name__, template_folder=str(BASE_DIR / "templates"), static_folder=str(BASE_DIR / "static"))
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # 50MB

# Under gunicorn, Flask's logger sits at NOTSET and inherits the root's
# WARNING, which would swallow the refresh diagnostics at exactly the moment
# they matter (a *successful* fetch logs the section list at INFO). Opt in
# explicitly, and borrow gunicorn's handlers when it is the one serving so the
# lines land in the same stream as the access log.
_gunicorn_logger = logging.getLogger("gunicorn.error")
if _gunicorn_logger.handlers:
    app.logger.handlers = _gunicorn_logger.handlers
app.logger.setLevel(logging.INFO)

# The budget is env-tunable now, so the number that will actually govern
# tonight's syncs has to be readable without guessing which env reached the
# container. Clamp notes first — a corrected value is worth a WARNING.
for _note in FLEX_CONFIG_NOTES:
    app.logger.warning("[flex-config] %s", _note)
app.logger.info("[flex-config] poll budget %ss (%s polls x %ss), "
                "%s consecutive network retries per poll",
                FLEX_BUDGET_SEC, FLEX_MAX_POLLS, FLEX_POLL_INTERVAL,
                FLEX_MAX_POLL_RETRIES)

# Minimum gap between /api/refresh attempts (gating is on attempt-start,
# regardless of success or failure). Prevents button-spam from chewing
# through IBKR's per-query throttle quota — IBKR locks a query for ~30 min
# if hit too often, success or not, so we cool down on every attempt.
#
# Measured from when an attempt ENDS, not when it starts. Starting the clock at
# the start conflates two different things and gets both wrong: the constant
# then has to cover the longest possible fetch, which punishes the common fast
# case (a 2-minute success would owe the rest of the window before you could
# ask again), and if it is ever set to exactly the poll budget the gap
# collapses to zero — which is the bug that took syncing down on 2026-08-28/29.
# A fetch that gave up after its full budget left IBKR still generating, the
# cooldown expired in the same instant, and the next request was answered 1001
# ("could not be generated at this time"); every timeout planted the refusal
# that greeted the next attempt.
#
# Gating on the end makes the guarantee independent of how long a fetch runs:
# a slow attempt provides its own spacing and still owes this gap afterwards,
# so a timed-out generation always gets room to finish before anything asks
# again, and a fast success is only held for this long.
REFRESH_MIN_INTERVAL_SEC = 5 * 60
# In-process state: only authoritative because the Dockerfile runs a single
# Gunicorn worker (threads share this dict). Adding workers would need a
# cross-process lock (file lock / redis) instead.
# last_finished starts at 0.0 so the first refresh after a boot is never held.
_refresh_state = {
    "last_finished": 0.0,
    "in_progress": False,
    "started_at": 0.0,
    "trigger": "",
    # Monotonic id per claimed pass. The button keeps the id it started, so a
    # completed result can be told apart from one left over by an earlier run
    # (or by the scheduler) — otherwise a page reload replays a stale toast.
    "run_id": 0,
    "last_result": None,
    "last_result_at": "",
    "last_result_run_id": 0,
}
_refresh_lock = Lock()

# Account ids become filenames (uploads/{id}.json) and come from parsed
# user uploads, so anything outside this alphabet is rejected — blocks
# path traversal via a crafted ClientAccountID. Real IBKR ids (U1234567,
# DU1234567) and our "default" fallback all pass.
_ACCT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


def _atomic_write_json(path: Path, data, indent: int | None = None) -> None:
    """Write JSON through a unique temp file + os.replace.

    The temp name must be unique per writer, not a fixed "<name>.tmp":
    upload, refresh and the auto-sync thread all write into UPLOAD_DIR
    concurrently, and two writers sharing one temp path would interleave
    their json.dump output and publish a corrupt file. With mkstemp each
    writer replaces from its own file and the outcome is last-writer-wins.
    """
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False, indent=indent)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# Single worker, multiple threads. Atomic replace alone does not serialize a
# date comparison with the subsequent account AND snapshot writes.
_import_lock = Lock()


def _import_issue(data: dict, current: dict | None) -> str:
    quality = data.get("data_quality") or {}
    if not quality.get("nav_present"):
        return "缺少有效净值，请检查 Net Asset Value"
    if not quality.get("positions_complete"):
        if any(o.get("right") not in ("P", "C") for o in data.get("options", [])):
            return "期权持仓方向未识别，请检查 Put/Call 列"
        return "持仓缺失或不完整，请核对 Open Positions、数量、行权价及方向"
    day = _as_of_date(data)
    try:
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError
    except (TypeError, ValueError):
        return "无法确认报表截止日"
    # A mistyped year would make every later statement look "older" and be
    # refused. One day of slack covers a server clock behind the market's.
    if date.fromisoformat(day) > date.today() + timedelta(days=1):
        return f"报表截止日 {day} 在未来，请核对"
    if current:
        previous = _as_of_date(current)
        if previous and day < previous:
            return f"旧报表 {day} 早于当前 {previous}，已保留当前版本"
        # Do not lose a verified ledger to a second, narrower export on the
        # same day. A newer book may advance independently of its flow data.
        prior = current.get("data_quality") or {}
        if (day == previous and not quality.get("flows_complete")
                and prior.get("flows_complete", bool(current.get("cash_flows")))):
            return "同日新报表缺少完整资金流水，已保留原版"
    return ""


def _save_accounts(payload: dict) -> tuple[list[str], dict[str, str]]:
    """All import paths, including resumed Flex requests, use this gate."""
    saved: list[str] = []
    skipped: dict[str, str] = {}
    with _import_lock:
        for acct_id, data in (payload.get("accounts") or {}).items():
            if (not _ACCT_ID_RE.fullmatch(acct_id or "")
                    or acct_id.lower() in {"last_portfolio", "all"}):
                skipped[str(acct_id)] = "无效账户编号"
                continue
            path = UPLOAD_DIR / f"{acct_id}.json"
            try:
                current = None
                if path.exists():
                    current = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(current, dict):
                        raise ValueError("invalid account")
                elif LEGACY_STATE_FILE.exists():
                    legacy = json.loads(LEGACY_STATE_FILE.read_text(encoding="utf-8"))
                    if ((legacy.get("account") or {}).get("Account") or "default") == acct_id:
                        current = legacy
                issue = _import_issue(data, current)
                if issue:
                    skipped[acct_id] = issue
                    continue
                _atomic_write_json(path, data, indent=2)
            except (OSError, ValueError, AttributeError, TypeError, KeyError):
                app.logger.exception("account import failed for %s", acct_id)
                skipped[acct_id] = "账户文件读写异常，未替换"
                continue
            # Snapshot recording stays best-effort after a successful import.
            try:
                record_snapshot(UPLOAD_DIR, acct_id, data)
            except Exception:
                app.logger.exception("snapshot record failed for %s", acct_id)
            saved.append(acct_id)
    return saved, skipped


def _skip_message(skipped: dict[str, str]) -> str:
    return "；".join(f"{mask_account_id(key)} · {reason}" for key, reason in skipped.items())


@app.get("/")
def index():
    return render_template("dashboard.html")


def _load_all_accounts(with_snapshots: bool = True) -> dict:
    """Read every per-account uploads/*.json into a multi-account payload.

    Matches all JSON files (not just U*.json) so accounts saved under the
    "default" fallback id still show up; only the legacy single-portfolio
    file is excluded.
    """
    accounts: dict[str, dict] = {}
    for path in sorted(UPLOAD_DIR.glob("*.json")):
        if path.name == LEGACY_STATE_FILE.name or path.name.startswith("."):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                accounts[path.stem] = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        # Attach the snapshot series (weekly recap baseline candidates).
        # Read-time attach keeps the account JSON itself snapshot-free.
        if with_snapshots:
            accounts[path.stem]["snapshots"] = load_snapshots(UPLOAD_DIR, path.stem)
    # Backward compat: migrate the legacy single-portfolio file if present
    # and no per-account files exist yet.
    if not accounts and LEGACY_STATE_FILE.exists():
        with open(LEGACY_STATE_FILE, "r", encoding="utf-8") as f:
            legacy = json.load(f)
        acct_id = (legacy.get("account") or {}).get("Account") or "default"
        accounts[acct_id] = legacy
    return accounts


@app.get("/api/portfolio")
def get_portfolio():
    accounts = _load_all_accounts()
    if not accounts:
        return jsonify({"empty": True})
    payload: dict = {"accounts": accounts}
    # Auto-sync visibility: mode + last attempt/result, so "is the unattended
    # sync alive" is answerable from the dashboard instead of ssh + logs
    # (the failure mode that killed the cron era).
    state = _read_sync_state()
    if AUTO_SYNC in ("daily", "weekly") or state:
        # The LIVE env decides the mode shown — a stale state file from a
        # since-disabled schedule must not keep advertising "每日".
        # pending: a failed pass whose reference code is being fetched again
        # reads as "waiting", not "broken", in the header and the banner.
        payload["sync"] = {**state, "mode": AUTO_SYNC,
                           "pending": _pending_summary(datetime.now(timezone.utc))}
    # The plans and their progress travel with the statements, from one read
    # of the file: progress is derived from both, and a page that paired fresh
    # progress with plans it read earlier (another device has changed them
    # since) would put a reached tier against the wrong price.
    targets = _read_profit_targets()
    payload["target_settings"] = targets
    payload["target_progress"] = _target_progress(targets["symbols"], accounts)
    return jsonify(payload)


# --- Underlying closes for the delta panel --------------------------------
#
# Names held only through options have no price in the statement, and a delta
# cannot be had without one (parser/quotes.py has the full story). Asked for
# by the page after it has rendered, never part of /api/portfolio: a slow or
# unreachable Yahoo must cost the delta panel a few seconds, not the board.
#
# The server works out what to fetch from the saved statements — the page
# cannot name a ticker, so this endpoint is no general-purpose quote proxy.
# The lock keeps two page loads from fetching the same names twice; the
# single gunicorn worker makes an in-process lock enough.

QUOTES_CACHE = UPLOAD_DIR / ".quotes_cache.json"
_quotes_lock = Lock()


def _read_quotes_cache() -> dict:
    try:
        with QUOTES_CACHE.open(encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


@app.get("/api/underlying-closes")
def underlying_closes():
    dates, need = needed_closes(_load_all_accounts(with_snapshots=False))
    with _quotes_lock:
        cache = _read_quotes_cache()
        closes, misses, new_cache = resolve_closes(need, cache)
        if new_cache != cache:
            try:
                _atomic_write_json(QUOTES_CACHE, new_cache)
            except OSError:
                # Served either way; it only costs a refetch next time.
                app.logger.exception("[quotes] cache write failed")
    for day, syms in misses.items():
        for sym, miss in syms.items():
            app.logger.info("[quotes] no close for %s on %s: %s", sym, day, miss.get("error"))
    return jsonify({
        "source": "Yahoo Finance",
        # What the server read off the statements, for diagnosis only. The page
        # values each account on the date of the statement IT loaded: this
        # request reads the files separately, and a sync landing between the
        # two would otherwise pair one day's option marks with the next day's
        # spot.
        "dates": dates,
        "closes": {day: {sym: {"close": c["close"], "bar": c["bar"]}
                         for sym, c in syms.items()}
                   for day, syms in closes.items()},
        "missing": {day: {sym: m.get("error") or "" for sym, m in syms.items()}
                    for day, syms in misses.items()},
        # When asking again could change the answer (a miss past its back-off,
        # a provisional bar past its TTL); null when nothing in it will.
        "retry_after": refresh_after(closes, misses, time.time()),
    })


@app.post("/api/upload")
def upload():
    if "file" not in request.files:
        return jsonify({"error": "no file provided"}), 400
    f = request.files["file"]
    name = (f.filename or "").lower()
    if not name:
        return jsonify({"error": "empty filename"}), 400

    try:
        if name.endswith(".csv"):
            raw = f.read().decode("utf-8-sig", errors="replace")
            payload = parse_ibkr_auto(raw)
        elif name.endswith(".pdf"):
            single = parse_ibkr_pdf(f.read())
            # The table importer cannot always recover account/date. Never
            # silently publish such a file as the shared "default" account.
            quality = single.get("data_quality") or {}
            if not quality.get("nav_present") or not quality.get("positions_complete"):
                return jsonify({"error": "PDF 净值或持仓无法核对，请使用 CSV"}), 422
            acct_id = (single.get("account") or {}).get("Account") or request.form.get("account", "").strip()
            day = _as_of_date(single) or request.form.get("as_of", "").strip()
            if not acct_id or not day:
                return jsonify({"error": "请核对 PDF 账户和报表截止日",
                                "preview": {"account": acct_id, "as_of": day,
                                            "nav": single["nav"]["total"],
                                            "stocks": len(single["stocks"]),
                                            "options": len(single["options"])}}), 422
            single["account"]["Account"] = acct_id
            if not _as_of_date(single):
                single["statement"]["Period"] = f"截至 {date.fromisoformat(day).isoformat()}"
            payload = {"accounts": {acct_id: single}}
        else:
            return jsonify({"error": "unsupported file type, please upload .csv or .pdf"}), 400
    except Exception as exc:  # pragma: no cover - surface parsing errors to UI
        return jsonify({"error": f"parse failed: {exc}"}), 400

    saved, skipped = _save_accounts(payload)
    if not saved and not skipped:
        return jsonify({"error": "未识别到有效账户或报表数据"}), 400
    resp = {"ok": bool(saved), "accounts": saved}
    if skipped:
        resp.update(skipped=list(skipped), reasons=skipped)
        if not saved:
            resp["error"] = _skip_message(skipped)
            return jsonify(resp), 409
    return jsonify(resp)


# --- Position settings: core holdings + per-symbol weight caps -------------
#
# Which underlyings are "core" (a position you intend to keep) and the target
# band each one should sit in, as a share of total NAV. Both ends are free
# numbers and both are optional — see _position_bound.
# Stored server-side rather than in localStorage: the dashboard is reached
# from more than one browser/device against the same droplet, and a config
# that silently differs per browser would make the treemap badges say
# different things depending on where you opened it.
#
# The leading dot keeps the file out of _load_all_accounts' uploads/*.json
# sweep — without it the config would show up as a phantom account in the
# switcher. .gitignore's `uploads/*.json` still matches it (gitignore globs,
# unlike the shell, do match a leading dot).
POSITION_SETTINGS_FILE = UPLOAD_DIR / ".position_settings.json"

# Symbols are underlyings (equity tickers), uppercased before matching.
# Deliberately narrow: these strings are echoed back into the dashboard.
_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,15}$")


def _position_bound(key: str, field: str, raw) -> float | None:
    """One end of a target band, as a fraction of NAV; None when left blank.

    None is not the same as a number and is worth keeping distinct all the
    way to storage: it is what makes "configured" separable from "never
    touched". The dashboard resolves a blank 'min' to 0 and a blank 'max' to
    1 — bounds no position can breach — so an unfilled box means that side
    simply never fires, and a fresh install warns about nothing.
    """
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{key}: '{field}' must be a number or null") from None
    if val != val or val in (float("inf"), float("-inf")):   # NaN / ±inf
        raise ValueError(f"{key}: '{field}' must be a finite number")
    # 6dp keeps 0.075 (7.5%) and finer exact without storing float noise
    # like 0.07500000000000001 back into the file.
    val = round(val, 6)
    if not 0.0 <= val <= 1.0:
        # 10 instead of 0.10 is the mistake worth naming — the UI speaks in
        # percent and the wire format is a fraction.
        raise ValueError(
            f"{key}: '{field}' must be between 0 and 1 (a fraction of NAV, "
            f"not a percentage); got {raw!r}")
    return val


def _normalize_position_settings(raw: dict) -> dict[str, dict]:
    """Validate a {symbol: {core, min, max}} map; raise ValueError on bad input.

    Entries that carry no information (not core, neither bound filled in) are
    dropped so the stored file only holds real decisions — a symbol absent
    from the map and a symbol with everything left at its default behave
    identically, so there is nothing to lose by not writing it.
    """
    symbols = raw.get("symbols")
    if not isinstance(symbols, dict):
        raise ValueError("body must be an object with a 'symbols' map")
    if len(symbols) > 500:
        raise ValueError("too many symbols")
    out: dict[str, dict] = {}
    for sym, cfg in symbols.items():
        key = str(sym or "").strip().upper()
        if not _SYMBOL_RE.match(key):
            raise ValueError(f"invalid symbol {sym!r}")
        if not isinstance(cfg, dict):
            raise ValueError(f"{key}: entry must be an object")
        core = cfg.get("core", False)
        if not isinstance(core, bool):
            raise ValueError(f"{key}: 'core' must be a boolean")
        lo = _position_bound(key, "min", cfg.get("min"))
        hi = _position_bound(key, "max", cfg.get("max"))
        if lo is not None and hi is not None and lo > hi:
            raise ValueError(
                f"{key}: 'min' ({lo}) must not exceed 'max' ({hi})")
        if not core and lo is None and hi is None:
            continue
        out[key] = {"core": core, "min": lo, "max": hi}
    return out


# Every response carries the same keys — an absent updated_at on the empty
# path and a present one on the success path would push a shape check into
# the client for no reason.
def _blank_position_settings(read_error: bool = False) -> dict:
    return {"version": 1, "symbols": {}, "updated_at": "", "read_error": read_error}


def _read_position_settings() -> dict:
    """The stored rules. read_error separates "the file is broken" from "nothing
    configured": both answer with no symbols, but the risk gate's non-core line
    must not read a broken file as "nothing is core" and turn every name red.
    """
    try:
        with open(POSITION_SETTINGS_FILE, "r", encoding="utf-8") as f:
            stored = json.load(f)
    except FileNotFoundError:
        return _blank_position_settings()  # a fresh install, not a failure
    except (OSError, json.JSONDecodeError):
        return _blank_position_settings(read_error=True)
    if not isinstance(stored, dict):
        return _blank_position_settings(read_error=True)
    try:
        symbols = _normalize_position_settings(stored)
    except ValueError:
        # A hand-edited file that no longer validates must not take the
        # dashboard down — fall back to "nothing configured" and say so.
        app.logger.warning("position settings file is invalid; ignoring it")
        return _blank_position_settings(read_error=True)
    return {"version": 1, "symbols": symbols,
            "updated_at": stored.get("updated_at") or "", "read_error": False}


@app.get("/api/settings/positions")
def get_position_settings():
    return jsonify(_read_position_settings())


@app.put("/api/settings/positions")
def put_position_settings():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "expected a JSON object"}), 400
    try:
        symbols = _normalize_position_settings(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    payload = {
        "version": 1,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "symbols": symbols,
    }
    _atomic_write_json(POSITION_SETTINGS_FILE, payload, indent=2)
    return jsonify({**payload, "read_error": False})


# --- Risk gate settings: the lines the 风险闸门 panel judges against ---------
#
# None of these lines is an adopted rule yet — they are the numbers the
# 2026-10 reviews proposed — so every one is a setting, not a constant. The
# DEFAULTS live in static/js/risk.js (RISK_DEFAULTS); this file stores only
# what was typed, the same split the position bands use: an empty file means
# "all defaults", and a blank box in the dialog means "the default", so moving
# a default in the JS moves every line nobody overrode.
#
# It is also the only place the dashboard learns what KIND each account is.
# The Flex payload does not say (the query has no Account Information
# section), and the kind decides which rule applies: the US$100k floor binds a
# portfolio-margin account only, and the expiry-week cash check is for a cash
# account that cannot borrow its way through an assignment. Account ids live
# in this file under uploads/ (gitignored) — never in the repo.
RISK_SETTINGS_FILE = UPLOAD_DIR / ".risk_settings.json"

# key → (lowest, highest, whole number?). Ratios are × NAV (1.0 = 100% of
# NAV), pm_warn / drawdown_stop are fractions, pm_floor is account currency.
# put_close_warn / put_close_stop are what buying a put back costs × the
# premium it was sold for (2.0 = the price doubled; under 1.0 the put is in
# profit, which is no stop), stock_drop_warn a fraction of the position's cost.
_RISK_LIMITS = {
    "put_nav_max": (0.0, 20.0, False),
    "single_put_nav_max": (0.0, 20.0, False),
    "cluster_nav_max": (0.0, 50.0, False),
    "pm_floor": (0.0, 1e9, False),
    "pm_warn": (0.0, 1.0, False),
    "drawdown_days": (5, 260, True),
    "drawdown_stop": (0.0, 1.0, False),   # 一级断路器：停卖 put
    "drawdown_halt": (0.0, 1.0, False),   # 二级断路器：只减不加
    "put_close_warn": (1.0, 50.0, False),  # 卖 put 预警：平仓价 ÷ 权利金
    "put_close_stop": (1.0, 50.0, False),  # 卖 put 止损：平仓价 ÷ 权利金
    "stock_drop_warn": (0.0, 1.0, False),  # 正股较持仓成本的跌幅
    "noncore_assigned_max": (0.0, 1.0, False),  # 非核心标的 put 全部行权后 ÷ 净值
    "profit_take": (0.0, 1.0, False),      # 止盈提醒：单笔盈利 ÷ 成本
}
_ACCOUNT_KINDS = ("pm", "margin", "cash")
_RISK_LABEL_MAX = 24


def _risk_threshold(key: str, raw) -> float | int | None:
    if raw is None or raw == "":
        return None
    lo, hi, whole = _RISK_LIMITS[key]
    # bool is an int to Python; true/false in a threshold is a client bug.
    if isinstance(raw, bool):
        raise ValueError(f"{key} must be a number or null")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number or null") from None
    if val != val or val in (float("inf"), float("-inf")):
        raise ValueError(f"{key} must be a finite number")
    if whole:
        if val != int(val):
            raise ValueError(f"{key} must be a whole number")
        val = int(val)
    else:
        val = round(val, 6)
    if not lo <= val <= hi:
        # Same trap as the position bands: the dialog speaks percent, the
        # wire format is a fraction, and 10 for 0.10 is the likely slip.
        raise ValueError(f"{key} must be between {lo:g} and {hi:g}; got {raw!r}")
    return val


def _risk_symbol_list(field: str, raw, limit: int) -> list[str] | None:
    """None keeps the default list; [] is a deliberate "nothing"."""
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError(f"'{field}' must be a list of symbols or null")
    out: list[str] = []
    for sym in raw:
        key = str(sym or "").strip().upper()
        if not key:
            continue
        if not _SYMBOL_RE.match(key):
            raise ValueError(f"{field}: invalid symbol {sym!r}")
        if key not in out:
            out.append(key)
    if len(out) > limit:
        raise ValueError(f"{field}: at most {limit} symbols")
    return out


def _normalize_risk_settings(raw: dict) -> dict:
    """Validate the dialog's body; raise ValueError naming the first bad field."""
    if not isinstance(raw, dict):
        raise ValueError("body must be a JSON object")
    # `or {}` would wave an empty list through as "no overrides"; a list here
    # is a client bug worth a 400.
    th_raw = raw.get("thresholds")
    th_raw = {} if th_raw is None else th_raw
    if not isinstance(th_raw, dict):
        raise ValueError("'thresholds' must be an object")
    thresholds: dict = {}
    for key, value in th_raw.items():
        if key not in _RISK_LIMITS:
            raise ValueError(f"unknown threshold {key!r}")
        val = _risk_threshold(key, value)
        if val is not None:
            thresholds[key] = val
    # The second breaker step must sit at or below the first. Only checkable
    # when both are typed — the defaults live in risk.js, which checks the
    # mixed case before it ever sends.
    stop, halt = thresholds.get("drawdown_stop"), thresholds.get("drawdown_halt")
    if stop is not None and halt is not None and halt < stop:
        raise ValueError("drawdown_halt (只减不加) must not be shallower than "
                         "drawdown_stop (停卖 put)")
    # Same for the two put steps.
    put_warn, put_stop = thresholds.get("put_close_warn"), thresholds.get("put_close_stop")
    if put_warn is not None and put_stop is not None and put_stop < put_warn:
        raise ValueError("put_close_stop (止损) must not be below put_close_warn (预警)")
    acc_raw = raw.get("accounts")
    acc_raw = {} if acc_raw is None else acc_raw
    if not isinstance(acc_raw, dict):
        raise ValueError("'accounts' must be an object")
    if len(acc_raw) > 50:
        raise ValueError("too many accounts")
    accounts: dict[str, dict] = {}
    for acct_id, cfg in acc_raw.items():
        if not _ACCT_ID_RE.match(str(acct_id or "")):
            raise ValueError(f"invalid account id {acct_id!r}")
        if not isinstance(cfg, dict):
            raise ValueError(f"{acct_id}: entry must be an object")
        kind = cfg.get("kind") or None
        if kind is not None and kind not in _ACCOUNT_KINDS:
            raise ValueError(f"{acct_id}: kind must be one of "
                             f"{', '.join(_ACCOUNT_KINDS)} or null")
        label = cfg.get("label") or ""
        if not isinstance(label, str):
            raise ValueError(f"{acct_id}: label must be a string")
        # Printed into the panel header; the client escapes, this just keeps
        # control characters and runs of whitespace out of the file. Collapse
        # first, so a tab between two words becomes a space, not nothing.
        label = "".join(ch for ch in " ".join(label.split()) if ch.isprintable())
        if len(label) > _RISK_LABEL_MAX:
            raise ValueError(f"{acct_id}: label longer than {_RISK_LABEL_MAX} characters")
        if kind is None and not label:
            continue
        accounts[str(acct_id)] = {"kind": kind, "label": label}
    return {
        "thresholds": thresholds,
        "cluster": _risk_symbol_list("cluster", raw.get("cluster"), 100),
        "watch": _risk_symbol_list("watch", raw.get("watch"), 20),
        "accounts": accounts,
    }


def _blank_risk_settings() -> dict:
    return {"version": 1, "thresholds": {}, "cluster": None, "watch": None,
            "accounts": {}, "updated_at": ""}


def _read_risk_settings() -> dict:
    try:
        with open(RISK_SETTINGS_FILE, "r", encoding="utf-8") as f:
            stored = json.load(f)
    except (OSError, json.JSONDecodeError):
        return _blank_risk_settings()
    try:
        norm = _normalize_risk_settings(stored)
    except ValueError:
        app.logger.warning("risk settings file is invalid; ignoring it")
        return _blank_risk_settings()
    return {"version": 1, **norm, "updated_at": stored.get("updated_at") or ""}


# --- The verdict, for something that is not the page -----------------------
#
# The risk panel judges every line in the browser, so its answer exists only
# while the page is open. This endpoint computes the same verdict on the
# server (parser/risk_alerts.py, a port of static/js/risk.js held to it by a
# parity test) for a consumer that wants to notify: it diffs the item keys
# between two statements to tell a new alarm from a standing one.
#
# Read-only and stateless: nothing is stored, nothing is fetched (prices come
# from the statements and the quotes cache file as it stands). Account ids are
# masked, and no NAV or dollar position size is in the answer.

def _risk_alerts_payload() -> tuple[dict, int]:
    """The endpoint's answer, for the route and for the mail notifier."""
    # The market block comes from the cached read only (see _refresh_market):
    # this stays network-free, and a stale read says so instead of raising
    # old states as new.
    market = cta_state.market_section(_read_market_cache(),
                                      datetime.now(timezone.utc).date())
    accounts = _load_all_accounts(with_snapshots=False)
    if not accounts:
        return {"empty": True, "as_of": "", "accounts": [], "notes": [],
                "market": market}, 200
    try:
        out = evaluate_risk_alerts(accounts, _read_risk_settings(),
                                   _read_position_settings(), _read_quotes_cache(), internal=True)
    except Exception:  # noqa: BLE001 - a statement shape this port has not met
        # A consumer must be able to tell "could not judge" from "nothing is
        # over a line"; an empty list here would read as all clear.
        app.logger.exception("[risk-alerts] evaluation failed")
        return {"error": "风险结论计算失败，看服务日志"}, 500
    out["market"] = market
    out["generated_at"] = datetime.now(timezone.utc).isoformat()
    return out, 200


@app.get("/api/risk/alerts")
def risk_alerts():
    payload, status = _risk_alerts_payload()
    for account in payload.get("accounts", []):
        account.pop("_scope", None)  # internal mail identity, never public
    return jsonify(payload), status


# --- Mail when something new is over a line ---------------------------------
#
# The consumer of the verdict above (parser/notify.py has the rules): every
# NOTIFY_EVERY_SEC the scheduler loop computes the verdict, compares its keys
# with the last ones seen, and mails through Resend when a new one appears.
# Off unless NOTIFY_RESEND_API_KEY and NOTIFY_EMAIL_TO are set; it rides the
# AUTO_SYNC scheduler thread, so it also needs AUTO_SYNC daily/weekly.

NOTIFY_STATE_FILE = UPLOAD_DIR / ".notify_state.json"
NOTIFY_EVERY_SEC = 10 * 60
NOTIFY_RESEND_API_KEY = os.environ.get("NOTIFY_RESEND_API_KEY", "").strip()
NOTIFY_EMAIL_FROM = os.environ.get("NOTIFY_EMAIL_FROM", "onboarding@resend.dev").strip()
NOTIFY_EMAIL_TO = os.environ.get("NOTIFY_EMAIL_TO", "").strip()
_notify_last = 0.0


def _notify_tick(now: float | None = None) -> str:
    """One look. Returns "" (off / not due), "quiet", "sent" or "failed"."""
    global _notify_last
    if not (NOTIFY_RESEND_API_KEY and NOTIFY_EMAIL_TO):
        return ""
    now = time.time() if now is None else now
    if now - _notify_last < NOTIFY_EVERY_SEC:
        return ""
    _notify_last = now
    try:
        with NOTIFY_STATE_FILE.open(encoding="utf-8") as fh:
            state = json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        state = None
    payload, status = _risk_alerts_payload()
    mail, new_state = (notify.plan(state, None, payload.get("error", "HTTP 500"))
                       if status != 200 else notify.plan(state, payload))
    if mail:
        try:
            notify.send_resend(NOTIFY_RESEND_API_KEY, NOTIFY_EMAIL_FROM, NOTIFY_EMAIL_TO,
                               mail["subject"], mail["text"])
        except notify.NotifyError as exc:
            # State is not advanced: the same mail is tried on the next look.
            app.logger.warning("[notify] send failed: %s", exc)
            return "failed"
        app.logger.info("[notify] sent: %s", mail["subject"])
    if new_state != state:
        _atomic_write_json(NOTIFY_STATE_FILE, new_state)
    return "sent" if mail else "quiet"


# --- Where the trend followers stand (CTA replica + VIX term structure) -----
#
# Market-wide, not per account, and not a port of anything in risk.js: the
# states and their lines live in parser/cta_state.py. Reading them takes four
# Yahoo series (QQQ, SPY, ^VIX, ^VIX3M — no account data leaves), so the read
# is cached and refreshed at most every MARKET_TTL_SEC: by the scheduler loop
# when AUTO_SYNC is on (so an unattended droplet stays current), and by
# GET /api/market/cta when someone asks. /api/risk/alerts only reads the file.

MARKET_CACHE = UPLOAD_DIR / ".market_cache.json"
MARKET_TTL_SEC = 3 * 3600
_market_lock = Lock()


def _read_market_cache() -> dict | None:
    try:
        with MARKET_CACHE.open(encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def _refresh_market(force: bool = False) -> dict | None:
    """Refetch when the cache is past its TTL. A failure keeps the last good
    read and stamps `tried_at`, so a Yahoo outage is not asked every minute."""
    with _market_lock:
        cached = _read_market_cache()
        now = time.time()
        if not force and not cta_state.needs_refresh(cached, now, MARKET_TTL_SEC):
            return cached
        try:
            fresh = cta_state.compute(now)
        except Exception as exc:  # noqa: BLE001 - keep the last good read
            app.logger.warning("[market] refresh failed: %s", exc)
            fresh = {**(cached or {}), "tried_at": now, "last_error": str(exc)}
        try:
            _atomic_write_json(MARKET_CACHE, fresh)
        except OSError:
            app.logger.exception("[market] cache write failed")
        return cta_state.snapshot_for(fresh)


@app.get("/api/market/cta")
def market_cta():
    market = _refresh_market()
    section = cta_state.market_section(market, datetime.now(timezone.utc).date())
    return jsonify({"source": "Yahoo Finance", **section,
                    "fetched_at": (market or {}).get("fetched_at")})


@app.get("/api/settings/risk")
def get_risk_settings():
    return jsonify(_read_risk_settings())


@app.put("/api/settings/risk")
def put_risk_settings():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "expected a JSON object"}), 400
    try:
        norm = _normalize_risk_settings(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    payload = {
        "version": 1,
        **norm,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _atomic_write_json(RISK_SETTINGS_FILE, payload, indent=2)
    return jsonify(payload)


# --- Take-profit targets: up to three prices per symbol ----------------------
#
# Its own file rather than a column in the position settings, because the two
# live differently. A position band is a standing rule that outlasts any one
# position; a target belongs to the position it was written for and ends with
# it, so a plan left over from last year cannot judge a new position.
#
# The file stores what was decided: the prices, and the day each was set, which
# is where its history starts (a close from before the target existed is not
# the target being reached). set_on belongs to the server. A price that is kept
# keeps its date, a changed price starts again from today, so raising a target
# that was reached is how you say "not yet".
#
# Whether a tier has been reached is derived on every read: parser/targets.py.
PROFIT_TARGETS_FILE = UPLOAD_DIR / ".profit_targets.json"

_TARGET_MAX_TIERS = 3
_TARGET_MAX_PRICE = 1_000_000.0
_TARGET_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# The plan's prices no longer mean anything, or its history is gone, so a new
# plan starts from today even when it types the same numbers.
_TARGET_ENDED_STATES = ("expired", "split", "stale")


def _target_tiers(key: str, raw, stored: bool) -> list[dict]:
    """One symbol's tiers, lowest first. Only the stored form carries set_on."""
    if not isinstance(raw, list):
        raise ValueError(f"{key}: 'tiers' must be a list")
    if len(raw) > _TARGET_MAX_TIERS:
        raise ValueError(f"{key}: at most {_TARGET_MAX_TIERS} tiers")
    tiers: list[dict] = []
    for tier in raw:
        if not isinstance(tier, dict):
            raise ValueError(f"{key}: each tier must be an object")
        price = tier.get("price")
        # bool is an int to Python; true as a price is a client bug.
        if isinstance(price, bool):
            raise ValueError(f"{key}: tier price must be a number")
        try:
            val = float(price)
        except (TypeError, ValueError):
            raise ValueError(f"{key}: tier price must be a number") from None
        if val != val or val in (float("inf"), float("-inf")):
            raise ValueError(f"{key}: tier price must be a finite number")
        val = round(val, 4)
        if not 0.0 < val <= _TARGET_MAX_PRICE:
            raise ValueError(f"{key}: tier price must be above 0 and at most "
                             f"{_TARGET_MAX_PRICE:g}; got {price!r}")
        if tiers and val <= tiers[-1]["price"]:
            raise ValueError(f"{key}: each tier must be higher than the one before")
        entry = {"price": val}
        if stored:
            set_on = tier.get("set_on")
            if not (isinstance(set_on, str) and _TARGET_DATE_RE.match(set_on)):
                raise ValueError(f"{key}: tier has no valid set_on")
            entry["set_on"] = set_on
        tiers.append(entry)
    return tiers


def _normalize_profit_targets(raw: dict, stored: bool = False) -> dict:
    """Validate a {symbols, levered} body; raise ValueError on bad input.

    A symbol with no tiers left is dropped, so clearing its boxes removes it.
    `levered` follows the cluster list: null keeps the default in risk.js.
    """
    symbols = raw.get("symbols")
    if not isinstance(symbols, dict):
        raise ValueError("body must be an object with a 'symbols' map")
    if len(symbols) > 500:
        raise ValueError("too many symbols")
    out: dict[str, dict] = {}
    for sym, plan in symbols.items():
        key = str(sym or "").strip().upper()
        if not _SYMBOL_RE.match(key):
            raise ValueError(f"invalid symbol {sym!r}")
        if not isinstance(plan, dict):
            raise ValueError(f"{key}: entry must be an object")
        tiers = _target_tiers(key, plan.get("tiers"), stored)
        if tiers:
            out[key] = {"tiers": tiers}
    return {"symbols": out, "levered": _risk_symbol_list("levered", raw.get("levered"), 100)}


def _blank_profit_targets(read_error: bool = False) -> dict:
    return {"version": 1, "symbols": {}, "levered": None, "updated_at": "",
            "read_error": read_error}


def _read_profit_targets() -> dict:
    """The stored plans. read_error separates "the file is broken" from "none
    set": the panel must not ask for targets you already typed because it could
    not read them, nor put a held name back on the 10% line without saying so.
    """
    try:
        with open(PROFIT_TARGETS_FILE, "r", encoding="utf-8") as f:
            stored = json.load(f)
    except FileNotFoundError:
        return _blank_profit_targets()
    except (OSError, json.JSONDecodeError):
        return _blank_profit_targets(read_error=True)
    if not isinstance(stored, dict):
        return _blank_profit_targets(read_error=True)
    try:
        norm = _normalize_profit_targets(stored, stored=True)
    except ValueError:
        app.logger.warning("profit targets file is invalid; ignoring it")
        return _blank_profit_targets(read_error=True)
    return {"version": 1, **norm, "updated_at": stored.get("updated_at") or "",
            "read_error": False}


def _target_progress(symbols: dict, accounts: dict) -> dict | None:
    """Every plan read against the full snapshot history, per parser/targets.py.

    None when it could not be worked out, which the panel reports as "not
    judged". A reminder must never take the dashboard down with it, and an
    empty answer here would read as "nothing has been reached" — which is why
    the snapshots are read strictly: an unreadable file is not an empty one.
    """
    if not symbols:
        return {}
    try:
        snapshots = {acct_id: load_snapshots(UPLOAD_DIR, acct_id, limit=MAX_KEEP, strict=True)
                     for acct_id in accounts}
        return evaluate_targets(symbols, accounts, snapshots)
    except Exception:
        app.logger.exception("target progress failed")
        return None


@app.get("/api/settings/targets")
def get_profit_targets():
    return jsonify(_read_profit_targets())


@app.put("/api/settings/targets")
def put_profit_targets():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "expected a JSON object"}), 400
    try:
        norm = _normalize_profit_targets(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    previous = _read_profit_targets()["symbols"]
    accounts = _load_all_accounts()
    progress = _target_progress(previous, accounts) or {}
    today = datetime.now(timezone.utc).date().isoformat()
    for sym, plan in norm["symbols"].items():
        ended = (progress.get(sym) or {}).get("state") in _TARGET_ENDED_STATES
        kept = {} if ended else {
            tier["price"]: tier["set_on"]
            for tier in (previous.get(sym) or {}).get("tiers", [])}
        for tier in plan["tiers"]:
            tier["set_on"] = kept.get(tier["price"], today)
    payload = {
        "version": 1,
        **norm,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _atomic_write_json(PROFIT_TARGETS_FILE, payload, indent=2)
    return jsonify({**payload, "read_error": False,
                    "progress": _target_progress(norm["symbols"], accounts)})


# ---------------------------------------------------------------------------
# 13F superinvestor overlay
#
# Separate from the IBKR sync in every way that matters: a different source, a
# different cadence (quarterly, not daily), and no quota to burn — Dataroma is
# a public page with no throttle, so the "don't press refresh" rule that
# governs /api/refresh does not apply here. The cache is still a file rather
# than a per-request fetch because a full pass is ~83 managers plus
# continuation pages, i.e. 90-150 seconds, which no page load should wear.
# ---------------------------------------------------------------------------

DATAROMA_CACHE = UPLOAD_DIR / ".dataroma_cache.json"

_dataroma_lock = Lock()
_dataroma_state: dict = {"in_progress": False, "done": 0, "total": 0,
                         "started_at": None, "error": None, "finished_at": None}


def _read_dataroma() -> dict | None:
    try:
        with DATAROMA_CACHE.open(encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def _dataroma_work() -> None:
    """One full scrape, then publish atomically. Runs off the request thread."""
    def progress(done: int, total: int, _code: str) -> None:
        with _dataroma_lock:
            _dataroma_state["done"] = done
            _dataroma_state["total"] = total

    try:
        data = fetch_all_13f(progress=progress)
        _atomic_write_json(DATAROMA_CACHE, data)
        with _dataroma_lock:
            _dataroma_state["error"] = None
        app.logger.info("[13f] %s: %d rows across %d managers",
                        data.get("quarter"), data.get("row_count", 0),
                        len(data.get("managers", [])))
    except Exception as exc:  # noqa: BLE001 - surfaced to the UI verbatim
        app.logger.exception("[13f] scrape failed")
        with _dataroma_lock:
            _dataroma_state["error"] = str(exc)
    finally:
        with _dataroma_lock:
            _dataroma_state["in_progress"] = False
            _dataroma_state["finished_at"] = time.time()


@app.get("/api/superinvestors")
def superinvestors():
    """Cached 13F flows, or an empty envelope telling the UI to offer a fetch.

    `stale` is quarter-based, not age-based: a cache fetched five months ago
    is perfectly current right up until the next filing deadline passes, and
    nagging about its age in the meantime would train the user to ignore the
    banner that matters.
    """
    # Sent whole, all ~690KB of it. Trimming each ticker's actor list to the
    # few the panel renders was tried and reverted: Caddy already gzips
    # (`encode gzip`), which takes the body to ~104KB, and the trim only moved
    # that to ~99KB — 5KB is not worth a projection layer that can silently
    # drop the wrong side of a ticker.
    data = _read_dataroma()
    if data is None:
        return jsonify({"empty": True})
    due = data.get("next_due")
    data["stale"] = bool(due and date.today().isoformat() >= due)
    return jsonify(data)


@app.post("/api/superinvestors/refresh")
def superinvestors_refresh():
    with _dataroma_lock:
        if _dataroma_state["in_progress"]:
            return jsonify({"error": "already in progress"}), 409
        _dataroma_state.update({"in_progress": True, "done": 0, "total": 0,
                                "started_at": time.time(), "error": None,
                                "finished_at": None})
    try:
        threading.Thread(target=_dataroma_work, daemon=True, name="13f-scrape").start()
    except Exception:
        # Same claim..start gap the IBKR refresh guards: without this the slot
        # would stay held for the life of the process and every later press
        # would 409 with nothing actually running.
        app.logger.exception("[13f] worker thread failed to start")
        with _dataroma_lock:
            _dataroma_state["in_progress"] = False
        return jsonify({"error": "could not start 13F worker"}), 500
    return jsonify({"started": True}), 202


@app.get("/api/superinvestors/status")
def superinvestors_status():
    with _dataroma_lock:
        st = dict(_dataroma_state)
    out = {"in_progress": st["in_progress"], "done": st["done"],
           "total": st["total"], "error": st["error"]}
    if st["in_progress"] and st["started_at"]:
        out["elapsed_sec"] = int(time.time() - st["started_at"])
    return jsonify(out)


def _pass_budget_sec(specs: list) -> int:
    """Wall-clock ceiling for a whole pass, not for one query.

    _refresh_work fetches specs serially and each fetch_one gets the FULL
    per-query budget, so two accounts can burn twice FLEX_BUDGET_SEC. The
    button prints this number as "最长 N"; advertising the per-query figure
    would promise 45 minutes for a pass that may legitimately run 90.
    """
    return FLEX_BUDGET_SEC * max(1, len(specs))


# IBKR's per-query throttle is undocumented. Ten observed requests against
# this deployment's query split cleanly by the gap since the previous REQUEST
# — not since the previous success:
#
#     gap >= 23h22m   accepted (reference code issued) — 6 of 6
#     gap <= 18h39m   refused with 1001                — 4 of 4
#
# The real boundary is somewhere inside that bracket, so this constant is the
# conservative end of it and the result is a HINT, never a veto: the number is
# inferred from behaviour, and a rule that hard-blocks on an inference would
# be wrong exactly when the user most needs to override it.
#
# Why it is worth surfacing at all: under a daily schedule the scheduler has
# already claimed the day's single generation. A manual refresh inside the
# window does not merely fail on its own — the 1001 it earns is spent quota,
# and the next SCHEDULED run is the one that starves. 2026-09-05 11:21 (a
# manual press) is what took out 2026-09-06 06:00.
IBKR_QUERY_WINDOW_SEC = 23 * 3600

# Who owns the day's generation, decided by configuration rather than guessed.
#
# The advice above is a hint, and a hint is the right shape for "you are about
# to spend tomorrow's quota" — the user can see the whole picture and the code
# cannot. It is the wrong shape for a second copy of this app. A checkout run
# on a laptop is the same code with the same secrets pointed at the same Flex
# query (scripts/sync.env is shared with the container on purpose), so its
# button is not a second button — it is the same one, wired to the same single
# daily generation, minus every signal that would tell the person pressing it
# that the droplet already pulled three hours ago. 2026-09-19 08:59 UTC is what
# that costs: a press on a dev instance, 2h58m after the scheduled pull, spent
# the day on a 1001.
#
# Nothing in the process can tell the two apart, because there is nothing to
# tell apart — so ownership is declared, not detected, and it fails closed. The
# instance that holds the quota says so in its env; a copy inherits the
# credentials and not the claim.
def _env_flag(name: str) -> bool:
    """True for 1/true/yes/on, quotes tolerated.

    env_file values arrive quoted ("1") — the same reason flex_fetch strips
    them before use — and an instance that meant to turn a flag on must not be
    left off by its own quoting.
    """
    raw = os.environ.get(name, "").strip().strip('"').strip("'").lower()
    return raw in ("1", "true", "yes", "on")


ALLOW_MANUAL_REFRESH = _env_flag("ALLOW_MANUAL_REFRESH")


def _parse_iso(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value or "")
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _next_scheduled_run(now: datetime) -> datetime | None:
    """When the scheduler will next try, or None when it is switched off."""
    if AUTO_SYNC not in ("daily", "weekly"):
        return None
    at_hour = now.replace(hour=AUTO_SYNC_UTC_HOUR, minute=0, second=0, microsecond=0)
    if AUTO_SYNC == "daily":
        return at_hour if at_hour > now else at_hour + timedelta(days=1)
    target = _WEEKDAY_NUM.get(AUTO_SYNC_UTC_DAY, 5)
    for ahead in range(1, 9):
        candidate = at_hour + timedelta(days=ahead - 1)
        if candidate > now and candidate.weekday() == target:
            return candidate
    return None


def _manual_refresh_advice(state: dict, all_held: bool = False) -> dict:
    """Would pressing the button now spend quota the scheduler is about to need?

    Advisory only — see IBKR_QUERY_WINDOW_SEC. "last request" is read from the
    sync state rather than the in-process clock so a container restart does not
    silently reset the warning.

    all_held: every configured query has a live kept reference code, so a
    press would only GetStatement those — nothing to warn about.
    """
    if all_held:
        return {"risky": False, "held": True}
    last = _parse_iso(state.get("last_run_at"))
    if last is None:
        return {"risky": False}
    since = int((datetime.now(timezone.utc) - last).total_seconds())
    if since >= IBKR_QUERY_WINDOW_SEC:
        return {"risky": False, "since_sec": since}
    nxt = _next_scheduled_run(datetime.now(timezone.utc))
    return {
        "risky": True,
        "since_sec": since,
        "window_sec": IBKR_QUERY_WINDOW_SEC,
        "next_scheduled": nxt.isoformat(timespec="seconds") if nxt else "",
    }


def _refresh_specs() -> tuple[list, tuple[dict, int] | None]:
    """Resolve ACCOUNTS into specs, or the (payload, status) to return instead."""
    accounts_env = os.environ.get("ACCOUNTS", "").strip()
    if not accounts_env:
        return [], ({"error": "ACCOUNTS env var not configured on server"}, 500)
    specs = parse_accounts_env(accounts_env)
    if not specs:
        return [], ({"error": "ACCOUNTS env var malformed"}, 500)
    return specs, None


def _try_claim_refresh(trigger: str) -> tuple[tuple[dict, int] | None, int]:
    """Take the single refresh slot, or explain why not.

    Returns (refusal, run_id). When refusal is None the slot is ours and the
    caller owes exactly one _release_refresh(). Refuse if another pass is in
    flight or one *finished* too recently — we don't care whether it
    succeeded, since IBKR throttles by request, not by outcome. Both refusals
    carry a "wait N seconds" hint so the UI can format a friendly message
    rather than guessing.
    """
    now = time.time()
    with _refresh_lock:
        if _refresh_state["in_progress"]:
            return ({"error": "refresh already in progress",
                     "run_id": _refresh_state["run_id"]}, 429), 0
        elapsed = now - _refresh_state["last_finished"]
        if elapsed < REFRESH_MIN_INTERVAL_SEC:
            wait = int(REFRESH_MIN_INTERVAL_SEC - elapsed)
            return ({"error": f"too soon — wait {wait}s before refreshing again",
                     "retry_after_sec": wait}, 429), 0
        _refresh_state["in_progress"] = True
        _refresh_state["started_at"] = now
        _refresh_state["trigger"] = trigger
        _refresh_state["run_id"] += 1
        return None, _refresh_state["run_id"]


def _release_refresh(stamp: bool = True) -> None:
    """Free the slot and (normally) stamp the cool-down.

    Stamping here rather than at each call site is what makes the guarantee
    hold for the async path too: whatever happened inside the pass, the gap
    is owed from the moment it ended. stamp=False is for the one caller that
    claimed but never reached IBKR (a worker thread that failed to start):
    no request was made, so no gap is owed.
    """
    with _refresh_lock:
        _refresh_state["in_progress"] = False
        if stamp:
            _refresh_state["last_finished"] = time.time()


def _record_refresh_result(payload: dict, trigger: str) -> None:
    """Remember a completed pass — for /api/refresh/status and the banner."""
    with _refresh_lock:
        _refresh_state["last_result"] = payload
        _refresh_state["last_result_at"] = datetime.now(timezone.utc).isoformat(
            timespec="seconds")
        _refresh_state["last_result_run_id"] = _refresh_state["run_id"]
    _record_sync_outcome(payload, trigger)


# --- Reference codes kept across a timeout -----------------------------------
#
# SendRequest spends the query's ~24h generation and hands back a reference
# code; GetStatement against that code is free (lesson #23). Until 2026-11 a
# pass that ran out of poll budget threw the code away with the exception —
# and with it a statement IBKR was still generating and would have handed over
# soon after. 2026-11-03 and 2026-11-10 each lost a day that way (lesson #26).
#
# Now the code survives a failure that leaves the generation alive: the poll
# budget ran out while IBKR still said "in progress", or the network stayed
# down. (Any coded IBKR error is its verdict on the code and drops it — see
# poll_statement.) It is written here, on the volume so a rebuild keeps it,
# and fetched again with GetStatement only:
#
#   - by the scheduler, every PENDING_RESUME_EVERY_SEC, each look a short poll
#     (PENDING_RESUME_POLLS), until the statement arrives or the code dies;
#   - by any button or scheduled pass for that query while the code is live,
#     INSTEAD of a fresh SendRequest — so 刷新 after a timeout fetches the
#     paid-for statement rather than spending tomorrow's quota on a 1001.
#
# A code older than PENDING_MAX_AGE_SEC is dropped. A statement that has not
# come in that long is not coming, and the next day's run (24h after the
# request) must ask for fresh data rather than wait on yesterday's.
PENDING_FILE = UPLOAD_DIR / ".flex_pending.json"
PENDING_RESUME_EVERY_SEC = 30 * 60
PENDING_RESUME_POLLS = 20          # x FLEX_POLL_INTERVAL: ~5 minutes per look
PENDING_MAX_AGE_SEC = 20 * 3600
_pending_lock = Lock()


def _read_pending() -> dict:
    """{tag: entry} as stored; anything unreadable counts as nothing kept."""
    try:
        with open(PENDING_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {tag: e for tag, e in data.items() if isinstance(e, dict) and e.get("ref")}


def _looks(entry: dict) -> int:
    """How many passes have tried the code; a hand-edited file must not 500."""
    try:
        return int(entry.get("looks") or 0)
    except (TypeError, ValueError):
        return 0


def _live_pending(now: datetime) -> dict:
    """The kept codes still worth asking about. Expired ones leave the file."""
    with _pending_lock:
        stored = _read_pending()
        live = {}
        for tag, entry in stored.items():
            at = _parse_iso(entry.get("requested_at"))
            if at is not None and (now - at).total_seconds() < PENDING_MAX_AGE_SEC:
                live[tag] = entry
            else:
                app.logger.warning("[%s] gave up on the reference code kept since %s "
                                   "after %d looks", tag, entry.get("requested_at", "?"),
                                   _looks(entry))
        if live != stored:
            _atomic_write_json(PENDING_FILE, live)
        return live


def _keep_pending(tag: str, ref: str, requested_at: str, trigger: str,
                  error: str, now: datetime) -> dict:
    with _pending_lock:
        stored = _read_pending()
        prev = stored.get(tag) or {}
        entry = {
            "ref": ref,
            # The SendRequest's time, not this look's: the age limit and the
            # quota window both run from when the generation was paid for.
            "requested_at": requested_at,
            "trigger": prev.get("trigger") or trigger,
            "looks": _looks(prev) + 1,
            "last_try_at": now.isoformat(timespec="seconds"),
            "last_error": error[:300],
        }
        stored[tag] = entry
        _atomic_write_json(PENDING_FILE, stored)
        return entry


def _drop_pending(tag: str) -> None:
    with _pending_lock:
        stored = _read_pending()
        if tag in stored:
            del stored[tag]
            _atomic_write_json(PENDING_FILE, stored)


def _next_look_at(entry: dict) -> datetime | None:
    last = _parse_iso(entry.get("last_try_at"))
    return last + timedelta(seconds=PENDING_RESUME_EVERY_SEC) if last else None


def _scheduled_look_at(entry: dict) -> datetime | None:
    """When the scheduler will look again — None when only the button will:
    the scheduler thread runs only under AUTO_SYNC daily/weekly, and a time
    nobody is going to keep must not be printed on the page."""
    return _next_look_at(entry) if AUTO_SYNC in ("daily", "weekly") else None


def _pending_due(now: datetime) -> bool:
    """Is a kept code waiting for its next look?"""
    return any((_next_look_at(e) or now) <= now for e in _live_pending(now).values())


def _pending_summary(now: datetime) -> list[dict]:
    """What the page may know about kept codes — never the code itself."""
    out = []
    for tag, entry in sorted(_live_pending(now).items()):
        nxt = _scheduled_look_at(entry)
        at = _parse_iso(entry.get("requested_at"))
        out.append({
            "tag": tag,
            "requested_at": entry.get("requested_at", ""),
            "looks": _looks(entry),
            "next_try_at": nxt.isoformat(timespec="seconds") if nxt else "",
            "gives_up_at": (at + timedelta(seconds=PENDING_MAX_AGE_SEC)).isoformat(
                timespec="seconds") if at else "",
        })
    return out


def _refresh_work(specs: list, trigger: str) -> tuple[dict, int]:
    """One full IBKR sync pass over already-claimed specs.

    Fetches every account serially, parses each CSV through parse_ibkr_auto
    and writes per-account JSON. Returns (payload, http_status); the payload
    carries a per-account result map so callers can report partial success.
    Does no claiming of its own — the caller holds the slot — which is what
    lets the synchronous scheduler and the async button share one body.

    A query with a live kept reference code is fetched with GetStatement on
    that code rather than a fresh SendRequest, whoever triggered the pass. The
    "resume" trigger (the scheduler's periodic look) touches ONLY such queries,
    with a short poll; the others are not part of a resume at all.
    """
    results: list[dict] = []
    kept = _live_pending(datetime.now(timezone.utc))
    for spec in specs:
        held = kept.get(spec.tag)
        if trigger == "resume" and not held:
            continue
        # tag only — the UI doesn't need query ids and there's no point
        # echoing config back out of the API.
        entry = {"tag": spec.tag}
        requested_at = (held["requested_at"] if held
                        else datetime.now(timezone.utc).isoformat(timespec="seconds"))
        try:
            # A ridden-out reset is not a non-event — it is the difference
            # between today's data and a burnt day of quota, and this callback
            # is the only place it is ever recorded. A silent retry would make
            # the failure that motivated it invisible in exactly the logs
            # where it was first diagnosed.
            def on_retry(msg, _tag=spec.tag):
                app.logger.warning("[%s] %s", _tag, msg)

            if held:
                # Already paid for: look at that generation again rather than
                # spend another. A resume looks briefly and comes back in half
                # an hour; a button or scheduled pass waits the full budget.
                entry["resumed"] = True
                app.logger.info("[%s] fetching the reference code kept since %s (look %d)",
                                spec.tag, held["requested_at"], _looks(held) + 1)
                csv_body = poll_statement(
                    spec, held["ref"], on_retry=on_retry,
                    max_polls=PENDING_RESUME_POLLS if trigger == "resume" else FLEX_MAX_POLLS)
                _drop_pending(spec.tag)       # delivered: the code has done its job
            else:
                csv_body = fetch_one(spec, on_retry=on_retry)
            # A refresh you had to wait out a throttle for is worth one log
            # line: the section list says whether the *query* carries what
            # a panel needs (Cash Transactions for dividends, say), which
            # no amount of re-reading the parser can tell you.
            sections = describe_sections(csv_body)
            app.logger.info("[%s] fetched %d bytes, sections: %s",
                            spec.tag, len(csv_body), ", ".join(sections) or "none")
            payload = parse_ibkr_auto(csv_body)
            saved, skipped = _save_accounts(payload)
            entry.update({"ok": bool(saved), "accounts": saved, "sections": sections})
            if skipped:
                entry.update(skipped=list(skipped), reasons=skipped, error=_skip_message(skipped))
            elif not saved:
                entry["error"] = "statement contains no valid account ids"
        except FlexFetchError as exc:
            # exc.raw is IBKR's own envelope, token-redacted — the parsed
            # code/message drop everything IBKR said around them, and that
            # remainder is the whole point when the code list comes up short.
            app.logger.warning("[%s] refresh failed: %s | code=%s permanent=%s | raw: %s",
                               spec.tag, exc, exc.code or "-", exc.permanent,
                               exc.raw or "<empty>")
            error = str(exc)
            if exc.reference:
                now = datetime.now(timezone.utc)
                look = _keep_pending(spec.tag, exc.reference, requested_at, trigger, error, now)
                nxt = _scheduled_look_at(look)
                when = f"{nxt:%H:%M}Z 接着取" if nxt else "下次刷新时接着取"
                error = f"{error} · 已保留 reference code，{when}（不花配额）"
                entry["pending"] = True
                app.logger.info("[%s] reference code kept (look %d), next look %s",
                                spec.tag, look["looks"], nxt.isoformat() if nxt else "-")
            elif held:
                # IBKR answered with an error: that is its verdict on the
                # code, so stop asking about it (lesson #11 is what asking
                # again on a schedule can turn into).
                _drop_pending(spec.tag)
                error = f"{error} · 保留的 reference code 已失效"
            entry.update({"ok": False, "error": error, "code": exc.code,
                          "permanent": exc.permanent, "raw": exc.raw})
        except Exception as exc:  # pragma: no cover - surface parse errors
            app.logger.exception("[%s] parse failed", spec.tag)
            entry.update({"ok": False, "error": f"parse failed: {exc}"})
        results.append(entry)

    if trigger == "resume" and not results:
        # Every kept code expired between the due check and now: nothing was
        # looked at, so nothing may be written over the last real verdict.
        return {"ok": False, "results": []}, 200

    any_ok = any(r.get("ok") for r in results)
    out = {"ok": any_ok, "results": results}
    app.logger.info("[refresh:%s] %s", trigger,
                    "ok" if any_ok else "all accounts failed")
    _record_refresh_result(out, trigger)
    return out, 200


def _run_refresh(trigger: str) -> tuple[dict, int]:
    """One full IBKR sync pass, synchronously — the scheduler's entry point.

    The dashboard button takes the async route (/api/refresh) instead; both
    go through the same slot, so they can never hit IBKR concurrently or in
    quick succession.
    """
    specs, err = _refresh_specs()
    if err:
        return err
    refusal, _run_id = _try_claim_refresh(trigger)
    if refusal:
        return refusal
    try:
        return _refresh_work(specs, trigger)
    finally:
        # Even a fetch that raised reached IBKR and still owes the gap —
        # arguably more so, since a timeout leaves a generation running on
        # their side.
        _release_refresh()


@app.post("/api/refresh")
def refresh():
    """Start an IBKR sync in the background and return immediately.

    A pass can now outlast any browser's patience (see FLEX_BUDGET_SEC), so
    blocking the request bought nothing but a spinner that spun for the whole
    poll budget and a response nobody was still waiting for. Config errors
    and the throttle are still settled synchronously — those answers are
    instant and the button should hear them at once — and only the slow part
    moves to a thread. Progress is read back from /api/refresh/status.

    The thread is deliberately not one of gunicorn's: a pass no longer
    occupies a request thread at all, so the UI keeps its full pool while a
    45-minute fetch runs.
    """
    # Ahead of the config check on purpose: an instance that does not own the
    # quota should say so even when its ACCOUNTS is fine, because a working
    # config is exactly what makes a dev copy dangerous.
    if not ALLOW_MANUAL_REFRESH:
        return jsonify({
            "error": "manual refresh is not enabled on this instance",
            "detail": "这个实例没有被授予 IBKR 配额。同一个 Flex query 每天大约"
                      "只放行一次生成，而开发副本与生产共用同一套凭据 —— 在这里"
                      "点一次，花掉的是计划同步的额度。要在某个实例上开启，"
                      "在它的环境里设 ALLOW_MANUAL_REFRESH=1。",
        }), 409
    specs, err = _refresh_specs()
    if err:
        return jsonify(err[0]), err[1]
    refusal, run_id = _try_claim_refresh("button")
    if refusal:
        return jsonify(refusal[0]), refusal[1]

    def worker() -> None:
        try:
            _refresh_work(specs, "button")
        except Exception as exc:  # pragma: no cover - must not strand the slot
            app.logger.exception("[refresh:button] pass crashed")
            _record_refresh_result(
                {"ok": False,
                 "results": [{"tag": "-", "ok": False,
                              "error": f"internal error: {exc}"}]},
                "button")
        finally:
            _release_refresh()

    try:
        threading.Thread(target=worker, daemon=True, name=f"refresh-{run_id}").start()
    except Exception:
        # The claim..start gap has no worker finally to lean on: if the thread
        # never starts (fd/memory pressure), nothing would ever release the
        # slot, and every later press — and the scheduler — would be refused
        # "already in progress" until a restart. The synchronous path guards
        # the same gap with try/finally; this is its async twin. No cool-down
        # stamped: nothing reached IBKR.
        app.logger.exception("[refresh:button] worker thread failed to start")
        _release_refresh(stamp=False)
        return jsonify({"error": "could not start refresh worker"}), 500
    return jsonify({"started": True, "run_id": run_id,
                    "budget_sec": _pass_budget_sec(specs)}), 202


@app.get("/api/refresh/status")
def refresh_status():
    """Progress of the current (or most recent) sync pass.

    Polled by the button while a pass runs, and read once on page load — so a
    refresh started before a reload, or one the scheduler began with nobody
    watching, shows a live spinner instead of a button that looks idle.
    """
    with _refresh_lock:
        st = dict(_refresh_state)
    # Recomputed rather than remembered: the answer depends only on how many
    # accounts are configured, and a stale copy would outlive an ACCOUNTS edit.
    specs, _err = _refresh_specs()
    out: dict = {"in_progress": st["in_progress"],
                 "budget_sec": _pass_budget_sec(specs)}
    if st["in_progress"]:
        out["run_id"] = st.get("run_id", 0)
        out["trigger"] = st.get("trigger", "")
        out["elapsed_sec"] = int(time.time() - (st.get("started_at") or time.time()))
    if st.get("last_result"):
        out["last"] = {"run_id": st.get("last_result_run_id", 0),
                       "at": st.get("last_result_at", ""),
                       **st["last_result"]}
    # Read by the button as a pre-flight: IBKR hands out about one generation
    # of this query a day and the scheduler already has a claim on it. A
    # query holding a kept code would not spend any, so when they all do, the
    # press is safe.
    sync_state = _read_sync_state()
    pending = _pending_summary(datetime.now(timezone.utc))
    held_tags = {p["tag"] for p in pending}
    out["last_run_at"] = sync_state.get("last_run_at", "")
    out["pending"] = pending
    out["manual"] = _manual_refresh_advice(
        sync_state, all_held=bool(specs) and all(s.tag in held_tags for s in specs))
    # So the button can be dead on arrival rather than dead on press: a dev
    # copy should look inert, not look ready and then 409.
    out["manual_allowed"] = ALLOW_MANUAL_REFRESH
    return jsonify(out)

# --- Auto-sync: the in-app replacement for the retired bash+cron path -------
#
# The old crontab ran scripts/ibkr_sync.sh on the host: a separate code path
# with its own retry ladder that could walk itself into IBKR's 1025 lockout
# (lesson 11), invisible from the dashboard. This thread reuses _run_refresh
# verbatim — same fetcher, same token redaction, same PERMANENT_CODES (now
# including 1025), same throttle as the button — and records every attempt
# where the UI can show it.
#
#   AUTO_SYNC          off (default) | daily | weekly
#   AUTO_SYNC_UTC_HOUR first attempt at/after this UTC hour (default 9 —
#                      ≈ after the US close's statement is available)
#   AUTO_SYNC_UTC_DAY  weekly only: mon..sun (default sat)
#
# One attempt per due-day, deliberately with NO automatic retry: a failed
# pull waits for the next due day (or the manual button) rather than
# hammering a throttled endpoint into a lockout.

AUTO_SYNC = os.environ.get("AUTO_SYNC", "off").strip().lower()
SYNC_STATE_FILE = UPLOAD_DIR / ".auto_sync_state.json"

_WEEKDAY_NUM = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _parse_sync_hour(raw: str) -> int:
    """0-23, defaulting to 9 — a typo in an env file must degrade the
    schedule, never crash the whole app at import (gunicorn + restart:
    unless-stopped would turn that into a boot loop taking the dashboard
    down with it)."""
    try:
        hour = int((raw or "").strip().strip('"').strip("'") or 9)
    except ValueError:
        app.logger.warning("AUTO_SYNC_UTC_HOUR=%r is not an integer; using 9", raw)
        return 9
    if not 0 <= hour <= 23:
        app.logger.warning("AUTO_SYNC_UTC_HOUR=%r out of 0-23; using 9", raw)
        return 9
    return hour


def _parse_sync_day(raw: str) -> str:
    day = ((raw or "").strip().strip('"').strip("'").lower() or "sat")[:3]
    if day not in _WEEKDAY_NUM:
        app.logger.warning("AUTO_SYNC_UTC_DAY=%r not mon..sun; using sat", raw)
        return "sat"
    return day


AUTO_SYNC_UTC_HOUR = _parse_sync_hour(os.environ.get("AUTO_SYNC_UTC_HOUR", "9"))
AUTO_SYNC_UTC_DAY = _parse_sync_day(os.environ.get("AUTO_SYNC_UTC_DAY", "sat"))


def _auto_sync_due(now_utc: datetime, mode: str, hour: int, day: str,
                   last_attempt_date: str) -> bool:
    """True when a scheduled attempt should fire — at most once per due-day."""
    if mode not in ("daily", "weekly"):
        return False
    if now_utc.hour < hour:
        return False
    if mode == "weekly" and now_utc.weekday() != _WEEKDAY_NUM.get(day, 5):
        return False
    return last_attempt_date != now_utc.date().isoformat()


def _read_sync_state() -> dict:
    try:
        with open(SYNC_STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


# Every read-modify-write of the sync state goes through this. Two writers
# exist — the scheduler stamping/rolling back its attempt marker, and a button
# worker recording an outcome — and they are NOT mutually exclusive: the
# scheduler can be refused (429) by a button pass that is still running and
# about to write its own result. Without this, either side can read, be
# overtaken, and write back a whole dict that erases the other's fields.
_sync_state_lock = Lock()


def _write_sync_state(state: dict) -> None:
    _atomic_write_json(SYNC_STATE_FILE, state)


def _stamp_sync_attempt(now: datetime) -> dict:
    """Claim the scheduler's slot for today. Returns the pre-stamp snapshot."""
    with _sync_state_lock:
        prev = _read_sync_state()
        _write_sync_state({**prev, "last_attempt_date": now.date().isoformat(),
                           "last_attempt": now.isoformat(timespec="seconds")})
    return prev


def _restore_sync_attempt(prev: dict) -> None:
    """Undo the attempt stamp, keeping any outcome written meanwhile.

    Restoring the whole snapshot would be simpler and wrong: a button worker
    that finished during our refused attempt has already written ok/detail/
    last_success, and a verbatim restore would throw that away — including the
    one field the staleness banner counts from.
    """
    with _sync_state_lock:
        state = _read_sync_state()
        for key in ("last_attempt_date", "last_attempt"):
            if key in prev:
                state[key] = prev[key]
            else:
                state.pop(key, None)
        _write_sync_state(state)


def _record_sync_outcome(payload: dict, trigger: str) -> None:
    """Fold a completed pass into the sync state file.

    Writes the OUTCOME fields only, never last_attempt_date — that one is the
    scheduler's once-a-day slot marker, and a button press must not eat the
    day's automatic attempt. It should still move "when did data last actually
    arrive", though, which is what the staleness banner reads: last_success is
    the only honest source for "how long have we been flying blind", since the
    statement's own period end lags the fetch by a couple of days.
    """
    verdicts = {
        str(r.get("tag", "?")): {
            "ok": bool(r.get("ok") and not r.get("skipped")),
            "pending": bool(r.get("pending")),
            "detail": str(r.get("error") or ("ok" if r.get("ok") else "?")),
        }
        for r in payload.get("results", [])
    }
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _sync_state_lock:
        state = _read_sync_state()
        # Pre-upgrade state files carry ok/last_attempt but no last_success.
        # Without this, the first failure after a deploy makes the banner
        # announce "尚无成功记录" about a box that synced fine yesterday.
        if "last_success" not in state and state.get("ok"):
            legacy = state.get("last_run_at") or state.get("last_attempt")
            if legacy:
                state["last_success"] = legacy
        if trigger == "resume":
            # A resume looks only at the queries still holding a code; the
            # rest keep the verdict their last full pass gave them. Judged on
            # its own, one account's late delivery would paint a green ✓ over
            # another account's hard failure.
            prior = state.get("verdicts")
            if isinstance(prior, dict):
                verdicts = {**{t: v for t, v in prior.items() if isinstance(v, dict)},
                            **verdicts}
        # payload["ok"] means "at least one spec succeeded" — the right rule for
        # the partial-success toast, the wrong one to persist as health. One
        # account failing forever would hide behind another's success: green ✓ in
        # the header, no banner, and last_success creeping forward the whole time.
        ok = bool(verdicts) and all(v.get("ok") for v in verdicts.values())
        detail = "; ".join(
            f"{tag}: {v.get('detail') or '?'}" for tag, v in verdicts.items()
        ) or (payload.get("error") or "")
        # Everything that failed kept its reference code: waiting on IBKR, not
        # broken. The page shows it as waiting, not red, only while the codes
        # are still live.
        waiting = not ok and bool(verdicts) and all(
            v.get("ok") or v.get("pending") for v in verdicts.values())
        state.update({"mode": AUTO_SYNC, "ok": ok, "detail": detail[:500],
                      "verdicts": verdicts, "waiting": waiting})
        if trigger == "resume":
            # A resume sent no SendRequest. last_run_at is what the quota
            # warning reads as "IBKR last saw a request" and the header as
            # "the last pass that asked"; moving it here would make the button
            # warn for 23 hours after every half-hourly look.
            state["last_resume_at"] = now_iso
        else:
            state.update({"last_run_at": now_iso, "last_run_trigger": trigger})
        if ok:
            state["last_success"] = now_iso
        _write_sync_state(state)


def _auto_sync_tick(now: datetime) -> str:
    """One minute of the scheduler. Returns what it did, for the log and tests:
    "" (nothing due), "run", "refused" (our own slot said no — retried next
    tick), or "resume" (a kept reference code was looked at again).
    """
    state = _read_sync_state()
    if _auto_sync_due(now, AUTO_SYNC, AUTO_SYNC_UTC_HOUR,
                      AUTO_SYNC_UTC_DAY, state.get("last_attempt_date", "")):
        # Stamp the attempt BEFORE running: a crash mid-pull must not
        # turn into a retry loop against a throttled endpoint.
        prev = _stamp_sync_attempt(now)
        payload, status = _run_refresh("auto")
        if status == 429:
            # Our OWN throttle/lock refused — zero requests reached IBKR,
            # so this must not consume the day's single attempt (a button
            # press at 08:57 would otherwise skip a whole daily/weekly
            # slot). Roll the attempt marker back; the next 60s tick
            # retries once the cool-down passes. The one-attempt-per-day
            # rule guards IBKR quota, and this branch never spent any.
            #
            # Writing a fresh last_attempt here would be a lie in the
            # header: ok/detail still describe the PREVIOUS run, so the
            # top bar would pair a just-now timestamp with an older ✓ and
            # claim a sync that never reached IBKR. Only the two attempt
            # fields are rolled back — whoever refused us is very likely a
            # button pass still in flight, and its outcome must survive.
            _restore_sync_attempt(prev)
            return "refused"
        if status != 200:
            # A pass that never reached _refresh_work (bad ACCOUNTS, say)
            # recorded nothing, so the header would pair this run's fresh
            # timestamp with the PREVIOUS run's verdict. Record it here.
            _record_sync_outcome(payload, "auto")
        # Otherwise the outcome fields are already in — _refresh_work wrote
        # them through the same helper the button uses. Re-writing them
        # here would only give the two copies room to drift; the
        # attempt-slot fields stamped above stay exactly as they are.
        state = _read_sync_state()
        ok = bool(state.get("ok"))
        app.logger.info("[auto-sync] %s: %s", "ok" if ok else "FAILED", state.get("detail", ""))
        return "run"
    # Between scheduled runs: look again at a kept reference code whose half
    # hour is up. GetStatement only — no attempt stamp, no quota — and a
    # refusal (a pass in flight, the cool-down) simply waits for a later tick.
    if _pending_due(now):
        payload, status = _run_refresh("resume")
        if status != 200:
            return "refused"
        app.logger.info("[auto-sync] resume: %s", _read_sync_state().get("detail", ""))
        return "resume"
    return ""


def _auto_sync_loop() -> None:
    app.logger.info("[auto-sync] scheduler on: %s at %02d:00 UTC%s",
                    AUTO_SYNC, AUTO_SYNC_UTC_HOUR,
                    f" ({AUTO_SYNC_UTC_DAY})" if AUTO_SYNC == "weekly" else "")
    while True:
        time.sleep(60)
        try:
            _auto_sync_tick(datetime.now(timezone.utc))
        except Exception:
            app.logger.exception("[auto-sync] loop error")
        try:
            _refresh_market()          # a no-op until the cache is past its TTL
        except Exception:
            app.logger.exception("[market] loop error")
        try:
            _notify_tick()             # a no-op unless configured and due
        except Exception:
            app.logger.exception("[notify] loop error")


if AUTO_SYNC in ("daily", "weekly"):
    # Started at import so an unattended droplet syncs without anyone
    # opening the page. Under the flask dev reloader the module imports in
    # TWO processes, and _refresh_lock is per-process memory — the parent's
    # scheduler could fetch concurrently with a button press served by the
    # child. Only the serving process (WERKZEUG_RUN_MAIN=true) may start
    # the thread; under gunicorn (module imported, __name__ != "__main__",
    # single worker per Dockerfile) production gets exactly one.
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true" or __name__ != "__main__":
        threading.Thread(target=_auto_sync_loop, daemon=True, name="auto-sync").start()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5050"))
    app.run(host="127.0.0.1", port=port, debug=True)

"""回测回归 (regression backtest): 用冻结的日收盘逐日重放 parser/cta_state.py 的 CTA 三状态,
产出一份确定的指标, 和仓库里的基线比。

目的: 改了 cta_state 的模型 (回看期、目标波动率、EWMA、分位窗口) 或三状态的线 (LOADED_PCTL、
EXHAUSTED_POS、VOL_DECLINE、VIX_INVERTED……), 合并前就看得见它让 2008 年以来每天的状态、以及
模块文档里引用的那些数字 (loaded 之后 20 天跌 5% 以上的比例、exhausted 之后还会再卖多少……)
怎么变。CI 把"main 的基线 vs 本 PR"贴进 PR 评论; 结果和 PR 里提交的基线不一致就判红 —— 不是说
改坏了, 是要你看过评论后 `--update` 把新基线一起提交。指标好坏由人判断, CI 不按收益拦合并。

重放口径 (贴着线上 compute()):
  - 每个交易日 d, cta_state.index_model 只拿截至 d 的收盘 (QQQ/SPY 全部历史, 线上 days=None);
  - VIX: 取 d 及以前 VIX 和 VIX3M 都有收盘的最后一天, 和线上一样 round 后传给 classify;
  - 从 2008-01-02 开始 (VIX3M 2006-07 才有; 分位至少要 252 个点), 含 2008、2020、2022 三段大跌。
  - "跌 5%": d 之后 20 个交易日内任一收盘比 d 的收盘低 5% 以上 (含当天之后的第 1..20 天)。
  - "再卖": d 之后 10 个交易日内模型仓位比 d 再低 0.5 / 0.25 以上。

数据: tests/fixtures/backtest/closes.csv.gz (scripts/freeze_regression_data.py 生成, 截至 2026-12-03)。
只用标准库, 和 app 一样不依赖 pandas。

运行:
  python scripts/regression_backtest.py                 # 重放并和基线比, 不一致退出码 1
  python scripts/regression_backtest.py --update        # 硬规则过了才覆盖基线
  python scripts/regression_backtest.py --out new.json  # 只写结果
  python scripts/regression_backtest.py --check new.json  # 拿算好的结果和基线比 (CI 用)
"""
from __future__ import annotations

import argparse
import bisect
import concurrent.futures as cf
import csv
import gzip
import hashlib
import io
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from parser import cta_state as cs                 # noqa: E402
from regression_report import diff_markdown, fmt   # noqa: E402

DATA = ROOT / "tests" / "fixtures" / "backtest" / "closes.csv.gz"
BASELINE = ROOT / "tests" / "fixtures" / "backtest" / "baseline.json"
START = "2008-01-02"
DOC_START = "2016-01-01"       # 模块文档里的数字用的是 2016-2026
INDEXES = ("QQQ", "SPY")
STATES = ("selling", "loaded", "exhausted", "neutral", "unknown")
FALL_PCT, FALL_SESSIONS = 0.05, 20
SELL_SESSIONS, SELL_BIG, SELL_SMALL = 10, 0.5, 0.25


# ---------------------------------------------------------------- 数据

def load_data(path: Path = DATA) -> dict[str, list[tuple[str, float]]]:
    out: dict[str, list[tuple[str, float]]] = {}
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            out.setdefault(r["symbol"], []).append((r["date"], float(r["close"])))
    for rows in out.values():
        rows.sort()
    return out


def data_fingerprint(path: Path = DATA) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def vix_lookup(data: dict) -> tuple[list[str], list[dict]]:
    """VIX 和 VIX3M 都有收盘的日子 -> 线上 compute() 里那份 vix dict。"""
    v, v3 = dict(data[cs.VIX]), dict(data[cs.VIX3M])
    days = sorted(set(v) & set(v3))
    return days, [{"as_of": d, "vix": round(v[d], 2), "vix3m": round(v3[d], 2),
                   "ratio": round(v[d] / v3[d], 3)} for d in days]


def vix_asof(days: list[str], vals: list[dict], d: str) -> dict | None:
    i = bisect.bisect_right(days, d) - 1
    return vals[i] if i >= 0 else None


# ---------------------------------------------------------------- 重放

def replay_index(rows: list[tuple[str, float]], vix_days: list[str], vix_vals: list[dict],
                 start: str = START, end: str | None = None) -> list[dict]:
    """逐日 -> [{date, state, close, position}]。每天只给 index_model 截至当天的收盘。"""
    out = []
    first = bisect.bisect_left([d for d, _ in rows], start)
    for i in range(first, len(rows)):
        d = rows[i][0]
        if end is not None and d > end:
            break
        m = cs.index_model(rows[:i + 1])
        c = cs.classify(m, vix_asof(vix_days, vix_vals, d))
        out.append({"date": d, "state": c["state"], "close": m["close"],
                    "position": m["position"]})
    return out


def _worker(args):
    sym, rows, vd, vv = args
    return sym, replay_index(rows, vd, vv)


# ---------------------------------------------------------------- 指标

def _r4(x):
    if x is None:
        return None
    x = float(x)
    return None if math.isnan(x) else round(x, 4)


def _state_stats(rows: list[dict], idx: list[int]) -> dict:
    """这些天之后: 20 天内跌 5% 以上的比例、20 天收益均值、10 天内再卖 0.5 / 0.25 的比例。"""
    n = len(rows)
    fall, fwd, big, small = [], [], [], []
    for i in idx:
        c, p = rows[i]["close"], rows[i]["position"]
        if i + FALL_SESSIONS < n:
            nxt = [rows[j]["close"] for j in range(i + 1, i + FALL_SESSIONS + 1)]
            fall.append(min(nxt) / c - 1 <= -FALL_PCT)
            fwd.append(rows[i + FALL_SESSIONS]["close"] / c - 1)
        if i + SELL_SESSIONS < n:
            low = min(rows[j]["position"] for j in range(i + 1, i + SELL_SESSIONS + 1))
            big.append(low <= p - SELL_BIG)
            small.append(low <= p - SELL_SMALL)
    mean = lambda xs: _r4(sum(xs) / len(xs)) if xs else None     # noqa: E731
    return {"days": len(idx), "fall5_20": mean(fall), "fall5_20_n": sum(fall),
            "fwd20_mean": mean(fwd), "sell05_10": mean(big), "sell025_10": mean(small),
            "sell05_10_n": sum(big)}


def index_summary(rows: list[dict], since: str) -> dict:
    sel = [i for i, r in enumerate(rows) if r["date"] >= since]
    out = {"days": len(sel), "first": rows[sel[0]]["date"] if sel else None,
           "all": _state_stats(rows, sel), "states": {}}
    for st in STATES:
        idx = [i for i in sel if rows[i]["state"] == st]
        entries = sum(1 for i in idx if i == 0 or rows[i - 1]["state"] != st)
        out["states"][st] = {**_state_stats(rows, idx), "entries": entries}
    return out


def summarize(per: dict[str, list[dict]], fingerprint: str) -> dict:
    events, by_year = [], {}
    for sym in sorted(per):
        rows = per[sym]
        for i, r in enumerate(rows):
            if i > 0 and r["state"] != rows[i - 1]["state"] and r["state"] != "neutral":
                events.append(f"{r['date']} {sym} {r['state']}")
            y = by_year.setdefault(r["date"][:4], {})
            key = f"{sym} {r['state']}"
            y[key] = y.get(key, 0) + 1
    return {
        "data": {"sha256_16": fingerprint, "start": START, "doc_start": DOC_START,
                 "end": max(rows[-1]["date"] for rows in per.values())},
        "lines": {"LOADED_PCTL": cs.LOADED_PCTL, "LOADED_FLIP_PCT": cs.LOADED_FLIP_PCT,
                  "EXHAUSTED_POS": cs.EXHAUSTED_POS, "VOL_DECLINE": cs.VOL_DECLINE,
                  "VOL_PEAK_SESSIONS": cs.VOL_PEAK_SESSIONS,
                  "VIX_INVERTED": cs.VIX_INVERTED, "TARGET_VOL": cs.TARGET_VOL,
                  "MAX_LEV": cs.MAX_LEV, "PCTL_WINDOW": cs.PCTL_WINDOW},
        "indexes": {sym: {"full": index_summary(per[sym], START),
                          "doc": index_summary(per[sym], DOC_START)}
                    for sym in sorted(per)},
        "by_year": dict(sorted(by_year.items())),
        "events": sorted(events),
    }


class DataError(ValueError):
    """冻结数据缺了必需的代码 —— 连重放都做不了, 更谈不上硬规则。"""


def run(data=None, workers: int = 2, fingerprint: str | None = None) -> dict:
    """data 不传 = 读冻结文件、指纹取那个文件的; 传了自己的数据就给它自己的 fingerprint,
    否则记为 "custom"。"""
    if data is None:
        data, fingerprint = load_data(), data_fingerprint()
    else:
        fingerprint = fingerprint or "custom"
    missing = [s for s in (cs.VIX, cs.VIX3M) if not data.get(s)]
    if missing or not any(data.get(s) for s in INDEXES):
        raise DataError("冻结数据不全：缺 " + ", ".join(
            missing + ([] if any(data.get(s) for s in INDEXES) else ["QQQ 和 SPY"]))
            + " —— 重跑 scripts/freeze_regression_data.py")
    vd, vv = vix_lookup(data)
    jobs = [(sym, data[sym], vd, vv) for sym in INDEXES if sym in data]
    if workers > 1:
        with cf.ProcessPoolExecutor(min(workers, len(jobs))) as ex:
            per = dict(ex.map(_worker, jobs))
    else:
        per = dict(map(_worker, jobs))
    return summarize(per, fingerprint)


# ---------------------------------------------------------------- 硬规则

def hard_violations(res: dict) -> list[str]:
    """违反 = 状态机坏了 (不是"变了")。"""
    bad = []

    def walk(x, path):
        if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
            bad.append(f"{path} 是 NaN/inf")
        elif isinstance(x, dict):
            for k, v in x.items():
                walk(v, f"{path}.{k}")
        elif isinstance(x, list):
            for i, v in enumerate(x):
                walk(v, f"{path}[{i}]")
    walk(res, "result")
    got = set(res["indexes"])
    if got != set(INDEXES):
        bad.append(f"指数应正好是 {', '.join(INDEXES)}，实际 {', '.join(sorted(got)) or '无'} "
                   "—— 冻结数据缺了或多了指数，基线会只覆盖一部分")
    for sym, s in res["indexes"].items():
        full = s["full"]
        st = full["states"]
        if sum(v["days"] for v in st.values()) != full["days"]:
            bad.append(f"{sym} 各状态天数加起来不等于总天数")
        if st["unknown"]["days"]:
            bad.append(f"{sym} 有 {st['unknown']['days']} 天 unknown —— 冻结数据里 VIX 是全的, "
                       "说明 VIX 对齐坏了")
        for name in ("selling", "loaded", "exhausted"):
            if st[name]["days"] == 0:
                bad.append(f"{sym} 2008 年以来一天 {name} 都没有 —— 这个状态像是触发不了了")
        if st["neutral"]["days"] < full["days"] * 0.5:
            bad.append(f"{sym} neutral 不到一半 —— 状态泛滥")
    return bad


# ---------------------------------------------------------------- CLI

def _dump(res: dict, path: Path) -> None:
    path.write_text(json.dumps(res, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
                    encoding="utf-8")


def _against_baseline(new: dict) -> int:
    base = json.loads(BASELINE.read_text(encoding="utf-8"))
    if base != new:
        sys.stdout.write(diff_markdown(base, new))
        print("和基线不一致: 确认改动是有意的, 就跑 "
              "`python scripts/regression_backtest.py --update` 并提交基线。", file=sys.stderr)
        return 1
    print("和基线一致。")
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):     # Windows 控制台默认 cp1252
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--update", action="store_true", help="硬规则过了才覆盖基线")
    ap.add_argument("--out", type=Path, help="结果写到这里")
    ap.add_argument("--check", type=Path, metavar="NEW", help="不重放, 拿算好的结果和基线比")
    ap.add_argument("--workers", type=int, default=2)
    a = ap.parse_args()

    if a.check:
        return _against_baseline(json.loads(a.check.read_text(encoding="utf-8")))

    try:
        res = run(workers=a.workers)
    except DataError as e:
        print(f"{e}" + ("，基线没有更新" if a.update else ""), file=sys.stderr)
        return 2
    bad = hard_violations(res)
    if a.out:
        _dump(res, a.out)
    for sym, s in res["indexes"].items():
        st = s["full"]["states"]
        print(f"{sym}: " + " / ".join(f"{k} {st[k]['days']}" for k in STATES)
              + f"；loaded 后 20 天跌 5%+ {fmt(st['loaded']['fall5_20'], rate=True)}"
              + f"（平时 {fmt(s['full']['all']['fall5_20'], rate=True)}）")
    if bad:
        print("硬规则不过" + ("，基线没有更新" if a.update else "") + ":\n  "
              + "\n  ".join(bad), file=sys.stderr)
        return 2
    if a.update:
        _dump(res, BASELINE)
        print(f"基线已更新: {BASELINE.relative_to(ROOT)}")
        return 0
    if not a.out:
        return _against_baseline(json.loads(json.dumps(res, ensure_ascii=False)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

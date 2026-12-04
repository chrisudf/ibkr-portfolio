"""CTA 回测回归结果的校验与对比渲染 —— 只用标准库。

.github/workflows/backtest-comment.yml (workflow_run, 有 PR 写权限, 跑 main 上的代码) 用它: PR 那边只
上传机器可读的 new.json; 这里先按白名单校验 (键和字符串只许字母数字和少数符号, 没有 @ / 链接 /
括号 / 反引号; 数字必须有限; 结构和大小有上限), 再拿 main 的基线渲染评论 —— 评论里的文字都出自
main 的代码, PR 控制不了。

运行:
  python scripts/regression_report.py --render BASE.json NEW.json --out comment.md [--sha HEAD]
  # stdout 打印 same / changed; 校验或渲染不过退出码 1, 不写文件
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

MARKER = "<!-- regression-backtest -->"
TOP_KEYS = {"data", "lines", "indexes", "by_year", "events"}
SAFE = re.compile(r"[A-Za-z0-9_.^\- ]{0,40}")
EVENT = re.compile(r"\d{4}-\d{2}-\d{2} [A-Z]{1,6} (selling|loaded|exhausted|unknown)")
SHA_RE = re.compile(r"[0-9a-f]{7,40}")
STATES = ("selling", "loaded", "exhausted", "neutral", "unknown")
STAT_KEYS = ("days", "entries", "fall5_20", "fwd20_mean", "sell05_10", "sell025_10")
MAX_BYTES = 1_000_000
MAX_EVENTS = 20_000
MAX_DEPTH = 6


# ---------------------------------------------------------------- 校验

def validate_result(res, raw_size: int | None = None) -> list[str]:
    errs: list[str] = []
    if raw_size is not None and raw_size > MAX_BYTES:
        return [f"文件 {raw_size} 字节, 超过 {MAX_BYTES}"]
    if not isinstance(res, dict) or set(res) != TOP_KEYS:
        return ["顶层不是对象或键不对"]

    def walk(x, path, depth):
        if len(errs) > 20:
            return
        if depth > MAX_DEPTH:
            errs.append(f"{path} 嵌套太深")
        elif isinstance(x, bool) or x is None:
            pass
        elif isinstance(x, (int, float)):
            if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
                errs.append(f"{path} 不是有限数")
        elif isinstance(x, str):
            if not SAFE.fullmatch(x):
                errs.append(f"{path} 含不允许的字符")
        elif isinstance(x, dict):
            for k, v in x.items():
                if not isinstance(k, str) or not SAFE.fullmatch(k):
                    errs.append(f"{path} 有不允许的键")
                    continue
                walk(v, f"{path}.{k}", depth + 1)
        else:
            errs.append(f"{path} 类型 {type(x).__name__} 不允许")

    for k in ("data", "lines", "indexes", "by_year"):
        if not isinstance(res[k], dict):
            errs.append(f"{k} 不是对象")
        else:
            walk(res[k], k, 1)
    ev = res["events"]
    if not isinstance(ev, list) or len(ev) > MAX_EVENTS:
        errs.append("events 不是列表或太长")
    elif any(not (isinstance(e, str) and EVENT.fullmatch(e)) for e in ev):
        errs.append("events 有格式不对的条目")
    if errs:
        return errs
    # 渲染要用到的形状 —— 缺了就在这里拒, 不能让渲染半路抛异常
    if not isinstance(res["data"].get("sha256_16"), str):
        errs.append("data.sha256_16 不是字符串")
    if len(res["indexes"]) > 10:
        errs.append("indexes 太多")
    for sym, s in res["indexes"].items():
        for period in ("full", "doc"):
            p = s.get(period) if isinstance(s, dict) else None
            if not (isinstance(p, dict) and isinstance(p.get("all"), dict)
                    and isinstance(p.get("states"), dict)
                    and all(isinstance(p["states"].get(st), dict) for st in STATES)):
                errs.append(f"indexes.{sym}.{period} 形状不对")
                return errs
            # 渲染读的每个指标都必须在、类型对 —— 缺了会渲染成 "—", 评论看着完整其实不全
            blocks = [("all", p["all"], False)] + [(st, p["states"][st], True) for st in STATES]
            for name, blk, is_state in blocks:
                for k in RATE_KEYS:
                    if k not in blk or not (blk[k] is None or _is_num(blk[k])):
                        errs.append(f"indexes.{sym}.{period}.{name}.{k} 缺失或类型不对")
                for k in ("days",) + (("entries",) if is_state else ()):
                    if not _is_int(blk.get(k)):
                        errs.append(f"indexes.{sym}.{period}.{name}.{k} 缺失或不是整数")
                if errs:
                    return errs
    return errs


RATE_KEYS = ("fall5_20", "fwd20_mean", "sell05_10", "sell025_10")


def _is_num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _is_int(x) -> bool:
    return isinstance(x, int) and not isinstance(x, bool) and x >= 0


# ---------------------------------------------------------------- 渲染

def fmt(v, pct=False, rate=False, fine=False):
    if v is None:
        return "—"
    if isinstance(v, float):
        if rate:
            # 基线里的比例保留 4 位小数 (_r4), fine 时 2 位百分数正好是全部精度
            return f"{v * 100:.2f}%" if fine else f"{v * 100:.1f}%"
        return f"{v * 100:+.2f}%" if pct else f"{v:.4g}"
    return str(v)


_STATE_ZH = {"selling": "selling（恐慌）", "loaded": "loaded（满仓近翻转）",
             "exhausted": "exhausted（卖完了）", "neutral": "neutral", "unknown": "unknown"}


def _cell(a, b, **kw):
    if a == b:
        return fmt(a, **kw)
    fa, fb = fmt(a, **kw), fmt(b, **kw)
    if fa == fb:            # 变化小于显示精度: 多给一位, 别显示成 "36.1% → 36.1%"
        fa, fb = fmt(a, fine=True, **kw), fmt(b, fine=True, **kw)
    return f"{fa} → {fb} **←**"


def diff_markdown(base: dict, new: dict, max_events: int = 30, sha: str | None = None) -> str:
    lines = [MARKER, "### 回测回归：CTA 三状态（冻结数据 2008–2026，QQQ / SPY）", ""]
    if sha and SHA_RE.fullmatch(sha):
        lines += [f"对应提交 `{sha[:7]}`", ""]
    if base.get("data", {}).get("sha256_16") != new["data"]["sha256_16"]:
        lines += ["⚠️ 冻结数据换过了, 下面的差异包含数据本身的变化。", ""]
    if base == new:
        lines.append("✅ 和 main 的基线完全一致: 这次改动不影响 CTA 三状态。")
        return "\n".join(lines) + "\n"

    bl, nl = base.get("lines", {}), new.get("lines", {})
    changed_lines = [k for k in sorted(set(bl) | set(nl)) if bl.get(k) != nl.get(k)]
    if changed_lines:
        lines += ["**改了的线**：" + "，".join(f"{k} {fmt(bl.get(k))} → {fmt(nl.get(k))}"
                                          for k in changed_lines), ""]

    for period, title in (("full", "2008 年以来"), ("doc", "2016 年以来（模块文档里的数字用这段）")):
        lines += [f"**{title}**", "",
                  "| 指数 · 状态 | 天数 | 进入次数 | 之后 20 天跌 5%+ | 20 天收益均值 | 10 天内再卖 0.5 | 再卖 0.25 |",
                  "|---|---:|---:|---:|---:|---:|---:|"]
        for sym in sorted(set(base["indexes"]) | set(new["indexes"])):
            b = base["indexes"].get(sym, {}).get(period, {})
            n = new["indexes"].get(sym, {}).get(period, {})
            ba, na = b.get("all", {}), n.get("all", {})
            lines.append(f"| {sym} 全部日子 | {_cell(ba.get('days'), na.get('days'))} | "
                         f"| {_cell(ba.get('fall5_20'), na.get('fall5_20'), rate=True)} "
                         f"| {_cell(ba.get('fwd20_mean'), na.get('fwd20_mean'), pct=True)} "
                         f"| {_cell(ba.get('sell05_10'), na.get('sell05_10'), rate=True)} "
                         f"| {_cell(ba.get('sell025_10'), na.get('sell025_10'), rate=True)} |")
            for st in STATES:
                bs = b.get("states", {}).get(st, {})
                ns = n.get("states", {}).get(st, {})
                if not bs.get("days") and not ns.get("days"):
                    continue
                lines.append(
                    f"| {sym} {_STATE_ZH[st]} | {_cell(bs.get('days'), ns.get('days'))} "
                    f"| {_cell(bs.get('entries'), ns.get('entries'))} "
                    f"| {_cell(bs.get('fall5_20'), ns.get('fall5_20'), rate=True)} "
                    f"| {_cell(bs.get('fwd20_mean'), ns.get('fwd20_mean'), pct=True)} "
                    f"| {_cell(bs.get('sell05_10'), ns.get('sell05_10'), rate=True)} "
                    f"| {_cell(bs.get('sell025_10'), ns.get('sell025_10'), rate=True)} |")
        lines.append("")

    be, ne = set(base["events"]), set(new["events"])
    added, removed = sorted(ne - be), sorted(be - ne)
    if added or removed:
        lines += [f"**进入状态的日子**: 新增 {len(added)}, 消失 {len(removed)}", "",
                  "<details><summary>明细</summary>", "", "```diff"]
        lines += [f"+ {e}" for e in added[:max_events]]
        lines += [f"- {e}" for e in removed[:max_events]]
        if len(added) > max_events or len(removed) > max_events:
            lines.append(f"# 各只列前 {max_events} 条")
        lines += ["```", "", "</details>", ""]
    lines += ["改了 cta_state.py 的线或模型, 记得同步模块文档里引用的数字。指标好坏由人判断, "
              "CI 不按收益拦合并。确认改动是有意的, 就跑 "
              "`python scripts/regression_backtest.py --update` 把新基线一起提交。"]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- CLI

def _load(path: Path):
    raw = path.read_bytes()
    if len(raw) > MAX_BYTES:
        return None, [f"{path.name}: 文件 {len(raw)} 字节, 超过 {MAX_BYTES}"]
    try:
        res = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        return None, [f"{path.name}: 不是合法 JSON ({e.__class__.__name__})"]
    return res, [f"{path.name}: {m}" for m in validate_result(res, len(raw))]


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--render", nargs=2, type=Path, metavar=("BASE", "NEW"), required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--sha", default=None, help="评论里注明对应的提交 (只接受十六进制)")
    a = ap.parse_args()
    base, e1 = _load(a.render[0])
    new, e2 = _load(a.render[1])
    if e1 or e2:
        print("校验不过, 不渲染:\n  " + "\n  ".join(e1 + e2), file=sys.stderr)
        return 1
    try:
        md = diff_markdown(base, new, sha=a.sha)
    except Exception as e:  # noqa: BLE001 — 校验漏掉的形状也只能干净地拒
        print(f"渲染失败, 不贴: {e.__class__.__name__}", file=sys.stderr)
        return 1
    a.out.write_text(md, encoding="utf-8")
    print("same" if base == new else "changed")
    return 0


if __name__ == "__main__":
    sys.exit(main())

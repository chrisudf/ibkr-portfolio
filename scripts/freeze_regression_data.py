"""冻结 CTA 回测回归用的日收盘 (tests/fixtures/backtest/closes.csv.gz)。

只在想换数据时手动跑一次 (联网)。用的就是线上那条路: parser.cta_state.fetch_series
(Yahoo chart API; QQQ/SPY 读 adjclose = 除息前复权, VIX/VIX3M 读原始收盘)。
QQQ/SPY 取全部历史 —— 线上 compute() 也是 days=None, EWMA 从第一天开始滚, 截短会改变数值。
换了数据 = 基线全变, 跑完记得 `python scripts/regression_backtest.py --update` 并在 PR 里说明。
只有公开行情, 没有任何账户数据。

运行: python scripts/freeze_regression_data.py
"""
import csv
import gzip
import io
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from parser import cta_state as cs      # noqa: E402

OUT = ROOT / "tests" / "fixtures" / "backtest" / "closes.csv.gz"
CUTOFF = "2026-12-03"                   # 含; 之后的收盘不要
SYMBOLS = [("QQQ", True, None), ("SPY", True, None),
           (cs.VIX, False, None), (cs.VIX3M, False, None)]


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):     # Windows 控制台默认 cp1252
        sys.stdout.reconfigure(encoding="utf-8")
    now = time.time()
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["symbol", "date", "close"])
    for sym, adjusted, days in SYMBOLS:
        rows = [(d, px) for d, px in cs.fetch_series(sym, now, adjusted=adjusted, days=days)
                if d <= CUTOFF]
        print(f"{sym}: {rows[0][0]} ~ {rows[-1][0]}, {len(rows)} 行")
        for d, px in rows:
            w.writerow([sym, d, repr(px)])
    OUT.parent.mkdir(parents=True, exist_ok=True)
    # mtime=0: 同样的数据压出同样的字节, 指纹才稳定
    with gzip.GzipFile(OUT, "wb", mtime=0) as f:
        f.write(buf.getvalue().encode("utf-8"))
    print(f"-> {OUT.relative_to(ROOT)} ({OUT.stat().st_size / 1e3:.0f} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

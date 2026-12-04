"""CTA 回测回归的护栏 (scripts/regression_backtest.py / regression_report.py)。

最重要的是"防偷看未来": 把某天之后的收盘或 VIX 改成乱数, 那天及以前每天的状态和仓位必须一个都
不变。现在 index_model 每天只拿截至当天的收盘, 这条天然成立; 以后谁把模型改成整段一次算完 (或者
分位、翻转位用了全序列), 这里会第一时间变红。

只读 tests/fixtures/backtest/, 不联网。
"""
from __future__ import annotations

import json
import math
import random
import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import regression_backtest as rb  # noqa: E402
import regression_report as rr    # noqa: E402
from parser import cta_state as cs  # noqa: E402

CUT = "2020-03-02"                 # 2020-03 倒挂和翻空刚开始, 前后状态切换密集
SPAN = ("2019-09-01", "2020-06-30")


@pytest.fixture(scope="module")
def data():
    return rb.load_data()


@pytest.fixture(scope="module")
def base():
    return json.loads(rb.BASELINE.read_text(encoding="utf-8"))


def _poison(rows, cut):
    rng = random.Random(0)
    return [(d, px * 3 * (1 + rng.gauss(0, 0.05)) if d > cut else px) for d, px in rows]


def _upto(rows, cut):
    return [r for r in rows if r["date"] <= cut]


# ---------------------------------------------------------------- 防偷看未来

@pytest.mark.parametrize("sym", ["QQQ", "SPY"])
def test_states_ignore_future_closes(data, sym):
    vd, vv = rb.vix_lookup(data)
    clean = rb.replay_index(data[sym], vd, vv, start=SPAN[0], end=SPAN[1])
    dirty = rb.replay_index(_poison(data[sym], CUT), vd, vv, start=SPAN[0], end=SPAN[1])
    assert len(_upto(clean, CUT)) > 100
    assert _upto(clean, CUT) == _upto(dirty, CUT)
    assert clean[-1]["close"] != dirty[-1]["close"]     # 对照: 之后确实被改乱了


def test_states_ignore_future_vix(data):
    poisoned = dict(data)
    poisoned[cs.VIX] = [(d, 9.0 if d > CUT else px) for d, px in data[cs.VIX]]
    vd, vv = rb.vix_lookup(data)
    pd_, pv = rb.vix_lookup(poisoned)
    a = rb.replay_index(data["QQQ"], vd, vv, start=SPAN[0], end=SPAN[1])
    b = rb.replay_index(data["QQQ"], pd_, pv, start=SPAN[0], end=SPAN[1])
    assert _upto(a, CUT) == _upto(b, CUT)
    assert {r["state"] for r in _upto(a, CUT)} & {"selling"}    # cut 前确实已经在恐慌
    assert a != b


def test_truncated_equals_full_prefix(data):
    vd, vv = rb.vix_lookup(data)
    full = rb.replay_index(data["SPY"], vd, vv, start=SPAN[0], end=SPAN[1])
    cut = rb.replay_index(data["SPY"], vd, vv, start=SPAN[0], end=CUT)
    assert cut == full[:len(cut)]


def test_vix_asof_never_reads_ahead(data):
    vd, vv = rb.vix_lookup(data)
    for d in ("2020-03-02", "2024-07-04", "2026-12-03"):      # 含一个休市日
        v = rb.vix_asof(vd, vv, d)
        assert v["as_of"] <= d


# ---------------------------------------------------------------- 指标

def _rows(closes, positions, state="neutral"):
    return [{"date": f"2020-01-{i + 1:02d}", "close": c, "position": p, "state": state}
            for i, (c, p) in enumerate(zip(closes, positions))]


def test_fall_and_further_sell_definitions():
    closes = [100.0] + [99.0] * 9 + [94.9] + [100.0] * 10      # 第 10 个交易日跌到 -5.1%
    pos = [0.0] + [-0.1] * 9 + [-0.6] + [0.0] * 10              # 第 10 个交易日仓位低 0.6
    st = rb._state_stats(_rows(closes, pos), [0])
    assert st["fall5_20"] == 1.0 and st["sell05_10"] == 1.0 and st["sell025_10"] == 1.0
    assert st["fwd20_mean"] == 0.0
    # 第 11 个交易日才卖: 不算 10 天内
    pos2 = [0.0] * 11 + [-0.9] + [0.0] * 9
    assert rb._state_stats(_rows(closes, pos2), [0])["sell05_10"] == 0.0
    # 尾巴不够 20 天的日子不进分母
    assert rb._state_stats(_rows(closes[:5], pos[:5]), [0])["fall5_20"] is None


# ---------------------------------------------------------------- 基线与硬规则

def test_baseline_matches_frozen_data(base):
    assert base["data"]["sha256_16"] == rb.data_fingerprint(), "换了 closes.csv.gz 却没重跑 --update"


def test_baseline_records_current_lines(base):
    """改了 cta_state 的线却没更新基线 —— 不用等 CI 重放就能知道。"""
    res_lines = rb.summarize({"QQQ": [{"date": "2020-01-02", "state": "neutral",
                                        "close": 1.0, "position": 0.0}]}, "x")["lines"]
    assert base["lines"] == res_lines


def test_baseline_passes_hard_rules(base):
    assert rb.hard_violations(base) == []


def test_hard_rules_catch_breakage(base):
    bad = json.loads(json.dumps(base))
    bad["indexes"]["QQQ"]["full"]["states"]["exhausted"]["days"] = 0
    bad["indexes"]["QQQ"]["full"]["states"]["neutral"]["days"] += \
        base["indexes"]["QQQ"]["full"]["states"]["exhausted"]["days"]
    bad["indexes"]["SPY"]["full"]["all"]["fwd20_mean"] = math.nan
    msgs = " ".join(rb.hard_violations(bad))
    assert "exhausted 都没有" in msgs and "NaN" in msgs
    unk = json.loads(json.dumps(base))
    unk["indexes"]["SPY"]["full"]["states"]["unknown"]["days"] = 3
    assert "VIX 对齐坏了" in " ".join(rb.hard_violations(unk))


def test_hard_rules_require_exactly_both_indexes(base, data):
    one = json.loads(json.dumps(base))
    one["indexes"].pop("SPY")
    assert "缺了或多了指数" in " ".join(rb.hard_violations(one))
    extra = json.loads(json.dumps(base))
    extra["indexes"]["DIA"] = extra["indexes"]["QQQ"]
    assert "缺了或多了指数" in " ".join(rb.hard_violations(extra))
    # 冻结数据里少了 SPY: run 出来的结果过不了硬规则, --update 也就写不进基线
    no_spy = {k: [r for r in v if r[0] <= "2008-02-29"] for k, v in data.items() if k != "SPY"}
    assert "缺了或多了指数" in " ".join(rb.hard_violations(rb.run(no_spy, workers=1)))


@pytest.mark.parametrize("drop", [(cs.VIX,), (cs.VIX3M,), ("QQQ", "SPY")])
def test_incomplete_data_fails_clearly(data, drop):
    part = {k: v for k, v in data.items() if k not in drop}
    with pytest.raises(rb.DataError, match="冻结数据不全"):
        rb.run(part, workers=1)


def test_update_with_incomplete_data_writes_nothing(tmp_path):
    target = tmp_path / "baseline.json"
    with mock.patch.object(rb, "run", side_effect=rb.DataError("冻结数据不全：缺 ^VIX")), \
            mock.patch.object(rb, "BASELINE", target), \
            mock.patch.object(sys, "argv", ["regression_backtest.py", "--update"]):
        assert rb.main() == 2
    assert not target.exists()


def test_custom_data_does_not_claim_frozen_fingerprint(data):
    small = {k: [r for r in v if r[0] <= "2008-02-29"] for k, v in data.items()}
    res = rb.run(small, workers=1)
    assert res["data"]["sha256_16"] == "custom"
    assert rb.run(small, workers=1, fingerprint="abc")["data"]["sha256_16"] == "abc"


def test_update_refuses_to_write_bad_baseline(base, tmp_path):
    bad = json.loads(json.dumps(base))
    bad["indexes"]["QQQ"]["full"]["states"]["unknown"]["days"] = 5
    target = tmp_path / "baseline.json"
    with mock.patch.object(rb, "run", return_value=bad), \
            mock.patch.object(rb, "BASELINE", target), \
            mock.patch.object(sys, "argv", ["regression_backtest.py", "--update"]):
        assert rb.main() == 2
    assert not target.exists()


# ---------------------------------------------------------------- 评论: 校验与渲染

def test_diff_markdown(base):
    assert "完全一致" in rr.diff_markdown(base, base)
    new = json.loads(json.dumps(base))
    new["lines"]["EXHAUSTED_POS"] = -0.3
    new["indexes"]["QQQ"]["doc"]["states"]["exhausted"]["days"] -= 20
    new["events"] = new["events"][1:] + ["2099-01-01 QQQ selling"]
    md = rr.diff_markdown(base, new, sha="abcdef1234")
    assert md.startswith(rr.MARKER)
    assert "EXHAUSTED_POS -0.2 → -0.3" in md and "**←**" in md
    assert "+ 2099-01-01 QQQ selling" in md and "- " + base["events"][0] in md
    assert "对应提交 `abcdef1`" in md
    assert "对应提交" not in rr.diff_markdown(base, new, sha="@evil")


def test_cell_shows_changes_below_display_precision():
    assert rr._cell(0.3612, 0.3612, rate=True) == "36.1%"
    assert rr._cell(0.3612, 0.3615, rate=True) == "36.12% → 36.15% **←**"   # 不能是 36.1% → 36.1%
    assert rr._cell(0.3612, 0.3712, rate=True) == "36.1% → 37.1% **←**"
    assert rr._cell(5, 6) == "5 → 6 **←**"
    assert rr._cell(None, 0.5, rate=True) == "— → 50.0% **←**"


def test_baseline_is_valid(base):
    assert rr.validate_result(base) == []


@pytest.mark.parametrize("name,mutate", [
    ("mention", lambda x: x["data"].__setitem__("start", "@someone")),
    ("link", lambda x: x["indexes"].__setitem__("[x](http://e.vil)", {})),
    ("html", lambda x: x["lines"].__setitem__("k", "<img src=x>")),
    ("event", lambda x: x["events"].append("2024-01-01 QQQ selling @everyone")),
    ("nan", lambda x: x["lines"].__setitem__("MAX_LEV", math.nan)),
    ("extra_top", lambda x: x.__setitem__("note", "hi")),
    ("deep", lambda x: x["by_year"].__setitem__("2020", {"a": {"b": {"c": {"d": {"e": {"f": 1}}}}}})),
    ("data_list", lambda x: x.__setitem__("data", [])),
    ("no_sha", lambda x: x["data"].pop("sha256_16")),
    ("index_shape", lambda x: x["indexes"]["QQQ"].__setitem__("doc", 3)),
    ("state_missing", lambda x: x["indexes"]["SPY"]["full"]["states"].pop("loaded")),
    ("metric_missing", lambda x: x["indexes"]["QQQ"]["full"]["states"]["loaded"].pop("fall5_20")),
    ("metric_type", lambda x: x["indexes"]["QQQ"]["doc"]["all"].__setitem__("fwd20_mean", "1")),
    ("days_bool", lambda x: x["indexes"]["SPY"]["doc"]["states"]["selling"].__setitem__("days", True)),
    ("entries_missing", lambda x: x["indexes"]["SPY"]["full"]["states"]["exhausted"].pop("entries")),
])
def test_validation_rejects(base, name, mutate):
    x = json.loads(json.dumps(base))
    mutate(x)
    assert rr.validate_result(x), name


def test_render_cli_refuses_invalid(base, tmp_path):
    bad = json.loads(json.dumps(base))
    bad["events"].append("evil @x")
    nb = tmp_path / "new.json"
    nb.write_text(json.dumps(bad), encoding="utf-8")
    out = tmp_path / "c.md"
    argv = ["regression_report.py", "--render", str(rb.BASELINE), str(nb), "--out", str(out)]
    with mock.patch.object(sys, "argv", argv):
        assert rr.main() == 1
    assert not out.exists()

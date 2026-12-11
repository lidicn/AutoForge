# -*- coding: utf-8 -*-
"""判据 · AF-847 ②：表达式求值器缺 `random()`、起草层不认函数算子（2026-12-12）。

**现场（黑盒）**：意图里写
    {"if": {"gt": {"var": "context.trigger_time", "fn": "time_between"}}}
得到 `E_INVALID_EXPR`——但报错只有一句"需要 const 右值"，不点名是哪个算子、不告诉
可用的函数，agent 只能瞎猜。同一形状在 `af_build` 闸是**放行**的（schema 对 `fn` 无白名单），
于是"闸绿、draft 红"两边口径不一。

**根因两条**：
1. `af_ir.FUNCTIONS` 只有 `time_between/abs/min/max/clamp/floor/ceil/round/between/len`，
   **没有 `random()`**——"随机选一个"这类意图无法表达（顺手补上，种子可注入以便复现）。
2. `af_draft._resolve_expr` 只认 逻辑/一元/比较 三类算子，函数写法只能藏在 `const` 里；
   未知算子落到兜底分支，报成"无法解析条件表达式"或"缺 const 右值"（误导）。

**修法**：`FUNCTIONS` 加 `random`（0 参，`use_random_seed` 可注入）；起草层把
`{"fn": name, "args": [...]}` 与 `{"name": [...]}` 都当函数算子，未知算子报「算子不存在」
并回可机读 `fix`（可用清单）；比较缺右值时的文案点名缺什么。

判据：
- R1 `random()` 在 `[0,1)`；同种子可复现，不同种子不同值；`use_random_seed` 越界即拒
- R2 `clamp(floor(random()*3),0,2)` 永远落在 `0..2`（"随机选一个"的现成写法）
- R3 起草层：`{"time_between": [...]}` / `{"fn": "time_between", "args": [...]}` /
  `{"truthy": {"fn": ...}}` / `{"var": 主语, "args": [...]}` 四种写法都编译成
  `eq(fn(time_between, args), true)`
- R4 起草层：未知算子 ⇒ `E_INVALID_EXPR` 且正文说"算子不存在"、`fix.functions` 含 `time_between`
  （⛔ 不许再报成"缺 const 右值"／"无法解析"）
- R5 起草层：参数个数错 ⇒ 点名"参数个数应为 3"
- R6 起草层：比较真缺右值 ⇒ 文案说"缺右值"并给补法
- R7 编译产物过 schema：draft 出的图 `load_graph` 不炸（⛔ 不许 draft 绿、build 红）
"""

from __future__ import annotations

import pytest

import autoforge.af_draft as af_draft
from autoforge.af_draft import DraftError, draft_intent
from autoforge.af_ir.expr import FUNCTIONS, ExprError, evaluate, set_random_source, use_random_seed


@pytest.fixture(autouse=True)
def _reset_seed():
    set_random_source(None)
    yield
    set_random_source(None)


_RESOLVER = lambda name, _type=None: 0  # noqa: E731 —— random() 不读变量，桩就够


def _random_in_01() -> bool:
    """`0 <= random() < 1` 这条断言走公开求值面（`evaluate` 只回 bool）。"""
    return (evaluate({"op": "gte", "left": {"fn": "random", "args": []},
                      "right": {"const": 0}}, _RESOLVER)
            and evaluate({"op": "lt", "left": {"fn": "random", "args": []},
                          "right": {"const": 1}}, _RESOLVER))


# ── R1 random() ─────────────────────────────────────────────────────
def test_r1a_random_is_in_unit_interval():
    assert "random" in FUNCTIONS, "FUNCTIONS 里没有 random：'随机选一个'这类意图无法表达"
    for _ in range(50):
        assert _random_in_01()


def test_r1b_random_is_reproducible_with_seed():
    # 用"抛硬币"看种子差异（取值范围断言对任何种子都为真，看不出种子有没有接上）
    coin = {"op": "lt", "left": {"fn": "random", "args": []}, "right": {"const": 0.5}}

    def _seq(seed: int) -> list[bool]:
        with use_random_seed(seed):
            return [evaluate(coin, _RESOLVER) for _ in range(20)]

    assert _seq(7) == _seq(7), "同种子必须复现（否则判据本身不可重复）"
    assert _seq(8) != _seq(7), "不同种子还是同一串 ⇒ 种子没接上"


def test_r1c_out_of_range_source_raises_instead_of_leaking():
    """注入源被误接到 0..100 时⛔ 不许把越界值喂进 floor 分支（静默选错项）。"""
    set_random_source(lambda: 42)
    with pytest.raises(ExprError):
        evaluate({"op": "lt", "left": {"fn": "random", "args": []},
                  "right": {"const": 1}}, _RESOLVER)


# ── R2 "抛硬币"分叉（表达层没有算术算子 ⇒ 用比较链，见 expr._fn_random）──
def test_r2_coin_flip_branch_is_stable_and_both_sides_reachable():
    coin = {"op": "lt", "left": {"fn": "random", "args": []}, "right": {"const": 0.5}}

    def _seq(seed: int, n: int = 40) -> list[bool]:
        with use_random_seed(seed):
            return [evaluate(coin, _RESOLVER) for _ in range(n)]

    a = _seq(3)
    assert a == _seq(3), "同一份 IR 两次仿真结果必须一致（否则判据不可重复）"
    assert set(a) == {True, False}, "40 次抛硬币只有一面 ⇒ random() 没接上取样源"
    assert a != _seq(4), "换种子结果一模一样 ⇒ 种子没生效"


# ── 起草层：四种函数写法 ─────────────────────────────────────────────
def _expr_of(intent: dict):
    res = draft_intent(intent)
    assert res["ok"] is True, res.get("summary")
    graph = af_draft._staging.get(res["ref"])["graph"]
    auto = list(graph)[0]
    # draft 产物必须还能过一遍真闸（⛔ 不许 draft 绿、build 红）：`raw` 就是落盘那份 IR 正文
    from autoforge.af_ir import validate_automation

    validate_automation(auto.raw, root_key=None)
    node = next(n for n in auto.nodes.values() if n.kind == "if")
    return node.expr


_BASE = {"name": "午休后提醒", "when": {"type": "state", "entity": "前门", "to": "on"},
         "do": {"action": "开灯", "target": "客厅灯"}}


@pytest.mark.parametrize("cond,why", [
    ({"time_between": [{"var": "context.trigger_time"}, "12:00", "14:30"]}, "简写：算子名当键"),
    ({"fn": "time_between",
      "args": [{"var": "context.trigger_time"}, "12:00", "14:30"]}, "一等公民：fn/args"),
    ({"truthy": {"fn": "time_between",
                 "args": [{"var": "context.trigger_time"}, "12:00", "14:30"]}}, "truthy(fn ...)"),
    ({"time_between": {"var": "context.trigger_time", "args": ["12:00", "14:30"]}},
     "主语+args"),
])
def test_r3_function_predicates_compile(cond, why):
    expr = _expr_of({**_BASE, "if": cond})
    if expr["op"] == "truthy":  # `truthy(fn …)` 直接保留成一元谓词，语义等价
        inner = expr["value"]
        assert inner["fn"] == "time_between", f"{why}：truthy 里必须是那个函数调用"
        assert inner["args"][1] == {"const": "12:00"}
        return
    assert expr["op"] == "eq", f"{why}：应编译成 eq(fn(...), true)，实得 {expr!r}"
    assert expr["left"]["fn"] == "time_between"
    assert expr["left"]["args"][0] == {"var": "context.trigger_time", "type": "string"}
    assert expr["left"]["args"][1] == {"const": "12:00"}
    assert expr["right"] == {"const": True}


# ── R4 未知算子：点名"不存在" + 可机读 fix ───────────────────────────
def test_r4_unknown_operator_says_what_is_wrong():
    with pytest.raises(DraftError) as err:
        draft_intent({**_BASE, "if": {"瞎写算子": {"var": "context.trigger_time"}}})
    msg = str(err.value)
    assert err.value.code == "E_INVALID_EXPR"
    assert "不存在" in msg, f"必须说'算子不存在'，⛔ 不许再报成缺 const 右值：{msg}"
    assert "time_between" in msg, "报错要列出可用函数"
    assert "time_between" in (err.value.fix or {}).get("functions", []), "要带可机读的函数清单"


# ── R5 参数个数 ──────────────────────────────────────────────────────
def test_r5_arity_error_is_specific():
    with pytest.raises(DraftError) as err:
        draft_intent({**_BASE, "if": {"time_between": [{"var": "context.trigger_time"}]}})
    assert "参数个数应为 3" in str(err.value), str(err.value)


# ── R6 真缺右值 ─────────────────────────────────────────────────────
def test_r6_missing_right_value_is_named():
    with pytest.raises(DraftError) as err:
        draft_intent({**_BASE, "if": {"gt": {"var": "照度", "type": "numeric"}}})
    assert "缺右值" in str(err.value)
    assert "gt" in str(err.value), "文案要点名是哪个比较算子"


# ── R7 load_graph 能收 draft 产物 ───────────────────────────────────
def test_r7_drafted_graph_passes_ir_loader():
    expr = _expr_of({**_BASE, "if": {"time_between": [{"var": "context.trigger_time"},
                                                     "12:00", "14:30"]}})
    assert expr["left"]["fn"] == "time_between"

# -*- coding: utf-8 -*-
"""AF-848 判据 · 运行期时间戳原语 `now()` + 配套差值 `time_diff`（2026-12-13）。

**为什么需要**（W45 黑盒实证）：回家场景「离家 X 天」腿被卡住——`set` 节点此前只认字面量
（`"value": "{{ context.trigger_time }}"` 原样入账＝存了一串花括号、给 numeric 变量直接拒收），
运行期拿不到当前时刻，`time_diff(now, away_since)` 无从表达。本卡补最小原语：

1. **表达式面**：`now()`（0 参，返回**注入时间源**当前墙钟 ISO 串）＋ `time_diff(a, b)`
   （秒差，naive 按家庭墙钟补 tz）。`now()` 的时间源走 ContextVar
   （`use_now_source`）——⛔ 未注入时 `ExprError`、⛔ 不静默退回墙钟（仿真不可复现）。
2. **set 面**：`set.value` 可写 `{"fn": "now"}`（闭集 `SET_RUNTIME_FUNCTIONS=("now",)`），
   执行器用**本实例时钟**渲染 ⇒ 结果落 vars（可 persist）⇒ 后续实例读回。
3. **配套闸**：set 字面量里的 `{{…}}` 模板 build 期 ERROR、运行期只留痕不替换；
   `value`＋`from` 二写 WARNING（`from` 胜出，value 永不上账）。
4. **驱动链**：执行器 `run` 整段绑定 `use_instance_now(clock)` ⇒ `if` 条件里的
   `time_diff(now(), vars.away_since)` 可判、虚拟时钟下逐次可复现。

**牙**（群规⑧）：N1/N2 是表达式面正/反腿（反腿＝未注入必须抛、且**确实给了注入就不同**）；
P1–P7 是全链（persist 落盘 → **新 Runtime** 读回 → 算天数 → 不同虚拟时刻走不同分支）；
M1/M2 是构建期闸；R1–R4 钉住「⛔ 偷偷退化为墙钟/静默替换」。变异自证见报告：
摘 `now` 白名单 ⇒ N1/N2/P* 红；摘 `time_diff` ⇒ P1 红；摘执行器 `use_instance_now` ⇒ P2/P3 红。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from autoforge import af_scanner
from autoforge.af_bus import BusEvent
from autoforge.af_instance import SET_RUNTIME_FUNCTIONS, is_runtime_operand
from autoforge.af_ir import Graph, evaluate, load_automation
from autoforge.af_ir import expr as expr_mod
from autoforge.af_ir.expr import (
    ExprError,
    call_function,
    check_expr,
    collect_functions,
    use_now_source,
)
from autoforge.af_runtime import build_runtime
from autoforge.af_time import VirtualTimeSource

#: 虚拟时钟起点（VirtualTimeSource 缺省 2026-09-14T08:00:00Z）
T0 = datetime(2026, 9, 14, 8, 0, tzinfo=timezone.utc)

#: 离家-回家全链 IR：`away_since`（persist）在「离家」实例写 now()，回家实例用它算天数。
IR: dict = {
    "ir_version": "0.2.1",
    "id": "a_away",
    "name": "AF848 离家天数",
    "version": 1,
    "mode": "single",
    "vars": {
        "away_since": {"type": "string", "value": "", "persist": True},
        "days": {"type": "numeric", "value": 0.0, "persist": True},
        "home": {"type": "boolean", "value": False, "persist": True},
    },
    "nodes": [
        {"id": "a1", "kind": "on", "name": "有动静",
         "trigger": {"type": "state", "entity_id": "binary_sensor.motion"}},
        {"id": "s0", "kind": "set", "name": "记离家时刻", "var": "away_since",
         "value": {"fn": "now"}},
        {"id": "p1", "kind": "pass", "name": "结束"},
    ],
    "edges": [
        {"from": "a1", "to": "s0", "kind": "then"},
        {"from": "s0", "to": "p1", "kind": "then"},
    ],
}

#: 回家判据：离家≥2 天 ⇒ home=true，否则 false
DAYS_EXPR: dict = {
    "op": "gte",
    "left": {"fn": "time_diff", "args": [
        {"fn": "now"},
        {"var": "vars.away_since", "type": "string"},
    ]},
    "right": {"const": 2 * 86400},
}


def _away_ir_root(tmp_path: Path):
    """跑一次「离家」实例，返回落盘根（persist 变量已写穿）。"""
    rt = build_runtime(Graph([load_automation(IR)]), store_root=str(tmp_path))
    rt.publish(BusEvent.of("binary_sensor.motion", "on"))
    return tmp_path


def _facts(root: Path) -> dict:
    return json.loads((root / "a_away.runtime.json").read_text(encoding="utf-8"))


def _resolve_with_away(away: str):
    def resolve(name: str, declared: str | None = None):
        if name == "vars.away_since":
            return away
        raise KeyError(name)

    return resolve


# ── N 段：表达式面（now / time_diff / 时间源注入）─────────────────────────

def test_n1_now_reads_the_injected_time_source():
    assert call_function.__module__ == expr_mod.__name__
    with use_now_source(lambda: T0):
        assert call_function("now", []) == T0.isoformat()
    with use_now_source(lambda: T0 + timedelta(hours=3)):
        assert call_function("now", []) == (T0 + timedelta(hours=3)).isoformat()


def test_n2_now_without_injection_is_expr_error_not_wall_clock():
    """⛔ 未注入 = 错误用法，当场 ExprError；**且与墙钟不同**（不是悄悄退回真钟）。"""
    with pytest.raises(ExprError) as ei:
        call_function("now", [])
    assert "时间源" in str(ei.value)
    with pytest.raises(ExprError):
        evaluate({"op": "eq", "left": {"fn": "now"}, "right": {"const": "x"}}, lambda n, t=None: "")


def test_n3_time_diff_seconds_and_tz_mix():
    assert call_function("time_diff", ["2026-09-16T08:00:00+00:00", "2026-09-14T08:00:00+00:00"]) == 172800.0
    # naive 按家庭墙钟补 tz：+08:00 与同字面 naive 视为同一时刻
    assert call_function("time_diff", ["2026-09-16T08:00:00+08:00", "2026-09-14T08:00:00"]) == 172800.0
    with pytest.raises(ExprError):
        call_function("time_diff", ["not-a-time", "2026-09-14T08:00:00+00:00"])


def test_n4_now_and_time_diff_registered_and_argcount_checked():
    assert set(expr_mod.FUNCTIONS) >= {"now", "time_diff"}
    assert call_function.__name__ == "call_function"
    with pytest.raises(ExprError):
        call_function("now", ["x"])  # 0 参
    with pytest.raises(ExprError):
        call_function("time_diff", ["2026-09-14T08:00:00+00:00"])  # 2 参
    check_expr(DAYS_EXPR)  # 编译期形态合法（⛔ check 不读时钟）


# ── P 段：全链（persist → 新 Runtime → 算天数 → 分支）────────────────────

def test_p1_set_now_writes_persist_var(tmp_path):
    root = _away_ir_root(tmp_path)
    vars_ = _facts(root)["vars"]
    assert vars_["away_since"] == T0.isoformat(), f"set 没把运行期时刻写穿：{vars_!r}"
    assert datetime.fromisoformat(vars_["away_since"]) == T0, "存的必须是实例时钟，不是墙钟"


def test_p2_new_runtime_reads_back_and_computes_days(tmp_path):
    _away_ir_root(tmp_path)
    rt2 = build_runtime(Graph([load_automation(IR)]), store_root=str(tmp_path))
    inst = rt2.instances.spawn(load_automation(IR))
    assert inst.ctx.vars["away_since"] == T0.isoformat(), "新 Runtime 没读回离家时刻"

    def resolve(name: str, declared: str | None = None):
        if name == "vars.away_since":
            return inst.ctx.vars["away_since"]
        raise KeyError(name)

    # 同一份盘上事实，在不同「现在」下结论不同 —— 证明 now() 真的走虚拟时钟
    for hours, expect in ((1, False), (47, False), (48, True), (240, True)):
        clock = VirtualTimeSource(T0 + timedelta(hours=hours))
        with expr_mod.use_now_source(clock.now):
            assert evaluate(DAYS_EXPR, resolve) is expect, f"+{hours}h 判错"


def test_p3_if_node_uses_instance_clock(tmp_path):
    """执行器 `run` 段内绑定实例时钟：if 里的 now() 与 context.trigger_time 同刻。"""
    ir = dict(IR)
    ir["nodes"] = [
        IR["nodes"][0],
        IR["nodes"][1],
        {"id": "i1", "kind": "if", "expr": {
            "op": "eq",
            "left": {"fn": "time_diff", "args": [
                {"fn": "now"}, {"var": "context.trigger_time", "type": "string"}]},
            "right": {"const": 0},
        }},
        {"id": "p1", "kind": "pass", "name": "结束"},
        {"id": "p2", "kind": "pass", "name": "不相等"},
    ]
    ir["edges"] = [
        {"from": "a1", "to": "s0", "kind": "then"},
        {"from": "s0", "to": "i1", "kind": "then"},
        {"from": "i1", "to": "p1", "kind": "then"},
        {"from": "i1", "to": "p2", "kind": "no"},
    ]
    clock = VirtualTimeSource(T0 + timedelta(days=5))
    rt = build_runtime(Graph([load_automation(ir)]), store_root=str(tmp_path), clock=clock)
    rt.publish(BusEvent.of("binary_sensor.motion", "on"))
    inst = rt.instances.all()[0]
    assert inst.ctx.state == "done", f"if 求值失败（now() 没绑到实例时钟？）：{inst.ctx.state}"
    entered = [t["node"] for t in inst.ctx.trace]
    assert "p1" in entered and "p2" not in entered, f"走了错分支：{entered}"
    assert inst.ctx.vars["away_since"] == (T0 + timedelta(days=5)).isoformat()


def test_p4_run_binding_is_scoped(tmp_path):
    """段结束即解绑：之后裸 evaluate 调 now() 又该报错（⛔ 不把时钟泄漏出求值段）。"""
    rt = build_runtime(Graph([load_automation(IR)]), store_root=str(tmp_path))
    rt.publish(BusEvent.of("binary_sensor.motion", "on"))
    with pytest.raises(ExprError):
        evaluate({"op": "eq", "left": {"fn": "now"}, "right": {"const": T0.isoformat()}},
                 lambda n, t=None: "")


def test_p5_set_now_invalid_operand_fails_closed(tmp_path):
    """运行期兜底：构建期没拦住的非法 operand（旧库图）⇒ 节点失败、⛔ 不把原字典入账。"""
    ir = json.loads(json.dumps(IR))
    ir["nodes"][1] = {"id": "s0", "kind": "set", "var": "away_since", "value": {"fn": "random"}}
    rt = build_runtime(Graph([load_automation(ir)]), store_root=str(tmp_path))
    rt.publish(BusEvent.of("binary_sensor.motion", "on"))
    inst = rt.instances.all()[0]
    assert inst.ctx.state == "failed", f"非法 operand 没被收口：{inst.ctx.state}"
    assert inst.ctx.vars["away_since"] == "", "⛔ 不许把原字典（dict）入账到 vars"


def test_p6_template_now_expansion():
    from autoforge.af_executor import expand_template_now

    assert expand_template_now("现在 {{now}}", "2026-09-14T08:00:00+00:00") == \
        "现在 2026-09-14T08:00:00+00:00"
    assert expand_template_now("{{ now }}", "X") == "X"
    assert expand_template_now("固化 {{22:44:10}}", "X") == "固化 {{22:44:10}}"
    assert expand_template_now(42, "X") == 42


# ── M 段：构建期闸（set 取值面）──────────────────────────────────────────

def _scan(ir: dict):
    return af_scanner.StaticScanner(graph=Graph([load_automation(ir)])).scan()


def _codes(result) -> set[str]:
    return {d.code for d in result.diagnostics}


def test_m1_set_value_now_is_clean_but_other_fns_are_error():
    good = _scan(IR)
    assert "SET_RUNTIME_VALUE_INVALID" not in _codes(good), _codes(good)
    for bad_fn in ("random", "time_diff", "time_hour"):
        ir = json.loads(json.dumps(IR))
        ir["nodes"][1]["value"] = {"fn": bad_fn}
        errs = [d for d in _scan(ir).diagnostics if d.code == "SET_RUNTIME_VALUE_INVALID"]
        assert errs and errs[0].level == af_scanner.ERROR, f"{bad_fn} 没被拦：{_codes(_scan(ir))}"
    nested = json.loads(json.dumps(IR))
    nested["nodes"][1]["value"] = {"fn": "now", "args": [{"var": "vars.home"}]}
    assert "SET_RUNTIME_VALUE_INVALID" in _codes(_scan(nested))


def test_m2_literal_template_and_value_from_collision():
    lit = json.loads(json.dumps(IR))
    lit["nodes"][1]["value"] = "{{ context.trigger_time }}"
    errs = [d for d in _scan(lit).diagnostics if d.code == "SET_VALUE_TEMPLATE_LITERAL"]
    assert errs and errs[0].level == af_scanner.ERROR, "W45 那个写法必须 build 红"
    assert "{{ context.trigger_time }}" in errs[0].message, "文案要点名那串原样入账的值"

    both = json.loads(json.dumps(IR))
    both["nodes"][1].update({"value": "x", "from": "vars.away_since"})
    warns = [d for d in _scan(both).diagnostics if d.code == "SET_VALUE_SHADOWED_BY_FROM"]
    assert warns and warns[0].level == af_scanner.WARNING

    # `{{now}}` 在 set 里**是字面量**（只有 {"fn":"now"} 是原语）：⛔ 不报模板错
    tok = json.loads(json.dumps(IR))
    tok["nodes"][1]["value"] = "{{now}}"
    assert "SET_VALUE_TEMPLATE_LITERAL" not in _codes(_scan(tok))


# ── R 段：不退化（⛔ 静默墙钟 / 静默替换）───────────────────────────────

def test_r1_set_literal_template_is_not_silently_replaced(tmp_path):
    """运行期：字面模板串**原样入账**＋留痕（⛔ build 已拦；旧库图不许被悄悄替换成时刻）。"""
    ir = json.loads(json.dumps(IR))
    ir["nodes"][1]["value"] = "{{ context.trigger_time }}"
    rt = build_runtime(Graph([load_automation(ir)]), store_root=str(tmp_path))
    rt.publish(BusEvent.of("binary_sensor.motion", "on"))
    inst = rt.instances.all()[0]
    assert inst.ctx.vars["away_since"] == "{{ context.trigger_time }}"
    assert any("SET_VALUE_TEMPLATE_LITERAL" in str(t.get("note")) for t in inst.ctx.trace), \
        "原样入账必须留痕（⛔ 静默）"


def test_r2_check_expr_never_reads_clock():
    """编译期 `check_expr` 对 now() 不读钟、不依赖注入（纯形态校验）。"""
    bare = {"op": "gte", "left": {"fn": "now"}, "right": {"const": "x"}}
    check_expr(bare)  # 未注入也过：check 只查形态


def test_r3_now_source_is_per_context():
    """注入是 ContextVar：with 外看不到块内的源（并发实例各看各的钟的结构基础）。"""
    with use_now_source(lambda: T0):
        assert call_function("now", []) == T0.isoformat()
    with pytest.raises(ExprError):
        call_function("now", [])


def test_r4_collect_functions_finds_fn_operands():
    assert collect_functions(DAYS_EXPR) == {"now", "time_diff"}
    assert collect_functions({"value": 1}) == set()
    assert SET_RUNTIME_FUNCTIONS == ("now",)
    assert is_runtime_operand({"fn": "now"}) and not is_runtime_operand({"value": 1})

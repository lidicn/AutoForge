# -*- coding: utf-8 -*-
"""AF-833 · 真机下发面的 Runtime 必须整份按真机口径装配（2026-11-22 任务单实测）。

现场（2026-11-22 00:27，生产 v1.30.17，NAS）：
  任务单 `o-1beecf73ec22`（`steps=[{adapter: tv, action: morning_news}]`，grant L2 有效、
  预检 `action_risk=L2` 过）→ `TASK_ORDER_FINISHED status=done`、`failed_step=0`；
  但**电视一动未动**：`adb dumpsys` 前台仍是无关窗口、`pidof ...iptv` 空。

根因：`live_run` 用 `build_runtime(graph, clock=clock)` 装配 Runtime，而
`build_runtime` 的 `dry_run` **缺省 True**；随后只把 **HA** 适配器用真实传输
`HAAdapter(transport=transport, dry_run=False)` 重新 register 覆盖。
TV／MA／收件箱三个适配器**留在 dry_run=True** ⇒ `tv.morning_news` 走进
`TvAdapter.call()` 的 dry_run 分支（直接回 `{"dry_run": True, …}`），
设备零动作，而回执照样写 `done`。**假绿**比失败更坏：回执不可信、复盘无门。

判据（三条腿，缺一即回退）：
  D1 行为腿：`dry_run=False` 装配出的 Runtime，tv／ma／inbox 三个适配器 `dry_run is False`；
      对照组 `dry_run=True`（仿真缺省）时三者仍为 True —— 证明修法只该发生在**调用点**。
  D2 源码钉：`live_run` 里那次 `build_runtime(` 必须显式带 `dry_run=False`；
      ⛔ 旧形状 `build_runtime(graph, clock=clock)`（无 dry_run）视为回退。
  D3 缺省不动：`build_runtime` 的 `dry_run` 缺省仍是 **True**（仿真/CLI 靠这个缺省），
      防止有人图省事把全局缺省翻成 False 来"修"这条。
"""

from __future__ import annotations

import inspect

from autoforge import af_service
from autoforge.af_ir import Graph, load_automation
from autoforge.af_runtime import build_runtime

#: 非 HA 适配器（AF-833 现场被 dry_run 吞掉的三类）。`ha` 不在列：live 面本来就覆盖它。
NON_HA = ("tv", "ma", "inbox")

AUTO = {
    "ir_version": "0.2.1", "id": "af833_probe", "name": "AF-833 装配探针", "version": 1,
    "mode": "single",
    "nodes": [
        {"id": "a1", "kind": "on", "name": "t",
         "trigger": {"type": "state", "entity_id": "binary_sensor.m", "to": "on"}},
        {"id": "d1", "kind": "do", "name": "开灯", "adapter": "light",
         "action": "light.turn_on", "params": {"entity_id": "light.x"}},
        {"id": "p1", "kind": "pass", "name": "结束"},
    ],
    "edges": [{"from": "a1", "to": "d1", "kind": "then"},
              {"from": "d1", "to": "p1", "kind": "then"}],
}


def _graph() -> Graph:
    return Graph([load_automation(AUTO)])


def _adapter(rt, name: str):
    """取 Runtime 里已注册的适配器实例（`AdapterRegistry.get` 是公开出口）。"""
    return rt.adapters.get(name)


# ── D1 行为腿：真机口径装配 ⇒ 非 HA 适配器一律非 dry_run ──────────────
def test_d1_live_assembly_makes_non_ha_adapters_real():
    rt = build_runtime(_graph(), dry_run=False)
    wrong = {n: getattr(_adapter(rt, n), "dry_run", None) for n in NON_HA}
    assert all(v is False for v in wrong.values()), (
        f"真机口径装配下仍有适配器 dry_run≠False：{wrong}——"
        "这正是 AF-833 的假绿：动作空转、回执记 done"
    )


def test_d1b_sim_assembly_keeps_all_dry():
    """对照组：仿真缺省（dry_run=True）时三者仍 dry —— 修法只该在调用点。"""
    rt = build_runtime(_graph(), dry_run=True)
    wrong = {n: getattr(_adapter(rt, n), "dry_run", None) for n in NON_HA}
    assert all(v is True for v in wrong.values()), f"仿真口径下必须全 dry：{wrong}"


# ── D2 源码钉：live_run 的装配调用必须显式 dry_run=False ─────────────
def _build_runtime_calls(fn) -> list:
    """把函数体里的 `build_runtime(...)` 调用节点抠出来（AF-842：钉属性，不钉字面排版）。

    原来这里钉的是整段字符串 `build_runtime(graph, clock=clock, dry_run=False)`：
    AF-842 给同一调用补了 `config_root=`（凭据根显式注入）就把这段字面量拆了——但那条
    **属性**（必须显式 dry_run=False）一点没变。改成 AST 只认关键字，格式再变也不会假红。
    """
    import ast
    import textwrap

    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    return [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (getattr(node.func, "id", None) or getattr(node.func, "attr", None)) == "build_runtime"
    ]


def test_d2_live_run_build_runtime_passes_dry_run_false():
    import ast

    calls = _build_runtime_calls(af_service.live_run)
    assert calls, "live_run 里找不到 build_runtime 调用——装配点被搬走了？"
    dry_flags = [
        kw.value.value for node in calls for kw in node.keywords
        if kw.arg == "dry_run" and isinstance(kw.value, ast.Constant)
    ]
    assert dry_flags == [False], (
        "live_run 装配 Runtime 必须显式 dry_run=False；缺省 True 会让 tv/ma/inbox 空转（AF-833）"
    )


# ── D3 缺省不动：build_runtime 的 dry_run 缺省仍是 True ──────────────
def test_d3_build_runtime_default_stays_dry():
    sig = inspect.signature(build_runtime)
    assert sig.parameters["dry_run"].default is True, (
        "⛔ 不许把 build_runtime 的 dry_run 缺省翻成 False 来应付 AF-833 —— "
        "仿真 / CLI / af_sim 全靠这个缺省；修法只准发生在 live 调用点"
    )
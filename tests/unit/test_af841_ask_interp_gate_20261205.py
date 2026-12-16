# -*- coding: utf-8 -*-
"""判据 · AF-841 · ask/pass 节点运行期数据插值（动态播报桥第一期）· 2026-12-05。

卡面：`docs/任务卡_AF841_ask插值动态播报桥_20261204.md`（基线 v1.30.28=`bf1bac4`）。

三件＋判据：
- **① 数据源族 `adapter:"af"`**：`get_entity_history` 走 `af_history.query`（与 MCP 工具
  `af_get_entity_history` 同一实现面），只读、L0、不吃 grant、`target_entities()` 为空
  （⛔ 不许被当成写设备）；成功/失败都回 `CallResult.ok(payload)`——「查了但没查到」是事实，
  由插值层降级，⛔ 不走 `on_error` 把问询打死。
- **② 模板插值**：`ask.prompt`／`pass.announce` 里的 `{{vars.<变量>.<点路径>}}`；只认
  `vars.*` 点路径（⛔ 不开表达式）；取不到 ⇒ `prompt_fallback`（缺省抹掉占位符）＋
  `ASK_INTERP_DEGRADED` 留痕；⛔ 不念 `None`／半截模板。
- **③ build 期前序声明**：模板引用的变量必须在该节点**之前**由 `result`（或 `vars` 段／`set`）
  声明，否则 build 红（复用 `UNDECLARED_VAR`，本入口抬到 ERROR）。

全部离线：`AfAdapter._query` 被打桩（⛔ 不出网、⛔ 不碰真机）。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from autoforge import af_interp
from autoforge.af_adapters.af import AF_READ_ACTIONS, AfAdapter, human_duration
from autoforge.af_adapters.base import L0_READONLY, classify_action
from autoforge.af_bus import BusEvent
from autoforge.af_history import HistoryError
from autoforge.af_ir import Graph, load_automation
from autoforge.af_mcp import dispatch
from autoforge.af_runtime import build_runtime
from autoforge.af_store import GraphStore
from autoforge.af_time import VirtualTimeSource

ENTITY = "switch.purifier_zhuwo"
QA = {"subject": "qa", "scopes": ["read", "write"]}


# ── 图：on → do(af get_entity_history, result hist) → ask(模板) → pass ────────
def _ir(*, prompt: str, fallback: str | None = None, result_key: str = "result_var",
        decl: str = "result_var") -> dict:
    do_node: dict = {
        "id": "d0", "kind": "do", "name": "查昨日开机时长", "adapter": "af",
        "action": "get_entity_history",
        "params": {"entity_id": ENTITY, "start": "2026-12-03T00:00:00+08:00",
                   "end": "2026-12-04T00:00:00+08:00", "aggregate": "duration"},
        result_key: "hist",
    }
    ask: dict = {"id": "q1", "kind": "ask", "name": "问净化器", "prompt": prompt,
                 "session": "room", "room": "zhu_wo_shi", "timeout": "60s"}
    if fallback is not None:
        ask["prompt_fallback"] = fallback
    return {
        "ir_version": "0.2.1", "id": "af841_t", "name": "插值样例", "version": 1,
        "mode": "single", "cooldown": 0,
        "nodes": [
            {"id": "t1", "kind": "on", "name": "灯开",
             "trigger": {"type": "state", "entity_id": "switch.lamp", "to": "on"}},
            do_node,
            ask,
            {"id": "p1", "kind": "pass", "name": "结束"},
        ],
        "edges": [
            {"from": "t1", "to": "d0", "kind": "then"},
            {"from": "d0", "to": "q1", "kind": "then"},
            {"from": "q1", "to": "p1", "kind": "yes"},
            {"from": "q1", "to": "p1", "kind": "no"},
            {"from": "q1", "to": "p1", "kind": "on_timeout"},
        ],
    }


def _payload(active_seconds: int = 7500) -> dict:
    return {
        "ok": True,
        "entity_id": ENTITY,
        "source": "ha_recorder",
        "window": {"start": "2026-12-03T00:00:00+08:00", "end": "2026-12-04T00:00:00+08:00"},
        "aggregate": "duration",
        "transitions": 3,
        "durations_by_state": {"off": 3600, "on": 7500},
        "duration": {
            "total_seconds": 86400,
            "active_seconds": active_seconds,
            "unknown_seconds": 0,
            "active_human": human_duration(active_seconds),
            "total_human": human_duration(86400),
            # 结构 = af_get_entity_history 回执同形（另加两枚 *_human 显示层字段）
            "active": {"mode": "default", "states": ["on"], "rule": "…"},
        },
        "coverage": {"baseline_known": True, "complete": True, "samples": 4},
    }


def _rt(ir: dict, *, dry_run: bool = False):
    clock = VirtualTimeSource(datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc))
    rt = build_runtime(Graph([load_automation(ir)]), clock=clock, dry_run=dry_run)
    rt.states.set_state("switch.lamp", "off")
    return rt


@pytest.fixture(autouse=True)
def _ha_url(monkeypatch):
    """数据节点要先过「HA 地址已配置」这一关才走 `_query`（打桩点就在它后面）。"""
    monkeypatch.setenv("AUTOFORGE_HA_URL", "http://ha.test:8123")


def _fire(rt):
    rt.emit("switch.lamp", "on")


def _ask_prompt(rt) -> str | None:
    if not rt.executor.pending_asks:
        return None
    return next(iter(rt.executor.pending_asks.values())).prompt


# ── T1 成功腿：查询成功 → prompt 插值出「开了 X 小时 Y 分」───────────────
def test_t1_success_interpolates_prompt(monkeypatch):
    seen: list[dict] = []

    def fake_query(self, **kwargs):
        seen.append(kwargs)
        return _payload(7500)

    monkeypatch.setattr(AfAdapter, "_query", fake_query)
    rt = _rt(_ir(prompt="昨天净化器开了{{vars.hist.duration.active_human}}，要打开吗？",
                 fallback="要打开净化器吗？"))
    _fire(rt)
    assert seen and seen[0]["entity_id"] == ENTITY
    assert _ask_prompt(rt) == "昨天净化器开了2 小时 5 分，要打开吗？"
    # vars 里存的是**回执 payload 本身**（⛔ 不是 {success,data,error} 信封）
    inst = next(iter(rt.instances.all()))
    assert inst.ctx.vars["hist"]["duration"]["active_human"] == "2 小时 5 分"


# ── T2 失败腿：查询失败 → prompt_fallback ＋ ASK_INTERP_DEGRADED 留痕 ──────
def test_t2_query_failure_degrades_to_fallback(monkeypatch, caplog):
    def boom(self, **kwargs):
        raise HistoryError("E_HISTORY_NO_DATA", "窗口内没有任何 recorder 记录")

    monkeypatch.setattr(AfAdapter, "_query", boom)
    rt = _rt(_ir(prompt="昨天净化器开了{{vars.hist.duration.active_human}}，要打开吗？",
                 fallback="要打开净化器吗？"))
    with caplog.at_level("WARNING"):
        _fire(rt)
    assert _ask_prompt(rt) == "要打开净化器吗？"
    assert any("ASK_INTERP_DEGRADED" in rec.message for rec in caplog.records), \
        "降级必须留痕（⛔ 静默吞差异）"
    inst = next(iter(rt.instances.all()))
    assert any("ASK_INTERP_DEGRADED" in str(note) for note in inst.ctx.trace or []), \
        "实例 trace 也要记（盘上可查为什么降级）"


# ── T3 空问句：无 fallback 且抹完为空 ⇒ 不问（⛔ 不念半截模板）────────────
def test_t3_empty_after_strip_does_not_ask(monkeypatch):
    def boom(self, **kwargs):
        raise HistoryError("E_HISTORY_NO_DATA", "没数据")

    monkeypatch.setattr(AfAdapter, "_query", boom)
    rt = _rt(_ir(prompt="{{vars.hist.duration.active_human}}"))  # 只有占位符、无 fallback
    _fire(rt)
    assert not rt.executor.pending_asks, "降级后问句为空必须不问"
    inst = next(iter(rt.instances.all()))
    assert inst.is_terminal


# ── T4 降级时用剩余静态文本（有字可念就不静默）──────────────────────────
def test_t4_partial_text_is_kept(monkeypatch):
    def boom(self, **kwargs):
        raise HistoryError("E_HISTORY_NO_DATA", "没数据")

    monkeypatch.setattr(AfAdapter, "_query", boom)
    rt = _rt(_ir(prompt="昨天净化器开了{{vars.hist.duration.active_human}}，要打开吗？"))
    _fire(rt)
    assert _ask_prompt(rt) == "昨天净化器开了，要打开吗？", "⛔ 不许念 {{...}} 原文"


# ── T5 异常收口：任意异常都不许穿出（吸附成 ok:false payload）────────────
def test_t5_unexpected_exception_is_contained(monkeypatch):
    def boom(self, **kwargs):
        raise RuntimeError("recorder 端点炸了")

    monkeypatch.setattr(AfAdapter, "_query", boom)
    rt = _rt(_ir(prompt="开了{{vars.hist.duration.active_human}}", fallback="要打开吗？"))
    _fire(rt)  # ⛔ 不许抛
    assert _ask_prompt(rt) == "要打开吗？"
    inst = next(iter(rt.instances.all()))
    assert inst.ctx.vars["hist"].get("ok") is False
    assert inst.ctx.vars["hist"]["error"]["code"] == "RuntimeError"


# ── T6 build 红：模板引用未声明变量（前序语义）──────────────────────────
def _build(ir: dict, store: GraphStore) -> dict:
    content, _ = dispatch("af_build", {"ir": ir}, store, QA)
    return json.loads(content[0]["text"])


def _codes(body: dict) -> list[str]:
    return [e["code"] for e in body.get("errors", [])]


def test_t6_undeclared_template_var_build_red(tmp_path):
    ir = _ir(prompt="开了{{vars.nope.duration.active_human}}", fallback="要打开吗？")
    body = _build(ir, GraphStore(str(tmp_path)))
    assert body["ok"] is False, "未声明变量必须 build 红"
    assert "UNDECLARED_VAR" in _codes(body)


def test_t6b_later_declaration_is_not_prior(tmp_path):
    """前序语义：变量声明在 ask **之后** 的 do 上 ⇒ 仍红（运行期那一刻它还没有值）。"""
    ir = _ir(prompt="开了{{vars.hist.duration.active_human}}", fallback="要打开吗？")
    # 把 do 挪到 ask 后面：t1 → q1（问）…→ d0（才有 hist）
    nodes = ir["nodes"]
    do_node = nodes.pop(1)
    nodes.insert(2, do_node)
    ir["edges"] = [
        {"from": "t1", "to": "q1", "kind": "then"},
        {"from": "q1", "to": "p1", "kind": "yes"},
        {"from": "q1", "to": "p1", "kind": "no"},
        {"from": "q1", "to": "d0", "kind": "on_timeout"},
        {"from": "d0", "to": "p1", "kind": "then"},
    ]
    body = _build(ir, GraphStore(str(tmp_path)))
    assert body["ok"] is False and "UNDECLARED_VAR" in _codes(body)


def test_t6c_declared_var_passes_build(tmp_path):
    body = _build(_ir(prompt="开了{{vars.hist.duration.active_human}}", fallback="要打开吗？"),
                  GraphStore(str(tmp_path)))
    assert body["ok"] is True, body.get("errors")


# ── T7 模板只认词表形状（AF-859 起三形状闭集，⛔ 不开表达式）──────────────
def test_t7_non_var_reference_build_red(tmp_path):
    # AF-841 原钉 `{{entity.switch.lamp}}` 必红；AF-859（2026-12-16）词表扩为三形状
    # （vars./entity./days:vars.，ask 与 announce 共用同一套解析器），本条改钉
    # **词表外**形状必红；entity. 合法腿归 test_af859_announce_interp_20261216.py::test_e4
    # （实体存在性是运行期事实，build 只锁形状）。
    ir = _ir(prompt="现在是{{context.trigger_time}}", fallback="要打开吗？")
    body = _build(ir, GraphStore(str(tmp_path)))
    assert body["ok"] is False and "UNDECLARED_VAR" in _codes(body)


def test_t7b_expression_in_template_is_rejected():
    with pytest.raises(af_interp.InterpError) as ei:
        af_interp.render_template("{{vars.hist.x + 1}}", {"hist": {"x": 1}})
    assert ei.value.code == af_interp.E_INTERP_BAD_REF


def test_t7c_none_value_degrades_not_prints_none():
    with pytest.raises(af_interp.InterpError) as ei:
        af_interp.render_template("{{vars.hist.x}}", {"hist": {"x": None}})
    assert ei.value.code == af_interp.E_INTERP_UNRESOLVED


def test_t7d_non_scalar_degrades():
    with pytest.raises(af_interp.InterpError) as ei:
        af_interp.render_template("{{vars.hist.x}}", {"hist": {"x": {"a": 1}}})
    assert ei.value.code == af_interp.E_INTERP_NOT_SCALAR


# ── T8 `result` 别名（卡面写法）与 `result_var` 同源 ─────────────────────
def test_t8_result_alias_maps_to_result_var():
    node = load_automation(_ir(prompt="x", result_key="result")).node("d0")
    assert node.result_var == "hist"
    # 两者同给时以 result_var 为准
    ir = _ir(prompt="x", result_key="result")
    ir["nodes"][1]["result_var"] = "hist2"
    assert load_automation(ir).node("d0").result_var == "hist2"


# ── T9 pass.announce 插值（播报腿）──────────────────────────────────────
def test_t9_announce_is_interpolated(monkeypatch):
    spoken: list[str] = []

    def fake_query(self, **kwargs):
        return _payload(3600)

    monkeypatch.setattr(AfAdapter, "_query", fake_query)
    ir = _ir(prompt="要打开吗？", fallback="要打开吗？")
    ir["nodes"].append({
        "id": "p2", "kind": "pass", "name": "播报",
        "emit": {"event": "af841_done", "data": {}},
        "announce": "昨天开了{{vars.hist.duration.active_human}}",
    })
    ir["edges"] = [
        {"from": "t1", "to": "d0", "kind": "then"},
        {"from": "d0", "to": "q1", "kind": "then"},
        {"from": "q1", "to": "p2", "kind": "yes"},
        {"from": "q1", "to": "p1", "kind": "no"},
        {"from": "q1", "to": "p1", "kind": "on_timeout"},
        {"from": "p2", "to": "p1", "kind": "then"},
    ]
    rt = _rt(ir)
    rt.executor.on_emit_speak = lambda instance_id, text, room, entity_id: spoken.append(text)
    _fire(rt)
    rt.executor.answer("zhu_wo_shi", "好", ask_id=None)
    assert spoken == ["昨天开了1 小时"], spoken


# ── T10 只读族契约：L0、动作闭集、不写实体、dry-run 不联网 ───────────────
def test_t10_af_family_is_readonly():
    assert classify_action("af", "get_entity_history") == L0_READONLY
    node = load_automation(_ir(prompt="x")).node("d0")
    assert node.target_entities() == set(), "只读数据节点⛔ 不许被当成写目标"


def test_t10b_unknown_action_rejected():
    adapter = AfAdapter(dry_run=False)
    result = adapter.call("drop_database", {})
    assert result.success is False and "不认的动作" in str(result.error)


def test_t10c_dry_run_never_queries(monkeypatch):
    def boom(self, **kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("dry_run 不许联网")

    monkeypatch.setattr(AfAdapter, "_query", boom)
    adapter = AfAdapter(dry_run=True)
    result = adapter.call("get_entity_history", {"entity_id": ENTITY})
    assert result.success is True
    assert result.data["dry_run"] is True and result.data["ok"] is False


def test_t10d_action_family_is_closed():
    assert AF_READ_ACTIONS == frozenset({"get_entity_history"})


def test_t10e_dry_run_intent_ring_is_capped():
    """dry_run 意图环形清单的封顶腿（判据 E 口径：纯写不读也不许无界增长）。"""
    adapter = AfAdapter(dry_run=True)
    for _ in range(200):
        adapter.call("get_entity_history", {"entity_id": ENTITY})
    assert len(adapter.intents) == 32, f"意图环没有封顶：{len(adapter.intents)}"


def test_t10f_readonly_node_needs_no_on_error_edge(tmp_path):
    """只读数据节点不要求 `on_error` 边（取数失败在设计内降级，⛔ 不落 failed）。"""
    body = _build(_ir(prompt="要打开吗？"), GraphStore(str(tmp_path)))
    codes = {w["code"]: w for w in body.get("warnings", [])}
    assert "DO_WITHOUT_ON_ERROR" not in codes, "只读节点被误报缺 on_error"


# ── T10g 日历日窗：`@yesterday`／`@today` 在运行期按家庭墙钟换算 ──────────
def test_t10g_relative_day_tokens_resolve_at_runtime(monkeypatch):
    seen: list[dict] = []

    def fake_query(self, **kwargs):
        seen.append(kwargs)
        return _payload(3600)

    monkeypatch.setattr(AfAdapter, "_query", fake_query)
    ir = _ir(prompt="要打开吗？", fallback="要打开吗？")
    # 2026-12-05 04:00 +08 ⇒「昨天」=2026-12-04 00:00+08
    ir["nodes"][1]["params"].update({"start": "@yesterday", "end": "@today"})
    rt = _rt(ir)  # _rt 的虚拟钟 = 2026-12-04T20:00Z = 2026-12-05 04:00 +08
    _fire(rt)
    assert seen, "没走到取数"
    assert seen[0]["start"] == "2026-12-04T00:00:00+08:00", seen[0]["start"]
    assert seen[0]["end"] == "2026-12-05T00:00:00+08:00", seen[0]["end"]


def test_t10h_unknown_token_passes_through():
    adapter = AfAdapter(dry_run=False)
    assert adapter._resolve_day_token("2026-12-03T00:00:00+08:00") == "2026-12-03T00:00:00+08:00"


# ── T13 v7 样例：AF-839 v6 三道防线原样保留 ＋ 数据节点 ＋ 插值 prompt ─────
def test_t13_v7_sample_shape_builds_green(tmp_path):
    """主卧净化器 v7 形状（与卡面 §二 逐条对应）必须能过真闸。"""
    ir = _ir(prompt="昨天主卧净化器开了{{vars.hist.duration.active_human}}，"
                    "要打开主卧室净化器吗？",
             fallback="要打开主卧室净化器吗？")
    q1 = ir["nodes"][2]
    q1["preconditions"] = [{
        "kind": "no_external_change", "entity_id": ENTITY, "state": "off",
        "within": "10m", "voice_keywords": ["净化器"],
    }]
    body = _build(ir, GraphStore(str(tmp_path)))
    assert body["ok"] is True, body.get("errors")
    assert "UNDECLARED_VAR" not in _codes(body)
    # AF-839 语义面一条没撤：前置条件仍在节点上
    assert q1["preconditions"][0]["kind"] == "no_external_change"
    assert q1["preconditions"][0]["voice_keywords"] == ["净化器"]


# ── T11 非 af 适配器的 result 变量仍是 {success,data,error} 信封（不回归）──
def test_t11_other_adapters_keep_envelope():
    ir = {
        "ir_version": "0.2.1", "id": "af841_env", "name": "信封", "version": 1,
        "mode": "single", "cooldown": 0,
        "nodes": [
            {"id": "t1", "kind": "on", "name": "t",
             "trigger": {"type": "state", "entity_id": "switch.lamp", "to": "on"}},
            {"id": "d1", "kind": "do", "name": "开灯", "adapter": "ha",
             "action": "switch.turn_on", "params": {"entity_id": "switch.lamp"},
             "result_var": "r1"},
            {"id": "p1", "kind": "pass", "name": "p"},
        ],
        "edges": [{"from": "t1", "to": "d1", "kind": "then"},
                  {"from": "d1", "to": "p1", "kind": "then"}],
    }
    rt = _rt(ir)
    _fire(rt)
    inst = next(iter(rt.instances.all()))
    assert set(inst.ctx.vars["r1"]) == {"success", "data", "error"}


# ── T12 数据节点失败不打断问询（⛔ 不走 on_error 打死）──────────────────
def test_t12_query_failure_still_reaches_ask(monkeypatch):
    def boom(self, **kwargs):
        raise HistoryError("E_HISTORY_UPSTREAM", "recorder 不可用")

    monkeypatch.setattr(AfAdapter, "_query", boom)
    rt = _rt(_ir(prompt="开了{{vars.hist.duration.active_human}}", fallback="要打开吗？"))
    _fire(rt)
    assert rt.executor.pending_asks, "查询失败也必须走到 ask（降级），⛔ 不许把问询打死"
    inst = next(iter(rt.instances.all()))
    assert inst.ctx.actions == 1 and inst.ctx.failed_actions == 0
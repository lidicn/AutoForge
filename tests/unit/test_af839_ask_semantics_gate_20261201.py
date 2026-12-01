# -*- coding: utf-8 -*-
"""判据 · AF-839 · 主卧净化器主动问询语义补强（2026-12-01）。

卡面：`docs/任务卡_AF839_净化器问询语义补强_20261201.md`（基线 v1.30.27=`e913a2b`）。

三件＋判据：
- **① 手动来源识别**：`ask.preconditions` 的 `no_external_change`——窗口内该实体最近一次
  变成 `off` 若是人工/外部（经 HA 的令牌调用／小爱口令命中关键词）⇒ 不问；AF 自派发
  与设备侧推送照常问。判据源取证见 `src/autoforge/af_change_log.py` 模块头（HA recorder
  实读：AF 长期令牌与真人同 user_id ⇒ 只能靠 AF 自派发留痕分「AF vs 人工」；小爱手动关
  与设备自停在 HA 面上同形 ⇒ 靠小爱对话实体区分）。
- **② 空气条件前提**：`numeric_above`——空气读数必须严格大于阈值才问；读不出⇒不问。
- **③ 触发去抖**：`for` 现在真的能挂在 **group and 入口**（旧实现 `_still_holds` 只看单条
  `to`，group 恒判不成立），且扫描器 `FOR_WITHOUT_TO` 不再误伤这种形状。
- **④ 负反馈记忆**：超出本卡（需持久偏好面），如实报拆卡——本文件不钉。

全部离线：`build_runtime` 默认 dry-run 适配器（⛔ 不出网、⛔ 不碰真机）。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from autoforge.af_bus import BusEvent
from autoforge.af_change_log import (
    SOURCE_AF,
    SOURCE_DEVICE,
    SOURCE_HA_USER,
    SOURCE_VOICE,
    ChangeLedger,
)
from autoforge.af_ir import Graph, load_automation
from autoforge.af_mcp import dispatch
from autoforge.af_runtime import build_runtime
from autoforge.af_store import GraphStore
from autoforge.af_time import VirtualTimeSource

OCC = "binary_sensor.presence_zhuwo"
LAMP = "switch.lamp_zhuwo"
PUR = "switch.purifier_zhuwo"
PM = "sensor.purifier_zhuwo_pm2_5"
VOICE = "sensor.xiaomi_l17a_60b3_conversation"
QA = {"subject": "qa", "scopes": ["read", "write"]}


# ── 现网 v4 形状的替身（2026-11-20 存储版：入口 group and 三条件 → if → ask → do）──
def _ask_auto(preconditions=None) -> dict:
    ask = {
        "id": "q1", "kind": "ask", "name": "问净化器", "prompt": "要打开主卧室净化器吗？",
        "session": "room", "room": "zhu_wo_shi", "timeout": "60s",
    }
    if preconditions is not None:
        ask["preconditions"] = preconditions
    return {
        "ir_version": "0.2.1", "id": "af_ask_purifier_t", "name": "主卧净化器问询",
        "version": 4, "mode": "single", "cooldown": 0,
        "nodes": [
            {"id": "t1", "kind": "on", "name": "屋内有人 ∧ 灯开 ∧ 净化器关",
             "trigger": {"type": "group", "op": "and", "sources": [
                 {"type": "state", "entity_id": OCC, "to": "on"},
                 {"type": "state", "entity_id": LAMP, "to": "on"},
                 {"type": "state", "entity_id": PUR, "to": "off"}]}},
            {"id": "i1", "kind": "if", "name": "灯开 ∧ 净化器关",
             "expr": {"op": "and", "args": [
                 {"op": "is_on", "value": {"var": f"entity.{LAMP}"}},
                 {"op": "is_off", "value": {"var": f"entity.{PUR}"}}]}},
            ask,
            {"id": "d1", "kind": "do", "name": "开净化器", "adapter": "ha",
             "action": "switch.turn_on", "params": {"entity_id": PUR}},
            {"id": "p1", "kind": "pass", "name": "不问/收到不要"},
            {"id": "p2", "kind": "pass", "name": "已开"},
        ],
        "edges": [
            {"from": "t1", "to": "i1", "kind": "then"},
            {"from": "i1", "to": "q1", "kind": "then"},
            {"from": "i1", "to": "p1", "kind": "no"},
            {"from": "q1", "to": "d1", "kind": "yes"},
            {"from": "q1", "to": "p1", "kind": "no"},
            {"from": "q1", "to": "p1", "kind": "on_timeout"},
            {"from": "q1", "to": "p2", "kind": "then"},
        ],
    }


def _rt(preconditions=None):
    clock = VirtualTimeSource(datetime(2026, 12, 1, 18, 30, tzinfo=timezone.utc))
    rt = build_runtime(Graph([load_automation(_ask_auto(preconditions))]), clock=clock)
    rt.states.set_state(LAMP, "on")   # 灯先开着（不是本卡关心的事件）
    rt.states.set_state(OCC, "off")   # 人不在（触发前的前提，避免快照缺实体）
    return rt


def _change(rt, entity_id: str, state: str, *, user_id: str = ""):
    """喂一条状态变化：先备快照再发布（与 `Runtime.emit` 同一顺序）。"""
    payload = {"context_user_id": user_id} if user_id else {}
    rt.states.set_state(entity_id, state)
    return rt.publish(BusEvent.of(entity_id, state, **payload))


def _ask_fired(rt) -> bool:
    return len(rt.executor.pending_asks) > 0


def _instances(rt):
    return list(rt.instances.all())


def _manual_off(purifier_state: str = "off", *, within: str = "10m") -> list[dict]:
    return [{"kind": "no_external_change", "entity_id": PUR, "state": purifier_state,
             "within": within, "voice_keywords": ["净化器"]}]


# ── T1 手动关（经 HA 的用户调用）→ 不问 ────────────────────────────────
def test_t1_manual_off_via_ha_suppresses_ask(caplog):
    rt = _rt(_manual_off())
    _change(rt, PUR, "off", user_id="8240318da59f")   # 人/令牌方经 HA 关
    with caplog.at_level("WARNING"):
        rt.emit(OCC, "on")                            # 进屋触发
    assert not _ask_fired(rt), "人工关净化器后又问了一遍（本卡要修的就是这个）"
    inst = _instances(rt)[0]
    assert inst.is_terminal
    assert any("ASK_PRECONDITION_SKIPPED" in rec.message for rec in caplog.records), \
        "拦下问询必须留痕（⛔ 不静默消失）"


# ── T2 AF 自己关的 → 照常问 ────────────────────────────────────────────
def test_t2_af_dispatch_off_still_asks():
    rt = _rt(_manual_off())
    rt.change_ledger.note_af_dispatch(PUR, "off")     # 等价于 `_do` 成功留痕
    _change(rt, PUR, "off", user_id="8240318da59f")   # HA 侧同样带 user_id（分不开的那一层）
    rt.emit(OCC, "on")
    assert _ask_fired(rt), "AF 自动关的也被当人工拦下了（卡面「自动→问」判反）"


# ── T3 设备自停（无 user_id、无口令）→ 照常问 ─────────────────────────
def test_t3_device_self_stop_still_asks():
    rt = _rt(_manual_off())
    _change(rt, PUR, "off")                           # 设备侧推送：context 空
    rt.emit(OCC, "on")
    assert _ask_fired(rt), "设备自停被误判成人工（卡面「设备停→问」判反）"


# ── T4 小爱口令 + 设备侧 off → 不问 ────────────────────────────────────
def test_t4_voice_command_off_suppresses_ask():
    rt = _rt(_manual_off())
    _change(rt, VOICE, "关闭净化器")                   # 小爱对话实体（2026-12-01 18:33:38 实证）
    _change(rt, PUR, "off")                           # 1s 后设备侧 off（context 空）
    rt.emit(OCC, "on")
    assert not _ask_fired(rt), "小爱手动关后仍被重问"


# ── T5 口令关键词不匹配 ⇒ 不算人工证据 ────────────────────────────────
def test_t5_voice_without_keyword_does_not_suppress():
    rt = _rt(_manual_off())
    _change(rt, VOICE, "关闭主卧室灯")                 # 同一台小爱，但说的是别的设备
    _change(rt, PUR, "off")
    rt.emit(OCC, "on")
    assert _ask_fired(rt), "无关口令被当成「人工关净化器」的证据"


# ── T6 空气好 → 不问；T7 空气脏 → 问；T8 阈值边界（严格大于）──────────
def _air_guard(threshold=35.0) -> list[dict]:
    return [{"kind": "numeric_above", "entity_id": PM, "value": threshold}]


def test_t6_good_air_suppresses_ask():
    rt = _rt(_air_guard())
    rt.states.set_state(PM, "8")                      # 12-01 实读 8 μg/m³
    _change(rt, PUR, "off")
    rt.emit(OCC, "on")
    assert not _ask_fired(rt), "空气干净还问（卡面「空气好→不问」）"


def test_t7_dirty_air_still_asks():
    rt = _rt(_air_guard())
    rt.states.set_state(PM, "120")
    _change(rt, PUR, "off")
    rt.emit(OCC, "on")
    assert _ask_fired(rt), "空气超标却不问"


def test_t8_threshold_boundary_is_strict():
    rt = _rt(_air_guard(35.0))
    rt.states.set_state(PM, "35")                     # 恰好等于阈值 ⇒ 不超 ⇒ 不问
    _change(rt, PUR, "off")
    rt.emit(OCC, "on")
    assert not _ask_fired(rt)
    rt2 = _rt(_air_guard(35.0))
    rt2.states.set_state(PM, "35.1")
    _change(rt2, PUR, "off")
    rt2.emit(OCC, "on")
    assert _ask_fired(rt2)


def test_t8b_unreadable_pm2_5_fails_closed():
    rt = _rt(_air_guard())
    rt.states.set_state(PM, "unavailable")
    _change(rt, PUR, "off")
    rt.emit(OCC, "on")
    assert not _ask_fired(rt), "读数不可解析时必须不问（证不出「脏」就别打扰）"


# ── T9 窗口边界：9 分钟前的人工关 ⇒ 不问；11 分钟前 ⇒ 问 ──────────────
def test_t9_manual_cooldown_window_boundary():
    rt = _rt(_manual_off(within="10m"))
    _change(rt, PUR, "off", user_id="u-1")
    rt.clock.advance(9 * 60)
    rt.emit(OCC, "on")
    assert not _ask_fired(rt), "9 分钟前的人工关，仍在 10 分钟冷却期内"

    rt2 = _rt(_manual_off(within="10m"))
    _change(rt2, PUR, "off", user_id="u-1")
    rt2.clock.advance(11 * 60)
    rt2.emit(OCC, "on")
    assert _ask_fired(rt2), "11 分钟前的人工关已过冷却期，应照常问"


# ── T10 AF 关的和人工关的是不同目标态 ⇒ 不许混账 ──────────────────────
def test_t10_af_on_then_manual_off_is_not_attributed_to_af():
    rt = _rt(_manual_off())
    rt.change_ledger.note_af_dispatch(PUR, "on")      # AF 刚开过它（目标态 on）
    _change(rt, PUR, "off", user_id="u-1")            # 随后人工关
    rt.emit(OCC, "on")
    assert not _ask_fired(rt), "AF 上一次「开」被当成本次「关」的归属（目标态不匹配）"


# ── T11 `_do` 成功真的写进了留痕（不是只有测试自己调 note 才有效）──────
def test_t11_do_success_records_af_dispatch():
    auto = {
        "ir_version": "0.2.1", "id": "af_t11", "name": "t11", "version": 1, "mode": "single",
        "nodes": [
            {"id": "t1", "kind": "on", "name": "t",
             "trigger": {"type": "state", "entity_id": LAMP, "to": "on"}},
            {"id": "d1", "kind": "do", "name": "关净化器", "adapter": "ha",
             "action": "switch.turn_off", "params": {"entity_id": PUR}},
            {"id": "p1", "kind": "pass", "name": "p"},
        ],
        "edges": [{"from": "t1", "to": "d1", "kind": "then"},
                  {"from": "d1", "to": "p1", "kind": "then"}],
    }
    rt = build_runtime(Graph([load_automation(auto)]),
                       clock=VirtualTimeSource(datetime(2026, 12, 1, 18, 30, tzinfo=timezone.utc)))
    rt.states.set_state(PUR, "on")
    rt.states.set_state(LAMP, "off")
    rt.emit(LAMP, "on")
    assert rt.change_ledger.snapshot()["dispatches"] == 1
    _change(rt, PUR, "off", user_id="8240318da59f")   # 这次 off 是 AF 自己造成的
    rec = rt.change_ledger.last_change_to(PUR, "off", within_s=60)
    assert rt.change_ledger.classify(rec, voice_keywords=("净化器",)) == SOURCE_AF


# ── T12 去抖：group and 入口挂 `for` ⇒ 条件持续 N 分钟才触发 ──────────
def _hold_auto(seconds: str) -> dict:
    return {
        "ir_version": "0.2.1", "id": "af_hold_t", "name": "持续条件", "version": 1,
        "mode": "single", "cooldown": 0,
        "nodes": [
            {"id": "t1", "kind": "on", "name": "三条件持续", "for": seconds,
             "trigger": {"type": "group", "op": "and", "sources": [
                 {"type": "state", "entity_id": OCC, "to": "on"},
                 {"type": "state", "entity_id": LAMP, "to": "on"},
                 {"type": "state", "entity_id": PUR, "to": "off"}]}},
            {"id": "p1", "kind": "pass", "name": "到点"},
        ],
        "edges": [{"from": "t1", "to": "p1", "kind": "then"}],
    }


def _hold_rt(seconds="5m"):
    rt = build_runtime(Graph([load_automation(_hold_auto(seconds))]),
                       clock=VirtualTimeSource(datetime(2026, 12, 1, 18, 30, tzinfo=timezone.utc)))
    rt.states.set_state(LAMP, "on")
    rt.states.set_state(PUR, "off")
    return rt


def test_t12_group_and_for_fires_only_after_hold():
    rt = _hold_rt()
    rt.emit(OCC, "on")                    # 条件此刻成立，但才刚开始计时
    assert not _instances(rt), "for 未到点就触发了"
    rt.clock.advance(4 * 60)
    rt.tick()
    assert not _instances(rt), "4 分钟就触发（要求 5 分钟）"
    rt.clock.advance(61)
    rt.tick()
    assert _instances(rt), "条件持续 5 分钟后仍未触发（group + for 仍是死的）"


def test_t12b_group_and_for_cancels_when_condition_breaks():
    rt = _hold_rt()
    rt.emit(OCC, "on")
    rt.clock.advance(2 * 60)
    _change(rt, PUR, "on")                # 条件被打破
    _change(rt, PUR, "off")               # 又变回来（从此刻重新计时）
    rt.clock.advance(4 * 60)
    rt.tick()
    assert not _instances(rt), "条件中途被打破后仍按原始起点触发"
    rt.clock.advance(61)
    rt.tick()
    assert _instances(rt), "重新满足后持续满 5 分钟仍不触发"


# ── T13 扫描器：group and ＋ state+to 子树不再误报；group or／变化型仍报 ──
def _build(ir: dict, store: GraphStore) -> dict:
    content, _ = dispatch("af_build", {"ir": ir}, store, QA)
    return json.loads(content[0]["text"])


def _codes(body: dict, key: str = "errors") -> list[str]:
    return [e["code"] for e in body.get(key, [])]


def _ir_for(trigger: dict) -> dict:
    return {"ir_version": "0.3.0", "id": "t_for", "name": "t_for", "version": 1, "mode": "single",
            "nodes": [{"id": "a", "kind": "on", "name": "t", "for": "5m", "trigger": trigger},
                      {"id": "p", "kind": "pass", "name": "p"}],
            "edges": [{"from": "a", "to": "p", "kind": "then"}]}


def test_t13_group_and_for_is_legal_now(tmp_path):
    trig = {"type": "group", "op": "and", "sources": [
        {"type": "state", "entity_id": OCC, "to": "on"},
        {"type": "state", "entity_id": LAMP, "to": "on"}]}
    body = _build(_ir_for(trig), GraphStore(str(tmp_path)))
    assert "FOR_WITHOUT_TO" not in _codes(body), f"合法形状被误伤：{_codes(body)}"


def test_t13b_group_or_for_still_rejected(tmp_path):
    trig = {"type": "group", "op": "or", "sources": [
        {"type": "state", "entity_id": OCC, "to": "on"}]}
    body = _build(_ir_for(trig), GraphStore(str(tmp_path)))
    assert body["ok"] is False and "FOR_WITHOUT_TO" in _codes(body)


def test_t13c_group_and_with_event_leaf_still_rejected(tmp_path):
    """and 里混 event 叶子 ⇒ 复查不了「持续成立」，仍拦。"""
    trig = {"type": "group", "op": "and", "sources": [
        {"type": "state", "entity_id": OCC, "to": "on"},
        {"type": "event", "event": "x"}]}
    body = _build(_ir_for(trig), GraphStore(str(tmp_path)))
    assert body["ok"] is False and "FOR_WITHOUT_TO" in _codes(body)


# ── T14 ask.preconditions 进 schema：形状坏 ⇒ build 红；好 ⇒ 绿 ─────────
def _build_ask(preconditions) -> dict:
    return _ask_auto(preconditions)


def test_t14_preconditions_schema(tmp_path):
    store = GraphStore(str(tmp_path))
    good = _build(_build_ask(_manual_off()), store)
    assert good["ok"] is True, good.get("errors")
    bad = _build_ask([{"kind": "no_external_change", "entity_id": PUR, "state": "off",
                       "unknown_field": 1}])
    body = _build(bad, store)
    assert body["ok"] is False, "preconditions 里的未知字段必须被 schema 拦下"


# ── T15 判据源单测：分类优先级（AF > ha_user > 语音 > 设备侧）────────────
def test_t15_ledger_classification_priority():
    clock = VirtualTimeSource(datetime(2026, 12, 1, 18, 30, tzinfo=timezone.utc))
    led = ChangeLedger(clock=clock)
    led.note_af_dispatch(PUR, "off")
    led.observe_event(BusEvent.of(VOICE, "关闭净化器"))
    led.observe_event(BusEvent.of(PUR, "off", context_user_id="u-1"))
    rec = led.last_change_to(PUR, "off", within_s=60)
    assert rec is not None
    assert led.classify(rec, voice_keywords=("净化器",)) == SOURCE_AF

    led2 = ChangeLedger(clock=clock)
    led2.observe_event(BusEvent.of(PUR, "off", context_user_id="u-1"))
    rec2 = led2.last_change_to(PUR, "off", within_s=60)
    assert led2.classify(rec2) == SOURCE_HA_USER

    led3 = ChangeLedger(clock=clock)
    led3.observe_event(BusEvent.of(VOICE, "关闭净化器"))
    led3.observe_event(BusEvent.of(PUR, "off"))
    rec3 = led3.last_change_to(PUR, "off", within_s=60)
    assert led3.classify(rec3, voice_keywords=("净化器",)) == SOURCE_VOICE
    assert led3.classify(rec3) == SOURCE_DEVICE

    # 容量有界：灌满后长度不涨
    led4 = ChangeLedger(capacity=8, clock=clock)
    for i in range(50):
        led4.observe_event(BusEvent.of(f"sensor.s{i}", "on"))
    assert led4.snapshot()["changes"] == 8 and led4.snapshot()["capacity"] == 8


def test_t15b_ledger_trims_without_reads():
    """有界缓存两条腿的实测腿：纯写不读也必须按保留时长回收（判据 E 口径）。

    注册进 `af_bounded_caches.BOUNDED_CACHES` 的三条留痕（`_changes`/`_dispatches`/
    `_voices`）都靠这条测试钉住封顶与到期。
    """
    clock = VirtualTimeSource(datetime(2026, 12, 1, 18, 30, tzinfo=timezone.utc))
    led = ChangeLedger(clock=clock)
    before = led.snapshot()
    for i in range(before["capacity"]):
        led.observe_event(BusEvent.of(f"sensor.s{i}", "on"))
    assert led.snapshot()["changes"] == before["capacity"]

    # 保留期之内：不读也还在
    clock.advance(1800)
    assert led.snapshot()["changes"] == before["capacity"], "TTL 未到就该还在"
    # 超过保留期：纯写不读也要被回收
    clock.advance(1801)
    after = led.snapshot()
    assert after["changes"] == 0 and after["capacity"] == before["capacity"]
    # 派发留痕与口令留痕同腿
    led.note_af_dispatch(PUR, "off")
    led.observe_event(BusEvent.of(VOICE, "关闭净化器"))
    clock.advance(1)
    assert led.snapshot()["dispatches"] == 1 and led.snapshot()["voices"] == 1
    clock.advance(7200)
    assert led.snapshot()["dispatches"] == 0 and led.snapshot()["voices"] == 0

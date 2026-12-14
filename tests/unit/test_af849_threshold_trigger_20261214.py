# -*- coding: utf-8 -*-
"""AF-849 判据 · 触发层数值阈值边界 `above` / `below`（2026-12-14）。

**为什么硬要做这一张**（AF-PM 卡面）：真正的节能需要「功率 > 100W 才切插座」「照度 < 20 才开灯」，
今天 `on` 触发器只有 `to`（精确字符串相等）与 `from`（前一状态相等），
「过阈值」只能靠定时轮询 `if` 近似——既触发不到跳变沿，也没有"持续 N 分钟"的语义。

本卡补两个 IR 键，**语义单一实现**在 `af_threshold.py`（跨过 vs 在位两口径），
实时面（`af_live.parse_ha_event`）与仿真面（`Runtime.emit` / `_replay` / `af_cli._replay`）
三条喂事件的路统一把「前值」塞进 `payload["previous_state"]`。

**牙**（群规⑧）：
- G1–G5 是构建闸正/反腿（schema 拒、模型闸拒、静态闸不假红、fidelity 投影不丢字段）；
- R1/R2 上跨、下跨各一例；R3 边界相等**不**触发（严格不等式）；
- R4 `unknown`/`unavailable`/前值缺失 ⇒ fail-closed（掉线当 0 是阈值触发最危险的失效）；
- R5 实时面：HA 事件自带 `old_state` ⇒ 跨过；缺 `old_state` ⇒ 不跨（不猜本地状态）；
- R6 `for` 叠加：跨过后维持够时长才触发；中途翻回 ⇒ 不触发；
- R7 group-and 里的阈值子条件按**在位**判；
- R8 fake / hifi 双轨同结论（⛔ 仿真两轨给出不同答案是本仓头号禁忌）。
"""

from __future__ import annotations

import pytest

from autoforge.af_bus import BusEvent
from autoforge.af_fidelity import project_automation
from autoforge.af_ir import Graph, IRValidationError, Trigger, load_automation, validate_automation
from autoforge.af_live import parse_ha_event
from autoforge.af_runtime import build_runtime
from autoforge.af_scanner import StaticScanner
from autoforge.af_service import simulate_track
from autoforge.af_threshold import crosses, level_holds, parse_level


def _ir(trigger: dict, *, for_: str | None = None) -> dict:
    """单入口 IR：阈值/状态触发 → pass（不依赖动作建模，只看到没到实例）。"""
    node: dict = {"id": "a1", "kind": "on", "name": "入口", "trigger": trigger}
    if for_ is not None:
        node["for"] = for_
    return {
        "ir_version": "0.2.1",
        "id": "a_thr",
        "name": "AF849 阈值",
        "version": 1,
        "mode": "single",
        "nodes": [node, {"id": "p1", "kind": "pass", "name": "结束"}],
        "edges": [{"from": "a1", "to": "p1", "kind": "then"}],
    }


def _count(ir: dict, events: list[dict], seed: dict[str, str], track: str = "fake") -> int:
    out = simulate_track(track, ir, seed=seed, events=events)
    return len(out["instances"])


# ── G：构建闸（正腿 + 反腿）─────────────────────────────────────────────

def test_g1_schema_accepts_threshold_state_trigger():
    validate_automation(_ir({"type": "state", "entity_id": "sensor.power", "above": 100}))
    validate_automation(_ir({"type": "state", "entity_id": "sensor.illuminance", "below": 20}))
    # 闸放行 ⇒ 结构化加载也要成功（两条腿同一条 IR）
    auto = load_automation(_ir({"type": "state", "entity_id": "sensor.power", "above": 100}))
    trig = auto.nodes["a1"].trigger
    assert trig.above == 100 and trig.below is None


@pytest.mark.parametrize(
    "trigger,why",
    [
        ({"type": "state", "entity_id": "s.x", "above": 1, "to": "on"}, "above 与 to 混写"),
        ({"type": "state", "entity_id": "s.x", "below": 1, "from": "on"}, "below 与 from 混写"),
        ({"type": "state", "entity_id": "s.x", "above": 1, "below": 2}, "两个方向同时给"),
        ({"type": "time", "at": "08:00", "above": 1}, "阈值写在 time 触发器上"),
        ({"type": "state", "entity_id": "s.x", "above": "100"}, "阈值写成字符串"),
        ({"type": "state", "entity_id": "s.x", "above": True}, "阈值写成布尔"),
        ({"type": "state", "entity_id": "s.x", "below": [1]}, "阈值写成数组"),
    ],
)
def test_g2_schema_rejects_illegal_threshold_shapes(trigger, why):
    with pytest.raises(IRValidationError):
        validate_automation(_ir(trigger))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"type": "state", "entity_id": "s.x", "to": "on", "above": 1},
        {"type": "state", "entity_id": "s.x", "from_": "off", "below": 1},
        {"type": "state", "entity_id": "s.x", "above": 1, "below": 2},
        {"type": "time", "at": "08:00", "above": 1},
    ],
)
def test_g3_model_gate_rejects_same_shapes_without_schema(kwargs):
    """绕过 schema 手工构造（旧归档/测试夹具）同样拒——形状判据只有一份。"""
    with pytest.raises(ValueError):
        Trigger(**kwargs)


def test_g3b_validate_automation_gives_a_readable_reason_for_mixed_shapes():
    """build 闸的预扫：混写（above 撞 to）要报**人能改**的理由，而不是 schema 的"不符合任一分支"。"""
    with pytest.raises(IRValidationError) as ei:
        validate_automation(_ir({"type": "state", "entity_id": "s.x", "above": 1, "to": "on"}))
    msg = str(ei.value)
    assert "above" in msg and "to" in msg, msg
    # 预扫的**自己的**话术：schema 原生错只会说"不符合任一分支"（⛔ 钉住人话层不被摘掉）
    assert "互斥" in msg, f"预扫没接手，报的是 schema 机器话：{msg}"


def test_g3c_schema_alone_rejects_threshold_shapes():
    """**只靠 schema**（不经预扫）也必须拒——预扫是人话层，schema 是硬终线（⛔ 别让它退回放行）。

    预扫一旦被摘（变异 M8），这条就是唯一接得住的那道闸；两条腿都要有牙。
    """
    from jsonschema import Draft202012Validator

    from autoforge.af_ir.models import _schema

    # ⚠️ 必须拿**整份** schema 作 resolver（$defs/node 里 `$ref: #/$defs/trigger`
    # 是相对根文档的路径；只喂 node 子 schema 会 PointerToNowhere）。
    full = _schema()
    validator = Draft202012Validator(full).evolve(schema=full["$defs"]["node"])
    node = {"id": "a1", "kind": "on",
            "trigger": {"type": "state", "entity_id": "s.x", "above": 1, "to": "on"}}
    assert list(validator.iter_errors(node)), "schema 放行了 above+to 混写"
    ok = {"id": "a1", "kind": "on",
          "trigger": {"type": "state", "entity_id": "s.x", "above": 100}}
    assert not list(validator.iter_errors(ok)), "schema 误拒了合法阈值触发器"


def test_g4_scanner_does_not_false_red_threshold_with_for():
    """阈值 + `for` 是**能生效**的形状（运行期按在位复查）⇒ ⛔ 不许报 FOR_WITHOUT_TO。"""
    graph = Graph([load_automation(
        _ir({"type": "state", "entity_id": "sensor.illuminance", "below": 20}, for_="5m")
    )])
    report = StaticScanner(graph=graph).scan()
    codes = [d.code for d in report.diagnostics]
    assert "FOR_WITHOUT_TO" not in codes, codes


# ── R9：仿真面的「前值」来源本身（⛔ Runtime.emit 自己抓，不许依赖回放腿代填）──

def test_r9_runtime_emit_captures_previous_state_by_itself():
    """`Runtime.emit` 是仿真/测试最常用的喂事件口；它必须自己抓前值（改状态之前）。"""
    ir = _ir({"type": "state", "entity_id": "sensor.power", "above": 100})
    rt = build_runtime(Graph([load_automation(ir)]))
    rt.states.set_state("sensor.power", "50")
    fired = rt.emit("sensor.power", "120")
    assert len(fired) == 1, "Runtime.emit 没抓前值 ⇒ sim 面跨过判不出（watch 面却会触发＝两面分叉）"


def test_g5_fidelity_projection_keeps_threshold_fields():
    auto = load_automation(_ir({"type": "state", "entity_id": "sensor.power", "above": 100}))
    projected = project_automation(auto)
    trig = projected["nodes"][0]["trigger"]
    assert trig["above"] == 100
    assert "to" not in trig
    # 投影是真值回写口径：原样再校验必须仍绿（⛔ 不许投影丢字段造出假绿/假红）
    validate_automation(projected)


# ── 纯语义（单一实现的正/反腿）──────────────────────────────────────────

def test_s0_boundaries_and_non_numeric_are_strict():
    assert crosses("50", "120", above=100) is True
    assert crosses("100", "120", above=100) is True     # 从 =X 升上来算跨过
    assert crosses("120", "130", above=100) is False    # 已在阈值上方，不是跨过
    assert crosses("100", "100", above=100) is False    # 相等不算跨过
    assert crosses("20", "10", below=20) is True
    assert crosses("10", "5", below=20) is False
    assert crosses(None, "120", above=100) is False     # 前值未知 ⇒ fail-closed
    assert crosses("unknown", "120", above=100) is False
    assert crosses("50", "unavailable", above=100) is False
    assert level_holds("120", above=100) is True and level_holds("100", above=100) is False
    assert level_holds("unknown", below=20) is False    # 掉线⛔ 不当 0（否则疯狂开灯）
    assert parse_level(True) is None and parse_level("nan") is None


# ── G6/G7：起草层（NL 入向不许静默丢阈值）＋追问层（不说"没说清"）───────

def _draft(intent: dict) -> dict:
    from autoforge import af_draft

    res = af_draft.draft_intent(intent)
    return res


def test_g6_draft_forwards_threshold_instead_of_dropping_it():
    res = _draft({"name": "功率超限切插座",
                  "when": {"type": "state", "entity": "功率", "above": 100},
                  "do": {"action": "turn_off", "target": "插座"}})
    assert res["ok"] is True, res
    assert "> 100" in res["summary"], res["summary"]  # 回执里读得出阈值
    from autoforge import af_draft

    auto = list(af_draft._staging.get(res["ref"])["graph"])[0]
    entry = next(n for n in auto.nodes.values() if n.kind == "on")
    assert entry.trigger.above == 100
    validate_automation(auto.raw, root_key=None)  # 起草产物必须过真闸


@pytest.mark.parametrize(
    "when",
    [
        {"type": "time", "at": "07:00", "above": 100},
        {"type": "state", "entity": "功率", "above": 100, "to": "on"},
        {"type": "state", "entity": "功率", "above": 100, "below": 20},
    ],
)
def test_g6b_draft_rejects_threshold_on_wrong_shape(when):
    from autoforge.af_draft import DraftError

    with pytest.raises(DraftError) as ei:
        _draft({"name": "x", "when": when, "do": {"action": "turn_on", "target": "灯"}})
    assert ei.value.code == "E_INVALID_WHEN"


def test_g7_clarify_does_not_ask_for_missing_to_when_threshold_given():
    from autoforge.af_clarify import clarify_scan

    rep = clarify_scan(
        {"name": "照度低开灯", "when": {"type": "state", "entity": "照度", "below": 20},
         "do": {"action": "turn_on", "target": "灯"}},
        None,
    )
    assert "when.to" not in [s.slot_id for s in rep.slots], [s.slot_id for s in rep.slots]


# ── R：仿真面（fake 轨）────────────────────────────────────────────────

def test_r1_up_cross_fires_exactly_once():
    ir = _ir({"type": "state", "entity_id": "sensor.power", "above": 100})
    events = [
        {"entity_id": "sensor.power", "to": "50", "last_changed": "t1"},
        {"entity_id": "sensor.power", "to": "120", "last_changed": "t2"},
        {"entity_id": "sensor.power", "to": "130", "last_changed": "t3"},
    ]
    assert _count(ir, events, {"sensor.power": "50"}) == 1


def test_r2_down_cross_fires_exactly_once():
    ir = _ir({"type": "state", "entity_id": "sensor.illuminance", "below": 20})
    events = [
        {"entity_id": "sensor.illuminance", "to": "30", "last_changed": "t1"},
        {"entity_id": "sensor.illuminance", "to": "10", "last_changed": "t2"},
        {"entity_id": "sensor.illuminance", "to": "5", "last_changed": "t3"},
    ]
    assert _count(ir, events, {"sensor.illuminance": "30"}) == 1


def test_r3_touching_the_boundary_is_not_a_crossing():
    ir = _ir({"type": "state", "entity_id": "sensor.power", "above": 100})
    events = [
        {"entity_id": "sensor.power", "to": "100", "last_changed": "t1"},
        {"entity_id": "sensor.power", "to": "100", "last_changed": "t2"},
    ]
    assert _count(ir, events, {"sensor.power": "50"}) == 0
    events.append({"entity_id": "sensor.power", "to": "100.5", "last_changed": "t3"})
    assert _count(ir, events, {"sensor.power": "50"}) == 1


def test_r4_unknown_and_missing_previous_state_fail_closed():
    ir = _ir({"type": "state", "entity_id": "sensor.power", "above": 100})
    events = [
        {"entity_id": "sensor.power", "to": "unknown", "last_changed": "t1"},
        {"entity_id": "sensor.power", "to": "120", "last_changed": "t2"},
        {"entity_id": "sensor.power", "to": "130", "last_changed": "t3"},
    ]
    # 50→unknown→120：120 的前值是 unknown ⇒ 无法证明跨过 ⇒ 不触发
    # 120→130：已在阈值上方 ⇒ 不是跨过 ⇒ 不触发
    assert _count(ir, events, {"sensor.power": "50"}) == 0


# ── R5：实时面（HA SSE 事件的 old_state 是前值真相）────────────────────

def _ha_event(old: str | None, new: str, ts: str = "t1") -> BusEvent:
    import json

    data = json.dumps({
        "event_type": "state_changed",
        "data": {
            "entity_id": "sensor.power",
            "old_state": None if old is None else {"state": old},
            "new_state": {"state": new, "last_changed": ts, "attributes": {}},
        },
    })
    ev = parse_ha_event("", data)
    assert ev is not None
    return ev


def test_r5_watch_path_crosses_using_ha_old_state():
    ir = _ir({"type": "state", "entity_id": "sensor.power", "above": 100})
    rt = build_runtime(Graph([load_automation(ir)]))
    rt.states.set_state("sensor.power", "50")  # 本地状态即便陈旧，也不该替代事件自带前值
    fired = rt.publish(_ha_event("50", "120"))
    assert len(fired) == 1
    # 已在阈值上方再上报 ⇒ 不是跨过
    assert rt.publish(_ha_event("120", "130", "t2")) == []


def test_r5b_watch_path_without_old_state_does_not_guess():
    ir = _ir({"type": "state", "entity_id": "sensor.power", "above": 100})
    rt = build_runtime(Graph([load_automation(ir)]))
    rt.states.set_state("sensor.power", "50")
    # 首个事件没有 old_state（HA 首次上报）⇒ 前值未知 ⇒ fail-closed（⛔ 不拿本地 50 猜）
    assert rt.publish(_ha_event(None, "120")) == []


# ── R6：`for` 叠加（在位维持才触发）────────────────────────────────────

def test_r6_for_holds_until_duration_then_fires():
    ir = _ir({"type": "state", "entity_id": "sensor.power", "above": 100}, for_="5m")
    events = [
        {"entity_id": "sensor.power", "to": "120", "last_changed": "t1"},
        {"advance_s": 301},
    ]
    assert _count(ir, events, {"sensor.power": "50"}) == 1


def test_r6b_for_is_cancelled_when_state_falls_back():
    ir = _ir({"type": "state", "entity_id": "sensor.power", "above": 100}, for_="5m")
    events = [
        {"entity_id": "sensor.power", "to": "120", "last_changed": "t1"},
        {"advance_s": 120},
        {"entity_id": "sensor.power", "to": "40", "last_changed": "t2"},
        {"advance_s": 400},
    ]
    assert _count(ir, events, {"sensor.power": "50"}) == 0


def test_r6c_for_keeps_timing_while_still_above():
    """跨过之后同实体再上报（值仍在上方）⛔ 不许把 `for` 计时撤掉。"""
    ir = _ir({"type": "state", "entity_id": "sensor.power", "above": 100}, for_="5m")
    events = [
        {"entity_id": "sensor.power", "to": "120", "last_changed": "t1"},
        {"advance_s": 60},
        {"entity_id": "sensor.power", "to": "150", "last_changed": "t2"},
        {"advance_s": 250},
    ]
    assert _count(ir, events, {"sensor.power": "50"}) == 1


# ── R7：group-and 里的阈值子条件按在位判 ───────────────────────────────

def test_r7_group_and_threshold_subcondition_is_level():
    ir = _ir({
        "type": "group",
        "op": "and",
        "sources": [
            {"type": "state", "entity_id": "sensor.power", "above": 100},
            {"type": "state", "entity_id": "binary_sensor.door", "to": "off"},
        ],
    })
    events = [
        {"entity_id": "sensor.power", "to": "120", "last_changed": "t1"},
        {"entity_id": "binary_sensor.door", "to": "off", "last_changed": "t2"},
    ]
    out = simulate_track("fake", ir, seed={"sensor.power": "50", "binary_sensor.door": "on"},
                         events=events)
    assert len(out["instances"]) >= 1


# ── R8：双轨同结论 ─────────────────────────────────────────────────────

def test_r8_fake_and_hifi_tracks_agree():
    ir = _ir({"type": "state", "entity_id": "sensor.power", "above": 100})
    events = [
        {"entity_id": "sensor.power", "to": "120", "last_changed": "t1"},
        {"entity_id": "sensor.power", "to": "130", "last_changed": "t2"},
    ]
    seed = {"sensor.power": "50"}
    fake = _count(ir, events, seed, "fake")
    hifi = _count(ir, events, seed, "hifi")
    assert fake == hifi == 1, (fake, hifi)

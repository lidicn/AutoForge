# -*- coding: utf-8 -*-
"""判据 · AF-859 · announce 播报插值（动态播报桥第三期）· 2026-12-16。

卡面：`docs/任务卡_AF859_announce插值动态播报桥_20261216.md`（基线 v1.30.29=`e1d76b7`）。

N1 要点（卡面）：`pass.announce`（及 do 的 announce）与 AF-841 的 ask.prompt **共用同一套
词表与解析器**（`af_interp`，⛔ 不造第二套），词表扩到三形状：

- `{{vars.<名>[.点路径]}}` —— AF-841 原样；
- `{{entity.<entity_id>}}` —— 实体**现值**（执行器＝状态快照，fail-closed：未知实体
  `UnknownEntity` ⇒ 降级；`unknown`/`unavailable`/空串按取不到）；
- `{{days:vars.<名>}}` —— 「距今几天」＝ AF-848 `time_diff(now(), vars.<名>)` 的整天数
  （形状裁决：卡面给的 `{{days:vars.…}}` / `{{expr:...}}` 二选一，**选 days: 闭形状**，
  ⛔ 不开自由表达式口子）。

降级语义与 AF-841 完全一致：解析不了的占位符 **⛔ 原样出声**——整段回退
（fallback ／抹占位符念剩余静态文本），沿 SET_VALUE_TEMPLATE_LITERAL 的留痕纪律
（`ASK_INTERP_DEGRADED` 实例 trace＋logger，原 ref 文本在 detail 里）。

三面同语义：build 校验（`af_scanner`，entity 只锁形状、vars/days 走前序声明闸）／
sim 渲染（`af_vhass.harness` 也走 `build_runtime`）／watch 真机——三面同一个
`af_executor._interp_text`。全部离线。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from autoforge import af_interp
from autoforge.af_ir import Graph, load_automation
from autoforge.af_mcp import dispatch
from autoforge.af_runtime import build_runtime
from autoforge.af_store import GraphStore
from autoforge.af_time import VirtualTimeSource

QA = {"subject": "qa", "scopes": ["read", "write"]}

#: 出发时刻 T0；判据里「离家 2 天」＝ T0 + 2 天的钟再触发回家腿。
T0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
T2D = T0 + timedelta(days=2)

ANNOUNCE_FULL = (
    "离家 {{days:vars.away_since}} 天了，欢迎回家。"
    "室内 {{entity.sensor.temp}} 度，湿度百分之 {{entity.sensor.hum}}。"
)


def _ir(*, announce: str) -> dict:
    """离家腿（t1→set 记 now→p1）＋ 回家腿（t2→p2 播报）。

    away_since 是 **persist 变量**（AF-746）：离家腿写盘，重启后的回家腿读回——
    「离开时记、回来时算」的真实场景就是跨 Runtime 的。
    """
    return {
        "ir_version": "0.2.1", "id": "af859_t", "name": "AF859 插值", "version": 1,
        "mode": "single", "cooldown": 0,
        "vars": {"away_since": {"type": "string", "persist": True}},
        "nodes": [
            {"id": "t1", "kind": "on", "name": "离家",
             "trigger": {"type": "state", "entity_id": "switch.lamp", "to": "on"}},
            {"id": "s1", "kind": "set", "name": "记离家时刻",
             "var": "away_since", "value": {"fn": "now"}},
            {"id": "p1", "kind": "pass", "name": "结束"},
            {"id": "t2", "kind": "on", "name": "回家",
             "trigger": {"type": "state", "entity_id": "binary_sensor.door", "to": "on"}},
            {"id": "p2", "kind": "pass", "name": "播报",
             "emit": {"event": "af859_done", "data": {}},
             "announce": announce},
        ],
        "edges": [
            {"from": "t1", "to": "s1", "kind": "then"},
            {"from": "s1", "to": "p1", "kind": "then"},
            {"from": "t2", "to": "p2", "kind": "then"},
            {"from": "p2", "to": "p1", "kind": "then"},
        ],
    }


def _rt(ir: dict, *, at: datetime = T0, store_root: str | None = None):
    clock = VirtualTimeSource(at)
    kwargs = {"clock": clock}
    if store_root is not None:
        kwargs["store_root"] = store_root
    return build_runtime(Graph([load_automation(ir)]), **kwargs)


def _fire(rt, entity: str) -> None:
    from autoforge.af_bus import BusEvent

    rt.publish(BusEvent.of(entity, "on"))


# ── E1 persist 天数插值：离开记 now（AF-848 operand），重启回来算「2 天」────────
def test_e1_persist_days_interpolates(tmp_path):
    ir = _ir(announce="离家 {{days:vars.away_since}} 天了，欢迎回家。")
    root = str(tmp_path)

    # 离开腿：T0 触发，set {"fn":"now"} 写入并落盘（persist）
    rt1 = _rt(ir, at=T0, store_root=root)
    rt1.states.set_state("switch.lamp", "on")
    _fire(rt1, "switch.lamp")
    facts = tmp_path / "af859_t.runtime.json"
    assert facts.is_file(), "persist 变量没落盘（AF-746 旁车缺失）"
    saved = json.loads(facts.read_text(encoding="utf-8"))["vars"]["away_since"]
    assert isinstance(saved, str) and "2026-12-14" in saved, f"now operand 应是 ISO 串：{saved!r}"

    # 回家腿：全新 Runtime（＝容器重启）＋ 快进 2 天的钟，触发 spawn 读回 persist
    rt2 = _rt(ir, at=T2D, store_root=root)
    rt2.states.set_state("binary_sensor.door", "on")
    spoken: list[str] = []
    rt2.executor.on_emit_speak = (
        lambda instance_id, text, room, entity_id: spoken.append(text)
    )
    _fire(rt2, "binary_sensor.door")

    assert spoken == ["离家 2 天了，欢迎回家。"], spoken
    assert "{{" not in spoken[0] and "None" not in spoken[0]


# ── E2 综合句：days ＋ 两个实体现值（卡面判据的原句形状）────────────────────
def test_e2_days_and_entity_values_one_sentence(tmp_path):
    ir = _ir(announce=ANNOUNCE_FULL)
    root = str(tmp_path)
    rt1 = _rt(ir, at=T0, store_root=root)
    rt1.states.set_state("switch.lamp", "on")
    _fire(rt1, "switch.lamp")

    rt2 = _rt(ir, at=T2D, store_root=root)
    rt2.states.set_state("binary_sensor.door", "on")
    rt2.states.set_state("sensor.temp", "26.5")
    rt2.states.set_state("sensor.hum", "82")
    spoken: list[str] = []
    rt2.executor.on_emit_speak = (
        lambda instance_id, text, room, entity_id: spoken.append(text)
    )
    _fire(rt2, "binary_sensor.door")

    assert spoken == ["离家 2 天了，欢迎回家。室内 26.5 度，湿度百分之 82。"], spoken


# ── E3 解析失败原样留痕 ⛔ 不出声：缺实体 ⇒ 抹占位符＋ASK_INTERP_DEGRADED ────
def test_e3_unresolvable_degrades_with_trace(tmp_path, caplog):
    ir = _ir(announce=ANNOUNCE_FULL)
    root = str(tmp_path)
    rt1 = _rt(ir, at=T0, store_root=root)
    rt1.states.set_state("switch.lamp", "on")
    _fire(rt1, "switch.lamp")

    rt2 = _rt(ir, at=T2D, store_root=root)
    rt2.states.set_state("binary_sensor.door", "on")
    # sensor.temp/hum 都没设过 ⇒ entity.* 取不到 ⇒ 整段降级
    spoken: list[str] = []
    rt2.executor.on_emit_speak = (
        lambda instance_id, text, room, entity_id: spoken.append(text)
    )
    with caplog.at_level("WARNING"):
        _fire(rt2, "binary_sensor.door")

    assert spoken == ["离家 天了，欢迎回家。室内 度，湿度百分之。"], spoken
    assert all("{{" not in t for t in spoken), "⛔ 不许把 {{...}} 原文念出去"
    assert any("ASK_INTERP_DEGRADED" in rec.message for rec in caplog.records), \
        "降级必须留痕（SET_VALUE_TEMPLATE_LITERAL 同款纪律）"
    inst = next(i for i in rt2.instances.all() if i.ctx.current_node or True)
    assert any("ASK_INTERP_DEGRADED" in str(note) for note in inst.ctx.trace or []), \
        "实例 trace 也要记（盘上可查为什么降级）"


# ── E3b days 的时间戳解析不出 ⇒ 同样降级（fail-closed，⛔ 不念 0）────────────
def test_e3b_bad_timestamp_degrades(tmp_path, caplog):
    ir = _ir(announce="离家 {{days:vars.away_since}} 天了。")
    root = str(tmp_path)
    rt1 = _rt(ir, at=T0, store_root=root)
    rt1.states.set_state("switch.lamp", "on")
    _fire(rt1, "switch.lamp")
    # 手改盘上值为垃圾（等价于持久层坏值场景 AF-746 J6）
    facts = tmp_path / "af859_t.runtime.json"
    data = json.loads(facts.read_text(encoding="utf-8"))
    data["vars"]["away_since"] = "not-a-time"
    facts.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    rt2 = _rt(ir, at=T2D, store_root=root)
    rt2.states.set_state("binary_sensor.door", "on")
    spoken: list[str] = []
    rt2.executor.on_emit_speak = (
        lambda instance_id, text, room, entity_id: spoken.append(text)
    )
    with caplog.at_level("WARNING"):
        _fire(rt2, "binary_sensor.door")

    assert spoken == ["离家 天了。"], spoken
    assert any("E_INTERP_UNRESOLVED" in rec.message for rec in caplog.records)


# ── E3c 实体死值 unknown/unavailable 按取不到处理（⛔ 念 unknown）───────────
@pytest.mark.parametrize("dead", ["unknown", "unavailable"])
def test_e3c_dead_entity_state_degrades(tmp_path, dead):
    ir = _ir(announce="室内 {{entity.sensor.temp}} 度。")
    rt = _rt(ir, at=T0)
    rt.states.set_state("sensor.temp", dead)
    rt.states.set_state("binary_sensor.door", "on")
    spoken: list[str] = []
    rt.executor.on_emit_speak = (
        lambda instance_id, text, room, entity_id: spoken.append(text)
    )
    _fire(rt, "binary_sensor.door")
    assert spoken == ["室内 度。"], spoken


# ── E4 build 红（三形状）───────────────────────────────────────────────────
def _build(ir: dict, store: GraphStore) -> dict:
    content, _ = dispatch("af_build", {"ir": ir}, store, QA)
    return json.loads(content[0]["text"])


def _codes(body: dict) -> list[str]:
    return [e["code"] for e in body.get("errors", [])]


@pytest.mark.parametrize(
    ("announce", "why"),
    [
        # 词表外形状：卡面给的 {{expr:...}} 被否——闭集词表 ⛔ 不开表达式口子
        ("{{expr:time_diff(now(),vars.away_since)}}", "表达式形状不在词表"),
        ("{{entity.1BAD ID}}", "entity_id 形状不合法（大写/空格/缺点）"),
        ("{{days:vars.nope}}", "days 引用未声明变量，同走前序声明闸"),
        ("{{days:vars.away_since}}", "sanity：合法 days 不 build 红"),
    ],
)
def test_e4_build_faces(announce, why, tmp_path):
    ir = _ir(announce=announce)
    body = _build(ir, GraphStore(str(tmp_path)))
    if why.startswith("sanity"):
        assert body["ok"] is True, f"{why}：{body.get('errors')}"
    else:
        assert body["ok"] is False, f"{why} 必须 build 红"
        assert "UNDECLARED_VAR" in _codes(body)


def test_e4b_entity_shape_passes_build(tmp_path):
    # entity. 是开放世界引用：build 只锁形状，存在性归运行期降级（E3 钉）
    ir = _ir(announce="室内 {{entity.sensor.temp}} 度。")
    body = _build(ir, GraphStore(str(tmp_path)))
    assert body["ok"] is True, body.get("errors")


# ── E5 AF-841 零回归：vars 插值原语义（解析器共用，行为不变）────────────────
def test_e5_af841_vars_semantics_unchanged():
    # 成功腿：点路径照常
    assert af_interp.render_template(
        "开了{{vars.hist.duration.active_human}}",
        {"hist": {"duration": {"active_human": "2 小时"}}},
    ) == "开了2 小时"
    # 取不到 ⇒ InterpError（E_INTERP_UNRESOLVED），由调用方降级——AF-841 原契约
    with pytest.raises(af_interp.InterpError) as ei:
        af_interp.render_template("{{vars.hist.x}}", {})
    assert ei.value.code == "E_INTERP_UNRESOLVED"
    # 新形状不影响旧签名：entities/now 缺省时 entity./days. 取不到（fail-closed）
    with pytest.raises(af_interp.InterpError):
        af_interp.render_template("{{entity.sensor.x}}", {})


# ── E6 词表形状契约：parse_ref 三种 kind，白名单外抛 BAD_REF ─────────────────
def test_e6_parse_ref_kinds():
    assert af_interp.parse_ref("vars.a.b") == ("vars", "a", ("b",))
    assert af_interp.parse_ref("entity.sensor.temp") == ("entity", "sensor.temp", ())
    assert af_interp.parse_ref("days:vars.away_since") == ("days", "away_since", ())
    for bad in ("expr:1+1", "context.trigger_time", "vars.", "entity.nopoint", "days:x"):
        with pytest.raises(af_interp.InterpError) as ei:
            af_interp.parse_ref(bad)
        assert ei.value.code == "E_INTERP_BAD_REF", bad

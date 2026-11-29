# -*- coding: utf-8 -*-
"""判据 · AF-838：订单步 entity_id 数组形状（notify.send_message 真面）· 2026-11-30。

卡面（AF-837 正向冒烟当场抓出）：`notify.send_message` 的 HA 真面 payload 是
`entity_id` **数组**（HA 录库 324 次成功调用全此形状）。订单路径两处按「字符串」
假设消费它 ⇒ 数组被 `str()` 化成 `['notify.x']` 伪实体：

1. `step_entity()` —— 白名单取数：`[entity] if entity else [...]` 把伪实体放进
   `live_allow`，IR 侧 `Node.target_entities()`（数组感知）解析出真实体
   `notify.x` 不在白名单 ⇒ `LIVE_ENTITY_NOT_WHITELISTED` 拒派；
2. grant scope `targets=[entity]` —— 伪实体进房判（room_of 查不到 ⇒ 空）。

修法（src 两文件）：
- `af_task_order.py`：`step_entity()` 数组取首元素（合成触发源需要一个实体）；
  新增 `step_target_entities()`＝完整目标集（与 IR 侧同语义）。
- `af_service.py`：白名单 `live_allow` 与 grant `targets` 都改取
  `step_target_entities()`；回执 `entity` 字段保留主实体（step_entity）。

全部离线（transport 桩），真机腿归 PM 窗。
"""

from __future__ import annotations

import json

import pytest

from autoforge import af_service as svc
from autoforge.af_audit import DEPLOY_AUDIT_FILE
from autoforge.af_grant import GrantStore
from autoforge.af_service import ServiceError
from autoforge.af_store import GraphStore
from autoforge.af_task_order import (
    ORDER_FILE_REL,
    TaskOrderStore,
    build_step_ir,
    step_entity,
    step_target_entities,
)

HA_URL = "http://ha.test:8123"
ENTITY = "notify.xiaomi_cn_330794773_x08a_play_text_a_5_1"
ROOMS = {ENTITY: "书房", "notify.x08a": "书房"}


def _room_of(entity_id: str) -> str:
    return ROOMS.get(str(entity_id), "")


class _RecordingTransport:
    calls: list[tuple[str, dict]] = []

    def __call__(self, action, params):
        type(self).calls.append((str(action), dict(params or {})))
        from autoforge.af_adapters.base import CallResult
        return CallResult(success=True, data={"action": action}, error=None)

    def all_states(self):
        return {}

    def get_state(self, entity_id):
        return None


class _FakeRegistryTransport:
    """AF-835 运行时注册表桩：notify 域三服务在场（send_message 在册 ⇒ 放行派发）。"""

    def __init__(self, *a, **k):
        pass

    def list_services(self, timeout: float = 5.0):
        return {"notify": ["mobile_app_iphone", "notify", "send_message"]}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFORGE_LIVE_ENABLED", "1")
    monkeypatch.setenv("HA_LONG_LIVED_TOKEN", "srv-side-token")
    monkeypatch.setattr(svc, "HATransport", _FakeRegistryTransport)
    monkeypatch.setattr(svc, "LIVE_TRANSPORT_FACTORY", lambda ha_url, token: _RecordingTransport())
    monkeypatch.setattr(svc, "_grant_room_of", lambda store: _room_of)
    svc._HA_SERVICE_REGISTRY_CACHE.clear()
    store = GraphStore(str(tmp_path / "store"))
    gs = GrantStore(store.root / ".auth" / "grants.json")
    grant = gs.create(agent="agent-a", issued_by="owner", rooms=["书房"], action_risk="L1")
    yield {"store": store, "gs": gs, "grant": grant,
           "os": TaskOrderStore(store.root.joinpath(*ORDER_FILE_REL))}
    svc._HA_SERVICE_REGISTRY_CACHE.clear()


def _audit_rows(env):
    path = env["store"].root / DEPLOY_AUDIT_FILE
    if not path.is_file():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _create(env, steps):
    return svc.order_create(
        env["store"],
        steps=steps,
        agent="agent-a",
        output={"channels": ["mimo"], "text": "好了"},
        grant_id=env["grant"]["grant_id"],
        delay_s=0,
        caller="agent-a",
    )


def _step(action: str, params: dict) -> dict:
    return {"adapter": "ha", "action": action, "params": params}


# ── T1 目标集提取：数组语义与 IR 侧同源 ─────────────────────────────────
def test_t1_step_target_entities_array_shape():
    step = _step("notify.send_message", {"entity_id": [ENTITY, "notify.second"], "message": "hi"})
    assert step_target_entities(step) == [ENTITY, "notify.second"]
    # 单值形状不回归
    assert step_target_entities(_step("light.turn_on", {"entity_id": "light.lamp"})) == ["light.lamp"]
    # 无实体动作（script.turn_on 常见）⇒ 空集
    assert step_target_entities(_step("script.turn_on", {})) == []
    # 主实体：数组取首元素（触发源需要一个实体），单值原样，list 不再 str() 化
    assert step_entity(step) == ENTITY
    assert step_entity(_step("notify.send_message", {"entity_id": []})) == ""


def test_t1b_build_step_ir_trigger_uses_primary_entity():
    step = _step("notify.send_message", {"entity_id": [ENTITY], "message": "hi"})
    ir = build_step_ir(step, order_id="o_test", index=0)
    trigger_entity = ir["nodes"][0]["trigger"]["entity_id"]
    assert trigger_entity == ENTITY, trigger_entity
    # params 原样进 do 节点（数组不被抹平）
    assert ir["nodes"][1]["params"]["entity_id"] == [ENTITY]


# ── T2 端到端腿：send_message 数组建单 ⇒ 白名单过、真派发、终态 done ────
def test_t2_order_with_entity_array_dispatches_and_finishes_done(env):
    _RecordingTransport.calls.clear()
    rec = _create(env, [_step("notify.send_message",
                              {"entity_id": [ENTITY], "message": "hi"})])
    out = svc.order_tick(env["store"], now=rec["due_at"] + 1)
    assert out["results"][0]["status"] == "done", out["results"][0]
    action, params = _RecordingTransport.calls[0]
    assert action == "notify.send_message", _RecordingTransport.calls
    assert params.get("entity_id") == [ENTITY], params
    rows = [r for r in _audit_rows(env) if r["type"] == "TASK_ORDER_FINISHED"]
    assert rows and rows[0]["data"]["status"] == "done"
    # grant 恰计一次（执行尝试）
    fresh = env["gs"].get(env["grant"]["grant_id"])
    assert int(fresh["uses"]) == 1, fresh


# ── T3 数组多实体 ⇒ 白名单与 grant 全覆盖（缺一即拒，不许只看首元素）────
def test_t3_multi_entity_array_checked_as_whole(env):
    second = "notify.other_room"  # 故意不在 ROOMS（房判失败 ⇒ 越界拒）
    # 建单时的授权预检即拒（_order_check_grant 对全目标集房判——数组整体进 grant
    # targets 的实证：缺席实体被点名，不是只看首元素放行）
    with pytest.raises(ServiceError) as ei:
        _create(env, [_step("notify.send_message",
                            {"entity_id": [ENTITY, second], "message": "hi"})])
    msg = str(ei.value)
    assert "需要越界确认" in msg or "越界" in msg, msg
    assert "notify.other_room" in msg, msg


# ── T4 单值形状端到端回归：既有口径不漂 ─────────────────────────────────
def test_t4_single_value_shape_still_works(env):
    _RecordingTransport.calls.clear()
    rec = _create(env, [_step("notify.send_message",
                              {"entity_id": "notify.x08a", "message": "hi"})])
    out = svc.order_tick(env["store"], now=rec["due_at"] + 1)
    assert out["results"][0]["status"] == "done", out["results"][0]
    assert _RecordingTransport.calls[0][1].get("entity_id") == "notify.x08a"

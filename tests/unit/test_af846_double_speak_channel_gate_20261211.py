# -*- coding: utf-8 -*-
"""判据 · AF-846：订单双播报通道互斥（同一句话说两遍）· 2026-12-11。

卡面：`docs/任务卡_AF846_订单双播报通道_20261211.md`（基线 HEAD `df503b8`）。

根因（用户实拍 2026-12-11）：订单 steps 里已有设备原生朗读（HA `notify.*`／`tts.*`），
`output.channels` 又给了 `tts`（DB 合成后从音箱出声）——两条**独立**通道都打开，
客厅同一句话播两遍。DB 侧权威归因：每单 1 次合成、只选同房间一台、单环单播
⇒ **双响只出在订单面双通道**；自动播报路径（`inbox.speak` → DB 单通道）天然不双响，
⛔ 别去 DB 侧找第二遍。

判据钉死的三句话：
1. 一单**只准一条播报通道**：原生朗读步 ∧ output 通道含 `tts` ⇒ 入册即拒，
   码 `TASK_ORDER_DOUBLE_SPEAK_CHANNEL`、status 400、**不入册**；⛔ 不静默替用户删一条
   （删了＝悄悄改掉他要的播报方式，回执只报"都成功"，耳朵听到两遍）；
2. `output.channels` 缺省是 `tts`+`bark`（设计稿 §四.2-6b）⇒ **不写 output 也一样双响**，
   缺省通道同样命中（文案与「显式写 tts」分开：修法前者＝显式声明，后者＝去掉 tts）；
3. 只 steps（非朗读动作）／只 channels tts 各自照常建单——闸只吃「两者同时成立」。

全部离线：本闸在入册期，⛔ 一个字节都不出网、一步都不执行。
"""

from __future__ import annotations

import pytest

from autoforge import af_mcp
from autoforge import af_service as svc
from autoforge.af_grant import GrantStore
from autoforge.af_service import ServiceError
from autoforge.af_store import GraphStore
from autoforge.af_task_order import (
    ORDER_DOUBLE_SPEAK_CHANNEL,
    ORDER_FILE_REL,
    TaskOrderError,
    is_native_speak_action,
)

ROOMS = {"notify.x08a": "书房", "light.lamp": "主卧室"}


def _room_of(entity_id: str) -> str:
    return ROOMS.get(str(entity_id), "")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(svc, "_grant_room_of", lambda store: _room_of)
    store = GraphStore(str(tmp_path / "store"))
    gs = GrantStore(store.root / ".auth" / "grants.json")
    grant = gs.create(agent="agent-a", issued_by="owner",
                      rooms=["书房", "主卧室"], action_risk="L1")
    return {"store": store, "gs": gs, "grant": grant}


def _native_step(action: str = "notify.send_message",
                 entity: str = "notify.x08a") -> dict:
    """设备**自己念**的一步（HA 录库 324 次成功调用的真面形状，AF-837）。"""
    return {"adapter": "ha", "action": action,
            "params": {"entity_id": entity, "message": "水开了"}}


def _light_step() -> dict:
    return {"adapter": "ha", "action": "light.turn_on", "params": {"entity_id": "light.lamp"}}


def _create(env, *, steps, output=None):
    return svc.order_create(
        env["store"], steps=steps, agent="agent-a", output=output,
        grant_id=env["grant"]["grant_id"], delay_s=0, caller="agent-a",
    )


def _order_file(env):
    return env["store"].root.joinpath(*ORDER_FILE_REL)


def _reject(env, *, steps, output) -> str:
    """拒单腿的公共断言：码开头、400、**没入册**（⛔ 拒了还落盘）。"""
    with pytest.raises(ServiceError) as ei:
        _create(env, steps=steps, output=output)
    err = ei.value
    assert err.status == 400, (err.status, str(err))
    msg = str(err)
    assert msg.startswith(f"{ORDER_DOUBLE_SPEAK_CHANNEL}: "), msg
    assert not _order_file(env).exists(), "拒单不得入册（活动池应仍是空的）"
    return msg


# ── T1 只 steps（非朗读动作、不写 output）⇒ 照常建单，通道吃缺省 ──────────
def test_t1_steps_only_still_creates(env):
    rec = _create(env, steps=[_light_step()])
    assert rec["output"]["channels"] == ["tts", "bark"], rec["output"]
    assert any(o["order_id"] == rec["order_id"] for o in _list_orders(env))


# ── T2 只 channels tts（没有朗读步）⇒ 照常建单 ────────────────────────────
def test_t2_tts_channel_only_still_creates(env):
    rec = _create(env, steps=[_light_step()], output={"channels": ["tts"], "text": "好了"})
    assert rec["output"]["channels"] == ["tts"], rec["output"]
    assert rec["output"]["kind"] == "control"


# ── T3 双通道（显式 tts ＋ notify.send_message 步）⇒ 红 ───────────────────
def test_t3_explicit_tts_plus_native_step_rejected(env):
    msg = _reject(env, steps=[_native_step()], output={"channels": ["tts"], "text": "水开了"})
    # 判据到字面：码＋点名第几步＋"播两遍"＋"二选一"＋两条修法
    assert "第 1 步 notify.send_message → notify.x08a" in msg, msg
    assert "播两遍" in msg and "二选一" in msg, msg
    assert "`tts`" in msg and "steps" in msg, msg


# ── T4 缺省通道（不写 output）＋ 朗读步 ⇒ 一样红（缺省就是 tts+bark）────────
def test_t4_default_channels_plus_native_step_rejected(env):
    msg = _reject(env, steps=[_native_step()], output=None)
    assert "没写 channels" in msg and "缺省通道是" in msg, msg
    assert "播两遍" in msg, msg


# ── T5 二选一的合法形态：朗读步 ＋ 不含 tts 的 channels ⇒ 建单 ────────────
def test_t5_native_step_with_mimo_only_creates(env):
    rec = _create(env, steps=[_native_step()], output={"channels": ["mimo"], "text": "水开了"})
    assert rec["output"]["channels"] == ["mimo"], rec["output"]
    assert rec["steps"][0]["action"] == "notify.send_message"


# ── T6 多点名：多步里第 2 步是朗读步，文案必须指到第 2 步 ──────────────────
def test_t6_mixed_steps_name_the_speaking_step(env):
    msg = _reject(env, steps=[_light_step(), _native_step()],
                  output={"channels": ["tts", "mimo"], "text": "好了"})
    assert "第 2 步 notify.send_message" in msg, msg
    assert "第 1 步" not in msg, msg


# ── T7 MCP 工具面同一真源：af_order create 也拒（⛔ 工具层第二份判定）──────
def test_t7_mcp_af_order_create_rejects_same_code(env):
    with pytest.raises(ServiceError) as ei:
        af_mcp._t_order(  # noqa: SLF001 —— 工具层入口就是被测面
            env["store"],
            {"action": "create", "steps": [_native_step()],
             "grant_id": env["grant"]["grant_id"], "delay_s": 0,
             "output": {"channels": ["tts"], "text": "水开了"}},
            {"subject": "agent-a"},
        )
    assert str(ei.value).startswith(f"{ORDER_DOUBLE_SPEAK_CHANNEL}: "), str(ei.value)
    assert not _order_file(env).exists()


# ── T8 词表边界：tts.* 也算原生朗读；persistent_notification 只挂 UI 不算 ──
def test_t8_native_speak_vocabulary_edges(env):
    assert is_native_speak_action("tts.speak") is True
    assert is_native_speak_action("notify.send_message") is True
    assert is_native_speak_action("notify.mobile_app_iphone") is True
    assert is_native_speak_action("notify.persistent_notification") is False
    assert is_native_speak_action("light.turn_on") is False
    # tts.speak 单步也拦（同域不同服务名，⛔ 只认 notify.send_message 一处）
    _reject(env, steps=[_native_step("tts.speak", "tts.living_room")],
            output={"channels": ["tts"], "text": "水开了"})
    # persistent_notification 不发声 ⇒ 与 tts 通道并存不算双响
    rec = _create(env, steps=[_native_step("notify.persistent_notification", "notify.x08a")],
                  output={"channels": ["tts"], "text": "好了"})
    assert rec["output"]["channels"] == ["tts"]


# ── T9 真源在 store 层：绕过 svc 直接入册同样拒（⛔ 单入口才安全）──────────
def test_t9_store_layer_gate_is_the_same_truth(env):
    from autoforge.af_task_order import TaskOrderStore
    store = TaskOrderStore(_order_file(env))
    with pytest.raises(TaskOrderError) as ei:
        store.create(agent="agent-a", steps=[_native_step()], output={"channels": ["tts"]},
                     grant_id=env["grant"]["grant_id"], delay_s=0)
    assert ei.value.code == ORDER_DOUBLE_SPEAK_CHANNEL, ei.value.code
    assert ei.value.status == 400
    assert not _order_file(env).exists()


def _list_orders(env) -> list[dict]:
    return svc.order_list(env["store"], caller="agent-a")["items"]

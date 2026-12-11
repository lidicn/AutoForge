# -*- coding: utf-8 -*-
"""判据 · AF-847 ③：任务单 `output.device` 没有承接腿（2026-12-12）。

**现场**：用户写"七点让**凯文知识小课堂**播一段"，意图落到任务单 `output` 上只认
`{channels,room,text,kind}`——`device`／`device_id` 被 `output_block` 的未知键闸**当场拒**
（`TASK_ORDER_BAD_SHAPE`），或（绕过闸时）被静默丢在盘外。于是"点名哪台设备出声"这件事
从建单那一刻就不存在，播报永远落到 room 默认设备上。

**修法（AF 只做搬砖，⛔ 不抢 DB 的解析活）**：
- `output_block` 收 `device`（别名 `device_id`，两别名冲突即拒；空＝不点名）并落进单子；
- `publish_speak(device=…)` 原样带过线缆（空串**不上**载荷——`"device": ""` 会被 DB 当成
  点了台无名设备）；`af_service._deliver_order_output` 透传；
- 回执 `device_passthrough`：AF 在单向 MQTT 腿上看不到 DB 解析结果 ⇒ 未回执前恒 `pending`；
  DB 若回 `outcome=rejected`＋码（`DEVICE_UNRESOLVED`/`DEVICE_AMBIGUOUS`）就**如实上浮**成
  `failed`（⛔ 不许因为 publish 成功就记 sent）。

判据：
- E1 `output_block`：`device` 归一（strip）；`device_id` 别名等价；冲突/超长 ⇒ 拒
- E2 `publish_speak` 载荷：点了名才带 `device` 键；不点名时**没有**这个键
- E3 交付回执：点名 ⇒ `device_passthrough="pending"` 且桥收到名字；不点名 ⇒ `unspecified`
  且桥**连关键字都没收到**（老桥/替身没有 device 形参，⛔ 不许被空串撞成 TypeError）
- E4 DB 拒点名的回执如实上浮：`status=failed`＋`error=DEVICE_UNRESOLVED`，bark 兜底显式不可用
- E5 单子落盘带 device（`/api/orders` 读面能看到用户点的是哪台）
"""

from __future__ import annotations

import pytest

from autoforge import af_service
from autoforge.af_task_order import (
    OUTPUT_DEVICE_MAX_CHARS,
    TaskOrderError,
    TaskOrderStore,
    output_block,
)

GRANT = "g-1"


# ── E1 output_block 归一 ────────────────────────────────────────────
def test_e1a_device_is_normalized():
    block = output_block({"channels": ["mimo"], "device": "  凯文知识小课堂 "})
    assert block["device"] == "凯文知识小课堂"


def test_e1b_device_id_alias_is_accepted():
    assert output_block({"channels": ["mimo"], "device_id": "客厅音箱"})["device"] == "客厅音箱"


def test_e1c_both_aliases_must_agree():
    with pytest.raises(TaskOrderError) as err:
        output_block({"channels": ["mimo"], "device": "客厅音箱", "device_id": "书房音箱"})
    assert err.value.code == "TASK_ORDER_BAD_SHAPE"
    assert "别名" in str(err.value)


def test_e1d_device_is_optional():
    assert output_block({"channels": ["mimo"]})["device"] == ""


def test_e1e_overlong_device_is_rejected():
    with pytest.raises(TaskOrderError) as err:
        output_block({"channels": ["mimo"], "device": "台" * (OUTPUT_DEVICE_MAX_CHARS + 1)})
    assert err.value.code == "TASK_ORDER_BAD_SHAPE"
    assert "output.text" in str(err.value), "报错要指路：要说的话写 output.text"


# ── E2 publish_speak 载荷 ───────────────────────────────────────────
def _bridge(monkeypatch):
    import autoforge.af_mqtt_bridge as mb

    captured: dict = {}

    def _fake_publish(client, topic, payload, *, qos=None, retain=False):
        captured.update(topic=topic, payload=payload)
        return type("R", (), {"rc": 0, "is_published": lambda self: True})()

    bridge = object.__new__(mb.AfMqttBridge)
    bridge.client = object()
    bridge.published = []
    bridge.counts = {"publish_errors": 0}
    bridge.degraded = set()
    monkeypatch.setattr(mb._mqtt, "publish", _fake_publish)
    return bridge, captured


def test_e2a_device_rides_the_wire(monkeypatch):
    bridge, captured = _bridge(monkeypatch)
    bridge.publish_speak(trace_id="t1", text="该喝水了", room="客厅", device="凯文知识小课堂")
    assert captured["payload"]["device"] == "凯文知识小课堂"
    assert captured["topic"].endswith("speak")


def test_e2b_no_device_no_key(monkeypatch):
    bridge, captured = _bridge(monkeypatch)
    bridge.publish_speak(trace_id="t2", text="该喝水了", room="客厅")
    assert "device" not in captured["payload"], \
        "空 device 不许上线缆（DB 会当成点了台无名设备）"


# ── E3 交付回执 ─────────────────────────────────────────────────────
class _RecordingBridge:
    def __init__(self, *, reply=None):
        self.calls: list[dict] = []
        self._reply = reply if reply is not None else {"published": True, "trace_id": "x"}

    def publish_speak(self, **kwargs):
        self.calls.append(kwargs)
        return self._reply


def _order(channels, **output):
    return {"order_id": "o1", "output": {"channels": list(channels), **output},
            "steps": [{"action": "x"}]}


@pytest.fixture()
def installed(monkeypatch):
    def _install(bridge):
        import autoforge.af_mqtt_bridge as mb

        monkeypatch.setattr(mb, "current_bridge", lambda: bridge, raising=False)
        return bridge

    return _install


def test_e3a_named_device_is_forwarded_and_pending(installed):
    bridge = installed(_RecordingBridge())
    out = af_service._deliver_order_output(None, _order(["tts"], device="凯文知识小课堂"))
    tts = next(e for e in out if e["channel"] == "tts")
    assert tts["device"] == "凯文知识小课堂"
    assert tts["device_passthrough"] == "pending", \
        "单向 MQTT 腿上看不到 DB 解析结果 ⇒ 只能是 pending，⛔ 不许自称已点名"
    assert bridge.calls[0]["device"] == "凯文知识小课堂"


def test_e3b_unnamed_device_keeps_old_call_shape(installed):
    bridge = installed(_RecordingBridge())
    out = af_service._deliver_order_output(None, _order(["tts"]))
    tts = next(e for e in out if e["channel"] == "tts")
    assert tts["device"] == ""
    assert tts["device_passthrough"] == "unspecified"
    assert "device" not in bridge.calls[0], "不点名就别传 device 关键字（老桥没有这个形参）"


# ── E4 DB 拒绝如实上浮 ─────────────────────────────────────────────
def test_e4_device_rejection_is_not_swallowed(installed):
    installed(_RecordingBridge(reply={"published": True, "outcome": "rejected",
                                      "code": "DEVICE_UNRESOLVED", "trace_id": "x"}))
    out = af_service._deliver_order_output(None, _order(["tts", "bark"], device="不存在的音箱"))
    tts = next(e for e in out if e["channel"] == "tts")
    assert tts["status"] == "failed", "publish 成功但 DB 拒了这台设备 ⇒ ⛔ 不许记 sent"
    assert tts["error"] == "DEVICE_UNRESOLVED", "拒因码必须原样上浮，⛔ 不许吞"
    assert tts["device_passthrough"] == "rejected:DEVICE_UNRESOLVED"
    assert any(e.get("status") == "fallback_unavailable" for e in out), \
        "TTS 失败时 bark 兜底必须显式说'未接线'"


def test_e4b_accepted_outcome_is_recorded(installed):
    installed(_RecordingBridge(reply={"published": True, "outcome": "accepted"}))
    tts = next(e for e in af_service._deliver_order_output(None, _order(["tts"], device="客厅音箱"))
               if e["channel"] == "tts")
    assert tts["status"] == "sent"
    assert tts["device_passthrough"] == "accepted"


# ── E5 落盘 ────────────────────────────────────────────────────────
def test_e5_store_persists_device(tmp_path):
    store = TaskOrderStore(tmp_path / "store")
    rec = store.create(agent="a", steps=[{"adapter": "ha", "action": "x"}],
                       output={"channels": ["mimo"], "device": "凯文知识小课堂"},
                       grant_id=GRANT, delay_s=60)
    assert rec["output"]["device"] == "凯文知识小课堂"
    again = store.get(rec["order_id"])
    assert again["output"]["device"] == "凯文知识小课堂", "读面（/api/orders）必须看得到点名设备"

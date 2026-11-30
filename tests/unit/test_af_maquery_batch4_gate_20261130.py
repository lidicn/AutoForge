# -*- coding: utf-8 -*-
"""判据 · AF 扩面批四：`af_ma_query` 白名单 12→14（+get_device_usage / list_members）· 2026-11-30。

卡面：`docs/任务卡_AF扩面批4_maquery白名单加2_20261130.md`（基线 v1.30.26=`0a2f111`）。

口径（AF-PM 卡面）：
- `MA_ACTIONS` +2（全只读）⇒ `af_ma_query` 白名单**派生** 12→14（⛔ 不手抄第二份）；
- `_REQUIRED_PARAMS`：两枚均无必填——`get_device_usage {}` 由 MA 自己报「没有定位到任何设备」，
  AF ⛔ 前置硬拒（原样透传）；
- `_REQUIRED_KEYS`：list_members→`members`；get_device_usage→`device_count`/`total_on_seconds`/`devices`
  （⛔ 不含恒在的 `ok`——放进「至少一键在」会让判据永真，与批三同一条纪律）；
- 房间语义：两枚全进 `MA_UNBOUNDED_ACTIONS`（`get_device_usage.room` 是定位提示不是范围边界）；
- 新鲜度：两枚归 `_STATS_READS` 同族（实摸无 `as_of`，`absent_is_stale=False`，3600s）；
- ⛔ 写向不动、⛔ `af_get_entity_history` 不动、⛔ MCP 工具枚数 41 不动、⛔ 不动 MA 仓。

全部离线：`_tools_call` 桩（⛔ 不出网）；grant 腿用既有 `GrantStore.check` 真判。
"""

from __future__ import annotations

import datetime as _dt

import pytest

from autoforge.af_adapters.base import AdapterError
from autoforge.af_adapters.ma import (
    MA_ACTIONS,
    MA_CATALOG_ONLY_ACTIONS,
    MA_ROOM_PARAMS,
    MA_UNBOUNDED_ACTIONS,
    WRITE_ACTIONS,
    _REQUIRED_KEYS,
    _REQUIRED_PARAMS,
    _STATS_READS,
    FRESHNESS_BY_READ,
    MaAdapter,
)
from autoforge.af_grant import (
    ALL_ROOMS,
    GRANT_ADAPTER_EXCLUDED,
    GrantStore,
)
from autoforge.af_mcp import _MA_READ_ACTIONS, TOOLS

BATCH4 = ("get_device_usage", "list_members")
#: 批三收口时的只读 12 枚——本批只加不删。
BASELINE_READ = frozenset({
    "route_question", "list_analysis_templates", "export_insight", "run_analysis_template",
    "get_automation_context", "get_automation_opportunities", "get_member_habits",
    "get_data_coverage", "get_data_quality", "get_behavior_prediction",
    "list_candidate_rules", "audit_rule_recall",
})

#: 卡面 §〇 实摸返回形状（原样摘录做桩；`as_of` 不在此列——实摸载荷无此字段）。
PAYLOADS = {
    "list_members": {
        "ok": True,
        "members": [{
            "id": "fb62c2f0-0000-4000-8000-000000000001",
            "name": "lidicn",
            "rooms": ["书房", "主卧室"],
            "devices": ["light.x"],
            "tags": [{"label": "早起", "category": "habit", "confidence": 0.8}],
            "updated_at": "2026-11-29T22:10:00+08:00",
        }],
        "total": 1,
    },
    "get_device_usage": {
        "ok": True,
        "window": {"days": 7, "start": "2026-11-23T00:00:00+08:00",
                   "end": "2026-11-30T00:00:00+08:00"},
        "device_count": 2,
        "total_on_seconds": 3600,
        "total_on_human": "1 小时",
        "devices": [{
            "entity_id": "light.x", "name": "吸顶灯", "sessions": 3,
            "duty_cycle": 0.2, "by_day_seconds": {"2026-11-29": 1200}, "timeline": [],
        }],
    },
}


def _adapter(monkeypatch, parsed=None, *, seen=None):
    """真 MaAdapter（端点/凭据齐），只桩传输层 `_tools_call`（⛔ 不出网）。"""
    ad = MaAdapter(endpoint="http://ma.test:8080/mcp", token="t", dry_run=False)

    def fake_tools_call(endpoint, host, token, name, arguments):
        if seen is not None:
            seen.append((name, dict(arguments)))
        if parsed is not None:
            return parsed
        return PAYLOADS[name]

    monkeypatch.setattr(MaAdapter, "_tools_call", lambda self, *a, **k: fake_tools_call(*a, **k))
    return ad


def _room_of(entity_id: str) -> str:
    return {"light.lamp": "主卧室"}.get(str(entity_id), "")


@pytest.fixture()
def gs(tmp_path) -> GrantStore:
    return GrantStore(tmp_path / ".auth" / "grants.json")


def _grant(gs, **kw):
    params = dict(agent="agent-a", issued_by="owner", rooms=["主卧室"])
    params.update(kw)
    return gs.create(**params)


def _check(gs, grant, actions):
    return gs.check(grant, agent="agent-a", actions=actions, targets=(), room_of=_room_of)


# ── T1 白名单 12→14（派生真源）＋既有 12 枚回归＋写向不漂 ────────────────
def test_t1_read_whitelist_is_14_and_old_twelve_kept():
    assert len(_MA_READ_ACTIONS) == 14
    assert BASELINE_READ <= _MA_READ_ACTIONS
    assert set(BATCH4) <= _MA_READ_ACTIONS
    assert "report_automation_outcome" not in _MA_READ_ACTIONS
    assert len(MA_ACTIONS) == 15  # 14 只读＋1 写
    assert WRITE_ACTIONS == frozenset({"report_automation_outcome"})
    # 白名单是派生真源，不是第二份字面量
    assert _MA_READ_ACTIONS == frozenset(k for k in MA_ACTIONS if k not in WRITE_ACTIONS)
    # MCP 工具枚数不动（41）
    assert len(TOOLS) == 41


# ── T2 两正例：§〇 实摸形状 ⇒ success＋核心键在 data ────────────────────
PARAMS = {
    "get_device_usage": {"room": "主卧室"},
    "list_members": {},
}


@pytest.mark.parametrize("name", BATCH4)
def test_t2_positive_mocked_real_shape(monkeypatch, name):
    ad = _adapter(monkeypatch)
    result = ad.call(name, PARAMS[name])
    assert result.success is True, result.error
    for key in _REQUIRED_KEYS[name]:
        assert key in result.data, f"{name} 的 data 缺 {key}：{sorted(result.data)}"


# ── T3 负控：未知 action 拒＋写向工具面拒 ──────────────────────────────
def test_t3_unknown_action_rejected(monkeypatch):
    ad = _adapter(monkeypatch)
    with pytest.raises(AdapterError):
        ad.call("nope_not_a_ma_action", {})


def test_t3b_write_action_not_on_tool_face(tmp_path):
    from autoforge.af_mcp import _t_ma_query
    from autoforge.af_service import ServiceError
    from autoforge.af_store import GraphStore

    with pytest.raises(ServiceError):
        _t_ma_query(GraphStore(str(tmp_path / "s")), {"action": "report_automation_outcome"})


# ── T4 负控：形状塌（只有 ok）⇒ AdapterError ⛔ 不许读空冒充成功 ─────────
@pytest.mark.parametrize("name", BATCH4)
def test_t4_empty_shape_is_rejected(monkeypatch, name):
    ad = _adapter(monkeypatch, parsed={"ok": True})
    with pytest.raises(AdapterError) as ei:
        ad.call(name, {})
    assert "ADM_ERR_PAYLOAD_INVALID" in str(ei.value)


# ── T5 参数名单：两枚均无必填；名单外的键拒（list_members 是空名单）────
def test_t5_no_required_params_for_both():
    for name in BATCH4:
        assert name not in _REQUIRED_PARAMS, f"{name} 不该有 AF 侧必填参数（卡面：不前置硬拒）"


def test_t5b_list_members_rejects_any_param(monkeypatch, seen):
    ad = _adapter(monkeypatch, seen=seen)
    result = ad.call("list_members", {"days": 7})
    assert result.success is False
    assert result.data.get("code") == "ADM_ERR_PAYLOAD_INVALID"
    assert "days" in str(result.error)


def test_t5c_device_usage_rejects_undeclared_param(monkeypatch):
    ad = _adapter(monkeypatch)
    result = ad.call("get_device_usage", {"member_id": "m1"})
    assert result.success is False
    assert result.data.get("code") == "ADM_ERR_PAYLOAD_INVALID"
    assert "member_id" in str(result.error)


# ── T6 空参 get_device_usage 原样透传腿（AF ⛔ 不前置硬拒）──────────────
def test_t6_empty_params_pass_through_to_ma(monkeypatch, seen):
    """`get_device_usage {}` 必须真的到 MA（MA 自己回「没有定位到任何设备」）。"""
    ad = _adapter(monkeypatch, parsed={
        "ok": False,
        "error": {"code": "INTERNAL", "message": "没有定位到任何设备",
                  "hint": "建议传 entity_id/room/category/query"},
    }, seen=seen)
    result = ad.call("get_device_usage", {})
    assert seen and seen[0] == ("get_device_usage", {}), f"没透传到 MA：{seen}"
    # MA 明确答"没成"＝可兜底的业务结果（⛔ 不是形状塌、⛔ 不是 AF 的必填拒）
    assert result.success is False
    assert result.data.get("code") == "ADM_ERR_INTERNAL"
    assert "没有定位到任何设备" in str(result.error)


# ── T7 IR 链房间语义：两枚 unbounded ⇒ 无 all grant 硬拒 ────────────────
def test_t7_unbounded_without_all_hard_denied(gs):
    rec = _grant(gs, adapters=["ma"])
    for name in BATCH4:
        check = _check(gs, rec, [("ma", name, {})])
        assert check.code == GRANT_ADAPTER_EXCLUDED, name
        assert check.hard_denied is True, name


def test_t7b_unbounded_with_all_passes(gs):
    rec = _grant(gs, adapters=["ma"], rooms=[ALL_ROOMS])
    for name in BATCH4:
        check = _check(gs, rec, [("ma", name, {})])
        assert check.ok is True, (name, [d for d in check.denied])


def test_t7c_device_usage_room_does_not_soften_grant(gs):
    """room 是定位提示、不是范围边界 ⇒ 传 room 仍要求 grant 含 all（⛔ 不软化）。"""
    rec = _grant(gs, adapters=["ma"])
    for params in ({"room": "主卧室"}, {"room": "主卧室", "query": "吸顶灯"}, {}):
        check = _check(gs, rec, [("ma", "get_device_usage", params)])
        assert check.code == GRANT_ADAPTER_EXCLUDED, params
        assert check.hard_denied is True, params


def test_t7d_three_sets_cover_and_disjoint():
    rooms = set(MA_ROOM_PARAMS)
    unbounded = set(MA_UNBOUNDED_ACTIONS)
    catalog = set(MA_CATALOG_ONLY_ACTIONS)
    assert rooms | unbounded | catalog == set(MA_ACTIONS)
    assert rooms & unbounded == set()
    assert rooms & catalog == set()
    assert unbounded & catalog == set()
    assert set(BATCH4) <= unbounded
    # 批三的五枚不许掉出 unbounded（本批只加不删）
    assert {"get_data_coverage", "get_data_quality", "get_behavior_prediction",
            "list_candidate_rules", "audit_rule_recall"} <= unbounded


# ── T8 新鲜度闸：两枚 3600s＋absent 语义（as_of 缺失不判陈旧）──────────
def test_t8_stats_reads_have_3600s_window():
    for name in BATCH4:
        assert FRESHNESS_BY_READ.get(name) == 3600.0, name
        assert name in _STATS_READS


@pytest.mark.parametrize("name", BATCH4)
def test_t8b_payload_without_as_of_is_absent_not_stale(monkeypatch, name):
    ad = _adapter(monkeypatch)  # PAYLOADS 无 as_of
    result = ad.call(name, {})
    assert result.success is True
    fresh = result.data["freshness"]
    assert fresh["stale"] is False and fresh["reason"] == "as_of_absent"
    assert result.data.get("degraded") is not True


def test_t8c_payload_with_old_as_of_is_stale(monkeypatch):
    old = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=2)).isoformat()
    parsed = dict(PAYLOADS["get_device_usage"], as_of=old)
    ad = _adapter(monkeypatch, parsed=parsed)
    result = ad.call("get_device_usage", {"room": "主卧室"})
    assert result.success is True
    fresh = result.data["freshness"]
    assert fresh["stale"] is True and fresh["reason"] == "stale"
    assert result.data.get("degraded") is True


def test_t8d_facade_reads_still_require_as_of():
    """既有三枚门面不漂：无 as_of 仍判陈旧（与批三同一条演进钉）。"""
    from autoforge.af_adapters.ma import assess_freshness
    moment = _dt.datetime.now(_dt.timezone.utc)
    out = assess_freshness("get_automation_context", {"behavior_state": {}}, now=moment)
    assert out["stale"] is True and out["reason"] == "as_of_unreadable"


# ── T9 工具面描述与白名单同源（描述文案不许漏两枚）─────────────────────
def test_t9_tool_description_lists_both_actions():
    from autoforge.af_mcp import TOOLS
    desc = next(row[1] for row in TOOLS if row[0] == "af_ma_query")
    props = next(row[2] for row in TOOLS if row[0] == "af_ma_query")
    action_desc = props["properties"]["action"]["description"]
    for name in BATCH4:
        assert name in desc, f"af_ma_query 描述缺 {name}"
        assert name in action_desc, f"af_ma_query.action 描述缺 {name}"


@pytest.fixture()
def seen():
    return []
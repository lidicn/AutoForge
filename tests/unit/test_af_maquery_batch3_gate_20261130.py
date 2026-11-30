# -*- coding: utf-8 -*-
"""判据 · AF 扩面批三：`af_ma_query` 白名单 +5 ＋ ma 适配器读面全量对齐 · 2026-11-30。

卡面：`docs/任务卡_AF扩面批3_maquery白名单加5_20261130.md`（基线 v1.30.25=`4ae2669`）。

口径（AF-PM 裁决）：
- `MA_ACTIONS` +5（全只读）⇒ `af_ma_query` 白名单**派生** 7→12（⛔ 不手抄第二份）；
- `_REQUIRED_PARAMS`：prediction 缺 person 拒；其余四枚无必填；
- `_REQUIRED_KEYS`：按 §〇 实摸返回钉核心键（⛔ 不含恒在的 `ok`——放进去「至少一键在」永真）；
- 房间语义：五枚全进 `MA_UNBOUNDED_ACTIONS`（`audit_rule_recall.rooms` 逗号多值按卡面**回退口径**
  整枚 unbounded＋TODO——既有 `MA_ROOM_PARAMS` 无多值先例，加切分分支＝新形状进安全核心）；
- 新鲜度：五枚 3600s 窗口；实摸载荷**无 as_of 字段** ⇒ 语义调整「as_of 缺失不判陈旧、只标
  `as_of_absent`」（⛔ 不给无此字段的契约钉恒 stale 假红）；对端若给 as_of 仍按窗口判；
- ⛔ 写向不动、⛔ MCP 工具枚数 41 不动、⛔ 不动 MA 仓。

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

BATCH3 = ("get_data_coverage", "get_data_quality", "get_behavior_prediction",
          "list_candidate_rules", "audit_rule_recall")
#: 批0 白名单（既有 7 枚）——本批只加不删。
BASELINE_READ = frozenset({
    "route_question", "list_analysis_templates", "export_insight", "run_analysis_template",
    "get_automation_context", "get_automation_opportunities", "get_member_habits",
})

#: §〇 实摸返回形状（原样摘录做桩；`as_of` 不在此列——实摸载荷无此字段）。
PAYLOADS = {
    "get_data_coverage": {
        "days": [{"day": "2026-11-29", "events": 12, "active_hours": 8.5,
                  "hours": [{"hour": 8, "events": 3}], "empty": False}],
    },
    "get_data_quality": {
        "checks": [{"name": "coverage", "ok": True, "value": 0.9, "ratio": 0.95,
                    "detail": "近 30 天数据覆盖率 90%"}],
    },
    "get_behavior_prediction": {
        "ok": True, "person": "lidicn", "weekday": -1,
        "arrival_prediction": {"predicted_hour": 18.5, "range": [17, 20],
                               "confidence": 0.7, "sample_days": 14},
        "daily_routine": {"wake": "07:10", "home": "18:30"},
        "data_days": 21,
    },
    "list_candidate_rules": {
        "ok": True, "count": 1,
        "rules": [{"rule_id": "r1", "name": "回家开灯", "infer": "人到家时开灯",
                   "confidence": 0.8, "source": "habit", "status": "staging",
                   "steps": [], "evidence": []}],
    },
    "audit_rule_recall": {
        "ok": True, "start": "2026-11-16T00:00:00+08:00", "end": "2026-11-30T00:00:00+08:00",
        "days": 14, "events": 100, "room_days": {"书房": 10}, "rules": ["r1"],
        "audit": [{"rule": "r1", "infer": "人到家时开灯", "anchors": [],
                   "eligible_days": 10, "matched_days": 8, "near_miss_days": 1,
                   "estimated_recall": 0.8, "top_blockers": []}],
    },
}


def _adapter(monkeypatch, parsed=None, *, action_name=""):
    """真 MaAdapter（端点/凭据齐），只桩传输层 `_tools_call`（⛔ 不出网）。"""
    ad = MaAdapter(endpoint="http://ma.test:8080/mcp", token="t", dry_run=False)

    def fake_tools_call(endpoint, host, token, name, arguments):
        if parsed is not None:
            return parsed
        return PAYLOADS[name]

    monkeypatch.setattr(MaAdapter, "_tools_call", lambda self, *a, **k: fake_tools_call(*a, **k))
    return ad


# ── T1 白名单 7→12（派生真源）＋既有 7 枚回归＋写向不漂 ─────────────────
def test_t1_read_whitelist_is_12_and_old_seven_kept():
    # 批四（2026-11-30）再 +2（get_device_usage/list_members）⇒ 14 只读、15 总量；
    # 本件只钉「批三的 12 枚回归不破」，绝对计数随批四抬档。
    assert len(_MA_READ_ACTIONS) == 14
    assert BASELINE_READ <= _MA_READ_ACTIONS
    assert set(BATCH3) <= _MA_READ_ACTIONS
    assert "report_automation_outcome" not in _MA_READ_ACTIONS
    assert len(MA_ACTIONS) == 15  # 14 只读＋1 写
    assert WRITE_ACTIONS == frozenset({"report_automation_outcome"})
    # MCP 工具枚数不动（41）
    assert len(TOOLS) == 41


# ── T2 五正例：§〇 实摸形状 ⇒ success＋核心键在 data ──────────────────
PARAMS = {
    "get_data_coverage": {"days": 7},
    "get_data_quality": {"days": 30},
    "get_behavior_prediction": {"person": "lidicn", "weekday": -1},
    "list_candidate_rules": {"status": "staging"},
    "audit_rule_recall": {"days": 14, "rooms": "书房"},
}


@pytest.mark.parametrize("name", BATCH3)
def test_t2_positive_mocked_real_shape(monkeypatch, name):
    ad = _adapter(monkeypatch)
    result = ad.call(name, PARAMS[name])
    assert result.success is True, result.error
    for key in _REQUIRED_KEYS[name]:
        assert key in result.data, f"{name} 的 data 缺 {key}：{sorted(result.data)}"


# ── T3 负控：prediction 缺 person ⇒ 拒（参数闸）──────────────────────
def test_t3_prediction_missing_person_fails(monkeypatch):
    ad = _adapter(monkeypatch)
    result = ad.call("get_behavior_prediction", {"weekday": -1})
    assert result.success is False
    assert result.data.get("code") == "ADM_ERR_PAYLOAD_INVALID"
    assert "person" in str(result.error)


# ── T4 负控：形状塌（只有 ok）⇒ AdapterError（⛔ 不许读空冒充成功）──────
@pytest.mark.parametrize("name", BATCH3)
def test_t4_empty_shape_is_rejected(monkeypatch, name):
    ad = _adapter(monkeypatch, parsed={"ok": True})
    with pytest.raises(AdapterError) as ei:
        ad.call(name, {"person": "lidicn"} if name == "get_behavior_prediction" else {})
    assert "ADM_ERR_PAYLOAD_INVALID" in str(ei.value)


# ── T5 负控：未知 action 拒（适配器层）＋写向工具面拒（af_ma_query 层）──
def test_t5_unknown_action_rejected(monkeypatch):
    ad = _adapter(monkeypatch)
    with pytest.raises(AdapterError):
        ad.call("nope_not_a_ma_action", {})


def test_t5b_write_action_not_on_tool_face(tmp_path):
    from autoforge.af_mcp import _t_ma_query
    from autoforge.af_service import ServiceError
    from autoforge.af_store import GraphStore

    with pytest.raises(ServiceError):
        _t_ma_query(GraphStore(str(tmp_path / "s")), {"action": "report_automation_outcome"})


# ── T6 IR 链房间语义：五枚 unbounded ⇒ 无 all grant 硬拒 GRANT_ADAPTER_EXCLUDED ──
ROOMS = {"light.lamp": "主卧室"}


def _room_of(entity_id: str) -> str:
    return ROOMS.get(str(entity_id), "")


@pytest.fixture()
def gs(tmp_path) -> GrantStore:
    return GrantStore(tmp_path / ".auth" / "grants.json")


def _grant(gs, **kw):
    params = dict(agent="agent-a", issued_by="owner", rooms=["主卧室"])
    params.update(kw)
    return gs.create(**params)


def _check(gs, grant, actions):
    return gs.check(grant, agent="agent-a", actions=actions, targets=(), room_of=_room_of)


def test_t6_unbounded_without_all_hard_denied(gs):
    rec = _grant(gs, adapters=["ma"])
    for name in BATCH3:
        check = _check(gs, rec, [("ma", name, {})])
        assert check.code == GRANT_ADAPTER_EXCLUDED, name
        assert check.hard_denied is True, name


def test_t6b_unbounded_with_all_passes(gs):
    rec = _grant(gs, adapters=["ma"], rooms=[ALL_ROOMS])
    for name in BATCH3:
        check = _check(gs, rec, [("ma", name, {})])
        assert check.ok is True, (name, [d for d in check.denied])


def test_t6c_audit_rule_recall_rooms_param_does_not_soften_grant(gs):
    """回退口径腿：rooms 参数在 AF 授权面不降低要求（无 all 照样硬拒）。"""
    rec = _grant(gs, adapters=["ma"])
    check = _check(gs, rec, [("ma", "audit_rule_recall", {"rooms": "书房"})])
    assert check.code == GRANT_ADAPTER_EXCLUDED
    assert check.hard_denied is True


def test_t6d_three_sets_cover_and_disjoint():
    rooms = set(MA_ROOM_PARAMS)
    unbounded = set(MA_UNBOUNDED_ACTIONS)
    catalog = set(MA_CATALOG_ONLY_ACTIONS)
    assert rooms | unbounded | catalog == set(MA_ACTIONS)
    assert rooms & unbounded == set()
    assert rooms & catalog == set()
    assert unbounded & catalog == set()
    assert set(BATCH3) <= unbounded


# ── T7 新鲜度闸：五枚 3600s 窗口＋无 as_of 语义调整腿 ─────────────────
def test_t7_stats_reads_have_3600s_window():
    for name in BATCH3:
        assert FRESHNESS_BY_READ.get(name) == 3600.0, name
        assert name in _STATS_READS


def test_t7b_payload_with_old_as_of_is_stale(monkeypatch):
    old = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=2)).isoformat()
    parsed = dict(PAYLOADS["get_data_coverage"], as_of=old)
    ad = _adapter(monkeypatch, parsed=parsed)
    result = ad.call("get_data_coverage", {"days": 7})
    assert result.success is True
    fresh = result.data["freshness"]
    assert fresh["stale"] is True and fresh["reason"] == "stale"
    assert result.data.get("degraded") is True


def test_t7c_payload_without_as_of_is_absent_not_stale(monkeypatch):
    """实摸载荷无 as_of（契约无此字段）⇒ 不判陈旧、只标 as_of_absent（语义调整腿）。"""
    ad = _adapter(monkeypatch)  # PAYLOADS 无 as_of
    result = ad.call("get_data_quality", {"days": 30})
    assert result.success is True
    fresh = result.data["freshness"]
    assert fresh["stale"] is False and fresh["reason"] == "as_of_absent"
    assert result.data.get("degraded") is not True


def test_t7d_facade_reads_still_require_as_of():
    """既有三枚门面不漂：无 as_of 仍判陈旧（缺 as_of 就是证不出新鲜）。"""
    from autoforge.af_adapters.ma import assess_freshness
    moment = _dt.datetime.now(_dt.timezone.utc)
    out = assess_freshness("get_automation_context", {"behavior_state": {}}, now=moment)
    assert out["stale"] is True and out["reason"] == "as_of_unreadable"


# ── T8 audit_rule_recall 空缺省腿（rooms 不传 ⇒ unbounded 要求 all）──
def test_t8_audit_rule_recall_absent_rooms_is_unbounded(monkeypatch, gs):
    ad = _adapter(monkeypatch)
    result = ad.call("audit_rule_recall", {"days": 14})  # rooms 缺席（=全部）
    assert result.success is True
    rec = _grant(gs, adapters=["ma"])
    assert _check(gs, rec, [("ma", "audit_rule_recall", {})]).hard_denied is True
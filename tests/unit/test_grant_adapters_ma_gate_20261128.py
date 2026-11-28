#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AF grant 增 `adapters` 维度——MA 取数面的房间闸（DCD 20261128 三问全甲）。

判据面＝裁定 §三 7 行验收矩阵 ＋ 卡面「附加判据」：
- **行 1 是开关行**：老 grant 无 `adapters` ⇒ MA 动作**硬拒** `GRANT_ADAPTER_EXCLUDED`
  （⛔ 不是静默放行，也⛔ 不是确认票能放行的一次性软拒）。
- Q2 的字面勘误：裁定 §2.2「满足 ⇒ 硬拒」按「**不**满足（无 all）⇒ 硬拒」落（卡面注记）。
- `af_ma_query` 只读工具仍**免 grant**（Q3 是）——本卡不动它，并留反钉子防它被塞闸。

三集合（`MA_ROOM_PARAMS`／`MA_UNBOUNDED_ACTIONS`／`MA_CATALOG_ONLY_ACTIONS`）是 MA 动作
「房间范围来源」的单一真源，必须覆盖且互斥 `MA_ACTIONS` 全部键（drift guard 在末尾）。
"""
from __future__ import annotations

import inspect
import json

import pytest

from autoforge.af_adapters.base import CallResult
from autoforge.af_adapters.ma import (
    MA_ACTIONS,
    MA_CATALOG_ONLY_ACTIONS,
    MA_ROOM_PARAMS,
    MA_UNBOUNDED_ACTIONS,
)
from autoforge.af_grant import (
    ALL_ROOMS,
    GRANT_ADAPTER_EXCLUDED,
    GRANT_CONFIRM_REQUIRED,
    GRANT_DEVICE_EXCLUDED,
    GRANT_OK,
    GRANT_OUT_OF_SCOPE,
    HARD_DENY_CODES,
    GrantStore,
)
from autoforge.af_mcp import TOOLS
from autoforge.af_store import GraphStore

#: 实体 → 区域（产品面真源是 `DeviceCatalog.area_of`；这里注入，⛔ 不碰网络）。
ROOMS = {"light.lamp": "主卧室", "light.hall": "客厅"}


def _room_of(entity_id: str) -> str:
    return ROOMS.get(str(entity_id), "")


@pytest.fixture()
def gs(tmp_path) -> GrantStore:
    return GrantStore(tmp_path / ".auth" / "grants.json")


def _grant(gs: GrantStore, **kw):
    params = dict(agent="agent-a", issued_by="owner", rooms=["主卧室"])
    params.update(kw)
    return gs.create(**params)


def _check(gs: GrantStore, grant, actions, targets=(), *, agent="agent-a"):
    return gs.check(grant, agent=agent, actions=actions, targets=targets, room_of=_room_of)


# ══ 一、验收矩阵 7 行（逐行有自己的判据）══════════════════════════════════


def test_legacy_grant_without_adapters_rejects_ma(gs):
    """行 1（**开关行**）：老 grant 无 adapters ⇒ MA 动作硬拒，确认票也放不过。"""
    rec = _grant(gs)
    assert rec["adapters"] == [], "create 缺省应落空列表（旧记录读侧再兜一层）"
    legacy = dict(rec)
    legacy.pop("adapters")          # 真·老记录：盘上根本没有这个键
    for grant in (legacy, rec):
        check = _check(gs, grant, [("ma", "get_automation_context", {"room": "主卧室"})])
        assert check.ok is False, "无 adapters 时 MA 动作⛔ 不许放行"
        assert check.code == GRANT_ADAPTER_EXCLUDED, sorted(d["code"] for d in check.denied)
        assert check.hard_denied is True, "必须是硬拒：确认票不能放行"
        assert check.needs_confirm is False
        assert any("adapters 无 ma" in d["detail"] for d in check.denied)


def test_ma_room_inside_scope_passes(gs):
    """行 2：grant 含 ma，room 在 rooms 内 ⇒ 通过（带 `ma.` 前缀的动作名同样认）。"""
    rec = _grant(gs, adapters=["ma"])
    for action in ("get_automation_context", "ma.get_automation_context"):
        check = _check(gs, rec, [("ma", action, {"room": "主卧室"})])
        assert check.ok is True, f"{action}: {[d for d in check.denied]}"
        assert check.code == GRANT_OK


def test_ma_room_outside_scope_denied(gs):
    """行 3：room 越界 ⇒ `GRANT_OUT_OF_SCOPE` 软拒（确认票路径），⛔ 不新造码。"""
    rec = _grant(gs, adapters=["ma"])
    check = _check(gs, rec, [("ma", "get_automation_context", {"room": "客厅"})])
    assert check.ok is False
    # 软拒的「单码视图」是 `GRANT_CONFIRM_REQUIRED`（既有口径，见 D11）；`GRANT_OUT_OF_SCOPE` 在 denied 里。
    assert check.code == GRANT_CONFIRM_REQUIRED
    assert [d["code"] for d in check.denied] == [GRANT_OUT_OF_SCOPE]
    assert check.hard_denied is False, "房间越界沿用软拒，⛔ 不改硬"
    assert check.needs_confirm is True
    assert "客厅" in check.out_of_scope


def test_ma_unbounded_with_all_passes(gs):
    """行 4：无房间入参的 MA 动作，grant 含 all ⇒ 通过。"""
    rec = _grant(gs, adapters=["ma"], rooms=[ALL_ROOMS])
    for name in sorted(MA_UNBOUNDED_ACTIONS):
        check = _check(gs, rec, [("ma", name, {})])
        assert check.ok is True, f"{name}: {[d for d in check.denied]}"


def test_ma_unbounded_without_all_denied(gs):
    """行 5：无房间入参且 grant 不含 all ⇒ 硬拒（裁定字面勘误：不满足 ⇒ 硬拒）。"""
    rec = _grant(gs, adapters=["ma"])
    for name in sorted(MA_UNBOUNDED_ACTIONS):
        check = _check(gs, rec, [("ma", name, {})])
        assert check.code == GRANT_ADAPTER_EXCLUDED, name
        assert check.hard_denied is True, name
        assert any("整屋口径需 grant 含 all" in d["detail"] for d in check.denied), name


def test_ma_room_action_without_room_or_entity_denied(gs):
    """行 5 的姊妹腿：有房间入参的动作，入参里 room/entity 都没有 ⇒ 按整屋口径硬拒。"""
    rec = _grant(gs, adapters=["ma"])
    check = _check(gs, rec, [("ma", "get_automation_context", {})])
    assert check.code == GRANT_ADAPTER_EXCLUDED
    assert check.hard_denied is True
    assert any("未给 room/entity" in d["detail"] for d in check.denied)


def test_non_ma_actions_unchanged(gs):
    """行 6：HA/inbox/notify 老面行为不变——grant 无 adapters 照样按 rooms/targets 判。"""
    rec = _grant(gs)   # ⛔ 不带 adapters
    inside = _check(gs, rec, [("ha", "light.turn_on", {"entity_id": "light.lamp"})],
                    targets=["light.lamp"])
    assert inside.ok is True, [d for d in inside.denied]
    outside = _check(gs, rec, [("ha", "light.turn_on", {"entity_id": "light.hall"})],
                     targets=["light.hall"])
    assert outside.needs_confirm is True
    assert any(d["code"] == GRANT_OUT_OF_SCOPE for d in outside.denied)
    excluded = _check(
        gs,
        _grant(gs, device_scope={"include": [], "exclude": ["light.lamp"]}),
        [("ha", "light.turn_on", {"entity_id": "light.lamp"})],
        targets=["light.lamp"],
    )
    assert excluded.code == GRANT_DEVICE_EXCLUDED


class _StubMaAdapter:
    """ma 适配器桩：⛔ 不触网，只证明出口真被调用。"""

    def __init__(self, *, dry_run: bool = True, **_kw) -> None:
        self.dry_run = dry_run

    def call(self, action: str, params: dict) -> CallResult:
        return CallResult.ok({"stub": True, "action": action, "params": dict(params)})


def test_ma_query_tool_still_no_grant(tmp_path, monkeypatch):
    """行 7：`af_ma_query` 只读工具仍免 grant——store 里零 grant 也能取数。"""
    import autoforge.af_mcp as mcp_mod

    monkeypatch.setattr(mcp_mod, "MaAdapter", _StubMaAdapter)
    store = GraphStore(str(tmp_path / "store"))       # ⛔ 一张 grant 都不签
    content, is_error = mcp_mod.dispatch(
        "af_ma_query",
        {"action": "get_automation_context", "params": {"room": "主卧室"}},
        store,
        {"subject": "dsh", "scopes": ["read"]},
    )
    assert is_error is False, content
    payload = json.loads(content[0]["text"])
    assert payload["success"] is True
    # 反钉子：将来若有人把 grant 闸塞进这个只读出口，这条红。
    src = inspect.getsource(mcp_mod._t_ma_query)
    assert "_grant" not in src and "GrantStore" not in src
    entry = next(t for t in TOOLS if t[0] == "af_ma_query")
    assert entry[4] == "read", "只读出口的 scope 不许被抬成 write"


# ══ 二、附加判据（卡面「附加判据」逐条）════════════════════════════════════


def test_create_normalizes_dedups_and_keeps_order(gs):
    rec = _grant(gs, adapters=[" MA ", "", "ma", "  ", "Ma", "ha"])
    assert rec["adapters"] == ["ma", "ha"], "归一＝去空白/小写/去空/去重保序"


def test_create_default_adapters_is_empty(gs):
    assert _grant(gs)["adapters"] == []


def test_list_echoes_adapters(gs):
    _grant(gs, adapters=["ma"])
    items = gs.list(agent="agent-a")
    assert len(items) == 1
    assert items[0]["adapters"] == ["ma"]


def test_member_habits_room_only_passes(gs):
    rec = _grant(gs, adapters=["ma"])
    assert _check(gs, rec, [("ma", "get_member_habits", {"room": "主卧室"})]).ok is True


def test_member_habits_entity_only_goes_through_target_loop(gs):
    rec = _grant(gs, adapters=["ma"])
    inside = _check(gs, rec, [("ma", "get_member_habits", {"entity": "light.lamp"})])
    assert inside.ok is True, [d for d in inside.denied]
    outside = _check(gs, rec, [("ma", "get_member_habits", {"entity": "light.hall"})])
    assert outside.needs_confirm is True
    assert any(d["code"] == GRANT_OUT_OF_SCOPE for d in outside.denied)
    assert set(outside.out_of_scope) == {"light.hall"}


def test_member_habits_both_room_and_entity_room_still_checked(gs):
    rec = _grant(gs, adapters=["ma"])
    # entity 在范围内，但 room 越界 ⇒ 仍然拒（两条腿各判各的）
    check = _check(gs, rec, [("ma", "get_member_habits", {"room": "客厅", "entity": "light.lamp"})])
    assert any(d["code"] == GRANT_OUT_OF_SCOPE for d in check.denied)
    assert "客厅" in check.out_of_scope
    both_inside = _check(gs, rec, [("ma", "get_member_habits", {"room": "主卧室", "entity": "light.lamp"})])
    assert both_inside.ok is True, [d for d in both_inside.denied]


def test_write_action_is_gated_too(gs):
    """写向 `report_automation_outcome` 同受闸（不是只有读才管）。"""
    with_all = _grant(gs, agent="agent-w", adapters=["ma"], rooms=[ALL_ROOMS])
    ok = _check(gs, with_all, [("ma", "report_automation_outcome",
                                {"rule_ref": "auto.x", "outcome": "executed"})], agent="agent-w")
    assert ok.ok is True, [d for d in ok.denied]
    legacy = _grant(gs, agent="agent-w")
    denied = _check(gs, legacy, [("ma", "report_automation_outcome", {})], agent="agent-w")
    assert denied.code == GRANT_ADAPTER_EXCLUDED
    assert denied.hard_denied is True


def test_three_sets_cover_and_are_disjoint():
    """drift guard：三集合覆盖且互斥 `MA_ACTIONS` 全部键（新增动作漏配即红）。"""
    rooms = set(MA_ROOM_PARAMS)
    unbounded = set(MA_UNBOUNDED_ACTIONS)
    catalog = set(MA_CATALOG_ONLY_ACTIONS)
    assert rooms | unbounded | catalog == set(MA_ACTIONS), (
        f"漏配：{sorted(set(MA_ACTIONS) - (rooms | unbounded | catalog))}；"
        f"多配：{sorted((rooms | unbounded | catalog) - set(MA_ACTIONS))}"
    )
    assert rooms & unbounded == set()
    assert rooms & catalog == set()
    assert unbounded & catalog == set()


def test_adapter_excluded_is_a_hard_deny_code():
    assert GRANT_ADAPTER_EXCLUDED in HARD_DENY_CODES


def test_mcp_grant_surface_exposes_adapters():
    entry = next(t for t in TOOLS if t[0] == "af_grant")
    assert "adapters" in entry[1], "工具描述要写明 issue 可带 adapters"
    props = entry[2]["properties"]
    assert props["adapters"]["type"] == "array"
    assert props["adapters"]["items"] == {"type": "string"}
    assert "ma" in props["adapters"]["description"]


def test_service_grant_issue_passes_adapters_and_audits(tmp_path):
    """服务层透传＋留痕：GRANT_ISSUED 的 data 里能看见这张 grant 含不含 MA。"""
    import autoforge.af_service as svc

    store = GraphStore(str(tmp_path / "store"))
    rec = svc.grant_issue(store, agent="agent-a", rooms=[ALL_ROOMS], adapters=["ma"],
                          caller="owner", caller_is_owner=True)
    assert rec["adapters"] == ["ma"]
    audit = (store.root / "deploy_audit.jsonl").read_text(encoding="utf-8")
    rows = [json.loads(line) for line in audit.splitlines() if line.strip()]
    issued = [r for r in rows if (r.get("data") or {}).get("grant_id") == rec["grant_id"]]
    assert issued, "GRANT_ISSUED 留痕缺"
    assert issued[-1]["data"]["adapters"] == ["ma"], "留痕要能看见这张 grant 含不含 MA"
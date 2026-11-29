# -*- coding: utf-8 -*-
"""判据 · AF-836：订单回执假绿（执行 failed 仍记 done）· 2026-11-30。

卡面：`docs/任务卡_AF836_订单回执假绿_20261130.md`（基线 v1.30.22=`de30fe6`）。

根因（三单实证 r1/r3/r4）：`live_run` 对「HA 拒收/动作失败」**不抛** ServiceError——
它把失败如实记进 runtime.audit 并在 `dispatch_result` 里报 failed；订单循环
（`_run_claimed_order`）此前只看异常不看裁决 ⇒ verdict=failed 的步被静默跳过、
订单终态照记 `TASK_ORDER_FINISHED status=done`（审计 failed／回执 done 分叉，
AF-733 同族订单面残留）。

修法钉死的三句话：
1. 订单终态**必须透传执行 verdict**：`executed` 是唯一全绿档，其余（failed／
   partially_failed／nothing_dispatched）翻 `failed`＋`failed_detail`（与审计同源）；
2. 步骤回执 `ok` 派生自执行裁决（旧实现抄 live_run 回执顶层 ok——那是常量 true）；
3. grant 计次口径不变：uses 是**执行尝试计数**（授权放行即计，v129 设计稿 D4：
   「计数语义取『一次执行』而非『一次下发』」），执行失败不回退——本卡只把
   失败事实如实留痕，不改计次语义。

全部离线：`live_run` 用桩（⛔ 一个字节都不出网）；真机验证归 PM 窗（出资人在场）。
"""

from __future__ import annotations

import json

import pytest

from autoforge import af_service as svc
from autoforge.af_audit import DEPLOY_AUDIT_FILE
from autoforge.af_grant import GrantStore
from autoforge.af_service import ServiceError
from autoforge.af_store import GraphStore
from autoforge.af_task_order import ORDER_FILE_REL, TaskOrderStore

ROOMS = {"notify.x08a": "书房", "light.lamp": "主卧室"}


def _room_of(entity_id: str) -> str:
    return ROOMS.get(str(entity_id), "")


class _NoopTransport:
    def __call__(self, action, params):
        from autoforge.af_adapters.base import CallResult
        return CallResult(success=True, data={}, error=None)

    def all_states(self):
        return {}

    def get_state(self, entity_id):
        return None


class _FailTransport:
    """端到端腿用：transport 如实失败（HA 400 形状）⇒ 执行器写 action_failed ⇒ verdict=failed。

    ⛔ 不桩 `live_run` 本身——grant 判定（bump_use）与 LIVE_RUN_EXECUTED 审计都在它内部，
    桩掉它们就测不到「uses 已计、审计 failed、订单终态 failed」三条同源事实。
    """

    def __call__(self, action, params):
        from autoforge.af_adapters.base import CallResult
        return CallResult.fail("HA 返回 400：Bad Request", action=action)

    def all_states(self):
        return {}

    def get_state(self, entity_id):
        return None


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFORGE_LIVE_ENABLED", "1")
    monkeypatch.setenv("HA_LONG_LIVED_TOKEN", "srv-side-token")
    monkeypatch.setattr(svc, "LIVE_TRANSPORT_FACTORY", lambda ha_url, token: _NoopTransport())
    monkeypatch.setattr(svc, "_grant_room_of", lambda store: _room_of)
    store = GraphStore(str(tmp_path / "store"))
    gs = GrantStore(store.root / ".auth" / "grants.json")
    grant = gs.create(agent="agent-a", issued_by="owner", rooms=["书房", "主卧室"], action_risk="L1")
    return {"store": store, "gs": gs, "grant": grant,
            "os": TaskOrderStore(store.root.joinpath(*ORDER_FILE_REL))}


def _verdict_result(verdict: str, *, failed_detail: list[str] | None = None,
                    dispatched: int = 1, failed: int = 0) -> dict:
    """live_run 回执的最小形状：顶层 ok 恒 true（AF-745 口径），裁决在 dispatch_result。"""
    return {
        "ok": True,
        "mode": "live",
        "authorized_by": "grant:g1",
        "writes": ["notify.x08a"],
        "dispatch_result": {"verdict": verdict, "dispatched": dispatched, "failed": failed,
                            "failed_detail": failed_detail or []},
        "grant": {"grant_id": "g1", "uses": 1, "risk": "L1", "confirmed": False,
                  "out_of_scope": [], "expires_at": ""},
    }


def _audit_rows(env):
    path = env["store"].root / DEPLOY_AUDIT_FILE
    if not path.is_file():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _finished_rows(env):
    return [r for r in _audit_rows(env) if r.get("type") == "TASK_ORDER_FINISHED"]


def _create(env, steps, delay_s=0):
    return svc.order_create(
        env["store"],
        steps=steps,
        agent="agent-a",
        output={"channels": ["mimo"], "text": "好了"},
        grant_id=env["grant"]["grant_id"],
        delay_s=delay_s,
        caller="agent-a",
    )


# ── T1 复现单：执行 verdict=failed ⇒ 订单终态 failed＋failed_detail ────
def test_t1_failed_verdict_fails_the_order_not_done(env, monkeypatch):
    detail = "动作 ha.notify.play_text 失败：HA 返回 400：Bad Request"
    monkeypatch.setattr(svc, "live_run",
                        lambda *a, **k: _verdict_result("failed", failed_detail=[detail], failed=1))
    rec = _create(env, [{"adapter": "ha", "action": "notify.play_text",
                         "params": {"entity_id": "notify.x08a", "message": "hi"}}])
    out = svc.order_tick(env["store"], now=rec["due_at"] + 1)
    result = out["results"][0]
    assert result["status"] == "failed", result
    record = result["record"]
    assert record["status"] == "failed"
    assert record["result"]["failed_step"] == 1
    assert record["result"]["verdict"] == "failed"
    assert detail in record["result"]["failed_detail"][0]
    assert record["result"]["reason"].startswith("第 1 步执行裁决 failed")
    rows = _finished_rows(env)
    assert len(rows) == 1 and rows[0]["data"]["status"] == "failed", rows
    # 审计与回执同源：TASK_ORDER_FINISHED 带与 dispatch_result 相同的 failed_detail
    assert rows[0]["data"]["verdict"] == "failed"
    assert detail in rows[0]["data"]["failed_detail"][0]


# ── T1b 端到端腿：真 live_run＋失败 transport ⇒ 三面同源，无分叉 ────────
def test_t1b_real_live_run_failure_is_failed_everywhere(env, monkeypatch):
    monkeypatch.setattr(svc, "LIVE_TRANSPORT_FACTORY", lambda ha_url, token: _FailTransport())
    # 样本＝notify.notify（注册表桩缺席）：AF-837 词表前移后 play_text 会在静态层先拒，
    # 走不到真 live_run 的授权计次与执行 verdict ⇒ 换注册表内缺席的合法形状服务名。
    rec = _create(env, [{"adapter": "ha", "action": "notify.notify",
                         "params": {"entity_id": "notify.x08a", "message": "hi"}}])
    out = svc.order_tick(env["store"], now=rec["due_at"] + 1)
    assert out["results"][0]["status"] == "failed", out["results"][0]
    live_rows = [r for r in _audit_rows(env) if r.get("type") == "LIVE_RUN_EXECUTED"]
    finished = _finished_rows(env)
    assert live_rows and finished, live_rows
    # 三面同源：LIVE_RUN_EXECUTED verdict=failed／TASK_ORDER_FINISHED status=failed＋failed_detail
    assert live_rows[0]["data"]["verdict"]["verdict"] == "failed"
    assert finished[0]["data"]["status"] == "failed"
    assert finished[0]["data"]["verdict"] == "failed"
    assert finished[0]["data"]["failed_detail"], finished[0]


# ── T2 正常单：executed ⇒ done 不变 ────────────────────────────────────
def test_t2_executed_verdict_still_finishes_done(env, monkeypatch):
    monkeypatch.setattr(svc, "live_run", lambda *a, **k: _verdict_result("executed"))
    rec = _create(env, [{"adapter": "ha", "action": "notify.send_message",
                         "params": {"entity_id": "notify.x08a", "message": "hi"}}])
    out = svc.order_tick(env["store"], now=rec["due_at"] + 1)
    assert out["results"][0]["status"] == "done", out["results"][0]
    rows = _finished_rows(env)
    assert rows[0]["data"]["status"] == "done"
    assert rows[0]["data"].get("verdict", "") == "" and rows[0]["data"].get("failed_detail", []) == []


# ── T3 partially_failed 也是有失败 ⇒ failed ────────────────────────────
def test_t3_partially_failed_fails_the_order(env, monkeypatch):
    monkeypatch.setattr(svc, "live_run",
                        lambda *a, **k: _verdict_result("partially_failed", failed_detail=["半败"], failed=1))
    rec = _create(env, [{"adapter": "ha", "action": "light.turn_on",
                         "params": {"entity_id": "light.lamp"}}])
    out = svc.order_tick(env["store"], now=rec["due_at"] + 1)
    assert out["results"][0]["status"] == "failed", out["results"][0]
    assert out["results"][0]["record"]["result"]["verdict"] == "partially_failed"


# ── T4 nothing_dispatched（动作没派发）也不得记 done ────────────────────
def test_t4_nothing_dispatched_fails_the_order(env, monkeypatch):
    monkeypatch.setattr(svc, "live_run",
                        lambda *a, **k: _verdict_result("nothing_dispatched", dispatched=0))
    rec = _create(env, [{"adapter": "ha", "action": "light.turn_on",
                         "params": {"entity_id": "light.lamp"}}])
    out = svc.order_tick(env["store"], now=rec["due_at"] + 1)
    assert out["results"][0]["status"] == "failed", out["results"][0]


# ── T5 失败即停：后续步不发起 ──────────────────────────────────────────
def test_t5_failed_step_stops_remaining_steps(env, monkeypatch):
    calls: list[str] = []

    def fake_live_run(ir, *a, **k):
        calls.append(ir["id"])
        if len(calls) == 1:
            return _verdict_result("failed", failed_detail=["第一步失败"], failed=1)
        return _verdict_result("executed")

    monkeypatch.setattr(svc, "live_run", fake_live_run)
    rec = _create(env, [
        {"adapter": "ha", "action": "notify.play_text", "params": {"entity_id": "notify.x08a"}},
        {"adapter": "ha", "action": "light.turn_on", "params": {"entity_id": "light.lamp"}},
    ])
    out = svc.order_tick(env["store"], now=rec["due_at"] + 1)
    assert out["results"][0]["status"] == "failed"
    assert len(calls) == 1, f"失败后后续步不许发起：{calls}"
    rows = _finished_rows(env)
    assert rows[0]["data"]["failed_step"] == 1 and rows[0]["data"]["steps_total"] == 2


# ── T6 步骤回执：ok 派生自裁决、verdict 是字符串（非 dict repr）─────────
def test_t6_step_receipt_ok_derived_from_verdict(env, monkeypatch):
    detail = "HA 返回 400"
    monkeypatch.setattr(svc, "live_run",
                        lambda *a, **k: _verdict_result("failed", failed_detail=[detail], failed=1))
    rec = _create(env, [{"adapter": "ha", "action": "notify.play_text",
                         "params": {"entity_id": "notify.x08a"}}])
    out = svc.order_tick(env["store"], now=rec["due_at"] + 1)
    record = out["results"][0]["record"]
    steps = (record.get("receipt") or {}).get("steps") or []
    assert steps, record
    step0 = steps[0]
    # AF-836：步骤回执 ok 派生自执行裁决（executed 是唯一全绿档），⛔ 不是抄 live_run
    # 回执顶层的常量 true；verdict 是裁决字符串（旧实现 str(dict) ⇒ repr，读面没法用）。
    assert step0["ok"] is False, step0
    assert step0["verdict"] == "failed", step0
    # 正常步对照：executed ⇒ ok=True
    monkeypatch.setattr(svc, "live_run", lambda *a, **k: _verdict_result("executed"))
    rec2 = _create(env, [{"adapter": "ha", "action": "notify.send_message",
                          "params": {"entity_id": "notify.x08a", "message": "hi"}}])
    out2 = svc.order_tick(env["store"], now=rec2["due_at"] + 1)
    steps2 = (out2["results"][0]["record"].get("receipt") or {}).get("steps") or []
    assert steps2 and steps2[0]["ok"] is True and steps2[0]["verdict"] == "executed", steps2


# ── T7 回执读面：order_receipts 透传 error/verdict/failed_detail ────────
def test_t7_order_receipts_surface_failure_facts(env, monkeypatch):
    detail = "动作 ha.notify.play_text 失败：HA 返回 400：Bad Request"
    monkeypatch.setattr(svc, "live_run",
                        lambda *a, **k: _verdict_result("failed", failed_detail=[detail], failed=1))
    rec = _create(env, [{"adapter": "ha", "action": "notify.play_text",
                         "params": {"entity_id": "notify.x08a"}}])
    svc.order_tick(env["store"], now=rec["due_at"] + 1)
    receipts = svc.order_receipts(env["store"], caller="agent-a")
    fin = [i for i in receipts["items"] if i["type"] == "TASK_ORDER_FINISHED"]
    assert fin and fin[0]["status"] == "failed", fin
    assert fin[0]["verdict"] == "failed"
    assert detail in fin[0]["failed_detail"][0]
    assert "执行裁决" in fin[0]["error"]


# ── T8 grant 计次口径：执行尝试计数，失败不回退（口径核实腿，端到端）─────
def test_t8_grant_uses_counts_attempts_not_successes(env, monkeypatch):
    monkeypatch.setattr(svc, "LIVE_TRANSPORT_FACTORY", lambda ha_url, token: _FailTransport())
    rec = _create(env, [{"adapter": "ha", "action": "notify.notify",
                         "params": {"entity_id": "notify.x08a", "message": "hi"}}])
    svc.order_tick(env["store"], now=rec["due_at"] + 1)
    fresh = env["gs"].get(env["grant"]["grant_id"])
    # v129 设计稿 D4：「uses 计数语义取『一次执行』而非『一次下发』」——授权放行即计，
    # 执行失败不回退（真实 live_run 走完 grant 判定与失败执行后 uses 仍是 1）。
    # 本卡不改语义，只把失败事实留痕（T1/T1b/T7）。
    assert int(fresh["uses"]) == 1, fresh


# ── T9 回归：ServiceError 路径行为不变 ─────────────────────────────────
def test_t9_service_error_path_unchanged(env, monkeypatch):
    def boom(*a, **k):
        raise ServiceError("执行授权拒绝（GRANT_SCOPE）：越界", status=403)

    monkeypatch.setattr(svc, "live_run", boom)
    rec = _create(env, [{"adapter": "ha", "action": "notify.play_text",
                         "params": {"entity_id": "notify.x08a"}}])
    out = svc.order_tick(env["store"], now=rec["due_at"] + 1)
    assert out["results"][0]["status"] == "failed", out["results"][0]
    rows = _finished_rows(env)
    assert rows[0]["data"]["status"] == "failed"
    assert "越界" in rows[0]["data"]["error"]

# -*- coding: utf-8 -*-
"""AF-852 判据 · 阈值 `above`/`below` 带 `for` 时必须是「跨越＋持续」，不是纯电平（2026-12-14）。

**缺陷（AF-849 同批，PM 线上 MCP 实测）**：AF-849 第一版把阈值入口的 pending **建立**也按
「在位」判——只要状态在阈值一侧就建计时，完全不要求跨越。于是「低功率持续 N 分钟」这类判据
在待机 1W/2W 的抖动里（任何一次事件都没跨过 5）照样攒够时长并触发；与 2026-12-14 那次
真机误播同一失效方向（不该响的时候响了）。

**期望语义（PM 卡面）**：

1. **建 pending 只认跨越**：`above` 仅当 `old ≤ X < new`；`below` 仅当 `new < X ≤ old`。
   ⛔ 不许用「当前在阈值一侧」建 pending。
2. **到期复查仍用 level**（中途翻回则取消）——AF-849 那半边是对的，一条不撤。
3. **前值缺失 ⇒ 不建 pending**（fail-closed）。

**牙**：J1 是同侧抖动（不跨越）⇒ 0 实例，这是本卡回归靶心；J2/J3 是真跨越的正/反腿；
J4 是前值缺失；J5 钉「跨过后同侧再上报不许撤销计时」（AF-849 的 R6c，别把两半修坏一半）。
变异见报告：把建 pending 改回 level ⇒ J1 必红。
"""

from __future__ import annotations

from autoforge import af_service as svc

ENTITY = "sensor.washer_power"


def _ir(trig: dict, *, for_s: str | None = None) -> dict:
    node: dict = {"id": "a1", "kind": "on", "name": "入口",
                  "trigger": {"type": "state", "entity_id": ENTITY, **trig}}
    if for_s is not None:
        node["for"] = for_s
    return {
        "ir_version": "0.2.1", "id": "a_thr852", "name": "AF852 阈值持续", "version": 1,
        "mode": "single",
        "nodes": [node, {"id": "p1", "kind": "pass", "name": "结束"}],
        "edges": [{"from": "a1", "to": "p1", "kind": "then"}],
    }


def _count(trig: dict, events: list[dict], seed: dict[str, str], for_s: str | None = None) -> int:
    out = svc.simulate_track("fake", _ir(trig, for_s=for_s), seed=seed, events=events)
    return len(out["instances"])


def _ev(state: str, ts: str) -> dict:
    return {"entity_id": ENTITY, "to": state, "last_changed": ts}


#: 只在 1W/2W 抖动：任何一次事件的 old/new 都在 5 之下，⛔ 没有一次跨过 below:5。
JIGGLE = [
    _ev("1", "t1"), {"advance_s": 30},
    _ev("2", "t2"), {"advance_s": 60},
    _ev("1", "t3"), {"advance_s": 200},
]


# ── J1：本卡靶心——同侧抖动永不跨越 ⇒ 0 实例（旧实现恰好出 1 个）─────────

def test_j1_same_side_jitter_never_builds_a_pending():
    assert _count({"below": 5}, JIGGLE, {ENTITY: "1"}, for_s="2m") == 0, (
        "同侧抖动攒够 for 就触发＝纯电平语义（AF-849 第一版的缺陷形状）"
    )


def test_j1b_same_side_jitter_above_variant_also_stays_quiet():
    """上跨同理：一直 >100 的抖动（从未从 ≤100 升上来）也不许建 pending。"""
    ev = [{"entity_id": ENTITY, "to": s, "last_changed": f"t{i}"}
          for i, s in enumerate(("120", "130", "125", "140"), start=1)]
    ev.append({"advance_s": 901})
    assert _count({"above": 100}, ev, {ENTITY: "120"}, for_s="15m") == 0


# ── J2/J3：真跨越＋持续够 ⇒ 1；真跨越＋中途翻回 ⇒ 0 ──────────────────

def test_j2_real_cross_plus_hold_fires_once():
    ev = [_ev("2", "t1"), {"advance_s": 301}]
    assert _count({"below": 5}, ev, {ENTITY: "20"}, for_s="5m") == 1


def test_j3_real_cross_then_fall_back_is_cancelled():
    ev = [_ev("2", "t1"), {"advance_s": 120}, _ev("20", "t2"), {"advance_s": 400}]
    assert _count({"below": 5}, ev, {ENTITY: "20"}, for_s="5m") == 0


# ── J4：前值缺失 ⇒ 不建 pending（fail-closed）──────────────────────────

def test_j4_missing_previous_state_does_not_build_a_pending():
    """store 没有该实体历史 ⇒ 前值未知 ⇒ 无法证明跨越 ⇒ 即便新值在阈值一侧也不该计时。

    `simulate_track` 的 seed 为空时 `_replay` 抓不到前值（`peek_state` 返 None）。
    """
    ev = [_ev("2", "t1"), {"advance_s": 400}]
    assert _count({"below": 5}, ev, {}) == 0


# ── J5：AF-849 的正确半边不许被修坏——跨过后同侧再上报不撤计时 ────────────

def test_j5_still_above_reports_do_not_reset_the_timer():
    ev = [_ev("2", "t1"), {"advance_s": 60}, _ev("1", "t2"), {"advance_s": 250}]
    assert _count({"below": 5}, ev, {ENTITY: "20"}, for_s="5m") == 1, (
        "跨过之后仍在阈值一侧的上报不许撤/重置计时（撤了 for 就永不生效）"
    )


def test_j5b_report_near_expiry_does_not_reset_the_timer():
    """计时不许被同侧重报**重置**：跨过后 290s 又来一次同侧上报，再过 15s 应当已触发
    （300s 到点）。若实现把 pending 重置（AF-849 第一版潜在形状），此刻只有 15s ⇒ 0 实例。"""
    ev = [_ev("2", "t1"), {"advance_s": 290}, _ev("1", "t2"), {"advance_s": 15}]
    assert _count({"below": 5}, ev, {ENTITY: "20"}, for_s="5m") == 1


# ── J6：不带 for 的三条对照腿（卡面 B/C 用例，防「修 J1 误伤跨越」）────────

def test_j6_without_for_matches_the_old_semantics():
    assert _count({"below": 5}, JIGGLE, {ENTITY: "1"}) == 0, "不跨越就不该触发"
    assert _count({"below": 5}, [_ev("2", "t1")], {ENTITY: "20"}) == 1, "真跨越要触发"
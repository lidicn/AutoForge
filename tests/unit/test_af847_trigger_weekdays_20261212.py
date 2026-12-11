# -*- coding: utf-8 -*-
"""判据 · AF-847 ①：`when.weekdays` 从静默失效的键变真字段（2026-12-12）。

**现场**：意图里写 `{"when": {"type": "time", "at": "07:00", "weekdays": [0,1,2,3,4]}}`
（"工作日早上七点"），`af_draft._resolve_trigger` 只透传 `at/event/offset/before/after/tz`
——`weekdays` 被**静默丢掉**，IR 里没有这个键，调度器每天 07:00 都响。
这不是"少了个功能"，是**键在、没人读**：agent 写对了、回执绿、耳朵听到的是错的。

**修法（三站同口径，⛔ 只改一站）**：
1. `af_ir.Trigger.weekdays`（tuple[int,…]|None，归一 + fail-closed 校验）＋ IR schema；
2. `af_scheduler._fire_time_triggers` 在钟点命中之后再过滤星期；
3. `af_draft._resolve_trigger` 透传并归一（写在非 time 触发器上 ⇒ 当场拒，⛔ 不静默丢）。

**语义钉死**：0=周一 … 6=周日（与 Python `date.weekday()` 同义）；缺省/**空数组**＝全周；
越界/非整数/布尔 ⇒ 拒（fail-closed，⛔ 静默丢元素）；去重保序。

判据：
- D1 `Trigger.from_dict` 归一：`[2,0,0]`→`(2,0)`；`[]`/缺省→`None`
- D2 非法值（7 / -1 / "周一" / [true] / 非数组）⇒ ValueError（⛔ 不许静默当"每天"）
- D3 `weekdays` 写在非 time 触发器上 ⇒ ValueError（否则星期过滤静默失效）
- D4 运行期：周一 07:00 命中 ⇒ 触发；**周二同点 ⇒ 不触发**（这就是本卡的现场）
- D5 运行期：没写 weekdays ⇒ 周二照样触发（⛔ 不误伤全周）
- D6 运行期：空数组 ⇒ 视作全周，周六照样触发
- D7 build 闸：非法 weekdays／挂错触发器 ⇒ build 红（新归档不许入盘）
- D8 起草层：`when.weekdays` 真的进了 IR（不是又丢掉）；写 state 触发器上 ⇒ E_INVALID_WHEN
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from autoforge.af_draft import DraftError, draft_intent
from autoforge.af_ir import Graph, Trigger, load_automation
from autoforge.af_mcp import dispatch
from autoforge.af_runtime import build_runtime
from autoforge.af_store import GraphStore
from autoforge.af_time import VirtualTimeSource

QA = {"subject": "qa", "scopes": ["read", "write"]}
CST = timezone(timedelta(hours=8))  # Asia/Shanghai，与 VirtualTimeSource.local_now 同投影
MONDAY = datetime(2026, 12, 14, 7, 0, tzinfo=CST)
TUESDAY = datetime(2026, 12, 15, 7, 0, tzinfo=CST)
SATURDAY = datetime(2026, 12, 12, 7, 0, tzinfo=CST)


def _assert_calendar_is_what_we_think() -> None:
    # 自检：下面的 D4/D6 全靠这三个日期是周一/周二/周六（写错日期＝判据空转）
    assert (MONDAY.weekday(), TUESDAY.weekday(), SATURDAY.weekday()) == (0, 1, 5)


def _ir(at: str = "07:00", weekdays: object = ..., trigger: dict | None = None) -> dict:
    trig = dict(trigger) if trigger is not None else {"type": "time", "at": at}
    if weekdays is not ...:
        trig["weekdays"] = weekdays
    return {"ir_version": "0.3.0", "id": "wd1", "name": "wd1", "version": 1, "mode": "single",
            "nodes": [{"id": "a", "kind": "on", "name": "t", "trigger": trig},
                      {"id": "p", "kind": "pass"}],
            "edges": [{"from": "a", "to": "p", "kind": "then"}]}


def _rt(ir: dict, when: datetime):
    return build_runtime(Graph([load_automation(ir)]), clock=VirtualTimeSource(when))


# ── D1 归一 ─────────────────────────────────────────────────────────
def test_d1_from_dict_normalizes_dedupes_and_keeps_order():
    assert Trigger.from_dict({"type": "time", "at": "07:00", "weekdays": [2, 0, 0]}).weekdays == (2, 0)
    assert Trigger.from_dict({"type": "time", "at": "07:00"}).weekdays is None
    assert Trigger.from_dict({"type": "time", "at": "07:00", "weekdays": []}).weekdays is None, \
        "空数组＝全周（与缺省同义）——语义只许一种"


# ── D2 非法值 fail-closed ───────────────────────────────────────────
@pytest.mark.parametrize("bad,why", [
    ([7], "越界：0-6 才是星期"),
    ([-1], "负数"),
    (["周一"], "中文名：运行期比的是 int，留着就是永远不命中"),
    ([True], "布尔不是星期（True==1 会静默当成周二！）"),
    ("0,1", "字符串：不是数组"),
    ({"mon": True}, "对象"),
])
def test_d2_illegal_weekdays_are_rejected(bad, why):
    with pytest.raises(ValueError):
        Trigger.from_dict({"type": "time", "at": "07:00", "weekdays": bad})
    assert why  # 文档用


# ── D3 挂错触发器 ───────────────────────────────────────────────────
def test_d3_weekdays_on_non_time_trigger_is_rejected():
    with pytest.raises(ValueError, match="weekdays"):
        Trigger.from_dict({"type": "state", "entity_id": "binary_sensor.m", "to": "on",
                           "weekdays": [0]})


# ── D4/D5/D6 运行期过滤 ─────────────────────────────────────────────
def test_d4_weekday_filter_blocks_the_other_day():
    _assert_calendar_is_what_we_think()
    ir = _ir(weekdays=[0])  # 只在周一响
    assert _rt(ir, MONDAY).scheduler._fire_time_triggers(), "周一 07:00 必须触发"
    assert _rt(ir, TUESDAY).scheduler._fire_time_triggers() == [], \
        "周二同点必须不响（本卡的现场就是它每天都响）"


def test_d5_no_filter_still_fires_every_day():
    assert _rt(_ir(), TUESDAY).scheduler._fire_time_triggers(), "没写 weekdays ⇒ 每天都要响"


def test_d6_empty_list_means_every_day():
    _assert_calendar_is_what_we_think()
    assert _rt(_ir(weekdays=[]), SATURDAY).scheduler._fire_time_triggers(), \
        "空数组＝全周：周六也要响（⛔ 不许被当成'哪天都不响'）"


# ── D7 build 闸 ─────────────────────────────────────────────────────
def _build(ir: dict, tmp_path) -> dict:
    content, _ = dispatch("af_build", {"ir": ir}, GraphStore(str(tmp_path)), QA)
    return json.loads(content[0]["text"])


def _codes(body: dict) -> list[str]:
    return [e.get("code") for e in body.get("errors", [])]


@pytest.mark.parametrize("bad", [[7], ["周一"], [True]])
def test_d7a_build_rejects_illegal_weekdays(tmp_path, bad):
    body = _build(_ir(weekdays=bad), tmp_path)
    assert body["ok"] is False, f"weekdays={bad!r} 必须 build 红（新归档不许入盘）"


def test_d7b_build_rejects_weekdays_on_state_trigger(tmp_path):
    body = _build(_ir(weekdays=[0], trigger={"type": "state", "entity_id": "binary_sensor.m",
                                             "to": "on"}), tmp_path)
    assert body["ok"] is False, "weekdays 挂在 state 触发器上必须 build 红（否则静默失效）"


def test_d7c_build_accepts_legal_weekdays(tmp_path):
    body = _build(_ir(weekdays=[0, 1, 2, 3, 4]), tmp_path)
    assert body["ok"] is True, f"合法 weekdays 不许误伤：{_codes(body)}"


# ── D8 起草层 ───────────────────────────────────────────────────────
def _draft_trigger(intent: dict) -> Trigger:
    import autoforge.af_draft as af_draft

    res = draft_intent(intent)
    assert res["ok"] is True
    graph = af_draft._staging.get(res["ref"])["graph"]
    auto = list(graph)[0]
    return next(n for n in auto.nodes.values() if n.trigger is not None).trigger


def test_d8a_draft_carries_weekdays_into_ir():
    trig = _draft_trigger({"name": "工作日晨报",
                           "when": {"type": "time", "at": "07:00", "weekdays": [4, 0, 0, 1, 2, 3]},
                           "do": {"action": "开灯", "target": "客厅灯"}})
    assert trig.weekdays == (4, 0, 1, 2, 3), \
        "weekdays 又被静默丢掉了（本卡修的正是这条腿）；去重保序"


def test_d8b_draft_rejects_weekdays_on_state_trigger():
    with pytest.raises(DraftError) as err:
        draft_intent({"name": "x",
                      "when": {"type": "state", "entity": "前门", "to": "on", "weekdays": [0]},
                      "do": {"action": "开灯", "target": "客厅灯"}})
    assert err.value.code == "E_INVALID_WHEN"
    assert "weekdays" in str(err.value)


def test_d8c_draft_rejects_illegal_weekdays_with_range_hint():
    with pytest.raises(DraftError) as err:
        draft_intent({"name": "x", "when": {"type": "time", "at": "07:00", "weekdays": ["周一"]},
                      "do": {"action": "开灯", "target": "客厅灯"}})
    assert err.value.code == "E_INVALID_WHEN"
    assert "0=周一" in str(err.value), "报错要说清口径（0=周一 … 6=周日）"

# -*- coding: utf-8 -*-
"""判据 · AF-837：notify 域静态词表补 `send_message`（黑盒臆造 `notify.play_text` 的静态面回填）· 2026-11-30。

卡面口径（AF-PM 2026-11-30 裁决，基线 v1.30.23=`7418500`）：
`_KNOWN_DOMAIN_SERVICES["notify"]` 补 `send_message` ＋ **并三张下游表** ＋ **扫描器闸**。

背景链：AF-835 在**运行时**补了 `/api/services` 注册表校验（黑盒 `notify.play_text` 派发前被拒）；
但**静态词表**（IR 表达面）notify 域一直只有 `"notify"` 一枚服务、且 notify 域不在
`DOMAIN_AFFORDANCE` 里 ⇒ 静态扫描闸对 notify.* 根本不查（`spec is None` ⇒ 放行）。
本卡把洞在编译期也堵上：`notify.play_text` 在 build/sim 期即 SERVICE_UNKNOWN，
`notify.send_message`（HA 录库 324 次成功调用的真实播报面）进词表。

三张下游表的口径（af_actions docstring：新增 domain.service 必须先入 KNOWN_ACTIONS，
再同步三个下游表**或声明 EXEMPT**）：
- `af_vhass.fake.SERVICE_STATE`：**实加**（豁免域也要求登记，否则仿真整条跳过）；
- `af_shadow.DEFAULT_EFFECTS`：**故意不加**——notify 在 `EXEMPT_DOMAINS`，shadow 走 EXEMPT
  verdict（副作用不可观测，⛔ 为它伪造期望态）；本判据钉「豁免口径仍在」；
- `af_nl._ACTION_VERBS`：**实加**中文动词（NL 渲染可说出播报）。
"""

from __future__ import annotations

import pytest

from autoforge.af_actions import (
    EXEMPT_DOMAINS, KNOWN_ACTIONS, _KNOWN_DOMAIN_SERVICES, known_services_for,
)
from autoforge.af_adapters.base import unrecognized_service
from autoforge.af_affordance import DOMAIN_AFFORDANCE, affordance_for
from autoforge.af_ir import load_graph
from autoforge.af_scanner import StaticScanner
from autoforge.af_shadow import DEFAULT_EFFECTS
from autoforge.af_vhass.fake import SERVICE_STATE, DYNAMIC_SERVICES
from autoforge import af_nl

NOTIFY_SERVICES = {"notify", "send_message"}


def _graph(action: str, *, adapter: str = "ha") -> dict:
    return load_graph({
        "ir_version": "0.2.1", "id": "af837_probe", "name": "af837", "version": 1, "mode": "single",
        "nodes": [
            {"id": "t1", "kind": "on", "name": "due",
             "trigger": {"type": "state", "entity_id": "notify.x08a", "to": "on"}},
            {"id": "d1", "kind": "do", "name": "act", "adapter": adapter,
             "action": action, "params": {"entity_id": "notify.x08a", "message": "hi"}},
            {"id": "p1", "kind": "pass", "name": "done"},
        ],
        "edges": [{"from": "t1", "to": "d1", "kind": "then"},
                  {"from": "d1", "to": "p1", "kind": "then"}],
    })


def _service_unknown_codes(action: str, *, adapter: str = "ha") -> list[str]:
    scan = StaticScanner(_graph(action, adapter=adapter)).scan()
    return [d.code for d in scan.diagnostics if d.code == "SERVICE_UNKNOWN"]


# ── T1 词表真源：notify 域补 send_message ─────────────────────────────
def test_t1_notify_domain_has_send_message():
    assert _KNOWN_DOMAIN_SERVICES["notify"] == NOTIFY_SERVICES, _KNOWN_DOMAIN_SERVICES["notify"]
    assert ("notify", "send_message") in KNOWN_ACTIONS
    assert ("notify", "notify") in KNOWN_ACTIONS  # 既有面不漂
    assert "send_message" in known_services_for("notify")


# ── T2 三张下游表并齐（实加两张＋ shadow 豁免口径）────────────────────
def test_t2_downstream_tables_aligned():
    # fake 层（豁免域也要求登记——test_exempt_domain_fake_models_as_effect_triggered 同口径）
    assert SERVICE_STATE.get(("notify", "send_message")) == "on"
    assert SERVICE_STATE.get(("notify", "notify")) == "on"  # 既有面不漂
    assert ("notify", "send_message") not in DYNAMIC_SERVICES
    # shadow 层：notify 是 EXEMPT 域 ⇒ 走 EXEMPT verdict，⛔ 不伪造期望态
    assert "notify" in EXEMPT_DOMAINS
    assert "send_message" not in DEFAULT_EFFECTS
    # NL 渲染层（动词与 notify.notify 区分——反查表按「动词×domain」唯一消歧）
    assert af_nl._ACTION_VERBS.get("notify.send_message") == "发送消息"
    assert af_nl._ACTION_VERBS.get("notify.notify") == "发送通知"


# ── T3 扫描器闸（编译期 fail-fast 双向）──────────────────────────────
def test_t3_scanner_rejects_fabricated_play_text():
    # 黑盒臆造的 play_text 是实体名尾巴，⛔ 不是服务名 ⇒ build/sim 期即拒
    assert _service_unknown_codes("notify.play_text") == ["SERVICE_UNKNOWN"]


def test_t3b_scanner_accepts_send_message():
    assert _service_unknown_codes("notify.send_message") == []


# ── T4 词表真源闭合：notify.send_message 是认得域（不落"未知域 L2 保守"档）──
def test_t4_unrecognized_service_closed():
    assert unrecognized_service("notify.send_message") is None
    # 域在 _L0_DOMAINS ⇒ classify_action 落 L0（grant L1 放行；AF-835 现场口径）


# ── T5 affordance 契约（catalog 展示面＋扫描器词汇表同源）──────────────
def test_t5_affordance_contract():
    spec = DOMAIN_AFFORDANCE.get("notify")
    assert spec is not None, "notify 域必须进 DOMAIN_AFFORDANCE（否则静态闸不查 notify 服务）"
    assert set(spec["services"]) == NOTIFY_SERVICES, set(spec["services"])
    assert "play_text" not in spec["services"]
    merged = affordance_for("notify")
    assert set(merged["services"]) == NOTIFY_SERVICES
    # 全域隐含状态并入
    assert "unavailable" in merged["states"] and "unknown" in merged["states"]


# ── T6 反 pin 换样本后仍成立：play_text 确无 SERVICE_STATE 映射 ───────────
def test_t6_watch_unmodeled_sample_uses_play_text():
    # watch_f4 的 unmodeled 样本（AF-837 换）前提：play_text 无建模
    assert ("notify", "play_text") not in SERVICE_STATE
    # 且 send_message 已被本卡建模（旧样本失效的原因）
    assert ("notify", "send_message") in SERVICE_STATE


# ── T7 全仓词表对齐（内嵌跑四腿，防单侧漂移）──────────────────────────
def test_t7_word_table_alignment_all_legs():
    # 1) 非豁免域全覆盖
    modeled = SERVICE_STATE.keys() | DYNAMIC_SERVICES
    for domain, service in KNOWN_ACTIONS:
        if domain in EXEMPT_DOMAINS:
            continue
        assert (domain, service) in modeled, (domain, service)
    # 2) 豁免域至少 SERVICE_STATE 登记
    for domain, service in KNOWN_ACTIONS:
        if domain not in EXEMPT_DOMAINS:
            continue
        assert (domain, service) in SERVICE_STATE, (domain, service)
    # 3) DEFAULT_EFFECTS 覆盖所有非豁免 service
    runnable = {service for domain, service in KNOWN_ACTIONS if domain not in EXEMPT_DOMAINS}
    missing = runnable - set(DEFAULT_EFFECTS.keys()) - {"toggle"}
    assert not missing, missing
    # 4) NL 动词 ↔ KNOWN_ACTIONS 双向
    for verb_key in af_nl._ACTION_VERBS:
        domain, _, service = verb_key.partition(".")
        assert (domain, service) in KNOWN_ACTIONS, verb_key

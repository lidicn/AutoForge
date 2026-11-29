# -*- coding: utf-8 -*-
"""判据 · AF-835：黑盒建单服务名臆造（notify.play_text 不存在）· 2026-11-30。

卡面：`docs/任务卡_AF835_服务名臆造_20261130.md`（基线 v1.30.22=`de30fe6`）。

根因（三方实证）：`notify.play_text` 是书房小爱**实体名**（`notify.…_x08a_play_text_a_5_1`）
的尾巴字样，黑盒据实体名臆造了服务名；HA notify 域从未注册过 `play_text`（仅 4 枚内置），
HA 对不存在服务一律回 400 ⇒ 三轮建单 LIVE_RUN_EXECUTED verdict=failed。静态词表闸
（`_check_service_vocab_node`）只查 affordance 已登记域，notify 域不在表内 ⇒ 放行——
洞在执行面没有**运行时**服务注册表校验。

修法钉死的四句：
1. `live_run` 派发前对 HA 域动作查 `GET /api/services` 注册表：查无此 `domain.service`
   ⇒ **拒派**（fail-fast，⛔ 不发到 HA 才 400）；
2. 校验在授权闸**之前** ⇒ 不消耗授权（uses 不 bump）、不产生执行事件；
3. 报错含正确服务名建议（notify 域：`notify.send_message`＋entity_id 数组形状）；
4. 拒派落审计 `HA_SERVICE_UNREGISTERED`（⛔ 不静默）；注册表拉不到 ⇒ fail-open
   （校验器坏了不该把 HA 变成全拒；执行面如实报失败）。

全部离线：注册表取数桩 `HATransport`（⛔ 不出网）、执行 transport 桩；真机出声腿归 PM 窗。

样本注记（AF-837 同窗 CI 红修复）：臆造样本从 `notify.play_text` 换成 `notify.notify`
（注册表桩里故意缺席）——AF-837 词表前移后 play_text 在**静态扫描层**就被拒
（SERVICE_UNKNOWN），走不到本卡专测的**运行时**注册表校验；两层防线各测各的，
不让静态层替运行时层「通过」。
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

#: HA notify 域的内置真面（卡面三方实证：从未注册过 play_text）
NOTIFY_BUILTIN = ["mobile_app_iphone", "notify", "persistent_notification", "send_message"]
REGISTRY = {
    "notify": NOTIFY_BUILTIN,
    "light": ["turn_off", "turn_on", "toggle"],
    "switch": ["turn_off", "turn_on", "toggle"],
}
#: AF-837 同窗样本：注册表桩里缺席 notify.notify（它是 HA 内置真面，真实 HA 有）——
#: 专测运行时注册表校验层；静态层（词表有它）已由 AF-837 判据 T3b 覆盖。
REGISTRY_NO_NOTIFY = {
    "notify": ["mobile_app_iphone", "persistent_notification", "send_message"],
    "light": ["turn_off", "turn_on", "toggle"],
    "switch": ["turn_off", "turn_on", "toggle"],
}
HA_URL = "http://ha.test:8123"
ROOMS = {"notify.x08a": "书房", "light.lamp": "主卧室"}


def _room_of(entity_id: str) -> str:
    return ROOMS.get(str(entity_id), "")


class _FakeRegistryTransport:
    """取数腿桩：`_ha_service_registry` 内部构造 HATransport ⇒ 替成返回固定注册表的假类。"""

    def __init__(self, *a, **k):
        pass

    def list_services(self, timeout: float = 5.0):
        return json.loads(json.dumps(REGISTRY_NO_NOTIFY))


class _RecordingTransport:
    """执行面桩：记录派发的 (action, params)，返回成功——「派发了正确服务」到此为止。"""

    calls: list[tuple[str, dict]] = []

    def __call__(self, action, params):
        type(self).calls.append((str(action), dict(params or {})))
        from autoforge.af_adapters.base import CallResult
        return CallResult(success=True, data={"action": action}, error=None)

    def all_states(self):
        return {}

    def get_state(self, entity_id):
        return None


class _DeadRegistryTransport:
    """注册表拉取失败桩（fail-open 腿用）。"""

    def __init__(self, *a, **k):
        pass

    def list_services(self, timeout: float = 5.0):
        raise OSError("connection refused")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFORGE_LIVE_ENABLED", "1")
    monkeypatch.setenv("HA_LONG_LIVED_TOKEN", "srv-side-token")
    monkeypatch.setenv("AUTOFORGE_HA_URL", HA_URL)
    monkeypatch.setattr(svc, "HATransport", _FakeRegistryTransport)
    monkeypatch.setattr(svc, "LIVE_TRANSPORT_FACTORY", lambda ha_url, token: _RecordingTransport())
    monkeypatch.setattr(svc, "_grant_room_of", lambda store: _room_of)
    svc._HA_SERVICE_REGISTRY_CACHE.clear()
    store = GraphStore(str(tmp_path / "store"))
    gs = GrantStore(store.root / ".auth" / "grants.json")
    grant = gs.create(agent="agent-a", issued_by="owner", rooms=["书房", "主卧室"], action_risk="L1")
    yield {"store": store, "gs": gs, "grant": grant,
           "os": TaskOrderStore(store.root.joinpath(*ORDER_FILE_REL))}
    svc._HA_SERVICE_REGISTRY_CACHE.clear()


def _audit_rows(env):
    path = env["store"].root / DEPLOY_AUDIT_FILE
    if not path.is_file():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _run_live(env, action, params, entity="notify.x08a"):
    """直接调一次 live_run（订单路径共用同一条派发线）。"""
    ir = {
        "ir_version": "0.2.1", "id": "probe_1", "name": "probe", "version": 1, "mode": "single",
        "nodes": [
            {"id": "t1", "kind": "on", "name": "due",
             "trigger": {"type": "state", "entity_id": entity, "to": "on"}},
            {"id": "d1", "kind": "do", "name": "act", "adapter": "ha",
             "action": action, "params": params},
            {"id": "p1", "kind": "pass", "name": "done"},
        ],
        "edges": [{"from": "t1", "to": "d1", "kind": "then"},
                  {"from": "d1", "to": "p1", "kind": "then"}],
    }
    return svc.live_run(ir, [entity], [{"entity_id": entity, "state": "on"}],
                        confirm=True, store=env["store"],
                        grant_id=env["grant"]["grant_id"], caller="agent-a")


# ── T1 复现单：notify.play_text 执行前被拒，报错含建议 ────────────────────
def test_t1_fabricated_service_refused_before_dispatch(env):
    with pytest.raises(ServiceError) as ei:
        _run_live(env, "notify.notify", {"entity_id": "notify.x08a", "message": "hi"})
    msg = str(ei.value)
    # 样本＝notify.notify（注册表桩里故意缺席）：AF-837 词表前移后 play_text 样本
    # 会在静态扫描层先被拒（SERVICE_UNKNOWN），走不到本卡运行时校验 ⇒ 换注册表内
    # 缺席的合法形状服务名，专测运行时这条防线。
    assert "服务不存在" in msg and "notify.notify" in msg, msg
    assert "notify.send_message" in msg, msg
    # entity_id 数组形状建议在场（卡面点名）
    assert "entity_id" in msg and "数组" in msg
    assert ei.value.status == 400


# ── T2 拒派不消耗授权、不产生执行事件，审计留痕在案 ────────────────────────
def test_t2_refusal_consumes_no_grant_and_leaves_no_execution_event(env):
    with pytest.raises(ServiceError):
        _run_live(env, "notify.notify", {"entity_id": "notify.x08a"})
    fresh = env["gs"].get(env["grant"]["grant_id"])
    assert int(fresh["uses"]) == 0, fresh  # 校验在授权闸之前 ⇒ uses 不 bump
    rows = _audit_rows(env)
    assert "LIVE_RUN_EXECUTED" not in [r["type"] for r in rows], "拒派不许产生执行事件"
    refused = [r for r in rows if r["type"] == "HA_SERVICE_UNREGISTERED"]
    assert refused and refused[0]["data"]["refused_actions"] == ["notify.notify"], rows
    # 错误信息不泄露服务器路径
    blob = json.dumps(rows, ensure_ascii=False) + str(_audit_rows(env))
    assert str(env["store"].root) not in blob


# ── T3 真面照常派发：notify.send_message＋entity_id 数组（代码面到派发为止）──
def test_t3_send_message_with_entity_array_dispatches(env):
    _RecordingTransport.calls.clear()
    out = _run_live(env, "notify.send_message",
                    {"entity_id": ["notify.x08a"], "message": "hi"})
    assert out["dispatch_result"]["verdict"] == "executed", out["dispatch_result"]
    assert _RecordingTransport.calls, "动作应真实派发到 transport"
    action, params = _RecordingTransport.calls[0]
    assert action == "notify.send_message", _RecordingTransport.calls
    assert params.get("entity_id") == ["notify.x08a"], params
    # uses 恰计一次（授权放行的执行尝试）
    fresh = env["gs"].get(env["grant"]["grant_id"])
    assert int(fresh["uses"]) == 1, fresh


# ── T4 存量回归：注册表内的既有服务（notify.send_message / light.turn_on）不拒 ──
def test_t4_registered_legacy_services_still_dispatch(env):
    _RecordingTransport.calls.clear()
    # 样本用注册表桩**在场**的服务：T1/T2/T5/T7 专测缺席拒派（桩里 notify.notify 缺席），
    # 本腿反证「注册内的服务照常派发」——notify.send_message（真面，837 词表也收）。
    out = _run_live(env, "notify.send_message",
                    {"entity_id": ["notify.x08a"], "message": "hi"})
    assert out["dispatch_result"]["verdict"] == "executed", out["dispatch_result"]
    assert _RecordingTransport.calls[0][0] == "notify.send_message"


# ── T5 注册表拉不到 ⇒ fail-open 放行（执行面如实报，不是全拒）────────────
def test_t5_registry_fetch_failure_fails_open(env, monkeypatch):
    monkeypatch.setattr(svc, "HATransport", _DeadRegistryTransport)
    svc._HA_SERVICE_REGISTRY_CACHE.clear()
    out = _run_live(env, "notify.notify", {"entity_id": "notify.x08a", "message": "hi"})
    # 没有被校验拒掉：走到了执行面（transport 桩成功 ⇒ executed）
    assert out["dispatch_result"]["verdict"] == "executed", out["dispatch_result"]


# ── T6 非 HA 适配器动作不在校验射程 ─────────────────────────────────────
def test_t6_non_ha_actions_out_of_scope(env):
    graph = svc._load_ir({
        "ir_version": "0.2.1", "id": "tv_probe", "name": "tv", "version": 1, "mode": "single",
        "nodes": [
            {"id": "t1", "kind": "on", "name": "due",
             "trigger": {"type": "state", "entity_id": "media_player.tv", "to": "on"}},
            {"id": "d1", "kind": "do", "name": "act", "adapter": "tv",
             "action": "tv.power_on", "params": {}},
            {"id": "p1", "kind": "pass", "name": "done"},
        ],
        "edges": [{"from": "t1", "to": "d1", "kind": "then"},
                  {"from": "d1", "to": "p1", "kind": "then"}],
    })
    # 不抛＝tv 动作没有被 HA 注册表校验拦（tv 有自己的动作面）
    svc._refuse_unregistered_ha_services(
        graph, ha_url=HA_URL, token="t", store=env["store"])


# ── T7 订单面闭环：黑盒臆造建单 ⇒ 终态 failed＋error 含建议（对 AF-836 的拼图）──
def test_t7_order_with_fabricated_service_fails_with_advice(env):
    rec = svc.order_create(
        env["store"],
        steps=[{"adapter": "ha", "action": "notify.notify",
                "params": {"entity_id": "notify.x08a", "message": "hi"}}],
        agent="agent-a",
        output={"channels": ["mimo"], "text": "好了"},
        grant_id=env["grant"]["grant_id"],
        delay_s=0,
        caller="agent-a",
    )
    out = svc.order_tick(env["store"], now=rec["due_at"] + 1)
    result = out["results"][0]
    assert result["status"] == "failed", result
    assert "notify.send_message" in result["record"]["result"]["reason"], result
    rows = [r for r in _audit_rows(env) if r["type"] == "TASK_ORDER_FINISHED"]
    assert rows and rows[0]["data"]["status"] == "failed"
    assert "服务不存在" in rows[0]["data"]["error"]
    assert "notify.notify" in rows[0]["data"]["error"]
    # 拒派留痕双条：HA_SERVICE_UNREGISTERED（拒派事实）＋TASK_ORDER_FINISHED（订单终态）
    assert "HA_SERVICE_UNREGISTERED" in [r["type"] for r in _audit_rows(env)]


# ── T8 建议文案单元腿：非 notify 域只列可用服务，notify 域附形状建议 ────────
def test_t8_advice_text_shape():
    from autoforge.af_adapters.ha import ha_service_advice
    msg = ha_service_advice("notify.notify", REGISTRY)
    assert "服务不存在：notify.notify" in msg
    assert "notify.send_message" in msg and "数组" in msg
    other = ha_service_advice("light.dim_unknown", REGISTRY)
    assert "服务不存在：light.dim_unknown" in other
    assert "notify.send_message" not in other  # 非 notify 域不塞播报建议
    assert "turn_on" in other  # 域内可用服务清单在场


# ── T9 缓存有界腿（BOUNDED_CACHES 登记：cap/ttl/trim 三腿，判据 E 纯写不读也回收）──
def test_t9_registry_cache_is_capped_and_expired_without_reads(monkeypatch):
    monkeypatch.setattr(svc, "HATransport", _FakeRegistryTransport)
    svc._HA_SERVICE_REGISTRY_CACHE.clear()
    try:
        # TTL 过期腿：过期条在写路径被裁（纯写不读也回收）
        svc._HA_SERVICE_REGISTRY_CACHE["http://stale:8123"] = (0.0, {"x": ["y"]})
        svc._ha_service_registry(HA_URL, "t", now=10_000.0)
        assert "http://stale:8123" not in svc._HA_SERVICE_REGISTRY_CACHE
        # cap 腿：灌满 8 条后再写第 9 条 ⇒ 最旧被淘汰，条数永不超 cap
        cap = svc._HA_SERVICE_REGISTRY_CAP
        assert cap == 8
        svc._HA_SERVICE_REGISTRY_CACHE.clear()
        for i in range(cap + 3):
            svc._ha_service_registry(f"http://ha{i}.test:8123", "t", now=20_000.0 + i)
        assert len(svc._HA_SERVICE_REGISTRY_CACHE) == cap, svc._HA_SERVICE_REGISTRY_CACHE.keys()
        # 被淘汰的是最旧三条（ha0/ha1/ha2），最新条在场
        for gone in ("http://ha0.test:8123", "http://ha1.test:8123", "http://ha2.test:8123"):
            assert gone not in svc._HA_SERVICE_REGISTRY_CACHE
        assert "http://ha10.test:8123" in svc._HA_SERVICE_REGISTRY_CACHE
        # trim 单元腿：与注册表登记一致（cap/ttl/trim 名字真在模块里）
        assert callable(svc._trim_service_registry_cache)
        assert svc._HA_SERVICE_REGISTRY_TTL_S == 300.0
    finally:
        svc._HA_SERVICE_REGISTRY_CACHE.clear()

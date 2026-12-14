# -*- coding: utf-8 -*-
"""AF-851 判据 · approve 失败必须回滚 store、图的主键只能是 automation id（2026-12-14）。

**现场（AF-PM 亲核，不是推断）**：14:01 用授权码 approve 洗衣机 v4，watch 因协调锁起不来
（`watch: ok=false, reason=child_exited`），approve 整体却 ok=true；**store 没被回滚**——
盘上多出 `西门子洗衣机洗完提醒/v1.json`（按中文自动化名建的第二个目录），原图仍在
`af_wash_done/v3.json`。API 重启后 watch 把两份 id 相同、都 enabled 的图一起装进运行池，
15:14 v4 的「2W 持续 5 分钟」腿命中，客厅小爱播了「洗衣程序完成」——当时洗衣机一直待机 2W。

本判据钉三件（卡面 A/B/C）：

- A 回滚要覆盖 store：approve 装载失败（返回 ok=false / 抛异常两档）⇒ store 退回**字节状态**
  （新归档：目录不出现；既有归档：不多出版本、conf 字节还原、tags 还原），并且回执具名
  `store_rollback`（⛔ 不许把"回滚失败"写成"已回滚"）。
- B 主键只能是 automation id：同 id 换一个归档名落库 ⇒ 具名拒（`AUTOMATION_ID_CONFLICT`，409），
  ⛔ 不并存两份；历史遗留的双图在装载面按 id 去重（只装一份、确定性选择）并喊 ERROR。
- C 对账必须发现同 id 双图：`ir_reconcile_once` 落 `duplicate_automation_ids`/`store_consistent`，
  `/api/health` 的 watch 读数透传（旧读数只比 sha，双图并存时 `matches_store=true` 照样成立）。

**牙**（群规⑧）：A1–A3 真起 store、真走 `approve_pending`；B1–B2 真落两份；C1–C2 真跑对账；
变异见报告（摘回滚 / 摘冲突门 / 摘去重 / 摘 reconcile 读数 各必红）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from autoforge import af_live
from autoforge import af_service as svc
from autoforge.af_store import GraphStore


def _ir(aid: str = "af_wash_done", *, v: int = 1, lamp: str = "light.a") -> dict:
    return {
        "ir_version": "0.2.1", "id": aid, "name": "西门子洗衣机洗完提醒", "version": v,
        "mode": "single",
        "nodes": [
            {"id": "t1", "kind": "on",
             "trigger": {"type": "state", "entity_id": "binary_sensor.m"}},
            {"id": "d1", "kind": "do", "adapter": "light", "action": "turn_on",
             "params": {"entity_id": lamp}},
            {"id": "p1", "kind": "pass"},
        ],
        "edges": [{"from": "t1", "to": "d1", "kind": "then"},
                  {"from": "d1", "to": "p1", "kind": "then"}],
    }


def _submit(store: GraphStore, name: str, ir: dict) -> str:
    res = svc.submit_pending(store, "af_save", {"ir": ir, "name": name, "note": ""},
                             submitted_by="agent-a")
    return res["pending"]


# ── A：approve 装载失败 ⇒ store 字节回滚 ─────────────────────────────

def test_a1_new_archive_is_rolled_back_when_watch_fails(tmp_path, monkeypatch):
    """新归档：装载失败后盘上**不能出现**那个目录（现场那第二个中文名目录）。"""
    store = GraphStore(tmp_path)
    op_id = _submit(store, "af_wash_done", _ir())
    monkeypatch.setattr(svc, "_start_watch_impl",
                        lambda **kw: {"ok": False, "reason": "child_exited",
                                      "error": "子进程退出"})
    out = svc.approve_pending(store, op_id, reviewer="human-b")

    assert out["watch_ok"] is False
    assert out["store_rollback"] == "rolled_back", out
    assert out["deploy_state"] == "rolled_back", out
    assert not (tmp_path / "af_wash_done").exists(), "回滚没生效：新归档目录还在盘上"
    assert not (tmp_path / "af_wash_done.conf.json").exists(), "conf 残件也该收掉"
    assert store.history() == [], "回执说回滚了，但 store 里还读得到版本"
    # 回滚后待批重新入队，可重试（⛔ 白烧一枚授权码）
    assert out.get("pending_requeued"), out


def test_a2_existing_archive_rolls_back_to_previous_bytes(tmp_path, monkeypatch):
    """既有归档：只该删掉多出来的那一版，conf/tags 回到 approve 前那份字节。"""
    store = GraphStore(tmp_path)
    svc.save_graph(store, {"automations": [_ir(v=3)]}, "af_wash_done", tags=["prod"])
    conf_before = (tmp_path / "af_wash_done.conf.json").read_bytes()
    tags_before = store.get_tags("af_wash_done")
    versions_before = store.versions("af_wash_done")

    op_id = _submit(store, "af_wash_done", {"automations": [_ir(v=4)]})
    monkeypatch.setattr(svc, "_start_watch_impl",
                        lambda **kw: {"ok": False, "reason": "coord_lock_held_by_other",
                                      "code": "WATCH_COORD_LOCK_HELD", "error": "协调锁被持有"})
    out = svc.approve_pending(store, op_id, reviewer="human-b")

    assert out["store_rollback"] == "rolled_back", out
    assert store.versions("af_wash_done") == versions_before, (
        f"多出来的版本没删干净：{store.versions('af_wash_done')} vs {versions_before}"
    )
    assert (tmp_path / "af_wash_done.conf.json").read_bytes() == conf_before
    assert store.get_tags("af_wash_done") == tags_before


def test_a3_watch_exception_also_rolls_back(tmp_path, monkeypatch):
    store = GraphStore(tmp_path)
    op_id = _submit(store, "af_wash_done", _ir())

    def boom(**kw):
        raise RuntimeError("popen 炸了")

    monkeypatch.setattr(svc, "_start_watch_impl", boom)
    out = svc.approve_pending(store, op_id, reviewer="human-b")
    assert out["watch_ok"] is False and out["watch_code"] == "WATCH_START_EXCEPTION"
    assert out["store_rollback"] == "rolled_back"
    assert not (tmp_path / "af_wash_done").exists()


def test_a4_success_does_not_roll_back(tmp_path, monkeypatch):
    store = GraphStore(tmp_path)
    op_id = _submit(store, "af_wash_done", _ir())
    monkeypatch.setattr(svc, "_start_watch_impl", lambda **kw: {"ok": True, "pid": 4242})
    out = svc.approve_pending(store, op_id, reviewer="human-b")
    assert out["deploy_state"] == "applied" and out["store_rollback"] == "not_needed"
    assert store.versions("af_wash_done") == [1]


def test_a5_rollback_failure_is_reported_not_faked(tmp_path, monkeypatch):
    """回滚自己失败时⛔ 不许报 rolled_back（回执必须把两个事实分开说）。"""
    store = GraphStore(tmp_path)
    op_id = _submit(store, "af_wash_done", _ir())
    monkeypatch.setattr(svc, "_start_watch_impl",
                        lambda **kw: {"ok": False, "reason": "child_exited"})
    monkeypatch.setattr(store, "restore_write_state",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk read-only")))
    out = svc.approve_pending(store, op_id, reviewer="human-b")
    assert out["store_rollback"] == "not_rolled_back", out
    assert out["deploy_state"] == "stored_not_loaded"
    assert "disk read-only" in str(out.get("store_rollback_error"))


# ── B：主键只能是 automation id ─────────────────────────────────────

def test_b1_same_id_under_another_name_is_rejected(tmp_path):
    store = GraphStore(tmp_path)
    svc.save_graph(store, {"automations": [_ir(v=3)]}, "af_wash_done")
    with pytest.raises(svc.ServiceError) as ei:
        svc.save_graph(store, {"automations": [_ir(v=4)]}, "西门子洗衣机洗完提醒")
    assert ei.value.status == 409
    assert svc.AUTOMATION_ID_CONFLICT in str(ei.value)
    assert "af_wash_done" in str(ei.value), "拒因必须点名它和哪个归档撞了"
    dirs = sorted(p.name for p in tmp_path.iterdir() if p.is_dir())
    assert dirs == ["af_wash_done"], f"⛔ 不许并存第二份同 id 图：{dirs}"


def test_b2_approve_path_hits_the_same_gate(tmp_path, monkeypatch):
    """现场那条路是 approve（授权码直部署）⇒ 同一道门必须在那里也拦得住。"""
    store = GraphStore(tmp_path)
    svc.save_graph(store, {"automations": [_ir(v=3)]}, "af_wash_done")
    op_id = _submit(store, "西门子洗衣机洗完提醒", {"automations": [_ir(v=4)]})
    monkeypatch.setattr(svc, "_start_watch_impl", lambda **kw: {"ok": True, "pid": 1})
    with pytest.raises(svc.ServiceError) as ei:
        svc.approve_pending(store, op_id, reviewer="human-b")
    assert ei.value.status == 409 and svc.AUTOMATION_ID_CONFLICT in str(ei.value)


def test_b3_historical_duplicates_load_only_once(tmp_path, caplog):
    """历史遗留双图（绕过写闸直接 store.save）：装载面按 id 去重，确定性留主键正确那份。"""
    store = GraphStore(tmp_path)
    store.save(svc._load_ir({"automations": [_ir(v=3)]}), "af_wash_done")
    store.save(svc._load_ir({"automations": [_ir(v=4)]}), "西门子洗衣机洗完提醒")
    with caplog.at_level("ERROR"):
        merged = svc._build_merged_ir(store)
    autos = merged["automations"]
    assert len(autos) == 1, f"⛔ 同 id 双图一起进运行池：{[a['id'] for a in autos]}"
    assert autos[0]["version"] == 3, "应保留归档名==id 的那份（主键正确形状）"
    assert "MERGED_IR_DUPLICATE_ID" in caplog.text, caplog.text


# ── C：对账必须发现同 id 双图 ───────────────────────────────────────

def test_c1_reconcile_reports_duplicate_ids(tmp_path):
    store = GraphStore(tmp_path)
    store.save(svc._load_ir({"automations": [_ir(v=3)]}), "af_wash_done")
    store.save(svc._load_ir({"automations": [_ir(v=4)]}), "西门子洗衣机洗完提醒")
    rec, _entered, _recovered = af_live.ir_reconcile_once(str(tmp_path), "watch-sha", None)
    assert rec["duplicate_automation_ids"] == {
        "af_wash_done": ["af_wash_done", "西门子洗衣机洗完提醒"]
    }, rec
    assert rec["store_consistent"] is False


def test_c2_health_surfaces_the_duplicate_reading(tmp_path):
    store = GraphStore(tmp_path)
    store.save(svc._load_ir({"automations": [_ir(v=3)]}), "af_wash_done")
    store.save(svc._load_ir({"automations": [_ir(v=4)]}), "西门子洗衣机洗完提醒")
    rec, _e, _r = af_live.ir_reconcile_once(str(tmp_path), "watch-sha", None)
    (tmp_path / svc.WATCH_RECONCILE_FILE).write_text(
        json.dumps(dict(rec, checked_at="2999-01-01T00:00:00+00:00")), encoding="utf-8"
    )
    w = svc._watch_health(store)
    assert w["duplicate_automation_ids"], w
    assert w["store_consistent"] is False, w


def test_c3_clean_store_reports_no_duplicates(tmp_path):
    store = GraphStore(tmp_path)
    svc.save_graph(store, {"automations": [_ir()]}, "af_wash_done")
    rec, _e, _r = af_live.ir_reconcile_once(str(tmp_path), "watch-sha", None)
    assert rec["duplicate_automation_ids"] == {}
    assert rec["store_consistent"] is True
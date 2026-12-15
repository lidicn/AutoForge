# -*- coding: utf-8 -*-
"""AF-855 判据 · approve 场景起 watch 的免码判定与授权注入（2026-12-15，P1）。

**缺陷**：`forge watch` 对**文件里 automation id 逐条**判已部署 ⇒ approve 后新 watch 的
合并 IR 是「N 条旧＋1 条新」，新图尚无已 approve 归档 ⇒ 整个 watch 进程走「要码」族；
serve 起子进程没有 `AUTOFORGE_AUTH_CODE` 可注入 ⇒ `child_exited`。现场四次实证
（13:45/11:45/11:47/13:58 全 `APPROVE_WATCH_LOAD_FAILED`）。「升版能过、首批准必死」——
这正是第一条新自动化上线的必踩路径。

**修法（A＋B 组合，判据句）**：approve 本身就是 owner 的授权动作，**本次批准的对象**已
approve 即免码；该上下文由 serve 经 env `AUTOFORGE_APPROVED_NAME` 安全带给子进程
（⛔ 不上命令行、docker inspect 看不见）。人工 `forge watch` 不注入该键 ⇒ 逐条判原口径，
闸没拆。

**牙**：A1 是出资人验收句（新图首批准 ⇒ 起得来、零烧码）；A2 钉人工面不拆；A3 混合文件
（5 旧＋1 新）两条路径都要走过；A4 钉 env 通道与「不上命令行」；A5 钉 approve 已被回滚
（名字不在 store）时不许免码。变异：把判定改回逐条 ⇒ A1/A3b 必红。
"""

from __future__ import annotations

import os

import pytest
from typer.testing import CliRunner

from autoforge import af_service as svc
from autoforge.af_cli import _watch_targets_deployed, app
from autoforge.af_ir import Graph, load_automation
from autoforge.af_store import GraphStore

AUTO_TMPL = {
    "ir_version": "0.2.1", "version": 1, "mode": "single",
    "nodes": [
        {"id": "a1", "kind": "on", "trigger": {"type": "state", "entity_id": "binary_sensor.m", "to": "on"}},
        {"id": "d1", "kind": "do", "adapter": "mock", "action": "light.turn_on",
         "params": {"entity_id": "light.x"}},
    ],
    "edges": [{"from": "a1", "to": "d1", "kind": "then"}],
}


def _auto(aid: str) -> dict:
    """每条用**自己的**实体（否则合并 IR 会撞 ENTITY_WRITE_CONFLICT 闸，与 AF-855 无关）。"""
    return {
        **AUTO_TMPL, "id": aid, "name": aid,
        "nodes": [
            {"id": "a1", "kind": "on",
             "trigger": {"type": "state", "entity_id": f"binary_sensor.{aid}", "to": "on"}},
            {"id": "d1", "kind": "do", "adapter": "mock", "action": "light.turn_on",
             "params": {"entity_id": f"light.{aid}"}},
        ],
    }


def _graph(*aids: str) -> Graph:
    return Graph([load_automation(_auto(a)) for a in aids])


OLD5 = ("auto_washer", "auto_homecoming", "auto_lights", "auto_fan", "auto_ac")


def _store_with_old5(tmp_path) -> GraphStore:
    store = GraphStore(str(tmp_path / "s"))
    for aid in OLD5:
        store.save(_graph(aid), aid)
    return store


# ── A1：出资人验收句——新图首批准 ⇒ 免码起得来（合并 IR 是 5 旧＋1 新）──────────
#
# ★ 现场的病根形状：**归档名 ≠ IR 里的 automation id**（华人用户给自动化起的名字
# 「回家提醒」落成目录名，而 IR id 是 `auto_homecoming`）。approve 已落盘，但按 id 逐条
# `store.load(id)` 仍查不到 ⇒ 旧实现恒要走码族 ⇒ 首批准必死。A1 就按这个形状钉。

NEW_ID, NEW_ARCHIVE = "auto_reminder", "回家提醒"


def _store_with_new_approved(tmp_path) -> GraphStore:
    store = _store_with_old5(tmp_path)
    store.save(_graph(NEW_ID), NEW_ARCHIVE)  # 归档名 ≠ id —— 现场形状
    return store


def test_a1_first_approval_of_new_graph_is_free_code(tmp_path):
    store = _store_with_new_approved(tmp_path)
    merged = _graph(*OLD5, NEW_ID)  # 按 id 逐条判：auto_homecoming 查不到 ⇒ 旧实现 False
    ok_old_path, _why_old = _watch_targets_deployed(store, merged)
    assert ok_old_path is False, "前提：这份形状在旧口径下正是一定要码（现场 child_exited 的成因）"
    ok, why = _watch_targets_deployed(store, merged, approved_name=NEW_ARCHIVE)
    assert ok is True, why
    assert NEW_ARCHIVE in why
    # 出资人验收句：批准一条新自动化，不等码、不重启、直接生效


def test_a1b_name_self_claim_is_not_enough(tmp_path):
    """不是凭名字自称：上下文里的归档名必须**真的在 store 里**——A5 的反面。"""
    store = _store_with_old5(tmp_path)
    ok, why = _watch_targets_deployed(store, _graph(*OLD5, NEW_ID), approved_name=NEW_ARCHIVE)
    assert ok is False
    assert "不在 store" in why


# ── A2：人工 `forge watch` 一个未部署文件 ⇒ 仍然要码（闸没拆）──────────────────

def test_a2_manual_watch_of_undeployed_file_still_requires_code(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOFORGE_APPROVED_NAME", raising=False)
    monkeypatch.delenv("AUTOFORGE_AUTH_CODE", raising=False)
    root = tmp_path / "s"
    store = GraphStore(str(root))
    for aid in OLD5:
        store.save(_graph(aid), aid)
    ir_file = tmp_path / "new.json"
    import json
    ir_file.write_text(json.dumps(_auto("auto_newone")), encoding="utf-8")
    res = CliRunner().invoke(app, ["watch", str(ir_file), "--confirm",
                                   "--persist-dir", str(root), "--ha-url", "http://127.0.0.1:1"])
    assert res.exit_code != 0
    assert "需要授权码" in (res.stdout + (res.stderr or ""))


def test_a2b_manual_watch_of_deployed_file_is_free_code(tmp_path, monkeypatch):
    """原口径不误伤：全文件已部署的人工 watch 照旧免码。"""
    monkeypatch.delenv("AUTOFORGE_APPROVED_NAME", raising=False)
    root = tmp_path / "s"
    store = GraphStore(str(root))
    for aid in OLD5:
        store.save(_graph(aid), aid)
    ok, why = _watch_targets_deployed(store, _graph(*OLD5))
    assert ok is True, why


# ── A3：混合文件（5 旧＋1 新）两条路径都走过 ──────────────────────────────────

def test_a3_mixed_file_both_paths(tmp_path):
    store = _store_with_old5(tmp_path)
    merged = _graph(*OLD5, NEW_ID)
    # 人工路径（无 approve 上下文）：逐条判 ⇒ 新图不在 store ⇒ 要码
    ok_manual, why_manual = _watch_targets_deployed(store, merged)
    assert ok_manual is False
    assert NEW_ID in why_manual
    # approve 路径：本次批准的对象已在 store ⇒ 免码
    store.save(_graph(NEW_ID), NEW_ARCHIVE)
    ok_approve, _ = _watch_targets_deployed(store, merged, approved_name=NEW_ARCHIVE)
    assert ok_approve is True


# ── A4：env 通道——名字只进子进程 env，⛔ 不上命令行 ──────────────────────────

def test_a4_approved_name_goes_via_env_not_cmdline(tmp_path, monkeypatch):
    store_root = tmp_path / "s"
    store_root.mkdir(parents=True)
    captured: dict = {}

    class _FakeProc:
        pid = 4242

        def poll(self):
            return None

    def _fake_popen(cmd, **kw):
        captured["cmd"] = list(cmd)
        captured["env"] = dict(kw.get("env") or {})
        return _FakeProc()

    import subprocess
    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    # 探测会失败（没 sidecar）没关系：只核 cmd/env 的构造
    svc._start_watch_impl({"ir_version": "0.2.1", "automations": [_auto("auto_newone")]},
                          store_root=str(store_root), dry_live=False,
                          approved_name=NEW_ARCHIVE)
    assert captured["env"].get("AUTOFORGE_APPROVED_NAME") == NEW_ARCHIVE
    assert NEW_ARCHIVE not in " ".join(captured["cmd"]), "批准上下文不许进命令行（docker inspect）"


def test_a4b_no_context_means_no_env_key(tmp_path, monkeypatch):
    store_root = tmp_path / "s"
    store_root.mkdir(parents=True)
    captured: dict = {}

    class _FakeProc:
        pid = 4243

        def poll(self):
            return None

    def _fake_popen(cmd, **kw):
        captured["env"] = dict(kw.get("env") or {})
        return _FakeProc()

    import subprocess
    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    monkeypatch.delenv("AUTOFORGE_APPROVED_NAME", raising=False)
    svc._start_watch_impl({"ir_version": "0.2.1", "automations": [_auto("auto_x")]},
                          store_root=str(store_root), dry_live=False)
    assert "AUTOFORGE_APPROVED_NAME" not in captured["env"]


# ── A5：名字不在 store（approve 被回滚）⇒ 不许免码 ───────────────────────────

def test_a5_rolled_back_name_is_not_free_code(tmp_path):
    store = _store_with_old5(tmp_path)
    ok, why = _watch_targets_deployed(store, _graph(*OLD5, NEW_ID), approved_name=NEW_ARCHIVE)
    assert ok is False
    assert "不在 store" in why


def test_a5b_empty_graph_never_free_code(tmp_path):
    store = _store_with_old5(tmp_path)
    ok, _ = _watch_targets_deployed(store, Graph([]), approved_name=NEW_ARCHIVE)
    assert ok is False


# ── A6：approve_pending → _start_watch_impl 的 approved_name 真被传下去 ───────

def test_a6_approve_pending_passes_the_archive_name(tmp_path, monkeypatch):
    root = tmp_path / "s"
    store = GraphStore(str(root))
    for aid in OLD5:
        store.save(_graph(aid), aid)
    from autoforge.af_pending import PendingStore
    ps = PendingStore(store.root)
    op = ps.submit(
        "t_save",
        {"kind": "graph", "name": NEW_ARCHIVE, "ir": _auto(NEW_ID),
         "note": "", "tags": [], "expect_version": None, "owner": ""},
        summary="新增回家提醒", blast_radius={"adds": [NEW_ID]}, submitted_by="agent",
    )
    seen: dict = {}

    def _fake_impl(ir, store_root=None, dry_live=True, approved_name=None):
        seen["approved_name"] = approved_name
        seen["ir_autos"] = len((ir or {}).get("automations") or [])
        return {"ok": True}

    monkeypatch.setattr(svc, "_start_watch_impl", _fake_impl)
    res = svc.approve_pending(store, op.op_id, reviewer="owner")
    assert res.get("watch_ok") is True
    assert seen["approved_name"] == res.get("name") == NEW_ARCHIVE
    assert seen["ir_autos"] == len(OLD5) + 1  # 合并 IR 确实是 5 旧＋1 新


# ── A7：子进程侧（真 CLI）按 env 上下文免码 ─────────────────────────────────

def test_a7_child_cli_honours_env_context(tmp_path, monkeypatch):
    root = tmp_path / "s"
    store = _store_with_new_approved(tmp_path)
    import json
    merged = {"ir_version": "0.2.1",
              "automations": [_auto(a) for a in (*OLD5, NEW_ID)]}
    ir_file = tmp_path / "merged.json"
    ir_file.write_text(json.dumps(merged), encoding="utf-8")
    monkeypatch.setenv("AUTOFORGE_APPROVED_NAME", NEW_ARCHIVE)
    monkeypatch.delenv("AUTOFORGE_AUTH_CODE", raising=False)
    res = CliRunner().invoke(app, ["watch", str(ir_file), "--confirm",
                                   "--persist-dir", str(root), "--ha-url", "http://127.0.0.1:1"])
    out = res.stdout + (res.stderr or "")
    assert "第五面免码" in out, out
    assert "需要授权码" not in out

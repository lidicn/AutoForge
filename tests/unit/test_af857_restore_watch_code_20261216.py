"""AF-857 判据：serve 重启恢复路径的第五面免码（无人值守恢复特例补齐）。

现场（2026-12-16 v1.30.36 部署重启）：serve 启动恢复路径起 `forge watch` 子进程，
子进程第五面按 automation id 逐条查 store，而 `homecoming`/`homecoming_lux_light`
的归档名是「回家场景」「回家_照度开灯」≠ id ⇒ 查不到 ⇒ 要码 ⇒ 子进程 exit
（watch.log `[监听启动被拒]`）⇒ watch 恢复 ok=False ⇒ 全部自动化停摆。
AF-855 只给 approve 链路注入了 `AUTOFORGE_APPROVED_NAME`，恢复路径漏接。

修法：`_restore_watch_after_restart` 经 `_start_watch_impl(restore_context=True)`
给子进程 env 注入 `AUTOFORGE_RESTORE_WATCH=1`（⛔ 不上命令行）；子进程第五面判定
新增恢复场景支——按 store 归档目录扫描建 id → 归档名映射（不新增数据面）逐条判；
`archived` 标签/被删/坏记录的归档不进映射（fail-closed）；手工 watch（env 无键）
与人工逐条口径零变化。
"""
from __future__ import annotations

import copy
import inspect
import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from autoforge import af_service as svc  # noqa: E402
from autoforge.af_cli import _watch_targets_deployed  # noqa: E402
from autoforge.af_ir import load_graph  # noqa: E402
from autoforge.af_store import GraphStore  # noqa: E402


# ── 测试仓（归档名 ≠ automation id 的现场形状）────────────────────────────


def _auto(aid: str) -> dict:
    """最小合法 automation IR（schema 过闸即可，行为面与本卡无关）。"""
    return {
        "id": aid,
        "name": aid,
        "ir_version": "0.3.0",
        "version": 1,
        "mode": "single",
        "trigger": {"type": "manual"},
        "nodes": [{"id": "n1", "kind": "set", "var": "x", "value": 1}],
        "edges": [],
    }


@pytest.fixture()
def store_with_renamed_archives(tmp_path: Path):
    """store：`homecoming` 存「回家场景」（名字 ≠ id），`af_wash_done` 名字 == id。"""
    st = GraphStore(str(tmp_path))
    st.save(load_graph(_auto("homecoming")), "回家场景")
    st.save(load_graph(_auto("af_wash_done")), "af_wash_done")
    merged = load_graph({"version": 1, "automations": [_auto("homecoming"), _auto("af_wash_done")]})
    return st, merged


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("AUTOFORGE_RESTORE_WATCH", raising=False)


# ── R1：恢复场景免码（主靶心——现场形状）──────────────────────────────────


def test_r1_restore_mode_frees_renamed_archives(store_with_renamed_archives, monkeypatch):
    st, merged = store_with_renamed_archives
    monkeypatch.setenv("AUTOFORGE_RESTORE_WATCH", "1")
    ok, why = _watch_targets_deployed(st, merged)
    assert ok is True
    assert "AF-857 恢复场景" in why
    assert "回家场景" in why  # 映射把 id 兜到了真实归档名


def test_r1b_restore_mode_frees_normal_archives(store_with_renamed_archives, monkeypatch):
    """名字 == id 的常规形状在恢复场景同样免码（同一条语义，不是特例堆叠）。"""
    st, _ = store_with_renamed_archives
    only_normal = load_graph(_auto("af_wash_done"))
    monkeypatch.setenv("AUTOFORGE_RESTORE_WATCH", "1")
    ok, why = _watch_targets_deployed(st, only_normal)
    assert ok is True
    assert "恢复场景" in why


# ── R2：无恢复旗（手工 watch）口径零变化 ──────────────────────────────────


def test_r2_manual_watch_without_flag_still_needs_code(store_with_renamed_archives):
    st, merged = store_with_renamed_archives
    ok, why = _watch_targets_deployed(st, merged)
    assert ok is False
    assert "homecoming" in why  # 逐条判在归档名 ≠ id 形状上仍拦（口径不变）


def test_r2b_flag_off_not_just_unset(monkeypatch, tmp_path):
    """旗读取用 .strip()——空串与乱值不进恢复支（"1 " 带 trailing 空格按宽松读端算开）。

    用「归档名 ≠ id」的形状：只有恢复支能免码，人工支必拦 ⇒ 哪些值进了恢复支一目了然。
    """
    st = GraphStore(str(tmp_path))
    st.save(load_graph(_auto("homecoming")), "回家场景")
    graph = load_graph(_auto("homecoming"))
    for val in ("", "true", "1 ", "0", "yes"):
        monkeypatch.setenv("AUTOFORGE_RESTORE_WATCH", val)
        ok, _why = _watch_targets_deployed(st, graph)
        # 判定侧 .strip()=="1"——"1 " 算开（宽松读端是既有口径），其余一律不进恢复支
        if val.strip() == "1":
            assert ok is True
        else:
            assert ok is False


# ── R3：fail-closed——archived 标签/被删/坏记录不算已部署 ─────────────────


def test_r3_archived_tag_still_needs_code(store_with_renamed_archives, monkeypatch):
    st, merged = store_with_renamed_archives
    st.set_tags("af_wash_done", ["archived"])
    monkeypatch.setenv("AUTOFORGE_RESTORE_WATCH", "1")
    ok, why = _watch_targets_deployed(st, merged)
    assert ok is False
    assert "af_wash_done" in why


def test_r3b_deleted_archive_still_needs_code(store_with_renamed_archives, monkeypatch):
    st, merged = store_with_renamed_archives
    shutil.rmtree(st._dir("af_wash_done"))
    monkeypatch.setenv("AUTOFORGE_RESTORE_WATCH", "1")
    ok, why = _watch_targets_deployed(st, merged)
    assert ok is False
    assert "af_wash_done" in why


def test_r3c_unreadable_archive_still_needs_code(store_with_renamed_archives, monkeypatch):
    """坏记录（JSON 撑破）不进映射 ⇒ 要码，⛔ 不算已部署。"""
    st, merged = store_with_renamed_archives
    (st._dir("af_wash_done") / "v1.json").write_text("{broken", encoding="utf-8")
    monkeypatch.setenv("AUTOFORGE_RESTORE_WATCH", "1")
    ok, why = _watch_targets_deployed(st, merged)
    assert ok is False
    assert "af_wash_done" in why


def test_r3d_missing_id_in_restore_mode_needs_code(store_with_renamed_archives, monkeypatch):
    """恢复 IR 里多出 store 完全没有的 id ⇒ 要码（fail-closed，⛔ 不许部分放行）。"""
    st, _ = store_with_renamed_archives
    merged = load_graph({"version": 1, "automations": [_auto("homecoming"), _auto("ghost")]})
    monkeypatch.setenv("AUTOFORGE_RESTORE_WATCH", "1")
    ok, why = _watch_targets_deployed(st, merged)
    assert ok is False
    assert "ghost" in why


# ── R4：注入链——仅恢复路径带旗，其余路径零变化 ───────────────────────────


def test_r4_restore_wrapper_passes_context():
    src = inspect.getsource(svc._restore_watch_after_restart)
    assert "restore_context=True" in src


def test_r4b_public_start_watch_has_no_flag():
    src = inspect.getsource(svc.start_watch)
    assert "restore_context" not in src


def test_r4c_approve_chain_has_no_flag():
    """approve 链路传的是 approved_name（AF-855），⛔ 不传恢复旗。"""
    src = inspect.getsource(svc.approve_pending)
    assert "restore_context" not in src


def test_r4d_env_key_not_on_cmdline():
    src = inspect.getsource(svc._start_watch_impl)
    assert 'child_env["AUTOFORGE_RESTORE_WATCH"] = "1"' in src
    for chunk in ("AUTOFORGE_RESTORE_WATCH=", "--restore"):
        assert chunk not in _cmd_literal(src)


def _cmd_literal(src: str) -> list[str]:
    """粗取 _start_watch_impl 里 cmd 列表的字面段（只判不含旗）。"""
    out = []
    for line in src.splitlines():
        s = line.strip()
        if s.startswith('"forge"') or s.startswith('"--') or s.startswith('cmd = ['):
            out.append(s)
    return out


# ── R5：判定函数契约——恢复支读 env 而非参数，人工支 store.load 逐条 ───────


def test_r5_gate_reads_env_not_new_params(store_with_renamed_archives, monkeypatch):
    """恢复支不得改 `_watch_targets_deployed` 签名（人工/approve 调用点零适配）。"""
    sig = inspect.signature(_watch_targets_deployed)
    assert list(sig.parameters) == ["store", "graph", "approved_name"]


def test_r5b_empty_graph_deny(store_with_renamed_archives, monkeypatch):
    st, _ = store_with_renamed_archives
    monkeypatch.setenv("AUTOFORGE_RESTORE_WATCH", "1")
    empty = load_graph({"version": 1, "automations": []})
    ok, _why = _watch_targets_deployed(st, empty)
    assert ok is False


# ── 变异锚（R9）：旗名换掉 ⇒ R 系判据必须红 ───────────────────────────────


def test_r9_env_key_literal_pinned():
    """env 键与旗字面是两条链的契约点（service 注入 ↔ cli 读取），防单侧改名静默断链。"""
    src_cli = inspect.getsource(_watch_targets_deployed)
    assert 'os.environ.get("AUTOFORGE_RESTORE_WATCH"' in src_cli
    src_svc = inspect.getsource(svc._start_watch_impl)
    assert 'child_env["AUTOFORGE_RESTORE_WATCH"] = "1"' in src_svc


# ── R6：恢复场景理由串可读（回执/日志读得出为什么）────────────────────────


def test_r6_reason_names_dc_semantics(store_with_renamed_archives, monkeypatch):
    st, merged = store_with_renamed_archives
    monkeypatch.setenv("AUTOFORGE_RESTORE_WATCH", "1")
    ok, why = _watch_targets_deployed(st, merged)
    assert "DCD 20261031 §2.2" in why


# ── AF-858（W60）：enable 对账拉起（_ensure_watcher）同族补旗 ───────────────


def test_e1_ensure_watcher_passes_restore_context():
    """enable 对账拉起与恢复路径同族：必须传 restore_context=True（复用同一条判定）。"""
    src = inspect.getsource(svc._ensure_watcher)
    assert "restore_context=True" in src


def test_e1b_ensure_watcher_no_second_gate_logic():
    """⛔ 不另造第二套判定：_ensure_watcher 里不得出现 env 旗名或映射逻辑——
    判定只活在一处（_watch_targets_deployed）。"""
    src = inspect.getsource(svc._ensure_watcher)
    assert "AUTOFORGE_RESTORE_WATCH" not in src
    assert "id_map" not in src


def test_e1c_restore_gate_covers_renamed_archive_end_to_end(store_with_renamed_archives, monkeypatch):
    """端到端形状：enable 对账合并 IR（含「回家场景」）在恢复支下免码——
    与 serve 恢复走同一支（复用判定，行为一致）。"""
    st, merged = store_with_renamed_archives
    monkeypatch.setenv("AUTOFORGE_RESTORE_WATCH", "1")
    ok, why = _watch_targets_deployed(st, merged)
    assert ok is True
    assert "回家场景" in why

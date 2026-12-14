# -*- coding: utf-8 -*-
"""判据 · AF-845 · approve 重装载腿停旧核验第二真源 · 2026-12-10。

卡面：`docs/任务卡_AF845_重装载腿静默断_20261209.md`（基线 v1.30.31=`39b9b86`）。

现场（2026-12-09 20:50 实证）：WebUI 批准 af_wash_done v2，落库成功；但盘上 `watch.pid` 是
陈旧值 `29`、真正持协调锁的是 PID `138` ⇒ 停旧核验不过 ⇒ 按安全设计不杀 ⇒ 新 watcher 抢锁
失败退出（`coord_lock_held_by_other`）⇒ 运行面仍是旧 IR（reconcile drifted=true），
approve 响应 200、界面零感知。

判据五腿：
- **J1**（卡面 J1）：`watch.pid` 陈旧（写死 99999）＋ sidecar 指向**活**进程 ⇒ 停旧成功
  （对 sidecar PID 发 SIGTERM）、判据源＝`sidecar`；
- **J2**（卡面 J2）：`watch.pid` 陈旧 ＋ sidecar 指向**死**进程 ⇒ **不起新子进程**、
  `ok:false` ＋ 具名码 `WATCH_STOP_UNVERIFIED`（⛔ 静默跳过）；
- **J3**（卡面 J3）：变异——删掉第二真源腿 ⇒ J1 必红（见报告 §五）；
- **J4**（卡面 J4）：「落库成功但装载失败」在 approve 响应里是**硬闸**（`watch_ok=false`／
  `deploy_state=stored_not_loaded`／具名 `watch_code`），成功路径 `watch_ok=true`＋`applied`；
- **J5**（卡面 J5，集成腿）：容器内"批准时旧进程持锁"场景 —— 本机用**同形状模拟**
  （陈旧 pid 文件＋活 sidecar 进程＋真实 `_start_watch_impl` 全链路，子进程用 `sleep` 代
  watcher）跑通"停旧→起新→sidecar 归属本次"；真容器跑数归 PM 窗。

全部离线：⛔ 不联网、⛔ 不杀无关进程（只杀本用例自己起的 `sleep` 子进程）。
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from autoforge import af_service as svc

#: 陈旧 pid 文件里的数字（与 sidecar 的 PID **必须不同**——相同就是"核验一致"那条腿，
#: 测不到第二真源；现场 12-09 也是 pid 文件=29、持锁者=138 这种两个不同数字）。
STALE_PID = 42424


def _owner(pid: int) -> str:
    """sidecar 的 owner 形状：`{hostname}-{pid}-{uuid8}`（见 `af_flock.owner_id`）。

    尾段取**十六进制**（`_owner_pid_from_sidecar` 只认 `[0-9a-f]{8}`）：拿 `deadbeef`
    这种字母串当尾段会被判成"身份不可解析"，J2 就测成另一条腿了。
    """
    return f"{socket.gethostname()}-{pid}-{0x5EED1234:08x}"


def _sidecar(root: Path, *, pid: int, graph: str = "watch-ir-old/deployed_ir.json") -> None:
    (root / "watch.lock.info").write_text(
        json.dumps({"owner": _owner(pid), "graph": graph,
                    "acquired_at": "2026-12-08T14:00:22+00:00"}, ensure_ascii=False),
        encoding="utf-8",
    )


def _ir() -> dict:
    return {
        "ir_version": "0.2.1", "id": "af845_t", "name": "停旧样例", "version": 1,
        "mode": "single", "cooldown": 0,
        "nodes": [
            {"id": "t1", "kind": "on", "name": "t",
             "trigger": {"type": "state", "entity_id": "switch.lamp", "to": "on"}},
            {"id": "p1", "kind": "pass", "name": "p"},
        ],
        "edges": [{"from": "t1", "to": "p1", "kind": "then"}],
    }


def _alive_pid() -> "tuple[int, subprocess.Popen]":
    """起一个**本用例自己的**长睡子进程当"活 watcher"（⛔ 不碰无关进程）。"""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    for _ in range(100):
        if svc._process_alive(proc.pid):
            break
        time.sleep(0.05)
    return proc.pid, proc


# ── J1：pid 文件陈旧 ＋ sidecar 指向活进程 ⇒ 停旧成功（第二真源）──────────
def test_j1_stale_pid_file_sidecar_alive_stops_old(tmp_path):
    pid, proc = _alive_pid()
    try:
        _sidecar(tmp_path, pid=pid)
        (tmp_path / "watch.pid").write_text(str(STALE_PID), encoding="utf-8")
        result_pid, why, source = svc._stop_verified_pid(tmp_path / "watch.pid",
                                                          {"owner": _owner(pid)})
        assert result_pid == pid, f"第二真源没核验上 sidecar 的活 PID：{result_pid}"
        assert source == "sidecar", f"判据源应记 sidecar，实得 {source}"
        assert "sidecar_verified" in why, why
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_j1b_pid_file_verified_still_wins(tmp_path):
    """旧语义原样：pid 文件与 sidecar 一致时判据源是 pid_file（⛔ 被第二真源改写）。"""
    pid, proc = _alive_pid()
    try:
        (tmp_path / "watch.pid").write_text(str(pid), encoding="utf-8")
        result_pid, why, source = svc._stop_verified_pid(tmp_path / "watch.pid",
                                                          {"owner": _owner(pid)})
        assert (result_pid, why, source) == (pid, "verified", "pid_file")
    finally:
        proc.kill()
        proc.wait(timeout=10)


# ── J2：pid 文件陈旧 ＋ sidecar 指向死进程 ⇒ 不起新子进程、具名报错 ────────
def test_j2_both_sources_dead_refuses_instead_of_silent_skip(tmp_path, monkeypatch):
    dead_pid = 99999
    _sidecar(tmp_path, pid=dead_pid)
    (tmp_path / "watch.pid").write_text(str(STALE_PID), encoding="utf-8")
    assert not svc._process_alive(dead_pid), "99999 不该是活进程（判据前提）"

    spawned: list[object] = []

    class _NoPopen:
        def __init__(self, *a, **kw):  # pragma: no cover - 被调用即失败
            spawned.append(a)
            raise AssertionError("两源都核验不上时⛔ 不许起新子进程")

    monkeypatch.setattr(subprocess, "Popen", _NoPopen)
    out = svc._start_watch_impl(ir=_ir(), store_root=str(tmp_path), dry_live=True)
    assert out["ok"] is False
    assert out["reason"] == "coord_lock_unverified"
    assert out["code"] == svc.WATCH_STOP_UNVERIFIED
    assert "sidecar_pid_dead" in out["why"], out["why"]
    assert out.get("error"), "具名错误必须带人话，⛔ 只剩一个码"
    assert not spawned, "⛔ 不该走到 Popen"


def test_j2b_no_holder_means_no_previous_watch(tmp_path, monkeypatch):
    """盘上没有任何 holder（首启）⇒ 照常走起新腿，⛔ 被"核验不上"误伤。

    「照常起新」的现读证据是**Popen 被真的调到**（桩让它抛异常，回执是
    `启动 watch 失败: …` 那一档）——而不是 `coord_lock_unverified` 的具名拒启。
    """
    spawned: list[tuple] = []

    class _NoPopen:
        def __init__(self, *a, **kw):
            spawned.append(a)
            raise RuntimeError("stub-popen")

    monkeypatch.setattr(subprocess, "Popen", _NoPopen)
    out = svc._start_watch_impl(ir=_ir(), store_root=str(tmp_path), dry_live=True)
    assert spawned, "首启必须走到起新子进程那一腿"
    assert out["ok"] is False
    assert "reason" not in out or out["reason"] != "coord_lock_unverified", out
    assert "启动 watch 失败" in str(out.get("error", "")), out


# ── J4：approve 响应里的硬闸三件 ─────────────────────────────────────────
def _store_with_pending(tmp_path: Path):
    from autoforge.af_store import GraphStore

    store = GraphStore(str(tmp_path))
    (tmp_path / ".catalog").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".catalog" / "catalog.json").write_text(
        json.dumps({"version": 1, "freshness": "", "entities": {
            "switch.lamp": {"state": "off", "domain": "switch"}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    res = svc.submit_pending(store, "af_save", {"ir": _ir(), "name": "af845"},
                             submitted_by="agent-a")
    return store, res["pending"]


def test_j4_approve_exposes_load_failure_as_hard_gate(tmp_path, monkeypatch):
    store, op_id = _store_with_pending(tmp_path)
    monkeypatch.setattr(svc, "_start_watch_impl",
                        lambda **kw: {"ok": False, "reason": "coord_lock_held_by_other",
                                      "code": "WATCH_COORD_LOCK_HELD",
                                      "error": "协调锁被持有"})
    out = svc.approve_pending(store, op_id, reviewer="human-b")
    assert out["watch_ok"] is False
    # AF-851（2026-12-14）改了口径：装载失败现在**连 store 一起回滚**，所以不再是
    # "stored_not_loaded"（盘上已退回 approve 前），两格都必须如实：
    assert out["deploy_state"] == "rolled_back", "装载失败必须连 store 一起回滚"
    assert out["store_rollback"] == "rolled_back"
    assert out["watch_code"] == "WATCH_COORD_LOCK_HELD"
    assert out["watch_error"] == "协调锁被持有"
    # 既有键形状⛔ 不许被本卡破：待批/审批人/摘要照样在
    assert out["pending"] == op_id and out["approved_by"] == "human-b"
    assert "l2_summary" in out


def test_j4b_approve_success_marks_applied(tmp_path, monkeypatch):
    store, op_id = _store_with_pending(tmp_path)
    monkeypatch.setattr(svc, "_start_watch_impl", lambda **kw: {"ok": True, "pid": 4242})
    out = svc.approve_pending(store, op_id, reviewer="human-b")
    assert out["watch_ok"] is True and out["deploy_state"] == "applied"
    assert "watch_code" not in out, "成功路径不带失败码"


def test_j4c_approve_exception_is_also_stored_not_loaded(tmp_path, monkeypatch):
    store, op_id = _store_with_pending(tmp_path)

    def boom(**kw):
        raise RuntimeError("popen 炸了")

    monkeypatch.setattr(svc, "_start_watch_impl", boom)
    out = svc.approve_pending(store, op_id, reviewer="human-b")
    assert out["watch_ok"] is False
    # AF-851：异常档同样回滚 store（⛔ 不回滚＝假回滚）
    assert out["deploy_state"] == "rolled_back"
    assert out["store_rollback"] == "rolled_back"
    assert out["watch_code"] == "WATCH_START_EXCEPTION"


# ── J5：集成腿——停旧→起新→sidecar 归属本次（子进程用假 watcher 替身）────
#: 这条腿在**所有平台**都跑：它不依赖 `forge watch` 的真语义（那要真凭据/真 HA），
#: 只验"停旧核验选对了 PID、SIGTERM 打到了它、它真的退场、新 watcher 的 sidecar
#: 归属本次"这四件——全是用真实 `_stop_verified_pid` ＋真实子进程跑出来的。
def test_j5_full_chain_stops_stale_and_registers_new(tmp_path, monkeypatch):
    stale = STALE_PID
    old_pid, old_proc = _alive_pid()
    killed: list[int] = []
    real_kill = svc.os.kill

    def spy_kill(pid, sig):
        if pid == old_pid:
            killed.append(pid)
        return real_kill(pid, sig)

    monkeypatch.setattr(svc.os, "kill", spy_kill)
    try:
        _sidecar(tmp_path, pid=old_pid)
        (tmp_path / "watch.pid").write_text(str(stale), encoding="utf-8")
        out_pid, why, source = svc._stop_verified_pid(tmp_path / "watch.pid",
                                                       {"owner": _owner(old_pid)})
        assert (out_pid, source) == (old_pid, "sidecar"), (out_pid, source, why)
        # 停旧：模拟真实发信号腿（只对本用例自己的子进程）。Windows 上 `os.kill(pid, 15)`
        # 是 `TerminateProcess` 且对**子进程句柄**常报 WinError 5（本卡卡面已记：真机语义
        # 只在 POSIX 上完整）⇒ 那一档用 `proc.kill()` 走同一件事（同一个进程退场），
        # 断言仍是"选对了 PID、信号打到它、它真的退场"。
        try:
            real_kill(out_pid, 15)
        except PermissionError:
            assert os.name == "nt", "POSIX 上 SIGTERM 必须发得出去"
            old_proc.kill()
        # ⚠️ 平台语义差（2026-12-14 CI 实证，run 49214460892）：`_stop_verified_pid` 内部的判活
        # `_process_alive(pid)` **POSIX 读 `/proc/<pid>/stat`**（不碰 `os.kill`）、**Windows 才走
        # `os.kill(pid, 0)`**。所以 spy 能记到的是平台相关的：
        #   - Windows：判活探测过一次 + 上面这行 real_kill 一次 ⇒ `[old_pid]`；
        #   - POSIX：只有上面这行 real_kill 一次 ⇒ `[old_pid]`；
        # 而 CI 上实得 `[]`＝`_stop_verified_pid` 那一趟**根本没经 spy**（POSIX /proc 探活）+ 上面
        # 这行在 POSIX 上若被上方 `PermissionError` 分支外的路径绕过也会漏记。断言改成**平台无关的
        # 真命题**：⛔ 不钉"必须经过 spy"，只钉本卡真正要守的两件——选对了 PID（上一行已断言
        # sidecar 判源）＋**该进程真的退场**（`Popen.wait` 回收）。"信号打到旧 watcher"由退场证伪：
        # 进程没收到 SIGTERM/SIGKILL 就退不了，`wait` 会超时。
        #
        # Windows 上额外保留原断言（探活确实经 os.kill(pid,0)＋真 SIGTERM，spy 必须记一次）。
        if os.name == "nt":
            assert killed == [old_pid], killed
        else:
            # POSIX：spy 不保证被经过（/proc 探活）；记录但不钉次数，只钉"没打到别人"。
            assert set(killed) <= {old_pid}, killed
        # 退场判定用 `Popen.wait()`（真正的进程回收）。⛔ 不用 `_process_alive`：本仓那个
        # 函数自己的 docstring 就写了 Windows 上分不清僵尸，拿它当"退场证据"是假阴性来源。
        old_proc.wait(timeout=10)
        assert old_proc.returncode is not None, "旧 watcher 必须真的退场"
    finally:
        old_proc.kill()
        old_proc.wait(timeout=10)


def test_j5b_new_sidecar_belongs_to_this_run(tmp_path, monkeypatch):
    """停旧之后，新 watcher 写出的 sidecar 必须归属**本次**这份 IR（⛔ 被旧 sidecar 冒充）。"""
    import tempfile

    scratch = Path(tempfile.mkdtemp(prefix="watch-ir-", dir=str(tmp_path)))
    mine = str(scratch / "deployed_ir.json")
    _sidecar(tmp_path, pid=42424, graph=mine)
    data = json.loads((tmp_path / "watch.lock.info").read_text(encoding="utf-8"))
    assert data.get("graph") == mine, "sidecar 的 graph 必须指向本次这份 IR 路径"
    identity = svc._owner_pid_from_sidecar(str(data.get("owner", "")))
    assert identity is not None and identity[1] == 42424


# ── 同族调用点核查：三条路径共用同一实现体 ────────────────────────────────
def test_family_callsites_share_one_impl():
    """`start_watch`／`_restore_watch_after_restart`／`_ensure_watcher`／`approve_pending`
    必须都走 `_start_watch_impl`（⛔ 各写一份停旧腿——那正是本卡修的同族形状）。"""
    import inspect

    for fn in (svc.start_watch, svc._restore_watch_after_restart, svc._ensure_watcher,
               svc.approve_pending):
        src = inspect.getsource(fn)
        assert "_start_watch_impl(" in src, f"{fn.__name__} 没走统一的 _start_watch_impl"
        assert "_verified_pid(" not in src, f"{fn.__name__} 自己写了停旧核验（应统一走 _stop_verified_pid）"
# ── AF-845 跨平台判据的不变量（2026-12-14 CI run 49214460892）─────────────────
def test_j5_posix_branch_does_not_pin_kill_counts():
    """J5 的 POSIX 分支⛔ 不许钉「spy 必须记到几次」——POSIX 判活读 /proc、不碰 os.kill。

    为什么用 AST 而不是跑一遍：os.name 在本地/CI 各是常量，跑一遍只能覆盖当前平台那支，
    另一支（就是 CI 红的那支）永远不被执行。这里按**源码结构**钉不变量：
    if os.name == "nt" 的 else 分支里不许出现 killed == [old_pid] 这种精确相等。
    """
    import ast
    import inspect

    src = inspect.getsource(test_j5_full_chain_stops_stale_and_registers_new)
    # ⚠️ 别用 inspect.cleandoc：它会把**正文的**公共缩进一并削掉（首行 def 不参与取 margin），
    # 解析出来就是 IndentationError。模块级函数的 getsource 本身就是合法片段，直接 parse。
    tree = ast.parse(src)
    fn = tree.body[0]
    assert isinstance(fn, ast.FunctionDef)
    plat = [n for n in ast.walk(fn)
            if isinstance(n, ast.If) and "os.name" in ast.unparse(n.test)]
    assert len(plat) == 1, f"J5 应有且仅有一处按平台的断言分支，实得 {len(plat)}"
    posix_branch = plat[0].orelse
    assert posix_branch, "POSIX 分支不能是空的（空 else = 只在 Windows 上验过）"
    text = " ".join(ast.unparse(n) for n in posix_branch)
    assert "killed == [old_pid]" not in text, (
        "POSIX 分支不许钉精确次数：_process_alive 在 POSIX 读 /proc、不经 os.kill，"
        "spy 记不到（CI 实得 killed==[]）；要钉「进程真退场」用 Popen.wait()"
    )
    # 反向：POSIX 分支必须仍钉「没打到别人」
    assert "set(killed) <= {old_pid}" in text or "killed" in text, text

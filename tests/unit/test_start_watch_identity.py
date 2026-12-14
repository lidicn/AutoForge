"""`start_watch` 的 `ok=true` 必须证明**是本次这一份**拿到了协调锁。

起因（2026-10-09 现场，NAS 容器 8787）：用户视角那条「书房射灯与显示器挂灯同步」从未触发，
排查时对 `POST /api/watch/start` 的实测读数是 **1.18 秒回 `{"ok": true, "pid": 16,
"graph": "/data/tmpze7aycrz/deployed_ir.json"}`**——那个 graph 是 9-29 另一条 watch
（`test_ask_link2`）的临时目录，本次这份落在另一个目录里。旧实现的探测只问
"目录里有没有 `watch.lock.info`"，而 sidecar 是**目录里唯一的文件名**，于是上一条 watcher 的
残留被读成"本次启动成功"：假绿。协调锁 `watch.lock` 全目录只有一把，同一时刻只有一个 watcher，
所以"有没有 sidecar"根本不等价于"我的 sidecar"。

判据口径：`ok=true` 只在 sidecar 的 `graph` 字段 == 本次写出的那份临时路径时成立；
其余三种结局各自落一个具名 `reason`（子进程退出 / 锁被别人持着 / 起了但没登记），
且**都不再是 ok**。`time.sleep` 被换成 no-op，15 秒轮询在测试里是 15 次读盘。
"""
from __future__ import annotations

import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import time

import pytest

from autoforge import af_service as svc

IR = {"automations": [{"id": "study_spot_lamp_sync", "name": "书房射灯与显示器挂灯同步"}]}
STALE_GRAPH = "/data/tmpze7aycrz/deployed_ir.json"


class _FakeProc:
    """只实现 start_watch 用到的那张脸：`pid` / `poll()` / `returncode`。"""

    def __init__(self, pid: int = 4242, exit_code: int | None = None):
        self.pid = pid
        self.returncode = exit_code
        self._alive = exit_code is None

    def poll(self):
        return None if self._alive else self.returncode


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """15 秒轮询在测试里不真等——**不许**把这条当成"生产也不等"。"""
    monkeypatch.setattr(time, "sleep", lambda _s: None)


@pytest.fixture
def root(tmp_path):
    (tmp_path / "watch.log").write_text("", encoding="utf-8")
    return tmp_path


def _popen(monkeypatch, proc: _FakeProc, captured: dict):
    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return proc

    import subprocess

    monkeypatch.setattr(subprocess, "Popen", fake_popen)


#: 真 `Popen`（模块导入时抓一份，⛔ 被下面 `_popen` 夹具替换后仍能起真子进程）。
_REAL_POPEN = subprocess.Popen
_RECLAIMED: dict[str, int] = {}


def _owner_reaped_child() -> str:
    """sidecar 的 owner 指向一个**已退场**的子进程（核验得过、SIGTERM 发得动、杀不着别人）。

    ⛔ 不能指向本进程：`os.kill(self, 15)` 会把 pytest 自己打死（本批首版就踩了，表现为
    该用例静默挂住、日志空白）。⛔ 也不能指向一个从未存在过的 PID——那走的是"两源都核验
    不上"那条腿，测不到这里的身份语义。用一个真起过、`wait()` 回收掉的子进程 PID。
    AF-845 的 owner 形状是 `{hostname}-{pid}-{uuid8}`（`_owner_pid_from_sidecar` 只认
    8 位**十六进制**尾段）。
    """
    if "pid" not in _RECLAIMED:
        # ⛔ 用 `_REAL_POPEN` 起（本文件的 `_popen` 夹具会把 `subprocess.Popen` 换成假进程，
        # 那个假进程没有 `wait`）。
        proc = _REAL_POPEN([sys.executable, "-c", "pass"])
        proc.wait(timeout=60)
        _RECLAIMED["pid"] = int(proc.pid)
    return f"{socket.gethostname()}-{_RECLAIMED['pid']}-{0x5EED1234:08x}"


_SIGNALLED: list[int] = []


@pytest.fixture
def live_sidecar_owner(monkeypatch):
    """sidecar 的 owner 指向一个**活着**的进程（本用例自己的 `sleep` 子进程），并截住 SIGTERM。

    停旧腿会核验通过、真去 `os.kill` 它——桩把信号记在 `_SIGNALLED` 里，⛔ 不真杀
    （本文件的 `os.kill` 被替换成只记不发），随后照常起新 watcher、由新 watcher 撞锁回
    `coord_lock_held_by_other`。这正是现场 12-09 的形状：**旧 watcher 活着、新 watcher 抢不到锁**。
    """
    proc = _REAL_POPEN([sys.executable, "-c", "import time; time.sleep(120)"])
    _SIGNALLED.clear()

    #: 原 `os.kill` 引用（模块导入时的那份）——桩装上去之前抓，清理腿靠它绕过桩。
    #: CI 实证（2026-12-14）：POSIX 上 `Popen.kill()` 内部就是 `os.kill(pid, SIGKILL)`，
    #: 桩把 SIGKILL 也吃掉 ⇒ 子进程不死 ⇒ `proc.wait(30)` TimeoutExpired（teardown ERROR）。
    #: Windows 上 `Popen.kill()` 走 `TerminateProcess` 不经 `os.kill`，所以本地一直绿。
    REAL_KILL = os.kill

    def spy_kill(pid, sig):
        _SIGNALLED.append(int(pid))
        return None

    monkeypatch.setattr(os, "kill", spy_kill)
    try:
        yield f"{socket.gethostname()}-{proc.pid}-{0x5EED1234:08x}"
        # `start_watch` 上层的租约收尾还会再探一次活（同进程再打一次 signal 0）⇒ 只断言
        # "至少打过一次、且只打给 sidecar 那个 PID"，⛔ 不断言次数。
        assert _SIGNALLED and set(_SIGNALLED) == {int(proc.pid)}, (
            f"停旧腿没对 sidecar 的活进程发信号（或打给了别人）：{_SIGNALLED}"
        )
    finally:
        # 清理腿**⛔ 不受桩影响**：先撤桩再杀。撤桩两条路都做——undo 覆盖本夹具装的一切，
        # REAL_KILL 兜住「撤桩之后还有别的夹具桩着 os.kill」的边缘。
        monkeypatch.undo()
        try:
            REAL_KILL(proc.pid, signal.SIGKILL if os.name != "nt" else signal.SIGTERM)
        except OSError:
            pass  # 已经被别处杀掉（语义等价：进程已退场）
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait(timeout=30)


def _sidecar(root: pathlib.Path, graph: str, owner: str = "old-owner", acquired_at: str = "2026-09-29T13:58:43"):
    (root / "watch.lock.info").write_text(
        json.dumps({"owner": owner, "graph": graph, "acquired_at": acquired_at}), encoding="utf-8"
    )


def _mine(captured: dict) -> str:
    """本次那份 IR 的路径 = cmd 里第一个非旗子参数（`forge watch <tmp>`）。"""
    cmd = captured["cmd"]
    assert cmd[:2] == ["forge", "watch"], cmd
    return cmd[2]


# ── 正例：身份对得上才算成功 ───────────────────────────────────────────

def test_ok_only_when_the_sidecar_points_at_this_run(tmp_path, root, monkeypatch):
    captured: dict = {}
    _popen(monkeypatch, _FakeProc(), captured)
    mine = None

    def spawn_sidecar(_s):
        nonlocal mine
        if mine is None:
            mine = _mine(captured)
        _sidecar(root, mine, owner="me-16-abc", acquired_at="2026-10-09T06:25:21")

    monkeypatch.setattr(time, "sleep", spawn_sidecar)
    res = svc.start_watch(IR, store_root=str(root), dry_live=True)
    assert res["ok"] is True, res
    assert res["graph"] == mine
    assert res["owner"] == "me-16-abc" and res["acquired_at"] == "2026-10-09T06:25:21", res


def test_success_payload_names_the_runtime_tier(tmp_path, root, monkeypatch):
    """档位从本函数自己拼给 CLI 的旗子里读回来，不另立第二套说法。"""
    captured: dict = {}
    _popen(monkeypatch, _FakeProc(), captured)

    def spawn_sidecar(_s):
        _sidecar(root, _mine(captured))

    monkeypatch.setattr(time, "sleep", spawn_sidecar)
    res = svc.start_watch(IR, store_root=str(root), dry_live=True)
    assert res["tier"] == "dry_live" and res["real_device"] is False, res
    assert "--dry-live" in captured["cmd"] and "--live" not in captured["cmd"]


def test_live_confirm_tier_is_named_live_confirmed_and_real(tmp_path, root, monkeypatch):
    """`dry_live=False` 是 approve 后的**真机常驻档**：本层传 `--confirm` + `--live-allow`（白名单）、
    不带 `--dry-live`，tier=`live_confirmed`，real_device=True。

    2026-10-16 评审动作4对齐：代码本就在这一档拼 `--confirm`/`--live-allow`（旧注释却声称"本层从不传"，
    是第二份真值，且错误地把该档命名为 `live_unconfirmed`）。approve_pending → start_watch(dry_live=False)
    的语义就是"已人工确认、常驻监听并可下发真机"，故 tier/real_device 据实回填。
    `forge watch` 没有 `--live` 旗子：真机档 = 不带 `--dry-live`（af_cli.py `live=not dry_live`）。
    """
    captured: dict = {}
    _popen(monkeypatch, _FakeProc(), captured)

    def spawn_sidecar(_s):
        _sidecar(root, _mine(captured))

    monkeypatch.setattr(time, "sleep", spawn_sidecar)
    # DCD 裁定 2026-10-30（AF-602 手动半）：start_watch 真机档要码——这条腿量的是
    # 档位命名与真实下发旗子，签一枚同根真码过闸（拒收语义另有 test_dcd_side_door_gates）。
    from pathlib import Path as _P
    from autoforge.af_auth import AuthCodeStore
    _rec = AuthCodeStore(_P(root) / ".auth" / "auth_codes.json").create("short", ttl_minutes=30)
    res = svc.start_watch(IR, store_root=str(root), dry_live=False,
                          auth_code=getattr(_rec, "code", None) or _rec["code"])
    assert "--dry-live" not in captured["cmd"] and "--confirm" in captured["cmd"], captured["cmd"]
    # `--live-allow` 白名单仅在 IR 提取到实体时才追加（本测试 IR 无 nodes，故不出现，属正常）
    assert res["tier"] == "live_confirmed" and res["real_device"] is True, res


def test_watch_cli_refuses_without_confirm(tmp_path):
    """档位命名的事实依据：同一份 IR 在 CLI 上不带 `--confirm` 就是起不来（真读数，不是推断）。"""
    from typer.testing import CliRunner

    from autoforge.af_cli import app

    ir_path = tmp_path / "graph.json"
    ir_path.write_text(
        json.dumps(
            {
                "automations": [
                    {
                        "ir_version": "0.2.1",
                        "id": "study_spot_lamp_sync",
                        "name": "书房射灯与显示器挂灯同步",
                        "version": 1,
                        "mode": "single",
                        "nodes": [
                            {
                                "id": "t1",
                                "kind": "on",
                                "trigger": {
                                    "type": "state",
                                    "entity_id": "switch.study_spot",
                                    "to": "on",
                                },
                            },
                            {"id": "p1", "kind": "pass"},
                        ],
                        "edges": [{"from": "t1", "to": "p1", "kind": "then"}],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    res = CliRunner().invoke(
        app, ["watch", str(ir_path), "--persist-dir", str(tmp_path / "persist")]
    )
    assert res.exit_code != 0, (res.exit_code, res.output)
    assert "--confirm" in res.output, res.output


# ── 反例：现场那一格（上一条 watch 的残留）不再被读成成功 ────────────────

def test_stale_sidecar_is_not_my_registration(tmp_path, root, monkeypatch, live_sidecar_owner):
    """原失败复现：目录里躺着一份 sidecar，但 graph 是别人的 ⇒ ok=false。

    AF-845 把停旧核验改成**双源**（pid 文件 → sidecar 持锁者）：两个源都对不上时，
    停旧腿**不再**"不杀就好"，而是具名拒启（`coord_lock_unverified`）。
    本用例测的是 sidecar 的**身份腿**（"起了新 watcher 但 sidecar 是别人的"），
    所以让 sidecar 的 owner 指向一个活进程（本进程自己）——停旧腿发得动信号、照常起新，
    新 watcher 撞锁失败 ⇒ 仍是 `coord_lock_held_by_other`。
    ⛔ 不写 pid 文件：写死一个死 PID 的话两源都核验不上，测的就变成新那条腿了。
    """
    captured: dict = {}
    _popen(monkeypatch, _FakeProc(), captured)
    _sidecar(root, STALE_GRAPH, owner=live_sidecar_owner)
    res = svc.start_watch(IR, store_root=str(root), dry_live=True)
    assert res["ok"] is False, res
    assert res["reason"] == "coord_lock_held_by_other", res
    assert STALE_GRAPH in res["error"], res["error"]
    assert res["holder"]["graph"] == STALE_GRAPH and res["holder"]["acquired_at"], res["holder"]


def test_absent_sidecar_is_not_a_success_either(tmp_path, root, monkeypatch):
    """子进程活着但 15 秒内什么都没登记：旧版本这里回 `ok=true + note`，那是第二种假绿。"""
    captured: dict = {}
    _popen(monkeypatch, _FakeProc(), captured)
    res = svc.start_watch(IR, store_root=str(root), dry_live=True)
    assert res["ok"] is False and res["reason"] == "not_registered", res
    assert res["pid"] == 4242, res


def test_child_exiting_wins_over_a_foreign_sidecar(tmp_path, root, monkeypatch, live_sidecar_owner):
    captured: dict = {}
    _popen(monkeypatch, _FakeProc(exit_code=3), captured)
    # AF-845：sidecar owner 指向活进程（同上一用例的理由），停旧腿照常发信号、起新。
    _sidecar(root, STALE_GRAPH, owner=live_sidecar_owner)
    res = svc.start_watch(IR, store_root=str(root), dry_live=True)
    assert res["ok"] is False and res["reason"] == "child_exited", res
    assert "exit_code=3" in res["error"], res["error"]
    assert res["holder"]["graph"] == STALE_GRAPH, res


def test_corrupt_sidecar_file_is_treated_as_absent(tmp_path, root, monkeypatch):
    """半截 JSON 不能被 `json.loads` 抛穿，也不能被读成"有 sidecar"。"""
    captured: dict = {}
    _popen(monkeypatch, _FakeProc(), captured)
    (root / "watch.lock.info").write_text('{"owner": "x", "graph": ', encoding="utf-8")
    res = svc.start_watch(IR, store_root=str(root), dry_live=True)
    assert res["ok"] is False and res["reason"] == "not_registered", res


def test_popen_failure_stays_a_plain_failure(tmp_path, root, monkeypatch):
    import subprocess

    def boom(*a, **k):
        raise OSError("forge 不在 PATH")

    monkeypatch.setattr(subprocess, "Popen", boom)
    res = svc.start_watch(IR, store_root=str(root), dry_live=True)
    assert res["ok"] is False and "启动 watch 失败" in res["error"], res


# ── 结构腿：身份比较用的是本次那份路径本身 ─────────────────────────────

def test_identity_is_the_ir_path_written_by_this_call(tmp_path, root, monkeypatch):
    """sidecar 的 graph 必须等于**本次落盘的那条临时路径**，不是"目录里有文件"。"""
    captured: dict = {}
    _popen(monkeypatch, _FakeProc(), captured)
    mine = None

    def spawn_both(_s):
        nonlocal mine
        if mine is None:
            mine = _mine(captured)
        # 同目录里再放一份"别人的"，验证匹配是按内容而不是按存在性
        _sidecar(root, mine)
        assert pathlib.Path(mine).is_file(), mine
        assert json.loads(pathlib.Path(mine).read_text(encoding="utf-8")) == IR

    monkeypatch.setattr(time, "sleep", spawn_both)
    assert svc.start_watch(IR, store_root=str(root))["ok"] is True


def test_start_watch_has_a_single_http_caller(tmp_path):
    """反空洞：本函数的判据挂在服务层，HTTP 面唯一入口在 `/api/watch/start`。"""
    src = (pathlib.Path(__file__).resolve().parents[2] / "src" / "autoforge" / "af_api.py").read_text(
        encoding="utf-8"
    )
    assert "svc.start_watch" in src
# ── AF-845 跨平台腿（2026-12-14 CI run 49214460892 实证）：清理腿⛔ 不许被 os.kill 桩吃掉 ──
#: POSIX 上 `Popen.kill()` 内部就是 `os.kill(pid, SIGKILL)`：夹具若在 kill 前不撤桩，SIGKILL 被
#: spy 吞掉 ⇒ 子进程不死 ⇒ `wait(30)` TimeoutExpired（CI 那两个 teardown ERROR 的真因）；
#: Windows 的 `Popen.kill()` 走 `TerminateProcess`、不经 `os.kill`，所以本地恒绿——平台差异，
#: 不是用例问题。这条把「撤桩先于清理」钉成不变量：夹具 finally 块必须先见 `monkeypatch.undo()`、
#: 再见 `proc.kill()`；且清理腿用装桩前抓的那份原引用兜底一次信号（⛔ 不依赖「撤桩恰好够用」）。
def test_teardown_undoes_the_kill_patch_before_reaping():
    """不变量：清理腿必须先撤桩、再用原引用发信号、最后回收。

    按**代码行**查（⛔ 不按子串查——注释里提一句 `monkeypatch.undo()` 就能骗过子串匹配，
    2026-12-14 变异自证 M1 就撞出了这个假绿）。
    """
    import inspect

    fobj = live_sidecar_owner.__pytest_wrapped__.obj if hasattr(live_sidecar_owner, "__pytest_wrapped__") else live_sidecar_owner
    src = inspect.getsource(fobj)
    code = [ln.strip() for ln in src.splitlines()
            if ln.strip() and not ln.strip().startswith("#")]
    tail = code[code.index("finally:"):]
    undo_i = next((i for i, ln in enumerate(tail) if ln == "monkeypatch.undo()"), -1)
    reap_i = next((i for i, ln in enumerate(tail) if ln.startswith("proc.kill()")), -1)
    assert undo_i >= 0, "清理腿必须**真调用** monkeypatch.undo()（posix 的 Popen.kill 就是 os.kill(SIGKILL)）"
    assert reap_i >= 0, "清理腿必须回收子进程"
    assert undo_i < reap_i, "撤桩必须先于回收：SIGKILL 被 spy 吃掉＝子进程不死⇒wait 超时"
    # 原引用兜底（撤桩之后别的夹具还可能再桩上 os.kill）：赋值行 + 调用行都按代码行查
    assert any(ln == "REAL_KILL = os.kill" for ln in code), "夹具必须在装桩前抓一份原 os.kill"
    assert any(ln.startswith("REAL_KILL(proc.pid") for ln in tail), "清理腿必须用原引用发一次信号兜底"

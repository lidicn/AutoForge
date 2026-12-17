# -*- coding: utf-8 -*-
"""判据 · AF-844 · watch 真机腿 build_runtime 漏传 dry_run · 2026-12-07。

卡面：`docs/任务卡_AF844_watch漏传dryrun_20261207.md`（基线 v1.30.30=`a06c5b4`）。

现场：v7 问询真机再验仍不带昨日时长；`ASK_INTERP_DEGRADED detail=vars.hist.duration 不存在`，
窗内**零** `AF_TOKEN_RESOLVE_FAILED`。根因＝`af_cli._make_runtime` 真机接线腿调
`build_runtime(...)` **漏传 `dry_run`**，缺省 True ⇒ watch 进程内全部适配器 dry-run ⇒
af 族 call 走干跑桩（`E_AF_DRYRUN`，回执没有 duration）⇒ 插值降级。
d1（开关净化器）没暴露，是因为它走 canary 的 HATransport 直连腿。

判据四腿：
1. **装配判据**：`_make_runtime(live=True, dry_live=False)` ⇒ `af.dry_run is False` 且
   `ha.dry_run is False`；`dry_live=True` 腿 ⇒ 两者 `True`（dry_live 语义不变）；
2. **端到端**：`dry_run=False` 装配 + af 族 call（合法 params）⇒ 回执含 `duration`（桩，⛔ 联网）；
3. **同型核静态闸**：全仓 `build_runtime(...)` 调用点逐一列点；**没有** `dry_run` 实参的
   只能落在"设计上就该 True 的仿真路径"白名单里（新增真机路径漏传 ⇒ 红）；
4. **装配期可见**：`build_runtime` 打一行 `ADAPTER_DRY_RUN_ASSEMBLED`，把每个适配器的
   dry_run 实值写进日志（watch.log 里能直接看到 `af=False/True`）。
"""

from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest

from autoforge import af_cli
from autoforge.af_adapters.af import AfAdapter, human_duration
from autoforge.af_ir import Graph, load_automation
from autoforge.af_runtime import build_runtime

ROOT = Path(__file__).resolve().parents[2]
ENTITY = "switch.purifier_zhuwo"


def _graph() -> Graph:
    ir = {
        "ir_version": "0.2.1", "id": "af844_t", "name": "dry-run 样例", "version": 1,
        "mode": "single", "cooldown": 0,
        "nodes": [
            {"id": "t1", "kind": "on", "name": "t",
             "trigger": {"type": "state", "entity_id": "switch.lamp", "to": "on"}},
            {"id": "p1", "kind": "pass", "name": "p"},
        ],
        "edges": [{"from": "t1", "to": "p1", "kind": "then"}],
    }
    return Graph([load_automation(ir)])


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """⛔ 联网：live 腿装配只需地址/令牌字符串，这里给假值并掐掉出站。"""
    monkeypatch.setenv("AUTOFORGE_HA_URL", "http://ha.test:8123")
    monkeypatch.delenv("HA_LONG_LIVED_TOKEN", raising=False)
    monkeypatch.delenv("AUTOFORGE_HA_TOKEN", raising=False)


# ── T1 装配判据：真机接线腿必须整份非 dry ────────────────────────────────
def test_t1_live_leg_is_not_dry(tmp_path):
    rt, _undo = af_cli._make_runtime(
        _graph(), None, "fake", live=True, dry_live=False,
        ha_url="http://ha.test:8123", ha_token="fake", store_root=str(tmp_path),
    )
    assert rt.adapters.get("af").dry_run is False, (
        "真机接线腿的 af 适配器仍是 dry-run：af 族会拿干跑桩回执（E_AF_DRYRUN），"
        "v7 问询因此静默降级（AF-844）"
    )
    assert rt.adapters.get("ha").dry_run is False


def test_t1b_dry_live_leg_stays_dry(tmp_path):
    """dry_live 语义不变：真时钟/真状态，do 只记意图。"""
    rt, _undo = af_cli._make_runtime(
        _graph(), None, "fake", live=False, dry_live=True,
        ha_url="http://ha.test:8123", ha_token="fake", store_root=str(tmp_path),
    )
    assert rt.adapters.get("af").dry_run is True
    assert rt.adapters.get("ha").dry_run is True


# ── T2 端到端：dry_run=False 装配 + af call ⇒ 回执含 duration ─────────────
def test_t2_nondry_call_returns_duration(monkeypatch):
    payload = {
        "ok": True, "entity_id": ENTITY, "source": "ha_recorder",
        "duration": {"total_seconds": 86400, "active_seconds": 40860,
                     "unknown_seconds": 0, "active_human": human_duration(40860),
                     "total_human": human_duration(86400)},
        "coverage": {"complete": True},
    }

    def fake_query(self, **kwargs):
        return payload

    monkeypatch.setattr(AfAdapter, "_query", fake_query)
    rt = build_runtime(_graph(), dry_run=False)
    result = rt.adapters.get("af").call(
        "get_entity_history",
        {"entity_id": ENTITY, "start": "@yesterday", "end": "@today"},
    )
    assert result.success is True
    assert "duration" in result.data, f"回执没有 duration ⇒ 插值必降级：{result.data}"
    assert result.data["duration"]["active_human"] == "11 小时 21 分"
    assert result.data.get("dry_run") is not True


def test_t2b_dry_run_stub_has_no_duration():
    """负控：dry_run=True 的桩回执**没有** duration——这正是 AF-844 的现场形状。"""
    adapter = AfAdapter(dry_run=True)
    result = adapter.call("get_entity_history", {"entity_id": ENTITY})
    assert result.data["dry_run"] is True
    assert "duration" not in result.data


# ── T3 同型核：build_runtime 调用点逐一列点 ──────────────────────────────
#: 允许**不带** `dry_run` 实参的调用点（设计上就是仿真/干跑口径 True 的路径）。
#: 键＝`相对路径:行`，值＝设计意图。新增一条 ⇒ 先确认它不是真机路径，再补进来。
SIM_ONLY_CALLS = {
    "src/autoforge/af_vhass/harness.py:165": "pytest HA harness（仿真底座）",
    # AF-849（2026-12-14）：af_cli/af_service 各插入若干行（阈值前值捕获 + 事件前值注入）
    # ⇒ 下面四处行号随批平移，白名单的**成员**一个没增删（同批 pin 纪律）。
    "src/autoforge/af_cli.py:371": "forge run 的 FakeHA 仿真腿",
    # AF-855（2026-12-15）：af_cli 增免码判据（approve 上下文），af_service 增 env 通道
    # ⇒ 下面三处行号随批平移，白名单**成员**一个没增删（同批 pin 纪律）。
    # AF-858（2026-12-16）：af_service _ensure_watcher 增恢复旗注释 4 行 ⇒ service 三处
    # 行号再随批平移，白名单**成员**一个没增删（同批 pin 纪律）。
    # AF-860（2026-12-17）：af_cli/af_service 增 http_allowed_hosts 装配与 UA 词表注释 ⇒ 五处行号再随批平移，白名单**成员**一个没增删（同批 pin 纪律）。
    # AF-857（2026-12-16）：af_cli 增恢复场景免码支（docstring+映射约 41 行）⇒ 下面
    # 一处行号随批平移，白名单**成员**一个没增删（同批 pin 纪律）。
    "src/autoforge/af_cli.py:1436": "metrics 快照仿真腿（本地 build runtime 聚合面）",
    # AF-851（2026-12-14）：af_service 插了回滚/冲突门/去重若干行 ⇒ 三处行号随批平移，
    # 白名单**成员**一个没增删（同批 pin 纪律）。
    # AF-856（2026-12-15）：af_service 接 render_summary ⇒ 三处行号随批平移，
    # 白名单**成员**一个没增删（同批 pin 纪律）。
    "src/autoforge/af_service.py:2259": "simulate_track 的 hifi 轨",
    "src/autoforge/af_service.py:2262": "simulate_track 的 fake 轨",
    "src/autoforge/af_service.py:2892": "_build_sim_runtime（仿真运行态）",
}


def _call_sites() -> list[tuple[str, int, bool]]:
    sites = []
    for path in sorted((ROOT / "src" / "autoforge").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name != "build_runtime":
                continue
            has = any(kw.arg == "dry_run" for kw in node.keywords)
            sites.append((path.relative_to(ROOT).as_posix(), node.lineno, has))
    return sites


def test_t3_real_paths_pass_dry_run_explicitly():
    missing = {f"{path}:{lineno}" for path, lineno, has in _call_sites() if not has}
    unexpected = sorted(missing - set(SIM_ONLY_CALLS))
    assert not unexpected, (
        f"这些 build_runtime 调用点没传 dry_run，也不在白名单里（真机路径漏传就复现 AF-844）："
        f"{unexpected}"
    )
    gone = sorted(set(SIM_ONLY_CALLS) - missing)
    assert not gone, f"白名单里有点已经不存在或已传 dry_run（行号挪了/修好了）：{gone}"


def test_t3b_make_runtime_live_leg_passes_not_live():
    """源码钉：`_make_runtime` 里必须有一处 `build_runtime(..., dry_run=not live)`。

    为什么钉 `not live` 而不是 `False`：live 分支同时服务 `live=True`（真下发）与
    `dry_live=True`（只记意图）两种模式，`dry_run=not live` 正好把两者分开。
    """
    src = (ROOT / "src" / "autoforge" / "af_cli.py").read_text(encoding="utf-8")
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "_make_runtime")
    calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
             and (getattr(n.func, "id", None) or getattr(n.func, "attr", None)) == "build_runtime"]
    assert calls, "_make_runtime 里找不到 build_runtime 调用"
    wired = [
        call for call in calls
        if any(
            kw.arg == "dry_run"
            and ast.dump(kw.value) == "UnaryOp(op=Not(), operand=Name(id='live', ctx=Load()))"
            for kw in call.keywords
        )
    ]
    assert len(wired) == 1, (
        "`_make_runtime` 的真机接线腿必须显式 `dry_run=not live`（AF-844）；"
        f"现读带该实参的调用点数：{len(wired)}"
    )


# ── T4 装配期可见：日志里能看到每个适配器的 dry_run 实值 ──────────────────
def test_t4_assembly_logs_adapter_dry_run(caplog):
    with caplog.at_level(logging.INFO, logger="autoforge.runtime"):
        build_runtime(_graph(), dry_run=False)
    hits = [r for r in caplog.records if "ADAPTER_DRY_RUN_ASSEMBLED" in r.getMessage()]
    assert len(hits) == 1, f"装配期必须打一行适配器 dry_run 实值，实得 {len(hits)} 条"
    msg = hits[0].getMessage()
    assert "af=False" in msg and "ha=False" in msg, msg


def test_t4b_assembly_log_shows_true_for_dry(caplog):
    with caplog.at_level(logging.INFO, logger="autoforge.runtime"):
        build_runtime(_graph(), dry_run=True)
    hits = [r for r in caplog.records if "ADAPTER_DRY_RUN_ASSEMBLED" in r.getMessage()]
    assert len(hits) == 1 and "af=True" in hits[0].getMessage()

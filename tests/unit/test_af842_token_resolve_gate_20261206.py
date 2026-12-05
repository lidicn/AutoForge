# -*- coding: utf-8 -*-
"""判据 · AF-842 · af 族令牌解析兜底修复（get_config 签名错＋显式注入）· 2026-12-06。

卡面：`docs/任务卡_AF842_令牌解析兜底修复_20261206.md`（基线 v1.30.29=`b445869`）。

现场：v7 问询没有昨日时长 —— `ASK_INTERP_DEGRADED code=E_INTERP_UNRESOLVED detail=vars.hist.duration
不存在`；d0 回执 `E_HISTORY_SOURCE_UNAUTHORIZED`。根因＝`AfAdapter._resolve_token` 兜底调
`get_config()` **缺必填 root** ⇒ 容器内 `TypeError` ⇒ 被宽 except 吞 ⇒ 空令牌。凭据一直在盘上
（`get_config("/data").get_ha_token()` 有 183 字符）。

判据四腿：
1. **容器形态**：`AfAdapter` 无 token/cfg 构造，只给凭据根 ⇒ `_resolve_token()` 拿到真令牌
   （⛔ 不依赖真容器、⛔ 不联网；根用 `tmp_path` 造）；
2. **失败不静默**：`get_config` 抛 ⇒ 具名留痕 `AF_TOKEN_RESOLVE_FAILED`（⛔ 不是静默空串；
   也⛔ 每次查询都刷）；
3. **同型错已清**：全仓源码不许再有 `get_config()`／`Config()` 无参调用（签名错那一族）；
4. **不回归**：`build_runtime` 注入后令牌可用；v7 样例 build 仍绿。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from autoforge.af_adapters.af import AfAdapter
from autoforge.af_ir import Graph, load_automation
from autoforge.af_runtime import build_runtime

ROOT = Path(__file__).resolve().parents[2]
#: 判据里的假令牌（⛔ 真凭据；形状照 HA 长期令牌，长度够用来判"非空"）。
TOKEN = "af842-fake-token-not-a-secret"


def _cred_root(tmp_path: Path, token: str = TOKEN) -> Path:
    (tmp_path / "credentials.json").write_text(
        json.dumps({"ha_token": token}), encoding="utf-8"
    )
    return tmp_path


@pytest.fixture(autouse=True)
def _no_env_token(monkeypatch):
    """环境变量回退会遮住"文件凭据腿"的判据——先摘干净，让每条腿只测自己那条链。"""
    monkeypatch.delenv("HA_LONG_LIVED_TOKEN", raising=False)
    monkeypatch.delenv("AUTOFORGE_HA_TOKEN", raising=False)


def _graph() -> Graph:
    ir = {
        "ir_version": "0.2.1", "id": "af842_t", "name": "令牌样例", "version": 1,
        "mode": "single", "cooldown": 0,
        "nodes": [
            {"id": "t1", "kind": "on", "name": "t",
             "trigger": {"type": "state", "entity_id": "switch.lamp", "to": "on"}},
            {"id": "p1", "kind": "pass", "name": "p"},
        ],
        "edges": [{"from": "t1", "to": "p1", "kind": "then"}],
    }
    return Graph([load_automation(ir)])


# ── T1 容器形态：只给凭据根 ⇒ 令牌解析得到真令牌 ─────────────────────────
def test_t1_token_resolved_from_explicit_root(tmp_path):
    adapter = AfAdapter(dry_run=False, root=str(_cred_root(tmp_path)))
    token = adapter._resolve_token()
    assert token == TOKEN
    assert len(token) > 0, "容器形态下必须解析出令牌（v7 降级的根因就是这里拿到空串）"


def test_t1b_token_param_wins(tmp_path):
    adapter = AfAdapter(dry_run=False, token="explicit", root=str(_cred_root(tmp_path)))
    assert adapter._resolve_token() == "explicit"


# ── T2 失败不静默：get_config 抛 ⇒ 具名留痕（每实例一次）───────────────
def test_t2_get_config_failure_is_named_not_silent(tmp_path, monkeypatch, caplog):
    import autoforge.af_config as af_config

    def boom(root):
        raise RuntimeError("root 不可用")

    monkeypatch.setattr(af_config, "get_config", boom)
    adapter = AfAdapter(dry_run=False, root=str(tmp_path))
    with caplog.at_level("WARNING"):
        assert adapter._resolve_token() == ""
        assert adapter._resolve_token() == ""  # 第二次不许再刷
    hits = [r for r in caplog.records if "AF_TOKEN_RESOLVE_FAILED" in r.message]
    assert len(hits) == 1, f"令牌解析失败必须留痕且只留一次，实得 {len(hits)} 条"
    assert "cfg_unavailable" in hits[0].message
    assert "root 不可用" in hits[0].message, "留痕要带成因，不然运维不知道断在哪"


def test_t2b_no_root_is_named(tmp_path, caplog):
    adapter = AfAdapter(dry_run=False)  # 既无 token、无 cfg、无 root
    with caplog.at_level("WARNING"):
        assert adapter._resolve_token() == ""
    assert any("AF_TOKEN_RESOLVE_FAILED" in r.message and "no_root" in r.message
               for r in caplog.records)


def test_t2c_empty_token_in_credentials_is_named(tmp_path, caplog):
    root = _cred_root(tmp_path, token="")
    adapter = AfAdapter(dry_run=False, root=str(root))
    with caplog.at_level("WARNING"):
        assert adapter._resolve_token() == ""
    assert any("AF_TOKEN_RESOLVE_FAILED" in r.message and "empty" in r.message
               for r in caplog.records)


# ── T3 令牌值零打印 ────────────────────────────────────────────────────
def test_t3_token_value_never_logged(tmp_path, caplog):
    adapter = AfAdapter(dry_run=False, root=str(_cred_root(tmp_path)))
    with caplog.at_level("DEBUG"):
        token = adapter._resolve_token()
    assert token == TOKEN
    assert all(TOKEN not in str(r.message) for r in caplog.records), "⛔ 令牌值不许进日志"


# ── T4 Runtime 装配：config_root 显式注入 ⇒ 适配器拿得到令牌 ─────────────
def test_t4_build_runtime_injects_config(tmp_path):
    root = _cred_root(tmp_path)
    rt = build_runtime(_graph(), config_root=str(root))
    adapter = rt.adapters.get("af")
    assert adapter._resolve_token() == TOKEN, "build_runtime 必须把凭据根喂给 af 族"


def test_t4b_store_root_falls_back_to_config_root(tmp_path):
    """容器里 watch/CLI 传的是 store root（`--persist-dir /data`）⇒ 也走同一条解析。"""
    root = _cred_root(tmp_path)
    rt = build_runtime(_graph(), store_root=str(root))
    assert rt.adapters.get("af")._resolve_token() == TOKEN


def test_t4c_without_any_root_still_builds(tmp_path, caplog):
    """sim 路径没有根：⛔ 不许构造期炸，也不许刷日志；查询时按事实降级。"""
    caplog.clear()
    with caplog.at_level("WARNING"):
        rt = build_runtime(_graph())
    assert not [r for r in caplog.records if "AF_TOKEN_RESOLVE_FAILED" in r.message], \
        "无根是 sim 常态（dry_run），⛔ 装配期刷警告"
    assert rt.adapters.get("af")._resolve_token() == ""


# ── T5 同型错静态闸：源码里不许再有 get_config()/Config() 无参调用 ───────
def _no_arg_call_sites(fn_name: str) -> list[str]:
    """按 **AST** 扫 `src/autoforge/**/*.py` 的调用节点（注释/文档里的提及不算）。"""
    import ast

    hits: list[str] = []
    for path in sorted((ROOT / "src" / "autoforge").rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:  # pragma: no cover - 源码树不该有语法错
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = getattr(func, "id", None) or getattr(func, "attr", None)
            if name == fn_name and not node.args and not node.keywords:
                rel = path.relative_to(ROOT).as_posix()
                hits.append(f"{rel}:{node.lineno}")
    return hits


def test_t5_no_bare_get_config_calls():
    assert _no_arg_call_sites("get_config") == [], "get_config 的 root 是必填位置参数"


def test_t5b_no_bare_config_constructor_calls():
    assert _no_arg_call_sites("Config") == [], "Config(root) 的 root 是必填位置参数"


# ── T6 v7 样例仍能 build（AF-841 语义面不回归）────────────────────────
def test_t6_v7_shape_builds_green(tmp_path):
    from autoforge.af_mcp import dispatch
    from autoforge.af_store import GraphStore

    ir = {
        "ir_version": "0.2.1", "id": "af_ask_purifier_v7", "name": "主卧净化器问询 v7",
        "version": 7, "mode": "single", "cooldown": 300,
        "nodes": [
            {"id": "t1", "kind": "on", "name": "进屋且灯开且净化器关",
             "trigger": {"type": "state", "entity_id": "switch.lamp", "to": "on"}},
            {"id": "d0", "kind": "do", "name": "查昨日开机时长", "adapter": "af",
             "action": "get_entity_history",
             "params": {"entity_id": "switch.purifier", "start": "@yesterday",
                        "end": "@today", "aggregate": "duration"},
             "result": "hist"},
            {"id": "q1", "kind": "ask", "name": "问净化器",
             "prompt": "昨天主卧净化器开了{{vars.hist.duration.active_human}}，要打开吗？",
             "prompt_fallback": "要打开吗？", "session": "room", "room": "zhu_wo_shi",
             "timeout": "60s",
             "preconditions": [{"kind": "no_external_change", "entity_id": "switch.purifier",
                                "state": "off", "within": "10m",
                                "voice_keywords": ["净化器"]}]},
            {"id": "p1", "kind": "pass", "name": "结束"},
        ],
        "edges": [
            {"from": "t1", "to": "d0", "kind": "then"},
            {"from": "d0", "to": "q1", "kind": "then"},
            {"from": "q1", "to": "p1", "kind": "yes"},
            {"from": "q1", "to": "p1", "kind": "no"},
            {"from": "q1", "to": "p1", "kind": "on_timeout"},
        ],
    }
    content, _ = dispatch("af_build", {"ir": ir}, GraphStore(str(tmp_path)),
                          {"subject": "qa", "scopes": ["read", "write"]})
    body = json.loads(content[0]["text"])
    assert body["ok"] is True, body.get("errors")
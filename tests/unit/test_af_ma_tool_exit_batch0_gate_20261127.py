# -*- coding: utf-8 -*-
"""AF×MA 工具面出口批0（`af_ma_query`）判据腿 —— AF-PM 卡 2026-11-27。

卡面要点（`docs/任务卡_AF-MA工具面出口_20261127.md`）：

- **缺口是出口不是能力**：ma 适配器 8 枚 action 已落，但没暴露成 MCP 工具 ⇒ 黑盒 agent
  表达不了任何 MA 取数。批0 只加**一枚只读工具** `af_ma_query`，白名单＝`MA_ACTIONS` 减
  `WRITE_ACTIONS`（现读 7 枚）。
- **不新增 action、不改 MA**：全部委托适配器（`_guard_shape`／新鲜度闸／数据不足／错误码映射／
  分发级前缀判定），⛔ 不复制逻辑。
- **负控三枚**：写向被拒／未知 action 被拒／参数越界被拒。
- **既有面不漂**：原 40 枚工具一个不改；`check_tool_names.py` 绿；`gates.sh` 绿。
- **不动 IR**：不新增节点 kind、不改 `ir.schema.json`。

本文件全部离线：ma 适配器用桩替换（⛔ 不连 MA、不连网），`dispatch` 走真实工具面路径。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from autoforge.af_adapters.base import CallResult
from autoforge.af_adapters.ma import MA_ACTIONS, WRITE_ACTIONS
from autoforge.af_ir import NODE_KINDS
from autoforge.af_mcp import (
    _MA_READ_ACTIONS,
    _t_ma_query,
    TOOLS,
    dispatch,
)
from autoforge.af_store import GraphStore

REPO = Path(__file__).resolve().parents[2]

#: 基线 40 枚工具名（批0 前的现读，交卷时用它核「既有面不漂」）。
BASELINE_TOOLS = frozenset({
    "af_draft", "af_apply", "af_test_submit", "af_test_report", "af_test_clear",
    "af_health", "af_request_pair", "af_pair", "af_refresh_catalog", "af_resolve_entity",
    "af_remember_entity", "af_list_entities", "af_get_entity_state", "af_get_entity_history",
    "af_catalog", "af_build", "af_compile_spec", "af_simulate", "af_list_graphs",
    "af_quarantine", "af_delete_graph", "af_get_graph", "af_graphs_by_tag", "af_conf",
    "af_set_tags", "af_enable_by_tag", "af_export_store", "af_import_store", "af_save",
    "af_diff", "af_live_run", "af_grant", "af_order", "af_scene", "af_whoami", "af_guide",
    "af_experience", "af_telemetry", "af_deploy", "af_deploy_status",
})


class _StubMaAdapter:
    """ma 适配器桩：记下每次构造与调用，按预设返回 `CallResult`。"""

    instances: list["_StubMaAdapter"] = []

    def __init__(self, *, dry_run: bool = True, **kwargs: Any) -> None:
        self.dry_run = dry_run
        self.kwargs = dict(kwargs)
        self.calls: list[tuple[str, dict]] = []
        _StubMaAdapter.instances.append(self)

    def call(self, action: str, params: dict[str, Any]) -> CallResult:
        self.calls.append((action, dict(params)))
        return self._result

    _result: CallResult = CallResult.ok({"stub": True})


@pytest.fixture
def stub_adapter(monkeypatch):
    """把 `af_mcp.MaAdapter` 换成桩，⛔ 不触网。返回桩类以便逐次设置回执。"""
    import autoforge.af_mcp as mcp_mod

    _StubMaAdapter.instances.clear()
    monkeypatch.setattr(mcp_mod, "MaAdapter", _StubMaAdapter)
    return _StubMaAdapter


def _store(tmp_path) -> GraphStore:
    return GraphStore(str(tmp_path))


_READ_CURRENT = {"subject": "dsh", "scopes": ["read"]}


def _payload(content: list[dict[str, Any]]) -> dict[str, Any]:
    """从 dispatch 的 content 里取出 JSON 载荷。"""
    return json.loads(content[0]["text"])


# ── ① 工具可发现：tools/list 40→41，af_ma_query 在列且 scope=read ─────────


def test_tools_list_gains_af_ma_query_at_41():
    names = [t[0] for t in TOOLS]
    assert len(names) == 41, f"tools/list 应 40→41，现读 {len(names)}"
    assert "af_ma_query" in names


def test_af_ma_query_scope_is_read():
    entry = next(t for t in TOOLS if t[0] == "af_ma_query")
    assert entry[4] == "read"


def test_existing_40_tools_unchanged():
    """既有面不漂：原 40 枚一个不改（多出来的恰好是 af_ma_query 一枚）。"""
    now = {t[0] for t in TOOLS}
    assert now - BASELINE_TOOLS == {"af_ma_query"}
    assert BASELINE_TOOLS - now == set(), "既有工具被删/改名了"


def test_read_whitelist_is_ma_actions_minus_write():
    """白名单＝MA_ACTIONS 减 WRITE_ACTIONS，派生自真源，⛔ 不手抄。"""
    expected = frozenset(k for k in MA_ACTIONS if k not in WRITE_ACTIONS)
    assert _MA_READ_ACTIONS == expected
    assert "report_automation_outcome" not in _MA_READ_ACTIONS
    # 扩面批三（2026-11-30）：批0 的 7 枚 ＋ 五枚数据面只读（coverage/quality/prediction/
    # candidate_rules/audit_rule_recall）＝ 12；写向仍 1 枚不进工具面。
    # 扩面批四（2026-11-30）：再 ＋ get_device_usage / list_members ＝ 14。
    assert len(_MA_READ_ACTIONS) == 14


def test_tools_list_endpoint_exposes_af_ma_query():
    """`tools/list` 的 JSON-RPC 出口（`_tool_def`）里能读到这枚工具。"""
    from autoforge.af_mcp import _tool_def

    names = [_tool_def(t)["name"] for t in TOOLS]
    assert "af_ma_query" in names
    schema = next(t for t in TOOLS if t[0] == "af_ma_query")[2]
    assert "action" in schema["properties"]
    assert schema["required"] == ["action"]


# ── ② 真实取数：委托适配器、返回 CallResult 同形、非 dry_run ─────────────


def test_real_query_delegates_to_adapter_and_returns_callresult_shape(tmp_path, stub_adapter):
    """判据 2：真实调用（dry_run=False）拿到结构化读数，返回形状与 CallResult 同形。"""
    stub_adapter._result = CallResult.ok({
        "action": "run_analysis_template",
        "payload": {
            "template": {"id": "xbox_daily_usage", "name": "Xbox 每日时长"},
            "window": {"days": 1},
            "entities": [{"entity_id": "media_player.xbox", "usage_minutes": 180}],
            "summary_text": "今日 Xbox 游戏 180 分钟",
        },
    })
    content, is_error = dispatch(
        "af_ma_query",
        {"action": "run_analysis_template",
         "params": {"template_id": "xbox_daily_usage", "days": 1}},
        _store(tmp_path),
        _READ_CURRENT,
    )
    assert is_error is False
    body = _payload(content)
    assert body["success"] is True
    assert body["error"] is None
    # 委托路径：适配器收到 dry_run=False + 原样 action/params
    assert len(stub_adapter.instances) == 1
    stub = stub_adapter.instances[0]
    assert stub.dry_run is False, "⛔ 必须是真实调用，不是 dry_run 占位"
    assert stub.calls[0][0] == "run_analysis_template"
    assert stub.calls[0][1] == {"template_id": "xbox_daily_usage", "days": 1}


def test_real_query_result_shape_matches_callresult_keys(tmp_path, stub_adapter):
    """返回形状与 CallResult 同形：恰好 success/data/error 三键，⛔ 不新增第二种形状。"""
    stub_adapter._result = CallResult.ok({"any": 1})
    content, _ = dispatch(
        "af_ma_query", {"action": "list_analysis_templates"}, _store(tmp_path), _READ_CURRENT,
    )
    body = _payload(content)
    assert set(body) == {"success", "data", "error"}


def test_real_query_delegates_failure_verbatim(tmp_path, stub_adapter):
    """适配器的失败原样上抛，⛔ 不改写成 ok=False 冒充成功。"""
    stub_adapter._result = CallResult.fail(
        "MA 端点未配置或非法（AUTOFORGE_MA_MCP_URL）", code="ADM_ERR_AUTH_REQUIRED",
        action="run_analysis_template",
    )
    content, is_error = dispatch(
        "af_ma_query", {"action": "run_analysis_template"}, _store(tmp_path), _READ_CURRENT,
    )
    assert is_error is False, "适配器失败是业务结果，走 success=False 通道，不是协议错误"
    body = _payload(content)
    assert body["success"] is False
    assert "AUTOFORGE_MA_MCP_URL" in (body["error"] or "")


def test_entity_id_is_passed_through_as_af_only_key(tmp_path, stub_adapter):
    """`entity_id` 是 AF 侧专用键，原样进适配器 fields（由适配器挑实体，不转给 MA）。"""
    stub_adapter._result = CallResult.ok({"entity": {"entity_id": "media_player.xbox"}})
    dispatch(
        "af_ma_query",
        {"action": "run_analysis_template",
         "params": {"template_id": "xbox_daily_usage"},
         "entity_id": "media_player.xbox"},
        _store(tmp_path),
        _READ_CURRENT,
    )
    stub = stub_adapter.instances[0]
    assert stub.calls[0][1]["entity_id"] == "media_player.xbox"


def test_params_accepts_json_string_coercion(tmp_path, stub_adapter):
    """桥接层把 params 字符串化时，dispatch 的归一化应解一层（既有 MCP 边界容错）。"""
    stub_adapter._result = CallResult.ok({"ok": True})
    content, is_error = dispatch(
        "af_ma_query",
        {"action": "run_analysis_template",
         "params": json.dumps({"template_id": "xbox_daily_usage", "days": 1})},
        _store(tmp_path),
        _READ_CURRENT,
    )
    assert is_error is False
    stub = stub_adapter.instances[0]
    assert stub.calls[0][1] == {"template_id": "xbox_daily_usage", "days": 1}


# ── ③ 负控·写向被拒 ────────────────────────────────────────────────────


def test_write_action_is_rejected_with_write_path_hint(tmp_path):
    """判据 3：写向 action ⇒ 明确拒，回执能看出「写向不走工具面」。"""
    content, is_error = dispatch(
        "af_ma_query",
        {"action": "report_automation_outcome",
         "params": {"rule_ref": "r1", "outcome": "executed"}},
        _store(tmp_path),
        _READ_CURRENT,
    )
    assert is_error is True
    body = _payload(content)
    assert body["ok"] is False
    assert body["code"] == "ADM_ERR_PAYLOAD_INVALID"
    msg = body["message"]
    assert "只读" in msg and "写向" in msg
    assert "IR" in msg and "授权闸" in msg, "文案必须点明写向的正路"


def test_write_action_rejection_happens_before_adapter(tmp_path, stub_adapter):
    """写向在分流层就被拒，⛔ 不构造适配器、不发一次调用。"""
    dispatch(
        "af_ma_query",
        {"action": "report_automation_outcome", "params": {}},
        _store(tmp_path),
        _READ_CURRENT,
    )
    assert stub_adapter.instances == [], "写向分流前就该拒，不该建适配器"


# ── ④ 负控·未知 action 被拒 ────────────────────────────────────────────


def test_unknown_action_is_rejected_with_allowed_list(tmp_path):
    """判据 4：名单外动作名 ⇒ 结构化拒 + 允许值清单。"""
    content, is_error = dispatch(
        "af_ma_query", {"action": "nope_not_a_ma_action"}, _store(tmp_path), _READ_CURRENT,
    )
    assert is_error is True
    body = _payload(content)
    assert body["ok"] is False
    assert body["code"] == "ADM_ERR_PAYLOAD_INVALID"
    msg = body["message"]
    assert "nope_not_a_ma_action" in msg
    for allowed in sorted(_MA_READ_ACTIONS):
        assert allowed in msg, f"允许值清单漏了 {allowed}"


def test_unknown_action_rejection_happens_before_adapter(tmp_path, stub_adapter):
    dispatch("af_ma_query", {"action": "ghost"}, _store(tmp_path), _READ_CURRENT)
    assert stub_adapter.instances == []


def test_empty_action_is_rejected(tmp_path):
    content, is_error = dispatch(
        "af_ma_query", {"action": ""}, _store(tmp_path), _READ_CURRENT,
    )
    assert is_error is True
    assert _payload(content)["ok"] is False


# ── ⑤ 负控·参数越界被拒 ────────────────────────────────────────────────


def test_param_out_of_list_is_rejected_by_adapter(tmp_path, stub_adapter):
    """判据 5：给 action 喂 MA_ACTIONS 名单外的键 ⇒ 适配器拒收，工具原样上抛。"""
    stub_adapter._result = CallResult.fail(
        "ma.run_analysis_template 不接受这些参数：['bogus_key']（允许：['template_id', ...]）",
        code="ADM_ERR_PAYLOAD_INVALID", action="run_analysis_template",
    )
    content, is_error = dispatch(
        "af_ma_query",
        {"action": "run_analysis_template",
         "params": {"template_id": "xbox_daily_usage", "bogus_key": 1}},
        _store(tmp_path),
        _READ_CURRENT,
    )
    assert is_error is False
    body = _payload(content)
    assert body["success"] is False
    assert "bogus_key" in (body["error"] or "")


def test_params_not_object_is_rejected(tmp_path):
    """`params` 形状错（非对象）⇒ 工具层明确拒（不交给适配器崩）。"""
    content, is_error = dispatch(
        "af_ma_query",
        {"action": "run_analysis_template", "params": "not-an-object"},
        _store(tmp_path),
        _READ_CURRENT,
    )
    assert is_error is True
    body = _payload(content)
    assert body["ok"] is False
    assert "params" in body["message"]


# ── ⑥ 既有面不漂 + 不动 IR ──────────────────────────────────────────────


def test_no_new_node_kind():
    """判据 7：不新增节点 kind（AF 的 kind 词表封闭 8 枚）。"""
    assert NODE_KINDS == ("on", "if", "do", "ask", "wait", "set", "pass", "group")


def test_ir_schema_untouched():
    """判据 7：`ir.schema.json` 不在改动面（批0 只动 af_mcp.py）。

    ⛔ 旧写法 `git diff HEAD -- src/autoforge/af_ir` 量的是**工作树脏不脏**——那与批0 无关
    （后续任何批次改 IR 面都会让它假红；AF-847 的 weekdays 正是合法 IR 改动）。
    现在量的是**本批提交**相对它的父提交（批0=`0250f12`）有没有动 IR 面：本测试跟着批0 的
    提交走，只对"批0 自己"负责。
    """
    import subprocess

    out = subprocess.run(
        ["git", "diff", "--name-only", "0250f12^", "0250f12",
         "--", "src/autoforge/af_ir", "ir.schema.json"],
        cwd=str(REPO), capture_output=True, text=True,
    )
    assert out.stdout.strip() == "", f"批0 改动了 IR 面：{out.stdout}"


def test_ma_adapter_untouched():
    """批0 不改 MA：`af_adapters/ma.py` 不在改动面（同上，量批0 自己那一笔）。"""
    import subprocess

    out = subprocess.run(
        ["git", "diff", "--name-only", "0250f12^", "0250f12",
         "--", "src/autoforge/af_adapters/ma.py"],
        cwd=str(REPO), capture_output=True, text=True,
    )
    assert out.stdout.strip() == "", f"批0 改动了 MA 适配器：{out.stdout}"


# ── ⑦ 红线：行尾／环境变量／路径泄露 ─────────────────────────────────────


def test_af_mcp_source_is_lf():
    raw = (REPO / "src" / "autoforge" / "af_mcp.py").read_bytes()
    assert b"\r\n" not in raw, "af_mcp.py 必须 LF（卡面红线）"


def test_error_messages_do_not_leak_absolute_paths(tmp_path):
    """错误信息不泄露服务器绝对路径（本批错误文案都是参数/分流文案，不含路径）。"""
    for args in (
        {"action": "report_automation_outcome"},
        {"action": "ghost"},
        {"action": "run_analysis_template", "params": "bad"},
    ):
        content, is_error = dispatch("af_ma_query", args, _store(tmp_path), _READ_CURRENT)
        assert is_error is True
        msg = _payload(content)["message"]
        assert "E:\\" not in msg and "/vol1/" not in msg and "C:\\" not in msg


def test_handler_signature_accepts_context():
    """`_t_ma_query` 在 `_TOOLS_WITH_CONTEXT` 里 ⇒ 签名带 `current`（主体传递面同形）。"""
    import inspect

    from autoforge.af_mcp import _TOOLS_WITH_CONTEXT

    assert _t_ma_query in _TOOLS_WITH_CONTEXT
    params = list(inspect.signature(_t_ma_query).parameters)
    assert params[:2] == ["store", "args"]
    assert "current" in params

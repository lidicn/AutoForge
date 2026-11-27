# -*- coding: utf-8 -*-
"""AF-834 判据 · AF 侧「按时间窗查设备历史／开启时长」能力＋af_draft hint 工具面一致（2026-11-24）。

**卡面**：`docs/任务卡_AF侧历史查询能力_20261124.md`（AF-PM，AF-Agent 黑盒首单坐实）。

本文件钉四件事：

1. **数学面**：`af_history.compute_usage` 的窗口切分＝**左闭右开**、基线取窗口前最后一条样本、
   同状态连续重报不切段、读不到的状态单独一档；并用**第二套独立算法**（分钟级步进采样）
   对拍同一批样本的开启时长——两套算出来必须逐秒相等，否则是算法错不是样本错。
2. **能力面**：`af_get_entity_history` 真在工具面上、scope＝`read`、走同一套
   dispatch 闸（无身份拒），happy path 回结构化读数；既有 39 枚工具与 `KNOWN_ACTIONS` 不漂。
3. **fail-closed 面**：无数据／实体不存在／名字歧义／窗口非法 ⇒ `ok:false` ＋ `E_HISTORY_*`，
   ⛔ 不返回近似值、⛔ 不静默给 0、⛔ 错误文案里不出现服务器绝对路径。
4. **hint 一致面**：`af_clarify.to_hint()` 的 `next_action` 与**全仓** `next_action` 字面量
   指向的工具都必须在 `tools/list` 里真实存在（原来指的 `af_clarify` 不存在）。

全部离线：数据源用假 `fetch_ha_history`，目录用假 catalog（`svc._catalog` 被替换），
不打真 HA、不读真实 store。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from autoforge import af_mcp, af_service as svc
from autoforge import af_history
from autoforge.af_actions import KNOWN_ACTIONS
from autoforge.af_auth import SCOPES
from autoforge.af_history import HistoryError, Window, compute_usage, parse_samples, parse_window
from autoforge.af_store import GraphStore

_ALL = {"subject": "test-all", "scopes": sorted(SCOPES)}
_READ_ONLY = {"subject": "reader", "scopes": ["read"]}
_TOOL = "af_get_entity_history"


def _text(content) -> str:
    return content[0]["text"]


def _json(content) -> dict:
    return json.loads(_text(content))


# ══ 夹具：假目录 + 假 recorder ═══════════════════════════════════════════

class _FakeCatalog:
    """只提供 `entity_history` 用到的四处：resolve / get_state / ha_url / ha_token / timeout。"""

    ha_url = "http://ha.invalid:8123"
    ha_token = "tok-for-test"
    timeout = 0.2

    def __init__(self, *, candidates=None, exists=()):
        self._candidates = list(candidates or [])
        self._exists = set(exists)

    def resolve(self, name, *, area="", domain="", top_n=8):
        return {"ok": True, "query": name, "candidates": self._candidates}

    def get_state(self, entity_id):
        if entity_id in self._exists:
            return {"ok": True, "entity_id": entity_id, "source": "live", "state": "off"}
        return {"ok": False, "entity_id": entity_id, "error": "不在目录缓存且实时不可达"}


@pytest.fixture()
def store(tmp_path) -> GraphStore:
    return GraphStore(str(tmp_path))


def _use_catalog(monkeypatch, catalog: _FakeCatalog) -> None:
    monkeypatch.setattr(svc, "_catalog", lambda _store, **kwargs: catalog)


def _use_records(monkeypatch, payload) -> None:
    """替掉真出站：`af_history.fetch_ha_history` 是 `query()` 里的模块级查找，替它即可。"""
    monkeypatch.setattr(af_history, "fetch_ha_history", lambda **kwargs: payload)


def _row(state: str, when: str) -> dict:
    return {"entity_id": "climate.xiaomi_cn_533439795_mt0", "state": state, "last_changed": when}


# 卧空那段（与卡面用例同形）：20:00→07:00，基线 off 在窗口前。
_RECORDS = [[
    _row("off", "2026-11-23T19:00:00+08:00"),   # 窗口前：基线
    _row("cool", "2026-11-23T20:30:00+08:00"),
    _row("off", "2026-11-23T22:30:00+08:00"),
    _row("cool", "2026-11-23T23:00:00+08:00"),
    _row("off", "2026-11-24T02:00:00+08:00"),
    _row("heat", "2026-11-24T07:00:00+08:00"),  # 恰在右端：必须不计入
]]

_START = "2026-11-23T20:00:00+08:00"
_END = "2026-11-24T07:00:00+08:00"


def _samples():
    return parse_samples(_RECORDS)


# ══ 一、窗口口径 ══════════════════════════════════════════════════════════

def test_window_is_left_closed_right_open_and_span_checked():
    win = parse_window(_START, _END)
    assert win.span_seconds == 11 * 3600
    desc = win.describe()
    assert desc["semantics"].startswith("[start, end)")     # 左闭右开写进回执，⛔ 只在文档里
    assert desc["timezone"]
    assert desc["naive_assumed_timezone"] is False


def test_naive_input_is_interpreted_in_house_timezone_and_flagged():
    win = parse_window("2026-11-23T20:00:00", "2026-11-24T07:00:00")
    assert win.naive_assumed is True                        # 有损入参必须标出来
    assert win.start.utcoffset() is not None
    assert win.describe()["naive_assumed_timezone"] is True


def test_date_only_input_means_midnight_in_house_timezone():
    win = parse_window("2026-11-23", "2026-11-24")
    assert (win.start.hour, win.start.minute) == (0, 0)
    assert win.span_seconds == 86400


@pytest.mark.parametrize(
    "start,end,sub_code",
    [
        ("2026-11-24T07:00:00+08:00", "2026-11-23T20:00:00+08:00", "E_HISTORY_WINDOW_INVALID"),
        ("2026-11-23T20:00:00+08:00", "2026-11-23T20:00:00+08:00", "E_HISTORY_WINDOW_INVALID"),
        ("nonsense", "2026-11-24T07:00:00+08:00", "E_HISTORY_WINDOW_INVALID"),
        ("2026-01-01", "2026-03-01", "E_HISTORY_WINDOW_TOO_LONG"),
    ],
)
def test_bad_windows_are_refused_explicitly(start, end, sub_code):
    with pytest.raises(HistoryError) as raised:
        parse_window(start, end)
    assert raised.value.sub_code == sub_code


# ══ 二、时长数学（含独立第二算法对拍）════════════════════════════════════

def test_usage_splits_left_closed_right_open_and_excludes_end_boundary():
    win = parse_window(_START, _END)
    usage = compute_usage(_samples(), win)

    assert usage["durations_by_state"] == {"off": 21600, "cool": 18000}
    assert usage["duration"]["active_seconds"] == 18000        # cool 两段相加
    assert usage["duration"]["total_seconds"] == 39600         # 严格等于窗口跨度
    assert usage["transitions"] == 4
    assert usage["coverage"]["complete"] is True
    # 右端那枚 heat 样本不进读数
    assert all(seg["state"] != "heat" for seg in usage["states"])


def _bruteforce_active_seconds(samples, win: Window, active: set[str], step: int = 60) -> int:
    """第二套独立算法：按 60 秒步进采样每个时刻的状态再累加（与区间切分完全不同路）。"""
    points = list(samples)
    total = 0
    moment = win.start
    while moment < win.end:
        state = ""
        for at, st in points:
            if at <= moment:
                state = st
            else:
                break
        if state in active:
            total += step
        moment += timedelta(seconds=step)
    return total


def test_usage_matches_an_independent_minute_step_recomputation():
    """对拍：区间切分 vs 分钟步进，两条完全不同的实现必须逐秒相等。"""
    win = parse_window(_START, _END)
    samples = _samples()
    usage = compute_usage(samples, win, frozenset({"cool"}))
    assert usage["duration"]["active_seconds"] == _bruteforce_active_seconds(samples, win, {"cool"})
    assert usage["duration"]["total_seconds"] == win.span_seconds


def test_reading_audit_is_clean_on_good_usage_and_catches_broken_slices():
    """`ok` 的唯一来源＝这道审计（⛔ 不是字面量）：好读数零问题，坏切分必须读出问题。"""
    win = parse_window(_START, _END)
    usage = compute_usage(_samples(), win)
    assert af_history.audit_reading(usage, win) == []

    dropped = dict(usage)
    dropped["states"] = usage["states"][:-1]          # 漏掉最后一段（模拟切分回归）
    assert af_history.audit_reading(dropped, win), "漏段必须被审计读出来"

    overlapped = json.loads(json.dumps(usage, default=str))
    overlapped["states"][1]["from"] = overlapped["states"][0]["from"]   # 两段重叠
    assert af_history.audit_reading(overlapped, win), "分段重叠必须被审计读出来"

    beyond = json.loads(json.dumps(usage, default=str))
    beyond["states"][-1]["to"] = "2026-11-24T08:00:00+08:00"            # 越出窗口终点
    assert af_history.audit_reading(beyond, win), "越出窗口必须被审计读出来"


def test_same_state_repeats_do_not_split_segments():
    rows = [[
        _row("off", "2026-11-23T19:00:00+08:00"),
        _row("cool", "2026-11-23T20:30:00+08:00"),
        _row("cool", "2026-11-23T21:00:00+08:00"),   # 只刷了属性，状态没变
        _row("off", "2026-11-23T22:30:00+08:00"),
    ]]
    usage = compute_usage(parse_samples(rows), parse_window(_START, _END))
    # off = 20:00→20:30（1800）＋ 22:30→07:00（30600）＝ 32400；cool = 20:30→22:30 ＝ 7200
    assert usage["durations_by_state"] == {"off": 32400, "cool": 7200}
    assert usage["duration"]["total_seconds"] == 39600
    assert usage["transitions"] == 2                     # 3 段，2 次状态变化


def test_unknown_states_are_neither_on_nor_off():
    rows = [[
        _row("off", "2026-11-23T19:00:00+08:00"),
        _row("unavailable", "2026-11-23T20:30:00+08:00"),
        _row("cool", "2026-11-23T22:30:00+08:00"),
    ]]
    usage = compute_usage(parse_samples(rows), parse_window(_START, _END))
    assert usage["duration"]["unknown_seconds"] == 7200
    assert usage["durations_by_state"]["unavailable"] == 7200
    assert usage["duration"]["active_seconds"] == 30600   # unavailable 不算开启


def test_explicit_active_states_override_the_default_rule():
    win = parse_window(_START, _END)
    usage = compute_usage(_samples(), win, frozenset({"off"}))
    assert usage["duration"]["active"]["mode"] == "explicit"
    assert usage["duration"]["active_seconds"] == 21600
    assert usage["duration"]["active"]["states"] == ["off"]


def test_missing_baseline_reports_a_start_gap_instead_of_guessing():
    rows = [[_row("cool", "2026-11-23T21:00:00+08:00")]]
    usage = compute_usage(parse_samples(rows), parse_window(_START, _END))
    assert usage["coverage"]["baseline_known"] is False
    assert usage["coverage"]["start_gap_seconds"] == 3600     # 20:00→21:00 无样本
    assert usage["coverage"]["complete"] is False             # ⛔ 缺数据不报完整
    assert usage["duration"]["total_seconds"] == 36000


# ══ 三、工具面：存在性 / scope / 既有面不漂 ═══════════════════════════════

_BASELINE_TOOLS = {
    # AF-834 之前的 39 枚（现读自基线 af5ee3a 的 `af_mcp.TOOLS`，逐枚抄录——这张表就是
    # 「既有工具面不漂」的 pin：本卡只许 +1、批0 再 +1（现读 41），任何改名/少一枚都该红）。
    "af_draft", "af_apply", "af_test_submit", "af_test_report", "af_test_clear", "af_health",
    "af_request_pair", "af_pair", "af_refresh_catalog", "af_resolve_entity", "af_remember_entity",
    "af_list_entities", "af_get_entity_state", "af_catalog", "af_build", "af_compile_spec",
    "af_simulate", "af_list_graphs", "af_quarantine", "af_delete_graph", "af_get_graph",
    "af_graphs_by_tag", "af_conf", "af_set_tags", "af_enable_by_tag", "af_export_store",
    "af_import_store", "af_save", "af_diff", "af_live_run", "af_grant", "af_order", "af_scene",
    "af_whoami", "af_guide", "af_experience", "af_telemetry", "af_deploy", "af_deploy_status",
}


def _tool_map() -> dict[str, tuple]:
    return {tool[0]: tool for tool in af_mcp.TOOLS}


def test_history_tool_exists_on_the_face_with_read_scope():
    tools = _tool_map()
    assert _TOOL in tools, "AF-834 的 MCP 只读工具没落到工具面上"
    name, desc, schema, handler, scope = tools[_TOOL]
    assert scope == "read"                       # 卡面判据 6：走 read scope，不越写闸
    assert handler.__name__ == "_t_get_entity_history"
    assert set(schema["properties"]) >= {"entity_id", "name", "start", "end", "aggregate", "active_states"}
    assert schema["required"] == ["start", "end"]
    assert "左闭右开" in desc and "recorder" in desc
    assert "af_get_entity_history" in _TOOL


def test_existing_tool_face_did_not_drift_only_one_added():
    """既有工具面不漂：别的名字一个不多一个不少，只多出本卡＋批0 的两枚。

    历史保持：AF-834（2026-11-24）39→40（+`_TOOL`）；批0（2026-11-27）40→41
    （+`af_ma_query`）。本卡自身只加一枚，批0 又合法加一枚，计数抬到真实读数。
    """
    names = {tool[0] for tool in af_mcp.TOOLS}
    baseline = {name for name in _BASELINE_TOOLS if name != "af_query_history_unused"}
    assert names - baseline == {_TOOL, "af_ma_query"}, sorted(names - baseline)
    assert baseline - names == set(), sorted(baseline - names)
    assert len(af_mcp.TOOLS) == len(baseline) + 2


def test_known_actions_untouched_by_this_card():
    """IR 动作域不漂：没有 history/recorder/统计域被顺手加进来（卡面判据 5）。"""
    assert all(domain not in KNOWN_ACTIONS for domain in ("history", "recorder", "statistics"))
    assert ("climate", "set_hvac_mode") in KNOWN_ACTIONS     # 既有面抽样仍在
    assert ("light", "turn_on") in KNOWN_ACTIONS


# ══ 四、dispatch 全链：闸 / happy path / 留痕 ══════════════════════════════

def test_history_tool_refuses_without_identity(store, monkeypatch):
    monkeypatch.delenv("AUTORGE_MCP_ALLOW_NO_TOKEN", raising=False)
    monkeypatch.delenv("AUTOFORGE_MCP_ALLOW_NO_TOKEN", raising=False)
    _use_catalog(monkeypatch, _FakeCatalog())
    content, is_error = af_mcp.dispatch(
        _TOOL, {"entity_id": "climate.air", "start": _START, "end": _END}, store, None
    )
    assert is_error is True
    assert "默认拒绝" in _text(content)          # 未带身份 ⇒ 走 _guard 的默认拒绝


def test_history_tool_returns_structured_reading_end_to_end(store, monkeypatch):
    _use_catalog(monkeypatch, _FakeCatalog(exists=("climate.xiaomi_cn_533439795_mt0",)))
    _use_records(monkeypatch, _RECORDS)
    seen: list[str] = []
    monkeypatch.setattr(svc, "record_query",
                        lambda _store, *, entity_id, caller="": seen.append(entity_id))

    content, is_error = af_mcp.dispatch(
        _TOOL,
        {"entity_id": "climate.xiaomi_cn_533439795_mt0", "start": _START, "end": _END},
        store, _READ_ONLY,
    )
    assert is_error is False, _text(content)
    body = _json(content)
    assert body["ok"] is True
    assert body["source"] == "ha_recorder"
    assert body["entity_id"] == "climate.xiaomi_cn_533439795_mt0"
    assert body["window"]["semantics"].startswith("[start, end)")
    assert body["durations_by_state"] == {"off": 21600, "cool": 18000}
    assert body["duration"]["active_seconds"] == 18000
    assert body["duration"]["total_seconds"] == 39600
    assert body["aggregate"] == "both"
    assert body["states"][0]["state"] == "off"
    assert body["requested_by"] == "reader"     # 主体递到了服务层（不是空串/工具名）
    assert seen == ["climate.xiaomi_cn_533439795_mt0"]     # 留痕落了一条


def test_aggregate_states_only_omits_the_duration_block(store, monkeypatch):
    _use_catalog(monkeypatch, _FakeCatalog(exists=("climate.air",)))
    _use_records(monkeypatch, _RECORDS)
    monkeypatch.setattr(svc, "record_query", lambda *a, **k: None)
    body = _json(af_mcp.dispatch(
        _TOOL, {"entity_id": "climate.air", "start": _START, "end": _END, "aggregate": "duration"},
        store, _READ_ONLY,
    )[0])
    assert body["ok"] is True
    assert "states" not in body                 # 只要时长就别塞整串片段
    assert body["duration"]["active_seconds"] == 18000


def test_name_resolution_happy_path_uses_catalog(store, monkeypatch):
    catalog = _FakeCatalog(
        candidates=[{"entity_id": "climate.bedroom", "confidence": "high", "matched_by": "alias"}],
        exists=("climate.bedroom",),
    )
    _use_catalog(monkeypatch, catalog)
    _use_records(monkeypatch, _RECORDS)
    monkeypatch.setattr(svc, "record_query", lambda *a, **k: None)
    body = _json(af_mcp.dispatch(
        _TOOL, {"name": "卧室空调", "start": _START, "end": _END}, store, _READ_ONLY,
    )[0])
    assert body["ok"] is True
    assert body["entity_id"] == "climate.bedroom"
    assert body["resolved_by"] == "alias"


# ══ 五、fail-closed：四个「报缺」面 ═══════════════════════════════════════

def test_no_data_is_explicit_and_never_a_silent_zero(store, monkeypatch):
    _use_catalog(monkeypatch, _FakeCatalog(exists=("climate.air",)))
    _use_records(monkeypatch, [[]])             # recorder 有该实体但窗口内零记录
    monkeypatch.setattr(svc, "record_query", lambda *a, **k: None)

    body = _json(af_mcp.dispatch(
        _TOOL, {"entity_id": "climate.air", "start": _START, "end": _END}, store, _READ_ONLY,
    )[0])
    assert body["ok"] is False
    assert body["error"]["code"] == "E_HISTORY_NO_DATA"
    assert "duration" not in body               # ⛔ 不返回近似值/0 秒假读数
    assert body["error"]["fix"]["fallback_available"] is False   # 回退口径未接线，如实说


def test_unknown_entity_id_reports_entity_not_found(store, monkeypatch):
    """实体不存在 vs 窗口内无数据：两者必须分得开（前者要指回 af_resolve_entity）。"""
    _use_catalog(monkeypatch, _FakeCatalog(exists=()))
    _use_records(monkeypatch, [[]])
    monkeypatch.setattr(svc, "record_query", lambda *a, **k: None)
    body = _json(af_mcp.dispatch(
        _TOOL, {"entity_id": "climate.does_not_exist", "start": _START, "end": _END},
        store, _READ_ONLY,
    )[0])
    assert body["ok"] is False
    assert body["error"]["code"] == "E_HISTORY_ENTITY_NOT_FOUND"
    assert body["error"]["fix"]["next_action"] == "af_resolve_entity"


def test_ambiguous_name_is_refused_with_candidates(store, monkeypatch):
    catalog = _FakeCatalog(candidates=[
        {"entity_id": "light.a", "confidence": "medium", "matched_by": "friendly_name_substr"},
        {"entity_id": "light.b", "confidence": "medium", "matched_by": "friendly_name_substr"},
    ])
    _use_catalog(monkeypatch, catalog)
    _use_records(monkeypatch, _RECORDS)
    monkeypatch.setattr(svc, "record_query", lambda *a, **k: None)
    body = _json(af_mcp.dispatch(
        _TOOL, {"name": "书房灯", "start": _START, "end": _END}, store, _READ_ONLY,
    )[0])
    assert body["ok"] is False
    assert body["error"]["code"] == "E_HISTORY_ENTITY_AMBIGUOUS"
    assert body["error"]["fix"]["candidates"] == ["light.a", "light.b"]   # ⛔ 不替调用方任选


def test_missing_entity_argument_is_refused(store, monkeypatch):
    _use_catalog(monkeypatch, _FakeCatalog())
    monkeypatch.setattr(svc, "record_query", lambda *a, **k: None)
    body = _json(af_mcp.dispatch(_TOOL, {"start": _START, "end": _END}, store, _READ_ONLY)[0])
    assert body["ok"] is False
    assert body["error"]["code"] == "E_HISTORY_ENTITY_REQUIRED"


def test_bad_window_and_bad_aggregate_are_refused(store, monkeypatch):
    _use_catalog(monkeypatch, _FakeCatalog(exists=("climate.air",)))
    monkeypatch.setattr(svc, "record_query", lambda *a, **k: None)
    bad_window = _json(af_mcp.dispatch(
        _TOOL, {"entity_id": "climate.air", "start": _END, "end": _START}, store, _READ_ONLY,
    )[0])
    assert bad_window["error"]["code"] == "E_HISTORY_WINDOW_INVALID"

    _use_records(monkeypatch, _RECORDS)
    bad_agg = _json(af_mcp.dispatch(
        _TOOL, {"entity_id": "climate.air", "start": _START, "end": _END, "aggregate": "avg"},
        store, _READ_ONLY,
    )[0])
    assert bad_agg["error"]["code"] == "E_HISTORY_AGGREGATE_INVALID"

    empty_active = _json(af_mcp.dispatch(
        _TOOL, {"entity_id": "climate.air", "start": _START, "end": _END, "active_states": []},
        store, _READ_ONLY,
    )[0])
    assert empty_active["error"]["code"] == "E_HISTORY_AGGREGATE_INVALID"   # 空口径＝静默 0，拒


def test_error_payloads_never_leak_server_paths(store, monkeypatch):
    _use_catalog(monkeypatch, _FakeCatalog(exists=()))
    _use_records(monkeypatch, [[]])
    monkeypatch.setattr(svc, "record_query", lambda *a, **k: None)
    blob = _text(af_mcp.dispatch(
        _TOOL, {"entity_id": "climate.nope", "start": _START, "end": _END}, store, _READ_ONLY,
    )[0])
    for marker in ("C:\\", "E:\\", "/vol1/", "/data/", "/home/"):
        assert marker not in blob, (marker, blob)


# ══ 六、hint 与工具面一致（附带小件）══════════════════════════════════════

def test_clarify_hint_points_at_a_real_tool():
    from autoforge.af_clarify import ClarifyReport, Slot

    rep = ClarifyReport(slots=[Slot(slot_id="do[0].target", kind="entity_missing", why="t")])
    hint = rep.to_hint()
    assert hint["code"] == "E_CLARIFY_NEEDED"
    assert hint["next_action"] in _tool_map(), f"hint 指向不存在的工具：{hint['next_action']}"
    assert hint["next_action"] == "af_draft"          # 补齐槽位后重新起草，是真实可走的下一步
    assert hint["slots"] == ["do[0].target"]


_NEXT_ACTION_RE = re.compile(r'"next_action"\s*:\s*"([^"]+)"')


def test_every_next_action_literal_points_at_a_real_tool():
    """全仓扫描：`next_action` 的首个 token 若像工具名（af_ 开头），必须在 tools/list 里存在。"""
    root = Path(svc.__file__).resolve().parent
    names = set(_tool_map())
    offenders: list[str] = []
    for path in sorted(root.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for match in _NEXT_ACTION_RE.finditer(text):
            token = match.group(1).split()[0] if match.group(1).split() else ""
            if token.startswith("af_") and token not in names:
                offenders.append(f"{path.name}: {token}")
    assert offenders == [], f"next_action 指向不存在的工具：{offenders}"


# ══ 七、真实读数对拍（卡面用例：卧空空调，数据源＝真实 HA recorder 回执）═══════

_EVIDENCE = Path(
    r"E:\NAS\AutoForge\探针证据\AF_Agent_黑盒首单_卧空时长查询_20261124"
    r"\raw_ha_recorder_history_卧空_20261123T2000_20261124T0700.json"
)

#: 真实回执（885 条样本、窗口内 3 段）**独立手算**得出的口径：
#: off 20:00:00 → 21:40:19.464592（1h40m19s ＝ 6019s）＋ off 05:50:00.190470 → 07:00:00（1h10m ＝ 4200s）
#: ⇒ off 合计 10219s；cool 21:40:19 → 05:50:00 ⇒ 29381s。合计恰为窗口跨度 39600s。
_REAL_EXPECT = {"off": 10219, "cool": 29381}


def test_real_recorder_reading_matches_an_independent_hand_calculation():
    """卡面判据 2：返回时长与所选数据源（HA recorder）对拍一致。

    证据件由生产 HA（容器内只读 `/api/history/period`）拉取后落盘在探针证据目录；
    这里离线重放给 `compute_usage`，再与**独立手算**的跳变表逐秒对拍。
    证据件不在盘时**显式 skip**（这是仓外本地件，CI 不依赖它），⛔ 不静默算成通过。
    """
    if not _EVIDENCE.is_file():
        pytest.skip(f"证据件不在盘：{_EVIDENCE}")
    samples = parse_samples(json.loads(_EVIDENCE.read_text(encoding="utf-8")))
    window = parse_window(_START, _END)
    usage = compute_usage(samples, window)

    assert usage["durations_by_state"] == _REAL_EXPECT
    assert usage["duration"]["active_seconds"] == _REAL_EXPECT["cool"]
    assert usage["duration"]["total_seconds"] == window.span_seconds
    assert usage["transitions"] == 2           # 20:00 off → 21:40:19 cool → 05:50 off
    assert usage["coverage"]["baseline_known"] is True
    assert usage["coverage"]["complete"] is True

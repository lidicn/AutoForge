# -*- coding: utf-8 -*-
"""AF-856 判据 · mimo 列表卡「预演效果」改结构化摘要＋friendly_name（2026-12-15，出资人需求）。

**需求**：列表卡片里那段全量 NL 渲染是流水账，自动化多了没法看；设备名只用
friendly_name（中文），⛔ 不出现 entity_id 英文长串。

**口径**（⛔ watch.log 的全量 NL 渲染不动——那是诊断面）：
- `preview_nl` 从 `render_graph().text` 换成 `render_summary()`：触发一行＋动作至多两步，
  问句/播报引号原样保留，`ask.timeout` 给「Ns 内等回答」，超时/失败兜底分支不进摘要；
- 设备名查 catalog 的 `display_names`，**查不到的实体原样显示 entity_id**（⛔ 不编名字）；
- 确定性同 NL 渲染器：同图必得同文。
"""

from __future__ import annotations

import pytest

from autoforge.af_ir import Graph, load_graph
from autoforge.af_nl import render_graph, render_summary

ASK_IR: dict = {
    "ir_version": "0.2.1", "version": 1, "mode": "single",
    "id": "af_ask_humidifier", "name": "主卧加湿器问询",
    "automations": [
        {
            "ir_version": "0.2.1", "id": "af_ask_humidifier", "name": "主卧加湿器问询",
            "version": 1, "mode": "single",
            "nodes": [
                {"id": "t1", "kind": "on",
                 "trigger": {"type": "state", "entity_id": "sensor.bedroom_humidity", "below": 40}},
                {"id": "c1", "kind": "if",
                 "expr": {"op": "is_off", "value": {"var": "entity.humidifier.x"}}},
                {"id": "q1", "kind": "ask", "prompt": "卧室湿度偏低，要打开加湿器吗？",
                 "timeout": "60s", "session": "room"},
                {"id": "p1", "kind": "pass"},
            ],
            "edges": [{"from": "t1", "to": "c1", "kind": "then"},
                      {"from": "c1", "to": "q1", "kind": "then"},
                      {"from": "q1", "to": "p1", "kind": "then"}],
        }
    ],
}

NAMES = {
    "sensor.bedroom_humidity": "卧室湿度",
    "humidifier.x": "卧室加湿器",
}


def _g(ir: dict) -> Graph:
    return load_graph(ir)


# ── S1：形状——两三行内、触发用比较词、问句引号原样、超时给「内等回答」──────

def test_s1_summary_shape_and_quoted_prompt():
    text = render_summary(_g(ASK_IR), NAMES)
    lines = [l for l in text.splitlines() if l.strip()]
    assert len(lines) == 1, f"摘要必须一行说完（卡面：两三行内）：{text!r}"
    assert "低于" in text and "40" in text, "触发阈值要用「低于 40」"
    assert "问“卧室湿度偏低，要打开加湿器吗？”" in text, "问句引号原样保留"
    assert "60s 内等回答" in text or "1 分钟 内等回答" in text, text
    assert "如果你拒绝" not in text and "如果超时" not in text, "兜底分支不进摘要"
    assert "-bedroom_humidity" not in text.replace("卧室湿度", "") and "humidifier.x" not in text, (
        f"设备名必须是 friendly_name：{text!r}"
    )


# ── S2：friendly_name 映射——查不到的实体原样显示，⛔ 不编名字 ──────────────

def test_s2_unknown_entities_stay_as_entity_ids():
    text = render_summary(_g(ASK_IR), {})
    assert "sensor.bedroom_humidity" in text
    assert "低于" in text  # 条件语义仍在，只是名字回退


def test_s2b_partial_names_replace_only_known_ones():
    text = render_summary(_g(ASK_IR), {"sensor.bedroom_humidity": "卧室湿度"})
    assert "卧室湿度" in text
    assert "humidifier.x" in text, "目录里没有的实体 ⛔ 不许编名字"


# ── S3：确定性——同图必得同文（与 NL 渲染器同一条纪律）──────────────────────

def test_s3_deterministic():
    assert render_summary(_g(ASK_IR), NAMES) == render_summary(_g(ASK_IR), NAMES)


# ── S4：与 render_graph 分工——诊断面全量口径不动 ───────────────────────────

def test_s4_render_graph_keeps_full_semantics():
    full = render_graph(_g(ASK_IR)).text
    assert "如果你拒绝" in full or "超时" in full, "watch.log 诊断面必须保留兜底语义"
    assert "【主卧加湿器问询】" in full
    # 摘要不含这些诊断面细节
    brief = render_summary(_g(ASK_IR), NAMES)
    assert "如果你拒绝" not in brief


# ── S5：播报（pass.announce）引号原样保留 ─────────────────────────────────

ANNOUNCE_IR: dict = {
    "ir_version": "0.2.1", "version": 1, "mode": "single",
    "id": "af_wash_done", "name": "洗衣机洗完提醒",
    "automations": [
        {
            "ir_version": "0.2.1", "id": "af_wash_done", "name": "洗衣机洗完提醒",
            "version": 1, "mode": "single",
            "nodes": [
                {"id": "t1", "kind": "on",
                 "trigger": {"type": "state", "entity_id": "binary_sensor.washer", "to": "off"}},
                {"id": "p1", "kind": "pass", "name": "播报",
                 "announce": "西门子洗衣机 洗衣程序完成"},
            ],
            "edges": [{"from": "t1", "to": "p1", "kind": "then"}],
        }
    ],
}


def test_s5_pass_announce_is_quoted_verbatim():
    text = render_summary(_g(ANNOUNCE_IR), {"binary_sensor.washer": "洗衣机"})
    assert "播“西门子洗衣机 洗衣程序完成”" in text, text
    assert "binary_sensor.washer" not in text

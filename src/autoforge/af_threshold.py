# -*- coding: utf-8 -*-
"""AF-849：触发层「数值阈值边界」的**单一语义实现**。

IR 层 `on` 触发器新增两个数值边界键（与 `to` 互斥，build 期由 schema + 校验闸拒）：

- ``above: X`` —— 状态从 **≤X 一侧跨到 >X 一侧** 时触发（严格大于：`=X` 不触发）；
- ``below: X`` —— 状态从 **≥X 一侧跨到 <X 一侧** 时触发（严格小于：`=X` 不触发）。

两种求值口径（同一份实现，三面共用）：

1. **跨过（edge）**：派发闸用。需要「前值」与「新值」两端，
   判据是 ``old ≤ X < new``（above）／``new < X ≤ old``（below）。
   ⛔ 前值缺失 ⇒ 无法证明「跨过」⇒ 不触发（fail-closed，不猜）。
2. **在位（level）**：`for` 到期复查、group-and 子条件、入口前提、边沿前提用。
   只问「现在是否还在阈值那一侧」：``current > X``（above）／``current < X``（below）。

为什么必须只有一份实现：本仓历史上的头号坑就是「仿真绿、真机不触发」——
同一条 IR 在两套触发代码里各解一次，迟早分叉。所以 `af_scheduler` 里**每一处**
阈值判定都调本模块，仿真（`af_service.simulate_track`）与实时（`af_live`/`af_watch`）
又共用同一个 `Scheduler`，三面自然同语义。

**前值从哪来**（也是三面必须对齐的一环）：

- 事件 payload 的 ``previous_state``（首选，本卡新增，专供阈值）；
- 事件 payload 的 ``old_state``（次选：`from` 语义用的同一个键，手工构造事件时可用）；
- 都没有 ⇒ 视为「前值未知」⇒ 跨过判据不成立。

实时面 `af_live.parse_ha_event` 会把 HA 事件的 ``old_state.state`` 填进
``previous_state``；仿真面 `Runtime.emit` / 两条回放腿在改状态**之前**抓前值再填。
⛔ 不复用 `old_state` 作为唯一来源：它同时是 `trigger.from` 的判据，本卡不动那套语义。

**非数值一律 fail-closed**：``unknown`` / ``unavailable`` / 空串 / 任意非数字字符串 /
布尔 / NaN / ±Inf ⇒ 不跨过、不在位、不触发。⛔ 绝不当 0 处理——把失联设备读成 0
恰好会让「照度 <20 开灯」在传感器掉线时疯狂开灯，这是阈值触发最危险的失效方向。
"""

from __future__ import annotations

import math
from typing import Any, Mapping

__all__ = [
    "crosses",
    "has_threshold",
    "level_holds",
    "parse_level",
    "previous_state_of",
]


def parse_level(value: Any) -> float | None:
    """把状态值解析成可比较的浮点数；**非数值返回 None**（fail-closed）。

    接受：int/float（布尔除外）、可被 `float()` 解析的数字字符串（含前后空白）。
    拒绝：None、布尔、NaN、±Inf、`unknown`/`unavailable`/其它非数字串、容器类型。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(num):
        return None
    return num


def previous_state_of(payload: Mapping[str, Any] | None) -> Any:
    """取「本次事件之前的状态」：`previous_state` 优先，其次 `old_state`，否则 None。"""
    if not payload:
        return None
    if "previous_state" in payload:
        return payload.get("previous_state")
    return payload.get("old_state")


def crosses(old: Any, new: Any, *, above: float | None = None, below: float | None = None) -> bool:
    """跨过判据（派发闸）：`above` ⇒ old ≤ X < new；`below` ⇒ new < X ≤ old。

    前值或新值任一非数值 ⇒ False（无法证明跨过）。两者都未给 ⇒ False
    （调用方不该走到这里；返回 False 比猜一个方向安全）。
    """
    old_num = parse_level(old)
    new_num = parse_level(new)
    if old_num is None or new_num is None:
        return False
    if above is not None and below is None:
        return old_num <= above < new_num
    if below is not None and above is None:
        return new_num < below <= old_num
    return False


def level_holds(value: Any, *, above: float | None = None, below: float | None = None) -> bool:
    """在位判据（`for` 复查／快照求值）：`above` ⇒ value > X；`below` ⇒ value < X。

    非数值 ⇒ False（fail-closed：掉线不等于"低于阈值"）。
    """
    num = parse_level(value)
    if num is None:
        return False
    if above is not None and below is None:
        return num > above
    if below is not None and above is None:
        return num < below
    return False


def has_threshold(trigger: Any) -> bool:
    """该触发器是否带数值阈值（供调用点分派，⛔ 不重复判断字段组合）。"""
    return (
        getattr(trigger, "above", None) is not None
        or getattr(trigger, "below", None) is not None
    )

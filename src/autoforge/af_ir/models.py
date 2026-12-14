"""AutoForge IR 数据模型。

铁律（IR_AND_RUNTIME §1）：**Graph 是唯一真相**。
- 序列化的唯一真相是 `schema/ir.schema.json`（JSON Schema）
- 本模块的 dataclass 只是它的 **Python 投影**，方便运行时操作
- 增删字段必须**先改 schema 再改这里**，反过来即违反铁律

已实现（原 P1 预留）：`emit`（v0.3.0 跨自动化事件·**发布侧**，节点字段形态，见 `EmitDecl`）、
`persist`（实例持久化与崩溃恢复，见 `af_persist`）。

仍为保留位：`fn` —— 允许出现在 IR 中但 Runtime 读到即报未实现（属 v1.0.0 评估范围）。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

import jsonschema
from jsonschema import Draft202012Validator

__all__ = [
    "IR_VERSION",
    "GROUP_IR_VERSION",
    "SUPPORTED_IR_VERSIONS",
    "is_supported_ir_version",
    "NODE_KINDS",
    "GROUP_MODES",
    "GROUP_MODE_SEQUENCE",
    "GROUP_MODE_PARALLEL",
    "EDGE_KINDS",
    "EDGE_PRIORITY",
    "VAR_TYPES",
    "IRValidationError",
    "MAX_TRIGGER_DEPTH",
    "MAX_PARAM_DEPTH",
    "TriggerDepthError",
    "ParamDepthError",
    "check_trigger_depth",
    "check_param_depth",
    "assert_param_budget",
    "MAX_IR_DEPTH",
    "IRDepthError",
    "check_ir_depth",
    "EmitDecl",
    "AskSpec",
    "AskAnswer",
    "Trigger",
    "threshold_shape_error",
    "THRESHOLD_KEYS",
    "Node",
    "Edge",
    "VarDecl",
    "Automation",
    "Graph",
    "load_automation",
    "load_graph",
    "validate_automation",
]

IR_VERSION = "0.2.1"

#: IR 版本枚举单一真值源（决策 D：v2.3 引入 group 容器节点时在此追加 "0.3.0"，
#: schema 的 ir_version.enum 必须与之保持同步——灰度兼容旧 IR，旧版本不被拒绝）。
SUPPORTED_IR_VERSIONS: tuple[str, ...] = ("0.2.1", "0.3.0")

#: group 容器节点（v2.3/F9，决策 D）落地版本：compose_group 产出的复合 IR 打此版本，
#: 与 SUPPORTED_IR_VERSIONS / schema 的 ir_version.enum 同源。勿用 0.2.1 承载 group
#: ——旧版本消费者无法理解 mode='group'，版本号必须诚实反映所用能力。
GROUP_IR_VERSION = "0.3.0"


def is_supported_ir_version(version: str) -> bool:
    """该 IR 版本是否被当前运行时接受（与 schema 的 ir_version.enum 同源）。"""
    return version in SUPPORTED_IR_VERSIONS

#: 8 种节点（fn 为远期预留，G1 不实现）
NODE_KINDS = ("on", "if", "do", "ask", "wait", "set", "pass", "group")

#: group 容器节点的子编排方式（v2.3/F9 第 3 步②）。schema 的 node.mode.enum 与此同源，
#: 同步由 tests/test_af_ir_group_mode.py 钉住——历史上 kind/ir_version 两处枚举都靠人记，
#: 结果 af_spec 的 _NODE_KINDS 已经漏了 group 而无人报红。
GROUP_MODES: tuple[str, ...] = ("sequence", "parallel")
GROUP_MODE_SEQUENCE = "sequence"
GROUP_MODE_PARALLEL = "parallel"

#: 6 种边（`on_error` 是 v0.2 新增的第 6 种）
EDGE_KINDS = ("then", "yes", "no", "default", "on_timeout", "on_cancel", "on_error")

#: 边优先级（冲突消解，强制）：中断 > 失败 > 超时 > 明确应答/正常流转 > 兜底
#: 注意 `yes`/`no` 与 `then` 同层；`default` 永远最低
EDGE_PRIORITY: tuple[str, ...] = (
    "on_cancel",
    "on_error",
    "on_timeout",
    "yes",
    "no",
    "then",
    "default",
)

VAR_TYPES = ("numeric", "boolean", "string", "enum")

SCHEMA_PATH = Path(__file__).parent / "schema" / "ir.schema.json"

# 运行时读到即报未实现的保留字段（`emit` 已于 v0.3.0 实现，`persist` 于 P1 实现）
_RESERVED_NODE_KEYS = ("fn",)


class IRValidationError(Exception):
    """IR 未通过 JSON Schema 校验。"""

    def __init__(self, message: str, errors: Sequence[Any] = ()):
        super().__init__(message)
        self.errors = list(errors)


#: trigger group 嵌套深度上限（F6）——**单一真值源**：`Trigger` 的每一个递归走者都引这个常数。
#: 与 `expr.MAX_EXPR_DEPTH` / `condition_norm.MAX_CNF_CLAUSES` 同口径；condition 侧有预算、
#: trigger 侧一个都没有，正是第十七轮实测确证的那道缺口。
MAX_TRIGGER_DEPTH = 32


class TriggerDepthError(ValueError):
    """trigger group 嵌套超预算或自引用（F6）。

    基类选 `ValueError`：`entity_ids` / `leaf_triggers` 这两条腿历史上抛的就是裸 ValueError，
    调用方按 ValueError 兜底的不能因为换成具名异常而漏接（换名是为了能判据，不是为了改契约）。
    """


def check_trigger_depth(depth: int, where: str) -> None:
    if depth > MAX_TRIGGER_DEPTH:
        raise TriggerDepthError(
            f"trigger group 嵌套超过预算 {MAX_TRIGGER_DEPTH}（{where}）——"
            f"拒绝继续递归（手工构造的深嵌套或自引用都会走到这里，RecursionError 不是兜底）"
        )


#: params / 泛容器（dict·list 值、快照、版本投影）的嵌套深度上限。
#: 表达式侧有 `MAX_EXPR_DEPTH`、trigger 侧有 `MAX_TRIGGER_DEPTH`，剩下这类"结构不限定形状"
#: 的容器此前两条腿都没预算：实测 json 能稳定送达 ≥1000 层嵌套，而泛容器递归走者在
#: 993 层 RecursionError（第二十轮 F2）。仓内 17 份样例 IR 整篇容器嵌套最大 9 层（当场实测），
#: 取 64 既给真实数据留量又远低于解释器栈上限；深度超限与自引用是同一条判据（环必然一路加深），
#: 所以宁可抛具名异常，也不让 RecursionError 漏出去。
MAX_PARAM_DEPTH = 64


class ParamDepthError(ValueError):
    """params / 泛容器嵌套超预算或自引用（第二十轮 F2）。"""


def check_param_depth(depth: int, where: str) -> None:
    if depth > MAX_PARAM_DEPTH:
        raise ParamDepthError(
            f"参数容器嵌套超过预算 {MAX_PARAM_DEPTH}（{where}）——"
            f"拒绝继续递归（深嵌套 JSON 或自引用容器都会走到这里）"
        )


def assert_param_budget(obj: Any, where: str) -> None:
    """校验闸用的深度探针：只验形状、不产出结构，走的仍是 `MAX_PARAM_DEPTH` 这一份预算。

    第二十轮 F2 的口径补齐：预算原本只装在**遍历腿**上（版本投影、冲突内省、NL 渲染…），
    闸门却没有这一项 —— 于是"build 放行、运行期每次内省都失败"的 IR 能进库；而冲突内省
    失败会被 `af_conflict_runtime.dispatch` 的 `except Exception` 变成降级放行（冲突锁旁路）。
    把同一份预算也装到闸门口，坏形状在编译期就红。

    自引用不需要 visited：环每绕一圈深度就 +1，必然撞上限。
    """

    def _walk(node: Any, _depth: int) -> None:
        check_param_depth(_depth, where)
        if isinstance(node, Mapping):
            for value in node.values():
                _walk(value, _depth + 1)
        elif isinstance(node, (list, tuple, set, frozenset)):
            for value in node:
                _walk(value, _depth + 1)

    _walk(obj, 0)


# ─────────────────────────────────────────────────────────────────────
# schema 校验前的整篇深度闸（AF1）
# ─────────────────────────────────────────────────────────────────────

#: 整篇 IR 的容器嵌套上限——**装在 jsonschema 之前**，因为 `$ref` 展开自己会先把栈打爆。
#:
#: 三条域预算（`MAX_EXPR_DEPTH=32`／`MAX_TRIGGER_DEPTH=32`／`MAX_PARAM_DEPTH=64`）都装在
#: 语义编译与遍历腿上；`POST /api/build` 这条链在走到它们之前先要过 schema，而深嵌套
#: `expr` 会让 jsonschema 在递归展开 `$ref` 时 `RecursionError`——Starlette 兜底成 **HTTP 500**
#: 而不是 400。护栏装在调用方不走到的阶段，是本仓第九次同一形态（第一期 F10／doubao-butler D6）。
#:
#: 上限取 128，两个数都是现读量出来的（`sys.setrecursionlimit(1000)`，直喂 `validate_automation`）：
#: - **合法上界 = 70**：expr 打满 `MAX_EXPR_DEPTH=32` 时整篇深度 70；trigger 打满 32 时 69；
#:   params 打满 64 时 69；仓内 28 份合法 IR 形状的最大整篇深度只有 8。
#:   ⇒ 审计副本里的 64 不是"错误信息变粗略"，而是**把预算内合法的 IR 直接拒掉**（64 < 70）。
#: - **实测爆栈点 = 250**：expr 122 层（整篇 248 未崩、250 崩）。
#:   ⇒ 128 对合法上界留 1.8 倍余量，对爆栈点留 1.9 倍余量（服务端栈先被 asyncio/starlette 用掉
#:   一截，余量只能比裸脚本实测更保守）。
#: - `json.loads` 要到列表深度 1000 才崩 ⇒ 深嵌套请求体确实能走到 schema 这一站，闸装在这里对得上。
MAX_IR_DEPTH = 128


class IRDepthError(IRValidationError):
    """整篇 IR 嵌套超 `MAX_IR_DEPTH`（AF1）。

    继承 `IRValidationError` 而不是另立门牌：`api_build`／`api_evolve`／NL 侧已经按
    `IRValidationError` 把 400 出口写好了，深嵌套要的正是"400 + 说清是哪一类"，不是新契约。
    """


def _exceeds_container_depth(obj: Any, limit: int) -> bool:
    """整篇容器深度是否超过 `limit`。**迭代**（显式栈）且一超限就退出。

    本函数存在的意义就是防止递归走者被深嵌套压垮，所以它自己绝不能递归；
    早停同时避免"为了数深度把整份大 IR 走一遍"。
    """
    stack: list[tuple[Any, int]] = [(obj, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > limit:
            return True
        if isinstance(node, Mapping):
            stack.extend((value, depth + 1) for value in node.values())
        elif isinstance(node, (list, tuple, set, frozenset)):
            stack.extend((value, depth + 1) for value in node)
    return False


def check_ir_depth(data: Any, where: str) -> None:
    if _exceeds_container_depth(data, MAX_IR_DEPTH):
        raise IRDepthError(
            f"IR 整篇嵌套深度超过上限 {MAX_IR_DEPTH}（{where}）——在 JSON Schema 校验之前拒收："
            f"更深的话 jsonschema 展开 `$ref` 会先把调用栈压垮，错误会变成 500 而不是这条 400"
        )


# ─────────────────────────────────────────────────────────────────────
# 组件
# ─────────────────────────────────────────────────────────────────────


def normalize_weekdays(value: Any) -> tuple[int, ...] | None:
    """time 触发器的星期过滤归一（AF-847：`when.weekdays` 从静默丢弃变真字段）。

    语义（与 Python `date.weekday()` 一致，0=周一 … 6=周日）：
    - `None`／缺省／**空数组** ⇒ `None`＝全周（无过滤）；
    - 元素必须是 0-6 的整数（`True`/`False` 这类布尔不算，避免 `weekdays: [true]` 被
      当成"周一"这种静默错位）；越界／非整数一律 `ValueError`——**fail-closed**，
      不静默丢元素：写在周几就跑在哪天，是这张卡要杀掉的那类"键在但没人读"的近亲。
    - 去重保序（`[1, 1, 3]` → `(1, 3)`），输出元组便于 Trigger 保持不可变。
    """
    if value is None:
        return None
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"weekdays 必须是 0-6 整数数组，收到 {value!r}")
    out: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError(f"weekdays 元素必须是 0-6 的整数，收到 {item!r}")
        if not 0 <= item <= 6:
            raise ValueError(f"weekdays 元素越界（只能是 0=周一 … 6=周日），收到 {item!r}")
        if item not in out:
            out.append(item)
    return tuple(out) or None


#: AF-849：数值阈值边界键（`Trigger.above` / `Trigger.below` 的 IR 拼写）。
THRESHOLD_KEYS = ("above", "below")


def threshold_shape_error(
    *,
    type_: Any,
    to: Any = None,
    from_: Any = None,
    above: Any = None,
    below: Any = None,
) -> str | None:
    """数值阈值触发器的形状判据：合法返回 None，非法返回**可读的拒绝理由**。

    **单一判据源**：结构化构造（`Trigger.__post_init__`，防手工构造/旧归档）与
    build 闸（`validate_automation` 对 raw dict 预扫，给 400 一句人话）都调它，
    ⛔ 不许两处各写一份规则——规则一分叉，就会出现"闸放行、运行期按另一套解"。

    规则（AF-849 + AF-PM 卡面 §二）：
    1. `above` / `below` 只能用于 `state` 触发器；写在 time/sun/group/event 上 ⇒ 拒
       （写在没人读的触发器上＝静默失效，正是本卡要杀的形状）；
    2. 两者**互斥**：同时给出 ⇒ 拒（方向二义）；
    3. 与 `to` 互斥：`to` 是精确字符串匹配，阈值是数值跨过，混写必然一真一假 ⇒ 拒；
    4. 与 `from` 互斥：跨过的"前值一侧"已由 `above`/`below` 自身定义，
       再给 `from` 就是第二个前值真相 ⇒ 拒（⛔ 不"只取一个"静默择优）；
    5. 数值必须是有限实数（bool / 字符串 / NaN / ±Inf 均拒）——非数值状态本来
       也就一律不触发，但**写成非数值是 IR 形状错误**，该在 build 期红，不留给运行期。
    """
    if above is None and below is None:
        return None
    if above is not None and below is not None:
        return "above 与 below 不能同时给出（上跨/下跨方向互斥）"
    key = "above" if above is not None else "below"
    value = above if above is not None else below
    if type_ != "state":
        return f"{key} 只能用于 state 触发器（收到 type={type_!r}）——否则该阈值没有任何求值路径"
    if to is not None:
        return f"{key} 与 to 互斥（to 是精确字符串匹配，{key} 是数值跨过），不能同时给出"
    if from_ is not None:
        return f"{key} 与 from 互斥（跨过的前值侧已由 {key} 定义），不能同时给出"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return f"{key} 必须是数值（收到 {value!r}：{type(value).__name__}）"
    if not math.isfinite(float(value)):
        return f"{key} 必须是有限数值（收到 {value!r}）"
    return None


def _scan_threshold_shapes(trigger: Any, where: str) -> None:
    """对 raw dict 形态的触发器递归预扫阈值形状；非法即抛带位置的 `IRValidationError`。

    为什么要在 jsonschema 之前扫：schema 的 `allOf/not/then` 只能报
    "is not valid under any of the given schemas"——用户看不懂，也不会知道是
    `above` 撞了 `to`。这里直接给一句可执行的拒绝理由（⛔ 不替代 schema，
    只是让 400 说人话；两条腿共用一个判据函数，不会分叉）。
    """
    if not isinstance(trigger, Mapping):
        return
    err = threshold_shape_error(
        type_=trigger.get("type"),
        to=trigger.get("to"),
        from_=trigger.get("from"),
        above=trigger.get("above"),
        below=trigger.get("below"),
    )
    if err is not None:
        raise IRValidationError(f"IR 校验失败：{where}: {err}")
    for i, sub in enumerate(trigger.get("sources") or ()):
        _scan_threshold_shapes(sub, f"{where}.sources[{i}]")


@dataclass(frozen=True)
class Trigger:
    """`on` 节点的触发源。

    类型：
        state —— 实体状态跃变（`to`/`from`），可叠加 `for` 做持续条件
        sun   —— 太阳历事件（sunrise/sunset，可带 offset）
        time  —— 定时（`at` = "HH:MM"），可带 `weekdays` 限定星期（AF-847）
        group —— 多源组合（and/or），避免图膨胀

    数值阈值（AF-849，仅 `state` 触发，**与 `to`/`from` 互斥**）：

    - ``above: X`` —— 状态从 ≤X 侧跨到 **>X** 侧时触发（严格大于；`=X` 不触发）；
    - ``below: X`` —— 状态从 ≥X 侧跨到 **<X** 侧时触发（严格小于；`=X` 不触发）。

    语义细节（跨过 vs 在位）与 fail-closed 口径见 `af_threshold` 模块 docstring——
    那是**唯一实现**，触发器这里只存字段，⛔ 不在这里再解一遍语义。
    """

    type: str
    entity_id: str | None = None
    from_: str | None = None
    to: str | None = None
    event: str | None = None
    offset: str | None = None
    at: str | None = None
    op: str | None = None
    sources: tuple["Trigger", ...] = ()
    #: AF-847：仅 `time` 触发消费。0=周一 … 6=周日；`None`＝每天（全周）。
    weekdays: tuple[int, ...] | None = None
    #: AF-849：数值阈值上/下边界（仅 `state`，与 `to`/`from` 互斥）。
    #: 保留原始数值类型（int/float）以让 IR 投影逐字回写。
    above: int | float | None = None
    below: int | float | None = None

    def __post_init__(self) -> None:
        normalized = normalize_weekdays(self.weekdays)
        if normalized != self.weekdays:
            # frozen dataclass：`setattr` 走 object.__setattr__（构造期一次性归一）
            object.__setattr__(self, "weekdays", normalized)
        if self.weekdays is not None and self.type != "time":
            # ⛔ 不许"写在非 time 触发器上、没人读"——那是本卡要杀的静默失效；
            # 结构闸（IR schema）在 build 期同样拒，这里对**早于闸入库**的旧归档兜底。
            raise ValueError(
                f"weekdays 只能用于 time 触发器（收到 type={self.type!r}）——"
                "否则星期过滤会静默失效，请把触发器改成 type=\"time\" 或在别处表达"
            )
        # AF-849：阈值形状的**第二道闸**。schema 已挡新归档，这里防手工构造/旧归档：
        # ⛔ 绝不允许"写了两处、只取一处"的静默择优（那正是本卡要杀的失效形状）。
        err = threshold_shape_error(
            type_=self.type,
            to=self.to,
            from_=self.from_,
            above=self.above,
            below=self.below,
        )
        if err is not None:
            raise ValueError(f"触发器形状非法（{self.type}）：{err}")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], _depth: int = 0) -> "Trigger":
        # F6：反序列化边界也要有预算。第十七轮实测的是 depth 1000/3000 崩在下游走者身上，
        # 但真正该拦的第一站是这里——深嵌套的 dict 一旦在这里展开成对象树，后面每一站都得再崩一次。
        check_trigger_depth(_depth, "from_dict")
        return cls(
            type=data["type"],
            entity_id=data.get("entity_id"),
            from_=data.get("from"),
            to=data.get("to"),
            event=data.get("event"),
            offset=data.get("offset"),
            at=data.get("at"),
            op=data.get("op"),
            sources=tuple(
                cls.from_dict(s, _depth=_depth + 1) for s in data.get("sources", ())
            ),
            weekdays=normalize_weekdays(data.get("weekdays")),
            above=data.get("above"),
            below=data.get("below"),
        )

    def entity_ids(self, _depth: int = 0) -> set[str]:
        """该触发源引用的全部实体（含 group 递归）。

        v0.4.0：`event` 类型不是实体，但在总线中的主体为 `event.<name>`，
        一并返回——这样跨自动化依赖矩阵与 `EMIT_SELF_LOOP` 环检测能覆盖**事件边**。

        F6 修复：group 嵌套加深度限制，与 leaf_triggers 同口径。
        """
        check_trigger_depth(_depth, "entity_ids")
        out: set[str] = set()
        if self.type == "event" and self.event:
            from ..af_bus import EVENT_ENTITY_PREFIX  # 局部导入：避免 af_ir 模块级依赖 af_bus

            out.add(f"{EVENT_ENTITY_PREFIX}{self.event}")
        if self.entity_id:
            out.add(self.entity_id)
        for sub in self.sources:
            out |= sub.entity_ids(_depth + 1)
        return out

    def leaf_triggers(self, _depth: int = 0) -> Iterator["Trigger"]:
        """展开 group，yield 出所有叶子触发源。

        F6 修复：group 嵌套无深度上限，恶意/手工构造的深嵌套 group 会递归崩溃。
        预算取 `MAX_TRIGGER_DEPTH`（单一真值源，超限抛 `TriggerDepthError`，
        fail-closed，不静默截断）。
        """
        check_trigger_depth(_depth, "leaf_triggers")
        if self.type == "group":
            for sub in self.sources:
                yield from sub.leaf_triggers(_depth + 1)
        else:
            yield self


@dataclass(frozen=True)
class EmitDecl:
    """跨自动化事件·**发布侧**声明（v0.3.0，IR §4.3）。

    只传消息，**禁止跨自动化读写对方私有变量**——`data` 只接受可 JSON 序列化的值。
    `delay` 非空时走实例定时器（与 `wait` 同口径、经 `TimeSource`），保证时间旅行可测。
    """

    event: str
    data: dict[str, Any] = field(default_factory=dict)
    delay: str | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EmitDecl":
        return cls(
            event=data["event"],
            data=dict(data.get("data") or {}),
            delay=data.get("delay"),
        )


@dataclass(frozen=True)
class AskSpec:
    """v2 M3 结构化 Ask 规格：ask 节点的一等公民结构化挂起。

    带病规格**构造期即拒**（IRValidationError），不允许进运行时；运行时据此渲染
    原生控件元数据并强制收敛纪律（连问≤3轮 / 同房间同时≤2问 / 缺省即拒）。

    `prompt` 不由 IR 的 `ask` 对象携带——它是 ask 节点的节点级字段（schema 已强制
    必填），由 `Node.from_dict` 投影进来，避免两处真相。
    """

    KINDS = ("choice", "entity", "time_range", "threshold", "text")

    kind: str
    prompt: str = ""
    options: tuple[str, ...] = ()
    min_: float | None = None
    max_: float | None = None
    unit_: str | None = None
    entity_domain: str = ""

    def __post_init__(self) -> None:
        if self.kind not in self.KINDS:
            raise IRValidationError(f"AskSpec.kind 非法: {self.kind!r}（合法: {self.KINDS}）")
        if self.kind == "choice" and len(self.options) < 2:
            raise IRValidationError("AskSpec kind=choice 至少需要 2 个 options")
        if self.kind in ("threshold", "time_range"):
            if self.min_ is None or self.max_ is None:
                raise IRValidationError(f"AskSpec kind={self.kind} 必须显式给出 min/max")
            if float(self.min_) > float(self.max_):
                raise IRValidationError("AskSpec min 必须 ≤ max")
        if self.kind == "entity" and not self.entity_domain:
            raise IRValidationError("AskSpec kind=entity 必须给出 entity_domain")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], prompt: str = "") -> "AskSpec":
        return cls(
            kind=data["kind"],
            prompt=prompt,  # 投影自 ask 节点的节点级 prompt，不从 ask 对象读
            options=tuple(str(o) for o in data.get("options") or ()),
            min_=float(data["min"]) if data.get("min") is not None else None,
            max_=float(data["max"]) if data.get("max") is not None else None,
            unit_=data.get("unit"),
            entity_domain=data.get("entity_domain", ""),
        )

    def to_dict(self) -> dict[str, Any]:
        """回写为 IR 形态（`min/max/unit` 无下划线，与 schema 一致）。"""
        out: dict[str, Any] = {"kind": self.kind}
        if self.options:
            out["options"] = list(self.options)
        if self.min_ is not None:
            out["min"] = self.min_
        if self.max_ is not None:
            out["max"] = self.max_
        if self.unit_ is not None:
            out["unit"] = self.unit_
        if self.entity_domain:
            out["entity_domain"] = self.entity_domain
        return out

    def control(self) -> dict[str, Any]:
        """前端控件元数据：kind → 原生控件的一一映射。

        映射只此一处（后端是单一真相），前端退化成纯渲染器：新增 kind 或接其他
        客户端（MCP/CLI）都不必再复制这份映射。
        """
        meta: dict[str, Any] = {"widget": "input", "kind": self.kind, "prompt": self.prompt}
        if self.kind == "choice":
            meta.update(widget="select", options=list(self.options))
        elif self.kind == "threshold":
            meta.update(widget="slider", min=self.min_, max=self.max_, unit=self.unit_)
        elif self.kind == "time_range":
            # 分钟域 [0,1439]：前端按 HH:MM 呈现，提交值仍是分钟
            meta.update(widget="time_range", min=self.min_, max=self.max_, unit="min")
        elif self.kind == "entity":
            meta.update(widget="entity_picker", entity_domain=self.entity_domain)
        return meta


@dataclass(frozen=True)
class AskAnswer:
    """v2 M3 结构化 Ask 的人类应答（运行时持有，驱动收敛纪律与校验）。"""

    kind: str
    value: Any = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AskAnswer":
        return cls(kind=data["kind"], value=data.get("value"))


@dataclass(frozen=True)
class Node:
    """7 种节点之一。字段按 kind 取用，未用到的为 None。"""

    id: str
    kind: str
    name: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    # on
    trigger: Trigger | None = None
    for_: str | None = None
    debounce: str | None = None
    # if
    expr: dict[str, Any] | None = None
    # do
    adapter: str | None = None
    action: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    # v2.1 1.1 补域：scene/script 等「间接触发」动作声明的间接实体效果
    #（如 scene.activate 点亮哪些灯）。仿真据此展开，使 expect 可验证而非 unverified。
    effects: tuple[dict[str, Any], ...] = ()
    atomic: bool = False
    result_var: str | None = None
    requires_confirm: bool = False
    canary: dict[str, Any] | None = None
    # ask
    prompt: str = ""
    #: AF-841（2026-12-04）：`prompt` 里 `{{vars.…}}` 模板渲染失败时的**降级文案**。
    #: 缺省空串 ⇒ 由执行器把占位符抹掉、用剩余静态文本（⛔ 不念半截模板；抹完为空则本次
    #: 不问并留 `ASK_INTERP_DEGRADED`）。⛔ fallback 自身**不做插值**（它是兜底，不是第二层模板）。
    prompt_fallback: str = ""
    session: str = "room"
    room: str | None = None
    timeout: str | None = None
    # AF-839（2026-12-01）：ask 的**运行期前置条件**——问之前先查「该不该问」。
    # 与 `if`（编译期表达式、纯函数）分开：这些条件要读运行期近窗事实（谁改的设备、
    # 设备的当前读数），表达式面没有这条路。条目形状见 ir.schema.json `precondition`；
    # 判据与失败口径见 `af_executor.NodeExecutor._ask_preconditions`。
    preconditions: tuple[dict[str, Any], ...] = ()
    # IR 字段名为 `ask`；类型名 AskSpec 只出现在定义里
    ask: "AskSpec | None" = None
    # wait
    duration: str | None = None
    # set
    var: str | None = None
    #: AF-848：`value` 可以是**运行期取值 operand**（如 `{"fn": "now"}`），执行器求值后入账。
    #: 字面量原样返回（⛔ 不启发式"看起来像 operand 就求值"——形态由键名 `fn` 认定，
    #: 见 `af_instance.is_runtime_operand`）。
    value: Any = None
    from_: str | None = None
    # emit（v0.3.0 跨自动化事件·发布侧）
    emit: EmitDecl | None = None
    # 保留位
    reserved: dict[str, Any] = field(default_factory=dict)
    # group 容器节点（v2.3/F9）：子自动化列表，原子部署单元
    children: tuple["Automation", ...] = ()
    #: 仅 group 节点有意义（sequence|parallel）；None = 未声明，消费侧按 sequence 处理
    mode: str | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Node":
        # 注意：if 节点的 expr 在这里**宽容加载、不做 check_expr**。AF 的分层是
        # 「反序列化宽容 → StaticScanner 严格」：WebUI/导入要能加载一张有问题的图并在
        # 置信度面板报 EXPR_INVALID（test_scanner_flags_invalid_expression_and_accepts_valid
        # 钉死这条），而不是在 from_dict 直接抛、连扫描都进不去。表达式编译期校验
        # （未知 op/fn、参数个数、MAX_EXPR_DEPTH/MAX_EXPR_NODES）统一在
        # af_scanner.StaticScanner._check_expr 跑，build 第一道闸（stage_build）必过它。
        expr_data = data.get("expr")
        return cls(
            id=data["id"],
            kind=data["kind"],
            name=data.get("name", ""),
            raw=dict(data),
            trigger=Trigger.from_dict(data["trigger"]) if data.get("trigger") else None,
            for_=data.get("for"),
            debounce=data.get("debounce"),
            expr=expr_data,
            adapter=data.get("adapter"),
            action=data.get("action"),
            params=dict(data.get("params") or {}),
            effects=tuple(data.get("effects") or ()),
            atomic=bool(data.get("atomic", False)),
            # AF-841：`result` 是 DSL／卡面上的写法，`result_var` 是 JSON 的规范键；
            # 两者同给时以 `result_var` 为准（⛔ 不造第二份真源，只是收一个别名）。
            result_var=data.get("result_var") or data.get("result"),
            requires_confirm=bool(data.get("requires_confirm", False)),
            canary=data.get("canary"),
            prompt=data.get("prompt", ""),
            prompt_fallback=data.get("prompt_fallback", ""),
            session=data.get("session", "room"),
            room=data.get("room"),
            timeout=data.get("timeout"),
            preconditions=tuple(data.get("preconditions") or ()),
            ask=AskSpec.from_dict(data["ask"], prompt=data.get("prompt", "")) if data.get("ask") else None,
            duration=data.get("duration"),
            var=data.get("var"),
            value=data.get("value"),
            from_=data.get("from"),
            emit=EmitDecl.from_dict(data["emit"]) if data.get("emit") else None,
            mode=data.get("mode"),
            children=tuple(Automation.from_dict(c, child=True) for c in data.get("children") or ()),
            reserved={k: data[k] for k in _RESERVED_NODE_KEYS if k in data},
        )

    @property
    def address(self) -> str:
        """可寻址形式：`kind:node_id`（跨 automation 时用 `automation_id:node_id`）。"""
        return f"{self.kind}:{self.id}"

    @property
    def is_suspending(self) -> bool:
        """是否挂起点（ask/wait）。"""
        return self.kind in ("ask", "wait")

    def target_entities(self) -> set[str]:
        """`do` 节点写入的实体（`params.entity_id` 与 `params.target.entity_id`，支持 str 与 list）。

        安全约定：必须同时解析 `entity_id` 与 `target.{entity_id,device_id,area_id}`，
        否则扫描器/爆炸半径/ACL 会漏掉 `target:` 形式的写目标（P0-5 绕过）。
        `device_id`/`area_id` 需服务端查 HA 展开，此处先标记为待展开（前缀 `device:`/`area:`）。
        """
        if self.kind != "do":
            return set()
        # AF-841：`adapter: "af"` 是**只读取数族**（get_entity_history 只查 recorder）。
        # `params.entity_id` 对它是"查谁"，不是"写谁"——⛔ 不许被当成写目标进爆炸半径／
        # ACL／grant 目标面（那会把一条只读数据节点判成写设备）。实体存在性由扫描器的
        # `_check_entities` 另走 `params` 口径核对，不靠本方法。
        if str(self.adapter or "").strip().lower() == "af":
            return set()
        result: set[str] = set()

        # 1. params.entity_id（传统形式）
        raw = self.params.get("entity_id")
        if raw is not None:
            if isinstance(raw, str):
                result.add(raw)
            elif isinstance(raw, (list, tuple)):
                result.update(str(x) for x in raw)

        # 2. params.target.{entity_id, device_id, area_id}（HA 原生 target 形式）
        target = self.params.get("target")
        if isinstance(target, dict):
            for key in ("entity_id", "device_id", "area_id"):
                val = target.get(key)
                if val is None:
                    continue
                prefix = "" if key == "entity_id" else f"{key}:"
                if isinstance(val, str):
                    result.add(f"{prefix}{val}")
                elif isinstance(val, (list, tuple)):
                    result.update(f"{prefix}{x}" for x in val)

        return result


@dataclass(frozen=True)
class Edge:
    """6 种边之一。同节点同优先级边不可重复定义（扫描器检查）。"""

    from_: str
    to: str
    kind: str
    id: str = ""
    label: str = ""

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Edge":
        return cls(
            from_=data["from"],
            to=data["to"],
            kind=data["kind"],
            id=data.get("id", ""),
            label=data.get("label", ""),
        )

    @property
    def priority(self) -> int:
        """数值越小优先级越高（见 EDGE_PRIORITY）。"""
        return EDGE_PRIORITY.index(self.kind)


@dataclass(frozen=True)
class VarDecl:
    """实例变量声明：类型必须显式，禁止隐式转换（IR §3.1 / §14-10）。

    `persist=True`（AF-746，2026-11-08）：该变量**跨实例、跨重启存活**——`set` 写它时同时落到
    `<store_root>/<archive>.runtime.json` 的 `vars` 段，新实例 spawn 时先读回那份事实再跑。
    为什么需要：`ctx.vars` 是实例内存，随实例消亡 ⇒ 「空调是自动化开的」这类**归属变量**
    活不过一次 20 分钟无人腿，也活不过容器重启（v7 规格 §二洞6）。
    ⛔ 默认 `False`：既有 IR 的变量语义一个字不改（不显式声明就不持久化）。
    """

    type: str
    value: Any = None
    enum: tuple[str, ...] = ()
    persist: bool = False

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "VarDecl":
        return cls(
            type=data["type"],
            value=data.get("value"),
            enum=tuple(data.get("enum", ())),
            persist=bool(data.get("persist", False)),
        )


@dataclass
class Automation:
    """静态模板（Graph 描述的规则）。无状态、可版本化。"""

    id: str
    name: str
    version: int
    mode: str
    nodes: dict[str, Node]
    edges: tuple[Edge, ...]
    snapshot: bool = True
    confidence: float | None = None
    persist: bool = False
    enabled: bool = True
    vars: dict[str, VarDecl] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    # ── 构造 ──────────────────────────────────────────────────────────
    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, child: bool = False) -> "Automation":
        validate_automation(data, root_key="child_automation" if child else None)
        nodes = {n["id"]: Node.from_dict(n) for n in data["nodes"]}
        _check_unique_ids(data.get("id", "?"), data["nodes"], nodes)
        edges = tuple(Edge.from_dict(e) for e in data.get("edges", ()))
        raw = dict(data)
        raw["enabled"] = bool(data.get("enabled", True))  # 显式落位，保证 round-trip 一致
        auto = cls(
            id=data["id"],
            name=data["name"],
            version=int(data.get("version", 1)),
            mode=data.get("mode", "single"),
            nodes=nodes,
            edges=edges,
            snapshot=bool(data.get("snapshot", True)),
            confidence=data.get("confidence"),
            persist=bool(data.get("persist", False)),
            enabled=bool(data.get("enabled", True)),
            vars={k: VarDecl.from_dict(v) for k, v in (data.get("vars") or {}).items()},
            meta=dict(data.get("meta") or {}),
            raw=raw,
        )
        _check_edges(auto)
        # 「主自动化必须有 on 入口节点」不在此处拒收，与 expr 同一分层原则：from_dict 宽容加载，
        # 让 WebUI/导入能读出一张缺触发的图；结构性判红由 StaticScanner 落 NO_ENTRY_NODE
        # （2026-10-17 敲打 N02），build 第一道闸据此 ok=false。
        return auto

    # ── 图查询 ────────────────────────────────────────────────────────
    def node(self, node_id: str) -> Node:
        return self.nodes[node_id]

    def entry_nodes(self) -> list[Node]:
        """入口节点 = 所有 `on` 节点。"""
        return [n for n in self.nodes.values() if n.kind == "on"]

    def outgoing(self, node_id: str) -> list[Edge]:
        return [e for e in self.edges if e.from_ == node_id]

    def edge_of(self, node_id: str, kind: str) -> Edge | None:
        for e in self.outgoing(node_id):
            if e.kind == kind:
                return e
        return None

    def pick_edge(self, node_id: str, kinds: Iterable[str]) -> Edge | None:
        """在给定可用边类型中，按 EDGE_PRIORITY 取优先级最高的一条。

        **不允许按定义顺序 fallback**——永远按优先级从高到低匹配。
        """
        wanted = set(kinds)
        candidates = [e for e in self.outgoing(node_id) if e.kind in wanted]
        if not candidates:
            return None
        return min(candidates, key=lambda e: (e.priority, e.to))

    # ── 实体依赖（跨自动化环检测用）────────────────────────────────────
    def reads(self) -> set[str]:
        """读到的实体：触发源 + 表达式里的 `entity.*`（用于快照预取）。"""
        from .expr import collect_entity_refs  # 局部导入避免循环

        out: set[str] = set()
        for node in self.nodes.values():
            if node.trigger is not None:
                out |= node.trigger.entity_ids()
            if node.expr is not None:
                out |= collect_entity_refs(node.expr)
        return out

    def trigger_entities(self) -> set[str]:
        """**触发源**引用的实体——跨自动化依赖矩阵只看这个。

        为什么不用 `reads()`：条件里读同一个实体（如"灯是关的"）不会造成隐式循环，
        只有"状态变了会重新触发对方"才会。用 reads() 会把 case01 这类正常自动化误判成环。
        """
        out: set[str] = set()
        for node in self.entry_nodes():
            if node.trigger is not None:
                out |= node.trigger.entity_ids()
        return out

    def writes(self) -> set[str]:
        """写到的实体：所有 `do` 节点的目标。"""
        out: set[str] = set()
        for node in self.nodes.values():
            out |= node.target_entities()
        return out

    def emitted_events(self) -> set[str]:
        """`emit` 发布的事件名（v0.3.0；供自触发环检测与事件风暴上限使用）。"""
        return {n.emit.event for n in self.nodes.values() if n.emit is not None}

    def emit_nodes(self) -> list[Node]:
        """所有携带 `emit` 的节点。"""
        return [n for n in self.nodes.values() if n.emit is not None]

    # ── v1.2.0 后置条件断言 ────────────────────────────────────────────
    def expects(self) -> tuple[Mapping[str, Any], ...]:
        """IR 顶层 `expect`：自动化自己声明的「跑完之后应该是什么」。"""
        return tuple(self.raw.get("expect") or ())

    def expect_entities(self) -> set[str]:
        """`expect` 里实体形态断言引用的实体（供静态扫描校验可达性）。"""
        out: set[str] = set()
        for item in self.expects():
            entity_id = item.get("entity_id")
            if entity_id:
                out.add(str(entity_id))
        return out

    def address_of(self, node_id: str) -> str:
        return f"{self.id}:{node_id}"


@dataclass
class Graph:
    """多个 Automation 的集合——跨自动化分析（依赖环、并发配额）的入口。"""

    automations: list[Automation] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._by_id: dict[str, Automation] = {a.id: a for a in self.automations}

    def get(self, automation_id: str) -> Automation:
        return self._by_id[automation_id]

    def __iter__(self) -> Iterator[Automation]:
        return iter(self.automations)

    def __len__(self) -> int:
        return len(self.automations)


# ─────────────────────────────────────────────────────────────────────
# 校验与加载
# ─────────────────────────────────────────────────────────────────────


def _schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _scan_threshold_shapes_in_doc(doc: Any, where: str) -> None:
    """整篇 IR（含 group 子自动化）里所有 `trigger` 键逐个预扫；⛔ 不依赖节点嵌套形状。"""
    if isinstance(doc, Mapping):
        for key, value in doc.items():
            sub_where = f"{where}.{key}" if where else str(key)
            if key == "trigger":
                _scan_threshold_shapes(value, sub_where)
            _scan_threshold_shapes_in_doc(value, sub_where)
    elif isinstance(doc, (list, tuple)):
        for i, item in enumerate(doc):
            _scan_threshold_shapes_in_doc(item, f"{where}[{i}]")


def validate_automation(data: Mapping[str, Any], *, root_key: str | None = None) -> None:
    """按 JSON Schema 校验单条 Automation，失败抛 IRValidationError。

    root_key 非空时校验 `#/$defs/<root_key>`（如 `child_automation`），用于 group
    子自动化——子自动化不需顶层 `ir_version`。

    AF1：先过 `check_ir_depth`。三条域预算都装在语义腿上，schema 这一站没有闸，深嵌套
    `expr` 会在 jsonschema 展开 `$ref` 时把 Python 栈压垮（实测整篇 250 层起崩），
    Starlette 兜成 500；这一层改不成 400 的话，后面所有的预算都轮不到发言。
    """
    check_ir_depth(data, f"validate_automation(root_key={root_key!r})")
    # AF-849：阈值形状预扫先于人话之外的结构校验——schema 只能报"不符合任一分支"，
    # 这里给一句能改的拒绝理由（同一判据函数，与 `Trigger.__post_init__` 不分叉）。
    _scan_threshold_shapes_in_doc(data, "")
    schema = _schema()
    validator = Draft202012Validator(schema)
    if root_key:
        # evolve 保留全文档 resolver，使子 $def 内的 `#/$defs/node` 等引用可正确解析
        validator = validator.evolve(schema=schema["$defs"][root_key])
    try:
        errors = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
    except RecursionError as exc:
        # 兜底：预算之外还可能有别的递归形状（schema 自身、$ref 链）先把栈用满。宁可给一条
        # 粗略的 400，也不让 RecursionError 穿出去变成调用方的 500——那正是 AF1 的成因。
        raise IRValidationError(
            f"IR 校验递归过深被中止（{type(exc).__name__}）——请降低嵌套深度后重试"
        ) from exc
    if errors:
        detail = "; ".join(
            f"{'/'.join(str(p) for p in e.path) or '<root>'}: {e.message}" for e in errors[:10]
        )
        raise IRValidationError(f"IR 校验失败：{detail}", errors)


def load_automation(data: Mapping[str, Any]) -> Automation:
    return Automation.from_dict(data)


def load_graph(source: str | Path | Mapping[str, Any], *,
               max_nodes_per_graph: int = 5000,
               max_edges_per_graph: int = 5000) -> Graph:
    """从路径或 dict 加载 Graph。

    支持两种形态：
    - 单条 automation：`{"id": ..., "nodes": [...]}`
    - 多条容器：`{"automations": [ ... ]}`（跨自动化分析用，如依赖环检测）

    Hardening：默认锁 nodes ≤ 5000 / edges ≤ 5000，防止超大图把仿真/内存撑爆。
    可通过参数覆盖（部署环境可根据真实 IR 规模调整）。
    """
    if isinstance(source, (str, Path)):
        data = json.loads(Path(source).read_text(encoding="utf-8"))
    else:
        data = dict(source)

    if "automations" in data:
        autos = [Automation.from_dict(a) for a in data["automations"]]
    else:
        autos = [Automation.from_dict(data)]

    # Hardening: IR scale cap —— 锁死每条 automation 的 nodes/edges 规模
    total_nodes = sum(len(a.nodes) for a in autos)
    total_edges = sum(len(a.edges) for a in autos)
    if total_nodes > max_nodes_per_graph:
        raise ValueError(
            f"Graph too large: {total_nodes} nodes exceeds max_nodes_per_graph={max_nodes_per_graph} "
            f"(set larger via load_graph(max_nodes_per_graph=N) if legitimate)"
        )
    if total_edges > max_edges_per_graph:
        raise ValueError(
            f"Graph too large: {total_edges} edges exceeds max_edges_per_graph={max_edges_per_graph}"
        )

    return Graph(autos)


def collect_asks(auto: "Automation") -> list[dict[str, Any]]:
    """v2 M3：收集自动化中所有 ask 节点的控件元数据（供 /api/asks 暴露原生控件）。"""
    out: list[dict[str, Any]] = []
    for node in auto.nodes.values():
        if node.kind == "ask" and node.ask is not None:
            out.append(
                {
                    "node_id": node.id,
                    "prompt": node.prompt,
                    "spec": node.ask.to_dict(),
                    "control": node.ask.control(),
                }
            )
    return out


# ─────────────────────────────────────────────────────────────────────
# 内部结构自检（schema 之外的语义约束）
# ─────────────────────────────────────────────────────────────────────


def _check_unique_ids(auto_id: str, raw_nodes: Any, nodes: dict[str, Node]) -> None:
    if len(raw_nodes) != len(nodes):
        raise IRValidationError(f"automation `{auto_id}` 存在重复 node id")


def _check_edges(auto: Automation) -> None:
    for e in auto.edges:
        if e.from_ not in auto.nodes:
            raise IRValidationError(f"automation `{auto.id}` 的边 {e.from_}→{e.to} 起点不存在")
        if e.to not in auto.nodes:
            raise IRValidationError(f"automation `{auto.id}` 的边 {e.from_}→{e.to} 终点不存在")

"""AF-841：ask/pass 文案的运行期数据插值（模板层，**不是**表达式层）。

## 为什么需要它

`ask.prompt`／`pass.announce` 一直是部署时写死的静态字面量，执行器不渲染变量——所以
「昨天净化器开了多久」这种**运行期才知道**的读数进不了问句。本模块补的正是这一层：
把 `{{...}}` 占位符按**闭集词表**换成值。

## 词表（AF-859 扩到三形状；形状闭集，⛔ 词表外一律 E_INTERP_BAD_REF）

- `{{vars.<名字>[.点路径]}}` —— 实例变量（含 persist 变量，由数据源节点/set 现查后写入）。
- `{{entity.<entity_id>}}` —— 实体**现值**（状态主值，如 `sensor.temp` 的 `26.5`）。
  数据源由调用方给（执行器＝状态快照）；`unknown`/`unavailable`/空串按取不到处理。
  实体存在性是运行期事实，build 只锁形状（快照不可得 ⇒ 运行期降级，fail-closed）。
- `{{days:vars.<名字>}}` —— 「距今几天」：`time_diff(now(), vars.<名>)` 的**整天数**
  （AF-848 同口径：ISO 8601，naive 按家庭墙钟补 tz；⌊秒差/86400⌋；时钟早于时间戳
  （回拨/写错未来）⇒ 取不到 ⇒ 降级）。只放这一个固定公式，⛔ 不开 `{{expr:...}}`
  这类自由表达式口子。
- `{{now}}`（AF-848）不归本模块：它在执行器里先被 `expand_template_now` 换掉。

## 边界（卡面 §一.2 钉死，⛔ 越线即红线）

- **闭集词表 + 单一解析器**：ask.prompt 与 do/pass 的 announce 共用本模块（AF-841 起就是
  同一套），三面（build 校验／sim 渲染／watch 真机）走同一实现。⛔ 不做算术、⛔ 不调
  任意函数、⛔ 不读 `context.*`、⛔ 不问 LLM——模板层一旦能求值，就成了第二套表达式引擎
  （`af_ir.expr` 的预算/命名空间/纯函数白名单全部被绕过），那是本仓明确拒绝的形状。
- **取不到就降级，⛔ 不播半截模板**：任何一枚占位符解析失败（键缺失、值为 None、值不是标量、
  引用写法不在白名单、实体不可读、时间戳解析不出）⇒ 整段渲染失败并抛 `InterpError`，
  由调用方回退 `prompt_fallback` 或抹占位符后念剩余静态文本；⛔ 不把 `{{...}}` 原文或
  `None` 念给用户听（SET_VALUE_TEMPLATE_LITERAL 同款留痕纪律，留痕里带原 ref 文本）。
- **纯函数**：不读时钟、不读状态、不看文件；实体值与时钟都由调用方作为参数喂进来，
  同样入参永远同样输出（变异自证靠这条）。

## 与 `speech_template` 的分工

`do`/`emit` 节点另有一套 `speech_template`（D11）：那套是**指定实体的属性白名单读数**
（`{temperature}` 形态），渲不出来回退静态 announce；本模块是**文案里的开放占位符**，
数据源是实例变量 + 实体状态主值。两套语法并存，⛔ 不合并——合并会把「读属性白名单」
与「读任意变量/实体」两种失败面搅在一起。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Mapping

from .af_time import load_tz

__all__ = [
    "MAX_REFS",
    "MAX_TEMPLATE_LEN",
    "InterpError",
    "has_template",
    "parse_ref",
    "render_template",
    "resolve_ref",
    "strip_placeholders",
    "template_refs",
]

#: 单段文案的字符上限（防御：IR 是从外部导入的，模板再长也只该是一句话）。
MAX_TEMPLATE_LEN = 2000

#: 单段文案允许的占位符枚数上限（同上；超了就是拿模板当报表）。
MAX_REFS = 16

#: 占位符整体形状：`{{ ... }}`（内部不许再出现花括号；DOTALL 不跨行展开，因为模板都该是单行）。
_PLACEHOLDER_RE = re.compile(r"\{\{([^{}]*)\}\}")

#: 白名单引用形状之一：`vars.<名字>` 或 `vars.<名字>.<点路径>`（点路径每段是标识符，⛔ 不支持下标）。
_VAR_REF_RE = re.compile(r"^vars\.([A-Za-z_][A-Za-z0-9_]*)((?:\.[A-Za-z_][A-Za-z0-9_]*)*)$")

#: 白名单引用形状之二（AF-859）：`entity.<domain>.<object_id>`——HA entity_id 全小写、
#: 只含一个点。⛔ 大小写混写/多段路径都不收（那是 `实体.属性` 的地盘，归 speech_template）。
_ENTITY_REF_RE = re.compile(r"^entity\.([a-z0-9_]+\.[a-z0-9_]+)$")

#: 白名单引用形状之三（AF-859）：`days:vars.<名字>`——只认一层变量名（时间戳是整体值，
#: 没有点路径可走；要更细的运算请写进 `if` 表达式或由适配器结果提供）。
_DAYS_REF_RE = re.compile(r"^days:vars\.([A-Za-z_][A-Za-z0-9_]*)$")

#: 实体状态里的「死值」：念出来就是这几个词本身，等于没读数 ⇒ 按取不到处理（fail-closed）。
_DEAD_STATES = frozenset({"", "unknown", "unavailable", "none"})

#: 诊断码（实例 trace 与 watch.log 同一枚；⛔ 不新造审计类型）。
E_INTERP_BAD_REF = "E_INTERP_BAD_REF"
E_INTERP_UNRESOLVED = "E_INTERP_UNRESOLVED"
E_INTERP_NOT_SCALAR = "E_INTERP_NOT_SCALAR"
E_INTERP_TOO_LONG = "E_INTERP_TOO_LONG"
E_INTERP_PARSE = "E_INTERP_PARSE"


class InterpError(Exception):
    """模板渲染失败（带可机读 code，⛔ 不是"值恰好是空"）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)

    def __str__(self) -> str:  # pragma: no cover - 便于日志
        return f"{self.code}: {self.message}"


def has_template(text: Any) -> bool:
    """这段文案里有没有占位符（没有就走静态路径，零开销）。"""
    return isinstance(text, str) and bool(_PLACEHOLDER_RE.search(text))


def template_refs(text: Any) -> list[str]:
    """取出全部占位符原文（已去首尾空白，保持出现顺序；重复的也保留）。"""
    if not isinstance(text, str) or not text:
        return []
    return [m.group(1).strip() for m in _PLACEHOLDER_RE.finditer(text)]


def strip_placeholders(text: Any) -> str:
    """抹掉全部占位符（降级兜底用：⛔ 不把 `{{...}}` 原文念出去）。

    抹完顺手收一下空白：`"开了{{vars.x}}，要开吗"` → `"开了，要开吗"`（中英文标点两侧
    只收多余空格，不动标点本身）。
    """
    if not isinstance(text, str) or not text:
        return ""
    cleaned = _PLACEHOLDER_RE.sub("", text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([，。！？；：、）】」』])", r"\1", cleaned)
    cleaned = re.sub(r"([（【「『])\s+", r"\1", cleaned)
    return cleaned.strip()


def parse_ref(ref: str) -> tuple[str, str, tuple[str, ...]]:
    """拆占位符 → `(kind, 名字, 键元组)`；写法不合白名单 ⇒ 抛 `InterpError`。

    kind ∈ `{"vars", "entity", "days"}`：
    - `vars.<名>[.<键>…]` → `("vars", 名, 键元组)`
    - `entity.<domain>.<object>` → `("entity", entity_id, ())`
    - `days:vars.<名>` → `("days", 变量名, ())`

    与 `resolve_ref` 同一份白名单（扫描器编译期核对用，⛔ 不另写一套正则）。
    """
    text = str(ref or "").strip()
    var_matched = _VAR_REF_RE.match(text)
    if var_matched is not None:
        name = var_matched.group(1)
        keys = tuple(part for part in var_matched.group(2).split(".") if part)
        return "vars", name, keys
    entity_matched = _ENTITY_REF_RE.match(text)
    if entity_matched is not None:
        return "entity", entity_matched.group(1), ()
    days_matched = _DAYS_REF_RE.match(text)
    if days_matched is not None:
        return "days", days_matched.group(1), ()
    raise InterpError(
        E_INTERP_BAD_REF,
        "占位符只允许 `vars.<变量>[.点路径]`、`entity.<entity_id>`、`days:vars.<变量>`"
        f"（⛔ 不开表达式）：{ref!r}",
    )


def resolve_ref(
    ref: str,
    variables: Mapping[str, Any],
    *,
    entities: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> Any:
    """按词表取值；任何一步取不到都抛 `InterpError`。

    - `vars.*`：从 `variables`（实例变量）里走点路径；
    - `entity.*`：从 `entities`（调用方喂的快照映射，执行器＝状态快照）里取状态主值，
      `unknown`/`unavailable`/空串按取不到（⛔ 不念死值）；调用方没喂快照同样取不到；
    - `days:vars.*`：`variables` 里的值必须是 ISO 8601 时间戳，与 `now`（调用方喂的
      实例时钟）算整天数；时钟早于时间戳、或时间戳解析不出，都按取不到。

    ⛔ 不返回 `None` 冒充「取到了但为空」：`None` 在 TTS 上就是「None」三个字母，
    与「没有这个读数」是同一件事，都该走降级。
    """
    kind, name, rest = parse_ref(ref)
    if kind == "entity":
        if entities is None:
            raise InterpError(
                E_INTERP_UNRESOLVED, f"实体快照未提供，entity.{name} 取不到现值"
            )
        value = entities.get(name)
        if value is None:
            raise InterpError(E_INTERP_UNRESOLVED, f"实体 entity.{name} 读不到状态")
        if isinstance(value, str) and value.strip().lower() in _DEAD_STATES:
            raise InterpError(E_INTERP_UNRESOLVED, f"实体 entity.{name} 是死值 {value!r}")
        if isinstance(value, (Mapping, list, tuple, set)):
            raise InterpError(
                E_INTERP_NOT_SCALAR,
                f"实体 entity.{name} 的状态不是标量（{type(value).__name__}），不能直接念",
            )
        return value
    if kind == "days":
        if now is None:
            raise InterpError(E_INTERP_UNRESOLVED, "days 占位符需要实例时钟（now 未提供）")
        if not isinstance(variables, Mapping) or name not in variables:
            raise InterpError(E_INTERP_UNRESOLVED, f"实例变量 vars.{name} 未定义")
        return _resolve_days(variables[name], now, name)

    # kind == "vars"（AF-841 原路径，语义一字不动）
    if not isinstance(variables, Mapping) or name not in variables:
        raise InterpError(E_INTERP_UNRESOLVED, f"实例变量 vars.{name} 未定义")

    value: Any = variables[name]
    walked = f"vars.{name}"
    for key in rest:
        if not isinstance(value, Mapping):
            raise InterpError(
                E_INTERP_UNRESOLVED, f"{walked} 不是对象，取不到 .{key}"
            )
        if key not in value:
            raise InterpError(E_INTERP_UNRESOLVED, f"{walked}.{key} 不存在")
        value = value[key]
        walked = f"{walked}.{key}"

    if value is None:
        raise InterpError(E_INTERP_UNRESOLVED, f"{walked} 的值是 None（⛔ 不念 None）")
    if isinstance(value, (Mapping, list, tuple, set)):
        raise InterpError(
            E_INTERP_NOT_SCALAR, f"{walked} 不是标量（{type(value).__name__}），不能直接念"
        )
    return value


def _resolve_days(value: Any, now: datetime, name: str) -> int:
    """`days:vars.<名>` ⇒ ⌊(now − 时间戳) / 86400⌋（AF-848 time_diff 同口径）。

    naive 时间戳按**家庭墙钟**补 tz（与 `af_ir.expr._resolve_tz_aware` 同一条策略：
    naive 按 `astimezone()` 处会走系统 tz，容器 `TZ` 空时漂 8 小时，AF-757 同坑）。
    秒差为负（时钟早于时间戳）⇒ 取不到 ⇒ 降级，⛔ 不念负数天数。
    """
    try:
        ts = datetime.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise InterpError(
            E_INTERP_UNRESOLVED, f"days:vars.{name} 的值不是 ISO 8601 时间戳：{value!r}"
        ) from exc
    tz = load_tz()
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=tz)
    aware_now = now if now.tzinfo is not None else now.replace(tzinfo=tz)
    seconds = (aware_now - ts).total_seconds()
    if seconds < 0:
        raise InterpError(
            E_INTERP_UNRESOLVED,
            f"days:vars.{name} 的时间戳 {value!r} 晚于实例时钟（回拨或写错）",
        )
    return int(seconds // 86400)


def _value_text(value: Any) -> str:
    """标量 → 文案。布尔念「是/否」；整数形态的浮点去掉 `.0`（⛔ 不念 `2.0 小时`）。"""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def render_template(
    text: Any,
    variables: Mapping[str, Any],
    *,
    entities: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> str:
    """把 `{{...}}` 按词表换成值；任何一枚失败 ⇒ 抛 `InterpError`（整段失败，⛔ 半截）。

    `entities`/`now` 是调用方喂的数据源（执行器＝状态快照/实例时钟）；不喂则相应形状
    的占位符一律取不到（降级），纯函数性质不变。
    """
    if not isinstance(text, str):
        raise InterpError(E_INTERP_PARSE, f"模板必须是字符串（拿到 {type(text).__name__}）")
    if len(text) > MAX_TEMPLATE_LEN:
        raise InterpError(
            E_INTERP_TOO_LONG, f"模板长度 {len(text)} 超过上限 {MAX_TEMPLATE_LEN}"
        )
    refs = template_refs(text)
    if not refs:
        return text
    if len(refs) > MAX_REFS:
        raise InterpError(E_INTERP_PARSE, f"模板里 {len(refs)} 枚占位符超过上限 {MAX_REFS}")

    # 先全部解析成功再拼——中途失败不留半截字符串（调用方拿到异常，不做二次清理）。
    resolved: dict[str, str] = {}
    for ref in refs:
        if ref not in resolved:
            resolved[ref] = _value_text(
                resolve_ref(ref, variables, entities=entities, now=now)
            )

    def _sub(match: "re.Match[str]") -> str:
        return resolved.get(match.group(1).strip(), match.group(0))

    return _PLACEHOLDER_RE.sub(_sub, text)

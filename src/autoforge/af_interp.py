"""AF-841：ask/pass 文案的运行期数据插值（模板层，**不是**表达式层）。

## 为什么需要它

`ask.prompt`／`pass.announce` 一直是部署时写死的静态字面量，执行器不渲染变量——所以
「昨天净化器开了多久」这种**运行期才知道**的读数进不了问句。本模块补的正是这一层：
把 `{{vars.<名字>.<点路径>}}` 换成实例变量里的值。

## 边界（卡面 §一.2 钉死，⛔ 越线即红线）

- **只认 `vars.*` 的点路径**：`{{vars.hist.duration.active_human}}`。⛔ 不做算术、⛔ 不调函数、
  ⛔ 不读 `entity.*`／`context.*`、⛔ 不问 LLM。模板层一旦能求值，就成了第二套表达式引擎
  （`af_ir.expr` 的预算/命名空间/纯函数白名单全部被绕过）——那是本仓明确拒绝的形状。
- **取不到就降级，⛔ 不播半截模板**：任何一枚占位符解析失败（键缺失、值为 None、值不是标量、
  引用写法不在白名单）⇒ 整段渲染失败并抛 `InterpError`，由调用方回退 `prompt_fallback`
  或静默；⛔ 不把 `{{...}}` 原文或 `None` 念给用户听。
- **纯函数**：不读时钟、不读状态、不看文件；同样入参永远同样输出（变异自证靠这条）。

## 与 `speech_template` 的分工

`do`/`emit` 节点另有一套 `speech_template`（D11）：那套是**实体实时读数**（`{temperature}` 白名单），
数据源是状态快照；本模块读的是**实例变量**（`vars.*`，由数据源节点现查后写入）。
两套语法与数据源都不同，⛔ 不合并——合并会把「读实体」与「读实例变量」两种失败面搅在一起。
"""

from __future__ import annotations

import re
from typing import Any, Mapping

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

#: 白名单引用形状：`vars.<名字>` 或 `vars.<名字>.<点路径>`（点路径每段是标识符，⛔ 不支持下标）。
_VAR_REF_RE = re.compile(r"^vars\.([A-Za-z_][A-Za-z0-9_]*)((?:\.[A-Za-z_][A-Za-z0-9_]*)*)$")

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


def parse_ref(ref: str) -> tuple[str, tuple[str, ...]]:
    """拆 `vars.<名字>.<键…>` → (名字, 键元组)；写法不合白名单 ⇒ 抛 `InterpError`。

    与 `resolve_ref` 同一份白名单（扫描器编译期核对用，⛔ 不另写一套正则）。
    """
    matched = _VAR_REF_RE.match(str(ref or "").strip())
    if matched is None:
        raise InterpError(
            E_INTERP_BAD_REF,
            f"占位符只允许 `vars.<变量>.<点路径>`（⛔ 不开表达式）：{ref!r}",
        )
    name = matched.group(1)
    keys = tuple(part for part in matched.group(2).split(".") if part)
    return name, keys


def resolve_ref(ref: str, variables: Mapping[str, Any]) -> Any:
    """按 `vars.<名字>[.<键>…]` 取值；任何一步取不到都抛 `InterpError`。

    ⛔ 不返回 `None` 冒充「取到了但为空」：`None` 在 TTS 上就是「None」三个字母，
    与「没有这个读数」是同一件事，都该走降级。
    """
    name, rest = parse_ref(ref)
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


def _value_text(value: Any) -> str:
    """标量 → 文案。布尔念「是/否」；整数形态的浮点去掉 `.0`（⛔ 不念 `2.0 小时`）。"""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def render_template(text: Any, variables: Mapping[str, Any]) -> str:
    """把 `{{vars.…}}` 换成值；任何一枚失败 ⇒ 抛 `InterpError`（整段失败，⛔ 半截）。"""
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
            resolved[ref] = _value_text(resolve_ref(ref, variables))

    def _sub(match: "re.Match[str]") -> str:
        return resolved.get(match.group(1).strip(), match.group(0))

    return _PLACEHOLDER_RE.sub(_sub, text)
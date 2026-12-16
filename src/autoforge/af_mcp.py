"""AutoForge MCP server（零依赖，stdio 传输，兼容 MCP 2024-11-05）。

**为什么零依赖**：`mcp` 包在本机/NAS 双环境装不稳（外部网络受限），且 MCP 的 stdio
协议本质就是「逐行 JSON-RPC 2.0」，自实现最稳、双环境都能跑、测试可纯子进程驱动。
agent 端（Claude Desktop / CodeBuddy 等）只认 stdio 协议，不关心服务端用什么框架。

**架构**：server 进程内直调 `af_service`（与 REST 同源逻辑），不绕开任何安全闸；
并复用 v0.8.0 的 `TokenRegistry` 在**工具层**落实 scope 门——
写/live 工具需对应权限，让 agent 实测能真实踩到「只读令牌调写工具被拒」的场景。

启动：`forge mcp [--root .forge]`，由 agent 以 stdio 方式拉起：
    {"mcpServers": {"autoforge": {"command": "forge", "args": ["mcp"]}}}

协议：stdin 逐行读 JSON-RPC 请求，stdout 逐行回 JSON-RPC 响应（通知无 id 不回）。
"""

from __future__ import annotations

import json
import logging

# ADM B-07: MCP stdio single-line size limit (10MB), reject oversized to prevent OOM
MAX_STDIN_LINE = 10 * 1024 * 1024
import os
import re
from pathlib import Path
import sys
import traceback
from typing import Any, Callable

from homesdk.adm.errors import (
    ADM_ERR_AUTH_REQUIRED,
    ADM_ERR_INTERNAL,
    ADM_ERR_PAYLOAD_INVALID,
)

from . import af_service as svc
from .af_draft import DraftError
from .af_ir import IRValidationError
from .af_auth import (
    AuthCodeStore,
    PairCodeStore,
    TokenExpired,
    TokenRegistry,
    redeem_pair_code,
    request_pair_code,
)
from .af_store import DEFAULT_STORE_ROOT, GraphStore, InvalidArchiveName
from .af_telemetry import record_failure
# AF×MA 工具面出口·批0（2026-11-27）：ma 适配器的只读动作暴露成 MCP 工具。
# af_mcp 是 L2 服务入口、af_adapters 是 L0 内核底座 ⇒ 高层引低层，分层方向正确
#（af_service 已有同向先例）。⛔ 不在这里复制适配器的任何判定逻辑。
from .af_adapters.ma import MA_ACTIONS, WRITE_ACTIONS, MaAdapter

__all__ = ["serve_mcp", "dispatch", "TOOLS", "PROTOCOL_VERSION"]

logger = logging.getLogger("autoforge.mcp")

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "autoforge-mcp"
SERVER_VERSION = svc.API_VERSION


def _text(s: str) -> dict[str, Any]:
    return {"type": "text", "text": s}


# ─────────────────────────────────────────────────────────────────────
# 鉴权：复用 v0.8.0 TokenRegistry，在工具层落实 scope 门
# ─────────────────────────────────────────────────────────────────────


#: R-40 fail-closed：鉴权已配却无法确定合法启动身份时，使用空 scope 身份
# （所有 write/live 工具走拒绝分支，read 仍公开），绝不再退回 None=全放行。
MCP_NOACCESS: dict[str, Any] = {"subject": "<no-access>", "scopes": []}


def _build_current(registry: TokenRegistry) -> dict[str, Any] | None:
    """当前启动主体：鉴权已配时必须由显式启动令牌确定（新名 AF_ACCESS_MCP_TOKEN，旧 AUTOFORGE_MCP_TOKEN 回退）。

    - 未配任何令牌（registry.enabled=False）→ None，即"无身份"。`_guard` 对无身份的
      需鉴权工具**默认拒绝**，只有 `AUTOFORGE_MCP_ALLOW_NO_TOKEN=1` 才放行（裁定 20261004 §一 Q2=B）。
    - 已配令牌 → 不再盲目取 subs[0]（两条令牌时第一条能用就放行整体 = fail-open）。
      启动令牌缺失 / 未知 / 已撤销 / 已过期 → 返回空 scope 的拒绝身份（A7）。
    """
    if not registry.enabled:
        return None
    token = (os.environ.get("AF_ACCESS_MCP_TOKEN") or os.environ.get("AUTOFORGE_MCP_TOKEN") or "").strip()
    if not token:
        return dict(MCP_NOACCESS)
    try:
        info = registry.authenticate(token)
    except TokenExpired:
        return dict(MCP_NOACCESS)
    if info is None or info.invalid:
        return dict(MCP_NOACCESS)
    return {"subject": info.subject, "scopes": sorted(info.scopes)}


def allow_no_token() -> bool:
    """原型放行的**唯一**入口：显式 `AUTOFORGE_MCP_ALLOW_NO_TOKEN=1`。"""
    return (os.environ.get("AUTOFORGE_MCP_ALLOW_NO_TOKEN") or "").strip() == "1"


def _guard(scope: str | None, current: dict[str, Any] | None) -> None:
    """scope 门（裁定 20261004 §一 Q2=B：MCP 面默认拒绝）。

    - `scope is None` → 公开工具，不鉴权（只读/无副作用那一族照常可用）。
    - `current is None` → 没有任何令牌身份，**默认拒绝**；只有显式
      `AUTOFORGE_MCP_ALLOW_NO_TOKEN=1` 才退回原型全放行。此前这里是
      `current is None` 直接 return，等于"没配令牌 = 一切 scope 放行"，
      与 `/api/*` 的 fail-closed 是两面对不上。
    """
    if scope is None:
        return
    if current is None:
        if allow_no_token():
            return
        raise ServiceError(
            f"拒绝：MCP 面没有令牌身份 ⇒ 工具 '{scope}' 域默认拒绝（裁定 20261004 §一 Q2=B）。"
            "请配 `AF_ACCESS_TOKENS`（旧 AUTOFORGE_TOKENS）并用含该 scope 的 `AF_ACCESS_MCP_TOKEN`"
            "（旧 AUTOFORGE_MCP_TOKEN）启动；"
            "确需原型全放行请显式设 `AUTOFORGE_MCP_ALLOW_NO_TOKEN=1`。"
        )
    # AF-701（审计第七轮实测）：带 scopes 却 subject 为空的令牌 = 残缺身份。归属判定
    # （_assert_archive_mutator 等）对 caller="" 走"未携带身份不阻断"的渐进收口豁免，
    # 于是空主体令牌能改他人归档标签/批量启停/删除。现在 MCP/HTTP 都拿得到主体，
    # 这一档没有合法存在：要 scope 就必须有 subject（fail-closed，与空 owner 归档
    # 仅 owner 面可改的 D5 口径同族）。
    if scope and not str(current.get("subject") or "").strip():
        raise ServiceError(
            f"拒绝：令牌缺少 subject（残缺身份不能获得 '{scope}' 域权限）——"
            "请用带 subject 的令牌（AF_ACCESS_TOKENS 每条须含 subject + scopes）。"
        )
    if scope not in current.get("scopes", []):
        raise ServiceError(
            f"拒绝：当前令牌缺少 '{scope}' 权限（当前 scopes：{current.get('scopes')}）。"
            f"请用含该 scope 的令牌启动 forge mcp（见 v0.8.0 多令牌主体模型）。"
        )


class ServiceError(Exception):
    """工具调用被业务规则拒绝（映射到 MCP isError，而非协议错误）。"""


# ─────────────────────────────────────────────────────────────────────
# 工具实现（签名统一为 (store, args) -> dict）
# ─────────────────────────────────────────────────────────────────────


def _t_health(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    # 真机/Agent 面的 health 读数必须探自己服务的那个 store：不递就是 `store_ok: null`，
    # 等于告诉调用方"存储层我没看"（HTTP 面 af_api 早已递 store，两面对不上）。
    # 联动面同理（裁定 20261007 §二 丁A）：Agent 问 health 时必须和 HTTP 面读到同一份
    # `linkage`——两脸一面有桥、一面没桥，就是本仓反复登记的"多张调用脸对不上"形状。
    from . import af_mqtt_bridge

    # `write_gate`（裁定 20261008 §一）这一面**不递** `readonly`：MCP 不抢锁、也没有 serve 的
    # 装配期降级标志，它的真机下发是被 `_single_writer_check` 按锁判的，所以探测锁才是真值。
    # 生产 serve 持锁时这里如实读成 `blocked`——那是这个面的事实，不是 bug。
    return svc.health(store, presence=af_mqtt_bridge.current_bridge())  # param-injection: exempt(MCP 无 serve 的 readonly 标志可递，探测锁即真值)


def _t_build(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    # v1.1.0：未显式给 known_entities 时自动取设备目录全集（目录为空则静默退化为不校验）
    return svc.build(args["ir"], args.get("known_entities"), store=store, use_catalog=True)


def _t_compile(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    text = args.get("text") or args.get("spec") or args.get("prompt") or ""
    if not text.strip():
        return {
            "ok": False,
            # 契约 §7.2 落点②：`code` 是联动口径的码（顶层，对端按它分档）；
            # `error.code` 是 AF 自己的细粒度子码——两个键各管一层，不许合并成一个。
            "code": ADM_ERR_PAYLOAD_INVALID,
            "ir": None,
            "nl": "",
            "diagnostics": [],
            "error": {"code": "MISSING_ARG", "message": "af_compile_spec 需要 text 参数（AF-Spec 文本）"},
        }
    return svc.compile_text(text)


def _positive_int(value: Any, name: str, default: int) -> int:
    """可选正整数参数：缺省→default，0/负/非数→**具名拒绝**。

    契约 R3-1（2026-10-29）：旧写法 `int(args.get("days", 30) or 30)` 里那个 `or 30`
    把 `days=0` 静默换成 30，回执却继续回显 `"days": 0` ——参数没生效、回执假装生效，
    下一个 agent 会拿这个"0 天窗"的数据做判断。负数同样不 clamp 也不拒（`days=-5`
    返回 111 条，语义不明）。静默替换比报错坏：报错最多难听，替换是让人信假数。
    """
    from .af_service import ServiceError as _SvcErr  # 400 走 PAYLOAD_INVALID 分派

    if value is None or (isinstance(value, str) and not value.strip()):
        return int(default)
    try:
        n = int(value)
    except (TypeError, ValueError) as exc:
        raise _SvcErr(f"参数 {name!r} 必须是整数，收到 {value!r}", status=400) from exc
    if n <= 0:
        raise _SvcErr(f"参数 {name}={n} 非法：必须是 1 以上的正整数"
                      f"（0/负数不会被静默换成缺省值 {default}——那会让回执与实际窗口不一致）",
                      status=400)
    return n


def _non_negative_int(value: Any, name: str, default: int) -> int:
    """可选非负整数：`0` 是**合法值**（分页首页），⛔ 不能套 `_positive_int`。

    审计 AF-307 提醒的正是这一族：`int(args.get("offset", 0) or 0)` 里那个 `or 0`
    对 offset 无害（0 or 0 == 0），但同一形状用在 limit 上就把 `limit=0` 静默换成缺省值。
    分成两个助手，语义各自明确，别再靠一个函数覆盖两种数。
    """
    from .af_service import ServiceError as _SvcErr
    if value is None or (isinstance(value, str) and not value.strip()):
        return int(default)
    try:
        n = int(value)
    except (TypeError, ValueError) as exc:
        raise _SvcErr(f"参数 {name!r} 必须是整数，收到 {value!r}", status=400) from exc
    if n < 0:
        raise _SvcErr(f"参数 {name}={n} 非法：不能为负（0 是合法值，表示首页）", status=400)
    return n


def _coerce_json_arg(value: Any, name: str) -> Any:
    """客户端边界兜底（体验者 2026-10-28 现场）：部分桥接层把"可选+嵌套复杂"参数
    （object / 含 object 的 array）json.dumps 成**字符串**再转发——必填复杂参数与
    纯字符串数组反而原生。seed/events 恰好都是前者 ⇒ AF 端 dict() 崩成 INTERNAL。

    收到字符串就解一层（fail-closed：解不出报可读错误，不猜内容）；已解析形状
    原样透传。⛔ 放在 MCP 边界而不是 svc.simulate：四面共用 svc，容错是客户端
    契约层的事，HTTP 面的 pydantic schema 已挡住字符串，svc 不该松。
    """
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError as exc:
        raise ValueError(
            f"参数 {name!r} 收到的是字符串且不是合法 JSON（桥接层序列化问题）："
            f"{value[:80]!r}…——请按原生对象/数组转发，或检查桥接层不要 json.dumps"
        ) from exc


def _pattern_violations(schema: dict[str, Any], args: dict[str, Any]) -> list[str]:
    """按 inputSchema 声明的 `pattern` 校验字符串参数（AF-402：声明即契约的另一半）。

    只查**存在且非空**的顶层字符串参数；空串/缺省交给各工具自己的必填闸（那不是
    pattern 的事）。返回违规参数名列表（顺序按声明序，取第一个就够 dispatch 用）。
    """
    import re as _re
    props = (schema.get("properties") or {})
    out: list[str] = []
    for name, spec in props.items():
        pattern = spec.get("pattern") if isinstance(spec, dict) else None
        if not pattern:
            continue
        value = args.get(name) if isinstance(args, dict) else None
        if not isinstance(value, str) or not value:
            continue
        if not _re.match(pattern, value):
            out.append(name)
    return out


def _normalize_args_by_schema(schema: dict[str, Any], args: Any, tool_name: str) -> Any:
    """按 inputSchema 声明的形状归一顶层参数（体验者现场：`ir` 被桥接层字符串化，
    `_load_ir` 的 dict(ir) 抛 `dictionary update sequence element #0 has length 1`
    ——崩的其实是 ir 不是 seed/events，只是报出来的形状随 IR 而异显得"IR 相关"）。

    - 只对 schema 声明为 object/array 的参数解串——str/int/bool 参数的值**本来就该**
      是字符串，不许被误伤（如 `"7"` 不能变成 7）。
    - 解不出合法 JSON ⇒ 抛 ValueError（调用方 dispatch 转成 ADM_ERR_PAYLOAD_INVALID
      可读拒收）。不原样放行：放行的结局就是 `dict(字符串)` 那类 INTERNAL 崩，
      错误信息指不到"参数被字符串化"这个真因。
    - HTTP 面不经此路：pydantic 模型对类型是硬拒绝，容错只属于 MCP 客户端边界。
    """
    if not isinstance(args, dict):
        return args
    props = schema.get("properties") or {}
    out = dict(args)
    for key, spec in props.items():
        if not isinstance(spec, dict):
            continue
        if spec.get("type") in ("object", "array") and key in out:
            out[key] = _coerce_json_arg(out[key], key)
    return out


def _t_simulate(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    # v1.5.0：传 store → `_telemetry` 落遥测（token/断言结果）
    # ir/seed/events 的字符串化归一已在 dispatch 的 schema 闸完成，这里拿到的就是原生形状。
    return svc.simulate(args["ir"], args.get("seed"), args.get("events"), store=store)


def _owner_face(current: dict[str, Any] | None) -> bool:
    """当前令牌是否 owner 面（开发者 agent / 用户）。单一真源在 `af_api._OWNER_SUBJECTS`。"""
    from .af_api import _OWNER_SUBJECTS
    return str((current or {}).get("subject") or "") in _OWNER_SUBJECTS


def _t_list_graphs(store: GraphStore, args: dict[str, Any],
                   current: dict[str, Any] | None = None) -> dict[str, Any]:
    # 裁定 2026-10-29：普通 agent 只看自己写的归档（svc 侧过滤，⛔ 不在这里筛第二遍）
    return svc.list_graphs(store, caller=str((current or {}).get("subject") or ""),
                           is_owner_face=_owner_face(current))


def _t_get_graph(store: GraphStore, args: dict[str, Any],
                 current: dict[str, Any] | None = None) -> dict[str, Any]:
    """按归属收口：非 owner 面读别人的归档时，回执与"不存在"**逐字相同**。

    ⛔ 不能回"无权查看"——那等于告诉对方"这条存在、只是你的"，把列表上看不到的
    信息又从错误消息漏回去了。

    AF-777（2026-11-14，§1.216 裁定）：归属判定**只留服务层一处**。修前这里内联了
    一份 `caller and not _owner_face(current)` + `_existing_owner(...) != caller` 的分支，
    与 `svc._assert_archive_visible`（同一句文案 `visible_error`、同一份 `decide` 判定表）
    是**两套实现**；两套就有分叉的那天——比如残缺身份（持令牌缺 subject）在这里被
    `caller` 空串提前放行，服务层却是 BROKEN 403。现在本函数只做三件事：
    ① 调服务层唯一入口拿判定；② 把它的两种拒（403 残缺身份／404 同形文案）翻成 MCP
    载荷；③ 把 `svc.get_graph` 的 `FileNotFoundError` 也翻成**同一份** 404 文案
    （修前它冒到 dispatcher 的 `FileNotFoundError` 分支，说的是"没找到该归档/版本：<路径>"，
    与"他人的"那句**不同形** ⇒ 拿两种回执一比就知道归档存不存在）。
    """
    name = args["name"]
    caller = str((current or {}).get("subject") or "")
    try:
        svc._assert_archive_visible(
            store, name,
            caller=caller,
            caller_is_owner=_owner_face(current),
            token_identity=(current is not None),
        )
        return svc.get_graph(store, name, args.get("version"))
    except svc.ServiceError as exc:
        # ⚠️ 必须捕 `svc.ServiceError`（af_mcp 自己也有同名类，捕错就冒到 catch-all）
        if exc.status == 403:
            return {"ok": False, "code": ADM_ERR_AUTH_REQUIRED,
                    "error": {"code": "FORBIDDEN", "message": str(exc)}}
        return _archive_not_found_payload(name)
    except FileNotFoundError:
        # 归属通过但归档/版本真不存在 ⇒ 与"他人的"**同一份**载荷（逐字同形，oracle 闭）
        return _archive_not_found_payload(name)


def _archive_not_found_payload(name: str) -> dict[str, Any]:
    """读面 404 载荷**单源**：文案走 `visible_error`，与 HTTP 面同一条。

    ⛔ 不许在这里手写第二份文案：AF-777 的整条纪律就是"文案与判定都只有一处"。
    """
    from .af_ownership import visible_error

    return {
        "ok": False,
        "code": ADM_ERR_PAYLOAD_INVALID,
        "error": {"code": "ARCHIVE_NOT_FOUND",
                  "message": visible_error(name),
                  "fix": {"next_action": "af_list_graphs 看你能看到的归档"}},
    }


def _t_delete_graph(store: GraphStore, args: dict[str, Any],
                    current: dict[str, Any] | None = None) -> dict[str, Any]:
    """【写】删除归档 → 隔离区（可人工恢复）。裁定 2026-10-29：自己的随便删，
    别人的看不到也删不掉，owner 面可删全部。删除不要求授权码——它让能力变少，
    与"启用要码、禁用免码"同一条理；要码的是往真机上加动作。"""
    caller = str((current or {}).get("subject") or "")
    try:
        return svc.delete_graph(store, args["name"], caller=caller,
                                caller_is_owner=_owner_face(current),
                                note=str(args.get("note") or ""),
                                token_identity=(current is not None))
    except svc.ServiceError as exc:
        # ⚠️ 必须捕 `svc.ServiceError`：af_mcp 自己也有一个叫 ServiceError 的类
        #（守卫用），捕错就等于让异常冒到 dispatch 的 catch-all 变成 INTERNAL。
        return {"ok": False, "code": (ADM_ERR_AUTH_REQUIRED if exc.status == 403
                                      else ADM_ERR_PAYLOAD_INVALID),
                "error": {"code": "FORBIDDEN" if exc.status == 403 else "ARCHIVE_NOT_FOUND",
                          "message": str(exc)}}


def _t_by_tag(store: GraphStore, args: dict[str, Any],
              current: dict[str, Any] | None = None) -> dict[str, Any]:
    # AF-504：读面归属收口——工具层透传身份，服务层过滤（未带身份=旧路径全量）；
    # C-3 R1：token_identity 透传，持令牌缺 subject 在服务层钉死 403（⛔ 退化成匿名全量）
    return svc.graphs_by_tag(store, args["tag"],
                             caller=str((current or {}).get("subject") or ""),
                             caller_is_owner=_owner_face(current),
                             token_identity=(current is not None))


def _t_conf(store: GraphStore, args: dict[str, Any],
            current: dict[str, Any] | None = None) -> dict[str, Any]:
    # C-3 R1：同上，token_identity 透传（残缺身份读面同拒）
    return svc.get_conf(store, args["name"],
                        caller=str((current or {}).get("subject") or ""),
                        caller_is_owner=_owner_face(current),
                        token_identity=(current is not None))


def _t_quarantine(store: GraphStore, args: dict[str, Any],
                  current: dict[str, Any] | None = None) -> dict[str, Any]:
    """【读】隔离区清单（AF-501）：af_delete_graph 的 next_action 一直指向
    一个不存在的工具——删除能力上线却没有查询隔离区的工具面。"""
    return svc.list_quarantined(store,
                                caller=str((current or {}).get("subject") or ""),
                                caller_is_owner=_owner_face(current))


def _t_set_tags(store: GraphStore, args: dict[str, Any],
                current: dict[str, Any] | None = None) -> dict[str, Any]:
    # AF-701 服务层界线钉（20261031 §2.1）：MCP 面经 _guard 必持令牌，透传身份与
    # token_identity；旧调用（current=None，原型放行）按"无令牌身份"处理，维持豁免。
    return svc.set_graph_tags(
        store, args["name"], args["tags"],
        caller=str((current or {}).get("subject") or ""),
        caller_is_owner=_owner_face(current),
        token_identity=(current is not None),
    )


def _t_enable(store: GraphStore, args: dict[str, Any], current: dict[str, Any] | None = None) -> dict[str, Any]:
    # R4-3（出资人裁定）：**启用**要授权码，**禁用**不要——
    # "关安全阀"不该被一把钥匙挡住（故障时 agent 必须能自己止损）；"开"才要人给过凭据。
    # 审计 AF-401/408 后闸已下移到 svc.enable_by_tag 服务层（REST /api/graphs/enable
    # 与 MCP 同闸）；这里只透传 auth_code，不再在 dispatch 层设闸——旧版那道闸
    # 顺序在服务层不变量之前，是靠给红测试配码"修"好的，等于把哨兵弄瞎。
    return svc.enable_by_tag(
        store, args["tag"], bool(args["enabled"]),
        allow_bulk=bool(args.get("allow_bulk", False)),
        caller=str((current or {}).get("subject") or ""),
        caller_is_owner=_owner_face(current),
        auth_code=str(args.get("auth_code") or ""),
        token_identity=(current is not None),
    )


def _t_export(store: GraphStore, args: dict[str, Any],
              current: dict[str, Any] | None = None) -> dict[str, Any]:
    # AF-504（🔴）：此前任何 read 令牌可整店导出他人归档——审计实测
    # agent-a 的 bundle 里含 ['mine','theirs']。现在导出的是调用方的份额。
    # C-3 R1：token_identity 透传（残缺身份读面同拒 403）
    return svc.export_store(store,
                            caller=str((current or {}).get("subject") or ""),
                            caller_is_owner=_owner_face(current),
                            token_identity=(current is not None))


def _t_import(store: GraphStore, args: dict[str, Any], current: dict[str, Any] | None = None) -> dict[str, Any]:
    owner = (current or {}).get("subject", "") or ""  # R20-01: 导入操作者归属
    # AF-701 服务层界线钉（20261031 §2.1）：MCP 面经 _guard 必持令牌 ⇒ 持令牌缺 subject
    # 的档在服务层钉死拒绝；current=None（原型放行）按无令牌身份处理。
    return svc.import_store(
        store,
        args["bundle"],
        args.get("strategy", "skip"),
        allow_bulk=bool(args.get("allow_bulk", False)),
        owner=owner,
        token_identity=(current is not None),
    )


def _t_save(store: GraphStore, args: dict[str, Any], current: dict[str, Any] | None = None) -> dict[str, Any]:
    # v1.4.0：部署前写操作先入待批队列，人审后由服务层回放落盘。
    # v1.9.0 用户 WebUI：部署授权码路径——持有效码可走快速通道（人审替代路径）。
    # v2.5 安全加固（fp-authcode-bruteforce）：无限重试验证已被堵死（失败窗口 + 单码软锁）。
    # v2.6 语义修复（gap #9）：consume 分型——短期码一次性置 consumed；长期码只计 use_count、
    # 不撤销一直可用（设计口径 docs/design/咨询_用户WebUI后端确认_20260924.md:37）。
    owner = (current or {}).get("subject", "") or ""
    payload = {
        "ir": args["ir"],
        "name": args["name"],
        "note": args.get("note", ""),
        "tags": args.get("tags"),
        "expect_version": args.get("expect_version"),
        "owner": owner,
        "allow_bulk": bool(args.get("allow_bulk", False)),
    }
    # P0-13：传 authenticated_subject，让服务层强制使用认证主体
    auth_code = (args.get("auth_code") or "").strip()
    if auth_code:
        acs = _MCP_AUTH_STORE or AuthCodeStore(Path(store.root) / ".auth" / "auth_codes.json")
        if acs.validate(auth_code):
            # D3（2026-11-05，DCD/Chief 口径）：**先只读预扫描，通过后才 consume**。
            # 此前是「先 consume 再 submit_pending（扫描在里面）」⇒ 结构非法的 IR 会先把码烧掉
            # 再报错（实证 32892011 白烧）。预扫描与入队闸同一份实现（svc.precheck_save_ir），
            # 所以这里通过的，submit_pending 必然也通过——不会出现「预检过、入队被拒」再烧一次。
            svc.precheck_save_ir(store, payload.get("ir"))
            # 路径 A：持有效授权码 → consume 一次使用额度（短期码置 consumed；长期码计 use_count），
            # 直接部署
            # R17-01：必须检查 consume 返回值——validate/consume 是两步，中间可能被其他进程抢走；
            # consume 失败（已被消耗/已撤销）则回落待批队列，不能静默继续直部署。
            if not acs.consume(auth_code):
                acs.record_failure(auth_code)
                pending = svc.submit_pending(
                    store, "af_save", payload,
                    submitted_by=owner or "mcp", authenticated_subject=owner or None,
                )
                pending["warning"] = "auth_code 在 consume 阶段失效（可能被并发消耗），已转为待人工审批"
                return pending
            res = svc.submit_pending(
                store, "af_save", payload,
                submitted_by=owner or "mcp", authenticated_subject=owner or None,
            )
            op_id = res["pending"]
            applied = svc.approve_pending(store, op_id, reviewer=f"auth_code:{auth_code[:2]}" + "***")
            applied["deployed_via"] = "auth_code"
            return applied
        # AF-706：无效码此前"不拒绝、转 pending + warning"，而 af_enable_by_tag
        # 遇同一枚码直接拒——同一类输入两种裁决。统一到拒绝（四因合一文案与
        # _auth_code_check / af_enable_by_tag 逐字同形，⛔ 不外传具体哪一因，
        # AF-402 口径）。依据交接单 §2/§5.3 四因合一红线；若 DCD 对"无效码应拒
        # 还是应转 pending"另有裁定，以 DCD 为准、届时回退本条。
        acs.record_failure(auth_code)
        raise svc.ServiceError(
            "授权码无效（不存在/已消耗/已过期/已锁定之一），归档已拒绝"
        )
    return svc.submit_pending(store, "af_save", payload, submitted_by=owner or "mcp", authenticated_subject=owner or None)


def _t_diff(store: GraphStore, args: dict[str, Any],
            current: dict[str, Any] | None = None) -> dict[str, Any]:
    # C-3 R1：token_identity 透传（残缺身份读面同拒 403，verdict 单点在服务层守卫）
    return svc.diff(store, args["name"], int(args["old"]), int(args["new"]),
                    caller=str((current or {}).get("subject") or ""),
                    caller_is_owner=_owner_face(current),
                    token_identity=(current is not None))


# ── v1.9.0 用户 WebUI：配对（MCP 连接认证）──
# 模块级共享（serve_mcp 启动时注入），供配对工具访问运行时令牌注册表与配对码存储。
_MCP_REGISTRY: TokenRegistry | None = None
_MCP_PAIR_STORE: PairCodeStore | None = None
_MCP_AUTH_STORE: AuthCodeStore | None = None


def _pair_store(store: GraphStore) -> PairCodeStore:
    return _MCP_PAIR_STORE or PairCodeStore(Path(store.root) / ".auth" / "pair_codes.json")


def _t_request_pair(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    """agent 发起配对：后端生成 8 位单次短时效配对码，经 SSE 推送给用户弹窗。

    码只回显给用户（不返回给 agent），agent 等待用户口述码后调 `af_pair` 兑换令牌。
    """
    if not _pair_store(store).is_accepting():
        # owner 按了"暂停接受配对请求"（裁定 20261006 §一）。这一档 MCP 面与匿名 HTTP 面必须
        # 同一个口径，否则用户在弹窗里止血只停了一半。
        # 码按契约 §7.2 的口径落：这一条发生在"agent 还没有令牌"的边界上 ⇒ AUTH_REQUIRED，
        # 精确原因留在 `error` 里（六个注册码里没有"owner 策略性暂停"这一档，已提 DCD 复议）。
        return {
            "ok": False,
            "code": ADM_ERR_AUTH_REQUIRED,
            "error": "用户已暂停接受配对请求（ForgeSight 里恢复后重试）",
        }
    try:
        pc = request_pair_code(_pair_store(store), args.get("agent_name_hint") or "")
    except ValueError as exc:
        # AF-787：hint 落 owner 保留名 ⇒ 与 HTTP 400 同档的「参数要改」错误
        # （⛔ 不是 INTERNAL：那会让对端重试/报障，正确答案是换个名字）。
        return {"ok": False, "code": ADM_ERR_PAYLOAD_INVALID, "error": str(exc)}
    return {
        "ok": True,
        "expires_at": pc.expires_at,
        "message": "配对请求已发起，请在 ForgeSight 中输入显示的 8 位码完成配对",
    }


def _t_pair(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    """agent 用配对码兑换运行时签发的 Bearer 令牌。

    AF-787：**主体由服务端派生**（`<hint>-<hex>`），自报的 `agent_name` 只作显示 label——
    ⛔ 别再写成 "subject=agent_name"（那是 MCP-01 的缺陷形状本身）。
    """
    status, token, subject = redeem_pair_code(
        _pair_store(store), _MCP_REGISTRY, args.get("code") or "", args.get("agent_name") or ""
    )
    if status == "no_code":
        return {"ok": False, "code": ADM_ERR_PAYLOAD_INVALID, "error": "缺少 code 参数"}
    if status == "reserved_subject":
        return {
            "ok": False,
            "code": ADM_ERR_PAYLOAD_INVALID,
            "error": "agent 名字落在保留名（owner／shared）——主体的授权含义由服务端派生，"
                     "自报名只作显示名；请换一个能区分自己身份的名字重新配对",
        }
    if status == "invalid":
        return {"ok": False, "code": ADM_ERR_AUTH_REQUIRED, "error": "配对码无效、已使用或已过期"}
    if status == "not_ready":
        return {"ok": False, "code": ADM_ERR_INTERNAL, "error": "服务未就绪（令牌注册表不可用）"}
    return {
        "ok": True,
        "token": token,
        "subject": subject,
        "message": "配对成功：请将 token 作为 Bearer 调用 AutoForge API",
    }


def _t_live(store: GraphStore, args: dict[str, Any], current: dict[str, Any] | None = None) -> dict[str, Any]:
    # R4-3（出资人裁定 2026-10-29）：真机下发补授权码闸。审计 AF-401/408 后闸已
    # **下移到 svc.live_run 服务层**（REST 直连与 MCP 同闸；且排在 events 形状检查与
    # 单写者租约之后——旧版闸在 dispatch 层最先跑，把两条既有不变量打穿，当时的
    # "修法"是给红测试配码让它过，那是致盲哨兵）。这里只透传 auth_code。
    # `store` 必须递进去：Tier-0 设备保护（`device_acl.json`）与实体健康视图都从 store 根目录读。
    # 漏掉它，Agent 这条路径就能写入人类点同一个按钮会被拦下的设备——闸门只装了 HTTP 一面。
    # AF-705：缺参此前是 args["live_allow"] 的 KeyError，穿到 dispatch 的
    # catch-all 变 ADM_ERR_INTERNAL（"工具执行出错：KeyError: 'live_allow'"）——
    # 对端读 INTERNAL 的默认动作是重试/报障，正确答案是"补参数"。改 .get 后
    # None 落进 svc.live_run 的必填闸：ServiceError 400 ⇒ ADM_ERR_PAYLOAD_INVALID，
    # 与同工具其它缺参（ir/confirm）同一档。字符串入参的桥接提示由 dispatch 的
    # schema 归一层给（"参数收到的是字符串且不是合法 JSON…"），此处不重复。
    return svc.live_run(
        args["ir"], args.get("live_allow"), args.get("events"), bool(args.get("confirm", False)),
        store=store, auth_code=str(args.get("auth_code") or ""),
        # R2（v1.28）：`undo` 与 REST `/api/live/run` 同源——MCP 面带 undo=true 时同样
        # 记录动作前快照并返回 `undo_deploy_id`（`svc.live_run` 已支持，这里透传）。
        # 缺省/False 与 REST 逐字同形：`undo_enabled=False`、`undo_deploy_id=None`，⛔ 不谎报可撤销。
        undo=bool(args.get("undo", False)),
        # v1.28 R3：MCP 面同样把调用者主体递给服务层 ⇒ 回执归属过滤两面同口径
        caller=str((current or {}).get("subject") or ""),
        caller_is_owner=_owner_face(current),
        # v1.29.0：执行授权通道。与 auth_code **互斥**（服务层同传即拒）。
        grant_id=str(args.get("grant_id") or ""),
        grant_confirm=str(args.get("grant_confirm") or ""),
    )


def _t_refresh_catalog(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    return svc.catalog_refresh(
        store,
        full=bool(args.get("full", True)),
        domain=args.get("domain", "") or "",
        area=args.get("area", "") or "",
    )


def _t_resolve_entity(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    return svc.catalog_resolve(
        store,
        args["name"],
        area=args.get("area", "") or "",
        domain=args.get("domain", "") or "",
        top_n=_positive_int(args.get("top_n"), "top_n", 8),
    )


def _t_remember_entity(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    """【写】v1.6.0：沉淀「设备名 → entity_id」精确映射（下次 `af_resolve_entity` 直中）。"""
    return svc.catalog_set_alias(store, args["name"], args["entity_id"])


def _t_list_entities(store: GraphStore, args: dict[str, Any],
                     current: dict[str, Any] | None = None) -> dict[str, Any]:
    return svc.catalog_list(
        store,
        domain=args.get("domain", "") or "",
        area=args.get("area", "") or "",
        keyword=args.get("keyword", "") or "",
        limit=_positive_int(args.get("limit"), "limit", 50),
        offset=_non_negative_int(args.get("offset"), "offset", 0),
        # v1.29.0 批 2：列表浏览也留痕（同形 QUERY_READ，只记过滤条件）
        caller=str((current or {}).get("subject") or ""),
    )


def _t_get_entity_state(store: GraphStore, args: dict[str, Any],
                        current: dict[str, Any] | None = None) -> dict[str, Any]:
    # v1.29.0 Q4：读面免 grant，但要留痕 ⇒ 把调用主体递进服务层（同形 QUERY_READ）。
    return svc.catalog_state(store, args["entity_id"],
                             caller=str((current or {}).get("subject") or ""))


def _t_get_entity_history(store: GraphStore, args: dict[str, Any],
                          current: dict[str, Any] | None = None) -> dict[str, Any]:
    """AF-834：按时间窗查状态历史／开启时长（HA recorder 只读，同样留痕 QUERY_READ）。"""
    return svc.entity_history(
        store,
        entity_id=str(args.get("entity_id") or ""),
        name=str(args.get("name") or ""),
        area=str(args.get("area") or ""),
        start=str(args.get("start") or ""),
        end=str(args.get("end") or ""),
        aggregate=str(args.get("aggregate") or "both"),
        active_states=args.get("active_states"),
        caller=str((current or {}).get("subject") or ""),
    )


#: 批0 只读白名单＝`MA_ACTIONS` 减去 `WRITE_ACTIONS`（现读 14 枚）。**派生**自两枚真源，
#: ⛔ 不手抄第二份字面量（单一真源纪律：手抄迟早分叉，且会被分层/单一真源检查判红）。
_MA_READ_ACTIONS = frozenset(name for name in MA_ACTIONS if name not in WRITE_ACTIONS)


def _t_ma_query(store: GraphStore, args: dict[str, Any],
                current: dict[str, Any] | None = None) -> dict[str, Any]:
    """【AF×MA 工具面出口·批0】把 ma 适配器的**只读**动作暴露成 MCP 工具。

    ⛔ 这里不复制任何判定逻辑：形状判据（`_guard_shape`）、新鲜度闸（`MA_READ_STALE`）、
    数据不足（`MA_DATA_INSUFFICIENT`）、业务错误码映射、分发级前缀判定
    （`MA_TOOL_UNREGISTERED`／`MA_WRITE_SCOPE_DENIED`）全部在 `MaAdapter.call()` 里。
    本函数只做三件事：**解包 → 白名单分流 → 委托**。

    白名单＝`MA_ACTIONS` 减 `WRITE_ACTIONS`（现读 14 枚只读动作）。写向
    （`report_automation_outcome`）**不进工具面**——它是写向，必须走 IR 的 `do` +
    授权闸，⛔ 不在这里暴露成 agent 可直调的出口（出资人红线）。

    返回形状与适配器 `CallResult` **同形**（`success`／`data`／`error`），⛔ 不新增
    第二种结果形状；适配器的失败（端点未配、MA 未答上、形状塌）原样上抛，
    ⛔ 不在这里改写成 `ok=False` 冒充成功。

    `current` 登记在 `_TOOLS_WITH_CONTEXT` 里是为了让签名与主体传递面同形；ma 适配器
    是纯只读委托（无归属面、无留痕面），主体不参与判定，⛔ 不另造第二份主体链
    （裁定 20261011 §3 Q1 丙的单一真源纪律）。`store` 是工具签名统一占位，本函数不用。
    """
    action = str(args.get("action") or "").strip().lower()
    if action in WRITE_ACTIONS:
        raise svc.ServiceError(
            f"af_ma_query 是**只读**工具面，写向 action {action!r} 不经此出口："
            "写向走 IR 的 `do` + `adapter: ma` + `action: report_automation_outcome` ＋执行授权闸",
            400,
        )
    if action not in MA_ACTIONS:
        raise svc.ServiceError(
            f"af_ma_query 不认的 action {action!r}（允许的只读动作：{sorted(_MA_READ_ACTIONS)}）",
            400,
        )
    fields = args.get("params")
    if fields is None:
        fields = {}
    if not isinstance(fields, dict):
        raise svc.ServiceError("af_ma_query 的 params 必须是对象（该 action 的入参）", 400)
    fields = dict(fields)
    entity_id = str(args.get("entity_id") or "").strip()
    if entity_id:
        fields["entity_id"] = entity_id
    # dry_run=False：这是 agent 直接调用的**真实取数**出口（判据 2 刚需），⛔ 不是
    # dry_run 占位。端点/凭据由适配器自己从 env／secret 解析（缺省空串 ⇒ 适配器显式拒发）。
    result = MaAdapter(dry_run=False).call(action, fields)
    return {"success": result.success, "data": result.data, "error": result.error}


def _t_draft(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    """意图 JSON → IR，返回 ref。

    session_id（可选）：同一用户 compose 请求内多次调用传相同 id，
    用于统计多意图 compose 会话占比（v2.3 决策门，见 af_draft.ComposeMetrics）。
    不传则不采样（默认零影响）。

    G4 修复（实测 2026-10-23）：把 store 的设备目录传进 `draft_intent`——
    旧实现不传 catalog，中文设备名全部落到 `?占位`（build 阶段 ENTITY_NOT_FOUND），
    `af_remember_entity` 沉淀的别名对意图通道也无效，等于"自动实体解析"在
    MCP 面形同虚设。目录解析失败的兜底路径不变（`?名字` → bind 闸门 fail-closed）。
    """
    from .af_draft import draft_intent, DraftError
    try:
        body = draft_intent(
            args["intent"],
            catalog=svc._catalog(store),
            session_id=args.get("session_id"),
        )
        # 契约泳道 P0-3（2026-10-29）：IR 编出来了但实体名一个没解析，此前照样回
        # `ok:true`，agent 拿着 `?占位符` 往下走三跳才被 build 拒——"通过了一步"的假象
        # 就这么来的。上一轮我判断"draft 属提案阶段、编译期必红就够"，那个判断不对：
        # **能看出来就该在这一步说**。
        # 分层：库层 `ok` 仍只管"编译成功"（CLI/直调没有目录是常态，不动其历史语义）；
        # **对 agent 的回执**在这里升成失败。ref 照给，便于查 IR 或直接续跑。
        unresolved = body.get("unresolved") or []
        if unresolved:
            body.pop("_unresolved_hint", None)
            msg = (f"{len(unresolved)} 个实体名没解析出来：{unresolved}——"
                   f"用 af_resolve_entity 拿真实 entity_id（多候选要选定），"
                   f"或 af_remember_entity 沉淀别名后重跑 af_draft")
            body.update(_failure_payload(
                ADM_ERR_PAYLOAD_INVALID, msg,
                sub_code="E_UNRESOLVED_ENTITY",
                fix={"unresolved": unresolved, "next_action": "af_resolve_entity"},
            ))
            body["next_action"] = "af_resolve_entity"
        return body
    except DraftError as e:
        # 意图是 DB/MA 递过来的载荷，被拒就是"载荷校验失败"这一档（契约 §7.2）；
        # `error.code` 保留 AF 自己的细粒度子码，对端两级都能读。
        body = {
            "ok": False,
            "code": ADM_ERR_PAYLOAD_INVALID,
            "error": {"code": e.code, "message": str(e), "fix": e.fix},
        }
        # v1.13.3（autoflow 经验闭环收尾）：失败也要进知识库/遥测——此前 af_draft 拒了
        # 就完了，同形意图反复递、反复拒，知识库里一条痕迹都没有。归因/落库是旁路：
        # record_failure 自己炸（盘满/权限）不许把业务回执拖成异常，兜底回原体。
        try:
            body["_telemetry"] = record_failure(
                store.root, tool="af_draft", message=f"{e.code}: {e}",
                context={"draft_code": e.code},
            )
        except Exception:  # 遥测失败不影响回执
            logger.debug("DRAFT_FAILURE_RECORD_SKIPPED", exc_info=True)
        return body


def _t_apply(store: GraphStore, args: dict[str, Any],
             current: dict[str, Any] | None = None) -> dict[str, Any]:
    """一次走完 校验→仿真→入队。

    AF-808（2026-11-17，MA 联调窗口现场发现）：**必须递 `authenticated_subject`**。
    `af_apply.apply` 把入队的 `submitted_by` 写死成工具名 `"af_apply"`（`af_apply.py:314`），
    而服务层只认 `effective_submitter = authenticated_subject or submitted_by`
    （`af_service.py:1363`）⇒ 漏递这一枚，pending 记录的 `submitted_by` 是**工具名**、
    不等于任何令牌主体 ⇒ AF-734 的「agent 仅撤回自己提交的」（`af_api.py:841-849`）
    对 af_apply 通道**永久 403**：提交人自己也撤不回自己的 op。
    顺带同一枚 subject 还补上 `save_payload["owner"]`（`af_apply.py:308`）——此前该通道
    归档归属是空串。

    口径与 `_t_save`（af_save 通道）对齐：令牌 `subject` 直传；`current is None`
    （本地原型/无令牌档）传空串 ⇒ 服务层回落 `submitted_by`，旧行为一字不变。
    """
    from .af_apply import apply
    ref = args["ref"]
    stage = args.get("stage", "save")
    return apply(ref, stage=stage, store=store,
                 authenticated_subject=str((current or {}).get("subject") or ""))


def _t_test_submit(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    """批量提交测试自动化：draft -> build -> simulate -> 自动 approve -> 落盘测试区。"""
    from .af_test import get_test_channel, TestError
    intents = args.get("intents", [])
    batch_id = args.get("batch_id")
    try:
        channel = get_test_channel()
        return channel.submit_batch(intents, batch_id=batch_id)
    except TestError as e:
        return {"ok": False, "code": e.code, "error": str(e)}


def _t_test_report(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    """获取测试报告。参数：batch_id(str 必填)。"""
    from .af_test import get_test_channel, TestError
    batch_id = args["batch_id"]
    try:
        channel = get_test_channel()
        return channel.get_report(batch_id)
    except TestError as e:
        return {"ok": False, "code": e.code, "error": str(e)}


def _t_test_clear(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    """清空测试区。无参数——删除目标由服务端定，Agent 递不进路径。

    守卫的对照量就是这个 dispatch 手里那枚 `store.root`（正式区真值），不是配置文件里的第二份读数；
    守卫拒判（`TestGuardError`）如实回 `ok: False` + 具名 `code`，不塌成"清完了"。
    """
    from .af_test import get_test_channel, TestGuardError

    channel = get_test_channel()
    try:
        return channel.clear(protected_root=store.root)
    except TestGuardError as e:
        return {"ok": False, "cleared": False, "code": e.code, "error": str(e)}


def _mask_endpoint(text: Any) -> Any:
    """把 `http(s)://host:port` 的 host 换成占位符（只用于 MCP agent 面）。

    契约 R3-8：`af_catalog` 回执带内网 HA 地址。它不是凭据，但**交出内网拓扑**没必要——
    agent 要用端点找 HA 是集成侧的事，不是起草侧的事。HTTP 面读数保持原样
    （DB/运维侧有读方按它判读，⛔ 不在服务层动）。
    """
    import re as _re
    if not isinstance(text, str) or "://" not in text:
        return text
    return _re.sub(r"://(https?://)?[^/\s]+", "://<内网端点已隐去>", text)


def _t_catalog(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    out = svc.catalog_snapshot(store)
    if isinstance(out, dict) and "ha_url" in out:
        out["ha_url"] = _mask_endpoint(out["ha_url"])
    return out


def _t_whoami(store: GraphStore, args: dict[str, Any], current: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "auth_enabled": current is not None,
        "subject": (current or {}).get("subject"),
        "scopes": (current or {}).get("scopes"),
        "note": (
            "无令牌身份 ⇒ 需鉴权工具默认拒绝"
            if current is None and not allow_no_token()
            else "无令牌身份，但 AUTOFORGE_MCP_ALLOW_NO_TOKEN=1 ⇒ 原型全放行"
            if current is None
            else "已按令牌 scope 限制写/live 工具"
        ),
    }


def _guide_path() -> Path:
    """指引文档位置：环境变量 > 包内 skills/ > 仓库根 skills/（开发态）。

    ⛔ 不依赖 cwd —— 容器里 `forge mcp` 的工作目录不一定是 /app。
    """
    env = (os.environ.get("AF_GUIDE_PATH") or "").strip()
    if env:
        return Path(env)
    pkg_dir = Path(__file__).resolve().parent          # .../autoforge
    for cand in (pkg_dir / "skills" / "autoforge.md",
                 pkg_dir.parent.parent / "skills" / "autoforge.md"):
        if cand.is_file():
            return cand
    return pkg_dir / "skills" / "autoforge.md"


def _t_guide(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    """取 AF 起草指引（skills/autoforge.md 全文）。参数：section(str 可选，按小节标题过滤)。

    存在的理由（体验者 2026-10-27）：AF-Spec / 意图 JSON 的语法此前只有人肉交接单能拿到，
    MCP 工具面不含语法 ⇒ agent 靠猜写 `then <动作>` 这类不存在的写法，第一步就卡住。
    工具是所有 MCP 客户端都支持的唯一通道（prompts/resources 轻量客户端常不实现），
    所以把指引做成 `tools/list` 里可见的一个工具，而不是等客户端支持别的机制。
    """
    NL = chr(10)  # 换行常量：本函数的分隔符不写字面量，避免生成链上的转义歧义
    path = _guide_path()
    if not path.is_file():
        return {"ok": False, "code": ADM_ERR_INTERNAL,
                "error": f"指引文件不在：{path}（部署镜像缺 skills/，或 AF_GUIDE_PATH 指错）"}
    text = path.read_text(encoding="utf-8")
    # ok 从"真读到非空正文"派生（fake-ok-const 门抓字面量；这里也确实该读回才算数）。
    delivered = bool(text.strip())
    section = (args.get("section") or "").strip()
    if not section:
        return {"ok": delivered, "source": str(path), "content": text}

    # 按 `## ` 小节切块：命中关键词回那一节；未命中回全文 + 目录（agent 自己挑，
    # ⛔ 不抛错——抛错等于把"猜小节名"的负担丢回给刚学会用这个工具的 agent）。
    blocks: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        if line.startswith("## "):
            blocks.append((line[3:].strip(), []))
        elif blocks:
            blocks[-1][1].append(line)
    want = section.lower()
    hit = [name + NL + NL.join(body) for name, body in blocks if want in name.lower()]
    toc = [name for name, _ in blocks]
    if hit:
        return {"ok": delivered, "source": str(path), "section": section,
                "content": (NL + NL).join(hit), "sections": toc}
    return {"ok": delivered, "source": str(path), "section": None, "content": text,
            "sections": toc, "note": f"没找到小节 {section!r}，回全文 + 目录供你挑"}


def _t_experience(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    """v1.5.0：实体共现经验摘要（只在成功落盘后采集）。参数：limit(int 可选，默认 10)。"""
    lim = _positive_int(args.get("limit"), "limit", 10)
    out = svc.get_experience(store, limit=lim)
    # 回显生效值（R3-2：该回显的不回显，调用方只能猜服务端到底用了多少）
    if isinstance(out, dict):
        out["effective_limit"] = lim
    return out


def _t_telemetry(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    """v1.5.0：token/结果遥测 + 错误类别分布。参数：days(int 可选，默认 30)。"""
    days = _positive_int(args.get("days"), "days", 30)
    out = svc.get_telemetry(store, days=days)
    if isinstance(out, dict):
        out["days"] = days  # 回显的是**生效**窗口，不是调用方传来的原值
    return out


def _t_deploy(store: GraphStore, args: dict[str, Any], current: dict[str, Any] | None = None) -> dict[str, Any]:
    """【admin】发起部署（v1.13.3，autoflow af_deploy 照搬）：写更新标记给宿主脚本。

    与 WebUI 升级按钮**同一枚** marker（`af_api.submit_update_request` 唯一实现，格式不抄第二份）；
    ref 白名单 master | vX.Y.Z tag、进行中防重 409 语义与 HTTP 面完全同源。
    部署本身由宿主 cron 拉起（compose build 约 30-35 分钟），本工具只提交请求——
    提交后用 `af_deploy_status` 轮询进度。
    """
    from .af_api import submit_update_request, update_marker_path
    from autoforge import __version__ as app_version

    ref = (args.get("ref") or "master").strip() or "master"
    requested_by = (current or {}).get("subject") or "mcp"
    ok, message = submit_update_request(store.root, ref, requested_by, app_version)
    if not ok:
        return {"ok": False, "code": ADM_ERR_PAYLOAD_INVALID, "error": message}
    return {
        "ok": True,
        "message": message,
        "marker": update_marker_path(store.root),
        "expected_delay_sec": 60,
    }


def _t_deploy_status(store: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    """【admin】部署进度（v1.13.3）：marker 存在性 + 最近一次结果（ok/to_tag/changelog）。

    pending=true 表示宿主脚本还没消化标记；result 为 null 表示尚无历史结果。
    current_version 供对端比对（部署完成后它应跳到新版本号）。
    """
    from .af_api import update_marker_path, update_result_path

    marker = update_marker_path(store.root)
    result_path = update_result_path(store.root)
    pending = os.path.isfile(marker)
    result: dict[str, Any] | None = None
    requested: dict[str, Any] | None = None
    if os.path.isfile(marker):
        try:
            with open(marker, encoding="utf-8") as f:
                requested = json.load(f)
        except (OSError, ValueError):
            requested = None
    if os.path.isfile(result_path):
        try:
            with open(result_path, encoding="utf-8") as f:
                result = json.load(f)
        except (OSError, ValueError):
            result = None
    return {
        "ok": True,
        "pending": pending,
        "requested": requested,
        "result": result,
        "current_version": SERVER_VERSION,
    }


#: 需要注入当前令牌主体（`current`）的工具：用于归档归属 / 所有权隔离（v1.3.0）
#: ＋ 部署请求的 requested_by 归属（v1.13.3 af_deploy）
#: AF-504 归属读面收口（2026-10-30）：by_tag/conf/diff/export/quarantine 五枚入列
#: AF-701 服务层界线钉（2026-10-31）：af_set_tags 入列（透传 subject + token_identity）
def _t_grant(store: GraphStore, args: dict[str, Any],
             current: dict[str, Any] | None = None) -> dict[str, Any]:
    """执行授权（grant）面的唯一 MCP 入口：一个工具 + `action` 分派。

    为什么不拆成五个工具：签发/撤销/续期/列表/留痕是同一份契约的五个动作，
    拆成五个工具等于把"参数语义"抄五份（本仓 `check_tool_names` 抓过的正是第二份名单那一族）。
    范围与档位判定一概不在这里——真源只有 `af_grant`，本函数只做参数解包。
    """
    action = str(args.get("action") or "").strip().lower()
    caller = str((current or {}).get("subject") or "")
    owner = _owner_face(current)
    if action == "issue":
        return svc.grant_issue(
            store, agent=str(args.get("agent") or ""),
            auth_code=str(args.get("auth_code") or ""),
            rooms=[str(x) for x in (args.get("rooms") or [])],
            device_scope=args.get("device_scope"),
            adapters=[str(x) for x in (args.get("adapters") or [])],
            action_risk=str(args.get("action_risk") or "L1"),
            ttl_days=args.get("ttl_days"),
            caller=caller, caller_is_owner=owner,
        )
    if action == "list":
        return svc.grant_list(store, caller=caller, caller_is_owner=owner,
                              agent=str(args.get("agent") or ""))
    if action == "revoke":
        return svc.grant_revoke(
            store, grant_id=str(args.get("grant_id") or ""),
            auth_code=str(args.get("auth_code") or ""),
            reason=str(args.get("reason") or ""),
            caller=caller, caller_is_owner=owner,
        )
    if action == "renew":
        return svc.grant_renew(
            store, grant_id=str(args.get("grant_id") or ""),
            auth_code=str(args.get("auth_code") or ""),
            ttl_days=args.get("ttl_days"),
            caller=caller, caller_is_owner=owner,
        )
    if action == "receipts":
        return svc.grant_receipts(store, caller=caller, caller_is_owner=owner,
                                  limit=args.get("limit"))
    raise svc.ServiceError(
        "af_grant 的 action 只能是 issue/list/revoke/renew/receipts，"
        f"收到 {action!r}（补参数，不是服务故障）",
        status=400,
    )


def _t_order(store: GraphStore, args: dict[str, Any],
             current: dict[str, Any] | None = None) -> dict[str, Any]:
    """【任务】TaskOrder 面：create/list/cancel/receipts 一个工具四个动作。

    ⛔ 这里不做任何授权/范围判定——真源在 `svc.order_*`（入册期逐动作过 grant，
    执行期每步再过一次）。本函数只解包参数。
    """
    action = str(args.get("action") or "").strip().lower()
    caller = str((current or {}).get("subject") or "")
    owner = _owner_face(current)
    if action == "create":
        steps = args.get("steps")
        if not isinstance(steps, list):
            raise svc.ServiceError("af_order create 需要 steps(list)：每步 {adapter,action,params}", 400)
        return svc.order_create(
            store, steps=[dict(s) for s in steps if isinstance(s, dict)],
            agent=str(args.get("agent") or ""),
            output=args.get("output") if isinstance(args.get("output"), dict) else None,
            grant_id=str(args.get("grant_id") or ""),
            at=args.get("at"), delay_s=args.get("delay_s"),
            caller=caller, caller_is_owner=owner,
        )
    if action == "list":
        return svc.order_list(store, caller=caller, caller_is_owner=owner)
    if action == "cancel":
        return svc.order_cancel(
            store, order_id=str(args.get("order_id") or ""),
            caller=caller, caller_is_owner=owner,
            reason=str(args.get("reason") or ""),
        )
    if action == "receipts":
        return svc.order_receipts(store, caller=caller, caller_is_owner=owner,
                                  limit=args.get("limit"))
    raise svc.ServiceError(
        "af_order 的 action 只能是 create/list/cancel/receipts，"
        f"收到 {action!r}（补参数，不是服务故障）", 400,
    )


def _t_scene(store: GraphStore, args: dict[str, Any],
             current: dict[str, Any] | None = None) -> dict[str, Any]:
    """【场景·v1.29】场景对象面：save/list/get/delete/run 一个工具五个动作。

    一句话触发走 `run` 的 `phrase`（主词/别名**精确**匹配，匹配不上即 404——⛔ 模糊猜一个执行）。
    授权真源仍在 `svc.scene_*`（每步独立过 `af_grant`），这里只解包参数；**唯一例外**是
    `run` 的**档位门**（AF-790）：run 会经 `_scene_live_executor` 做真机下发
    （`HAAdapter(dry_run=False)`），所以它必须与 `af_live_run` 同档——**要 `live` 权限**，
    `write` 只够 save/list/get/delete。修前整工具挂 `write`，于是一枚 write 令牌就能真机写。
    """
    action = str(args.get("action") or "").strip().lower()
    caller = str((current or {}).get("subject") or "")
    owner = _owner_face(current)
    token_identity = current is not None
    if action == "save":
        scene_ir = args.get("scene")
        if not isinstance(scene_ir, dict):
            raise svc.ServiceError("af_scene save 需要 scene(object)：SceneDef IR 全文", 400)
        return svc.scene_def_save(
            store, scene_ir, caller=caller, caller_is_owner=owner,
            token_identity=token_identity, replace=bool(args.get("replace")),
        )
    if action == "list":
        return svc.scene_def_list(store, caller=caller, caller_is_owner=owner,
                                  token_identity=token_identity)
    if action == "get":
        return {"scene": svc.scene_def_get(
            store, str(args.get("scene_id") or ""), caller=caller, caller_is_owner=owner,
            token_identity=token_identity)}
    if action == "delete":
        return svc.scene_def_delete(
            store, str(args.get("scene_id") or ""), caller=caller, caller_is_owner=owner,
            token_identity=token_identity)
    if action == "run":
        # AF-790（元宝 SCN-01）：`run` 走 `_scene_live_executor`＝`HAAdapter(dry_run=False)`，
        # 与 `af_live_run` 是同一档真机下发 ⇒ 必须同样要 `live` 权限。⛔ 别把 save/list/get/delete
        # 一起收紧：它们只动 `.scenes/` 里的定义，write 档足够（卡面明令维持）。
        # `current is None` 是「没有任何令牌身份」的本地原型档（`_guard` 的同一条逃生舱：
        # 只有显式 `AUTOFORGE_MCP_ALLOW_NO_TOKEN=1` 才走得到），此处不另判——
        # 令牌已配置却没带令牌时 `_build_current` 给的是空 scope 身份，照样在这里被拒。
        if current is not None and "live" not in (current.get("scopes") or []):
            raise svc.ServiceError(
                "af_scene run 会经 _scene_live_executor 做**真机下发**，与 af_live_run 同档："
                f"本工具需要 live 权限（当前令牌 scopes={current.get('scopes')}）。"
                "save/list/get/delete 仍只要求 write（AF-790／元宝 SCN-01）",
                403,
            )
        return svc.scene_run(
            store, scene_id=str(args.get("scene_id") or ""), phrase=str(args.get("phrase") or ""),
            agent=str(args.get("agent") or ""), caller=caller, caller_is_owner=owner,
            token_identity=token_identity, grant_id=str(args.get("grant_id") or ""),
        )
    raise svc.ServiceError(
        "af_scene 的 action 只能是 save/list/get/delete/run，"
        f"收到 {action!r}（补参数，不是服务故障）", 400,
    )


_TOOLS_WITH_CONTEXT = frozenset({
    _t_delete_graph, _t_list_graphs, _t_get_graph,_t_whoami, _t_save, _t_import, _t_enable, _t_deploy,
    _t_by_tag, _t_conf, _t_diff, _t_export, _t_quarantine, _t_set_tags, _t_live, _t_grant,
    _t_get_entity_state, _t_order, _t_list_entities, _t_scene,
    # AF-834（2026-11-24）：历史查询与 `af_get_entity_state` 同族——读面免 grant 但要留痕，
    # 主体必须递到服务层，否则 `record_query` 的 caller 落空、台账答不出"谁看过这段历史"。
    _t_get_entity_history,
    # AF-808（2026-11-17）：af_apply 通道此前不在册 ⇒ 拿不到 current ⇒ 入队
    # submitted_by 落成工具名、AF-734 的自己撤回对自己永久 403（见 `_t_apply` docstring）。
    _t_apply,
    # AF×MA 工具面出口·批0（2026-11-27）：登记在册让签名与主体传递面同形。ma 适配器是
    # 纯只读委托（无归属面、无留痕面），主体不参与判定，⛔ 不另造第二份主体链。
    _t_ma_query})


# ─────────────────────────────────────────────────────────────────────
# 工具注册表：name / description（agent 看）/ inputSchema / 实现 / scope
# ─────────────────────────────────────────────────────────────────────


TOOLS: list[tuple[str, str, dict[str, Any], Callable, str | None]] = [
    (
        "af_draft",
        "【黄金路径第1步】传意图 JSON，自动生成 IR 并返回 ref。实体写中文名/别名，服务端自动解析。参数：intent(object 必填)、session_id(str 可选)：同一用户 compose 请求内多次调用传相同 id，用于 v2.3 决策门统计多意图会话占比。",
        {
            "type": "object",
            "properties": {
                "intent": {
                    "type": "object",
                    "description": "意图 JSON（各字段必须是对象，写错形状返回 DraftError+fix 不是崩溃）：{name, when:{entity,to}, if:{and/or/not/比较/一元谓词}, do:[{action,target,params}]}；action 用裸 domain.service（如 climate.set_hvac_mode）或中文名（开灯/开空调），带 ha./ha: 前缀会被归一剥除",
                },
                "session_id": {
                    "type": "string",
                    "description": "同一用户 compose 请求内多次调用传相同 id（v2.3 决策门多意图占比统计）",
                },
            },
            "required": ["intent"],
        },
        _t_draft,
        None,
    ),
    (
        "af_apply",
        "【黄金路径第2步】用 ref 一次走完 校验→仿真→入队。参数：ref(str 必填)、stage(str 可选: check/simulate/dry_run/save，默认 save)。dry_run=只校验+仿真、不消费首演码、不入队（DB 侧「拟→验→批→部署」的「验」）。",
        {
            "type": "object",
            "properties": {
                "ref": {"type": "string", "description": "af_draft 返回的 ref"},
                "stage": {"type": "string", "description": "check/simulate/dry_run/save，默认 save"},
            },
            "required": ["ref"],
        },
        _t_apply,
        "write",
    ),
    (
        "af_test_submit",
        "【测试通道】批量提交测试自动化：draft → build → simulate → 自动 approve → 落盘测试区（/data/test/，与正式环境完全隔离）。参数：intents(array 必填，意图JSON列表)、batch_id(str 可选)。返回测试报告摘要。",
        {
            "type": "object",
            "properties": {
                "intents": {"type": "array", "description": "意图 JSON 列表，每个元素如 {name, mode, when, do}"},
                "batch_id": {"type": "string", "description": "批次 ID（可选，默认自动生成）"}
            },
            "required": ["intents"],
        },
        _t_test_submit,
        "write",
    ),
    (
        "af_test_report",
        "【测试通道】获取测试报告。参数：batch_id(str 必填)。返回完整测试报告（通过率、失败原因、每题详情）。",
        {
            "type": "object",
            "properties": {
                "batch_id": {"type": "string", "description": "批次 ID"}
            },
            "required": ["batch_id"],
        },
        _t_test_report,
        None,
    ),
    (
        "af_test_clear",
        "【测试通道】清空测试区（服务端定的那个 test_root，Agent 递不进路径）。无参数。删除前过形状守卫：目标等于或包住正式存储根时拒判并如实回 ok=False，不会连带删掉正式归档。",
        {"type": "object", "properties": {}},
        _t_test_clear,
        "write",
    ),
    (
        "af_health",
        "服务健康自检：返回版本、契约版本、里程碑、联动状态、写闸真值。无参数。"
        "⚠️ 判'现在能不能写'只读 `write_gate`（open/blocked/no_lease）；`readonly` 是 v1.x"
        "遗留身份声明、不反映运行期闸态（体验者 AF-010 就是被这两枚键绊住的）。",
        {"type": "object", "properties": {}},
        _t_health,
        None,
    ),
    (
        "af_request_pair",
        "【配对·第1步】agent 发起配对请求：后端生成 8 位单次短时效配对码，经 SSE 推送到"
        "用户 ForgeSight 弹窗。码只显示给用户，agent 不拿码，等用户口述后调 af_pair 兑换。"
        "参数：agent_name_hint(str 可选，agent 自报名称)。返回 {ok,expires_at}。",
        {
            "type": "object",
            "properties": {
                "agent_name_hint": {"type": "string", "description": "agent 自报名称（显示在用户弹窗）"}
            },
        },
        _t_request_pair,
        "write",
    ),
    (
        "af_pair",
        "【配对·第2步】用用户口述的 8 位配对码兑换运行时签发的 Bearer 令牌。"
        "参数：code(str 必填)、agent_name(str 可选，默认用请求时的 hint)。"
        "返回 {ok,token,subject}；token 作为 Bearer 调用 AutoForge API。",
        {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "用户在 ForgeSight 弹窗显示的 8 位配对码"},
                "agent_name": {"type": "string", "description": "agent 名称（可选）"},
            },
            "required": ["code"],
        },
        _t_pair,
        "write",
    ),
    (
        "af_refresh_catalog",
        "拉取 HA 全屋设备目录进本地缓存（**首次连上 HA 后、设备大幅增减后调一次**）。"
        "之后 af_resolve_entity / af_list_entities 只读缓存、毫秒返回，日常写 IR 无需重复调。"
        "参数：full(bool 可选，默认 true=全量替换；false=增量合并)、domain(str 可选)、area(str 可选)。"
        "返回 {ok,added,changed,removed,total,freshness}；失败返回 ok=false + error。",
        {
            "type": "object",
            "properties": {
                "full": {"type": "boolean", "description": "true=全量替换（默认）｜false=增量合并"},
                "domain": {"type": "string", "description": "可选：只刷新某域（light/switch/…）"},
                "area": {"type": "string", "description": "可选：只刷新某房间"},
            },
        },
        _t_refresh_catalog,
        None,
    ),
    (
        "af_resolve_entity",
        "【设备名→entity_id 唯一正路】把自然语言设备名（如「书房吊灯」「显示器挂灯」）解析成所有沾边候选 "
        "entity_id。**写 IR 之前必须先调用**，拿到真实 entity_id 后只许用返回里的 ID，禁止凭记忆编造。"
        "不过滤域：同一设备名可能对应 light/switch/cover 多个实体，全部返回由你按 domain+friendly_name 判断。"
        "每个候选返回 {entity_id, friendly_name, domain, area, state, possible_states, services, high_risk, "
        "matched_by, confidence}；possible_states 直接告诉你它能切到哪些状态（含 unavailable/unknown）。"
        "参数：name(str 必填)、area(str 可选，中文房间词，找不到自动放宽全局)、domain(str 可选)、top_n(int 可选，默认 8)。",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "自然语言设备名，如「书房吊灯」"},
                "area": {"type": "string", "description": "房间（中文，可选，是提示不是硬约束）"},
                "domain": {"type": "string", "description": "可选：限定域（一般不要传，让它多返回候选）"},
                "top_n": {"type": "integer", "description": "最多返回几个候选，默认 8"},
            },
            "required": ["name"],
        },
        _t_resolve_entity,
        None,
    ),
    (
        "af_remember_entity",
        "【写】v1.6.0 决策智能：把「设备名 → entity_id」的**人工/agent 选择沉淀**为精确别名映射"
        "（写 `{root}/.catalog/aliases.json`），下次 `af_resolve_entity` 同名查询**直中**（high 置信），"
        "不再每轮重排/误选。**用在你从候选里选定之后**。参数：name(str 必填，用户说的设备名)、"
        "entity_id(str 必填，必须已在本机目录中)。需 write 权限。返回 {ok,alias,entity_id,total}。",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "自然语言设备名（用户原话），如「书房电脑」"},
                "entity_id": {"type": "string", "description": "真实 entity_id（先用 af_resolve_entity 取）"},
            },
            "required": ["name", "entity_id"],
        },
        _t_remember_entity,
        "write",
    ),
    (
        "af_list_entities",
        "全屋实体目录·过滤浏览（读本地缓存，不触真实 HA）。与 af_resolve_entity 互补："
        "本工具用于「按条件浏览」，如「书房有哪些 light？」「全屋 cover 各在什么状态？」。"
        "**强制分页**（默认 50/页，上限 200），并透明回报 matched_count/returned/truncated/next_offset，"
        "杜绝静默截断。参数：domain/area/keyword(均可选)、limit(int 可选，默认 50)、offset(int 可选)。",
        {
            "type": "object",
            "properties": {
                "domain": {"type": "string", "description": "按域过滤（light/switch/cover/climate/…）"},
                "area": {"type": "string", "description": "按房间过滤（中文）"},
                "keyword": {"type": "string", "description": "模糊匹配 entity_id / 中文名 / 区域"},
                "limit": {"type": "integer", "description": "每页条数，默认 50，上限 200"},
                "offset": {"type": "integer", "description": "分页偏移，默认 0"},
            },
        },
        _t_list_entities,
        None,
    ),
    (
        "af_get_entity_state",
        "查某实体**当前**状态（省去为「查当前状态」专门搭一个节点）。先实时读 HA，"
        "失败自动回退目录缓存并标注 source=catalog_cache（可能非最新）。"
        "参数：entity_id(str 必填，先用 af_resolve_entity 取真实 ID，勿凭记忆编造)。"
        "返回 {ok, entity_id, source, state, domain, friendly_name, possible_states}。",
        {
            "type": "object",
            "properties": {"entity_id": {"type": "string", "description": "真实 entity_id，如 light.study_main"}},
            "required": ["entity_id"],
        },
        _t_get_entity_state,
        None,
    ),
    (
        "af_get_entity_history",
        "【AF-834】按**时间窗**查某实体的状态历史与累计开启时长（数据源＝HA recorder，只读）。"
        "回答「这个设备昨晚/这段时间开了多久」这类问题——af_get_entity_state 只给当前态，答不了。"
        "⛔ 不要拿设备自带的「每日开机时间／累计运行时长」传感器充当窗口时长（那是累计口径、单位不一定一致）。"
        "时间窗口径写死：**左闭右开 [start, end)**；带时区偏移按原值，**不带偏移按家庭墙钟**解释并回执标注；"
        "只给日期按当日 00:00；跨度上限 31 天。"
        "读数：durations_by_state（每个状态各占多少秒，最硬的一份）＋duration.active_seconds"
        "（默认口径＝状态 ∉ 关/不可用/未知，可用 active_states 显式指定；口径随回执带出）＋"
        "coverage（窗口两端是否被数据覆盖，⛔ 缺数据不报成完整）。"
        "fail-closed：实体不存在／名字歧义／窗口非法／窗口内无数据／recorder 不可用 都返回 "
        "ok=false ＋ error.code=E_HISTORY_* ＋ fix，**不返回近似值、不静默给 0**。"
        "参数：entity_id（推荐，先 af_resolve_entity 取）或 name（中文名）＋ start/end（ISO 8601 必填）"
        "＋ aggregate（states/duration/both，默认 both）＋ active_states（可选，什么状态算「开」）"
        "＋ area（name 解析时的房间提示）。",
        {
            "type": "object",
            "properties": {
                "entity_id": {
                    "type": "string",
                    "description": "真实 entity_id，如 climate.bedroom。与 name 二选一（entity_id 优先）",
                },
                "name": {
                    "type": "string",
                    "description": "中文设备名（如「卧室空调」），走 af_resolve_entity 同一套解析；歧义会报错并给候选",
                },
                "area": {"type": "string", "description": "可选：name 解析的房间提示（中文）"},
                "start": {
                    "type": "string",
                    "description": "窗口起点，ISO 8601，如 2026-11-23T20:00:00+08:00（只给日期＝当日 00:00）",
                },
                "end": {
                    "type": "string",
                    "description": "窗口终点（不含），ISO 8601，如 2026-11-24T07:00:00+08:00",
                },
                "aggregate": {
                    "type": "string",
                    "enum": ["states", "duration", "both"],
                    "description": "聚合口径：states（状态片段序列）／duration（时长）／both（默认）",
                },
                "active_states": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：哪些状态算「开启」（如 [\"cool\",\"heat\"]）。不传＝默认口径"
                    "（非 off/closed/locked/idle 等、且非 unavailable/unknown）",
                },
            },
            "required": ["start", "end"],
            "anyOf": [{"required": ["entity_id"]}, {"required": ["name"]}],
        },
        _t_get_entity_history,
        "read",
    ),
    (
        "af_ma_query",
        "【AF×MA 取数】向 memory-agent（MA）取**只读**读数：自动化上下文／自动化机会／成员习惯，"
        "分析模板类取数（模板列表／导出洞察／按模板跑分析），"
        "数据面读数（数据覆盖 get_data_coverage／数据质量 get_data_quality／行为预测 "
        "get_behavior_prediction／候选规则 list_candidate_rules／规则召回审计 audit_rule_recall／"
        "设备用量 get_device_usage／成员名册 list_members）。"
        "**只读**——写向（报告自动化结果）不经此工具，走 IR 的 `do` + 授权闸。"
        "参数：action(str 必填，只读动作逐字：route_question/list_analysis_templates/"
        "export_insight/run_analysis_template/get_automation_context/"
        "get_automation_opportunities/get_member_habits/get_data_coverage/get_data_quality/"
        "get_behavior_prediction/list_candidate_rules/audit_rule_recall/"
        "get_device_usage/list_members)、"
        "params(object 可选，键名必须与该 action 的入参名单逐字一致，名单外的键拒收)、"
        "entity_id(str 可选，把 entities[] 里那一枚实体的标量挑到 data.entity，不转给 MA)。"
        "返回与适配器同形：{success, data, error}。",
        {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "只读动作名（逐字）：route_question / list_analysis_templates / "
                                   "export_insight / run_analysis_template / get_automation_context / "
                                   "get_automation_opportunities / get_member_habits / "
                                   "get_data_coverage / get_data_quality / get_behavior_prediction / "
                                   "list_candidate_rules / audit_rule_recall / "
                                   "get_device_usage / list_members",
                },
                "params": {
                    "type": "object",
                    "description": "该 action 的入参对象；键名必须与该 action 的入参名单逐字一致，名单外的键拒收",
                },
                "entity_id": {
                    "type": "string",
                    "description": "可选：把 entities[] 里那一枚实体的标量挑到 data.entity（AF 侧专用，不转给 MA）",
                },
            },
            "required": ["action"],
        },
        _t_ma_query,
        "read",
    ),
    (
        "af_catalog",
        "设备目录摘要（**刻意不 dump 全量实体**，防数千实体撑爆上下文）：按域统计 + 区域列表 + freshness。"
        "需要明细请用 af_list_entities 按过滤分页取。无参数。",
        {"type": "object", "properties": {}},
        _t_catalog,
        None,
    ),
    (
        "af_build",
        "第一道闸：校验自动化 IR（JSON 或 {'automations':[...]}）。返回 ok/errors/warnings/diagnostics/nl（自然语言渲染）。"
        "agent 写完后必须先 build 过安全闸再 sim。参数：ir(dict 必填)，known_entities(list[str] 可选，实体白名单)。",
        {
            "type": "object",
            "properties": {
                "ir": {"type": "object", "description": "JSON IR（单条自动化 dict 或 {'automations':[...]}）"},
                "known_entities": {"type": "array", "items": {"type": "string"}, "description": "可选实体白名单"},
            },
            "required": ["ir"],
        },
        _t_build,
        None,
    ),
    (
        "af_compile_spec",
        "把 AutoForge 文本语法（AF-Spec）编译成 IR（等价 JSON，同一份真相）。参数：text(str，"
        "别名 spec/prompt，三者其一必填)。"
        "返回 ok/ir/nl/diagnostics；失败返回 ok=false + error。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "AF-Spec 文本"},
                # 后两条是 `text` 的历史别名（`_t_compile` 按 text→spec→prompt 取第一个非空）。
                # 未声明却可读＝"看起来不可用、实际可用"，安全审计 fp-authcode-bruteforce 加重情节 3
                # 点名的正是这一族：既然实现吃它，就在 schema 里写清它是别名，而不是让调用方猜。
                "spec": {"type": "string", "description": "text 的别名"},
                "prompt": {"type": "string", "description": "text 的别名"},
            },
            "anyOf": [{"required": ["text"]}, {"required": ["spec"]}, {"required": ["prompt"]}],
        },
        _t_compile,
        None,
    ),
    (
        "af_simulate",
        "第二道闸：在内存 FakeHA 上回放自动化，验证逻辑。参数：ir(dict 必填)，"
        "seed(dict 可选：实体初始状态)，events(list[dict] 可选：[{'entity_id','state'} | {'advance_s':秒}])。",
        {
            "type": "object",
            "properties": {
                "ir": {"type": "object"},
                "seed": {"type": "object", "description": "实体初始状态 {entity_id: state}"},
                "events": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "事件序列：{'entity_id','state'} 推送状态并触发；{'advance_s':N} 推进虚拟时钟",
                },
            },
            "required": ["ir"],
        },
        _t_simulate,
        None,
    ),
    (
        "af_list_graphs",
        "列出已归档的自动化（最新版本、模式、自动化 id、标签）。无参数。",
        {"type": "object", "properties": {}},
        _t_list_graphs,
        None,
    ),
    (
        "af_quarantine",
        "【读】隔离区清单（.deleted/ 下可人工恢复的归档）。无参数。"
        "普通 agent 只看自己名下被隔离的（hidden_count 报缺口）；owner 面看全量。",
        {"type": "object", "properties": {}},
        _t_quarantine,
        "read",
    ),
    (
        "af_delete_graph",
        "【写】删除归档：移入隔离区 .deleted/（可人工恢复，⛔ 不是物理删）。"
        "参数：name(str 必填)，note(str 可选)。归属规则：普通 agent 只能删自己写的；"
        "别人的看不到也删不掉；owner 面可删全部。不需要授权码（删除让能力变少，不往真机加动作）。",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "归档名"},
                "note": {"type": "string", "description": "为什么删（进回执，便于事后追查）"},
            },
            "required": ["name"],
        },
        _t_delete_graph,
        "write",
    ),
    (
        "af_get_graph",
        "获取某归档的指定版本图（默认最新）：含 ir/nl/diagnostics。参数：name(str 必填)，version(int 可选)。",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "version": {"type": "integer", "description": "省略则取最新版本"},
            },
            "required": ["name"],
        },
        _t_get_graph,
        None,
    ),
    (
        "af_graphs_by_tag",
        "按标签筛选归档。参数：tag(str 必填)。",
        {"type": "object", "properties": {"tag": {"type": "string"}}, "required": ["tag"]},
        _t_by_tag,
        None,
    ),
    (
        "af_conf",
        "查看某归档（或 '_all'）的置信度分级（G4 MA）。参数：name(str 必填)。",
        {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
        _t_conf,
        None,
    ),
    (
        "af_set_tags",
        "【写】设置某归档的标签（覆盖式）。参数：name(str 必填)，tags(list[str] 必填)。需 write 权限。",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["name", "tags"],
        },
        _t_set_tags,
        "write",
    ),
    (
        "af_enable_by_tag",
        "【写】批量启停某标签下所有自动化（翻转 enabled 并保存新版本）。参数：tag(str 必填)，enabled(bool 必填)，"
        "auth_code(str：**启用必填**，禁用不需要)，allow_bulk(bool 可选，确认批量、绕过爆炸半径护栏)。需 write 权限。",
        {
            "type": "object",
            "properties": {
                "tag": {"type": "string"},
                "enabled": {"type": "boolean"},
                "auth_code": {"type": "string", "pattern": "^[0-9]{6,8}$",
                              "description": "授权码：enabled=true（启用）必填；enabled=false（禁用）不需要（裁定 R4-3）"},
                "allow_bulk": {
                    "type": "boolean",
                    "description": "true=确认这是一次批量操作，绕过爆炸半径护栏（默认 false）",
                },
            },
            "required": ["tag", "enabled"],
        },
        _t_enable,
        "write",
    ),
    (
        "af_export_store",
        # AF-819（出资人 2026-11-20 拍板「无身份拒绝导出」）：scope None→"read"——
        # 旧档 scope=None 走 _guard 的公开面直通（:101-111），无令牌也能全量导出整库
        # （owner 面=全量；其他令牌=自己名下份额；未带令牌默认拒绝）。
        "导出 store 为可携带 bundle（含 tags + 校验和）。owner 面令牌=全量；其他令牌=自己名下份额"
        "（hidden_count 报缺口）；未带令牌默认拒绝（AF-819）。返回 bundle（可直接 import 回）。无参数。",
        {"type": "object", "properties": {}},
        _t_export,
        "read",
    ),
    (
        "af_import_store",
        "【写】导入 bundle。参数：bundle(dict 必填)，strategy(str 可选 skip|overwrite|rename)，"
        "allow_bulk(bool 可选，确认批量、绕过爆炸半径护栏)。需 write 权限。"
        "返回 {imported,skipped,renamed,errors}。",
        {
            "type": "object",
            "properties": {
                "bundle": {"type": "object", "description": "af_export_store 返回的 bundle"},
                "strategy": {"type": "string", "enum": ["skip", "overwrite", "rename"]},
                "allow_bulk": {
                    "type": "boolean",
                    "description": "true=确认这是一次批量导入，绕过爆炸半径护栏（默认 false）",
                },
            },
            "required": ["bundle"],
        },
        _t_import,
        "write",
    ),
    (
        "af_save",
        "【写】把 IR 归档为新版本（**先过第一道闸**：未通过静态扫描则拒绝）。参数：name(str 必填)、"
        "ir(dict 必填)、note(str 可选，版本备注)、tags(list[str] 可选，覆盖式标签)、"
        "expect_version(int 可选，乐观锁，不匹配报冲突)、auth_code(str 可选，部署授权码——8 位纯数字，"
        "长期码可重复使用（不撤销一直可用），短期码一次性；连续 10 次错误该码锁定 5 分钟)、"
        "allow_bulk(bool 可选，确认批量、绕过爆炸半径护栏)。"
        "需 write 权限。返回 {ok,name,version,tags,warnings}。",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "归档名（同名多版本自增）"},
                "ir": {"type": "object", "description": "JSON IR（单条自动化 dict 或 {'automations':[...]}）"},
                "note": {"type": "string", "description": "版本备注"},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "标签（覆盖式）"},
                "expect_version": {"type": "integer", "description": "乐观锁：期望的当前最新版本"},
                "auth_code": {"type": "string", "pattern": "^[0-9]{6,8}$",
                              "description": "部署授权码（用户在 WebUI 生成）；8 位纯数字；长期码可重复使用"
                                             "（不撤销一直可用），短期码一次性；连续 10 次错误该码锁定 5 分钟"},
                "allow_bulk": {
                    "type": "boolean",
                    "description": "true=确认这是一次批量归档，绕过爆炸半径护栏（默认 false）",
                },
            },
            "required": ["name", "ir"],
        },
        _t_save,
        "write",
    ),
    (
        "af_diff",
        "版本 diff（G6）：对比同归档两版本，返回结构化差异与可读 render。参数：name(str)，old(int)，new(int) 必填。",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "old": {"type": "integer"},
                "new": {"type": "integer"},
            },
            "required": ["name", "old", "new"],
        },
        _t_diff,
        None,
    ),
    (
        "af_live_run",
        "【live】真机下发（四重闸：服务端开关+令牌、confirm、白名单、**授权码**）。参数：ir(dict 必填)，"
        "live_allow(list[str] 必填：可写白名单)，events(list 可选)，confirm(bool 必填，必须显式 true)，"
        "undo(bool 可选：记录动作前快照并返回 undo_deploy_id，供事后 /api/undo 撤销——与 REST /api/live/run 同源；"
        "缺省 false 不记录不谎报)，auth_code(str 缺码即拒)，"
        "grant_id(str 可选：执行授权通道，与 auth_code **互斥**——长期码换来的授权在签发时已计次，"
        "日常执行只带 grant_id)，grant_confirm(str 可选：越界时回执给的 ticket，单次放行)。需 live 权限。"
        "**单写者租约**：生产 serve 持单写者租约时本工具必然 503（READONLY_DEGRADED）——"
        "这是**设计**口径、不是故障（同一 store 根上写面只许一个写者，裁定 20261004 §一 1 A）；"
        "真机下发请走 HTTP 面。",
        {
            "type": "object",
            "properties": {
                "ir": {"type": "object"},
                "live_allow": {"type": "array", "items": {"type": "string"}, "description": "允许写入的实体白名单"},
                "events": {"type": "array", "items": {"type": "object"}},
                "confirm": {"type": "boolean", "description": "必须显式 true 才允许下发"},
                "undo": {"type": "boolean", "description": "true 记录动作前快照并返回 undo_deploy_id（与 REST 同源）"},
                "auth_code": {"type": "string", "pattern": "^[0-9]{6,8}$",
                              "description": "授权码（缺码即拒）：真机下发与 af_save 部署同级（裁定 R4-3）"},
                "grant_id": {"type": "string", "pattern": "^g-[0-9a-f]{12}$",
                             "description": "执行授权 id（与 auth_code 互斥；before 用 af_grant action=issue 签发）"},
                "grant_confirm": {"type": "string",
                                  "description": "越界放行票 ticket（来自 GRANT_CONFIRM_REQUIRED 回执，单次有效）"},
            },
            "required": ["ir", "live_allow", "confirm"],
        },
        _t_live,
        "live",
    ),
    (
        "af_grant",
        "【执行授权·v1.29】对话操控面的授权地基（DCD 20261111 六问全甲）：码管部署、grant 管执行。"
        "参数：action(必填，issue/list/revoke/renew/receipts)。"
        "issue：agent(str 必填)＋rooms(list，区域名或 \"all\")＋device_scope(object {include,exclude})＋"
        "adapters(list，如 [\"ma\"]；含 ma＝覆盖 MA 取数面，房间范围复用 rooms；缺省只覆盖 HA 执行面)＋"
        "action_risk(str，L0/L1/L2，缺省 L1；L3 与 lock/valve/water_heater/alarm_control_panel 一律拒签)＋"
        "ttl_days(number 缺省 90)＋auth_code(str，**只认长期码**；owner 令牌可免)；"
        "list：看自己名下（owner 全量）；revoke：grant_id＋auth_code（撤销立即生效）；"
        "renew：grant_id＋ttl_days；receipts：签发/撤销/执行/查询的同形留痕。"
        "越界不放行也不扩权：执行时回执给 ticket，用户确认后带 grant_confirm 重发一次。"
        "⛔ 老 grant（无 adapters 字段）对 MA 动作一律硬拒（GRANT_ADAPTER_EXCLUDED）；"
        "要 MA 面请重签 adapters:[\"ma\"]。",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["issue", "list", "revoke", "renew", "receipts"],
                           "description": "要执行的动作"},
                "agent": {"type": "string", "description": "被授权 agent（issue 必填；list 可选作收窄）"},
                "rooms": {"type": "array", "items": {"type": "string"},
                          "description": "可执行区域名（\"all\"＝全屋）；实体经设备归属校验"},
                "device_scope": {"type": "object",
                                 "description": "设备白名单＋排除清单：{include: [...], exclude: [...]}"},
                "adapters": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "额外执行面白名单；含 \"ma\"＝覆盖 MA 取数面（房间范围复用 rooms）。"
                                   "缺省只覆盖 HA 执行面",
                },
                "action_risk": {"type": "string", "enum": ["L0", "L1", "L2"],
                                "description": "动作档上限（缺省 L1）；L3 与四类高危域一律禁入"},
                "ttl_days": {"type": "number", "description": "有效期天数（缺省 90，上限 730）"},
                "grant_id": {"type": "string", "description": "目标 grant（revoke/renew 必填）"},
                "reason": {"type": "string", "description": "撤销原因（可选，进留痕）"},
                "limit": {"type": "integer", "description": "receipts 条数（缺省 20，上限 100）"},
                "auth_code": {"type": "string", "pattern": "^[0-9]{6,8}$",
                              "description": "长期授权码（短期码不能授执行权；owner 令牌可免）"},
            },
            "required": ["action"],
        },
        _t_grant,
        "write",
    ),
    (
        "af_order",
        "【任务·v1.29】一次性任务单（DCD 20261111 Q5 甲：TaskOrder 落 AF）：到点按序执行、完成即销、"
        "留痕进审计。**一次性**语义——⛔ 没有 every/repeat/cron（要重复请写自动化，Q6 判例）。"
        "参数：action(必填 create/list/cancel/receipts)；"
        "create：steps(list 必填，每步 {adapter,action,params})＋grant_id(必填：每步过执行授权)"
        "＋at(epoch 秒) 或 delay_s(相对延时) 二选一＋output({channels,[tts|bark|mimo],room,device,text,kind})"
        "＋agent(缺省取当前主体)；list：活动池；cancel：order_id＋reason；receipts：终态留痕（含已销单）。"
        "查询型任务 output 必须有一条已接线通道（bark 现读未接线）。"
        "output.device（别名 device_id）＝点名哪台设备出声（如「凯文知识小课堂」），空＝不点名；"
        "⛔ 设备是否存在由 DB 判（DEVICE_UNRESOLVED/DEVICE_AMBIGUOUS），AF 只原样过线缆，"
        "回执里 device_passthrough 未收到 DB 回执前恒为 pending。"
        "⛔ 一单只准一条播报通道：steps 里含设备原生朗读（notify.*／tts.*）时，output.channels "
        "不许再含 tts（DB 合成），否则同一句话会播两遍（拒单码 TASK_ORDER_DOUBLE_SPEAK_CHANNEL，"
        "修法：二选一——删掉朗读步只留 output.text，或把 channels 里的 tts 去掉）。",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create", "list", "cancel", "receipts"],
                           "description": "要执行的动作"},
                "steps": {"type": "array", "items": {"type": "object"},
                          "description": "有序动作序列：每步 {adapter, action, params}"},
                "grant_id": {"type": "string", "description": "执行授权 id（任务逐动作过它放行）"},
                "at": {"type": "number", "description": "绝对时间点（epoch 秒）"},
                "delay_s": {"type": "number", "description": "相对延时（秒）；与 at 二选一"},
                "output": {"type": "object",
                           "description": "{channels:[tts|bark|mimo], room, device(别名 device_id，空=不点名), "
                                          "text, kind:control|query}"},
                "agent": {"type": "string", "description": "执行主体（缺省＝当前令牌主体）"},
                "order_id": {"type": "string", "description": "取消时的目标单号"},
                "reason": {"type": "string", "description": "取消原因（进留痕）"},
                "limit": {"type": "integer", "description": "receipts 条数（缺省 20，上限 100）"},
            },
            "required": ["action"],
        },
        _t_order,
        "write",
    ),
    (
        "af_scene",
        "【场景·v1.29】场景对象（SceneDef）：「预设的批量设备动作清单」，一句话触发、每步独立过 grant。"
        "参数：action(必填 save/list/get/delete/run)；"
        "save：scene(object 必填＝SceneDef IR 全文 {kind:\"scene_def\",scene_id,name,aliases,version,"
        "owner,condition,steps,created_via})＋replace(bool，改已存在的定义要显式 true，⛔ 静默覆盖)；"
        "list：自己名下（owner 全量；非 owner 面附 hidden_count）；get：scene_id；"
        "delete：scene_id（移入 .scenes/deleted/，⛔ 物理删）；"
        "run：scene_id 或 phrase(一句话主词/别名精确匹配)＋grant_id(必填：每步过执行授权)"
        "＋agent(缺省取当前主体)。匹配不上即 404 澄清，⛔ 模糊猜一个执行；"
        "**run 需 live 权限**（它会经 _scene_live_executor 真机下发，与 af_live_run 同档）；"
        "**run 还需单写者租约**：生产 serve 持租约时本动作必然 503（READONLY_DEGRADED），"
        "真机下发请走 HTTP 面；save/list/get/delete 只要 write。"
        "档位不落 IR（执行期现算），L3 与四类高危域配置期即拒。",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "enum": ["save", "list", "get", "delete", "run"],
                           "description": "要执行的动作"},
                "scene": {"type": "object",
                          "description": "SceneDef IR 全文（save 必填）"},
                "scene_id": {"type": "string", "description": "目标场景 id"},
                "phrase": {"type": "string",
                           "description": "一句话触发词（主词或别名，精确匹配；run 用）"},
                "replace": {"type": "boolean",
                            "description": "改已存在的定义必须显式 true（⛔ 静默覆盖）"},
                "grant_id": {"type": "string",
                             "description": "执行授权 id（run 必填：每步独立过 grant）"},
                "agent": {"type": "string", "description": "执行主体（缺省＝当前令牌主体）"},
            },
            "required": ["action"],
        },
        _t_scene,
        "write",
    ),
    (
        "af_whoami",
        "自检当前 MCP 会话的鉴权身份（subject/scopes）。无参数。用于排查 scope 不足导致的写工具被拒。",
        {"type": "object", "properties": {}},
        _t_whoami,
        None,
    ),
    (
        "af_guide",
        "【指引·起草前必读】返回 AF 自动化起草指引全文（两条起草路：af_draft 意图 JSON 的形状铁律"
        " + af_compile_spec 的 AF-Spec 行语法，含书房级完整示例、trigger/expr 形态、七种节点、"
        "播报插值词表、边类型、排错）。"
        "不知道 action 怎么写、条件怎么嵌套时先调本工具，⛔ 不要凭猜试语法。"
        "参数：section(str 可选，按小节名过滤，如 \"AF-Spec 语法\"/\"排错\"；不给则回全文)。无鉴权。",
        {"type": "object", "properties": {
            "section": {"type": "string", "description": "小节标题关键词，可选；未命中回全文+目录"}}},
        _t_guide,
        None,
    ),
    (
        "af_experience",
        "【v1.5.0 经验】实体共现经验摘要（**只在成功落盘后采集**，失败样本不污染）："
        "top 共现对（无向去序 `a|b`）、top 实体频次、IR 模式（kind/adapter/mode 计数）。"
        "参数：limit(int 可选，默认 10)。返回 {ok,observed,top_pairs,top_entities,patterns}。",
        {"type": "object", "properties": {"limit": {"type": "integer", "description": "各榜条数，默认 10"}}},
        _t_experience,
        None,
    ),
    (
        "af_telemetry",
        "【v1.5.0 经验】token/结果遥测（按字符/4 估算）+ 错误类别分布（四维：tool/category/ok/day）。"
        "参数：days(int 可选，默认 30)。返回 {ok,total,total_tokens,success_rate,by_tool,by_category,by_ok,by_day,knowledge}。",
        {"type": "object", "properties": {"days": {"type": "integer", "description": "统计窗口天数，默认 30"}}},
        _t_telemetry,
        None,
    ),
    (
        "af_deploy",
        "【admin】发起部署：写更新标记给宿主脚本（与 WebUI 升级按钮同一枚 marker、同一份格式）。"
        "ref 白名单 master | vX.Y.Z tag；已有进行中请求则拒。宿主 cron 约 1 分钟内拉起 compose build"
        "（30-35 分钟），提交后用 af_deploy_status 轮询。参数：ref(str 可选，默认 master；回滚传 v* tag)。"
        "需 admin 权限（AF_ACCESS_TOKENS 显式配，配对令牌永不携带）。",
        {
            "type": "object",
            "properties": {
                "ref": {"type": "string", "description": "目标 ref：master（默认）或 vX.Y.Z 版本 tag（回滚用）"},
            },
        },
        _t_deploy,
        "admin",
    ),
    (
        "af_deploy_status",
        "【admin】部署进度：pending（标记是否还在）+ requested（标记内容：ref/requested_by/version）+ "
        "result（宿主脚本最近一次结果：ok/from/to/to_tag/error/changelog）。current_version 供比对。"
        "需 admin 权限。无参数。",
        {"type": "object", "properties": {}},
        _t_deploy_status,
        "admin",
    ),
]


# ─────────────────────────────────────────────────────────────────────
# 分发（供测试直接调用，无需 stdio）
# ─────────────────────────────────────────────────────────────────────


def _undeclared_args(schema: dict[str, Any], args: Any) -> list[str]:
    """返回 `args` 里**没有**出现在 `schema.properties` 的顶层键（已排序）。"""
    props = schema.get("properties")
    if not isinstance(props, dict) or not isinstance(args, dict):
        return []
    return sorted(str(k) for k in args if k not in props)


def _failure_payload(code: str, message: str, *, sub_code: str | None = None,
                     fix: dict[str, Any] | None = None) -> dict[str, Any]:
    """失败响应体的形状（契约 §7.2 落点② + 裁定 20261007 §二 戊A）。

    戊A 授权的原话是"异常路径也是 MCP 响应体，不该例外"：此前工具**主动拒**已经带 `code`，
    而 `_guard`/`ServiceError`/未捕获异常这几条走的是散文（`"未知工具：…"`、
    `"工具执行出错：KeyError: …"`）——对端只能按人类语言猜档，`isError` 又只有一个布尔，
    分不出"请求格式错 / 没权限 / AF 自己的病"。散文照旧进 `message`（信息不丢），
    但外面必须有能被机器读的 `code`。
    """
    out: dict[str, Any] = {"ok": False, "code": code, "message": message}
    # 两级码（契约 §7.2 落点②）：顶层 `code` 是联动口径、`error.code` 是 AF 细粒度子码。
    # 子码要能被机器读，所以它进**这个唯一的形状写手**，⛔ 不在出口处手拼第二套形状
    # （test_envelope_helper_is_the_only_shape_writer 拦的就是那个）。
    if sub_code:
        out["error"] = {"code": sub_code, "message": message, "fix": fix or {}}
    return out


def dispatch(
    name: str,
    args: dict[str, Any],
    store: GraphStore,
    current: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """执行一个工具，返回 (content, is_error)。is_error=True 时 content 为错误说明。"""
    tool = next((t for t in TOOLS if t[0] == name), None)
    if tool is None:
        return [
            _text(
                json.dumps(
                    _failure_payload(
                        ADM_ERR_PAYLOAD_INVALID,
                        f"未知工具：{name!r}（可用：{', '.join(t[0] for t in TOOLS)}）",
                    ),
                    ensure_ascii=False,
                )
            )
        ], True
    _name, _desc, _schema, fn, scope = tool
    try:
        _guard(scope, current)
        unexpected = _undeclared_args(_schema, args)
        if unexpected:
            # 安全审计 fp-authcode-bruteforce 的**加重情节 3**（"schema 未声明却可用"）在 HEAD 上
            # 原样成立：`dispatch()` 只查工具名 + scope，arguments 从不与 inputSchema 对账，
            # 于是 `allow_bulk`（爆炸半径护栏绕过位）这类键在 `tools/list` 里看不见却能被调用。
            # 现在声明即契约：未声明的顶层键一律拒——`tools/list` 展示的参数集 = 实际接受参数集。
            declared = ", ".join(sorted((_schema.get("properties") or {}).keys())) or "（该工具无参数）"
            return [
                _text(
                    json.dumps(
                        _failure_payload(
                            ADM_ERR_PAYLOAD_INVALID,
                            f"参数未声明，已拒绝：{', '.join(unexpected)}｜"
                            f"{_name} 声明的参数：{declared}",
                        ),
                        ensure_ascii=False,
                    )
                )
            ], True
        # 桥接层字符串化兜底（体验者 2026-10-28）：schema 声明 object/array 的参数收到
        # 字符串 ⇒ 解一层 JSON；解不出 ⇒ 可读拒收（此前直穿到 dict(字符串) 崩成
        # ADM_ERR_INTERNAL，报错信息 "dictionary update sequence element…" 完全指不到病灶）。
        try:
            args = _normalize_args_by_schema(_schema, args, _name)
        except ValueError as exc:
            return [
                _text(
                    json.dumps(_failure_payload(ADM_ERR_PAYLOAD_INVALID, str(exc)), ensure_ascii=False)
                )
            ], True
        # AF-402（审计第三轮起挂账）：schema 里的 `pattern` 声明三处、执行零处——
        # 非数字码/位数错的码与合法码拿到同一条四因合一文案，声明成了装饰。
        # 这里按声明真执行：**auth_code 的 pattern 拒绝文案与四因合一逐字同形**
        #（格式错也是"无效"的一种，⛔ 不外传具体哪一因，那是授权码枚举面；
        # 兼容 6 位老码与 8 位新码——`_rand6` 的口径）。
        bad_pattern = _pattern_violations(_schema, args)
        if bad_pattern:
            if bad_pattern[0] == "auth_code":
                return [
                    _text(
                        json.dumps(_failure_payload(
                            ADM_ERR_AUTH_REQUIRED,
                            "授权码无效（不存在/已消耗/已过期/已锁定之一）——格式也不符合",
                        ), ensure_ascii=False)
                    )
                ], True
            return [
                _text(
                    json.dumps(_failure_payload(
                        ADM_ERR_PAYLOAD_INVALID,
                        f"参数 {bad_pattern[0]!r} 不符合声明的 pattern（值不合法）",
                    ), ensure_ascii=False)
                )
            ], True
        if fn in _TOOLS_WITH_CONTEXT:
            result = fn(store, args, current)
        else:
            result = fn(store, args)
        return [
            _text(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        ], False
    except ServiceError as exc:
        # `_guard` 的两条拒绝（无令牌身份 / 令牌缺该 scope）⇒ 对端的正确动作就是取令牌/换令牌，
        # 所以落 AUTH_REQUIRED。丙A 新增的 PAUSED 档另说（owner 策略性暂停不是鉴权问题，
        # 库里还没有那一档，等 0.3.3）。
        return [
            _text(
                json.dumps(
                    _failure_payload(
                        ADM_ERR_AUTH_REQUIRED,
                        _annotate_failure(store, name, str(exc)),
                    ),
                    ensure_ascii=False,
                )
            )
        ], True
    except svc.ServiceError as exc:
        # 服务层的拒绝**原样**回传：`_single_writer_check` 那条靠固定前缀
        # `READONLY_DEGRADED:` 让 DB 判别（裁定 20261004 §一 1 A），套上"工具执行出错："
        # 那层壳，前缀就不在文本开头了。
        # 裁定 20261007 §二 戊A 之后：前缀现在位于 `message` 这个**字符串值的开头**，
        # 不再位于整段 text 的开头——DB 侧读数口径的变化随交接单同步，不是本面偷偷改的。
        # 按 status 分派，⛔ 不再一律 ADM_ERR_INTERNAL。契约泳道 P1「同一语义四种答法」
        # 的制度原因就在这条 catch-all：404 的「不存在」与 500 的「我们坏了」共用一个码，
        # 对端无法据此决定「改参数重试」还是「报障」。
        # status>=500 保留 INTERNAL：READONLY_DEGRADED 那条 503 必须原样外传
        # （DB 侧按 message 前缀判读，裁定 20261004 §一 1 A / 20261007 §二 戊A）。
        # 裁定 20261004 §一 1 A / 20261007 §二 戊A 的既有口径优先：`READONLY_DEGRADED:`
        # 那一族必须**仍读成 INTERNAL**，且前缀留在 message 开头（DB 侧按前缀判读，
        # 判据 test_service_layer_rejection_reads_internal_and_keeps_its_prefix 钉着）。
        # `ServiceError` 的 status 缺省是 400，所以不能用 status 当唯一判据——
        # 那是把裁定要保的那条一起改掉的错误做法。
        text = str(exc)
        status = int(getattr(exc, "status", 400) or 400)
        if text.startswith(svc.READONLY_DEGRADED_PREFIX) or status >= 500:
            code = ADM_ERR_INTERNAL
        elif status == 403:
            code = ADM_ERR_AUTH_REQUIRED
        else:
            code = ADM_ERR_PAYLOAD_INVALID
        return [
            _text(
                json.dumps(
                    _failure_payload(
                        code,
                        _annotate_failure(store, name, _redact_paths(text),
                                          hint_code=type(exc).__name__),
                    ),
                    ensure_ascii=False,
                )
            )
        ], True
    except (DraftError, IRValidationError) as exc:
        # 契约泳道 B1/B7（2026-10-29）：坏输入此前经这一层塌成 `ADM_ERR_INTERNAL`
        # （"工具执行出错：IRValidationError: …"）——**拿 5xx 的壳装 4xx 的事**：
        # agent 读到 INTERNAL 的默认动作是重试或报障，正确答案是"改你传的东西"。
        # 同一个 `ge` 在 af_build 得 IR_SCHEMA_INVALID、在 af_draft 得 INTERNAL，
        # 口径分裂正是这条 catch-all 造成的。顶层按 ADM 归位，AF 子码进 error.code
        # （契约 §7.2 落点②的既有两级分工，不新发明）。
        return [
            _text(
                json.dumps(
                    _failure_payload(
                        ADM_ERR_PAYLOAD_INVALID,
                        _redact_paths(str(exc)),
                        sub_code=("IR_SCHEMA_INVALID" if isinstance(exc, IRValidationError)
                                  else str(getattr(exc, "code", None) or type(exc).__name__)),
                        fix=getattr(exc, "fix", None) or {},
                    ),
                    ensure_ascii=False,
                )
            )
        ], True
    except FileNotFoundError as exc:
        # 契约 R2-1：`af_get_graph` / `af_conf` / `af_diff` 这类只读图工具对不存在的归档
        # 直接抛 FileNotFoundError ⇒ 被 catch-all 包成 ADM_ERR_INTERNAL。"找不到"是
        # **对端可自纠**的输入问题（名字/版本写错），不是 AF 坏了；且它和 af_resolve_entity
        # 的"查不到就空结果"是同一语义，码必须一致。
        return [
            _text(
                json.dumps(
                    _failure_payload(
                        ADM_ERR_PAYLOAD_INVALID,
                        # 审计 AF-302：同函数其它出口都过了 _redact_paths，只有这一支直写
                        # str(exc)[:160]——FileNotFoundError 原文就带绝对路径。"已修"结论
                        # 在同族其它分支上不算数，这类漏网比当初没修更难发现。
                        f"没找到该归档/版本：{_redact_paths(str(exc))[:160]}",
                        sub_code="ARCHIVE_NOT_FOUND",
                        fix={"next_action": "af_list_graphs 看现有归档名与版本"},
                    ),
                    ensure_ascii=False,
                )
            )
        ], True
    except InvalidArchiveName as exc:
        # 归档名会进文件系统 ⇒ 对端可自纠的输入错误。落 INTERNAL 会让 agent 以为
        # 服务坏了、拿同一个坏名字继续重试（契约泳道 P0-2 的第二半）。
        # AF-815（墨鉴 BUG-006）：`_annotate_failure` 内部首行就把 message 落遥测/知识库
        # history（洗不掉），所以脱敏必须**在它之前**算好——同函数 1881/1950/1968 四出口
        # 都过了 `_redact_paths`，唯独这一支直接 `str(exc)`（bug 原文带绝对路径）。
        # `InvalidArchiveName.message` 已不拼原名（af_store.py 上游根因），这里再过一层
        # 保险：万一归档名残余片段被别的异常带进来，双保险都在。
        _msg = _redact_paths(str(exc))
        return [
            _text(
                json.dumps(
                    _failure_payload(
                        ADM_ERR_PAYLOAD_INVALID,
                        _annotate_failure(store, name, _msg, hint_code="InvalidArchiveName"),
                    ),
                    ensure_ascii=False,
                )
            )
        ], True
    except Exception as exc:  # 业务异常（IRValidationError/KeyError 等）转 isError
        # R-57：完整 traceback 只落服务端日志，不回传 MCP 客户端（防文件路径/行号/堆栈外泄）
        logger.exception("MCP tool %s failed", name)
        # R-57 挡住的是 traceback，**没挡住异常消息本身**：FileNotFoundError 的原文
        # 就带着 `/data/<归档名>/v1.json`（契约泳道 P0-2 实测回显）——绝对路径外发给
        # 任何持令牌的 agent 等于交代部署布局。类型名同时作归因 hint 递进去。
        msg = f"工具执行出错：{type(exc).__name__}: {_redact_paths(str(exc))}"
        return [
            _text(
                json.dumps(
                    _failure_payload(
                        ADM_ERR_INTERNAL,
                        _annotate_failure(store, name, msg, hint_code=type(exc).__name__),
                    ),
                    ensure_ascii=False,
                )
            )
        ], True


#: 只隐去**绝对**文件系统路径：Windows 盘符 + 至少一段、POSIX 绝对路径 + 至少两段。
#: ⛔ 不收单斜杠与相对片段——那是调用方**自己要看见的输入**（如它传来的
#: `../../../etc/passwd`），隐掉等于换了个看不清的错；宽正则还会把我方错误文案里的
#: 「含 `/`、反斜杠」一起吃掉。
_PATH_RE = re.compile(
    r"[A-Za-z]:[\\/]{1,2}(?:[\w.\-@+ ]+[\\/]){1,}[\w.\-@+ ]*"
    r"|(?<![\w.\-])(?:[\\/][\w.\-@+ ]{1,}){2,}"
)


def _redact_paths(text: str) -> str:
    """回执脱敏：文件系统路径 → `<路径已隐去>`。

    这不是美化：这条 message 外发给任何持令牌的 agent，还会进 af_telemetry 与知识库
    的 `history` 摘要——路径进了历史聚合就被反复回显，事后洗不掉。
    """
    s = str(text or "")
    if "/" not in s and "\\" not in s:
        return s
    return _PATH_RE.sub("<路径已隐去>", s)


def _annotate_failure(store: GraphStore, tool: str, message: str,
                      *, hint_code: str | None = None) -> str:
    """v1.5.0：异常回执附**归因 + 建议**（并落知识库/遥测）；附属容错，绝不掩盖原错误。"""
    try:
        tel = record_failure(store.root, tool=tool, message=message, hint_code=hint_code)
    except Exception:  # 遥测失败不影响错误回执本身
        return message
    if not tel.get("category") or tel["category"] == "UNKNOWN":
        return message
    tail = f"\n↳ 归因：{tel['label']}｜建议：{tel['advice']}"
    history = tel.get("history") or []
    if history:
        # v1.13.3（autoflow 经验闭环收尾）：历史不只报条数——把 ≤3 条压成一行摘要
        # （`label@时间`），agent 当场就能看到"这类失败最近发生过、何时发生过"，
        # 而不是只拿到一个数字再自己去查。老 entry 缺 label 就用 category 兜底。
        parts = [
            f"{(h.get('label') or h.get('category') or '?')[:24]}@{(h.get('ts') or '?')[:16]}"
            for h in history[:3]
        ]
        tail += f"｜历史同类 {len(history)} 条：{'；'.join(parts)}"
    return message + tail


# ─────────────────────────────────────────────────────────────────────
# stdio 协议循环（JSON-RPC 2.0）
# ─────────────────────────────────────────────────────────────────────


def _tool_def(tool: tuple) -> dict[str, Any]:
    name, desc, schema, _fn, _scope = tool
    return {"name": name, "description": desc, "inputSchema": schema}


def _respond(id_: Any, result: dict[str, Any]) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": id_, "result": result}, ensure_ascii=False)


def _error(id_: Any, code: int, message: str) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}, ensure_ascii=False)


def serve_mcp(root: str = DEFAULT_STORE_ROOT) -> None:
    """MCP stdio 服务主循环。由 `forge mcp` 或 `python -m autoforge.af_mcp` 启动。"""
    store = GraphStore(root)
    # P0-12 修复：传 revoked_path，与 af_api/af_cli 一致
    registry = TokenRegistry(
        Path(root) / ".auth" / "revoked.json",
        issued_path=Path(root) / ".auth" / "issued_tokens.json",
    )
    current = _build_current(registry)
    # v1.9.0 用户 WebUI：配对工具需要运行时令牌注册表 + 配对码存储
    globals()["_MCP_REGISTRY"] = registry
    globals()["_MCP_PAIR_STORE"] = PairCodeStore(Path(root) / ".auth" / "pair_codes.json")
    globals()["_MCP_AUTH_STORE"] = AuthCodeStore(Path(root) / ".auth" / "auth_codes.json")
    if current:
        sys.stderr.write(f"[af_mcp] 鉴权启用：subject={current.get('subject')} scopes={current.get('scopes')}\n")
    elif allow_no_token():
        sys.stderr.write("[af_mcp] 未配令牌，且 AUTOFORGE_MCP_ALLOW_NO_TOKEN=1 ⇒ 需鉴权工具全放行（原型档，显式选择）\n")
    else:
        sys.stderr.write(
            "[af_mcp] 未配令牌 ⇒ 需鉴权工具（write/live 域）默认拒绝；"
            "公开工具照常。要原型全放行请显式设 AUTOFORGE_MCP_ALLOW_NO_TOKEN=1\n"
        )
    sys.stderr.flush()

    for raw in sys.stdin:
        # ADM B-07: reject oversized input lines to prevent OOM
        if len(raw) > MAX_STDIN_LINE:
            sys.stderr.write(f'[af_mcp] input line too large: {len(raw)} bytes > {MAX_STDIN_LINE}\n')
            sys.stderr.flush()
            continue
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(req, dict):
            # AF-789（元宝第五期 MCP-03）：顶层不是 JSON 对象（JSON-RPC batch 数组／标量）⇒
            # 回 -32600 并继续。修前 `req.get` 在 list/str 上抛 AttributeError **穿出 stdio
            # 循环**，整个 server 进程死掉（后续 ping 也一起没了）。
            # ⛔ 本批**不实现真 batch**（MCP 2024-11-05 起已移除 batch；元宝那批只要求不崩），
            # 也⛔ 不静默 continue（客户端会等到超时且拿不到任何信号）。
            sys.stdout.write(
                _error(
                    None,
                    -32600,
                    f"invalid request: 顶层必须是 JSON 对象（收到 {type(req).__name__}；不支持 batch 数组）",
                )
                + "\n"
            )
            sys.stdout.flush()
            continue
        method = req.get("method")
        id_ = req.get("id")
        params = req.get("params") or {}

        # AF-789：方法分发整段包一层循环级 try——单条请求里任何异常都回 -32603，⛔ 不穿出
        # stdio 循环（穿出＝server 死、客户端只看到 EOF，且盘上什么都没有）。
        # 留一条 stderr 痕：异常类型与消息进 stderr（stdio 的 stdout 专供 JSON-RPC，
        # ⛔ 不能把 traceback 写进去，否则客户端 JSON 解析器先炸）。
        try:
            if method == "initialize":
                out = _respond(
                    id_,
                    {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    },
                )
            elif method == "tools/list":
                out = _respond(id_, {"tools": [_tool_def(t) for t in TOOLS]})
            elif method == "tools/call":
                # P0-12 修复：每次工具调用前重新加载 revoked 列表并重鉴权
                # （防止已吊销 token 在长运行 stdio 会话中继续有效）
                registry._load_revoked_file()
                current = _build_current(registry)
                content, is_error = dispatch(params.get("name", ""), params.get("arguments", {}) or {}, store, current)
                out = _respond(id_, {"content": content, "isError": is_error})
            elif method == "ping":
                out = _respond(id_, {})
            elif method is None or id_ is None:
                # 通知（如 notifications/initialized）→ 不回响应
                continue
            else:
                out = _error(id_, -32601, f"unknown method: {method}")
        except Exception as exc:  # noqa: BLE001 —— 单条请求的失败不许弄死整个 stdio 会话
            sys.stderr.write(f"[af_mcp] request failed: {type(exc).__name__}: {exc}\n")
            sys.stderr.flush()
            out = _error(id_, -32603, f"internal error: {type(exc).__name__}")
        sys.stdout.write(out + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    serve_mcp()

"""AF-841：`adapter: "af"` 的**只读取数族**（动态播报桥的数据源侧）。

## 这一族是什么

`do` 节点原来只有两类：写设备（`ha`/`tv`/`inbox`/`ma` 的报告面）。动态播报要的是
**先查一段读数、再把它念出来**——查的动作不该走 HA 写路径、不该吃执行授权、也不该
因为查不到就把整条自动化判失败。所以单独开一族 `adapter: "af"`：

- 动作白名单**闭集**：现在只有 `get_entity_history`（⛔ 不接受任意动作名）；
- 内部实现**直接复用** `af_history.query`（与 MCP 工具 `af_get_entity_history` 同一份
  实现面：同一套时窗口径、同一套 active 口径、同一套 fail-closed 审计），⛔ 不复制第二份
  取数逻辑；
- **只读**：不发任何写服务、不产生执行事件、不吃 grant（`classify_action` 落 L0）；
- **失败不炸实例**：查询失败（实体不可用／窗口非法／recorder 无数据）一律返回
  `CallResult.ok({ok: false, error: {...}})`——「查了一次、没查到」是**事实**，
  由插值层降级成 `prompt_fallback`；⛔ 不走 `on_error` 把整条问询打死。

## 回执形状

基础部分与 `af_get_entity_history` 回执**逐字同形**（`ok`/`entity_id`/`source`/`window`/
`aggregate`/`transitions`/`durations_by_state`/`duration`/`coverage`，失败时
`ok:false`＋`code`＋`error{code,message,fix}`）。另加两枚**显示层**字段（本卡新增，⛔ 不改
上面任何一键）：

- `duration.active_human`：`duration.active_seconds` 的中文渲染（「2 小时 5 分」），
  模板直接念它，⛔ 不在模板层做算术；
- `duration.total_human`：同口径的窗口总时长。

为什么加在这儿而不是 `af_history.query`：AF-834 的 MCP 回执是**契约面**（工具有消费者），
往里塞渲染字符串会让「读数」与「展示」混成一层；而 IR 模板需要一个能直接念的串。
两枚 human 字段是同一事实的渲染，秒数仍是真值（回执里在）。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Mapping

from .base import CallResult

__all__ = ["AF_READ_ACTIONS", "AfAdapter", "human_duration"]

_logger = logging.getLogger(__name__)

#: 这一族接受的**全部**动作（闭集；⛔ 不按名字前缀放行）。
AF_READ_ACTIONS: frozenset[str] = frozenset({"get_entity_history"})

#: 单次取数的传输超时（秒）。只影响这一次 HTTP，不构成 IR 语义层超时。
DEFAULT_HISTORY_TIMEOUT = 15.0

#: HA 地址缺省从环境变量读（与 `af_adapters/ha.py` 同一口径，⛔ 不硬编码内网地址）。
DEFAULT_HA_URL = (os.getenv("AUTOFORGE_HA_URL") or "").strip()

#: 时间窗的**相对日**记号（AF-841 卡面 §二：「日历日窗，运行期算昨天日期」）。
#: `start`/`end` 写这两个记号之一时，运行期按**家庭墙钟**（`af_time.load_tz()`）换算成
#: 当地 00:00 的 ISO 时间戳；左闭右开语义不变 ⇒ `@yesterday`→`@today` 正好是「昨天整天」。
#: ⛔ 不是表达式、⛔ 不是模板：只认这两个字面记号，其它值原样交给 `af_history.parse_window`
#: （沿用它的 ISO／纯日期／不带时区按家庭墙钟三条口径）。
RELATIVE_DAY_TOKENS: dict[str, int] = {"@yesterday": 1, "@today": 0}


def human_duration(seconds: Any) -> str:
    """秒 → 中文时长（「2 小时 5 分」／「45 分」／「30 秒」）。

    ⛔ 不做四舍五入到小时级（会把 59 分钟念成「1 小时」）；⛔ 不补零。
    """
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return "未知"
    if total < 0:
        total = 0
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分" if minutes else f"{hours} 小时"
    if minutes:
        return f"{minutes} 分"
    return f"{secs} 秒"


class AfAdapter:
    """AF 侧只读取数族（`do` 节点的 `adapter: "af"`）。"""

    name = "af"

    def __init__(
        self,
        *,
        dry_run: bool = True,
        base_url: str = "",
        token: str = "",
        cfg: Any | None = None,
        root: str | Path = "",
        timeout: float = DEFAULT_HISTORY_TIMEOUT,
        now: Any | None = None,
    ) -> None:
        self.dry_run = bool(dry_run)
        self.base_url = str(base_url or DEFAULT_HA_URL).rstrip("/")
        self.token = str(token or "")
        self._cfg = cfg
        self.timeout = float(timeout)
        #: 凭据根（`credentials.json` 所在目录）。**调用方必须显式给**：Runtime 用自己的
        #: store root 注入（AF-842）——⛔ 适配器层不猜 root，也不调无参 `get_config()`
        #: （那在容器里抛 `TypeError` 并被兜底吞成空令牌，v7 问询就是这么丢的昨日时长）。
        self._root = str(root or "")
        #: 令牌解析失败的留痕闸：每个适配器实例只刷一次（⛔ 每次查询都刷日志）。
        self._token_warned = False
        #: 「现在」的来源（`@yesterday`／`@today` 换算用）。⛔ 不直接读墙钟：注入之后
        #: 判据可复现（同一时刻永远同一窗口），与全仓"时间必须可测"同一条纪律。
        self._now = now
        #: 意图清单（dry_run 时记「本会查什么」）——与 ha/http/ma 同形，环形封顶（32 条）。
        #: 为什么走就地豁免而不是 `BOUNDED_CACHES`：它没有诚实的 TTL 腿——dry_run 记的就是
        #: 「本会查什么」，到点自行过期等于把一次"没打算查"悄悄藏起来（与 `ha.intents` 同理由）。
        #: 封顶腿由 `tests/unit/test_af841_ask_interp_gate_20261205.py::test_t10e_dry_run_intent_ring_is_capped` 钉住。
        self.intents: list[tuple[str, dict[str, Any]]] = []  # bounded-cache: exempt(dry_run 意图环形清单：唯一写入口 call() 按 32 条裁头，读侧是干跑回执与测试；无 TTL 腿（到点抹掉等于把"本会查什么"藏起来），封顶腿见 test_t10e)

    # ── 调用面 ──────────────────────────────────────────────────────
    def call(self, action: str, params: Mapping[str, Any]) -> CallResult:
        name = str(action or "").strip().lower()
        if name not in AF_READ_ACTIONS:
            return CallResult.fail(
                f"af 适配器不认的动作 {action!r}（只读族允许：{sorted(AF_READ_ACTIONS)}）",
                action=name,
                allowed=sorted(AF_READ_ACTIONS),
            )
        fields = dict(params or {})
        if self.dry_run:
            if len(self.intents) >= 32:
                del self.intents[0]
            self.intents.append((name, fields))
            # dry-run 不碰外部数据源：给一份**显式**的干跑回执（⛔ 伪造读数）。
            return CallResult.ok({
                "ok": False,
                "dry_run": True,
                "error": {
                    "code": "E_AF_DRYRUN",
                    "message": "dry-run：af 只读取数族不联网（真实运行才会查 recorder）",
                },
                "action": name,
                "params": fields,
            })
        return self._get_entity_history(fields)

    def _get_entity_history(self, fields: Mapping[str, Any]) -> CallResult:
        """`get_entity_history`：校验入参 → 交给 `af_history.query` → 渲染显示层。"""
        entity_id = str(fields.get("entity_id") or "").strip()
        if not entity_id:
            return CallResult.ok({
                "ok": False,
                "error": {
                    "code": "E_AF_ENTITY_REQUIRED",
                    "message": "get_entity_history 需要 entity_id（IR 里写死或用实体解析产物）",
                },
            })
        if not self._resolve_base_url():
            return CallResult.ok({
                "ok": False,
                "error": {
                    "code": "E_AF_HA_URL_MISSING",
                    "message": "未配置 HA 地址（AUTOFORGE_HA_URL），取数面不可用",
                },
            })
        try:
            payload = self._query(
                entity_id=entity_id,
                start=self._resolve_day_token(fields.get("start")),
                end=self._resolve_day_token(fields.get("end")),
                aggregate=fields.get("aggregate"),
                active_states=fields.get("active_states"),
            )
        except Exception as exc:  # noqa: BLE001 —— 取数失败＝事实，⛔ 不许炸实例
            return CallResult.ok(self._failure_payload(exc))
        return CallResult.ok(_with_human_durations(payload))

    def _query(self, **kwargs: Any) -> dict[str, Any]:
        """唯一出网点（测试在这里打桩；⛔ 不在别处再开一条 HTTP）。"""
        from .. import af_history

        return af_history.query(
            ha_url=self._resolve_base_url(),
            ha_token=self._resolve_token(),
            timeout=self.timeout,
            **kwargs,
        )

    def _resolve_base_url(self) -> str:
        """HA 地址：构造参数优先，其次**现读**环境变量（⛔ 只在 import 时读一次）。"""
        return str(self.base_url or os.getenv("AUTOFORGE_HA_URL") or "").strip().rstrip("/")

    def _resolve_day_token(self, value: Any) -> Any:
        """`@yesterday`／`@today` → 当地 00:00 的 ISO 串；其它值原样返回。

        「昨天」按**家庭墙钟**算（`af_time.load_tz()`，与全仓时区口径一致）——⛔ 不用
        UTC 日期：凌晨 0–8 点跑这条自动化时，UTC 的"昨天"已经落后一天。
        """
        text = str(value or "").strip().lower()
        if text not in RELATIVE_DAY_TOKENS:
            return value
        from datetime import datetime, time, timedelta

        from ..af_time import load_tz

        tz = load_tz()
        now = self._now() if callable(self._now) else datetime.now(tz)
        today = now.astimezone(tz).date()
        day = today - timedelta(days=RELATIVE_DAY_TOKENS[text])
        return datetime.combine(day, time.min, tzinfo=tz).isoformat()

    def _resolve_token(self) -> str:
        """HA 长期令牌：构造参数 → 注入的 `cfg` → 按**显式 root** 现读配置。

        AF-842：这里原来有一手 `get_config()` **无参**兜底——`af_config.get_config(root)`
        的 `root` 是必填位置参数，容器内必抛 `TypeError`，又被宽 `except` 吞成 `cfg=None`
        ⇒ 空令牌 ⇒ d0 回执 `E_HISTORY_SOURCE_UNAUTHORIZED` ⇒ v7 插值降级（问询没有昨日时长）。
        修法不是"再包一层 try"，而是**把根显式交进来**：Runtime 用 store root 注入 `cfg`，
        兜底路径也必须带 `self._root`；两处都取不到就**具名留痕**（`AF_TOKEN_RESOLVE_FAILED`），
        ⛔ 静默空串。留痕每实例只刷一次（⛔ 每次查询都刷）。
        """
        if self.token:
            return self.token

        cfg = self._cfg
        if cfg is None and self._root:
            try:
                from ..af_config import get_config

                cfg = get_config(self._root)
            except Exception as exc:  # noqa: BLE001 —— 失败要具名留痕，⛔ 吞成空串
                self._warn_token_once("cfg_unavailable", f"root={self._root!r} err={exc!r}")
                return ""
        if cfg is None:
            self._warn_token_once(
                "no_root", "未注入 cfg 且没有 root（调用方未传凭据根）——请检查 Runtime 装配"
            )
            return ""

        try:
            token = str(cfg.get_ha_token() or "")
        except Exception as exc:  # noqa: BLE001 —— 同上：读不出要留痕
            self._warn_token_once("read_failed", f"root={self._root!r} err={exc!r}")
            return ""
        if not token:
            self._warn_token_once(
                "empty", f"root={self._root!r} —— 凭据里没有 ha_token（查询会 401 并按事实降级）"
            )
        return token

    def _warn_token_once(self, reason: str, detail: str = "") -> None:
        """令牌解析失败留痕（具名码 `AF_TOKEN_RESOLVE_FAILED`；每实例一次）。⛔ 不打令牌值。"""
        if self._token_warned:
            return
        self._token_warned = True
        _logger.warning("AF_TOKEN_RESOLVE_FAILED reason=%s %s", reason, detail)

    @staticmethod
    def _failure_payload(exc: Exception) -> dict[str, Any]:
        """把取数异常转成**与 MCP 回执同形**的失败载荷（⛔ 抛穿）。"""
        payload = getattr(exc, "payload", None)
        body: Any = None
        if callable(payload):
            try:
                body = payload()
            except (TypeError, ValueError, KeyError, AttributeError):
                # 异常自己的回执序列化坏了 ⇒ 落到下面的通用档（⛔ 用宽 except 吞，
                # 那会让"回执序列化失败"与"没有结构化回执"两种成因不可分）。
                body = None
        if isinstance(body, dict) and body.get("ok") is False:
            return body
        code = str(getattr(exc, "code", "") or type(exc).__name__)
        _logger.warning("AF_HISTORY_QUERY_FAILED 取数失败（按事实降级） code=%s err=%r", code, exc)
        return {
            "ok": False,
            "code": code,
            "error": {"code": code, "message": str(exc)[:300]},
        }


def _with_human_durations(payload: Mapping[str, Any]) -> dict[str, Any]:
    """给回执补两枚显示层时长（⛔ 不改任何既有键；失败回执原样返回）。"""
    body = dict(payload or {})
    if body.get("ok") is not True:
        return body
    duration = body.get("duration")
    if not isinstance(duration, Mapping):
        return body
    enriched = dict(duration)
    enriched["active_human"] = human_duration(enriched.get("active_seconds"))
    enriched["total_human"] = human_duration(enriched.get("total_seconds"))
    body["duration"] = enriched
    return body
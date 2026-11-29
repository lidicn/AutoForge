"""Home Assistant 适配器（生产用）。

**G1 默认 `dry_run=True`**——只记录下发意图，不写真机。
真实下发需要同时满足：
    1. 构造时显式 `dry_run=False`
    2. 注入 `transport`（真正调用 HA REST/WebSocket 的可调用对象）

仿真场景不用这个适配器：`af_vhass.bridge.HassAdapter` 直接绑定到 `hass` 实例，
与它实现同一个 `Adapter` 协议。

`HATransport` 是**真机接线**（`forge run --live`）用的 REST 客户端：
- 下发：`POST {base_url}/api/services/{domain}/{service}`（Bearer 鉴权）
- 读状态：`GET {base_url}/api/states` + `GET /api/states/{entity_id}`

边界（KICKOFF §4.6）：传输层（连接/鉴权/套接超时）归适配器，语义层（重试/退避/降级）归 IR。
本模块**只做单次下发**，不含 retry/fallback。

⚠️ 2026-11-08 修订（AF-742；PM 卡「三件并 v1.28.2」明确授权）：唯一例外是**瞬态设备拒绝**——
设备在过渡态直接拒收本次写入（`code=-706010002` 类，见 `TRANSIENT_DEVICE_ERROR_MARKERS`），
状态**没有被改变**，退避后重发**同一动作、同一参数**属于传输层重发，不是语义降级
（不换动作、不改边、不 fallback）。默认 2 次、指数退避 3s／6s；⛔ 其余失败（鉴权/参数非法/
实体不存在）一次都不重试。IR 侧语义不变，图上看不到这层。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Iterable, Mapping

from ..af_state import Snapshot, StateProvider, UnknownEntity
from ..af_config import Config, get_config
from .base import AdapterError, CallResult, FaultQueue

__all__ = ["HAAdapter", "HATransport", "HAStateProvider"]

#: transport(action, params) -> CallResult
Transport = Callable[[str, Mapping[str, Any]], CallResult]

# ── AF-742（2026-11-08）：瞬态设备错误的退避重试 ───────────────────────────
#: 现场铁证：米家在「模式写入/开机后约 1 秒」的过渡态会拒收 `target-temperature`——
#: HA 侧 `custom_components/xiaomi_home/climate.py:168 async_set_temperature` 抛
#: `RuntimeError: 执行错误, 未知错误, code=-706010002, …, target-temperature`。
#: 这类拒绝是**瞬态**的：设备压根没接受写入（状态没变），退避后重发是等价重试，
#: ⛔ 不改变 IR 语义、⛔ 不改边选择；稳态下同一 IR 会成功（当晚对照样本即如此）。
#: ⛔ 只认下面这组瞬时标记：鉴权失败、参数非法、实体不存在等**一次都不重试**（AF-756 追加「执行超时」——xiaomi_home 组件抛的设备侧超时／HA 500，与网络套接超时不是同一类；⛔ 本行保持单行，`docs/可观测性清单.md` 三枚锚点钉在下面各站行号上）。
TRANSIENT_DEVICE_ERROR_MARKERS: tuple[str, ...] = ("-706010002", "执行超时")
#: 最多重试次数（不含第一次调用）与退避基数（秒，指数退避：3s、6s）。
TRANSIENT_RETRY_MAX = 2
TRANSIENT_RETRY_BASE_DELAY_S = 3.0

#: 可替换的睡眠钩子（单测 monkeypatch 它，⛔ 不真睡）。
_sleep: Callable[[float], None] = time.sleep


def is_transient_device_error(error: str | None) -> bool:
    """错误文本是否属于「瞬态设备拒绝」（值得退避重发）。"""
    text = error or ""
    return any(marker in text for marker in TRANSIENT_DEVICE_ERROR_MARKERS)


# R-39：不再硬编码内网 HA 地址；从环境变量 AUTOFORGE_HA_URL 读。
# 未配置时为空，构造 HATransport/HAStateProvider 会明确报错。
DEFAULT_HA_URL = (os.getenv("AUTOFORGE_HA_URL") or "").strip()

#: domain/service 合法字符（P0-11：防止路径注入）
_HA_DOMAIN_RE = re.compile(r"^[a-z0-9_]+$")

#: dry_run 意图环的条数上限（稳定性审计 BUG-01 同类：常驻服务里只写不读的日志必须自己封顶）
INTENTS_MAX = 200


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁用重定向（P0-11：防止 HA 令牌随 3xx 外泄到外部主机）。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # 返回 None = 不跟随重定向


_no_redirect_opener = urllib.request.build_opener(_NoRedirectHandler)


class HATransport:
    """HA REST 客户端（真实下发）。实现 `Transport` 协议（可调用）。

    - `base_url`：HA 地址（缺省读环境变量 `AUTOFORGE_HA_URL`）
    - `token`：长期访问令牌（Bearer）
    - `timeout`：**传输层**套接超时（秒），保留它是为了单进程不永久挂死
    """

    def __init__(
        self,
        base_url: str = DEFAULT_HA_URL,
        token: str = "",
        timeout: float = 10.0,
        opener: Callable[..., Any] | None = None,
        cfg: "Config | None" = None,
    ):
        self.base_url = (base_url or DEFAULT_HA_URL).rstrip("/")
        if not self.base_url:
            raise RuntimeError(
                "HA_URL 未配置：请设置环境变量 AUTOFORGE_HA_URL 或显式传 base_url"
            )
        self._cfg = cfg
        self._revision = cfg.connection_revision if cfg is not None else -1
        # 凭据热重载（§2.9）：有 cfg 时 token 以 cfg 为准，call/get_state 比对代数刷新
        self.token = cfg.get_ha_token() if cfg is not None else token
        self.timeout = float(timeout)
        self._opener = opener or _no_redirect_opener.open
        # AF63：上一次 all_states() 的失败原因；None=成功。出参型留痕——失败与"HA 真空"
        # 都是空 dict，光看返回值区分不了"HA 整个连不上"和"HA 真的没实体"。
        self.last_states_error: str | None = None

    def _refresh_if_stale(self) -> None:
        """凭据热重载（§2.9）：connection_revision 变化即丢弃旧 token，从 cfg 取最新。"""
        if self._cfg is not None and self._revision != self._cfg.connection_revision:
            self.token = self._cfg.get_ha_token()
            self._revision = self._cfg.connection_revision

    # ── Transport 协议 ────────────────────────────────────────────────
    def __call__(self, action: str, params: Mapping[str, Any]) -> CallResult:
        return self.call(action, params)

    def call(self, action: str, params: Mapping[str, Any]) -> CallResult:
        """下发 `domain.service`；**仅对瞬态设备拒绝**做退避重试（见模块头 2026-11-08 修订）。

        `attempts`＝本次调用额外重发的次数（0＝一次成功）。只有全部尝试失败时才把最后一次
        的 `CallResult` 交回上层 ⇒ 上层（executor）照旧只写一条 `action_failed`，
        ⛔ 不会把"重试 2 次"写成三次失败动作。
        """
        result = self._call_once(action, params)
        attempts = 0
        while (
            not result.success
            and attempts < TRANSIENT_RETRY_MAX
            and is_transient_device_error(result.error)
        ):
            attempts += 1
            delay = TRANSIENT_RETRY_BASE_DELAY_S * (2 ** (attempts - 1))
            _sleep(delay)
            result = self._call_once(action, params)
        if attempts:
            # 单一站点、单一码：attempts/ok 一起报，运维一眼看出「重试过、最后成没成」。
            logging.getLogger(__name__).warning(
                "HA_TRANSIENT_RETRY 瞬态设备错误已重试（attempts=%d ok=%s action=%s error=%s）",
                attempts,
                result.success,
                action,
                (result.error or "")[:160],
            )
        return result

    def _call_once(self, action: str, params: Mapping[str, Any]) -> CallResult:
        """单次下发：`domain.service` → `POST /api/services/{domain}/{service}`。"""
        self._refresh_if_stale()
        domain, _, service = action.partition(".")
        if not domain or not service:
            return CallResult.fail(f"非法动作（应为 domain.service）：{action!r}", action=action)
        # P0-11：domain/service 字符校验，防止路径注入
        if not _HA_DOMAIN_RE.match(domain) or not _HA_DOMAIN_RE.match(service):
            return CallResult.fail(f"非法 domain/service（含非法字符）：{action!r}", action=action)
        url = f"{self.base_url}/api/services/{domain}/{service}"
        payload = json.dumps(dict(params or {})).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with self._opener(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                status = int(getattr(resp, "status", 200) or 200)
        except urllib.error.HTTPError as exc:  # 4xx/5xx（含 401 鉴权失败）
            detail = ""
            try:
                detail = exc.read().decode("utf-8")[:200]
            except Exception:  # pragma: no cover - 读取错误响应体失败
                detail = str(exc)
            return CallResult.fail(f"HA 返回 {exc.code}：{detail}", action=action, params=dict(params))
        except Exception as exc:  # 连接/套接超时等传输层异常
            return CallResult.fail(f"HA 下发失败（{action}）：{exc}", action=action, params=dict(params))
        if status >= 400:
            return CallResult.fail(f"HA 返回 {status}：{raw[:200]}", action=action, params=dict(params))
        try:
            data: Any = json.loads(raw) if raw else []
        except ValueError:
            data = {"raw": raw}
        return CallResult.ok({"action": action, "result": data})

    def get_state(self, entity_id: str) -> str | None:
        """读取单个实体状态；失败返回 None（不抛）。"""
        self._refresh_if_stale()
        url = f"{self.base_url}/api/states/{entity_id}"
        req = urllib.request.Request(
            url, method="GET", headers={"Authorization": f"Bearer {self.token}"}
        )
        try:
            with self._opener(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except Exception:
            return None
        state = payload.get("state") if isinstance(payload, Mapping) else None
        return str(state) if state is not None else None

    def all_states(self) -> dict[str, tuple[str, dict[str, Any]]]:
        """拉取全量状态：`{entity_id: (state, attributes)}`；失败返回空 dict。

        AF63：失败不再是零留痕的空 dict——失败时 `logger.warning` + 把原因写进
        `self.last_states_error`（成功时置 None）。否则"HA 整个连不上"与"HA 真空"
        都是空 dict，上层 `HAStateProvider.snapshot` 对每个实体抛 UnknownEntity，
        被记成 ENTITY_DRIFT（实体漂移），诊断方向相反。
        """
        self._refresh_if_stale()
        url = f"{self.base_url}/api/states"
        req = urllib.request.Request(
            url, method="GET", headers={"Authorization": f"Bearer {self.token}"}
        )
        try:
            with self._opener(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "HA_STATES_FETCH_FAILED HA /api/states 拉取失败（按空快照返回，区别于 HA 真空）：%r", exc
            )
            self.last_states_error = f"{type(exc).__name__}: {exc}"
            return {}
        self.last_states_error = None
        out: dict[str, tuple[str, dict[str, Any]]] = {}
        if isinstance(payload, list):
            for item in payload:
                if isinstance(item, Mapping) and "entity_id" in item:
                    out[str(item["entity_id"])] = (
                        str(item.get("state", "")),
                        dict(item.get("attributes") or {}),
                    )
        return out


    def list_services(self, timeout: float = 5.0) -> dict[str, list[str]]:
        """拉 HA 服务注册表：`GET /api/services` ⇒ `{domain: [services…]}`（AF-835）。

        这是 HA **运行时**真源——notify 域实际注册的是 `send_message`/`notify` 等服务，
        实体名尾巴（`notify.<实体名>`）不是服务名。失败（HA 不可达/HTTP 错/JSON 坏）向上抛，
        **调用方决定 fail 方向**：live_run 的派发前校验对「注册表拉不到」fail-open
        （校验器坏了不该把 HA 变成全拒；注册表里查无此服务才是拒派）。
        出站形状与既有 GET 站点一致：走 `self._opener`（`_no_redirect_opener`，
        挂 `_NoRedirectHandler` 重定向守卫，Bearer 只发给配置里那台 HA）。
        """
        self._refresh_if_stale()
        req = urllib.request.Request(
            f"{self.base_url}/api/services",
            method="GET",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with self._opener(req, timeout=float(timeout)) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        out: dict[str, list[str]] = {}
        if isinstance(payload, list):
            for item in payload:
                if isinstance(item, Mapping) and item.get("domain"):
                    out[str(item["domain"])] = sorted(
                        str(s) for s in (item.get("services") or {})
                    )
        return out


def ha_service_advice(action: str, registry: Mapping[str, Any]) -> str:
    """AF-835 拒派文案：服务不存在＋该域现读可用服务＋notify 域的 send_message 形状建议。

    判据钉的是这句字样：报错含「服务不存在」与「建议 notify.send_message」。
    notify 域专项建议来自本卡实锤：`play_text` 是书房小爱**实体名**（`notify.…_x08a_
    play_text_a_5_1`）的尾巴字样，黑盒据实体名臆造了服务名；真实可用面（HA 录库
    324 次成功调用）＝`notify.send_message`，payload 带 `message`＋`entity_id` **数组**。
    """
    action = str(action or "").strip()
    domain = action.split(".", 1)[0] if "." in action else action
    known = registry.get(domain) if isinstance(registry, Mapping) else None
    known_list = sorted(str(s) for s in known) if known else []
    text = f"服务不存在：{action}（HA /api/services 注册表无此 domain.service）。"
    if known_list:
        text += f"{domain} 域当前注册的服务：{known_list}。"
    if domain == "notify":
        text += (
            "建议 notify.send_message：payload 用 {\"message\": \"<文本>\", "
            "\"entity_id\": [\"notify.<实体名>\", …]}——entity_id 是**数组**；"
            "notify.<实体名尾巴> 是实体名不是服务名（黑盒臆造高发面，AF-835）。"
        )
    return text


class HAStateProvider:
    """HA 状态源（REST，生产用）。

    每次 `snapshot()` 拉取所需实体的**当前**状态，返回只读快照。
    未知实体抛 `UnknownEntity`（fail-closed），与仿真底座同一口径
    ——见 `af_state.StateProvider` 的跨实现契约与第七轮审计。
    """

    def __init__(
        self,
        transport: HATransport | None = None,
        *,
        base_url: str = DEFAULT_HA_URL,
        token: str = "",
        timeout: float = 10.0,
        cfg: "Config | None" = None,
    ):
        self._cfg = cfg
        self.transport = transport or HATransport(
            base_url=base_url, token=token, timeout=timeout, cfg=cfg
        )

    def snapshot(self, entity_ids: Iterable[str]) -> Snapshot:
        """P1-12 同一口径：**未知实体抛 `UnknownEntity`，不静默省略**。

        第七轮审计的实锤：这一族过去是 fail-open（缺实体就从快照里省掉），而仿真底座
        `FakeHA`/`InMemoryStateProvider` 是 fail-closed（抛）。配合 `or` 用 `any()` 短路
        （`af_ir/expr.py:517`），同一条 IR 在两边结论相反：
        `or(is_on(motion), is_on(ghost))` + `ghost` 不存在 → 仿真软失效**不执行**，
        生产里 motion 命中即**执行**。用户"看到即跑的"就此失效。
        统一到 fail-closed：漂移要么两边都拦，要么两边都放，不许一半一半。
        """
        wanted = list(entity_ids)
        all_states = self.transport.all_states()
        pull_error = getattr(self.transport, "last_states_error", None)
        values: dict[str, str] = {}
        attributes: dict[str, dict[str, Any]] = {}
        for entity_id in wanted:
            if entity_id not in all_states:
                # AF63：仍 fail-closed（契约不许静默省略未知实体），但拉取失败时把
                # "HA 连不上"经 __cause__ 带进异常链——否则上层只看到 UnknownEntity，
                # 一律记成 ENTITY_DRIFT（实体漂移），把基础设施故障误判成注册表变更。
                if pull_error:
                    raise UnknownEntity(entity_id) from RuntimeError(
                        f"HA 状态拉取失败（{pull_error}）：是 HA 不可达，不是该实体漂移"
                    )
                raise UnknownEntity(entity_id)
            state, attrs = all_states[entity_id]
            values[entity_id] = state
            attributes[entity_id] = attrs
        return Snapshot(values=values, attributes=attributes)


class HAAdapter:
    name = "ha"

    def __init__(
        self,
        transport: Transport | None = None,
        dry_run: bool = True,
        on_dry_run: Callable[[str, Mapping[str, Any]], None] | None = None,
        undo_recorder: Callable[[str, Mapping[str, Any], dict[str, dict[str, Any]]], None] | None = None,
    ):
        self.transport = transport
        self.dry_run = dry_run
        self.on_dry_run = on_dry_run
        # F7：真实下发前的"动作前快照"捕获钩子（由 CLI/API 注入 UndoStore 落盘）。
        # 仅真实下发（dry_run=False）且 transport 支持 all_states 时生效。
        self.undo_recorder = undo_recorder
        self.intents: list[tuple[str, dict[str, Any]]] = []
        self.faults = FaultQueue()

    # ── 故障注入（G5，IR §9.5）：故障优先于 dry_run / transport ─────────
    def fail_next(self, error: str = "ha 注入的失败") -> None:
        self.faults.push("fail", error)

    def timeout_next(self, error: str = "ha 注入的传输层超时") -> None:
        self.faults.push("timeout", error)

    def drop_next(self, error: str = "ha 注入的消息丢包") -> None:
        self.faults.push("drop", error)

    def unavailable_next(self, error: str = "ha 注入的实体不可用") -> None:
        self.faults.push("unavailable", error)

    def call(self, action: str, params: Mapping[str, Any]) -> CallResult:
        fault = self.faults.pop()
        if fault is not None:
            kind, error = fault
            return CallResult.fail(error, fault=kind, action=action, params=dict(params))
        if self.dry_run:
            if len(self.intents) >= INTENTS_MAX:
                del self.intents[0]  # 环形封顶：常驻服务里每次下发都记一条，不裁就只增不减
            self.intents.append((action, dict(params)))
            logging.getLogger(__name__).debug("[HAAdapter.dry_run] %s %s", action, dict(params))
            if self.on_dry_run is not None:
                self.on_dry_run(action, params)
            return CallResult.ok({"dry_run": True, "action": action, "params": dict(params)})
        if self.transport is None:
            raise AdapterError("HAAdapter 未注入 transport，无法真实下发（G1 只支持 dry_run）")
        # F7：真实下发前抓取"动作前快照"交钩子落盘（fail-closed：捕获失败不影响下发）
        if self.undo_recorder is not None:
            try:
                pre = _capture_pre_snapshot(self.transport, params)
                if pre:
                    self.undo_recorder(action, params, pre)
            except Exception:  # 快照捕获异常绝不阻断真实下发
                logging.getLogger("autoforge.adapter").warning(
                    "HA_UNDO_SNAPSHOT_CAPTURE_FAILED undo 快照捕获异常（已忽略，继续下发；本次动作无回滚把手）", exc_info=True
                )
        return self.transport(action, params)


def _capture_pre_snapshot(transport: Transport, params: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """从 transport 读取目标实体动作前状态 + 属性（fail-closed）。

    依赖 transport 提供 `all_states()`（HATransport 具备）；否则返回空（不记录）。
    """
    target = params.get("entity_id")
    entities = [target] if isinstance(target, str) else list(target or [])
    if not entities:
        return {}
    all_states = getattr(transport, "all_states", None)
    if not callable(all_states):
        return {}
    try:
        states = all_states()
    except Exception:
        return {}
    if not isinstance(states, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for e in entities:
        if e in states:
            st, attrs = states[e]
            out[str(e)] = {"state": st, "attributes": attrs if isinstance(attrs, dict) else {}}
    return out

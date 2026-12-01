"""AF-839：近窗「这次状态变化到底是谁改的」留痕 —— 问询前置条件的判据源。

## 为什么需要它（2026-12-01 现场）

主卧净化器被动关掉后，`af_ask_purifier` 仍问「要打开主卧室净化器吗？」——问询不区分
「谁关的」，把主人刚用**小爱**做的决定又当成待确认项重问一遍。要修它，问询前必须能回答
一个问题：**这次 off 是 AF 自己下的，还是人（小爱／HA／米家）下的，还是设备自己停的？**

## 判据源取证（PM 卡 §一「先核现读」的现读结论，2026-12-01 21:3x）

真源候选是 HA recorder 的 `call_service` 事件与 state 行的 `context` 三键
（`/api/states` 与 `/api/stream` 的 `new_state.context` 逐字同形）。实读结论：

1. **AF 自派发在 HA 录库里没有专属标记**：AF 走 `POST /api/services/...` ＋长期令牌，
   录库落成 `call_service` ＋ `context_user_id = <令牌所属用户>`。本机只有一个真人用户
   `lidicn`（`/config/.storage/auth` 现读：owner＋两个 system_generated），而 AF 的长期令牌
   就归 `lidicn` ⇒ **`context_user_id` 分不开「AF 派发」与「人在 HA 里点的」**。
   实证：AF 自己的 `notify.send_message` 播报与人工 `switch.turn_off` 的 `user_id` 同一个值。
2. **设备侧推送（小爱／米家 App／物理按键／设备自停）** 落成 state 变化且
   `context_user_id = null`，HA 录库里**没有**对应 `call_service`。
   实证：`2026-12-01 18:33:37` 净化器 `off`（user=null），同一秒 `18:33:38`
   `sensor.xiaomi_l17a_60b3_conversation = '关闭净化器'`。
3. 也就是说：**「AF vs 非 AF」只能靠 AF 自己的派发留痕来判**，HA 只提供
   「有没有人经 HA 调用（user_id）」这一类信号；而「小爱手动关」与「设备自停」在 HA 面上
   同形（都是 user=null 的推送），唯一的分野是本机每台小爱都有的对话文本实体
   （`sensor.*_conversation`，含当次口令原文）。

## 因此本模块分三层判定（`classify`）

- `af`：本次变化与 AF 自己的派发留痕在时间窗内对得上（`note_af_dispatch`）；
- `ha_user`：state 行带 `context_user_id` ⇒ 有人/有令牌方经 HA 调用（人工或第三方自动化）；
- `voice`：`context` 为空，但窗口内有小爱对话文本命中调用方给的关键词（如「净化器」）
  ⇒ 人工（语音）；
- `device`：以上都不是 ⇒ 设备侧推送/自停。

问询前置条件 `no_external_change` 只在 `ha_user`／`voice`（合称 manual，见
`MANUAL_SOURCES`）时拦下问询；`af` 与 `device` 照常问（卡面三腿：手动关→不问、
自动/设备停→问）。⛔ 不把「设备自停」当人工——那会把卡面第二条腿判反。

## 边界

- 只存**近窗**内存记录（容量＋保留时长双上限，见 `DEFAULT_CAPACITY`/`DEFAULT_RETENTION_S`），
  ⛔ 不落盘、⛔ 不建第二套审计面：它的用途只是「问询前的一次查询」。
- ⛔ 不读 HA recorder 数据库（AF 与 HA 不在同一台机器的库里，也不该长这条依赖）：
  recorder 只作为**取证依据**写进上面的注释与交付报告，运行期判据用同形的
  `context.user_id`（SSE 事件自带）＋ AF 自己的派发留痕。
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

__all__ = [
    "AF_ATTRIBUTION_S",
    "ChangeLedger",
    "ChangeRecord",
    "DEFAULT_CAPACITY",
    "DEFAULT_RETENTION_S",
    "MANUAL_SOURCES",
    "SOURCE_AF",
    "SOURCE_DEVICE",
    "SOURCE_HA_USER",
    "SOURCE_VOICE",
    "VOICE_ENTITY_SUFFIX",
    "VOICE_WINDOW_S",
    "target_state_of",
]

#: AF 派发 → HA state 变化之间的对关联窗口（秒）。实测量级：一次 REST 调用到 SSE 回流
#: 通常 <1s，取 8s 留出 HA 重启/网络抖动余量；⛔ 不要放大到分钟级——那会把「AF 关灯」
#: 与「三分钟后人工关净化器」错配成同一次。
AF_ATTRIBUTION_S = 8.0

#: 小爱对话文本 → 设备状态变化之间的对关联窗口（秒）。实证：18:33:38 口令、18:33:37 off，
#: 相差 1s；取 10s 覆盖「先关设备、后出文本」与「先出文本、后关设备」两种顺序。
VOICE_WINDOW_S = 10.0

#: 小爱对话实体的统一后缀（`sensor.xiaomi_l17a_60b3_conversation` 一族，本机 20+ 台同后缀）。
VOICE_ENTITY_SUFFIX = "_conversation"

#: 记录容量（deque 硬上限）与保留时长（秒）。两者都只是「问询前查询」的近窗：
#: 默认 10 分钟窗口（卡面冷却期默认值）的 6 倍冗余，够查、也够小。
DEFAULT_CAPACITY = 256
DEFAULT_RETENTION_S = 3600.0

SOURCE_AF = "af"
SOURCE_HA_USER = "ha_user"
SOURCE_VOICE = "voice"
SOURCE_DEVICE = "device"

#: 「人工/外部」两档：出现即**拦下问询**（`no_external_change` 前置条件的判据）。
MANUAL_SOURCES = frozenset({SOURCE_HA_USER, SOURCE_VOICE})

#: 动作名 → 它造成的目标态（AF 自派发留痕用；只覆盖与「开关」有关的常见面）。
#: 表外动作落空串：空串＝「只记实体不记目标态」，查询侧按同实体对关联（见 `classify`）。
TARGET_STATE_BY_SERVICE: dict[str, str] = {
    "turn_on": "on",
    "turn_off": "off",
    "open": "open",
    "close": "closed",
    "set_hvac_mode": "",
}


def target_state_of(action: str) -> str:
    """`switch.turn_off` → `off`；表外动作返回空串（⛔ 不猜）。"""
    name = str(action or "").strip().lower()
    if not name:
        return ""
    service = name.rsplit(".", 1)[-1]
    return TARGET_STATE_BY_SERVICE.get(service, "")


@dataclass(frozen=True)
class ChangeRecord:
    """一次实体状态变化（近窗留痕）。"""

    entity_id: str
    state: str
    at: float            # 单调钟秒（窗口比较用）
    user_id: str = ""    # HA `context.user_id`：空＝设备侧推送
    wall_iso: str = ""   # 墙钟 ISO（只用于日志/排障，⛔ 不参与窗口计算）


@dataclass(frozen=True)
class _DispatchRecord:
    entity_id: str
    state: str
    at: float


@dataclass(frozen=True)
class _VoiceRecord:
    entity_id: str
    text: str
    at: float


class ChangeLedger:
    """近窗「谁改的」留痕＋分类（见模块 docstring）。

    线程模型：与 Runtime 同线程（`publish`/`_do` 都在同一个执行面），故不加锁；
    deque(maxlen) 保证只增不爆，读取侧一律返回不可变记录。
    """

    def __init__(
        self,
        *,
        capacity: int = DEFAULT_CAPACITY,
        retention_s: float = DEFAULT_RETENTION_S,
        clock: Any | None = None,
    ) -> None:
        self._capacity = max(1, int(capacity))
        self._retention_s = max(1.0, float(retention_s))
        self._clock = clock
        # AF-839：三条留痕全部注册进 `af_bounded_caches.BOUNDED_CACHES`
        #（cap=DEFAULT_CAPACITY、ttl=DEFAULT_RETENTION_S、trim=_prune，封顶与到期腿见
        # `tests/unit/test_af839_ask_semantics_gate_20261201.py::test_t15b_ledger_trims_without_reads`）。
        # ⛔ 不在这里就地豁免——登记与源码标记是两份口径，同一枚容器不许两份并存。
        self._changes: deque[ChangeRecord] = deque(maxlen=self._capacity)
        self._dispatches: deque[_DispatchRecord] = deque(maxlen=self._capacity)
        self._voices: deque[_VoiceRecord] = deque(maxlen=self._capacity)

    # ── 时间 ────────────────────────────────────────────────────────────
    def _now(self) -> float:
        clock = self._clock
        if clock is not None:
            try:
                return float(clock.monotonic())
            except (AttributeError, TypeError, ValueError):
                # 时钟对象形状不对（没 monotonic／返回值转不成 float）⇒ 退回系统钟。
                # ⛔ 收窄到这三种：真·意外异常照常抛（`publish` 侧有兜底告警），
                # 不在这里用宽 except 把一切吞成「时间正常」。
                return time.monotonic()
        return time.monotonic()

    def _wall_iso(self) -> str:
        clock = self._clock
        if clock is not None:
            try:
                return str(clock.now().isoformat())
            except (AttributeError, TypeError, ValueError):
                # 同上：这枚只是日志展示用的墙钟文本，读不出就空串（窗口比较只用 monotonic）。
                return ""
        return ""

    def _prune(self, now: float) -> None:
        horizon = now - self._retention_s
        for buf in (self._changes, self._dispatches, self._voices):
            while buf and buf[0].at < horizon:
                buf.popleft()

    # ── 写入面 ──────────────────────────────────────────────────────────
    def observe_event(self, event: Any) -> None:
        """喂一条总线事件：实体状态变化入 changes；小爱对话文本入 voices。

        ⛔ 只认状态事件（`event.event is None`）：自定义事件（`af/ask/...`）不是设备状态，
        混进来会把「谁改的」查成空。
        """
        entity_id = str(getattr(event, "entity_id", "") or "")
        if not entity_id:
            return
        if getattr(event, "event", None) is not None:
            return
        state = str(getattr(event, "state", "") or "")
        payload = getattr(event, "payload", None)
        if not isinstance(payload, Mapping):
            payload = {}
        now = self._now()
        self._prune(now)
        if entity_id.endswith(VOICE_ENTITY_SUFFIX):
            self._voices.append(_VoiceRecord(entity_id=entity_id, text=state, at=now))
            return
        user_id = str(payload.get("context_user_id") or "")
        self._changes.append(
            ChangeRecord(
                entity_id=entity_id,
                state=state,
                at=now,
                user_id=user_id,
                wall_iso=self._wall_iso(),
            )
        )

    def note_af_dispatch(self, entity_id: str, state: str, *, at: float | None = None) -> None:
        """AF 自己下发了一次「把 entity 置为 state」的动作（成功返回后调用）。"""
        entity_id = str(entity_id or "")
        if not entity_id:
            return
        now = self._now() if at is None else float(at)
        self._prune(now)
        self._dispatches.append(
            _DispatchRecord(entity_id=entity_id, state=str(state or ""), at=now)
        )

    # ── 查询面 ──────────────────────────────────────────────────────────
    def last_change_to(
        self, entity_id: str, state: str, *, within_s: float
    ) -> ChangeRecord | None:
        """最近一次「变成 state」的变化（窗口内；⛔ 窗口外的旧记录不算）。"""
        now = self._now()
        horizon = now - max(0.0, float(within_s))
        for record in reversed(self._changes):
            if record.entity_id != entity_id:
                continue
            if record.state != state:
                continue
            if record.at < horizon:
                return None  # 时间序递减：再往前只会更旧
            return record
        return None

    def classify(
        self,
        record: ChangeRecord,
        *,
        voice_keywords: Iterable[str] = (),
        af_window_s: float = AF_ATTRIBUTION_S,
        voice_window_s: float = VOICE_WINDOW_S,
    ) -> str:
        """给一条状态变化定性：`af` / `ha_user` / `voice` / `device`。

        顺序即优先级：AF 自己的派发留痕最先认（它同时也是「带 user_id 的 HA 调用」，
        ⛔ 不能被后两档抢走），其次 HA 用户上下文，再是小爱文本，最后才是设备侧。
        """
        for dispatch in reversed(self._dispatches):
            if dispatch.entity_id != record.entity_id:
                continue
            if dispatch.state and dispatch.state != record.state:
                continue
            if abs(dispatch.at - record.at) <= af_window_s:
                return SOURCE_AF
            break  # 同实体最近一次派发都超窗 ⇒ 更早的更不可能对得上
        if record.user_id:
            return SOURCE_HA_USER
        keywords = tuple(str(k) for k in voice_keywords if str(k).strip())
        if keywords:
            for voice in reversed(self._voices):
                if abs(voice.at - record.at) > voice_window_s:
                    break  # 时间序递减：更早的只会更远
                if any(k in voice.text for k in keywords):
                    return SOURCE_VOICE
        return SOURCE_DEVICE

    def manual_change(
        self,
        entity_id: str,
        state: str,
        *,
        within_s: float,
        voice_keywords: Iterable[str] = (),
    ) -> tuple[str, ChangeRecord] | None:
        """窗口内最近一次「变成 state」的变化若是人工/外部 ⇒ 返回 (source, record)。"""
        record = self.last_change_to(entity_id, state, within_s=within_s)
        if record is None:
            return None
        source = self.classify(record, voice_keywords=voice_keywords)
        if source in MANUAL_SOURCES:
            return source, record
        return None

    def snapshot(self) -> dict[str, Any]:
        """只读读数（排障/判据用；⛔ 不含任何令牌与口令之外的隐私字段）。"""
        now = self._now()
        self._prune(now)
        return {
            "changes": len(self._changes),
            "dispatches": len(self._dispatches),
            "voices": len(self._voices),
            "capacity": self._capacity,
            "retention_s": self._retention_s,
        }

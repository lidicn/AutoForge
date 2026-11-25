# src/autoforge/af_history.py · 按时间窗查设备历史状态／开启时长（HA recorder 数据源，只读）
"""按时间窗查实体状态历史与累计开启时长（AF-834 卡：AF 侧历史查询能力补缺）。

## 为什么需要这一层

AF 的 MCP 工具面与 IR 动作面此前**都没有**「某设备在某个时间窗内开了多久」的表达位：
`af_get_entity_state` 只给当前态；设备自带的「每日开机时间／累计运行时长」是**累计口径**
（单位还取决于设备固件），拿它冒充窗口时长是错的。本模块补的正是这条读数。

## 数据源（卡面钉死）

默认且唯一数据源＝**HA recorder**（`GET /api/history/period/<start>?filter_entity_id=…&end_time=…`）。
⛔ 不读设备自带的累计传感器（那是另一套口径，不可互换）。
MA 取数面（`get_device_usage_summary`）作为**回退口径**本笔**未接线**——理由见交付报告：
MA 适配器的 action 白名单是闭集，接一枚新 action 要动 `ma.py` 的动作表与 `KNOWN_ACTIONS`
判据面，属另一个改动面；本卡判据 5 明令「既有工具面与 KNOWN_ACTIONS 不漂」，故本笔只把
回退**显式报缺**（`E_HISTORY_SOURCE_*`＋`fallback_available: false`），由 AF-PM 决定是否另派。

## 时窗口径（写死，回执里逐项可辨）

- 语义：**左闭右开** `[start, end)`——`end` 端点那一瞬不计入。
- 入参：ISO 8601（`2026-11-23T20:00:00+08:00` 或带 `Z`）；**只给日期**按当日 00:00 解释；
  **不带时区偏移**按**家庭墙钟**（`af_time.load_tz()`，与全仓同一口径）解释，并在回执里
  标 `naive_assumed_timezone: true` —— ⛔ 不静默按机器时区算。
- 跨度上限 `HISTORY_MAX_SPAN_SECONDS`（31 天）：超限显式拒（recorder 默认 purge 10 天，
  更长窗口拿不到可信数据，宁可拒也不返回半截还标 complete）。

## 读数语义（口径可辨，⛔ 不猜）

- `durations_by_state`：**每个状态**在窗口内各占多少秒——这是最硬的一份读数，不做任何
  "开/关"猜测，调用方按自己的口径取用。
- `states`：按时间顺序的窗口内片段（`{state, from, to, seconds}`），可核对每一段。
- `duration.active_seconds`：按 `active_states` 口径累加。默认口径＝
  `state ∉ expr.OFF_STATES ∪ {unavailable, unknown, none, ""}`（"明确关"与"读不到"都不算开启）；
  调用方传了 `active_states` 就只认它，并在 `duration.active.mode="explicit"` 里写明。
- `coverage`：窗口两端是否被数据覆盖。窗口起点之前没有样本 ⇒ `baseline_known=False` ＋
  `start_gap_seconds>0`，`complete=False`——**不把缺数据的窗口报成完整读数**。

## fail-closed（卡面判据 4）

实体不存在／歧义／窗口非法／窗口内无数据／源不可用 ⇒ 结构化 `ok:false` ＋
`error.code=E_HISTORY_*` ＋ `fix`（指向真实可用的下一步）。
⛔ 不返回近似值、⛔ 不把"没数据"静默折算成 0 秒。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request

from homesdk.adm.errors import (
    ADM_ERR_AUTH_REQUIRED,
    ADM_ERR_INTERNAL,
    ADM_ERR_PAYLOAD_INVALID,
    ADM_ERR_PEER_OFFLINE,
    ADM_ERR_UPSTREAM_TIMEOUT,
)

from .af_adapters.http import guarded_open, host_of
from .af_ir.expr import OFF_STATES
from .af_time import house_tz_name, load_tz

#: 单次查询允许的最大窗口（秒）。31 天：recorder 默认 purge_keep_days=10，更长窗口拿不到
#: 可信数据；宁可显式拒，也不返回"半截还标 complete"的读数。
HISTORY_MAX_SPAN_SECONDS = 31 * 24 * 3600

#: 单次查询接受的最大状态样本数（防一条高频实体把回执撑爆）。超限即 fail-closed，
#: ⛔ 不悄悄截断后照算时长（截断后算出来的时长是错的）。
HISTORY_MAX_SAMPLES = 20000

#: 「读不到」档：既不算开启也不算关闭。默认 active 口径里单独一档，回执里报 unknown_seconds。
UNKNOWN_STATES = frozenset({"unavailable", "unknown", "none", ""})

#: 聚合口径白名单。
AGGREGATES = ("states", "duration", "both")

#: 窗口语义的机器可读描述（回执里原样带出，⛔ 只写在文档里）。
WINDOW_SEMANTICS = "[start, end) 左闭右开：end 端点不计入；片段按 recorder 的 last_changed 切分"

#: active 判定规则的机器可读描述。
DEFAULT_ACTIVE_RULE = 'state ∉ OFF_STATES ∪ {"unavailable","unknown","none",""}'

#: 本模块只走这一个数据源（回退口径未接线，见模块 docstring）。
SOURCE_HA_RECORDER = "ha_recorder"


class HistoryError(Exception):
    """历史查询的 fail-closed 错误：`code` 是 ADM 级码，`sub_code` 是 AF 细粒度子码。"""

    def __init__(self, sub_code: str, message: str, *, code: str = ADM_ERR_PAYLOAD_INVALID,
                 fix: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.sub_code = sub_code
        self.code = code
        self.message = message
        self.fix = dict(fix or {})

    def payload(self) -> dict[str, Any]:
        """转成回执（与 `af_draft` 的失败形状同族：ok/code/error.code/error.fix 四件齐）。"""
        fix = dict(self.fix)
        # 回退口径事实：MA 取数面未接线，别让调用方以为换个工具就有数。
        fix.setdefault("fallback_available", False)
        fix.setdefault(
            "fallback_note",
            "MA 取数面（get_device_usage_summary）本版未接线；HA recorder 不可用时无自动回退",
        )
        return {
            "ok": False,
            "code": self.code,
            "error": {"code": self.sub_code, "message": self.message, "fix": fix},
        }


@dataclass(frozen=True)
class Window:
    """已归一的时间窗（两端都是 aware datetime，语义左闭右开）。"""

    start: datetime
    end: datetime
    tz_name: str
    naive_assumed: bool

    @property
    def span_seconds(self) -> float:
        return (self.end - self.start).total_seconds()

    def describe(self) -> dict[str, Any]:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "semantics": WINDOW_SEMANTICS,
            "timezone": self.tz_name,
            "naive_assumed_timezone": self.naive_assumed,
            "span_seconds": int(self.span_seconds),
        }


def _parse_one(text: Any, *, field: str, tz: Any) -> tuple[datetime, bool]:
    """解析单个时间端点 → `(aware datetime, 是否按家庭墙钟假设了时区)`。"""
    raw = str(text or "").strip()
    if not raw:
        raise HistoryError(
            "E_HISTORY_WINDOW_INVALID",
            f"时间窗缺少 {field}（需要 ISO 8601，如 2026-11-23T20:00:00+08:00）",
            fix={"next_action": "af_get_entity_history", "field": field},
        )
    # 只给日期：按当日 00:00（家庭墙钟）解释——这是唯一一档"有损"入参，回执会标出来。
    try:
        if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
            day = date.fromisoformat(raw)
            return datetime(day.year, day.month, day.day, tzinfo=tz), True
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError as exc:
        raise HistoryError(
            "E_HISTORY_WINDOW_INVALID",
            f"{field} 不是合法 ISO 8601 时间：{raw!r}（{type(exc).__name__}）",
            fix={"next_action": "af_get_entity_history", "example": "2026-11-23T20:00:00+08:00"},
        ) from exc
    if moment.tzinfo is None:
        return moment.replace(tzinfo=tz), True
    return moment, False


def parse_window(start: Any, end: Any) -> Window:
    """校验并归一入参时间窗。非法一律 `HistoryError(E_HISTORY_WINDOW_INVALID…)`。

    naive（不带偏移）按**家庭墙钟**解释，并在回执里标 `naive_assumed_timezone=True`——
    与 `af_time` 全仓口径一致，⛔ 不按机器本地时区静默换算。
    """
    tz = load_tz()
    tz_name = house_tz_name()
    begin, naive_a = _parse_one(start, field="start", tz=tz)
    finish, naive_b = _parse_one(end, field="end", tz=tz)
    if finish <= begin:
        raise HistoryError(
            "E_HISTORY_WINDOW_INVALID",
            f"时间窗非法：end（{finish.isoformat()}）必须晚于 start（{begin.isoformat()}）",
            fix={"next_action": "af_get_entity_history", "hint": "交换起止或给出更晚的 end"},
        )
    window = Window(start=begin, end=finish, tz_name=tz_name, naive_assumed=naive_a or naive_b)
    if window.span_seconds > HISTORY_MAX_SPAN_SECONDS:
        raise HistoryError(
            "E_HISTORY_WINDOW_TOO_LONG",
            f"时间窗过长：{int(window.span_seconds)}s 超过上限 {HISTORY_MAX_SPAN_SECONDS}s"
            f"（{HISTORY_MAX_SPAN_SECONDS // 86400} 天）——recorder 默认只保留 10 天，"
            f"更长窗口拿不到可信数据",
            fix={"next_action": "af_get_entity_history", "max_span_days": HISTORY_MAX_SPAN_SECONDS // 86400},
        )
    return window


def normalize_aggregate(value: Any) -> str:
    """聚合口径归一（缺省 both）。"""
    text = str(value or "").strip().lower() or "both"
    if text not in AGGREGATES:
        raise HistoryError(
            "E_HISTORY_AGGREGATE_INVALID",
            f"aggregate 只能是 {'/'.join(AGGREGATES)}，收到 {text!r}",
            fix={"next_action": "af_get_entity_history", "allowed": list(AGGREGATES)},
        )
    return text


def normalize_active_states(value: Any) -> frozenset[str] | None:
    """显式 active 口径归一：`None` ⇒ 走默认口径；给了就只认它（忽略未知/不可用）。

    传空列表属于"调用方明确要求不要 active 口径"——拒绝，因为那等于静默 0，
    与卡面判据 4 冲突；要么不传，要么给出至少一个状态。
    """
    if value is None:
        return None
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, Iterable):
        items = [str(item) for item in value]
    else:
        raise HistoryError(
            "E_HISTORY_AGGREGATE_INVALID",
            f"active_states 需要字符串数组，收到 {type(value).__name__}",
            fix={"next_action": "af_get_entity_history"},
        )
    states = frozenset(item.strip() for item in items if item and item.strip())
    if not states:
        raise HistoryError(
            "E_HISTORY_AGGREGATE_INVALID",
            "active_states 不能为空：空口径等于把开启时长静默算成 0；不传则走默认口径",
            fix={"next_action": "af_get_entity_history", "default_rule": DEFAULT_ACTIVE_RULE},
        )
    return states


def _sample_time(item: Mapping[str, Any]) -> datetime | None:
    """从一条 recorder 样本里取时间戳（`last_changed` 优先，`last_updated` 兜底）。

    一律归一到**家庭时区**：回执里的时刻全带同一个偏移，调用方不必自己再做时区换算。
    """
    tz = load_tz()
    for key in ("last_changed", "last_updated"):
        raw = item.get(key)
        if not raw:
            continue
        try:
            moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            continue
        return moment.replace(tzinfo=tz) if moment.tzinfo is None else moment.astimezone(tz)
    return None


def parse_samples(payload: Any) -> list[tuple[datetime, str]]:
    """把 HA `/api/history/period` 的响应拍平成 `[(时刻, 状态)]`（升序、去连续重复）。

    接受两种形状：`[[{...}], [{...}]]`（按实体分组的列表的列表）与 `[{...}]`（拍平）。
    认不出形状/一条样本都没有时间戳 ⇒ `E_HISTORY_SOURCE_BAD_PAYLOAD`（⛔ 不返回空读数）。
    """
    rows: list[Mapping[str, Any]] = []
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, Mapping):
                rows.append(item)
            elif isinstance(item, list):
                rows.extend(sub for sub in item if isinstance(sub, Mapping))
    if not rows:
        return []
    out: list[tuple[datetime, str]] = []
    for row in rows:
        moment = _sample_time(row)
        if moment is None:
            continue
        out.append((moment, str(row.get("state", ""))))
    if not out:
        raise HistoryError(
            "E_HISTORY_SOURCE_BAD_PAYLOAD",
            "HA recorder 回执里没有任何可读的 last_changed 时间戳（形状不符合预期）",
            fix={"next_action": "af_health", "hint": "确认 HA 版本与 recorder 集成正常"},
        )
    out.sort(key=lambda pair: pair[0])
    merged: list[tuple[datetime, str]] = []
    for moment, state in out:
        if merged and merged[-1][1] == state:
            continue  # 同一状态的连续重报（属性变更）不切分区间
        merged.append((moment, state))
    return merged


def compute_usage(
    samples: Sequence[tuple[datetime, str]],
    window: Window,
    active_states: frozenset[str] | None = None,
) -> dict[str, Any]:
    """纯函数：样本 + 窗口 → 分段读数／各状态时长／active 时长／覆盖度。

    ⛔ 不读时钟、不发请求、不猜状态语义：同样入参永远同样读数（变异自证与对拍都靠这条）。
    """
    begin, finish = window.start, window.end
    segments: list[dict[str, Any]] = []
    baseline_known = False
    gap_seconds = 0

    # ① 基线：窗口左端**之前**（含恰好落在左端）最后一条样本决定 end 左闭那一瞬的状态。
    prior_at: int | None = None
    for index, (moment, _state) in enumerate(samples):
        if moment <= begin:
            prior_at = index
        else:
            break
    if prior_at is not None:
        baseline_known = True
        cursor = begin
        current_state = samples[prior_at][1]
        rest = samples[prior_at + 1:]
    else:
        # ② 窗口内第一条样本之前没有任何记录 ⇒ 那段是**数据缺口**，⛔ 不假设状态。
        first_moment, first_state = samples[0]
        cursor = first_moment if first_moment > begin else begin
        current_state = first_state
        gap_seconds = max(0, int((first_moment - begin).total_seconds())) if first_moment > begin else 0
        rest = samples[1:]

    # ③ 逐条样本切区间：某状态从其时刻生效，到下一跳或窗口右端为止（右端不计入）。
    for moment, state in rest:
        if moment >= finish:
            break
        if moment <= cursor:
            current_state = state
            continue
        segments.append(_segment(current_state, cursor, moment))
        current_state = state
        cursor = moment
    if cursor < finish:
        segments.append(_segment(current_state, cursor, finish))

    durations: dict[str, int] = {}
    unknown_seconds = 0
    for seg in segments:
        seconds = int(seg["seconds"])
        durations[seg["state"]] = durations.get(seg["state"], 0) + seconds
        if seg["state"] in UNKNOWN_STATES:
            unknown_seconds += seconds

    if active_states is None:
        active = frozenset(
            state for state in durations
            if state not in OFF_STATES and state not in UNKNOWN_STATES
        )
        active_mode = "default"
        active_rule = DEFAULT_ACTIVE_RULE
    else:
        active = frozenset(state for state in durations if state in active_states)
        active_mode = "explicit"
        active_rule = f"state ∈ 调用方给定的 {sorted(active_states)}"

    active_seconds = sum(durations[state] for state in active)
    covered = sum(int(seg["seconds"]) for seg in segments)

    return {
        "transitions": max(0, len(segments) - 1),
        "states": segments,
        "durations_by_state": dict(sorted(durations.items(), key=lambda kv: (-kv[1], kv[0]))),
        "duration": {
            "total_seconds": covered,
            "active_seconds": int(active_seconds),
            "unknown_seconds": unknown_seconds,
            "active": {
                "mode": active_mode,
                "states": sorted(active),
                "rule": active_rule,
            },
        },
        "coverage": {
            "baseline_known": baseline_known,
            "first_sample_at": samples[0][0].isoformat() if samples else None,
            "last_sample_at": samples[-1][0].isoformat() if samples else None,
            "start_gap_seconds": gap_seconds,
            "complete": bool(baseline_known and gap_seconds == 0),
            "samples": len(samples),
        },
    }


def _segment(state: str, start: datetime, end: datetime) -> dict[str, Any]:
    """一段读数：秒数四舍五入到整秒（recorder 的毫秒戳切出来的段常带毫秒尾数；**
    四舍五入而不是截断**——0.9 秒的一跳截断会掉整秒，四舍五入后各段之和与窗口跨度
    的偏差不超过段数的一半，且边界用首尾毫秒精确入账，调用方还能再对拍）。"""
    return {
        "state": state,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "seconds": round((end - start).total_seconds()),
    }


def fetch_ha_history(
    *,
    ha_url: str,
    ha_token: str,
    timeout: float,
    entity_id: str,
    window: Window,
) -> Any:
    """取 HA recorder 的原始历史（`/api/history/period`）。传输层错误一律转 `HistoryError`。

    ⛔ 错误文案不回显完整 URL／路径（会带上内网拓扑与绝对路径；卡面判据 7）。
    """
    base = str(ha_url or "").strip()
    if not base:
        raise HistoryError(
            "E_HISTORY_SOURCE_OFFLINE", "服务端没有配置 HA 地址（AUTOFORGE_HA_URL）",
            code=ADM_ERR_PEER_OFFLINE, fix={"next_action": "af_health"},
        )
    if not str(ha_token or "").strip():
        raise HistoryError(
            "E_HISTORY_SOURCE_UNAUTHORIZED",
            "服务端缺少 HA 长期令牌（HA_LONG_LIVED_TOKEN，旧 AUTOFORGE_HA_TOKEN）",
            code=ADM_ERR_AUTH_REQUIRED, fix={"next_action": "af_health"},
        )
    query = urlencode({
        "filter_entity_id": entity_id,
        "end_time": window.end.isoformat(),
        "minimal_response": "",
    })
    url = f"{base.rstrip('/')}/api/history/period/{quote(window.start.isoformat(), safe='')}?{query}"
    req = Request(url, headers={"Authorization": f"Bearer {ha_token}"})
    try:
        with guarded_open(req, allowed_hosts=(host_of(base),), timeout=float(timeout)) as resp:
            raw = resp.read()
    except HTTPError as exc:
        status = int(getattr(exc, "code", 0) or 0)
        if status in (401, 403):
            raise HistoryError(
                "E_HISTORY_SOURCE_UNAUTHORIZED", f"HA 拒绝凭据（HTTP {status}）",
                code=ADM_ERR_AUTH_REQUIRED, fix={"next_action": "af_health"},
            ) from exc
        if status == 404:
            raise HistoryError(
                "E_HISTORY_SOURCE_OFFLINE",
                "HA 没有 history 端点（HTTP 404）：recorder 集成未启用或版本不支持",
                code=ADM_ERR_PEER_OFFLINE,
                fix={"next_action": "af_health", "hint": "在 HA 里确认 recorder/history 集成可用"},
            ) from exc
        raise HistoryError(
            "E_HISTORY_SOURCE_OFFLINE", f"HA history 返回 HTTP {status}",
            code=ADM_ERR_PEER_OFFLINE, fix={"next_action": "af_health"},
        ) from exc
    except TimeoutError as exc:
        raise HistoryError(
            "E_HISTORY_SOURCE_TIMEOUT", "HA 未在传输层超时内返回历史读数",
            code=ADM_ERR_UPSTREAM_TIMEOUT, fix={"next_action": "af_get_entity_history"},
        ) from exc
    except (URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, TimeoutError):
            raise HistoryError(
                "E_HISTORY_SOURCE_TIMEOUT", "HA 未在传输层超时内返回历史读数",
                code=ADM_ERR_UPSTREAM_TIMEOUT, fix={"next_action": "af_get_entity_history"},
            ) from exc
        raise HistoryError(
            "E_HISTORY_SOURCE_OFFLINE", f"HA 不可达：{type(reason).__name__}",
            code=ADM_ERR_PEER_OFFLINE, fix={"next_action": "af_health"},
        ) from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise HistoryError(
            "E_HISTORY_SOURCE_BAD_PAYLOAD",
            f"HA history 回执不是合法 JSON：{type(exc).__name__}",
            code=ADM_ERR_INTERNAL, fix={"next_action": "af_health"},
        ) from exc


def audit_reading(usage: Mapping[str, Any], window: Window) -> list[str]:
    """读数自洽审计：分段必须铺成一条连续、有序、不越出窗口、且时长合计自洽的时间线。

    这是 `query()` 里 `ok` 的**唯一来源**（⛔ 不写字面量 ok=True）：切分算法一旦回归
    （把右端点当闭区间、漏一段、把早于基线的样本也切进去），这里必然读出问题，
    调用方拿到的就是具名失败而不是一个看着像读数的错数字。
    """
    problems: list[str] = []
    segments = list(usage.get("states") or [])
    if not segments:
        problems.append("没有任何分段")
        return problems
    total = int((usage.get("duration") or {}).get("total_seconds") or 0)

    previous_to: datetime | None = None
    for index, seg in enumerate(segments):
        try:
            begin = datetime.fromisoformat(str(seg["from"]))
            finish = datetime.fromisoformat(str(seg["to"]))
        except (KeyError, ValueError, TypeError):
            problems.append(f"第 {index} 段的起止时刻读不出")
            continue
        if finish <= begin:
            problems.append(f"第 {index} 段起止倒挂（{begin.isoformat()} → {finish.isoformat()}）")
        if int(seg.get("seconds") or 0) < 0:
            problems.append(f"第 {index} 段时长为负")
        if previous_to is not None and begin != previous_to:
            problems.append(f"第 {index} 段与上一段不连续（{previous_to.isoformat()} ≠ {begin.isoformat()}）")
        previous_to = finish
    first = segments[0]
    last = segments[-1]
    if datetime.fromisoformat(str(first["from"])) < window.start:
        problems.append("首段早于窗口起点")
    if datetime.fromisoformat(str(last["to"])) > window.end:
        problems.append("末段越出窗口终点")

    by_sum = sum(int(seg.get("seconds") or 0) for seg in segments)
    if by_sum != total:
        problems.append(f"分段合计 {by_sum}s ≠ duration.total_seconds {total}s")
    state_sum = sum(int(value) for value in (usage.get("durations_by_state") or {}).values())
    if state_sum != total:
        problems.append(f"各状态合计 {state_sum}s ≠ duration.total_seconds {total}s")
    if int((usage.get("duration") or {}).get("active_seconds") or 0) > total:
        problems.append("active_seconds 超过 total_seconds")
    return problems


def query(
    *,
    ha_url: str,
    ha_token: str,
    timeout: float,
    entity_id: str,
    start: Any,
    end: Any,
    aggregate: Any = "both",
    active_states: Any = None,
    identity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """主入口：校验 → 取数 → 算读数 → 组回执（失败抛 `HistoryError`，由服务层转结构化报缺）。"""
    eid = str(entity_id or "").strip()
    if not eid:
        raise HistoryError(
            "E_HISTORY_ENTITY_REQUIRED",
            "必须给出实体：entity_id（推荐，先用 af_resolve_entity 取）或 name（中文名）",
            fix={"next_action": "af_resolve_entity"},
        )
    window = parse_window(start, end)
    agg = normalize_aggregate(aggregate)
    wanted = normalize_active_states(active_states)

    payload = fetch_ha_history(
        ha_url=ha_url, ha_token=ha_token, timeout=timeout, entity_id=eid, window=window
    )
    samples = parse_samples(payload)
    if not samples:
        raise HistoryError(
            "E_HISTORY_NO_DATA",
            f"{eid} 在 {window.start.isoformat()} → {window.end.isoformat()} 没有任何 recorder 记录"
            f"（recorder 可能未保存该实体，或窗口早于保留期 purge_keep_days）",
            fix={
                "next_action": "af_get_entity_history",
                "hint": "换一个更近的时间窗，或先确认该实体确实被 recorder 记录",
                "window": window.describe(),
            },
        )
    if len(samples) > HISTORY_MAX_SAMPLES:
        raise HistoryError(
            "E_HISTORY_TOO_MANY_SAMPLES",
            f"窗口内状态样本 {len(samples)} 条超过上限 {HISTORY_MAX_SAMPLES} 条："
            f"请缩小时间窗后分段查询（⛔ 不截断后照算时长）",
            fix={"next_action": "af_get_entity_history", "max_samples": HISTORY_MAX_SAMPLES},
        )

    usage = compute_usage(samples, window, wanted)
    problems = audit_reading(usage, window)
    if problems:
        # `ok` 不写字面量：它由下面这道**分段自洽审计**派生（fake-ok-const 门禁的正是
        # "返回体里的 ok=True 不来自任何真实校验"这种形状）。审计不通过说明切分算法本身
        # 出了回归——那一刻回一个带数字的 ok=false 反而误导，故直接具名失败。
        raise HistoryError(
            "E_HISTORY_INCONSISTENT",
            "读数自洽审计未通过（分段不连续/越出窗口/时长合计不等于各状态合计）：拒绝返回可疑读数",
            code=ADM_ERR_INTERNAL,
            fix={"next_action": "af_health", "problems": problems},
        )
    body: dict[str, Any] = {
        "ok": not problems,
        "entity_id": eid,
        "source": SOURCE_HA_RECORDER,
        "window": window.describe(),
        "aggregate": agg,
        "transitions": usage["transitions"],
        "durations_by_state": usage["durations_by_state"],
        "duration": usage["duration"],
        "coverage": usage["coverage"],
    }
    if agg in ("states", "both"):
        body["states"] = usage["states"]
    if identity:
        # 留痕面（谁看的、看的是哪个实体）由服务层 `record_query` 落；这里只回显求值主体，
        # ⛔ 不把令牌或绝对路径带进回执。
        subject = str(identity.get("subject") or "")
        if subject:
            body["requested_by"] = subject
    return body

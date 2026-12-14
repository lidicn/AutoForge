"""真机常驻监听（Roadmap 收口「后续」项）。

把 `forge run --live` 从"回放式一次性执行"升级为"常驻运行"：
订阅 Home Assistant 的 SSE 事件流（`GET /api/stream`），把每个 `state_changed`
事件转换成 `BusEvent` 实时喂给 `Runtime.publish`，并周期性 `runtime.tick()`
驱动 `for` 持续条件与 `wait` 实例定时器的超时/到点。

设计要点（对齐 KICKOFF 红线）：
- **零新增依赖**：SSE 用标准库 `urllib` 流式读取，复用 `HATransport` 的 opener。
- **纯执行层不变**：本模块只做"事件采集 + 投递"，不下发动作；下发仍走既有的
  `do` → `HAAdapter(transport, dry_run=False)`，受 G2 静态闸 + G4 canary + 真机三重闸约束。
- **安全优先**：常驻监听会**持续**真实操作 HA，因此 `forge watch` 强制要求
  `--confirm` + HA 令牌 + 可写白名单（与 `run --live` 同口径的 `live_preflight`）。
- **韧性**：SSE 断流/异常后按退避重连（默认无限重连，可配置上限）。
- **可测**：解析与投递逻辑都是纯函数/可注入迭代器，单测零网络。
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from .af_config import Config  # BUG-07：前向引用需可被 get_type_hints() 解析

logger = logging.getLogger(__name__)

from . import af_ask_bridge as _ask_bridge
from .af_adapters import DEFAULT_HA_URL
from .af_adapters.http import guarded_open, host_of
from .af_atomic import atomic_write_text
from .af_bus import BusEvent
from .af_flock import FileLock, owner_id
from .af_runtime_facts import recent_ask_answers
from .af_tick_supervisor import TickSupervisor, SseReconnector, ExponentialBackoff, default_fault_policy

__all__ = [
    "iter_sse_blocks",
    "parse_ha_event",
    "HAEventStream",
    "run_watch",
    "start_ticker",
    "pump_linkage",
    "WatchCoordinator",
    "get_tick_supervisor",
    "get_ticker_thread",
    "get_tick_exit_reason",
    "tick_watchdog_pass",
]

# mimo TickSupervisor: current active tick supervisor (for /api/health)
_tick_supervisor = None

# D1（DCD 20261001《AF 三题》·H，方案 C）：tick 线程退出原因 + 守护判定。
#   退出仅剩三条语义明确路径：stop（人工停）/ SAFE HALT（安全闸，绝不自动重启）/
#   UNEXPECTED（try/except 未覆盖的意外终止——唯一可重启的情形）。
TICK_EXIT_RUNNING = "running"
TICK_EXIT_STOP = "stop"
TICK_EXIT_SAFE_HALT = "safe_halt"
TICK_EXIT_UNEXPECTED = "unexpected"
_ticker_thread = None
_tick_exit_reason = TICK_EXIT_RUNNING

# 裁定 20261011《十三问》§3 Q7.3：这三枚 global（`_tick_supervisor`/`_ticker_thread`/
# `_tick_exit_reason`）由主线程与 tick 守护线程同写，原来一个 `with` 都没有。
# 用 RLock 而非 Lock：`tick_watchdog_pass` 在持锁期间调 `restart()`，而 restart 会回到
# `start_ticker` 再取同一枚锁——同线程重入，换 Lock 就是自锁死。
_live_state_lock = threading.RLock()


def _set_tick_exit_reason(reason: str) -> None:
    """唯一写 `_tick_exit_reason` 的通道（让「哪几处在写退出原因」可被门禁机械数出来）。"""
    with _live_state_lock:
        global _tick_exit_reason
        _tick_exit_reason = reason


def get_tick_supervisor():
    """Return current active TickSupervisor (None when no watch running)."""
    with _live_state_lock:
        return _tick_supervisor


def get_ticker_thread():
    """当前 tick 守护线程（None 表示未启动）。"""
    with _live_state_lock:
        return _ticker_thread


def get_tick_exit_reason() -> str:
    """tick 线程退出原因快照（running/stop/safe_halt/unexpected）。"""
    with _live_state_lock:
        return _tick_exit_reason


def tick_watchdog_pass(*, restart=None) -> str:
    """主线程侧一次守护巡检（方案 C：区分退出原因，绝不让 SAFE HALT 被自愈抵消）。

    **今天没有调用者**：`tick_watchdog_pass` 在 `src/` 内除本定义与 `__all__` 导出之外读不出任何调用点，
    跑它的只有 `tests/unit/test_af_live.py` ⇒ "tick 线程意外死亡会被自愈"是一条**未接线**的承诺，
    不是运行期事实（2026-10-10 两份审计各自独立现读同指此处）。接线还是降档属"该不该有消费者"
    的生态判断，按裁定 `20261010-AF与DB与DPP十件` §六 Q3 归 DCD 结案；本 docstring 只登记现状。

    返回处置标签：
      alive         —— 线程仍存活，无需动作
      running       —— 尚未启动过 ticker
      held_safe_halt —— 因 SAFE HALT 停机：**不重启**（安全红线）
      stopped       —— 人工 stop：**不重启**
      restarted     —— 意外终止且提供 restart → 已重启
      unrecovered   —— 意外终止但未提供 restart 回调
    """
    # Q7.3：整段「读线程→读退出原因→改原因→重启」是一串读改写，必须整体持锁；
    # restart() 会在同线程重入 start_ticker 再取一次同一枚 RLock。
    with _live_state_lock:
        th = _ticker_thread
        if th is None:
            return "running"
        if th.is_alive():
            return "alive"
        if _tick_exit_reason == TICK_EXIT_SAFE_HALT:
            return "held_safe_halt"
        if _tick_exit_reason == TICK_EXIT_STOP:
            return "stopped"
        # 唯一自愈分支：意外终止
        if restart is not None:
            _set_tick_exit_reason(TICK_EXIT_RUNNING)
            restart()
            return "restarted"
        return "unrecovered"

SSE_STREAM_PATH = "/api/stream"


# ── v0.9.0 多实例 watch 协调 ───────────────────────────────────────────
class WatchCoordinator:
    """同一 store/persist 目录只允许一个活跃 watcher（跨进程互斥）。

    基于 `FileLock`（flock/msvcrt）：进程崩溃或退出时内核自动释放锁文件，
    **无陈旧锁问题**；锁文件内容记录持有者身份供拒绝方诊断。
    """

    def __init__(self, path: str | Path, holder_info: Mapping[str, Any] | None = None):
        self._info: dict[str, Any] = {
            "watcher": owner_id(),
            **(dict(holder_info) if holder_info else {}),
        }
        self._lock = FileLock(Path(path), timeout=0.0, info=self._info)

    def try_acquire(self) -> bool:
        """尝试成为唯一活跃 watcher；已有他者在位 → False。"""
        return self._lock.try_acquire()

    @property
    def holder(self) -> dict[str, Any]:
        """当前锁文件记录的持有者信息（诊断用）。"""
        return self._lock.holder()

    @property
    def info(self) -> dict[str, Any]:
        return dict(self._info)

    def release(self) -> None:
        self._lock.release()


# ── watch 周期对账（PM 卡 20261102 腿 1）────────────────────────────────
# 把「enable/重启时才对」扩成「周期对」：watch 挂的是启动时的 IR 快照，归档变了它
# 不会自己知道——「系统说已部署、实际跑旧 IR」正是这批反复出现的假绿形状（AF-714、
# 追加③ 的"启动快照 1 条"现场）。处置选择＝**具名告警＋心跳读数，不自动重启**：
# 自动重启等于让新 IR 未经审批自部署，撞「一次审批即生效」的授权契约（卡红线 1）；
# 漂移的修复路径留在正常审批/部署面（approve_pending / enable_by_tag 的对账腿）。

def ir_reconcile_once(store_root: str, watch_ir_sha: str,
                      prev: Mapping[str, Any] | None) -> tuple[dict[str, Any], bool, bool]:
    """跑一轮对账，返回（sidecar 记录，进入漂移?，恢复?）。线程与判据共用这份单源逻辑。

    漂移判据＝「store 现状相对**本 watch 启动时**动了」（startup 基线）。⛔ 直接拿
    watch 文件 sha 比 store merged sha：手动 `watch <file>` 那条路的文件与 merged IR
    是两种包装，启动即假报——基线化后首轮恒不漂，之后 store 一动才算。
    `matches_store` 另记「我跑的内容 == store 现状」作参考读数（自动路径两轮之间
    由 approve/enable 自己重启，正常态应一致）。
    """
    from datetime import datetime, timezone as _tz

    from . import af_service as _svc
    from .af_store import GraphStore

    store = GraphStore(store_root)
    merged = _svc._build_merged_ir(store)
    store_sha = _svc.ir_deployment_sha(merged)
    # AF-851（C③）：对账必须能发现「同 id 双图」——旧读数只比 sha，双图并存时
    # `matches_store=true` 照样成立（两份都在 store 现状里），盲点就在这。
    # 这里独立算一遍（⛔ 不复用 merged 的去重结果：去重后看不出有几份）。
    try:
        dup_ids = _svc.duplicate_automation_ids(store)
    except Exception:  # noqa: BLE001 —— 对账自身的附加读数不许弄死线程
        dup_ids = {}
    baseline = str((prev or {}).get("startup_store_sha") or "")
    drifted = bool(store_sha) and store_sha != baseline
    was = bool((prev or {}).get("drifted"))
    entered = drifted and not was
    recovered = was and not drifted
    now_iso = datetime.now(_tz.utc).isoformat()
    rec: dict[str, Any] = {
        "watch_ir_sha": watch_ir_sha,
        "startup_store_sha": baseline,
        "store_sha": store_sha,
        "matches_store": bool(store_sha) and store_sha == watch_ir_sha,
        "drifted": drifted,
        "drift_since": (prev or {}).get("drift_since") if drifted else None,
        "checked_at": now_iso,
        "interval_s": _svc.WATCH_RECONCILE_INTERVAL_S,
        # AF-851：{automation_id: [归档名…]}；非空 ⇒ 盘上有同 id 双图（运行池只装一份，
        # 但这份不一致必须被人看见，处置走台账 AF-851 的修法）。
        "duplicate_automation_ids": dup_ids,
        "store_consistent": not dup_ids,
    }
    if entered:
        rec["drift_since"] = now_iso
    return rec, entered, recovered


def start_ir_reconcile(store_root: str, watch_ir_sha: str,
                       stop: threading.Event) -> threading.Thread:
    """起对账线程（daemon）：每 `WATCH_RECONCILE_INTERVAL_S` 跑一轮，sidecar 原子写。

    日志纪律：只在**进入漂移**与**恢复**两次跳变各喊一声（具名码 WATCH_IR_DRIFT /
    WATCH_IR_RESYNCED），稳态静默只更新文件——⛔ 护栏不许把自己变成噪声源。
    对账自身读不出（store 损坏等）不弄死线程也不静默：WATCH_IR_RECONCILE_FAILED 响一声、
    下轮再试；连续失败会让 sidecar 的 checked_at 变陈旧，由 health 的 `stale` 现形。
    """
    from . import af_service as _svc
    from .af_atomic import atomic_write_text

    def _loop() -> None:
        path = Path(store_root) / _svc.WATCH_RECONCILE_FILE
        prev: dict[str, Any] | None = None
        while not stop.is_set():
            try:
                rec, entered, recovered = ir_reconcile_once(store_root, watch_ir_sha, prev)
                if prev is None:
                    # 首轮＝启动基线：store 现状即"我起步时世界长这样"，⛔ 拿自己当漂移参照
                    rec["startup_store_sha"] = rec["store_sha"]
                    rec["drifted"] = False
                    rec["drift_since"] = None
                    entered = recovered = False
                atomic_write_text(path, json.dumps(rec, ensure_ascii=False, indent=2))
                if entered:
                    logging.getLogger("autoforge.live").warning(
                        "WATCH_IR_DRIFT store 归档集合自本 watch 启动后已变化"
                        "（startup 基线 %s… ≠ 现状 %s…）：watch 仍跑旧 IR；不自动重启"
                        "（新 IR 须走审批/部署路径），请 stop_watch 后按新部署重启监听",
                        str(rec["startup_store_sha"])[:12], str(rec["store_sha"])[:12])
                if rec.get("duplicate_automation_ids"):
                    # AF-851：同 id 双图只在**跳变**时喊一声（首轮或集合变化），⛔ 不每轮刷屏。
                    if not (prev or {}).get("duplicate_automation_ids"):
                        logging.getLogger("autoforge.live").error(
                            "WATCH_IR_DUPLICATE_ID store 里出现同 id 双图：%s —— "
                            "运行池只装一份（保留归档名==id 的那份），但盘上两份都在；"
                            "请按台账 AF-851 处置（改名或删多余归档）",
                            rec["duplicate_automation_ids"],
                        )
                elif recovered:
                    logging.getLogger("autoforge.live").warning(
                        "WATCH_IR_RESYNCED store 现状与 watch 基线重新一致（drift_since=%s）",
                        rec.get("drift_since"))
                prev = rec
            except Exception as exc:  # noqa: BLE001 —— 对账失败不许弄死 watch，但要响
                logging.getLogger("autoforge.live").warning(
                    "WATCH_IR_RECONCILE_FAILED 本轮对账读不出（下轮重试；持续失败将令 health 报 stale）: %r",
                    exc)
            stop.wait(_svc.WATCH_RECONCILE_INTERVAL_S)

    t = threading.Thread(target=_loop, daemon=True, name="watch-ir-reconcile")
    t.start()
    return t


# ── SSE 帧解析（纯函数，零网络）────────────────────────────────────────
def iter_sse_blocks(lines: Iterable[str]) -> Iterator[tuple[str, str, str]]:
    """从 SSE 行迭代器产出 `(event_type, data_str, sse_id)` 块。

    空行分隔事件；以 `:` 开头的注释行（HA 心跳 `: ping`）忽略；
    `data` 可跨多行（以换行拼接）。
    mimo 增量：捕获 SSE `id:` 行（HA event_id），用于跨重连去重。
    """
    event_type = ""
    data_parts: list[str] = []
    sse_id = ""
    for raw in lines:
        line = raw.rstrip("\n").rstrip("\r") if isinstance(raw, str) else raw
        if isinstance(line, bytes):
            line = line.decode("utf-8", "replace")
        if line == "":
            if event_type or data_parts:
                yield (event_type, "\n".join(data_parts), sse_id)
                event_type = ""
                data_parts = []
                sse_id = ""
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_type = line[len("event:"):].lstrip()
        elif line.startswith("data:"):
            data_parts.append(line[len("data:"):].lstrip())
        elif line.startswith("id:"):
            sse_id = line[len("id:"):].lstrip()
        # retry: 忽略
    # 流在块中途结束（无尾随空行）时仍 flush 已累积内容
    if event_type or data_parts:
        yield (event_type, "\n".join(data_parts), sse_id)


def parse_ha_event(event_type: str, data_str: str, sse_id: str = "") -> BusEvent | None:
    """把一个 HA SSE 块转成 `BusEvent`；非 `state_changed` / 非法返回 `None`。

    时间戳取 HA 事件的 `new_state.last_changed`（与总线去重键一致），
    `attributes` 随包进 `payload` 供 `if` 条件等语义层按需使用。

    ⚠️ HA 的 `/api/stream` **不发送 SSE `event:` 行**，事件类型放在 `data`
    的 JSON `event_type` 字段里。因此这里同时接受 SSE `event:` 行（`event_type`
    参数）与 payload 内 `event_type`，两者其一为 `state_changed` 即可。
    """
    try:
        payload = json.loads(data_str)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, Mapping):
        return None
    if (event_type or payload.get("event_type") or "") != "state_changed":
        return None
    data = payload.get("data") or {}
    new_state = data.get("new_state")
    entity_id = data.get("entity_id") or (new_state or {}).get("entity_id")
    if not entity_id or not isinstance(new_state, dict):
        return None
    state = new_state.get("state")
    if state is None:
        return None
    # AF-839（2026-12-01）：HA 的 state 对象自带 `context {id,parent_id,user_id}`（`/api/states`
    # 与 `/api/stream` 同形）。带 `user_id` ⇒ 这次变化由**经 HA 的令牌调用**引起（人工 UI／
    # 第三方自动化）；空 ⇒ 设备侧推送（小爱／米家／物理按键／设备自停）。AF 自己的长期令牌
    # 也归真人账号，**分不开 AF 与人工**——那一层由 `af_change_log.ChangeLedger` 用 AF 自派发
    # 留痕补上。⛔ 这里只做「原样带上来」，不在此做任何判断。
    context = new_state.get("context")
    context_user_id = ""
    if isinstance(context, dict):
        context_user_id = str(context.get("user_id") or "")
    # AF-849（2026-12-14）：把 HA 事件自带的 `old_state.state` 带进 payload，键名用
    # `previous_state`（数值阈值 above/below 的"跨过"判据要它）。
    # 为什么另开一个键、不复用 `old_state`：`old_state` 同时是 `trigger.from` 的判据，
    # 给它补值会**顺手改变 `from` 在实时面的行为**（那条语义有自己的收紧/放宽账，
    # ⛔ 不属于本卡）。所以这里只做加法：阈值读 `previous_state`，`from` 读 `old_state`。
    # HA 首个事件没有 `old_state`（首次上报）⇒ 不带该键 ⇒ 前值未知 ⇒ 不跨过（fail-closed）。
    old_state_obj = data.get("old_state")
    old_state_value = (
        old_state_obj.get("state") if isinstance(old_state_obj, Mapping) else None
    )
    extra: dict[str, Any] = {
        "attributes": new_state.get("attributes", {}) or {},
        "context_user_id": context_user_id,
    }
    if old_state_value is not None:
        extra["previous_state"] = str(old_state_value)
    return BusEvent.of(
        entity_id,
        str(state),
        ha_event_id=sse_id,
        source="ha",
        last_changed=new_state.get("last_changed"),
        **extra,
    )


# ── HA SSE 事件流（生产采集）──────────────────────────────────────────
class HAEventStream:
    """订阅 HA SSE `/api/stream`，产出 `BusEvent` 的迭代器。

    断流/异常后按 `backoff_s` 退避重连；`max_retries<0` 表示无限重连（默认）。
    `opener` 可注入（测试用）；缺省走 `guarded_open`——SSE 是长连接，但首跳与它跟随的
    任何 3xx 都仍然只允许落在 `base_url` 那一台主机上（F15）。
    """

    def __init__(
        self,
        base_url: str = DEFAULT_HA_URL,
        token: str = "",
        opener: Callable[..., Any] | None = None,
        timeout: float = 30.0,
        max_retries: int = -1,
        backoff_s: float = 2.0,
        logger: Callable[[str], None] | None = None,
        cfg: "Config | None" = None,
    ):
        self.base_url = (base_url or DEFAULT_HA_URL).rstrip("/")
        self._cfg = cfg
        self.token = token or (cfg.get_ha_token() if cfg is not None else "")
        self._allowed_hosts = (host_of(self.base_url),)
        self._opener = opener
        self.timeout = float(timeout)
        self.max_retries = max_retries
        self.backoff_s = float(backoff_s)
        self._log = logger or (lambda _m: None)

    def _open(self) -> Any:
        if self._cfg is not None:
            self.token = self._cfg.get_ha_token()
        url = f"{self.base_url}{SSE_STREAM_PATH}"
        req = urllib.request.Request(
            url,
            method="GET",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        # 长连接：不设短超时（读取逐行阻塞），仅在连接阶段用 timeout
        if self._opener is not None:
            return self._opener(req, timeout=self.timeout)
        return guarded_open(req, allowed_hosts=self._allowed_hosts, timeout=self.timeout)

    @staticmethod
    def _line_iter(resp: Any) -> Iterator[str]:
        for raw in resp:
            if isinstance(raw, bytes):
                yield raw.decode("utf-8", "replace")
            else:
                yield raw

    def events(self) -> Iterator[BusEvent]:
        """产出 `BusEvent` 的生成器；断流后自动重连（mimo SseReconnector：指数退避+稳定窗口清零）。"""
        from .af_time import SystemTimeSource
        _clock = SystemTimeSource()
        # max_retries 语义: <0 永不放弃, >=0 为重试次数(总尝试=max_retries+1)
        # SseReconnector max_attempts 语义: 0=永不放弃, >0=总尝试次数上限
        _max_attempts = 0 if self.max_retries < 0 else self.max_retries + 1
        reconnector = SseReconnector(
            _clock,
            backoff=ExponentialBackoff(base=self.backoff_s, cap=60.0),
            max_attempts=_max_attempts,
            escalate_after=10,
        )
        epoch = 0
        _seen_ids: OrderedDict[str, bool] = OrderedDict()
        while True:
            drop_exc: BaseException | None = None
            try:
                resp = self._open()
                reconnector.on_open()
                self._log("EVENT_STREAM_CONNECTED")
                for block in iter_sse_blocks(self._line_iter(resp)):
                    ev = parse_ha_event(*block)
                    if ev is not None:
                        # mimo 增量：epoch:ha_event_id 去重（防跨 SSE 重连 event_id 回绕）
                        dedup_key = f"{epoch}:{ev.payload.get('ha_event_id', '')}" if ev.payload.get('ha_event_id') else None
                        if dedup_key and dedup_key in _seen_ids:
                            _seen_ids.move_to_end(dedup_key)
                            continue
                        if dedup_key:
                            _seen_ids[dedup_key] = True
                            if len(_seen_ids) > 4096:
                                # 半量淘汰：命中会挪到队尾，所以队首就是"最久没再见过"的那一半。
                                # 修之前这里按首次插入顺序淘汰、命中不重排，注释里的 LRU 是假的。
                                for k in list(_seen_ids.keys())[:2048]:
                                    del _seen_ids[k]
                        yield ev
                self._log("EVENT_STREAM_ENDED")
                drop_exc = RuntimeError("stream ended normally")
            except Exception as exc:
                self._log(f"EVENT_STREAM_ERROR {exc}")
                drop_exc = exc
            plan = reconnector.on_drop(drop_exc)
            epoch += 1  # mimo: 每次重连 epoch+1，防 HA event_id 跨连接回绕
            if plan.give_up:
                self._log("EVENT_STREAM_GAVE_UP")
                return
            if plan.escalate:
                self._log(f"EVENT_STREAM_ESCALATE attempt={plan.attempt}")
            time.sleep(plan.delay)


# ── 常驻监听主循环 ────────────────────────────────────────────────────
def run_watch(
    runtime: Any,
    events: Iterable[BusEvent],
    *,
    tick_each: int = 0,
    on_event: Callable[[BusEvent, Any], None] | None = None,
    stop: "threading.Event | None" = None,
    max_events: int | None = None,
) -> dict[str, Any]:
    """把事件流驱动进 Runtime（实时评估自动化）。

    - 每个事件：`runtime.publish(ev)`（经过总线去重/节流/熔断后进入调度器）。
    - `tick_each>0`：每处理 N 个事件调一次 `runtime.tick()`（时间/超时巡检）。
      真实常驻场景一般交由 `start_ticker` 的独立线程按墙钟周期 tick，此时传 0。
    - `stop` 被置位即退出；`max_events` 用于测试截断。
    返回累计统计。
    """
    published = 0
    total_fired = 0
    for i, ev in enumerate(events):
        if stop is not None and stop.is_set():
            break
        if ev is None:
            continue
        fired = runtime.publish(ev)
        published += 1
        total_fired += len(fired)
        if fired:
            for inst in fired:
                logger.debug("[FIRE] %s=%s → 实例 %s 节点 %s", ev.entity_id, ev.state, inst.instance_id, inst.current_node_id)
        if on_event is not None:
            on_event(ev, runtime)
        if tick_each and (i + 1) % tick_each == 0:
            runtime.tick()
        if max_events is not None and published >= max_events:
            break
    return {
        "published": published,
        "fired": total_fired,
        "stopped": bool(stop and stop.is_set()),
    }


def pump_linkage(runtime: Any, bridge: Any) -> int:
    """把落盘队列里未消费的在场/设备健康事件注入总线（计划 §七 卡3 的触发半边）。

    为什么在 tick 线程而不是 MQTT 回调线程：`EventBus` 没有锁，回调里直接 publish 等于第三个线程
    写同一份总线状态；队列把"收"与"消费"隔开，这里每个 tick 扫一次水位线之后的新条目。
    自动化侧用的就是既有的 `on event.<name>` 通道（`ma_presence` / `ma_device_health`），
    **没有新触发类型**——卡1 那条"别另立节点族"的同一课。

    返回注入条数。桥为 None（未开 `AUTOFORGE_MQTT`）时零动作、不抛。
    """
    if bridge is None:
        return 0
    pumped = 0
    for record in bridge.poll_linkage():
        name = getattr(record, "trigger_name", "")
        if not name:
            continue  # 队列里出现没登记事件名的一类：不猜名字，交给判据侧的红
        runtime.publish(BusEvent.custom(name, record.as_trigger_data()))
        pumped += 1
    return pumped


def start_ticker(
    runtime: Any,
    interval_s: float,
    stop: "threading.Event",
    tick_fn: Callable[[], Any] | None = None,
    sidecar_dir: str | None = None,
) -> threading.Thread:
    """后台守护线程：每 `interval_s` 调一次 `runtime.tick()`，驱动 `for`/`wait` 计时。

    sidecar_dir 存在时：写 pending_asks.json（供 DB 轮询）+ 读 answer_inbox/（注回答案）。
    """
    fn = tick_fn or runtime.tick
    sc_dir = Path(sidecar_dir) if sidecar_dir else None
    inbox = sc_dir / "answer_inbox" if sc_dir else None
    if inbox:
        inbox.mkdir(parents=True, exist_ok=True)

    def _write_asks() -> None:
        if not sc_dir:
            return
        try:
            asks = []
            for aid, sess in runtime.executor.pending_asks.items():
                asks.append({
                    "ask_id": aid,
                    "instance_id": sess.instance_id,
                    "node_id": sess.node_id,
                    "room": sess.room,
                    "prompt": sess.prompt,
                    "automation_id": getattr(sess, "automation_id", ""),
                    # 与 /api/asks 同构：spec 为 IR 形态，control 为前端控件元数据
                    "spec": sess.ask_spec.to_dict() if sess.ask_spec else None,
                    "control": (
                        sess.ask_spec.control()
                        if sess.ask_spec
                        else {"widget": "input", "kind": "text", "prompt": sess.prompt}
                    ),
                    # v1.28 R1：在途条仅在"已答未消费"时带值（与 /api/asks 同形）
                    "answered_via": getattr(sess, "answered_via", None),
                })
            out = {
                "asks": asks,
                # v1.28 R1：最近 5 条已应答（正源＝运行期事实旁车；⛔ 不另存一份）
                "answered": recent_ask_answers(getattr(runtime, "store_root", None)),
                "ts": time.time(),
            }
            # 走原子助手：这份文件是 butler 轮询读的待答清单，崩在半截会被读侧
            # 当成「没有待答」而静默丢弃这一轮提问（判据 E，审计 BUG-05）
            atomic_write_text(
                sc_dir / "pending_asks.json",
                json.dumps(out, ensure_ascii=False, indent=2),
            )
        except Exception as exc:
            # R14-01/R14-03 修复：写失败不得静默吞掉，否则 butler 永远读不到待答而静默丢失提问
            logger.warning("PENDING_ASKS_WRITE_FAILED pending_asks 原子写入失败（已落原子临时文件，下次 tick 会重试）: %s", exc)

    # mimo TickSupervisor: fault classification + backoff + health + SAFE HALT
    global _tick_supervisor
    global _ticker_thread
    from .af_time import SystemTimeSource
    _clock = getattr(runtime, "clock", None) or SystemTimeSource()
    supervisor = TickSupervisor(
        clock=_clock,
        policy=default_fault_policy(),
        tick_interval_s=interval_s,
    )
    with _live_state_lock:
        _tick_supervisor = supervisor

    def _loop() -> None:
        _set_tick_exit_reason(TICK_EXIT_RUNNING)
        try:
            while not stop.is_set():
                if stop.wait(interval_s):
                    _set_tick_exit_reason(TICK_EXIT_STOP)
                    break
                # B3-AF-01 + mimo: TickSupervisor 包装，异常分类/退避/SAFE HALT
                # 韧性（审计 AF-第二轮 缺陷2）：整轮包 try/except，任一未捕获异常只记日志并
                # 下一轮重试，不再静默杀死 daemon 线程（否则时间驱动自动化悄然停摆且无解信号）。
                try:
                    outcome = supervisor.run_once(fn)
                    if outcome.status.value == "halted":
                        # D1·C：SAFE HALT 是有意安全闸——标记退出原因，watchdog 绝不自动重启
                        _set_tick_exit_reason(TICK_EXIT_SAFE_HALT)
                        logger.error("tick SAFE HALTED: %s", supervisor.health().halted_reason)
                        break
                    _write_asks()
                    read_answer_inbox(runtime, inbox_dir=inbox)
                except Exception:
                    logger.exception("ticker 循环异常，下一轮重试（线程保活）")
            else:
                # while 条件变 False（stop 被 set）自然结束
                _set_tick_exit_reason(TICK_EXIT_STOP)
        except BaseException:
            # 逃逸出内层 catch 的终止：标记意外，交由 watchdog 自愈（区别于 SAFE HALT）
            _set_tick_exit_reason(TICK_EXIT_UNEXPECTED)
            logger.exception("ticker 线程意外终止")
            raise

    t = threading.Thread(target=_loop, daemon=True)
    with _live_state_lock:
        _ticker_thread = t
    t.start()
    return t


#: 拒绝态应答的 ask_id 去重表：同一 ask_id 只记一条 WARNING，之后降 DEBUG。
#: 有界：最多 `_REJECT_WARNED_MAX` 条、超出按 FIFO 淘汰最早一条——淘汰的代价只是同一 ask_id
#: 再刷一条 WARNING；⛔ 不能让它无限增长（常驻 watch 进程活一整天）。
_REJECT_WARNED: dict[str, None] = {}  # bounded-cache: exempt(拒绝态应答的 ask_id 去重表：FIFO 封顶 `_REJECT_WARNED_MAX` 条、超出即淘汰最早者；上界＝去重窗口内的 ask_id 数，⛔ 不是跨请求缓存，没有 TTL 腿——本表只降噪，丢了也只是多一条 WARNING)
_REJECT_WARNED_MAX = 256


def _quarantine_rejected(f: Path, logger: Any, code: str, ask_id: Any) -> bool:
    """拒绝态应答一次性隔离：移出 `answer_inbox/` 到 `.rejected/`（保留现场不删）。

    2026-11-11 线上日志风暴 F2：拒绝后文件留在原地 ⇒ 下一 tick 原样再来一遍，
    `INBOX_REJECT_STALE` 刷到 26840 条 / 6MB 且**永不收敛**。隔离后同一文件只被读一次。

    返回 True 表示这次该记 WARNING（同一 ask_id 首次）；重复的拒绝降 DEBUG。
    """
    key = str(ask_id or f.name)
    first = key not in _REJECT_WARNED
    if first:
        _REJECT_WARNED[key] = None
        while len(_REJECT_WARNED) > _REJECT_WARNED_MAX:
            _REJECT_WARNED.pop(next(iter(_REJECT_WARNED)))
    else:
        # 同一 ask_id 的重放：降 DEBUG（卡 §F2「后续降 DEBUG 或计数汇总」）——
        # 现场早已保留在 .rejected/，再刷 WARNING 只会把 watch.log 撑爆。
        logger.debug("INBOX_REJECT_REPEAT %s 已在 .rejected/（同 ask_id 重复拒绝降噪）: %s", code, f.name)
    try:
        target_dir = f.parent / ".rejected"
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f.name
        if target.exists():  # 同名（同 ask_id 重放）⇒ 加纳秒戳区分，⛔ 不覆盖既有现场
            target = target_dir / f"{f.stem}.{time.time_ns()}{f.suffix}"
        # 这一站是**纯同盘 rename 挪走已存在的应答文件**：内容一个字节都不写、没有固定名 tmp、
        # 也就没有「第二个写者交错内容被装上」的截断面。而起因恰恰是**保留现场**——改走
        # `af_atomic.atomic_write_text` 会把现场重写成新内容/新 inode，证据链反而失效。
        f.replace(target)  # fixed-tmp: exempt(同盘 rename 挪走已存在的应答文件：内容零字节写入、无固定名 tmp 可交错；改用 atomic_write_text 会重写现场字节，与「保留证据」相悖)
    except Exception:
        # 隔离失败 ⇒ 文件留在扫描目录（下一 tick 再试），但必须留痕：⛔ 静默吞会让风暴看起来"已收口"
        logger.exception("INBOX_QUARANTINE_FAILED %s 隔离失败（文件留在扫描目录，下一 tick 重试）: %s",
                         code, f.name)
    return first


def read_answer_inbox(runtime: Any, inbox_dir: Optional[str] = None) -> None:
    """R-20：读 answer_inbox 并把应答注入 runtime。密钥校验（与 af_api 写侧共享 AUTOFORGE_INBOX_KEY）。

    v2 M3：结构化 answer（AskAnswer dict）走 executor.answer_structured（缺省即拒）；否则走自由文本 answer。
    校验失败/解析失败均不删除文件，保留审批证据链。
    """
    import hashlib
    import hmac
    import logging
    import os
    logger = logging.getLogger("autoforge.live")
    store = getattr(runtime, "store", None)
    if inbox_dir:
        inbox = Path(inbox_dir)
    else:
        root = store.root if store else None
        if not root:
            return
        inbox = Path(root) / "answer_inbox"
    if not inbox.exists():
        return
    key = (os.environ.get("AUTOFORGE_INBOX_KEY") or "").strip()

    #: AF-001：inbox 应答新鲜窗口（秒）。带 ts 的签名文件超过此窗口拒——旧/重放
    #: inbox 文件不再被无限接受。无 ts 字段的旧格式文件一律拒（裸签名已作废）。
    INBOX_MAX_AGE_S = 300.0

    def _expect_sig(ask_id: Any, text: str, room: Any, answer_json: str, ts: Any) -> str:
        # v1.28 R1：签名实现搬到 `af_ask_bridge.sign_answer`（写侧/读侧唯一真源）。
        # ⛔ 本函数只是本文件内的别名，别在这里再写一份 HMAC。
        return _ask_bridge.sign_answer(key, ask_id, text, room, answer_json, ts)

    try:
        for f in sorted(inbox.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    if _quarantine_rejected(f, logger, "INBOX_REJECT_SHAPE", None):
                        logger.warning("inbox reject: 非对象 JSON，已隔离到 .rejected/: %s", f.name)
                    continue
                ask_id = data.get("ask_id") or None
                text = data.get("text", "")
                room = data.get("room")
                answer = data.get("answer")  # v2 M3 结构化应答（AskAnswer dict）；缺省走自由文本
                # v1.28 R1（DCD 裁定 2026-11-04 C4/C5）：小爱腿的投票形状是
                # `answer={"verdict": "yes"|"no"}`（分类归 DB）。它落在被签名的 `answer_json`
                # 里 ⇒ 投票与原文一起受签名保护；读侧**直接采信**，⛔ 不再对 raw_text 分类。
                verdict: str | None = None
                if isinstance(answer, Mapping) and answer.get("verdict") is not None:
                    verdict = str(answer.get("verdict")).strip().lower()
                    if verdict not in _ask_bridge.VERDICTS:
                        if _quarantine_rejected(f, logger, "INBOX_REJECT_BAD_VERDICT", ask_id):
                            logger.warning(
                                "INBOX_REJECT_BAD_VERDICT inbox reject: answer.verdict=%r 不是 yes/no，"
                                "已隔离到 .rejected/: %s ask_id=%r",
                                answer.get("verdict"), f.name, ask_id,
                            )
                        continue
                # v1.28 R1：来源标（xiaomi/webui）。文件回注腿无独立来源语义 ⇒ 缺失按 webui。
                answered_via = _ask_bridge.normalize_answered_via(data.get("via"))
                answer_json = json.dumps(answer or {}, sort_keys=True, ensure_ascii=False)
                sig = str(data.get("sig", "") or "")
                ts = data.get("ts")
                if not key or not isinstance(ts, (int, float)):
                    if _quarantine_rejected(f, logger, "INBOX_REJECT_NO_TS", ask_id):
                        logger.warning(
                            "INBOX_REJECT_NO_TS inbox reject: 缺密钥或无 ts 时间戳（裸签名已作废，旧格式不接受），"
                            "已隔离到 .rejected/: %s ask_id=%r",
                            f.name, ask_id,
                        )
                    continue
                if abs(time.time() - float(ts)) > INBOX_MAX_AGE_S:
                    if _quarantine_rejected(f, logger, "INBOX_REJECT_STALE", ask_id):
                        logger.warning(
                            "INBOX_REJECT_STALE inbox reject: 应答超过新鲜窗口 %.0fs（重放/旧文件），"
                            "已隔离到 .rejected/: %s ask_id=%r ts=%r",
                            INBOX_MAX_AGE_S, f.name, ask_id, ts,
                        )
                    continue
                if not hmac.compare_digest(sig, _expect_sig(ask_id, text, room, answer_json, ts)):
                    if _quarantine_rejected(f, logger, "INBOX_REJECT_BAD_SIGNATURE", ask_id):
                        logger.warning(
                            "INBOX_REJECT_BAD_SIGNATURE inbox reject: 签名缺失或不符，已隔离到 .rejected/: %s ask_id=%r",
                            f.name, ask_id,
                        )
                    continue
                if verdict is not None:
                    # 小爱腿：DB 已分类（C5）⇒ 直通 verdict，⛔ 不二次分类
                    result = runtime.executor.answer(
                        room=room, text=text, ask_id=ask_id,
                        verdict=verdict, answered_via=answered_via,
                    )
                elif answer:
                    # 结构化应答：校验失败按缺省即拒走 no 边（executor 内处理）
                    result = runtime.executor.answer_structured(
                        room=room, payload=answer, ask_id=ask_id, answered_via=answered_via
                    )
                else:
                    result = runtime.executor.answer(
                        room=room, text=text, ask_id=ask_id, answered_via=answered_via
                    )
                if result is not None:
                    f.unlink(missing_ok=True)  # 成功消费后才清理
                    logger.warning(
                        "answer consumed: ask_id=%s room=%s via=%s → inst=%s",
                        ask_id, room, answered_via, result.instance_id,
                    )
                else:
                    # 签名/新鲜度都过、executor 却没收（确定性拒绝）⇒ 隔离，⛔ 不留在扫描目录每 tick 重放
                    if _quarantine_rejected(f, logger, "ANSWER_NOT_CONSUMED", ask_id):
                        logger.warning(
                            "ANSWER_NOT_CONSUMED answer not consumed，已隔离到 .rejected/: ask_id=%s room=%s",
                            ask_id, room,
                        )
            except Exception:
                logger.exception("answer processing failed (保留证据文件): %s", f.name)
                # 不删除文件，保留审批证据链
    except Exception:
        logger.exception("inbox scan failed")

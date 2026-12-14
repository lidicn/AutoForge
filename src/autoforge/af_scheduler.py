"""调度器 —— 4 种 mode + 配额 + 触发匹配（KICKOFF §4.3）。

顺序铁律：**事件到达 → 调度器先做 mode 判断与配额决策 → 实例管理器再执行状态迁移**。

两种 Timer 严格隔离（IR §11）：
- `for=10m`：静态图的**持续条件**，边沿触发 + 持续时长，**条件破坏即取消**（对齐 HA `for:`）
- `wait`：实例级**延时**定时器，到点走 `then` 正常继续（语义拍板 A）
- `ask`：实例级询问定时器，无人应答到点走 `on_timeout` 兜底
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, NamedTuple

logger = logging.getLogger(__name__)

from .af_audit import INSTANCE_DEBOUNCED, INSTANCE_EDGE_HELD, INSTANCE_COOLDOWNED, INSTANCE_REJECTED, QUOTA_EXCEEDED, AuditEvent, AuditLog
from .af_bus import EVENT_ENTITY_PREFIX, BusEvent
from .af_executor import EMIT_TIMER_KIND, NodeExecutor
from .af_instance import Instance, InstanceManager, make_eval_context
from .af_ir import Automation, Graph, Node, Trigger, check_trigger_depth, evaluate
from .af_state import StateProvider, make_resolver
from .af_threshold import crosses, has_threshold, level_holds, previous_state_of
from .af_time import TimeSource, SystemTimeSource, matches_at, parse_duration
from .af_fire_recorder import FireRecorder

__all__ = ["Quota", "Scheduler", "SINGLE", "RESTART", "QUEUED", "PARALLEL", "normalize_trigger"]

SINGLE = "single"
RESTART = "restart"
QUEUED = "queued"
PARALLEL = "parallel"

#: `Scheduler.rejections` 的条数上限。这份是拒绝清单的内存镜像（每次拒绝都同时落审计），
#: 常驻服务里若只增不减就是稳定性审计 BUG-01 那一族的无界增长。
REJECTIONS_MAX = 200

#: `Scheduler._delayed` 的长度上限（裁定 20261011 §3 Q2 乙的延迟回调队列）。
#: 满了不静默淘汰：排队满 ⇒ 抛，调用方（`af_conflict_runtime._on_pending_ready`）本来就带
#: `except` 兜底——它会留 `schedule` 降级痕并退回同步重试，比"重试悄悄消失"诚实。
DELAYED_MAX = 256

#: D10（2026-11-06）：派发冷却期默认 10 分钟。IR 元数据可配（`cooldown`，auto 级覆盖），
#: 配置缺失取此默认。冷却只拦"派发"（spawn），⛔ 不拦触发计数（卡名 AF卡_dispatch_cooldown）。
DEFAULT_COOLDOWN_S = 600.0


@dataclass(frozen=True)
class Quota:
    """并发配额（IR §12-6）。超限拒绝 + 审计，不静默丢弃。"""

    global_limit: int = 100
    per_automation: int = 10
    queue_limit: int = 10


#: 排队事件的归属：`node_id` 是**入队那一刻匹配上的入口节点**。
#: 用 NamedTuple 而非裸元组：本模块刚修掉的缺陷就是"位置索引代替归属"，
#: 元组 `(a, b)` 读起来谁都不知道谁是谁，具名字段才拦得住下一次重犯。
class QueuedTrigger(NamedTuple):
    node_id: str
    event: BusEvent


@dataclass
class _PendingFor:
    """一个尚未满足时长要求的持续条件（`for`）。"""

    automation_id: str
    node_id: str
    entity_id: str
    to: str | None
    started_at: float
    duration: float
    event: BusEvent | None = None
    #: AF-839（2026-12-01）：入口触发本身（group 形状要用它复查「整组条件是否仍成立」）。
    #: 旧实现只拿 `entity_id`/`to` 复查单条状态，group-and 入口的 `to` 恒 None ⇒
    #: `_still_holds` 恒 False ⇒ **`for` 在 group 入口上永远不生效**（卡面 §三「缺则补」）。
    trigger: Any | None = None


@dataclass
class Scheduler:
    graph: Graph
    instances: InstanceManager
    executor: NodeExecutor
    states: StateProvider
    clock: TimeSource = field(default_factory=SystemTimeSource)
    audit: AuditLog = field(default_factory=AuditLog)
    quota: Quota = field(default_factory=Quota)
    fire_recorder: FireRecorder | None = None  # mimo: 当日一次记账落盘，防重启重放
    #: 运行期事实落盘（PM 卡 2026-11-04）：触发计数单一出口记账。可调用对象
    #: `(automation_id, node_id, entity_id, via) -> None`；未注入时零副作用（旧行为）。
    #: 这里用可调用对象而非 RuntimeFacts 实例，避免 scheduler 依赖 store 具体类型、也便于单测。
    runtime_facts: Any | None = None
    #: D10（2026-11-06）：边沿触发的**事实 IO**——`read_last_met(auto_id)->bool|None`（None=无历史）＋
    #: `record_met(auto_id, met: bool)`。由 `af_runtime` 注成 RuntimeFacts 的闭包（落盘持久化）；
    #: 未注入 ⇒ 调度器退回内存 `_last_met`（可单测、重启即空——持久化只在 serve 装配时给）。
    met_io: Any | None = None
    #: AF-PM 裁定 2026-11-13「停用是安全阀，必须即时生效」：启停旁车读口
    #: （`af_watch_toggle.EnabledOverrideGate`）。未注入 ⇒ 零副作用，退回旧行为
    #: （只认内存里 `auto.enabled`）——那正是现场「停用后 19 分钟仍在触发」的形状，
    #: 单测/一次性回放可留空，**serve/watch 装配必须给**（`af_runtime.build_runtime`）。
    disable_gate: Any | None = None

    def __post_init__(self) -> None:
        self._pending: dict[tuple[str, str, str], _PendingFor] = {}
        self._queues: dict[str, deque[QueuedTrigger]] = {}
        self._debounce: dict[tuple[str, str], float] = {}
        self._time_fired: set[tuple[str, str, str]] = set()
        self.rejections: list[str] = []
        self._delayed: list[tuple[float, Callable[[], Any]]] = []  # bounded-cache: exempt(调度器的延迟回调队列，不是缓存：每次 tick 由 `_run_delayed()` 按 deadline 排空，读点就在同方法；上限 `DELAYED_MAX` 走"满了即抛"、由调用方退回同步重试，不静默淘汰待重试项。没有 TTL 腿——到点前把它抹掉等于让一次重试悄悄消失，所以不进 BOUNDED_CACHES 给一条不存在的腿盖章)
        #: D10（2026-11-06）：派发冷却——每个自动化上次成功派发的单调钟时刻。冷却期内再命中
        #: ⇒ 计数照记＋`INSTANCE_COOLDOWNED` 审计、不 spawn（卡名 AF卡_dispatch_cooldown）。
        #: ⛔ 这是内存态（重启即空）：`last_met` 落盘由 `runtime_facts.record_met` 管，
        #: 冷却本身不落盘——重启后首轮无冷却（可接受：冷却只是高频念叨的兜底，边沿触发是主闸）。
        self._cooldown: dict[str, float] = {}  # bounded-cache: exempt(冷却起点：键＝自动化 id，成员数上界＝图里自动化总数（有界），每次派发覆盖写、同 id 不新增键；无 TTL 腿——到点前抹掉会让自动化立刻重派，等于把冷却关了，所以不进 BOUNDED_CACHES 给一条不存在的腿盖章)
        #: D10：内存版 `last_met`（上轮全条件布尔）。`met_io` 未注入（单测/无 store）时用这个；
        #: 注入了 `met_io` ⇒ 读写都走它（`af_runtime` 落盘），本 dict 不参与。
        self._last_met: dict[str, bool] = {}  # bounded-cache: exempt(边沿触发内存 last_met：键＝自动化 id，成员数上界＝图里自动化总数（有界），覆盖写不增长；无 TTL 腿——落盘持久化由 met_io 管，内存版只是 serve 未接线时的单测退回，不配 TTL 语义，所以不进 BOUNDED_CACHES 给一条不存在的腿盖章)

    # ─────────────────────────────────────────────────────────────────
    # 事件入口
    # ─────────────────────────────────────────────────────────────────
    def handle_event(self, event: BusEvent) -> list[Instance]:
        """分发一个状态变更事件，返回本次触发的实例。"""
        fired: list[Instance] = []
        # 停用即时生效（AF-PM 裁定 2026-11-13）：**派发前**先把启停旁车热翻进内存图。
        # 成本≈一次 stat（旁车没变时），换来「停用后的下一次事件就不再派发」——
        # ⛔ 别挪去 tick：事件驱动的派发根本不经过 tick，挪过去就是「等下一次巡检」。
        # 也⛔ 别改成「停用即重启 watch」：那会打断在跑实例、重装部署 IR。
        if self.disable_gate is not None:
            self.disable_gate.apply(self.graph)
        for auto in self.graph:
            if not auto.enabled:
                continue  # v0.6.0 启停：禁用的自动化不注册触发、不派发实例
            for node in auto.entry_nodes():
                trig = node.trigger
                if trig is None:
                    continue
                satisfied = self._satisfied(trig, event)
                if node.for_:
                    self._update_pending(auto, node, event, satisfied)
                elif satisfied:
                    instance = self._try_fire(auto, node, event)
                    if instance is not None:
                        fired.append(instance)
                else:
                    # D10（2026-11-06）：条件**不满**也要推进 `last_met=False`——否则
                    # "条件打破"没被记下，下一次满足就不算跳变沿（先断后立失效）。
                    # 只对 group-and 自动化生效（无该条件层 ⇒ 无"条件维持"语义，不记）。
                    #
                    # AF-769（2026-11-13）：⚠️ 这里**不能**传 `met=False`——本分支的语义是
                    # 「本次事件**不匹配入口触发**」，⛔ 不是「全条件不满」。两者是两件事：
                    #   · 厨房灯变化／自动化自己 emit 的 pass 事件（如 `af_ask_purifier_timeout`）
                    #     ⇒ 不匹配 occupancy 入口触发，但「夜间 ∧ 灯开 ∧ 净化器关」此刻**仍成立**；
                    #   · 只有全条件真被打破（如灯关）时才该记 `False`。
                    # 旧实现把「不匹配」当「不满」硬写 False ⇒ 任何无关事件都把 `last_met` 抹成
                    # False ⇒ 下一次同值重复上报（occupancy on→on，值都没变）被 `_dispatch_allowed`
                    # 判成「不满→满足」跳变沿 ⇒ 重复发问（现场：`af_ask_purifier`/`af_ask_humidifier`
                    # 的 `last_met` 恒 False、`last_dispatched_at` 恒 None，11-12 一天 66 次触发）。
                    # 修法：交给 `_record_met_if_applicable` 现求**真实值**，且**只在「断」时落盘**
                    # ——条件真被打破时它自然返回 False（判据⑤不塌），无 group-and 条件层时返回
                    # None ⇒ 不记（单条 state/event/time 自动化旧行为不变）。
                    #
                    # AF-770（2026-11-13）：769 只撤了「硬写 False」，却把「写 True」留在这里，
                    # 于是从「重复发问」翻成「永不发问」——条件成立期间，无关节事件不停把
                    # `last_met` 刷成 True，真触发到达时 `_dispatch_allowed` 只看到电平维持
                    # `edge_held`（现场 135 次触发 / 0 次派发）。⇒ 「立」这一半⛔ 不在这里记，
                    # 留给真正走到派发闸的 `_dispatch_allowed` 自己记。
                    self._record_met_if_applicable(auto)
        return fired

    def tick(self) -> list[Instance]:
        """时间推进后调用：处理到点的 `for`、定时触发、实例超时与排队。"""
        fired: list[Instance] = []

        # 1) 到点的实例级定时器，按 kind 分派：
        #    - `emit`：延迟发布，到点按 then 继续（不是超时）
        #    - `wait`：语义拍板 A——时间到了走 `then` 正常继续（wait 是"延时"，不是超时）
        #    - `ask`（或未知 kind）：无人应答到点 → `on_timeout` 兜底
        due = self.instances.due_timers()
        logger.debug("[TICK] due_timers=%d instances", len(due))
        for instance in due:
            kind = instance.timer.kind if instance.timer is not None else "timeout"
            logger.debug("[TICK] inst=%s kind=%s node=%s", instance.instance_id, kind, instance.ctx.current_node)
            if kind == EMIT_TIMER_KIND:
                fired.append(self.executor.emit_due(instance))
            elif kind == "wait":
                fired.append(self.executor.resume_then(instance))
            else:
                fired.append(self.executor.timeout(instance))

        # 2) 到点的持续条件 for
        now = self.clock.monotonic()
        for key in list(self._pending):
            pending = self._pending[key]
            if now < pending.started_at + pending.duration:
                continue
            del self._pending[key]
            if not self._still_holds(pending):
                continue  # 条件在到期前已被破坏
            auto = self._find(pending.automation_id)
            if auto is None:
                # 挂起期间该自动化被从 graph 删掉：`graph.get` 是 `self._by_id[id]`，直接
                # KeyError 会冒泡到 tick 的调用方（af_cli 五处／af_live 一处），整个 tick 循环停摆。
                logger.warning(
                    "SCHED_PENDING_AUTO_GONE [TICK] 持续条件到期，但自动化 %s 已不在图里，丢弃这条挂起",
                    pending.automation_id,
                )
                continue
            if not getattr(auto, "enabled", True):
                continue  # 三条触发路径都守 enabled：handle_event／_fire_time_triggers／这里
            instance = self._try_fire(auto, auto.node(pending.node_id), pending.event)
            if instance is not None:
                fired.append(instance)

        # 3) 定时触发（time）
        fired += self._fire_time_triggers()

        # 4) 排队队列出队
        fired += self._drain_queues()

        # 5) 到点的延迟回调（裁定 20261011 §3 Q2 乙：`call_later` 的落地腿）
        self._run_delayed()
        return fired

    def call_later(self, seconds: float, callback: Callable[[], Any]) -> None:
        """把 `callback` 排到 `now + seconds` 之后的那一次 `tick()` 上执行。

        这枚接口早就有人调：`af_conflict_runtime.py:421` 的 `scheduler.call_later(0.0, _retry)`，
        而 `af_runtime_ext.make_later` 按 `("call_later","schedule","add_timer","later")` 四个名字探测
        ——过去四个全不落，于是 `make_later` 恒返 `None`、冲突等待的 `_retry` 在事件栈里同步重入
        （稳定性第三轮 F-07／F-08）。这里刻意**不**用 `asyncio` 的 `loop.call_later`：本仓的 tick 由
        守护线程驱动（`af_live.py`），线程里没有 running loop，用真环就是把"量不出"写成契约。
        """
        if not callable(callback):
            raise TypeError("call_later 的 callback 必须可调用")
        if len(self._delayed) >= DELAYED_MAX:
            raise RuntimeError(
                f"SCHED_DELAYED_QUEUE_FULL 延迟回调队列已达上限 {DELAYED_MAX}，拒绝再排（不静默淘汰已排项）"
            )
        self._delayed.append((self.clock.monotonic() + max(0.0, float(seconds)), callback))

    def _run_delayed(self) -> None:
        """执行到点的延迟回调；单个回调抛穿只留痕，不拖垮本次 tick 与其余回调。"""
        if not self._delayed:
            return
        now = self.clock.monotonic()
        due = [item for item in self._delayed if item[0] <= now]
        if not due:
            return
        # 先摘再跑：回调里重新 `call_later` 不会在同一轮被再次执行（那正是 F-07 的重入形状）。
        self._delayed = [item for item in self._delayed if item[0] > now]
        for _, callback in due:
            try:
                callback()
            except Exception as exc:  # noqa: BLE001 —— 一条回调的失败不该停掉整次 tick
                logger.error(
                    "SCHED_DELAYED_CALLBACK_FAILED 延迟回调抛穿（本次 tick 其余任务继续）：%s", exc
                )

    def trigger(self, automation_id: str, event: BusEvent | None = None) -> Instance | None:
        """手动触发（测试 / 外部调用）：跳过触发匹配，直接走 mode 与配额。"""
        auto = self.graph.get(automation_id)
        entry = auto.entry_nodes()[0]
        return self._try_fire(auto, entry, event)

    # ─────────────────────────────────────────────────────────────────
    # mode 与配额（先决策，再动实例）
    # ─────────────────────────────────────────────────────────────────
    def _find(self, automation_id: str) -> Automation | None:
        """按 id 找自动化，找不到给 None 而不是 KeyError。

        `Graph.get` 走的是 `self._by_id[id]`，而调度器里两处（tick 到期／排空队列）拿着一个
        "注册时还在、现在未必在"的 id——`_drain_queues` 原来写 `graph.get(...)` 之后
        还判 `auto is None`，那道守卫永远不可能为真，是假绿的一种。
        手动触发 `trigger()` 保持抛 KeyError：调用方给错 id 是调用方的错，不该静默。
        """
        try:
            return self.graph.get(automation_id)
        except KeyError:
            return None

    def _try_fire(self, auto: Automation, node: Node, event: BusEvent | None) -> Instance | None:
        key = (auto.id, node.id)
        if node.debounce:
            now = self.clock.monotonic()
            last = self._debounce.get(key)
            if last is not None and (now - last) < parse_duration(node.debounce):
                # P2-4 修复：去抖抑制此前静默 return None，无任何观测记录。
                self.audit.add(
                    AuditEvent(
                        type=INSTANCE_DEBOUNCED,
                        at=self.clock.now(),
                        message=f"自动化 {auto.id} 节点 {node.id} 去抖抑制（{parse_duration(node.debounce)}s 内重复触发）",
                        automation_id=auto.id,
                        node_id=node.id,
                    )
                )
                return None
            self._debounce[key] = now

        active = self.instances.active_of(auto.id)

        if not self._within_quota(auto):
            return None

        mode = auto.mode
        if mode == SINGLE:
            if active:
                self._reject(auto, "single 模式已有实例在跑")
                return None
        elif mode == RESTART:
            # ⚠️ 与 HA 的有意偏离：restart 会触发旧实例 on_cancel（见 docs/HA_SEMANTIC_DIFF.md）
            for old in active:
                self.executor.cancel(old, reason=f"{auto.id} restart")
        elif mode == QUEUED:
            if len(active) >= self.quota.per_automation:
                queue = self._queues.setdefault(auto.id, deque())
                if len(queue) >= self.quota.queue_limit:
                    self._reject(auto, "queued 队列已满")
                    return None
                # 归属节点必须随事件一起排队：queued 模式的语义是"并发满了先排队、
                # 稍后**照原样**执行"，而"原样"包含"是哪个入口点亮的它"。旧实现只存
                # 事件、出队时 `entry_nodes()[0]` 硬取第一个 ⇒ 双入口以上自动化排在
                # 第二个入口的事件会被派到第一个分支（审计 2026-10-28 实测复现：
                # binary_sensor.n 触发的实例起点成了 q1）。
                queue.append(QueuedTrigger(node.id, event or BusEvent.of(node.id, "manual", source="manual")))
                return None
        elif mode == PARALLEL:
            if len(active) >= self.quota.per_automation:
                self._reject(auto, "parallel 达到单条并发上限")
                return None

        # ── D10 第四层闸：边沿触发（主）＋冷却兜底 ──
        # 命中抑制 ⇒ **计数照记**（调 runtime_facts 记账，与 spawn 出口同单源）、不 spawn、审计在案。
        # 分层铁律：计数是事实、派发是决策——抑制只拦派发，⛔ 不拦触发计数（卡名 AF卡_dispatch_cooldown）。
        # ⛔ 只在这里加"派发"闸，不碰装载(archived)/触发(enabled)三层语义（台账 §1.173）。
        _allowed, _why = self._dispatch_allowed(auto)
        if not _allowed:
            # 计数照记（即使不 spawn）：抑制也是"条件又命中了"的事实，别让它从计数里消失。
            self._record_trigger_facts(auto, node, event)
            _ev = INSTANCE_COOLDOWNED if _why == "cooldown" else INSTANCE_EDGE_HELD
            self.audit.add(
                AuditEvent(
                    type=_ev,
                    at=self.clock.now(),
                    message=(f"自动化 {auto.id} 冷却期内命中，不派发（计数照记）" if _why == "cooldown"
                             else f"自动化 {auto.id} 条件持续满足（电平维持），不重复派发（计数照记）"),
                    automation_id=auto.id,
                    node_id=node.id,
                )
            )
            return None

        instance = self.instances.spawn(auto, trigger_event=event)
        instance.ctx.current_node = node.id
        # 运行期事实：真触发成功 spawn 后记账（单一出口，group/state/time/队列排空都汇此处）。
        # 记账失败⛔ 不影响执行：可调用对象内部自吞异常，这里再兜一层防御。
        self._record_trigger_facts(auto, node, event)
        # AF-739（2026-11-07）：**唯一真派发点**——`last_dispatched_at` 只在这里写。
        # 抑制腿（edge_held/cooldown）在上面的闸就 return 了，⛔ 到不了这行。
        self._record_dispatched(auto.id)
        self.executor.run(instance)
        # D10：成功派发 ⇒ 记冷却起点（下一次冷却期的计时基准）。
        self._cooldown[auto.id] = self.clock.monotonic()
        return instance

    def _within_quota(self, auto: Automation) -> bool:
        if self.instances.count_active() >= self.quota.global_limit:
            self.audit.add(
                AuditEvent(
                    type=QUOTA_EXCEEDED,
                    at=self.clock.now(),
                    message=f"全局并发达到上限 {self.quota.global_limit}，拒绝触发 {auto.id}",
                    automation_id=auto.id,
                )
            )
            self._record_rejection(f"global_quota:{auto.id}")
            return False
        return True

    def _record_rejection(self, text: str) -> None:
        """把拒绝原因记进环形清单：超过 `REJECTIONS_MAX` 时从头部丢最旧的。"""
        if len(self.rejections) >= REJECTIONS_MAX:
            del self.rejections[0]
        self.rejections.append(text)

    def _reject(self, auto: Automation, reason: str) -> None:
        self._record_rejection(f"{reason}:{auto.id}")
        logger.info("[SCHED-REJECT] %s: %s", auto.id, reason)
        self.audit.add(
            AuditEvent(
                type=INSTANCE_REJECTED,
                at=self.clock.now(),
                message=f"拒绝触发 {auto.id}：{reason}",
                automation_id=auto.id,
            )
        )

    def _drain_queues(self) -> list[Instance]:
        fired: list[Instance] = []
        for auto_id, queue in list(self._queues.items()):
            if not queue:
                continue
            auto = self._find(auto_id)
            if auto is None or not auto.enabled:
                continue  # v0.6.0 启停：禁用项队列不排空；已删除的同样不排空
            if len(self.instances.active_of(auto_id)) >= self.quota.per_automation:
                continue
            node_id, event = queue.popleft()
            # ⛔ 不许退回 `entry_nodes()[0]`：那正是本缺陷的原始形状。节点查不到
            # （图被换过/手工构造的坏 id）时**可见地丢弃**，而不是静默走错分支。
            node = auto.nodes.get(node_id)
            if node is None or node.kind != "on":
                self._reject(auto, f"排队事件的入口节点 {node_id!r} 已不存在或非 on 节点，丢弃该事件")
                continue
            instance = self._try_fire(auto, node, event)
            if instance is not None:
                fired.append(instance)
        return fired

    # ─────────────────────────────────────────────────────────────────
    # 触发匹配
    # ─────────────────────────────────────────────────────────────────
    def _satisfied(self, trig: Trigger, event: BusEvent, _depth: int = 0) -> bool:
        # F6：这是**每个事件都走一次**的运行期路径，暴露面比保存时校验更宽（第十七轮实测）。
        check_trigger_depth(_depth, "scheduler._satisfied")
        trig = _normalize(trig)
        if trig.type == "group":
            # P1-6：group and 基于状态快照判定（窗口默认 0，严格同时）。
            # 旧实现用同一个 event 匹配所有子 trigger，一个事件只能匹配一个
            # entity_id，导致 and 永远不成立。修复后：对 state 类型子 trigger
            # 查当前状态快照；event 类型仍按事件匹配。
            if trig.op == "and":
                return all(
                    self._group_sub_satisfied(sub, event, _depth + 1) for sub in trig.sources
                )
            # or 保持原逻辑：任一子 trigger 匹配当前事件即成立
            results = [self._satisfied(sub, event, _depth + 1) for sub in trig.sources]
            return any(results)
        if trig.type == "event":
            # v0.4.0 订阅侧：只按事件名**精确**匹配（不支持通配符，KICKOFF §4.1）
            if not trig.event:
                return False
            return event.entity_id == f"{EVENT_ENTITY_PREFIX}{trig.event}"
        if trig.type != "state":
            return False
        if trig.entity_id and trig.entity_id != event.entity_id:
            return False
        # AF-849：数值阈值（above/below）**先于** to/from 分派——三者互斥是 build 闸的
        # 硬约束，这里⛔ 不做"哪个优先"的静默择优（那正是要杀的失效形状）。
        # 判据是「跨过」：需要前值（payload.previous_state 优先，其次 old_state）与新值两端；
        # 任一端非数值 ⇒ False（fail-closed：掉线/unknown 绝不当 0 处理）。
        if has_threshold(trig):
            return crosses(
                previous_state_of(event.payload),
                event.state,
                above=trig.above,
                below=trig.below,
            )
        if trig.to is not None and event.state != trig.to:
            return False
        if trig.from_ is not None and event.payload.get("old_state") != trig.from_:
            return False
        return True

    def _group_sub_satisfied(self, sub: Trigger, event: BusEvent, _depth: int = 0) -> bool:
        """P1-6：group and 的子 trigger 判定——state 类型查状态快照，event 类型按事件匹配。"""
        sub = _normalize(sub)
        if sub.type == "group":
            # 嵌套 group 交回 `_satisfied`：那里同时装着深度预算与 and/or 两种复合口径。
            # 不认这一档就会落到本函数末尾那句"非事件驱动类型 ⇒ False"，于是 `and` 里套
            # `or`（合法 IR，扫描器只查预算不查形状）**条件永远不成立**——静默 False 比报错难查得多。
            return self._satisfied(sub, event, _depth + 1)
        if sub.type == "state":
            if not sub.entity_id:
                return False
            try:
                snap = self.states.snapshot([sub.entity_id])
                current = snap.get(sub.entity_id)
            except Exception:
                return False
            # AF-849：阈值子条件在 group 里按**在位**判（快照求不了"跨过"：没有前值）。
            # 口径与 `af_threshold.level_holds` 同源；非数值 ⇒ False（fail-closed）。
            if has_threshold(sub):
                return level_holds(current, above=sub.above, below=sub.below)
            if sub.to is not None and current != sub.to:
                return False
            if sub.from_ is not None:
                old_state = event.payload.get("old_state") if event.entity_id == sub.entity_id else None
                if old_state is not None and old_state != sub.from_:
                    return False
            return True
        if sub.type == "event":
            if not sub.event:
                return False
            return event.entity_id == f"{EVENT_ENTITY_PREFIX}{sub.event}"
        # time/sun 等非事件驱动类型：在 group and 里无法由事件触发，返回 False
        return False

    def _still_holds(self, pending: _PendingFor) -> bool:
        """到期时复查持续条件是否仍成立（条件破坏即取消）。

        P1-7 修复：`to is None` 时保守返回 False（fail-closed），
        不再 fail-open 当作「仍然成立」。无明确目标态的 for 条件不可靠，
        用户应指定 `to` 才能用持续条件。

        P1-2 修复：`snapshot()` 本身在 `try` 之外会抛 `UnknownEntity`
        （实体被删除/重命名时），冒泡会拖垮整次 tick。此处把快照获取
        一并纳入异常捕获，实体不可见时保守判为「不成立」。
        """
        if pending.to is None and pending.trigger is None:
            return False
        if pending.trigger is not None and has_threshold(pending.trigger):
            # AF-849：阈值入口的 `for`——到期复查看**还在不在阈值那一侧**（在位判据）。
            # ⛔ 不能用 `pending.to`（阈值的 `to` 恒 None ⇒ 旧口径恒 False ⇒ for 永不生效，
            # 与 AF-839 在 group 上踩的是同一个坑）；非数值/掉线 ⇒ 不成立（fail-closed）。
            try:
                snap = self.states.snapshot([pending.entity_id])
                current = snap.get(pending.entity_id)
            except Exception:  # noqa: BLE001
                return False
            return level_holds(
                current,
                above=getattr(pending.trigger, "above", None),
                below=getattr(pending.trigger, "below", None),
            )
        # AF-839（2026-12-01）：group 入口的 `for`——复查**整组条件**当前是否仍成立。
        # 旧口径只看 `pending.to`（单条状态的目标态），而 group-and 入口没有单个 `to`
        # ⇒ 恒 False ⇒ 「条件持续 N 分钟才触发」在 group 形状上从未生效。
        # ⛔ 仍然 fail-closed：求值抛错按「不成立」处理（与下面的 except 同向）。
        if pending.trigger is not None and getattr(pending.trigger, "type", "") == "group":
            try:
                return self._group_currently_met(pending.trigger)
            except Exception:  # noqa: BLE001
                return False
        try:
            snapshot = self.states.snapshot([pending.entity_id])
            return snapshot.get(pending.entity_id) == pending.to
        except Exception:
            return False

    def _update_pending(self, auto: Automation, node: Node, event: BusEvent, satisfied: bool) -> None:
        trig = _normalize(node.trigger) if node.trigger else None
        # AF-849/AF-852：阈值 `for` 的两半必须分开读，⛔ 别混成一个布尔：
        #   · **建 pending 只认跨过**（AF-852 修正：AF-849 第一版按「在位」建 pending ⇒
        #     只要状态在阈值一侧待够时长就触发，**完全不要求跨越**——「低功率持续 N 分钟」
        #     会在待机 1W/2W 抖动里反复误触，与 2026-12-14 误播同一失效方向）；
        #   · **维持/取消认在位**（AF-849 的正确半边：跨过只发生在那一次跃变上，之后同实体
        #     再上报时 `_satisfied` 是 False（没跨过），若拿它撤 pending ⇒ `for` 永不生效；
        #     任一时刻翻回阈值另一侧（或掉线/非数值）⇒ 撤）。
        # 前值缺失时 `_satisfied` 已经 fail-closed 返 False ⇒ 这里不会建 pending（卡面第 3 条）。
        if trig is not None and trig.type == "state" and has_threshold(trig):
            key = (auto.id, node.id, event.entity_id)
            if not level_holds(event.state, above=trig.above, below=trig.below):
                self._pending.pop(key, None)  # 翻回阈值另一侧（或掉线/非数值）→ 取消
                return
            if key in self._pending:
                return  # 已在计时：仍在这一侧就继续等，⛔ 不因「本次没跨过」重置或撤销
            if not satisfied:
                return  # 没跨过 ⇒ **不建 pending**（本卡靶心）
            self._pending[key] = _PendingFor(
                automation_id=auto.id,
                node_id=node.id,
                entity_id=event.entity_id,
                to=None,
                started_at=self.clock.monotonic(),
                duration=parse_duration(node.for_ or "0s"),
                event=event,
                trigger=trig,
            )
            return
        # AF-839（2026-12-01）：group 入口的 `for` 盯的是**整组条件**，不是某一个实体。
        # 旧实现按 `event.entity_id` 各建一条 pending ⇒ 组里任一实体抖动只撤掉它自己那条，
        # 别的实体的计时照跑 ⇒「条件持续 N 分钟」被同一组的无关变化偷跑掉。
        # 所以 group 形状一律用**固定键**（entity_id 空）＋「任一子项不满足 ⇒ 撤整组」。
        if trig is not None and trig.type == "group":
            key = (auto.id, node.id, "")
            if not satisfied:
                for stale in [k for k in self._pending
                              if k[0] == auto.id and k[1] == node.id]:
                    self._pending.pop(stale, None)
                return
            if key in self._pending:
                return
            self._pending[key] = _PendingFor(
                automation_id=auto.id,
                node_id=node.id,
                entity_id="",
                to=None,
                started_at=self.clock.monotonic(),
                duration=parse_duration(node.for_ or "0s"),
                event=event,
                trigger=trig,
            )
            return
        key = (auto.id, node.id, event.entity_id)
        if not satisfied:
            self._pending.pop(key, None)  # 条件破坏 → 取消
            return
        if key in self._pending:
            return
        self._pending[key] = _PendingFor(
            automation_id=auto.id,
            node_id=node.id,
            entity_id=event.entity_id,
            to=node.trigger.to if node.trigger else None,  # type: ignore[union-attr]
            started_at=self.clock.monotonic(),
            duration=parse_duration(node.for_ or "0s"),
            event=event,
            # AF-839：把「入口触发」整份存下来——group 形状到期时要复查整组，
            # 只留 `to` 会让 group-and 入口的 for 恒判「不成立」。
            trigger=_normalize(node.trigger) if node.trigger else None,
        )

    def _auto_currently_met(self, auto: Automation) -> bool | None:
        """D10（2026-11-06）：求自动化**入口触发**的"全条件布尔"——不依赖单个触发事件。

        边沿触发的承重前提：判断"条件从不满→满足的跳变沿"必须用**当前状态**求整组条件，
        而不能只看"这次来的那个事件匹配了没有"。对 AC 这类「六实体任一变化→重查五条件」的
        形状，入口 `on` 节点的 trigger 是 `group and` 五条状态条件——这里对每条子条件
        取当前状态快照判定，返回全布尔。

        返回 `None` = 该自动化**没有 group-and 条件层**（入口是单条状态/event/time/group-or/
        无触发）⇒ 无"条件维持"语义，边沿触发与冷却都不适用，**每次事件命中即派发**（旧行为）。
        返回 `bool` = 有 group-and 条件层，`True`=当前全条件成立。

        ⛔ 这是**决策**（是否在跳变沿派发），与触发计数（`runtime_facts.record_trigger`）分层——
        计数是事实、派发是决策，两边独立（D10 卡 §一）。
        """
        has_group_and = False
        for node in auto.entry_nodes():
            trig = node.trigger
            if trig is None:
                continue
            trig = _normalize(trig)
            if trig.type != "group" or trig.op != "and":
                continue
            has_group_and = True
            try:
                # 每条子条件按当前状态快照判定（state 型查快照；event 型无法由状态求值 ⇒ 保守 False）
                for sub in trig.sources:
                    sub = _normalize(sub)
                    if sub.type == "state":
                        if not sub.entity_id:
                            return False
                        snap = self.states.snapshot([sub.entity_id])
                        current = snap.get(sub.entity_id)
                        # AF-849：阈值子条件按在位判（与 `_group_currently_met` 同源）
                        if has_threshold(sub):
                            if not level_holds(current, above=sub.above, below=sub.below):
                                return False
                            continue
                        if sub.to is not None and current != sub.to:
                            return False
                        if sub.from_ is not None:
                            # from_ 的"前一态"只对事件求值有意义，状态快照没有旧态 ⇒ 保守 False
                            return False
                    elif sub.type == "group":
                        # 嵌套 group：递归求布尔（`_satisfied` 对 group 走快照，这里同口径）
                        if not self._group_currently_met(sub):
                            return False
                    else:
                        # event/time/sun：非状态驱动，无法由当前状态求"持续满足" ⇒ 保守 False
                        return False
                return True
            except Exception:  # noqa: BLE001 —— 求值失败保守判"不满足"（fail-closed，⛔ 不猜）
                # AF-784（2026-11-14）：这段 `except` 修前是**裸吞**——求值炸了与"条件真的
                # 不成立"在盘上完全同形（都是 met=False ⇒ 后续判 `edge_held` ⇒ 静默不派发）。
                # 沿用 AF-771 返工时立的同一枚码（⛔ 不另开新码：这是同一条失败轴的第二、第三站）。
                logger.warning(
                    "SCHED_PREMISE_EVAL_FAILED group-and 段求值失败（按不成立处理⇒不派发）"
                    " auto=%s node=%s",
                    auto.id, node.id, exc_info=True,
                )
                return False
        # 没有任何 group-and 入口触发 ⇒ 再看**条件是不是写在 `if` 节点里**（真实 IR 的常见形状：
        # `on(group or 六实体)` → `if(五条件 and)` → `do`）。这种形状的条件层真实存在，
        # 只是不在入口触发上；不求值它就会 `met=None` ⇒ 边沿/冷却全部落空 ⇒ 用户照样被反复念叨。
        # AF-740（2026-11-07）：第二段**只对「入口触发是 group（or/and）」的 AC 形状**生效——
        # ⛔ 单 state/event/time 入口的 `if` 是"触发后的决策节点"，不是入口条件层（AF-739
        # 判据 L3/L4 依赖这个：on 单条件命中即派发、if 假走 no 边留 instance_no_action）。
        # 若不分形状一律把 if 当入口条件，单-state 入口也会被边沿闸拦"条件不满"⇒ 破坏旧行为。
        has_group_entry = any(
            node.trigger is not None
            and _normalize(node.trigger).type == "group"
            for node in auto.entry_nodes()
        )
        if has_group_entry:
            # AF-766（2026-11-12）：`context` 必须传**当前时间**，⛔ 不能是空字典。
            # 现场：主卧两条主动询问（`af_ask_purifier`/`af_ask_humidifier`）的 `if` 首项是
            # `time_between(context.trigger_time, "21:00", "23:45")`。`make_resolver` 查不到
            # `context.trigger_time` 时抛 `KeyError`，被下面这行的 `except Exception` 吞成
            # `False`（fail-closed）⇒ `_dispatch_allowed` 判 `edge_held` ⇒ **恒定不派发**
            # （生产现场 `trigger_days` 33 次、`last_dispatched_at` 恒 None）。
            # 口径与 `af_instance.py` 的 `ctx.context` 逐字一致：`self.clock.now().isoformat()`
            # ——⛔ 不另造时间源（`time_between` 会把带时区的时间戳归一到家庭时区再取小时）。
            # 语义是「**当前**全条件是否成立」，所以取 now 而非某个历史事件时刻。
            # 构造走 `make_eval_context` 唯一入口（AF-766 收口）：六枚键一枚不缺。
            # ⛔ 不许再手写字典——只补 `trigger_time` 时 `context.trigger_entity_id`
            # （设备健康自动化的标准写法）仍抛 `KeyError`，同一个坑原地复现。
            context = make_eval_context(self.clock.now().isoformat())
            for node in auto.nodes.values():
                if node.kind == "if" and node.expr:
                    try:
                        # AF-771（2026-11-13）：`if` 之外还欠**入口触发自身的状态前提**。
                        # 现场：`af_ask_purifier` 的入口是 `on(group or 人在 to=on)`，条件层
                        # 在 `if`（夜间 ∧ 灯开 ∧ 净化器关）。只求 `if` 时，「人在」这一半
                        # 进了房间就一直成立、离开房间也不会掉——用户 20:27 进屋时灯已连开
                        # 2 小时 ⇒ met 从 18:49 起恒 True ⇒ `_dispatch_allowed` 判电平维持
                        # `edge_held` ⇒ **第二次进屋永远不问**（`last_met` 于 12:27:42.268
                        # 被写成 True，`last_dispatched_at` 仍停在 10:49:39）。
                        # 修法：`met = (入口可快照状态前提成立) ∧ (if 成立)`。前提的"不参与"
                        # 口径（event/time/sun、不带 to/from 的"实体变化"型）见 `_premise_met`。
                        # ⛔ 只在**存在 if 节点**时并入门前提：`on(group or …) → do` 这种
                        # 没有条件层的形状保持旧行为（`met=None` ⇒ 不当边沿闸用），否则
                        # 「(group or …) 只跳到 do」的自动化会被本闸拦成只能派发一次。
                        premise = self._entry_premise_met(auto)
                        if premise is False:
                            return False
                        # AF-784（2026-11-14）：快照集合**剔掉 `event.*` 伪实体**——
                        # 与 `InstanceManager._refresh_snapshot` 逐字同口径（AF-781 的修法）。
                        # `on event "x"` 的 `Trigger.entity_ids()` 会把事件记成 `event.x`
                        # （为跨自动化依赖矩阵看得见事件边），它不属状态域：送进 `snapshot()`
                        # 必抛 `UnknownEntity` ⇒ 整段求值失败 ⇒ met 恒 False ⇒ 判 `edge_held`
                        # ⇒ 「group 入口 ＋ on event 订阅 ＋ if」形状静默永不派发。
                        snap = self.states.snapshot(
                            [e for e in sorted(auto.reads()) if not e.startswith("event.")]
                        )
                        return bool(evaluate(node.expr, make_resolver(snap, {}, context)))
                    except Exception:  # noqa: BLE001 —— 求值失败保守判"不满足"（fail-closed）
                        # AF-784：同上一段——失败⛔ 不许与"条件不成立"同形静默（同一枚码）
                        logger.warning(
                            "SCHED_PREMISE_EVAL_FAILED if 段求值失败（按不满足处理⇒不派发）"
                            " auto=%s node=%s",
                            auto.id, node.id, exc_info=True,
                        )
                        return False
        return None if not has_group_and else True

    def _group_currently_met(self, trig: Trigger, _depth: int = 0) -> bool:
        """D10：嵌套 `group` 的当前状态求值（供 `_auto_currently_met` 递归）。"""
        check_trigger_depth(_depth, "scheduler._group_currently_met")
        trig = _normalize(trig)
        if trig.type != "group":
            # 单条状态子：按快照判
            if trig.type == "state" and trig.entity_id:
                if trig.from_ is not None:
                    return False
                try:
                    snap = self.states.snapshot([trig.entity_id])
                    current = snap.get(trig.entity_id)
                    # AF-849：阈值按在位判（同 `af_threshold.level_holds`，非数值 ⇒ False）
                    if has_threshold(trig):
                        return level_holds(current, above=trig.above, below=trig.below)
                    return trig.to is None or current == trig.to
                except Exception:
                    return False
            return False
        if trig.op == "and":
            return all(self._group_currently_met(sub, _depth + 1) for sub in trig.sources)
        return any(self._group_currently_met(sub, _depth + 1) for sub in trig.sources)

    def _entry_premise_met(self, auto: Automation) -> bool | None:
        """AF-771（2026-11-13）：入口触发自身的「可快照状态前提」是否成立。

        为什么要单独一层：D10 把「条件从不满→满足」当跳变沿，而 `af_ask_purifier` 这类
        `on(group or …) → if(… ) → ask` 形状有**两处**条件——

        · `if` 节点里的决策条件（夜间 ∧ 灯开 ∧ 净化器关）；
        · 入口触发自己的前提（`occupancy to=on` ＝ 人在主卧）。

        旧实现只求 `if`，于是「人在」这一半在进屋那一刻就算 True 并**再也不掉**：
        用户离开房间时客户端不会重算（`if` 里没有 occupancy），met 于是连续为 True，
        再进屋时 `_dispatch_allowed` 只剩「电平维持」`edge_held`。AF-770 修的是「沿被
        无关事件吃掉」，本卡修的是**「沿根本没断过」**——两者症状同为「不派发」，成因相反。

        返回：
        - `True`／`False` = 至少有一个入口提供了可快照前提，且 or/and 聚合得出结论；
        - `None` = **没有任何入口能提供前提**（全是 event/time/sun 或"实体变化"型，
          或根本没有 group 入口）⇒ 调用方⛔ 不得据此抑制，退回「只看 if」的旧行为。

        多个入口节点之间按 or 聚合（与 `_group_currently_met` 对 `group or` 的口径一致：
        任一入口活跃即算活跃）——我们没有「本次是哪个入口点燃的」这个信息，`any` 是唯一
        可保守成立的聚合方式。
        """
        verdicts: list[bool] = []
        for node in auto.entry_nodes():
            trig = node.trigger
            if trig is None:
                continue
            trig = _normalize(trig)
            if trig.type != "group":
                continue
            val = self._premise_met(trig, 0)
            if val is not None:
                verdicts.append(val)
        if not verdicts:
            return None
        return any(verdicts)

    def _premise_met(self, trig: Trigger, _depth: int) -> bool | None:
        """AF-771：递归求「这个触发源当前是否成立」，`None` = 该项**不参与**前提。

        与 `_group_currently_met` 同口径求值，但多一个第三态：那里只能返回 bool，
        于是 `event`/`time`/`sun` 只能塌成 `False`（对 `and` 组是对的：事件型条件无法由
        状态快照证明成立；对 `or` 入口就会把「另一个 source 本来是 active 的」也算成不满）。
        在这里，**求不出的项一律"不参与"，⛔ 不当成"不成立"**：

        - `state` 带 `to` ⇒ 快照比对（本例 `occupancy == "on"`）；
        - `state` 带 `from` ⇒ **`None`（不参与）**。快照只有"现在是什么"，没有"前一态是
          什么"——⛔「无法证明」不等于「已证明不成立」，把这两者混成 `False` 会把整条自动化
          钉死。现场教训（AF-PM 2026-11-13 21:4x 打回的 P0）：`af_db_ask_test` v4 入口是
          `group or [occupancy to=on from=off, 电脑开关 to=on from=off]`，两个 source 都带
          `from` ⇒ 若这里返 `False`，两个都 False ⇒ `any` 得 False ⇒ premise=False ⇒
          `_auto_currently_met` 恒 False ⇒ `not met` 判 `edge_held` ⇒ **这条在跑、历史上
          成功应答过的自动化被静默打成"永不派发"**（修好主卧双图、打死书房测试图，同一类
          症状换了个受害者）。⇒ 求不出的项一律不参与，⛔ 不许拿它拦人。
          注意 `from` 与 `to` 同时存在时也整个不参与（⛔ 不"只看 to"：那会改变
          `af_db_ask_test` 的断沿口径——见回执里 4 条现役 IR 的对照读数）；
        - `state` **不带 `to`/`from`**（"实体变化"型触发）⇒ `None`（无前提可言，
          ⛔ 不为它去查快照：这类 source 本来就只按事件边沿触发）；
        - `event`／`time`／`sun` ⇒ `None`（同现行为，不参与）；
        - `group` ⇒ 递归后按 `op` 聚合（`and` ⇒ 全部成立，其余按 `or` ⇒ 任一成立；
          聚合前把 `None` 摘掉，全 `None` ⇒ `None`）；
        - 求值异常 ⇒ `False`（fail-closed，与卡面 §三 细则 4 一致）。
        """
        check_trigger_depth(_depth, "scheduler._premise_met")
        trig = _normalize(trig)
        if trig.type == "state":
            if trig.from_ is not None:
                # AF-PM 2026-11-13 21:4x 打回 P0：这里⛔ 不能返 False。
                # 「快照证明不了前一态」≠「已证明前提不成立」。`af_db_ask_test` v4 入口两个
                # source 全是 `to=on from=off`，若返 False ⇒ premise 恒 False ⇒ 那条在跑、
                # 成功应答过的自动化被静默打死（永不派发）。⇒ 与 event/time/sun 同档：
                # 不参与前提，退回「只看 if」的旧行为。
                return None
            if trig.to is None and not has_threshold(trig):
                # "实体变化"型触发：没有可比对的目标态 ⇒ 不参与前提
                return None
            if not trig.entity_id:
                return False
            try:
                snap = self.states.snapshot([trig.entity_id])
            except Exception:  # noqa: BLE001 —— 求值失败保守"不成立"（fail-closed）
                # AF-771 返工（AF-PM 2026-11-13 裁定「采纳」）：**只有**这条异常分支落痕。
                # 为什么要留：前提求值失败会被 fail-closed 判成"前提不成立" ⇒ 整条自动化
                # 静默不派发（现场症状与 AF-771 修复的缺陷**同形**：不进不出、没有任何读数）。
                # 正常路径不落痕——`None`（不参与）与 `False`（确凿不成立）都是**正常结论**，
                # 每次都记会把日志刷满，也就看不出真正的异常。
                # 介入=需人介入：`UnknownEntity` 说明实体被改名/删除（因果链对不上），
                # 别的异常说明状态源本身坏了；两种都得有人来看，⛔ 不许静默降级成"条件不满足"。
                logger.warning(
                    "SCHED_PREMISE_EVAL_FAILED 入口前提求值失败（按前提不成立处理⇒不派发）"
                    " entity=%s to=%s",
                    trig.entity_id, trig.to, exc_info=True,
                )
                return False
            # AF-849：阈值入口的前提＝"当前仍在阈值那一侧"（快照可证，非数值 ⇒ 不成立）。
            # ⛔ 不返 None（"不参与"）：阈值是**可快照证明**的前提，放它不参与会把
            # 「照度低于 20 才开灯」这种入口的沿判成恒活跃（AF-771 那一类"沿不断"）。
            if has_threshold(trig):
                return level_holds(
                    snap.get(trig.entity_id), above=trig.above, below=trig.below
                )
            return snap.get(trig.entity_id) == trig.to
        if trig.type != "group":
            # event/time/sun：非状态驱动，无法由当前状态求值 ⇒ 不参与前提
            return None
        parts = [
            v for v in (self._premise_met(sub, _depth + 1) for sub in trig.sources)
            if v is not None
        ]
        if not parts:
            return None
        return all(parts) if trig.op == "and" else any(parts)

    # ─────────────────────────────────────────────────────────────────
    # D10：边沿触发的 last_met 事实存取（met_io 落盘 / 内存退回）
    # ─────────────────────────────────────────────────────────────────
    def _read_last_met(self, auto_id: str) -> bool | None:
        """读上轮全条件布尔。`met_io` 注入（serve）⇒ 走落盘；否则内存 dict。"""
        if self.met_io is not None:
            try:
                read = getattr(self.met_io, "read_last_met", None)
                return read(auto_id) if callable(read) else None
            except Exception:  # noqa: BLE001 —— 读失败保守"无历史"（None），不阻塞派发
                return None
        return self._last_met.get(auto_id)

    def _record_met(self, auto_id: str, met: bool) -> None:
        """记本轮全条件布尔。`met_io` 注入 ⇒ 走落盘；否则内存 dict。"""
        if self.met_io is not None:
            try:
                rec = getattr(self.met_io, "record_met", None)
                if callable(rec):
                    rec(auto_id, met)
                return
            except Exception:  # noqa: BLE001 —— 记失败不影响派发（落盘是决策的留痕，不是闸）
                return
        self._last_met[auto_id] = met

    def _record_dispatched(self, auto_id: str) -> None:
        """AF-739（2026-11-07）：记**真派发**时刻——只在 spawn 出实例那一刻调（唯一调用点）。

        与 `_record_met`（条件布尔，每轮都记）分开：旧实现把 met=True 顺带写成「已派发」，
        边沿抑制的那一轮也刷新时间戳 ⇒ 盘上出现"派发过"而实际零执行（AF-739 根因）。
        ⛔ 只在 spawn 后调；抑制腿（edge_held／cooldown）⛔ 不调。
        """
        if self.met_io is not None:
            try:
                rec = getattr(self.met_io, "record_dispatched", None)
                if callable(rec):
                    rec(auto_id)
                return
            except Exception:  # noqa: BLE001 —— 记账失败不影响派发（同 _record_met 口径）
                return
        # 无 met_io（内存档）：没有"派发时刻"的落盘点，⛔ 不假装记上了

    def _record_met_if_applicable(self, auto: Automation) -> None:
        """D10：只有**带 group-and 条件层**的自动化才记 `last_met`（其余无"条件维持"语义）。

        记的是 `_auto_currently_met(auto)` 的**真实求值**——「当前全条件是否成立」，
        ⛔ 不再接受调用方传入的 `met`。

        AF-769（2026-11-13）根因：旧签名 `(*, met: bool)` 让调用方硬写 `met=False`，而唯一
        调用点 `handle_event` 的 else 分支语义是「本次事件**不匹配入口触发**」——**不等于**
        「全条件不满」（语义差逐条写在 `handle_event` 的 else 分支注释里）。于是任何无关事件
        （厨房灯、自动化自己 emit 的 pass 事件）都把 `last_met` 抹成 False，下一次同值重复
        上报就被 `_dispatch_allowed` 判成「不满→满足」跳变沿，重复发问。

        AF-770（2026-11-13）根因：769 只修掉了「硬写 False」，把「写 True」留了下来——
        条件成立期间，家里每秒几十条无关事件会不断把 `last_met` 刷成 `True`，等真正的
        `occupancy → on` 到达时 `_dispatch_allowed` 看到 `prev is True` ⇒ 判成电平维持
        `edge_held` ⇒ **永不派发**（现场：`af_ask_purifier` 135 次触发 / `af_ask_humidifier`
        40 次触发，两条 `last_dispatched_at` 均 None）。

        所以本方法**只在「断」这一刻落盘**：

        - `current is False` ⇒ 记 `False`（条件真被打破，先断后立靠它；AF-769 L5 腿不变）。
        - `current is True`  ⇒ **不落盘**——「立」这一半留给真触发去吃：`_dispatch_allowed`
          在真正走到派发闸时会用同一份求值自己 `_record_met(True)`。⛔ 若在这里写 True，
          无关节事件就把沿提前吃掉，真触发到达时只剩「电平维持」。
        - `current is None`  ⇒ 无 group-and 条件层，不记（单条 state/event/time 旧行为不变）。
        """
        current = self._auto_currently_met(auto)
        if current is None:
            return
        if current is False:
            self._record_met(auto.id, False)

    def _record_trigger_facts(self, auto: Automation, node: Node, event: BusEvent | None) -> None:
        """D10：触发计数记账的**唯一实现点**（spawn 出口与抑制腿共用，⛔ 不各写一份）。

        计数是事实、派发是决策（D10 卡 §一）：抑制（边沿维持/冷却）也要照记，
        所以两处都调这里。记账失败⛔ 不影响调度：吞成一行 warning（与 approve 审计同口径）。
        """
        if self.runtime_facts is None:
            return
        try:
            trig = getattr(node, "trigger", None)
            via = getattr(trig, "type", "") or ("queued" if event is None else "")
            self.runtime_facts(
                auto.id, node.id,
                (event.entity_id if event is not None else ""),
                via,
            )
        except Exception:  # noqa: BLE001 —— 记账绝不许弄死调度（吞但不静默）
            logger.warning(
                "RUNTIME_FACTS_TRIGGER_FAILED 触发记账失败（不影响执行） auto=%s node=%s",
                auto.id, node.id, exc_info=True,
            )

    def _cooldown_seconds(self, auto: Automation) -> float:
        """D10：冷却期解析——IR 元数据可配（`cooldown`），缺失取默认 10 分钟。"""
        meta = getattr(auto, "raw", {}) or {}
        raw = meta.get("cooldown") if isinstance(meta, Mapping) else None
        if raw is not None:
            try:
                val = float(raw)
                if val >= 0:
                    return val
            except (TypeError, ValueError):
                pass
        return DEFAULT_COOLDOWN_S

    def _in_cooldown(self, auto_id: str, now: float, cooldown: float) -> bool:
        """D10：该自动化是否仍在冷却期（距上次成功派发 < cooldown）。"""
        last = self._cooldown.get(auto_id)
        return last is not None and (now - last) < cooldown

    def _dispatch_allowed(self, auto: Automation) -> tuple[bool, str]:
        """D10 主闸：边沿触发（条件不满→满足才派发）＋冷却兜底。

        返回 `(allowed, why)`：`allowed=False` 时 `why` 是抑制原因
        （`edge_held`＝条件持续满足电平维持／`cooldown`＝冷却期内）。
        触发计数照记（调用方在 spawn 出口记）——**计数是事实、派发是决策**。

        ⛔ 仅对**有 group-and 条件层**的自动化生效（AC 这类"条件维持"形状）。
        入口是单条状态/event/time/group-or/无触发 ⇒ `_auto_currently_met` 返 None ⇒
        无"条件维持"语义，**每次事件命中即派发**（旧行为，不施加边沿/冷却）。

        ⚠️ 这是**第四层闸**（装载=archived／触发=enabled／派发=本闸／执行）。
        只在本函数加"派发"闸，⛔ 不碰 watch 装载/触发三层闸语义（台账 §1.173）。
        """
        # 边沿主路（优先）：求当前全条件布尔，只有 不满→满足 的跳变沿才派发。
        # 条件仍全满足（上轮已 True）⇒ 电平维持，最直接的主语义抑制。
        met = self._auto_currently_met(auto)
        if met is None:
            # 无 group-and 条件层 ⇒ 不适用边沿/冷却（无"条件维持"语义），直接放行
            return True, ""
        prev = self._read_last_met(auto.id)
        self._record_met(auto.id, met)
        if met and prev:
            # 条件持续满足（上轮已 True）：电平维持 ⇒ 不重派（判据①边沿主路，优先级最高）
            return False, "edge_held"
        if not met:
            # AF-740（2026-11-07）：条件**不满** ⛔ 不派发。D10 边沿语义是
            # "不满→满足的跳变沿才派发"——met=False（无论上轮是 True/False/None 首次）
            # 都不是跳变沿，条件未成立就 spawn 会白记 last_dispatched_at、executor 走 no 边
            # 零动作收尾（现场实证：v6 温度 26.5<28.5 时 last_dispatched_at 被反复推进、
            # 审计 instance_no_action）。这是电平维持的另一半：不满维持同样不该重派。
            return False, "edge_held"
        # met=True and not prev（跳变沿）或 prev=None（首次满足）⇒ 落到冷却兜底
        # 冷却兜底（只对 group-and 自动化）：新回合来得太快 ⇒ 仍不派发
        cooldown = self._cooldown_seconds(auto)
        now = self.clock.monotonic()
        if self._in_cooldown(auto.id, now, cooldown):
            return False, "cooldown"
        return True, ""

    def _fire_time_triggers(self) -> list[Instance]:
        fired: list[Instance] = []
        # B3-AF-04: local time for hhmm (user writes at:07:00 meaning local)
        now = getattr(self.clock, 'local_now', self.clock.now)()
        today = now.date().isoformat()
        # P1-1 修复：_time_fired 按 (auto,node,date) 累加，跨天不清理会无限增长。
        # 每次进入时剔除非今日的桶（集合很小，开销可忽略）。
        if self._time_fired:
            self._time_fired = {m for m in self._time_fired if m[2] == today}
        for auto in self.graph:
            # P1-5 修复：停用的自动化不触发时间事件
            if not getattr(auto, "enabled", True):
                continue
            for node in auto.entry_nodes():
                trig = node.trigger
                if trig is None or trig.type != "time":
                    continue
                # AF-780（2026-11-14）：判定**只走** `matches_at`（与 build 闸同一份校验器）。
                # 修前这里是 `trig.at != f"{now.hour:02d}:{now.minute:02d}"` 的裸字符串比对：
                # 建图闸放行 `07:30:00`／`sunrise` 时，两串永不可能相等 ⇒ 这条自动化
                # **一次都不会触发**，而 build/仿真全绿（假绿通道）。
                # ⇒ 校验失败⛔ 不许静默 `continue`：留一条具名 warning，让"盘上这条永远不响"
                # 变成看得见的读数（build 闸已挡住，这里是二道防线：旧归档可能先于闸入库）。
                try:
                    if not matches_at(now, trig.at):
                        continue
                except ValueError as exc:
                    logger.warning(
                        "SCHED_TIME_AT_INVALID time 触发 at 不合法，本次跳过该节点"
                        "（build 闸已挡新归档；这条是旧归档的二道防线） auto=%s node=%s at=%r err=%s",
                        auto.id, node.id, getattr(trig, "at", None), exc,
                    )
                    continue
                rule_key = f"{auto.id}:{node.id}"
                # AF-847（2026-12-12）：`when.weekdays` 此前是静默失效的键（写在订单/草稿上
                # 没人读）。这里在钟点命中之后再加一道星期过滤：0=周一 … 6=周日（Python
                # `date.weekday()` 同义）；`None`/空数组＝全周。⛔ 不命中就 `continue`，
                # 不记 fire（当天该不响就不响，不是失败）。
                if trig.weekdays is not None and now.weekday() not in trig.weekdays:
                    continue
                # mimo FireRecorder: 落盘记账防重启重放；无 recorder 时回退内存态
                if self.fire_recorder is not None:
                    lease = self.fire_recorder.try_begin(rule_key)
                    if lease is None:
                        continue
                    instance = self._try_fire(auto, node, None)
                    if instance is not None:
                        lease.confirm(instance.instance_id)
                        fired.append(instance)
                    else:
                        lease.release()  # B3-AF-03: 失败释放，当天可重试
                else:
                    mark = (auto.id, node.id, today)
                    if mark in self._time_fired:
                        continue
                    instance = self._try_fire(auto, node, None)
                    if instance is not None:
                        # B3-AF-03: mark after successful fire (was mark-then-fire)
                        self._time_fired.add(mark)
                        fired.append(instance)
        return fired

    # ─────────────────────────────────────────────────────────────────
    def pending_for(self) -> list[dict[str, Any]]:
        """当前挂起的持续条件（便于测试与观测）。"""
        now = self.clock.monotonic()
        return [
            {
                "automation_id": p.automation_id,
                "node_id": p.node_id,
                "entity_id": p.entity_id,
                "elapsed_s": round(now - p.started_at, 3),
                "required_s": p.duration,
            }
            for p in self._pending.values()
        ]


def normalize_trigger(trig: Trigger) -> Trigger:
    """把 `sun` 触发归一化为 `sun.sun` 的状态触发。

    语义等价（日落 = sun.sun 变为 below_horizon），好处是不用为太阳历单独写一套分支，
    真 vhass 下 `sun.sun` 由 HA 原生太阳历组件驱动。
    """
    if trig.type != "sun":
        return trig
    # P1-8 修复：offset 字段透传，不丢弃（state 类型暂不消费，但信息保留）
    return Trigger(
        type="state",
        entity_id="sun.sun",
        to="below_horizon" if trig.event == "sunset" else "above_horizon",
        offset=trig.offset,
    )


# 内部别名（保持调用点简短）
_normalize = normalize_trigger

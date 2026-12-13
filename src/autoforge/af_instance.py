"""实例管理器 —— 状态机 / 上下文 / 快照 / vars（KICKOFF §4.4，IR §3）。

状态机：`created → active → suspended → active … → done | cancelled | failed | expired`
**非法迁移直接抛异常**（不静默吞掉，否则图与运行时会悄悄漂移）。

两条硬约束：
1. **上下文必须可 JSON 序列化**——禁止存闭包 / Socket / 生成器（G1 每次状态变更都自检一次）
2. **快照 = 求值段**——恢复时**新建**快照并丢弃旧的；`do` 结果只写 `vars`，不回写快照
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Iterator, Mapping

from .af_audit import INSTANCE_EXPIRED, AuditEvent, AuditLog
from .af_ir import Automation, VarDecl
from .af_state import Snapshot, StateProvider, UnknownEntity
from .af_time import TimeSource, SystemTimeSource

__all__ = [
    "CREATED",
    "ACTIVE",
    "SUSPENDED",
    "DONE",
    "CANCELLED",
    "FAILED",
    "EXPIRED",
    "TERMINAL_STATES",
    "IllegalTransition",
    "InstanceTimer",
    "InstanceContext",
    "Instance",
    "InstanceManager",
    "DEFAULT_TTL_SECONDS",
    "TRIGGER_FLAT_KEYS",
    "make_eval_context",
    "SET_RUNTIME_FUNCTIONS",
    "TEMPLATE_NOW_TOKEN",
    "is_runtime_operand",
    "check_runtime_operand",
    "render_runtime_operand",
    "use_instance_now",
    "instance_context",
]

CREATED = "created"
ACTIVE = "active"
SUSPENDED = "suspended"
DONE = "done"
CANCELLED = "cancelled"
FAILED = "failed"
EXPIRED = "expired"

TERMINAL_STATES = frozenset({DONE, CANCELLED, FAILED, EXPIRED})

#: 状态迁移白名单（IR §3）
_ALLOWED: dict[str, frozenset[str]] = {
    CREATED: frozenset({ACTIVE, CANCELLED, FAILED, EXPIRED}),
    ACTIVE: frozenset({SUSPENDED, DONE, CANCELLED, FAILED, EXPIRED}),
    SUSPENDED: frozenset({ACTIVE, DONE, CANCELLED, FAILED, EXPIRED}),
    DONE: frozenset(),
    CANCELLED: frozenset(),
    FAILED: frozenset(),
    EXPIRED: frozenset(),
}

#: 实例存活上限（IR §3 / §12-6）
DEFAULT_TTL_SECONDS = 24 * 3600

#: 单实例 trace 保留条数（DCD 裁定 20261006 §二 问题二 · B 档）。
#: 与 `MAX_SEGMENTS_PER_INSTANCE`（1000）同量级：够诊断"这个实例转过的最后一段路径"，
#: 又不让 trace 随段数无界增长——`trace` 是随实例持久化往返的（`to_dict()` 整份放进去），
#: 不是纯内存调试尾巴。丢掉的数量记进 `InstanceContext.trace_dropped`，"被丢了 k 条"本身可见。
MAX_TRACE_ENTRIES = 1000


class IllegalTransition(Exception):
    """非法状态迁移。故意抛异常而不是静默忽略。"""


# ─────────────────────────────────────────────────────────────────────
# 上下文
# ─────────────────────────────────────────────────────────────────────


@dataclass
class InstanceTimer:
    """实例级定时器（`wait` / `ask` 超时）。**与 `for` 持续条件是两套原语**（IR §11）。"""

    node_id: str
    due_at: float  # monotonic
    kind: str = "timeout"

    def remaining(self, now: float) -> float:
        return max(0.0, self.due_at - now)

    def to_dict(self, now: float) -> dict[str, Any]:
        return {"node": self.node_id, "remaining_s": round(self.remaining(now), 3), "kind": self.kind}


@dataclass
class InstanceContext:
    """实例上下文——**必须可 JSON 序列化**（IR §3）。"""

    instance_id: str
    automation_id: str
    version: int = 1
    mode: str = "single"
    current_node: str = ""
    state: str = CREATED
    snapshot: dict[str, Any] = field(default_factory=dict)
    vars: dict[str, Any] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)
    timers: list[dict[str, Any]] = field(default_factory=list)
    created_at: str = ""
    trace: list[dict[str, Any]] = field(default_factory=list)
    #: DCD 裁定 20261006 §二 问题二：被截断丢掉的旧 trace 条数——"丢了 k 条"本身要可见（铁律 #5）
    trace_dropped: int = 0
    #: DCD 裁定 20261006 §二 问题一：跨段累计段数 / 步数。`run()` 里的 `steps` 是**段内**局部量，
    #: 每段归零；`wait → do → wait` 那种经挂起点的环是合法 IR（静态扫描只给 WARNING），
    #: 所以封顶必须记在实例上而不是段里，且这两个数要能随实例持久化往返。
    segments: int = 0
    steps: int = 0
    #: 告警只在首次越档时发一次：否则 2000 段会刷出 1000 条 WARNING + 1000 条审计事件
    cap_warned: bool = False
    #: AF-739（2026-11-07）：本实例**真下发过几次动作**（`_do` 真调用适配器那一刻 +1）。
    #: 存在的理由＝"spawn 后什么都没发生"必须可分：v1.27.0 线上出现过
    #: 「派发记录在案（last_dispatched_at）＋空调没动＋没有播报＋trial 未动」——实例到底
    #: 是没跑、跑空、还是被静默终止，当时**盘上零痕迹**（实例只存内存、无生命周期日志）。
    #: 有了这个计数，实例终态时 `actions==0` 且图里确有 `do` 节点 ⇒ 落一条
    #: `instance_no_action` 审计，把"派发过但零动作"从假设变成读数。
    actions: int = 0
    #: AF-742（2026-11-08）：本实例**失败过几次动作**（`ACTION_FAILED` 那条路＋软失效＋调用抛错）。
    #: 存在的理由＝终态读数分不清「干净完成」与「短路完成」：现场 2026-11-08 02:01
    #: `complete actions=1` 看上去像"一次动作就结束了"，实际是 d2 `climate.set_temperature`
    #: 失败→`on_error` 短路到 `p1`（跳过 e1 播报）。只有 `actions` 一个数读不出这件事。
    #: 与 `actions` 分开记：`actions` 是**交出去几次**（事实），`failed_actions` 是**其中几次失败**
    #: （也是事实），两者都不是决策，⛔ 不参与边选择。
    failed_actions: int = 0
    #: v0.9.0 实例归属：创建/持有本实例的进程身份（owner_id()），恢复仲裁用
    owner: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id,
            "automation_id": self.automation_id,
            "version": self.version,
            "mode": self.mode,
            "current_node": self.current_node,
            "state": self.state,
            "snapshot": self.snapshot,
            "vars": self.vars,
            "context": self.context,
            "timers": self.timers,
            "created_at": self.created_at,
            "trace": self.trace,
            "trace_dropped": self.trace_dropped,
            "segments": self.segments,
            "steps": self.steps,
            "cap_warned": self.cap_warned,
            "owner": self.owner,
            "actions": self.actions,  # AF-739：真下发次数要随实例持久化往返（重启后仍可判"零动作"）
            # AF-742：失败动作计数随实例往返——终态读数要能分「干净完成」与「短路完成」
            "failed_actions": self.failed_actions,
        }


@dataclass
class Instance:
    """运行实例 = 上下文 + 活的快照对象 + 定时器。"""

    ctx: InstanceContext
    automation: Automation
    snapshot: Snapshot | None = None
    timer: InstanceTimer | None = None
    created_monotonic: float = 0.0

    @property
    def instance_id(self) -> str:
        return self.ctx.instance_id

    @property
    def state(self) -> str:
        return self.ctx.state

    @property
    def is_terminal(self) -> bool:
        return self.ctx.state in TERMINAL_STATES

    @property
    def current_node_id(self) -> str:
        return self.ctx.current_node

    def trace(self, node_id: str, note: str = "") -> None:
        self.ctx.trace.append(
            {"node": node_id, "note": note, "state": self.ctx.state, "at": _utc_now_iso()}
        )
        # 裁定 §二 问题二 B 档：保最近 N 条 + 把"被丢了 k 条"记进 trace_dropped。
        # 不用 deque(maxlen)：那边 `del [0]` 会抛，且老记录直接不可追溯（裁定驳回了 A 档）。
        overflow = len(self.ctx.trace) - MAX_TRACE_ENTRIES
        if overflow > 0:
            del self.ctx.trace[:overflow]
            self.ctx.trace_dropped += overflow

    def to_dict(self) -> dict[str, Any]:
        """序列化自检：上下文必须可 JSON 序列化（防闭包 / Socket / 生成器混入）。

        P2-3 修复：移除 `default=str`。原写法会把不可序列化对象**静默字符串化**
        （如 canary 挂起的 `(wrapped, adapter)` 元组），上线后序列化"成功"但恢复时
        解包崩溃、回滚静默失效。改为严格序列化——一旦混入非 JSON 对象，立刻抛异常
        （fail-fast），把问题暴露在测试/启动阶段而非运行时。
        """
        return json.loads(json.dumps(self.ctx.to_dict(), ensure_ascii=False))


# ─────────────────────────────────────────────────────────────────────
# 管理器
# ─────────────────────────────────────────────────────────────────────


class InstanceManager:
    """实例的生老病死。配额与 mode 由 `af_scheduler` 决定，这里只做状态迁移。"""

    def __init__(
        self,
        state_provider: StateProvider,
        clock: TimeSource | None = None,
        audit: AuditLog | None = None,
        *,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
    ):
        self.states = state_provider
        self.clock = clock or SystemTimeSource()
        self.audit = audit if audit is not None else AuditLog()
        self.ttl_seconds = ttl_seconds
        self._instances: dict[str, Instance] = {}
        #: 状态变更回调（Runtime 用它把 persist=true 的实例落盘 / 终态清除）
        self.on_change: Callable[[Instance], None] | None = None
        #: 实例创建回调（Runtime 用它累加执行次数）
        self.on_spawn: Callable[[Instance], None] | None = None
        #: 实例终态回调（Runtime 用它累加成功 / 失败；state 为 DONE / FAILED 之一）
        self.on_terminal: Callable[[Instance, str], None] | None = None
        #: AF-746（2026-11-08）：持久变量 IO —— Runtime 注入，None＝未接线（旧行为）。
        #: 读 `(automation_id) -> {名: 值}`；写 `(automation_id, 名, 值) -> None`。
        #: ⛔ 本模块不 import store：落点由注入的闭包决定（模型层保持零存储依赖）。
        self.var_loader: Callable[[str], Mapping[str, Any]] | None = None
        self.var_writer: Callable[[str, str, Any], None] | None = None

    # ── 查询 ──────────────────────────────────────────────────────────
    def get(self, instance_id: str) -> Instance:
        return self._instances[instance_id]

    def all(self) -> list[Instance]:
        return list(self._instances.values())

    def active_of(self, automation_id: str) -> list[Instance]:
        return [
            i
            for i in self._instances.values()
            if i.ctx.automation_id == automation_id and i.ctx.state in (ACTIVE, SUSPENDED)
        ]

    def count_active(self) -> int:
        return sum(1 for i in self._instances.values() if i.ctx.state in (ACTIVE, SUSPENDED))

    def count_active_of(self, automation_id: str) -> int:
        return len(self.active_of(automation_id))

    # ── 生命周期 ──────────────────────────────────────────────────────
    def spawn(self, automation: Automation, trigger_event: Any = None) -> Instance:
        """created → active：拉首份快照，初始化 vars 与 context。"""
        instance_id = uuid.uuid4().hex[:12]
        ctx = InstanceContext(
            instance_id=instance_id,
            automation_id=automation.id,
            version=automation.version,
            mode=automation.mode,
            created_at=_utc_now_iso(),
        )
        instance = Instance(ctx=ctx, automation=automation, created_monotonic=self.clock.monotonic())
        ctx.state = CREATED
        # AF-848：一次取钟 ⇒ trigger_time 与 now() 同源同值
        ctx.context = instance_context(self.clock, trigger_event, instance_id)
        # 初始化声明过的实例变量
        for name, decl in automation.vars.items():
            ctx.vars[name] = _initial_value(decl)
        # AF-746（2026-11-08）：声明 `persist` 的变量**先读回落盘事实**，读不到才用声明初值。
        # 现场意义：归属变量 `ac_owned` 必须活过「开机实例 → 关机实例」与容器重启
        # （v7 规格 §二 洞6；ctx.vars 原是实例内存，实例一消亡归属就失忆 ⇒ 关机段失效）。
        self._load_persistent_vars(instance, automation, ctx)

        self._instances[instance_id] = instance
        self._refresh_snapshot(instance)
        self._transition(instance, ACTIVE)
        entry = automation.entry_nodes()[0] if automation.entry_nodes() else None
        ctx.current_node = entry.id if entry else ""
        instance.trace(entry.id if entry else "", note="spawn")
        if self.on_spawn is not None:
            self.on_spawn(instance)
        return instance

    def suspend(
        self, instance: Instance, node_id: str, duration_s: float | None, kind: str = "timeout"
    ) -> None:
        """active → suspended：注册实例级定时器，结束当前求值段。

        `duration_s=None` 表示无限期挂起（如未设 timeout 的 `ask`，等人类应答）。
        """
        instance.timer = (
            None
            if duration_s is None
            else InstanceTimer(node_id=node_id, due_at=self.clock.monotonic() + duration_s, kind=kind)
        )
        instance.ctx.current_node = node_id
        self._transition(instance, SUSPENDED)

    def resume(self, instance: Instance, next_node: str | None = None) -> None:
        """suspended → active：**必须重新取快照**（丢弃旧快照）。"""
        instance.timer = None
        self._refresh_snapshot(instance)
        self._transition(instance, ACTIVE)
        if next_node:
            instance.ctx.current_node = next_node

    def done(self, instance: Instance) -> None:
        self._transition(instance, DONE)
        if self.on_terminal is not None:
            self.on_terminal(instance, DONE)

    def cancel(self, instance: Instance, reason: str = "") -> None:
        """any → cancelled：**不回滚已执行动作**（IR §13-1），清理必须显式写在 on_cancel 分支。"""
        instance.ctx.context["cancel_reason"] = reason
        self._transition(instance, CANCELLED, allow_from_terminal=False)

    def fail(self, instance: Instance, reason: str = "") -> None:
        instance.ctx.context["fail_reason"] = reason
        self._transition(instance, FAILED, allow_from_terminal=False)
        if self.on_terminal is not None:
            self.on_terminal(instance, FAILED)

    def expire(self, instance: Instance, reason: str = "超过实例存活上限") -> None:
        self._transition(instance, EXPIRED, allow_from_terminal=False)
        self.audit.add(
            AuditEvent(
                type=INSTANCE_EXPIRED,
                at=self.clock.now(),
                message=f"实例 {instance.instance_id} {reason}",
                automation_id=instance.ctx.automation_id,
                instance_id=instance.instance_id,
            )
        )

    def remove(self, instance: Instance) -> None:
        self._instances.pop(instance.instance_id, None)
        self._notify(instance)

    def attach(self, instance: Instance) -> Instance:
        """把外部重建的实例挂回管理器（崩溃恢复用）。

        只做"登记 + 重取快照 + 同步定时器"，**不改状态**——恢复后该实例仍处于
        落盘时的 `active`/`suspended`，由后续 `tick()` 推进。重取快照符合 IR §7.1：
        恢复时必须新建快照并丢弃旧快照（`attach` 之前 `instance.snapshot` 为空）。
        """
        self._instances[instance.instance_id] = instance
        self._refresh_snapshot(instance)
        self._sync_timers(instance)
        return instance

    # ── 定时器 ────────────────────────────────────────────────────────
    def due_timers(self) -> list[Instance]:
        """到点的挂起实例（待 Runtime 触发 on_timeout）。"""
        now = self.clock.monotonic()
        return [
            i
            for i in self._instances.values()
            if i.ctx.state == SUSPENDED and i.timer is not None and i.timer.due_at <= now
        ]

    def reap_terminal(self, ttl_seconds: float = 300.0) -> list[Instance]:
        """P1-1 修复：终态实例（done/cancelled/failed/expired）在保留窗口后从内存摘除，
        防止常驻进程内存随实例数单调增长。

        Runtime 可在 tick 中周期性调用；`expire_stale` 也会顺带调用以清理历史终态实例。
        保留窗口默认 300s，保证刚完成/刚失败的实例仍可在可观测窗口内被查询。
        """
        now = self.clock.monotonic()
        dead = [
            i
            for i in self._instances.values()
            if i.is_terminal and (now - i.created_monotonic) >= ttl_seconds
        ]
        for instance in dead:
            self.remove(instance)
        return dead

    def expire_stale(self) -> list[Instance]:
        """超过 TTL（默认 24h）的非终态实例强制销毁，并顺带摘除终态实例（`reap_terminal`）。

        这里**没有**"超配额"分支：配额（`af_scheduler.Quota`）管的是"还能不能再触发新实例"，
        不是"字典里最多留多少条"。原先正文写着"或超配额"，读的人会以为内存上限由配额兜底。
        """
        now = self.clock.monotonic()
        stale = [
            i
            for i in self._instances.values()
            if not i.is_terminal and (now - i.created_monotonic) >= self.ttl_seconds
        ]
        for instance in stale:
            self.expire(instance)
        # P1-1 修复：过期实例立即从内存摘除（已审计 EXPIRED，不可观测为 active）
        for instance in stale:
            self.remove(instance)
        # 顺带清理历史终态实例（保留 300s 可观测窗口）
        self.reap_terminal()
        return stale

    # ── vars ──────────────────────────────────────────────────────────
    def set_var(self, instance: Instance, name: str, value: Any) -> None:
        """写 `vars.*`。类型以 automation 里的声明为准（禁止隐式转换）。

        AF-746（2026-11-08）：声明了 `persist=true` 的变量**写穿到运行事实旁车**
        （`<archive>.runtime.json` 的 `vars` 段），跨实例／跨重启存活。
        写失败⛔ 不回滚已经生效的内存值（内存值才是本实例的判定依据），只把失败记进
        `ctx.context["persist_vars_error"]` 供回执/实例快照读出——⛔ 不静默。
        """
        decl = instance.automation.vars.get(name)
        coerced = _coerce_declared(value, decl, name)
        instance.ctx.vars[name] = coerced
        if decl is not None and getattr(decl, "persist", False) and self.var_writer is not None:
            try:
                self.var_writer(instance.automation.id, name, coerced)
            except Exception as exc:  # noqa: BLE001 —— 记账失败⛔ 不打断执行链
                instance.ctx.context["persist_vars_error"] = (
                    f"write:{name}:{type(exc).__name__}"
                )

    def get_var(self, instance: Instance, name: str, default: Any = None) -> Any:
        return instance.ctx.vars.get(name, default)

    def _load_persistent_vars(self, instance: Instance, automation: Automation, ctx: Any) -> None:
        """AF-746：把落盘的持久变量读回本实例的 `ctx.vars`（读失败⛔ 不阻止实例启动）。

        读不到／类型不符时**落回声明初值**，并把原因写进 `context.persist_vars_error`：
        盘上的值不符合当前声明（IR 改过类型）不该让整个实例起不来，但也不许假装读到了。
        `context.persist_vars_loaded` 是正例证据（哪些变量真的从盘上回来了）。
        """
        persisted = [n for n, d in automation.vars.items() if getattr(d, "persist", False)]
        if not persisted or self.var_loader is None:
            return
        try:
            stored = self.var_loader(automation.id) or {}
        except Exception as exc:  # noqa: BLE001 —— 读事实失败不许把实例卡死
            ctx.context["persist_vars_error"] = f"load:{type(exc).__name__}"
            return
        loaded: list[str] = []
        for name in persisted:
            if name not in stored:
                continue
            try:
                ctx.vars[name] = _coerce_declared(stored[name], automation.vars[name], name)
            except (TypeError, ValueError) as exc:
                ctx.context["persist_vars_error"] = f"coerce:{name}:{type(exc).__name__}"
                continue
            loaded.append(name)
        ctx.context["persist_vars_loaded"] = sorted(loaded)

    # ── 内部 ──────────────────────────────────────────────────────────
    def _refresh_snapshot(self, instance: Instance) -> None:
        """新建快照并丢弃旧快照（IR §7.1）。

        P1-12：`snapshot()` 对未知实体 raise `UnknownEntity`（四个 `StateProvider` 实现
        同口径，见第七轮审计）。spawn 时不因此阻止实例创建，但**回退形态是空快照**：
        一旦某个读取实体漂移，本实例这一整段都读不到状态，表达式逐条抛
        `UnknownEntity` → 执行器 `on_error` 软失效（`af_executor.py:442`）。
        即"单个实体漂移 = 整段软失效"，不是"只有引用它的那一支失效"——
        仿真侧一直就是这个口径，生产侧第七轮起对齐。代价与备选见
        `docs/audit/审计报告_第七轮_核实与修复.md`。

        **AF-781（2026-11-14）**：`event.*` 是**触发域伪实体**（`Trigger.entity_ids()` 把
        `on event "x"` 记成 `event.x`，为的是跨自动化依赖矩阵能看见事件边），它**不属状态域**，
        ⛔ 不进快照集合。修前它被当普通读取实体送进 `snapshot()` ⇒ 状态源对它必抛
        `UnknownEntity` ⇒ 回退成**空快照** ⇒ 该实例的每一个 `if` 都拿不到真实实体状态、
        一律 `UnknownEntity`，整条 `on event → if → do` 自动化静默软失效（现场形状：
        "事件收到了、条件永远不成立"，audit 只留 `entity_drift`，看不出真凶是伪实体）。
        剔掉它之后：**真实实体漂移仍整段软失效**（口径一字未改，⚠️ 不许顺手放宽——
        泄漏一个"只失效一支"的错觉比缺陷本身更难查，语义变更归 DCD）。
        """
        from .af_state import UnknownEntity
        entity_ids = sorted(instance.automation.reads())
        # AF-781：先剔触发域伪实体（`event.<name>`），再走 has() 既有路径。
        # ⛔ 顺序不能反：has() 的语义是"可解析实体"，与"属不属于状态域"是两件事；
        # 这里只砍**域外**的伪实体，真实实体漂移照旧整段软失效（见 docstring）。
        state_ids = [e for e in entity_ids if not e.startswith("event.")]
        known = [e for e in state_ids if self.states.has(e)] if hasattr(self.states, "has") else state_ids
        try:
            snapshot = self.states.snapshot(known)
        except UnknownEntity:
            # 双重保险：has() 与 snapshot() 之间状态变化的竞态
            snapshot = self.states.snapshot([])
        instance.snapshot = snapshot
        instance.ctx.snapshot = snapshot.to_dict()

    def _transition(self, instance: Instance, target: str, allow_from_terminal: bool = False) -> None:
        current = instance.ctx.state
        if current in TERMINAL_STATES and not allow_from_terminal:
            raise IllegalTransition(f"实例 {instance.instance_id} 已处于终态 {current}，不能再迁移到 {target}")
        if target not in _ALLOWED[current]:
            raise IllegalTransition(f"非法状态迁移：{current} → {target}（实例 {instance.instance_id}）")
        previous = instance.ctx.state
        instance.ctx.state = target
        try:
            instance.to_dict()  # 序列化自检
        except Exception:
            # 自检失败必须回滚：否则实例停在“已迁移但没通过自检”的半迁移脏状态
            # （新增审计 BUG-12：先改状态后自检）。
            instance.ctx.state = previous
            raise
        self._sync_timers(instance)
        self._notify(instance)

    def _notify(self, instance: Instance) -> None:
        if self.on_change is not None:
            self.on_change(instance)

    def _sync_timers(self, instance: Instance) -> None:
        now = self.clock.monotonic()
        if instance.timer is None:
            instance.ctx.timers = []
        else:
            instance.ctx.timers = [instance.timer.to_dict(now)]


# ─────────────────────────────────────────────────────────────────────
# 工具
# ─────────────────────────────────────────────────────────────────────


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _trigger_repr(event: Any) -> Any:
    if event is None:
        return None
    if isinstance(event, Mapping):
        return dict(event)
    entity_id = getattr(event, "entity_id", None)
    state = getattr(event, "state", None)
    if entity_id is not None:
        return {"entity_id": entity_id, "state": state}
    return repr(event)


#: 裁定 20261009 §四 甲：自定义事件在 `context` 上的三枚平键（键名即公开词汇）。
TRIGGER_FLAT_KEYS: tuple[str, ...] = ("trigger_subject", "trigger_kind", "trigger_entity_id")


def _trigger_flat_keys(event: Any) -> dict[str, str]:
    """把触发事件的主标识摊成三枚平键，供 `context.trigger_*` 直接读（表达式解析器不动）。

    取值全部**直译**契约 §1.2 的既有键名，不新造字段：`entity_id`→`trigger_entity_id`、
    事件主标识→`trigger_subject`（裁定那格写的是 device-health=`entity_id`、presence=`member_id`，
    所以有 `entity_id` 时主标识就是它；没有才落 `subject`——在场事件里 `subject` 正是 member_id 串）、
    事件类型→`trigger_kind`。对端没报的那一格落成空串——三枚键必须**恒定在场**，
    否则 `make_resolver` 对缺失的 `context.*` 抛「未知系统变量」，一条写了新词汇的自动化会在运行期整段失败。
    """
    if event is None:
        return dict.fromkeys(TRIGGER_FLAT_KEYS, "")
    if isinstance(event, Mapping):
        payload: Mapping[str, Any] = event
        bus_entity = ""
    else:
        raw = getattr(event, "payload", None)
        payload = raw if isinstance(raw, Mapping) else {}
        # 自定义事件的总线主体是 `event.<名>`，它不是设备 entity_id，不能拿来填平键。
        is_custom = getattr(event, "event", None) is not None
        bus_entity = "" if is_custom else str(getattr(event, "entity_id", "") or "")
    entity_id = str(payload.get("entity_id") or "") or bus_entity
    return {
        "trigger_entity_id": entity_id,
        "trigger_subject": entity_id or str(payload.get("subject") or ""),
        "trigger_kind": str(payload.get("kind") or ""),
    }


#: AF-848：`set.value` 里允许的运行期取值 operand 函数（闭集）。
#: 只有 `now()`——时间戳原语；其余函数（含 `random`/`time_diff`）要的是运算结果而非时刻，
#: 放进来会让「set 节点」变成一个半吊子表达式面（⛔ 那该走 `if`/adapter）。构建期由
#: 扫描器 `SET_RUNTIME_VALUE_INVALID` 拦下集外函数，运行期在这里同样 fail-closed。
SET_RUNTIME_FUNCTIONS: tuple[str, ...] = ("now",)

#: `now()` 落到模板串里的别名（`speak`/`emit` 的 `{{...}}` 插值层缺省表里同名列）。
TEMPLATE_NOW_TOKEN = "now"


def is_runtime_operand(value: Any) -> bool:
    """`set.value` 是否为运行期取值 operand：**只有 `{"fn": ...}` 形态**（AF-848）。

    ⛔ 不做启发式（"含 var/const 就求值"）：字符串模板 `"{{ context.trigger_time }}"`
    是用户写的字面量，W45 实证它被原样入账——这里也**原样入账**，不替用户猜意图。
    """
    return isinstance(value, Mapping) and "fn" in value


def check_runtime_operand(value: Any) -> None:
    """校验 `set.value` 的 operand（AF-848）：函数必须在闭集、参数个数对、参数无嵌套 operand。"""
    name = str(value.get("fn", ""))
    if name not in SET_RUNTIME_FUNCTIONS:
        allowed = " / ".join(f"{f}()" for f in SET_RUNTIME_FUNCTIONS)
        raise ValueError(
            f"set 的 value 只支持运行期取值 {allowed}，收到 fn={name!r}"
            f"（其它运算请写进 if 条件或由适配器结果提供）"
        )
    args = value.get("args", [])
    if not isinstance(args, (list, tuple)):
        raise ValueError(f"set 的 value 操作数 {name}() 的 args 必须是数组，收到 {args!r}")
    if name == "now" and args:
        raise ValueError(f"now() 不接受参数，收到 {list(args)!r}")
    for arg in args:
        if isinstance(arg, Mapping) and ("fn" in arg or "var" in arg or "const" in arg):
            raise ValueError(f"set 的 value 操作数 {name}() 不接受嵌套 operand：{arg!r}")


def render_runtime_operand(value: Mapping[str, Any], now: datetime) -> str:
    """把校验过的 operand 渲染成值（工作线程可用：不读 ContextVar）。"""
    check_runtime_operand(value)
    return now.isoformat()


def use_instance_now(clock: TimeSource) -> Iterator[None]:
    """AF-848：把表达式层 `now()` 的时间源绑到本实例的时钟（`af_ir.expr.use_now_source`）。

    ⛔ 不退回系统墙钟、也⛔ 不退回 `ContextVar` 里上一次注入的源（并发实例会串：
    实例 A 的 `now()` 念出实例 B 的时刻）。`clock.now()` 抛错原样上抛——执行器把它收口成
    节点失败（与其它表达式异常同一路径），⛔ 不在这里吞成"近似现在"。
    """
    from .af_ir.expr import use_now_source

    return use_now_source(clock.now)


def instance_context(
    clock: TimeSource, event: Any = None, instance_id: str = ""
) -> dict[str, Any]:
    """实例出生时的 `context`：**同一份 `clock.now()` 时刻**给了 `trigger_time` 与 `now()`。

    AF-848 起「与 context.trigger_time 同源」是硬约束：`make_eval_context` 吃字符串，
    这里只调一次 `clock.now()` 再投影，⛔ 别在 spawn 里再补一次 `now()` 时间源注入——
    两次取值在虚拟时钟/真实时钟上可能差毫秒，判据会变得不可复现。
    """
    return make_eval_context(clock.now().isoformat(), event, instance_id)


def make_eval_context(
    now_iso: str, event: Any = None, instance_id: str = ""
) -> dict[str, Any]:
    """构造表达式求值用的 `context`（AF-766 收口）。

    表达式里的 `context.*` 是**一份固定词汇表**，`make_resolver` 对缺失键抛
    「未知系统变量」——所以任何一处手工拼 `context` 字典，只要漏一枚键，写那枚键的
    自动化就会在求值期抛错；而调度器边沿闸的 `except Exception: return False`
    （fail-closed，本身正确）会把它吞成「条件恒不成立」⇒ **恒定不派发**。

    AF-766 第一版只补了 `trigger_time` 一枚，其余五枚照旧缺席——`context.trigger_entity_id`
    这类（设备健康自动化的标准写法）仍会走到同一个坑里。故把构造收成**唯一入口**：
    实例出生（`spawn`）与调度器边沿闸（`Scheduler._auto_currently_met`）都调它，
    两处**不可能再漂移**。

    v1.7.1：`context.trigger_time` 取**时间源**而非墙钟。表达式里
    `time_hour(context.trigger_time)` 这类时间窗判断依赖它：用墙钟会让「晚上 20:00-22:00」
    在仿真/回放里不可复现（同一 IR 换个时刻跑结论就变），与项目红线
    「表达式不读墙钟、时间必须可测」相悖。虚拟时间源下现在完全确定。

    边沿闸语义是「**当前**全条件是否成立」，那里没有触发事件也没有实例，
    故 `event=None`、`instance_id=""`——三枚平键落空串、`trigger` 落 `None`，
    与实例侧缺省时**逐字同形**（⛔ 不是另造一套空值）。
    """
    return {
        "instance_id": instance_id,
        "trigger_time": now_iso,
        "trigger": _trigger_repr(event),
        **_trigger_flat_keys(event),
    }


def _initial_value(decl: VarDecl) -> Any:
    if decl.value is not None:
        return decl.value
    if decl.type == "numeric":
        return 0.0
    if decl.type == "boolean":
        return False
    if decl.type == "enum":
        return decl.enum[0] if decl.enum else ""
    return ""


def _coerce_declared(value: Any, decl: VarDecl | None, name: str) -> Any:
    """按声明类型强制转换。**未声明时保持原值**（不猜）。"""
    if decl is None:
        return value
    if decl.type == "numeric":
        if isinstance(value, bool):
            raise TypeError(f"vars.{name} 声明为 numeric，但拿到布尔值 {value!r}")
        try:
            return float(value)
        except (TypeError, ValueError) as exc:
            raise TypeError(f"vars.{name} 声明为 numeric，但值 {value!r} 无法转成数字") from exc
    if decl.type == "boolean":
        if isinstance(value, bool):
            return value
        if str(value).strip().lower() in ("on", "true", "1", "yes"):
            return True
        if str(value).strip().lower() in ("off", "false", "0", "no"):
            return False
        raise TypeError(f"vars.{name} 声明为 boolean，但值 {value!r} 无法转换")
    if decl.type == "string":
        return str(value)
    if decl.type == "enum":
        text = str(value)
        if decl.enum and text not in decl.enum:
            raise ValueError(f"vars.{name} = {text!r} 不在枚举 {list(decl.enum)} 内")
        return text
    return value

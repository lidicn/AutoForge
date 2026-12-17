"""Runtime 组装 —— 把所有部件按依赖注入拼起来。

生产与仿真的差异**只体现在注入的对象上**：
- 生产：`HassStateProvider` + `SystemTimeSource` + `HAAdapter`
- 仿真：`hass.states` 包装 + `VirtualTimeSource` + 绑定到 vhass 的适配器

业务代码不感知差异，这是"仿真过了实际就能跑"的前提。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

#: DCD 2026-11-04（T2/T3-AF）：房间口径统一到 HA `area_id`，解析机制**唯一真值**在库侧
#: `homesdk.areas`（0.3.3 起）。缺失 ⇒ 解析一律 None（fail-closed：宁可不出声，不静默投错房间）。
try:  # pragma: no cover - 环境面分支
    from homesdk import areas as _areas
except Exception:  # pragma: no cover - 旧版/未装
    _areas = None  # type: ignore[assignment]

logger = logging.getLogger("autoforge.runtime")

from .af_adapters import (
    AfAdapter,
    HAAdapter,
    HTTPAdapter,
    DEFAULT_HTTP_ALLOWED_HOSTS,
    InboxAdapter,
    MaAdapter,
    MockAdapter,
    AdapterRegistry,
    TvAdapter,
)
from .af_audit import (
    INSTANCE_LEASE_HELD,
    INSTANCE_RESTORE_DROPPED,
    INSTANCE_RESTORED,
    AuditEvent,
    AuditLog,
)
from .af_bus import ACCEPTED, BusEvent, EventBus
from .af_change_log import ChangeLedger
from .af_conf import ConfidenceStore
from .af_executor import NodeExecutor
from . import af_mqtt_bridge as _bridge
from .af_instance import TERMINAL_STATES, Instance, InstanceManager
from .af_ir import Graph
from .af_persist import PersistStore, restore_instance
from .af_scheduler import Quota, Scheduler
from .af_fire_recorder import FireRecorder, JsonFireStore
from .af_state import InMemoryStateProvider, StateProvider, peek_state
from .af_time import SystemTimeSource, TimeSource, VirtualTimeSource
from .af_watch_toggle import EnabledOverrideGate

__all__ = ["Runtime", "build_runtime"]


@dataclass
class Runtime:
    """Runtime 运行体。默认单进程内存态；传入 `persist_dir` 时启用 P1 实例持久化与崩溃恢复。"""

    graph: Graph
    states: StateProvider
    clock: TimeSource = field(default_factory=SystemTimeSource)
    audit: AuditLog = field(default_factory=AuditLog)
    adapters: AdapterRegistry = field(default_factory=AdapterRegistry)
    quota: Quota = field(default_factory=Quota)
    conf: ConfidenceStore = field(default_factory=ConfidenceStore)
    #: P1 实例持久化目录；None = 关闭（默认，与原型期内存态行为一致）
    persist_dir: str | None = None
    #: conf 分级引擎（mimo #19）；None = 未启用，由环境变量 AUTOFORGE_CONF_GRADING=1 激活
    grading: Any = None
    #: 运行期事实落盘根（PM 卡 2026-11-04）；None = 关闭（旧行为，不落触发/试演事实）。
    #: 非 None 时，触发计数与 canary 试演状态写 `<store_root>/<archive>.runtime.json`。
    store_root: str | None = None
    #: 区域表 `area_id → area_name`（DCD 2026-11-04 裁定 T3-AF：房间口径统一到 HA `area_id`）。
    #: 调用方从自己的 HA 读（AF 走 `.catalog/catalog.json` 的 `area_id`/`area`）；空 ⇒ 解析一律 None，
    #: 按契约拒投递并打 `AREA_UNRESOLVED`（⛔ 静默 accepted）。
    area_map: dict[str, str] = field(default_factory=dict)
    #: 旧中文名 → area_id 的过渡别名表（各仓历史数据自己提供；homesdk 不内置任何固定表）。
    room_aliases: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.bus = EventBus(self.clock, self.audit)
        self.instances = InstanceManager(self.states, self.clock, self.audit)
        # v0.5.0：执行计数（每自动化 runs/success/failed），供指标聚合回灌 MA
        self._exec_stats: dict[str, dict[str, int]] = {}
        self.instances.on_spawn = self._on_spawn
        self.instances.on_terminal = self._on_terminal
        # AF-839（2026-12-01）：近窗「谁改的」留痕——`publish` 喂事件、`_do` 记 AF 自派发，
        # `ask.preconditions` 在出声前查它（判据源取证见 `af_change_log.py` 模块头）。
        # 与 executor 共用**同一个实例**：两处写入必须同源，否则「AF 关的」会被当成人关的。
        self.change_ledger = ChangeLedger(clock=self.clock)
        self.executor = NodeExecutor(
            self.instances, self.adapters, self.clock, self.audit,
            states=self.states, conf=self.conf, bus=self.bus,
            change_ledger=self.change_ledger,
        )
        self.scheduler = Scheduler(
            graph=self.graph,
            instances=self.instances,
            executor=self.executor,
            states=self.states,
            clock=self.clock,
            audit=self.audit,
            quota=self.quota,
            # AF-PM 裁定 2026-11-13「停用是安全阀，必须即时生效」：watch 进程在**派发前**
            # 读一次启停旁车，把停用位热翻进内存图。未给 store_root ⇒ 不接线（旧行为）。
            # ⛔ 这一格就是「store 说停用」到「watch 内存」的唯一通路，删了停用就退回
            # 「等下一次重启」（现场 19 分钟仍在触发）。
            disable_gate=(EnabledOverrideGate(self.store_root) if self.store_root else None),
        )
        # ── 运行期事实落盘（PM 卡 2026-11-04）：触发计数 ＋ canary 试演状态 ──
        # 只在给了 store_root 时接线；未给 = 零副作用（旧行为不变）。
        if self.store_root:
            from .af_runtime_facts import RuntimeFacts

            def _facts_for(automation_id: str):
                # 归档名 == 自动化 id 是本项目的既定不变量（§1.133 教训：目录名必须=id，
                # ⛔ 不许别名归档）；运行事实旁车按同一名字落。
                return RuntimeFacts(self.store_root, automation_id)

            def _record_trigger(automation_id, node_id, entity_id, via):
                _facts_for(automation_id).record_trigger(
                    automation_id=automation_id, node_id=node_id,
                    entity_id=entity_id, via=via,
                )

            def _read_last_met(automation_id):
                # D10（2026-11-06）：读上轮全条件布尔（落盘）。缺/损坏 ⇒ None（无历史）。
                return _facts_for(automation_id).snapshot().get("last_met")

            def _record_met(automation_id, met):
                # D10：记本轮全条件布尔（落盘，FileLock+原子替换；记失败⛔ 不影响派发）。
                _facts_for(automation_id).record_met(met=bool(met))

            class _MetIO:
                """D10：scheduler 边沿触发的 last_met 事实 IO 适配。"""

                @staticmethod
                def read_last_met(automation_id):
                    return _read_last_met(automation_id)

                @staticmethod
                def record_met(automation_id, met):
                    _record_met(automation_id, met)

                @staticmethod
                def record_dispatched(automation_id):
                    # AF-739：真派发时刻（唯一调用点＝scheduler._try_fire 的 spawn 出口）
                    _facts_for(automation_id).record_dispatched()

            def _record_trial(state, automation_id):
                _facts_for(automation_id).record_trial(
                    state=state, automation_id=automation_id,
                )

            def _record_ask_answer(automation_id, payload):
                # v1.28 R1：已应答 ask 落同一份运行事实旁车（卡 §二.2 复用既有设施）。
                # payload 由 `NodeExecutor._record_ask_answer` 组装；缺键按空串兜底，⛔ 不抛。
                facts = _facts_for(automation_id)
                facts.record_ask_answer(
                    ask_id=str(payload.get("ask_id") or ""),
                    instance_id=str(payload.get("instance_id") or ""),
                    node_id=str(payload.get("node_id") or ""),
                    room=payload.get("room"),
                    edge=str(payload.get("edge") or ""),
                    answered_via=str(payload.get("answered_via") or ""),
                    payload_kind=str(payload.get("payload_kind") or ""),
                )

            self.scheduler.runtime_facts = _record_trigger
            self.scheduler.met_io = _MetIO
            self.executor.runtime_facts = _record_trial
            self.executor.ask_answer_recorder = _record_ask_answer

            # AF-746（2026-11-08）：**持久变量**接线——IR 里 `vars.<名>.persist=true` 的变量
            # 跨实例／跨重启存活（v7 归属变量 ac_owned 靠它活过「开机实例→关机实例」）。
            # 落点复用同一份运行事实旁车（`<archive>.runtime.json` 的 `vars` 段），
            # ⛔ 不新建库/目录；写失败由 RuntimeFacts._mutate 吞成既有 `RUNTIME_FACTS_WRITE_FAILED`。
            def _load_persist_vars(automation_id):
                return _facts_for(automation_id).vars()

            def _write_persist_var(automation_id, name, value):
                _facts_for(automation_id).set_var(name, value)

            self.instances.var_loader = _load_persist_vars
            self.instances.var_writer = _write_persist_var
        # v0.4.0：`emit` 发布的事件必须驱动 `on event` 订阅者（发布 → 订阅闭环）
        self.executor.on_emit = self.scheduler.handle_event
        # AF-745（2026-11-08）：三条播报腿（do／emit／fail）共用的**事实计数**。
        # （AF-776 2026-11-13 撤掉 ask 腿后，原来的"三条 ask／do／emit"变成 do／emit／fail 三腿；
        #  `requested` 仍然只统计非 ask 播报——ask 面现在不出声，没有可计的东西。）
        # 为什么要有：这三条腿失败时全部"静默旁路"——无桥直接 no-op、房间解析不到就拒投递、
        # 发布异常只吞 warning；而 api 进程此前没接日志线 ⇒ 单发「播报哑掉」在**回执里也看不见**
        # （现场：出资人三连跑纯播报 IR，实例都走到 e1 done，收件账零新增、docker logs 零命中）。
        # 这里把每次播报的去向记成四个数，供 `live_run` 回执与健康面读数；⛔ 不改播报语义，
        # 也不把失败冒到执行链（三条腿仍然 fail-closed／吞异常）。
        speak_stats: dict[str, Any] = {
            "requested": 0,   # 钩子被调用的次数（含随后失败的那些）
            "published": 0,   # 真投出去且 broker 收下的次数
            "failed": 0,      # 没投出去 / 被拒的次数
            "last_error": None,  # no_bridge／empty_text／area_unresolved／publish:CODE／publish_raised:TYPE
            "last_room": None,   # 最后一次成功投递的 area_id（诊断用）
        }
        self.executor.speak_stats = speak_stats

        def _speak_fail(reason: str) -> None:
            speak_stats["failed"] = int(speak_stats["failed"]) + 1
            speak_stats["last_error"] = reason

        def _speak_ok(area_id: str) -> None:
            speak_stats["published"] = int(speak_stats["published"]) + 1
            speak_stats["last_room"] = area_id

        def _speak_deliver(trace_id: str, text: str, room: str, entity_id: str, source: str) -> None:
            """非 ask 三条腿共用的投递体：取桥 → 解析房间 → 发布 → 记账（AF-745 抽出来防三份漂移）。"""
            speak_stats["requested"] = int(speak_stats["requested"]) + 1
            bridge = _bridge.current_bridge()
            if bridge is None:
                _speak_fail("no_bridge")
                return
            if not text:
                _speak_fail("empty_text")
                return
            area_id = self.resolve_room(room, source=source, entity_id=entity_id)
            if area_id is None:
                _speak_fail("area_unresolved")
                return
            try:
                out = bridge.publish_speak(trace_id=trace_id, text=text, room=area_id)
            except Exception as exc:  # noqa: BLE001 —— 播报旁路失败⛔ 冒到执行链
                _speak_fail(f"publish_raised:{type(exc).__name__}")
                return
            if isinstance(out, dict) and out.get("published") is False:
                _speak_fail(f"publish:{out.get('code') or out.get('error') or 'not_published'}")
                return
            _speak_ok(area_id)

        # ⛔ AF-776（2026-11-13）：ask 的 speak 腿**已撤**（原 `_speak_ask` → `on_ask_speak`）。
        # 现场：出资人体感"一次询问念两遍"；18:49 trace 里问句与 `INBOX_DONE(speak,
        # source=autoforge)` 同刻到达，而 DB 侧 `butler/bus/af_ask.py` 收到 `af/ask/pending`
        # 后自己就会 TTS 一次 ⇒ AF 再发 speak 就是第二遍。
        # ⛔ 没有做成"钩子留着但接 None"：空钩子会被读成"撤了没生效"，也让下一个人能一键挂回去。
        # 非 ask 的三条腿（do／emit／fail）一行未动——尤其 emit：超时作废那句来自 IR 的
        # `pto.announce`，DB 侧超时时什么都不发，撤了它用户就再也听不到"本次询问作废"。
        # DCD 裁定 2026-11-04 §2.3 C1/C3/C6：挂起时发 `af/ask/pending`——AF-776 后这是
        # ask 面唯一的出声腿。与原来同一套闸：惰性取桥、room 解析不到即拒投递、失败只吞 warning。
        # 差别只在载荷与主题：C3 逐字 `{ask_id, room, prompt, source, priority}` ＋ `timeout_remaining`。
        def _publish_ask_pending(
            trace_id: str, text: str, room: str, timeout_remaining: float | None = None
        ) -> None:
            bridge = _bridge.current_bridge()
            if bridge is None:
                return
            area_id = self.resolve_room(room, source="ask")
            if area_id is None:
                return  # 解析不到 ⇒ 拒投递（与 speak 腿同一条 fail-closed）
            bridge.publish_ask_pending(
                ask_id=trace_id,
                room=area_id,
                prompt=text,
                timeout_remaining=timeout_remaining,
            )

        self.executor.on_ask_pending = _publish_ask_pending
        # T1（2026-11-04）：非 ask 自动化 do 动作下发前同样经桥播报一声（同一 publish_speak 腿）。
        # 与 ask 腿共用闭包语义：惰性取桥、无桥 no-op、失败只吞 warning，⛔ 不改 do 核心。
        # 2026-11-05 修（真机现读）：线上 IR 的 do 节点**没有 room 字段**，而 ② 的硬判据是
        # 「解析不到 ⇒ 拒投递」⇒ 播报腿被自己的闸焊死（watch.log 实证 2 条 AREA_UNRESOLVED）。
        # 修法：room 缺失时用 do 的**目标实体**反查 catalog 的区域（`entity → area_id`），
        # 查到就用；实体也查不到才拒。⛔ 不退回 fail-open。
        def _speak_do(trace_id: str, text: str, room: str, entity_id: str = "") -> None:
            _speak_deliver(trace_id, text, room, entity_id, "do")

        self.executor.on_do_speak = _speak_do
        # emit 播报（AF-PM 裁定 2026-11-05）：emit 事件此前不走任何播报钩子 ⇒ `study_ac_started`
        # 这类播报永远不出声。与 do **同源同一闭包语义**：三腿（ask/do/emit）同一闸、fail-closed 一致。
        def _speak_emit(trace_id: str, text: str, room: str, entity_id: str = "") -> None:
            _speak_deliver(trace_id, text, room, entity_id, "emit")

        self.executor.on_emit_speak = _speak_emit
        # 失败播报（出资人 2026-11-08 19:34 亲令）：动作失败必须念出「失败动作＋原因」。
        # 与三条腿**同一投递体**（取桥→解析房间→发布→记账），⛔ 不另造一套解析；
        # 记账落进同一份 `speak_stats`，回执/日志两面都能看出"失败播报到底出没出去"。
        def _speak_fail_leg(trace_id: str, text: str, room: str, entity_id: str = "") -> None:
            _speak_deliver(trace_id, text, room, entity_id, "fail")

        self.executor.on_fail_speak = _speak_fail_leg
        self.conf.seed(self.graph)

        # ── P1 实例持久化与崩溃恢复 ──────────────────────────────────
        self.persist: PersistStore | None = (
            PersistStore(self.persist_dir) if self.persist_dir else None
        )
        # mimo FireRecorder: 当日一次记账落盘，防重启重放（与 persist 同目录）
        if self.persist_dir is not None:
            self.scheduler.fire_recorder = FireRecorder(
                JsonFireStore(self.persist_dir), self.clock,
                max_attempts_per_day=3, lease_s=30.0, keep_days=3,
            )
        self.restored: list[Instance] = []
        self.instances.on_change = self._on_instance_change
        if self.persist is not None:
            self.restored = self.restore_persisted()

        # 区域表懒加载：给了 store_root 就从 `.catalog/catalog.json` 取 `area_id → area_name`；
        # ⛔ 不内置固定房间表（DCD 2026-11-04 T3-AF：唯一真值是 HA 的 area registry，由各仓自己读）。
        self._area_map_cache: dict[str, str] | None = None
        #: `entity_id → area_id` 兜底表（同一份 catalog，2026-11-05：IR 没写 room 时按实体反查）
        self._entity_area_cache: dict[str, str] | None = None

        # ── mimo #19: conf 分级引擎（可选，默认关闭） ──────────────────
        # 环境变量 AUTOFORGE_CONF_GRADING=1 启用；启用后 ShadowRunner 装饰
        # executor._do，按 conf band 路由（auto 透传 / shadow 只读比对 / ask 挂起），
        # InterventionDetector 监听人工干预，CanarySupervisor 观察期自动晋升/降级。
        # SSE 事件接入由 af_live.py 在启动时调用 runtime.grading.observe()。
        import os as _os
        if _os.environ.get("AUTOFORGE_CONF_GRADING", "").lower() in ("1", "true", "yes"):
            try:
                from autoforge.af_runtime_ext import install as _install_grading
                self.grading = _install_grading(self)
                self.audit.add(AuditEvent(type="conf_grading_enabled", at=self.clock.now(), message="conf grading enabled"))
            except Exception as _e:
                self.audit.add(AuditEvent(type="conf_grading_init_failed", at=self.clock.now(), message=str(_e)))
                self.grading = None

    # ── 房间口径（DCD 2026-11-04 T3-AF：跨仓共享的 room 一律 HA area_id）──────
    def _load_area_map(self) -> dict[str, str]:
        """从 `.catalog/catalog.json` 现读 `area_id → area_name`（懒加载 + 缓存一次）。

        ⛔ 不内置任何固定房间表（`homesdk.areas` 也不内置）：唯一真值是 HA 的 area registry，
        由各仓从自己的 HA 读。读不到/损坏 ⇒ 空表（后续解析一律 None ⇒ 拒投递，fail-closed）。
        """
        if self.area_map:
            return self.area_map
        if self._area_map_cache is not None:
            return self._area_map_cache
        out: dict[str, str] = {}
        if self.store_root:
            path = Path(self.store_root) / ".catalog" / "catalog.json"
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                entities = raw.get("entities") if isinstance(raw, dict) else None
                if isinstance(entities, dict):
                    for meta in entities.values():
                        if not isinstance(meta, dict):
                            continue
                        aid = str(meta.get("area_id") or "").strip()
                        aname = str(meta.get("area") or "").strip()
                        if aid and aname and aid not in out:
                            out[aid] = aname
            except (OSError, ValueError):
                out = {}
        self._area_map_cache = out
        return out

    def _load_entity_area_map(self) -> dict[str, str]:
        """从 catalog 现读 `entity_id → area_id`（与 `_load_area_map` 同一次读盘、同一缓存）。"""
        if self._entity_area_cache is not None:
            return self._entity_area_cache
        out: dict[str, str] = {}
        if self.store_root:
            path = Path(self.store_root) / ".catalog" / "catalog.json"
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                entities = raw.get("entities") if isinstance(raw, dict) else None
                if isinstance(entities, dict):
                    for eid, meta in entities.items():
                        if not isinstance(meta, dict):
                            continue
                        aid = str(meta.get("area_id") or "").strip()
                        if aid:
                            out[str(eid)] = aid
            except (OSError, ValueError):
                out = {}
        self._entity_area_cache = out
        return out

    def resolve_room(self, room_text: str, *, source: str, entity_id: str = "") -> str | None:
        """把房间文本解析成 HA `area_id`；解析不到 ⇒ 打 `AREA_UNRESOLVED` 并返回 None。

        `entity_id` 是**兜底腿**（2026-11-05 真机修）：线上 IR 的 do 节点常常根本不写 `room`，
        此时用该 do 的**目标实体**去 catalog 反查它挂在哪个区域（`entity → area_id`）。
        ⇒ 「IR 没写房间」不再等于「不能出声」，但**仍然 fail-closed**：房间与实体都查不到才拒。

        ★ 契约（DCD 裁定 §2.3 硬判据）：None ⇒ 调用方**拒投递**，⛔ 不许静默 accepted
        （AF→DB 发声因房间名对不上会静默不出声、台账还记 accepted，这正是要堵的洞）。
        """
        area_map = self._load_area_map()
        if _areas is None:
            area_id, why = None, "库侧 homesdk.areas 缺席（需 >=0.3.3）"
        else:
            area_id = _areas.resolve(area_map, room_text, self.room_aliases or None)
            why = "房间文本不在 HA 区域表（area_id/别名/中文名三路都不命中）"
        if area_id is None and entity_id:
            # 兜底：IR 没写（或写错了）房间时，按目标实体反查区域
            derived = self._load_entity_area_map().get(str(entity_id).strip())
            if derived:
                area_id, why = derived, ""
        if area_id is None:
            logger.warning(
                "AREA_UNRESOLVED 房间解析不到 HA area_id，拒投递 source=%s room=%r entity=%r 原因=%s 已知区域=%s",
                source, room_text, entity_id, why, sorted(area_map.keys()),
            )
        return area_id

    # ── 事件 ──────────────────────────────────────────────────────────
    def publish(self, event: BusEvent) -> list[Instance]:
        """发布事件（经过总线去重/节流/熔断），返回本次触发的实例。"""
        outcome = self.bus.publish(event)
        if outcome != ACCEPTED:
            return []
        # AF-839：先记「这次状态变化是谁触发的」，再交给调度器——ask 的前置条件就在
        # 本次事件派发出来的实例里查它，顺序反了就会查到「还没记上」的空账。
        try:
            self.change_ledger.observe_event(event)
        except Exception as exc:  # noqa: BLE001 —— 留痕坏了⛔ 不许吞掉事件派发
            logger.warning("CHANGE_LEDGER_OBSERVE_FAILED 近窗留痕写入失败：%r", exc)
        return self.scheduler.handle_event(event)

    def emit(
        self,
        entity_id: str,
        state: str,
        *,
        source: str = "ha",
        last_changed: str | None = None,
        **payload: Any,
    ) -> list[Instance]:
        """便捷方法：构造事件并发布（测试与 FakeHA 场景常用）。

        P1-12：先更新状态源再发布事件——事件到达时状态必须已就绪，
        否则 spawn 实例时 _refresh_snapshot 会因未知实体 raise UnknownEntity。

        AF-849：改状态**之前**抓一次前值塞进 `payload["previous_state"]`（调用方已给
        `previous_state`/`old_state` 时不动）——数值阈值触发的"跨过"判据要它。
        ⛔ 顺序不能反：反了抓到的就是新值，跨过永不成立（仿真面会因此"跑过了其实空跑"）。
        """
        if "previous_state" not in payload and "old_state" not in payload:
            previous = peek_state(self.states, entity_id)
            if previous is not None:
                payload = {**payload, "previous_state": previous}
        if hasattr(self.states, "set_state"):
            self.states.set_state(entity_id, state)
        return self.publish(BusEvent.of(entity_id, state, source=source, last_changed=last_changed, **payload))

    # ── 持久化（P1：实例持久化与崩溃恢复）───────────────────────────────
    def _on_instance_change(self, instance: Instance) -> None:
        """实例状态变更回调：`persist=true` 的实例非终态落盘、终态清除。"""
        if self.persist is None or not instance.automation.persist:
            return
        if instance.is_terminal:
            self.persist.remove(instance.instance_id)
        else:
            self.persist.save(instance, self.clock)

    def restore_persisted(self) -> list[Instance]:
        """崩溃恢复：把落盘实例挂回运行时。

        丢弃规则（丢弃即删文件 + 审计，**不静默**）：自动化已不在当前图 / `persist` 已关 /
        落盘状态为终态。恢复的实例**保持落盘时的状态**，由随后的 `tick()` 推进
        （含"崩溃期间已错过的 `on_timeout`"）。
        """
        if self.persist is None:
            return []
        restored: list[Instance] = []
        for record in self.persist.records():
            automation_id = str(record.get("automation_id", ""))
            instance_id = str(record.get("instance_id", ""))
            try:
                automation = self.graph.get(automation_id)
            except KeyError:
                self.persist.remove(instance_id)
                self.audit.add(
                    AuditEvent(
                        type=INSTANCE_RESTORE_DROPPED,
                        at=self.clock.now(),
                        message=f"恢复丢弃实例 {instance_id}：自动化 {automation_id} 不在当前图中",
                        automation_id=automation_id,
                        instance_id=instance_id,
                    )
                )
                continue
            if not automation.persist or str(record.get("state", "")) in TERMINAL_STATES:
                self.persist.remove(instance_id)
                continue
            # v0.9.0 租约仲裁：实例租约仍属其他进程 → 跳过（不删文件、不双跑）
            if not self.persist.claims(record, self.clock):
                self.audit.add(
                    AuditEvent(
                        type=INSTANCE_LEASE_HELD,
                        at=self.clock.now(),
                        message=(
                            f"跳过恢复实例 {instance_id}：租约仍属"
                            f" {record.get('owner', '?')}（至 {record.get('lease_until_wall', '?')}）"
                        ),
                        automation_id=automation_id,
                        instance_id=instance_id,
                    )
                )
                continue
            instance = restore_instance(record, automation, self.clock)
            self.instances.attach(instance)
            restored.append(instance)
            self.audit.add(
                AuditEvent(
                    type=INSTANCE_RESTORED,
                    at=self.clock.now(),
                    message=f"恢复实例 {instance_id}（{automation_id}，state={instance.state}）",
                    automation_id=automation_id,
                    instance_id=instance_id,
                )
            )
        # §十八 B.14：挂起的 ask/确认会话必须重挂，否则实例在 `/api/asks` 上看不见、谁也答不了
        self.executor.reseed_sessions(restored)
        return restored

    # ── 时间 ──────────────────────────────────────────────────────────
    def advance(self, seconds: float) -> list[Instance]:
        """推进虚拟时钟并触发 tick（时间旅行）。仅 VirtualTimeSource 支持。"""
        if not hasattr(self.clock, "advance"):
            raise TypeError(f"当前时间源 {type(self.clock).__name__} 不支持时间旅行")
        self.clock.advance(seconds)  # type: ignore[attr-defined]
        return self.tick()

    def tick(self) -> list[Instance]:
        """时间推进后的统一处理：实例超时 / `for` 到期 / 定时触发 / 队列出队 / 记账清理。"""
        fired = self.scheduler.tick()
        # AF-746b（v1.28.6）：写后回读到点结账。放在 tick 里而不是发送点，是刻意的——
        # 回读必须**等过一会儿**才有意义（立刻读＝读自己的写回显，见卡 §十.4.1）。
        # 记账失败⛔ 不许打断 tick（与 speak/事实记账同一条纪律）。
        try:
            self.executor.check_due_readbacks()
        except Exception as exc:  # noqa: BLE001
            logger.warning("READBACK_CHECK_FAILED 回读结账异常（不影响 tick）：%r", exc)
        self.instances.expire_stale()
        # AF-773（2026-11-13）：B3-AF-02「幽灵 ask 会话」清理——`sweep_orphans()` 早就写好了，
        # 但**没有任何生产调用方**（此前只有单测在调它）⇒ 实例已经走到终态、`pending_asks`
        # 里却还挂着那条会话，`/api/asks` 与 watch sidecar 就会一直把一条「问过、但永远不会
        # 有人答」的问句摆出来（现场症状：前端一直显示待答、点答还回"没有这个会话"）。
        # 为什么放在 tick 尾：终态可能由任何一条路径走出来（answer／timeout／cancel／边收尾／
        # 实例被移出管理器），只有统一收尾处才兜得住全部；放在 `expire_stale()` **之后**，
        # 是让超时/过期腿先把该终态的实例落定，再由本行把漏挂的会话扫掉。
        # 成本＝一次按会话数的内存遍历（键数＝在跑 ask 会话数），逐 tick 调用可忽略。
        # ⛔ 不改 `sweep_orphans()` 本体语义：它自带 `ASK_EXPIRED(reason=sweep)` 审计与
        # 「零推进」纪律，本行只负责"有人按"。
        self.executor.sweep_orphans()
        # 跨日清理原先**没有任何生产调用方**（`sweep()` 写好了却没人按）⇒ `fire_log.json` 按天只增不减。
        # `sweep()` 自带 3600s 单调节流，逐 tick 调用不会重复扫盘。
        recorder = self.scheduler.fire_recorder
        if recorder is not None:
            recorder.sweep()
        return fired

    # ── 交互 ──────────────────────────────────────────────────────────
    def answer(self, room: str | None, text: str) -> Instance | None:
        """人类应答（按 room 维度匹配，创建时间优先，一次应答仅生效一次）。"""
        return self.executor.answer(room, text)

    def cancel(self, instance: Instance, reason: str = "") -> Instance:
        return self.executor.cancel(instance, reason)

    # ── 观测 ──────────────────────────────────────────────────────────
    def stats(self) -> dict[str, Any]:
        return {
            "automations": [a.id for a in self.graph],
            "active_instances": self.instances.count_active(),
            "pending_asks": len(self.executor.pending_asks),
            "restored_instances": len(self.restored),
            "bus": self.bus.stats(),
            "audit": [e.to_dict() for e in self.audit],
        }

    # ── v0.5.0：执行计数（供指标聚合回灌 MA）───────────────────────────────
    def _on_spawn(self, instance: Any) -> None:
        auto_id = instance.automation.id
        bucket = self._exec_stats.setdefault(
            auto_id, {"runs": 0, "success": 0, "failed": 0}
        )
        bucket["runs"] += 1

    def _on_terminal(self, instance: Any, state: str) -> None:
        auto_id = instance.automation.id
        bucket = self._exec_stats.setdefault(
            auto_id, {"runs": 0, "success": 0, "failed": 0}
        )
        if state == "done":
            bucket["success"] += 1
        elif state == "failed":
            bucket["failed"] += 1
        # 联动旁观者（MQTT 事件流等）。旁观者自己负责把失败留痕，不许把执行链带崩。
        for observer in _bridge.current_observers():
            observer(instance, state)

    @property
    def exec_stats(self) -> dict[str, dict[str, int]]:
        """每自动化的执行计数（深拷贝，避免外部篡改内部状态）。"""
        return {k: dict(v) for k, v in self._exec_stats.items()}


def build_runtime(
    graph: Graph,
    states: StateProvider | None = None,
    *,
    clock: TimeSource | None = None,
    dry_run: bool = True,
    http_allowed_hosts: tuple[str, ...] | None = None,
    ma_endpoint: str = "",
    ma_token: str = "",
    tv_endpoint: str = "",
    quota: Quota | None = None,
    conf: ConfidenceStore | None = None,
    persist_dir: str | None = None,
    store_root: str | None = None,
    config_root: str | None = None,
    area_map: dict[str, str] | None = None,
    room_aliases: dict[str, str] | None = None,
) -> Runtime:
    """按默认组合装配一个 Runtime。

    默认 `dry_run=True`：HA 适配器只记录下发意图，不写真机。
    传入 `persist_dir` 时启用 P1 实例持久化：构造即恢复上次落盘的活跃实例。
    传入 `store_root` 时启用运行期事实落盘（触发计数/canary 试演写 `<archive>.runtime.json`）。
    `area_map`/`room_aliases` 是房间解析表（缺省 ⇒ 从 `store_root` 的 catalog 现读；仍为空 ⇒ 拒投递）。

    `config_root` 是**凭据根**（`credentials.json` 所在目录），只喂给 `AfAdapter` 的令牌解析；
    缺省回退 `store_root`。AF-842：容器里 watch/CLI 传的就是 store root，而 sim 路径没有根
    ⇒ 适配器拿不到令牌时**具名留痕**并按事实降级，⛔ 静默空串。
    """
    states = states if states is not None else InMemoryStateProvider()
    clock = clock if clock is not None else VirtualTimeSource(datetime(2026, 9, 14, 8, 0, tzinfo=timezone.utc))

    registry = AdapterRegistry()
    registry.register(MockAdapter())
    registry.register(HAAdapter(dry_run=dry_run))
    # AF-860（2026-12-17）：`http_allowed_hosts=None`（缺省）⇒ 用**运行期缺省白名单**
    # （现含 paul.ren 一言库——谚语腿的在线源，出资人拍板）。显式传 tuple 则**原样生效**
    # （`()`＝一律拒绝的既有语义不变，扫描期/运行期口径仍由调用方决定）。fail-closed
    # 不松动：词表外的主机照样拒。
    if http_allowed_hosts is None:
        http_allowed_hosts = DEFAULT_HTTP_ALLOWED_HOSTS
    registry.register(HTTPAdapter(allowed_hosts=http_allowed_hosts, dry_run=dry_run))
    # 收件箱投递：`build_runtime` 是唯一的适配器收口点，仿真 / `_replay` / `/api/live/run` 都从这里拿，
    # 所以注册在这里 = 四面（CLI/HTTP/MCP/仿真）同一份能力，没有"某一面接不到 DB"的分裂。
    registry.register(InboxAdapter(dry_run=dry_run))
    # MA 取数：计划 §七 卡2 那格在卡片语言里叫 `ma_query`，落形是 `adapter: ma` + 只读 action
    # （AF 的 kind 词表封闭，出向动作只有 `do`+`adapter`+`action` 这一种形态，见 af_adapters/ma.py 头部）。
    # 扩面批四（2026-11-30）后 MA_ACTIONS 共 15 枚（14 只读＋1 写向），IR 面可用全部 15 枚；
    # ⛔ 工具面（af_ma_query）仍只暴露只读 14 枚，写向走 IR＋授权闸。
    # 与 inbox 同一收口点：四面（CLI/HTTP/MCP/仿真）都从这里拿，没有"某一面接不到 MA"的分裂。
    registry.register(MaAdapter(endpoint=ma_endpoint, token=ma_token, dry_run=dry_run))
    # TV 联动（AF×TVPilot · G1 纯 A）：端点**缺省空串**——接线窗由 AF-PM 注入（⛔ 本层不写死地址、
    # ⛔ 不内置凭据；LAN 内无鉴权）。空串时 `call()` 显式拒发并留痕，⛔ 不猜、⛔ 不静默 dry_run。
    # 与 inbox/ma 同一收口点：四面（CLI/HTTP/MCP/仿真）都从这里拿，没有"某一面接不到 tv"的分裂。
    registry.register(TvAdapter(endpoint=tv_endpoint, dry_run=dry_run))
    # AF 只读取数族（AF-841 动态播报桥的数据源）：`do adapter:"af" action:"get_entity_history"`。
    # 只查 HA recorder、不写设备、不吃 grant；失败按事实降级（⛔ 不把问询打死）。
    # 与 inbox/ma/tv 同一收口点：四面（CLI/HTTP/MCP/仿真）都从这里拿。
    #
    # AF-842（2026-12-06）：**凭据根在这里显式注入**。`AfAdapter` 原来自己调无参
    # `get_config()` 兜底——那是必填位置参数，容器里抛 `TypeError` 被吞 ⇒ 空令牌 ⇒
    # d0 `E_HISTORY_SOURCE_UNAUTHORIZED` ⇒ v7 插值降级（用户真机"问询没有昨日时长"）。
    # 现在由 Runtime 用凭据根构造 `cfg` 传进去；取不到就**具名留痕**（⛔ 静默空串）。
    # 根的口径与 `_start_watch_impl`/`af_cli` 一致：`config_root` 显式优先，其次 store root。
    af_root = str(config_root or store_root or "")
    af_cfg: Any = None
    if af_root:
        try:
            from .af_config import get_config

            af_cfg = get_config(af_root)
        except Exception as exc:  # noqa: BLE001 —— 装配期失败要留痕，⛔ 吞掉
            logger.warning(
                "AF_TOKEN_RESOLVE_FAILED reason=config_unavailable root=%s err=%r"
                " —— af 只读取数族将拿空令牌（d0 会按事实降级）",
                af_root, exc,
            )
    registry.register(AfAdapter(dry_run=dry_run, now=clock.now, cfg=af_cfg, root=af_root))

    # AF-844（2026-12-07）：**装配期一行可见**——每个适配器实际是 dry_run 还是真发。
    # 真机腿漏传 `dry_run` 时（`af_cli._make_runtime` 的原 bug），这一行会在 watch.log 里
    # 明说 `af=True`，⛔ 不必等「问询没有昨日时长」这种下游症状才反推。
    # ⛔ 只打开关实值，不打任何凭据/参数。
    logger.info(
        "ADAPTER_DRY_RUN_ASSEMBLED dry_run=%s %s",
        bool(dry_run),
        " ".join(
            f"{adapter.name}={getattr(adapter, 'dry_run', None)}"
            for adapter in registry.values()
        ),
    )

    return Runtime(
        graph=graph,
        states=states,
        clock=clock,
        adapters=registry,
        quota=quota or Quota(),
        conf=conf or ConfidenceStore(),
        persist_dir=persist_dir,
        store_root=store_root,
        area_map=dict(area_map or {}),
        room_aliases=dict(room_aliases or {}),
    )

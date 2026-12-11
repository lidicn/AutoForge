"""AF ↔ MQTT 联动桥 —— ADM 联动执行计划·第 1 步 + 第 2 步。

角色边界（`20260929-联动协议修订-事件流与收件箱`）：

- AF 只发自己的语义主题 `af/automation/fired|failed`，**不 retained**（事件流不回放状态）；
- AF **投** `butler/inbox/speak|notify|tv`：契约 §1.5（DCD 2026-10-08）把 AF 升为编排中枢，
  收件箱是 DB **显式开放的公共入口**，所有权与校验权仍在 DB——AF 只投递，不替 DB 决定播不播
  （DB 收到后仍过 Sentinel 闸门）；
- AF 只读 `ma/insights`：读到后编译候选 → **进审批队列**，绝不自动部署
  （conf 封顶在 ask 档，与 `af_evo.ProposalSink.conf_cap` 同口径 0.59 < ask_max 0.60）；
- AF 读 `ma/presence` + `ma/device-health`（计划 §七 卡3，契约 §1.5）：只做"判形状 → 落盘 →
  由常驻侧按事件名注入总线"，**回调里不碰运行时**（收与消费在两个线程上，`EventBus` 没有锁）；
- AF **不订阅** `butler/inbox/*`——**能投 ≠ 能订**：订阅了就等于 AF 在读自己投递的回执，
  把"送达到 DB"这件事变成"AF 自己确认送达"。本模块把这条做成可断言的常量
  `FORBIDDEN_SUBSCRIPTIONS`，而不是注释里的一句"我们不订阅"。

连接与凭据一律交给机制层 `homesdk.mqtt`：缺 `MQTT_HOST` 即抛、缺凭据即抛、不匿名回退。
构造期不联网——`AfMqttBridge` 接受任何鸭子类型 client，所以门禁在没有 broker、
甚至没有 paho 的机器上也能真跑（`homesdk.mqtt` 对 paho 是惰性探测，导入本模块不要求它）。
"""

from __future__ import annotations

import inspect
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Mapping
from uuid import uuid4

from homesdk import mqtt as _mqtt
from homesdk import presence as _presence
from homesdk.adm.errors import (
    ADM_ERR_AUTH_REQUIRED,
    ADM_ERR_BROKER_UNREACHABLE,
    ADM_ERR_INTERNAL,
    ADM_ERR_PAYLOAD_INVALID,
)
from homesdk.adm.status import STATE_DEGRADED, STATE_OFFLINE, STATE_ONLINE, encode_status
from homesdk.config import MissingEnv

from . import af_ask_bridge as _ask_bridge
from . import af_linkage_feed as _feed
from .af_feedback import clock_now
from .af_time import SystemTimeSource, TimeSource, to_house_iso

__all__ = [
    "AfMqttBridge",
    "ASK_ANSWER_TOPIC",
    "ASK_PENDING_TOPIC",
    "FIRED_TOPIC",
    "FAILED_TOPIC",
    "INSIGHTS_TOPIC",
    "PRESENCE_TOPIC",
    "DEVICE_HEALTH_TOPIC",
    "BEHAVIOR_STATE_TOPIC",
    "PREDICTION_TOPIC",
    "PAYLOAD_VERSION_MAJOR",
    "IN_COUNT_BY_KIND",
    "LINKAGE_TOPICS",
    "FORBIDDEN_SUBSCRIPTIONS",
    "INBOX_KINDS",
    "INBOX_PREFIX",
    "INSIGHT_CONF_CAP",
    "PRESENCE_NAME",
    "STATUS_TOPIC",
    "PublishRefused",
    "caps_payload",
    "env_enabled",
    "inbox_publish",
    "make_ask_sink",
    "make_client",
    "make_linkage_feed",
    "preflight",
    "start_from_env",
    "current_bridge",
    "linkage_status",
]

logger = logging.getLogger("autoforge.mqtt")

#: 本仓的 ADM 域名标识（`adm/autoforge/*`，只发自己的）。
PRESENCE_NAME = "autoforge"

FIRED_TOPIC = "af/automation/fired"
FAILED_TOPIC = "af/automation/failed"
INSIGHTS_TOPIC = "ma/insights"
#: 计划 §七 卡3（契约 §1.5，DCD 2026-10-08）新增的两条入向订阅。库侧没有这两个常量
#: （`homesdk.presence` 只登记收件箱族），所以真源是契约表 §1.2 那两行 + 本仓白名单门
#: `scripts/check_topic_whitelist.py` 的登记；这两条字面量在本文件里**各只出现一次**，
#: 订阅、处理、判据都从常量走（卡1 那条"不许有第二份抄本"的课，同一形状）。
PRESENCE_TOPIC = "ma/presence"
DEVICE_HEALTH_TOPIC = "ma/device-health"
#: AF×MA 深度联动批一（DCD 裁定 `20261117-链主-AF-MA深度联动预案与契约v1四问` Q1＝甲·连字符；
#: 契约 §三 事件族）：两条新入向主题。命名逐字按裁定，⛔ 不发明变体、⛔ 不改现网三条。
#: 与 `ma/presence`／`ma/device-health` 同族——只入 `LINKAGE_TOPICS`／`LINKAGE_KIND_BY_TOPIC`
#: 两张表 ＋ `ingest_linkage` 一条分支，触发仍走既有 `on event.<name>`（⛔ 不立第六类 trigger）。
BEHAVIOR_STATE_TOPIC = "ma/behavior-state"
PREDICTION_TOPIC = "ma/prediction"
#: 公共信封 `payload_version` 的**已支持主版本**（契约 §三：加字段＝minor、删字段/改语义＝major）。
#: 只判主版本：同主版本的新次版本按"AF 忽略未知键"收；主版本不认 ⇒ 拒收并留痕（⛔ 不猜语义）。
#: ⛔ 不设"必填"：现网三条与本批两条在过渡期都可能不带它，自添必填＝整条入向线静默不生效。
PAYLOAD_VERSION_MAJOR = "1"
#: 主题 → 队列 kind（`af_linkage_feed`）。**这张表是入向的两类之唯一入口**：
#: 不在表里的主题一律走 `handle_message` 的"不是我的主题"分支，不会落盘、更不会触发。
LINKAGE_TOPICS: tuple[str, ...] = (
    PRESENCE_TOPIC,
    DEVICE_HEALTH_TOPIC,
    BEHAVIOR_STATE_TOPIC,
    PREDICTION_TOPIC,
)
LINKAGE_KIND_BY_TOPIC: dict[str, str] = {
    PRESENCE_TOPIC: _feed.KIND_PRESENCE,
    DEVICE_HEALTH_TOPIC: _feed.KIND_DEVICE_HEALTH,
    BEHAVIOR_STATE_TOPIC: _feed.KIND_BEHAVIOR_STATE,
    PREDICTION_TOPIC: _feed.KIND_PREDICTION,
}
#: kind → 入向计数键（`/api/health` 的 `inbound` 从 `counts` 读）。⛔ 不新造第四套词汇。
IN_COUNT_BY_KIND: dict[str, str] = {
    _feed.KIND_PRESENCE: "presence_in",
    _feed.KIND_DEVICE_HEALTH: "device_health_in",
    _feed.KIND_BEHAVIOR_STATE: "behavior_state_in",
    _feed.KIND_PREDICTION: "prediction_in",
}


def _payload_version_reject(payload: Mapping[str, Any]) -> tuple[str, str] | None:
    """事件族两条的公共信封闸（契约 §三）：只判 `payload_version` 的**主版本**。

    - 不带该键 / 空串 ⇒ `None`（收）：过渡期对端可能还没发信封，⛔ 不自添必填；
    - 主版本不认 ⇒ 返回 `("payload_version_unsupported", 细节)`，由调用方拒收留痕；
    - 同主版本的新次版本 ⇒ 收（契约"加字段＝minor，AF 忽略未知键"）。
    """
    raw = payload.get("payload_version")
    if raw is None or str(raw).strip() == "":
        return None
    text = str(raw).strip()
    if text.split(".", 1)[0] != PAYLOAD_VERSION_MAJOR:
        return (
            "payload_version_unsupported",
            f"payload_version={text!r}——本层只认主版本 {PAYLOAD_VERSION_MAJOR}（契约 §三：改语义＝major）",
        )
    return None
#: v1.28 R1「ask 双向桥」小爱腿：AF **自己的** `af/ask/*` 族（⛔ 不是 `butler/inbox/*`——
#: 那一族是 DB 的所有权面，本仓对它有 `FORBIDDEN_SUBSCRIPTIONS` 护栏）。
#: 主题名与载荷**逐字出自 DCD 裁定 2026-11-04 阶段2（C1/C2/C3/C4）**；字面量真源在
#: `af_ask_bridge`，桥与运行时取同一枚常量，⛔ 不在本文件再抄一份。
ASK_PENDING_TOPIC = _ask_bridge.ASK_PENDING_TOPIC
ASK_ANSWER_TOPIC = _ask_bridge.ASK_ANSWER_TOPIC
#: `presence` 没有公开的主题拼装口（`_topic` 是私有的），所以本仓自己拼这一条。
#: 它**不**复制进 `scripts/verify_adm_window.py`——那条是外部探针，共用常量就成了"读应用自己的
#: 常数去验应用"的自证，探针就再也读不出"AF 发错了主题"。
STATUS_TOPIC = f"adm/{PRESENCE_NAME}/status"

#: 收件箱主题前缀（投递面见本文件后段 `inbox_publish`）。禁订族与可投递名单都从它拼，
#: 不在下面再抄一遍字面量——前缀改错时"派生名单"与"订阅护栏"必须一起漂移，不能一个跟着动、
#: 一个停在旧值上（那样 AF 会一边往新主题发、一边继续按旧主题拒订）。
INBOX_PREFIX = "butler/inbox/"

#: 绝不订阅的主题族。inbox 的所有权与校验权在 DB（homesdk.presence.INBOX_TOPICS 就是那份白名单）。
FORBIDDEN_SUBSCRIPTIONS: tuple[str, ...] = tuple(sorted(_presence.INBOX_TOPICS)) + (
    f"{INBOX_PREFIX}#",
    f"{INBOX_PREFIX}*",
)

#: MA 洞察入审批时的 conf 上限：落在 ask 档（< `af_proposal.SHADOW_LOW`=0.60），
#: 于是 `ProposalManager.submit` 必然只出提案、不触达 `_auto_deploy`。
INSIGHT_CONF_CAP = 0.59

#: 桥的开关（生产在 compose 里给；未开启时 AF 行为与接入联动前逐字相同）。
ENV_ENABLED = "AUTOFORGE_MQTT"

#: 进程内保留的发布/拒绝记录上限（"只增不减"家族的既有纪律：有界，不是无限流水）。
MAX_HISTORY = 50

#: `af/automation/failed` 的 `error` 封顶。取契约表 §1.3 给展示类文本定的同一个数（500 字），
#: 因为 `fail_reason` 里会拼进异常 repr 与真机回执——不封顶等于把任意长度正文塞进 QoS 1 事件流。
MAX_ERROR_CHARS = 500

#: 执行链没写原因时的诚实占位。**不许退化成状态名**：`error` 恒等于 `"failed"` 时，
#: 这个字段携带的信息量是零，而 DB 侧正是拿它向用户解释"为什么失败"。
NO_FAILURE_REASON = "未记录失败原因（执行链未写入 fail_reason）"

#: `adm/autoforge/{caps,status}` 里对外声明的**计划号**（不是 AF 的发布号）：契约 v2.0 §7.1 逐字
#: 给三仓定的口径是「AF 2.6 / MA 1.4 / DB 2.7」，而本仓正在跑的就是 §六 那批 v2.6 联动任务。
#: 由 2.5 升上来是跟着这张表走的——`status.version` 与 `caps.version` 同口径（同一枚常量）。
PRESENCE_CAPS_VERSION = "2.6"


def env_enabled() -> bool:
    """`AUTOFORGE_MQTT` 是否被显式打开（空串/0/false 视为关）。"""
    raw = (os.environ.get(ENV_ENABLED) or "").strip().lower()
    return raw not in ("", "0", "false", "no", "off")


class BridgeUnavailable(RuntimeError):
    """桥无法安全启动（缺 broker 地址 / 缺凭据 / 无 paho）。"""


def preflight(*, peer: str = PRESENCE_NAME, allow_anonymous: bool = False) -> tuple[str, int, int]:
    """校验 broker 配置，返回 `(host, port, keepalive)`。

    刻意在**构造 paho client 之前**做：paho 没装的环境里，配置错误也必须看得见，
    不能被 `MqttUnavailable` 抢先遮住（否则"缺凭据"永远测不到）。
    """
    try:
        settings = _mqtt.broker_settings()
        _mqtt.resolve_credentials(peer, allow_anonymous=allow_anonymous)
    except MissingEnv as exc:
        raise BridgeUnavailable(f"MQTT 配置不完整（fail-closed）：{exc}") from exc
    return settings


def make_client(
    *,
    peer: str = PRESENCE_NAME,
    allow_anonymous: bool = False,
    qos: int = _mqtt.QOS,
    client_id_suffix: str | None = None,
) -> Any:
    """按部署环境构造并**连接** client。缺配置/缺 paho 一律抛，不返回"半成品桥"。"""
    host, port, keepalive = preflight(peer=peer, allow_anonymous=allow_anonymous)
    # 同机多容器共存（AF / MA 都用 homesdk、PID 都是 1）时，default_client_id 会撞成同一个
    # `homesdk-autoforge-1`，broker 按 client_id 踢旧连接 ⇒ 两边互踢重连、订阅永远不稳定。
    # 部署侧可经 MQTT_CLIENT_ID env 给 AF 一个独占 client_id；缺省仍用 default。
    client_id = os.environ.get("MQTT_CLIENT_ID") or _mqtt.default_client_id(peer)
    # AF-748（2026-11-09 真机实证）：**同一个 AF 容器里有两路进程**——`forge serve` 与它拉起的
    # `forge watch`——两侧都建桥，client_id 同取一个 `MQTT_CLIENT_ID` ⇒ broker 每 5 秒踢一次旧连接
    # （`/mosquitto/log` 现读累计 28 万+ 次 `already connected, closing old connection`），发布撞在
    # "刚被踢"的窗口就回 `rc=4`（`MQTT_ERR_NO_CONN`）⇒ `butler/inbox/speak` 根本出不去（TTS 无声）。
    # 部署侧只给 MQTT_CLIENT_ID（容器级 shared env），进程级身份只能在这里补：后缀缺省不带，
    # 带则拼在 env id 之后，保证**两路进程在 broker 眼里是两个客户端**。
    if client_id_suffix:
        client_id = f"{client_id}-{client_id_suffix}"
    try:
        client = _mqtt.get_client(
            client_id, peer=peer, allow_anonymous=allow_anonymous, qos=qos
        )
    except _mqtt.MqttUnavailable as exc:
        raise BridgeUnavailable(
            f"broker 配置齐了，但这个镜像里没有 paho-mqtt：{exc}"
        ) from exc
    client.connect(host, port, keepalive)
    if hasattr(client, "loop_start"):
        client.loop_start()
    return client


def make_ask_sink(*, clock: TimeSource | None = None, audit: Any = None) -> Any:
    """默认落点：进程内 ask 审批队列（`ProposalManager`，且**不带 deployer**）。

    ⚠️ 进程内 = 重启清零。生产入口现在用 `make_durable_ask_sink()`（DCD 20261002 §三 ④A
    要求"先持久化到独立队列"）；本工厂留给需要 conf 三级分流/审计联动的调用方与测试。

    为什么不是持久化的 `af_pending`：那条队列是**可执行**的（人点 approve 就落盘部署）。
    对端经 MQTT 投来的洞察要不要进那条队列属跨仓安全边界，已交 DCD；在此之前只进这条
    "只出提案、谁都部署不了"的队列（`INSIGHT_CONF_CAP` < ask_max，band 必为 ask）。
    """
    from .af_audit import AuditLog
    from .af_conf import ConfidenceStore
    from .af_feedback import FeedbackRecorder
    from .af_proposal import ProposalManager

    run_clock: TimeSource = clock if clock is not None else SystemTimeSource()
    conf = ConfidenceStore()
    log = audit if audit is not None else AuditLog()
    return ProposalManager(
        conf=conf,
        recorder=FeedbackRecorder(conf=conf, clock=run_clock, audit=log),
        clock=run_clock,
        audit=log,
        deployer=None,
    )


def make_durable_ask_sink(*, store_root: Any, clock: TimeSource | None = None) -> Any:
    """生产落点：MA 洞察进**只落盘、不可部署**的独立队列（`af_insight_queue`）。

    DCD `20261002` §三 ④A 裁的正是这条："先持久化到独立队列，仍不可直接部署
    （approve 之后才进 `af_pending`）"。与 `make_ask_sink` 的差别只有一条：
    进程内的提案重启即清零，磁盘上的不会。
    """
    from .af_insight_queue import InsightQueue, PersistentInsightSink

    return PersistentInsightSink(
        InsightQueue(Path(str(store_root)) / "insight_proposals", clock=clock)
    )


def make_linkage_feed(*, store_root: Any, clock: TimeSource | None = None) -> _feed.LinkageFeed:
    """在场/设备健康的落点（计划 §七 卡3）：与 `make_durable_ask_sink` 同一族——**只落盘**。

    目录与洞察队列分开（`linkage_events` vs `insight_proposals`）：前者是对端持续播的状态快照、
    超龄要裁，后者是等人判定的提案、满了要拒收，两条回收策略不能共用一个目录。
    """
    return _feed.LinkageFeed(Path(str(store_root)) / "linkage_events", clock=clock)


def caps_payload(
    *, tools: tuple[str, ...] | list[str] = (), version: str = "", extra: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """`adm/autoforge/caps` 的载荷。`tools` 由入口层（L2）传入——桥在 L1，不许 import `af_mcp`。"""
    caps: dict[str, Any] = {
        "mcp": bool(tools),
        "tools": list(tools),
        "version": version,
    }
    if extra:
        caps.update(extra)
    return caps


def _graph_doc(graph: Any) -> dict[str, Any] | None:
    """把 staging 里的 Graph 取成 IR 图文档 `{automations: [...]}`；取不到就 None（不猜形状）。"""
    if isinstance(graph, Mapping):
        return dict(graph)
    raw = getattr(graph, "raw", None)
    if isinstance(raw, Mapping):
        return dict(raw)
    automations = getattr(graph, "automations", None)
    if automations:
        docs = []
        for auto in automations:
            body = getattr(auto, "raw", None)
            if not isinstance(body, Mapping):
                return None  # 有一半取不到形状：宁可不带 IR，也不投递半份候选
            docs.append(dict(body))
        return {"automations": docs}
    return None


#: 契约表 `ma/insights` 的载荷形状（裁定 20261002 Q3）：
#: `{trace_id, ts, kind, persons[], room?, summary, evidence[], snapshot_url?}`——**没有 conf 这一项**。
#: 所以"缺 conf"不能当拒收理由（否则 AF 会把每一条按契约发来的洞察丢掉，而注册表才是唯一真源）；
#: 但"报了却报坏"（越界 / NaN / 非数）照旧拒收，且缺报必须记账成 `conf_reported=False`，
#: 让批的人看见"MA 没给置信度"，而不是被一个凭空造的数安慰。
def _conf_of_payload(payload: Mapping[str, Any]) -> tuple[float | None, bool]:
    """返回 `(置信度或 None, MA 有没有报这个数)`；None = 坏报，由调用方拒收。

    两件事分开判：
    - **缺报**：`conf`/`confidence` 两处都没有，或在场但是 `null`——MA 明确发 null 占位与根本不发
      这个键是同一件事，把它当坏报拒收等于让一个占位符实现把每条洞察丢掉（还是判例 1 那个
      静默归零，只是这回由 AF 自己动手）。按 `0.0` 收，必然落 ask 档。
    - **坏报**：报了但不是 [0,1] 的实数（越界 / NaN / 字符串 / 布尔）——对端确实给了一个数却没给对，
      照旧拒并留痕。`bool` 不算数：`True` 是 1 还是"是"，AF 不替对端解释。
    """
    raw = payload.get("conf")
    if raw is None:
        raw = payload.get("confidence")
    if raw is None:
        return 0.0, False
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None, True
    value = float(raw)
    if not 0.0 <= value <= 1.0:  # NaN 与自身比较为假，走不到 return
        return None, True
    return value, True


#: `transport` 记账的边界：载荷来自对端，不封顶就等于让 broker 决定我们的内存和面板宽度。
TRANSPORT_TEXT_LIMIT = 120
TRANSPORT_PERSON_LIMIT = 12
TRANSPORT_EVIDENCE_PREVIEW = 3


def _clip(value: Any, limit: int = TRANSPORT_TEXT_LIMIT) -> str:
    return str(value)[:limit]


def _transport_of(
    payload: Mapping[str, Any],
    *,
    id_key: str,
    conf_reported: bool,
) -> dict[str, Any]:
    """留住契约表 `ma/insights` 里 AF **不消费、但批的人要看**的那几项（有界）。

    这些字段不进 IR、不参与任何部署判定，只随提案落盘：`kind` 是词表分类，`persons[]` 是
    多人同框的当事人，`room`/`evidence` 是证据。`conf_reported` 记的是"MA 到底有没有报置信度"——
    缺报时 AF 按 0.0 落 ask 档，但面板不许把"没报"显示成"报了 0.0"（那会把对端的沉默
    读成对端的否定，也会让人以为这个数有来源）。
    """
    transport: dict[str, Any] = {"id_key": id_key, "conf_reported": conf_reported}
    kind = payload.get("kind")
    if kind is not None:
        transport["kind"] = _clip(kind)
    persons = payload.get("persons")
    if isinstance(persons, (list, tuple)):
        transport["persons"] = [_clip(p) for p in list(persons)[:TRANSPORT_PERSON_LIMIT]]
    room = payload.get("room")
    if room is not None:
        transport["room"] = _clip(room)
    evidence = payload.get("evidence")
    if isinstance(evidence, (list, tuple)):
        transport["evidence_count"] = len(evidence)
        transport["evidence_preview"] = [_clip(e) for e in list(evidence)[:TRANSPORT_EVIDENCE_PREVIEW]]
    ts = payload.get("ts")
    if ts is not None:
        transport["ts"] = _clip(ts)
    if payload.get("snapshot_url") is not None:
        transport["has_snapshot"] = True
    return transport


def _failure_reason(instance: Any) -> str:
    """出向 `error` 取执行链写下的原因：`InstanceManager.fail()` 把它落在 `ctx.context["fail_reason"]`。

    传状态名会让契约字段恒等于 `"failed"`——DB 拿到"失败了"而不是"为什么失败"，
    而 `af_executor` 的每条 `_fail()` 都带了具体原因（失败的动作、软失效的异常、收敛违约）。
    """
    context = getattr(getattr(instance, "ctx", None), "context", None)
    raw = context.get("fail_reason") if isinstance(context, Mapping) else None
    return _clip(str(raw or "").strip() or NO_FAILURE_REASON, MAX_ERROR_CHARS)


# ── 收件箱投递（`butler/inbox/*`，计划 §七 卡1，契约 §1.3/§1.5）───────────
# 前缀常量 `INBOX_PREFIX` 在本文件顶部（禁订族与投递名单共用同一枚，见那里）。

#: 库侧签名里**不给 IR 作者填**的入参：`client` 是机制层入参；`trace_id` 由 AF 每次现场生成
#: （裁定 20261004 §一 2：事件级，一次部署的两条事件不必同号——让 IR 手写就等于伪造因果链）；
#: `qos` 由契约 §1.3 钉 1，不在每个节点里重复一遍。
_INBOX_INTERNAL_ARGS = frozenset({"client", "trace_id", "qos"})

#: 可投递名单 = 库侧白名单去掉前缀（真源 `_presence.INBOX_TOPICS`，DB 那一份）：库侧加第四个动作时
#: 这里自动跟着长，不留第二份可以各自漂移的表。
INBOX_KINDS: frozenset[str] = frozenset(
    topic[len(INBOX_PREFIX):] for topic in _presence.INBOX_TOPICS if topic.startswith(INBOX_PREFIX)
)


class PublishRefused(RuntimeError):
    """broker 没收这条发布：`client.publish()` 回了非零 `rc`（未连接 / ACL 拒 / 协议错）。

    paho 在**没连上**的时候不抛异常，只回 `rc=MQTT_ERR_NO_CONN`，而 `homesdk.mqtt.publish` 把这个
    返回值原样交回、各家投递函数（含 `_presence._publish_inbox`）又把它丢弃。不查 rc，
    "一条都没出去"与"已经送达"在 AF 侧就是同一个读数——契约 §7.3 要点名消灭的正是这种静默。
    rc 的语义不在 AF 猜（没装 paho 的机器取不到那组常量），所以码统一给
    `ADM_ERR_BROKER_UNREACHABLE`，原值进 message 供人分辨是 ACL 还是掉线。
    """


def _raise_if_refused(info: Any, topic: str) -> None:
    rc = getattr(info, "rc", None)
    if rc:
        raise PublishRefused(f"{topic} 未被 broker 接受（publish rc={rc}）")


def _inbox_fields(kind: str) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """`(必填, 可选)` 字段名，读自 `homesdk.presence.<kind>` 的函数签名——AF 这一面零手抄 schema。

    长度上限、`ts` 类型、字段形态同理全部由库侧把：`_presence` 先校验再 publish，所以校验失败
    时线上一字节都没出（这是"载荷侧 fail-closed"能成立的根据，不是我们的修辞）。
    """
    func = getattr(_presence, kind, None)
    if not callable(func):
        return None
    required: list[str] = []
    optional: list[str] = []
    for name, param in inspect.signature(func).parameters.items():
        if name in _INBOX_INTERNAL_ARGS or param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        (optional if param.default is not inspect.Parameter.empty else required).append(name)
    return tuple(required), tuple(optional)


class _RecordingInboxClient:
    """一次投递的记录代理：`homesdk.mqtt.publish` 唯一用到的 duck 方法就是 `publish(...)`。

    dry_run 与真发**共用同一条路**，区别只在 `target`：没 target ⇒ 只记录不上线；有 ⇒ 原样转给桥的
    client。于是预演看到的载荷就是库侧 `json.dumps` 出来的那份上线字节，AF 不重拼第二遍——
    「dry_run 的展示有证据价值」要求的是这个，而不是一个只存在于测试里的假形状。
    实例按次创建、只装本次那一条，所以不是一条会增长的流水。
    """

    def __init__(self, target: Any = None) -> None:
        self.target = target
        # 按次创建、生命周期 = 一次投递，最多装那一条 ⇒ 有界性来自构造方式而不是裁剪代码
        # （所以它不是"忘了设上限的缓存"：判据要的是"会不会只增不减"，不是"有没有 MAX 常量"）。
        self.records: list[dict[str, Any]] = []  # bounded-cache: exempt(单次投递的记录代理：实例由 `inbox_publish` 每次调用新建、随调用返回即失引，结构上装不下第二条以远的记录；读侧是同函数里的 `records[-1]`)

    @property
    def _homesdk_qos(self) -> int:
        # QoS 取**被代理那个 client** 配过的值：`homesdk.mqtt.publish` 就是靠这个属性定档，
        # 在代理处重新默认一次等于把部署方的 QoS 覆盖掉。
        return getattr(self.target, "_homesdk_qos", _mqtt.QOS)

    def publish(self, topic: str, payload: Any = b"", *, qos: int = _mqtt.QOS, retain: bool = False) -> Any:
        self.records.append({"topic": topic, "payload": payload, "qos": qos, "retain": retain})
        if self.target is None:
            return None
        info = self.target.publish(topic, payload, qos=qos, retain=retain)
        _raise_if_refused(info, topic)
        return info


def _inbox_defect(topic: str, code: str, error: str, **extra: Any) -> dict[str, Any]:
    return {"published": False, "dry_run": False, "topic": topic, "code": code, "error": error, **extra}


def inbox_publish(
    kind: str,
    *,
    fields: Mapping[str, Any] | None = None,
    bridge: "AfMqttBridge | None" = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """投一条 `butler/inbox/<kind>`。三道 fail-closed，缺一即不上线（永不抛给执行链）。

    1. **载荷侧**：动作名、必填键、契约外的键、库侧长度/类型 ⇒ `ADM_ERR_PAYLOAD_INVALID`；
    2. **通道侧**：真发必须有桥（只有桥的 client 连着 broker），没桥 ⇒ `ADM_ERR_AUTH_REQUIRED`，
       这条就是计划验收点名的"缺凭据拒发"；`dry_run` 不需要桥（走记录代理）；
    3. **传输侧**：发布抛或 `rc≠0` ⇒ 交回桥的 `_account_publish_error` **同一套**记账
       （计数 + retained status 转 degraded + `ADM_ERR_BROKER_UNREACHABLE`）。

    返回体恒带 `topic`，失败必带 `code`；成功时 `payload` 是从上线那份 `body` 解析回来的，
    不是 AF 重拼的——所以"预演显示的内容"与"音箱该读到的内容"不可能长得不一样。
    """
    topic = INBOX_PREFIX + str(kind)
    params = dict(fields or {})
    if topic not in _presence.INBOX_TOPICS:
        return _inbox_defect(
            topic, ADM_ERR_PAYLOAD_INVALID, f"未知收件箱动作 {kind!r}（允许 {sorted(INBOX_KINDS)}）"
        )
    signature = _inbox_fields(str(kind))
    if signature is None:
        return _inbox_defect(
            topic,
            ADM_ERR_INTERNAL,
            f"主题 {topic} 已登记，但 `homesdk.presence.{kind}` 缺席——AF 不猜它的载荷形态",
        )
    required, optional = signature
    allowed = set(required) | set(optional)
    extra = sorted(str(k) for k in params if k not in allowed)
    if extra:
        # 多余的键**一律拒**而不是忽略：`{"tet": "..."}` 这种拼错的键若被静默丢掉，IR 作者读到
        # "动作执行成功"，音箱播的却是空文本——假绿的形状。
        return _inbox_defect(
            topic,
            ADM_ERR_PAYLOAD_INVALID,
            f"收件箱 {kind} 不接受这些键：{extra}（契约 §1.3 允许 {sorted(allowed)}）",
        )
    missing = [k for k in required if k not in params]
    if missing:
        return _inbox_defect(topic, ADM_ERR_PAYLOAD_INVALID, f"收件箱 {kind} 缺必填字段：{missing}")

    trace_id = uuid4().hex[:12]
    positional = [params[k] for k in required]
    keyword = {k: params[k] for k in optional if k in params}

    if dry_run:
        client: Any = _RecordingInboxClient()
    elif bridge is None:
        return _inbox_defect(
            topic,
            ADM_ERR_AUTH_REQUIRED,
            "MQTT 联动桥未上线（`AUTOFORGE_MQTT` 未开、broker 配置不齐或缺服务账号凭据）"
            "——收件箱投递 fail-closed，不静默丢弃，也不假装已经播报",
            trace_id=trace_id,
        )
    else:
        client = _RecordingInboxClient(bridge.client)

    func = getattr(_presence, str(kind))
    try:
        func(client, *positional, trace_id=trace_id, **keyword)
    except (_presence.PresenceError, TypeError, ValueError) as exc:
        return _inbox_defect(topic, ADM_ERR_PAYLOAD_INVALID, f"{type(exc).__name__}: {exc}", trace_id=trace_id)
    except Exception as exc:  # noqa: BLE001 —— 传输侧失败不能把执行链拖崩，但必须留痕（假绿即缺陷）
        if bridge is not None:
            result = bridge._account_publish_error(topic, exc)
        else:  # 代理不联网；真发必有桥。走到这里＝上面某道判据漏了，照实记账而不是报成功
            logger.warning("[mqtt] 收件箱投递 %s 失败（未记账到桥）：%r", topic, exc)
            result = {
                "published": False,
                "topic": topic,
                "error": repr(exc),
                "code": ADM_ERR_BROKER_UNREACHABLE,
            }
        result["trace_id"] = trace_id
        return result

    if not client.records:
        # 库函数返回了却一次 publish 都没产生：AF 无法证明上线内容 ⇒ 如实判失败，不猜"应该发了"。
        return _inbox_defect(
            topic, ADM_ERR_INTERNAL, f"`presence.{kind}` 未产生任何 publish 调用", trace_id=trace_id
        )
    record = client.records[-1]
    body = record["payload"]
    if bridge is not None and not dry_run:
        bridge._note_published(topic, body)
    return {
        "published": not dry_run,
        "dry_run": dry_run,
        "topic": topic,
        "trace_id": trace_id,
        "payload": json.loads(body),
        "body": body,
        "qos": record["qos"],
        "retain": record["retain"],
    }


class AfMqttBridge:
    """把 AF 的终态事件发出去、把 MA 洞察收进来。client 由调用方注入（生产用 `make_client`）。"""

    def __init__(
        self,
        client: Any,
        *,
        proposal_sink: Any = None,
        linkage_sink: Any = None,
        ask_answer_root: str | Path | None = None,
        clock: TimeSource | None = None,
        subscribe_insights: bool = True,
        subscribe_linkage: bool = True,
        subscribe_ask_answers: bool = True,
        presence: bool = True,
    ) -> None:
        self.client = client
        self.proposal_sink = proposal_sink
        #: AF-748：`presence=False` ⇒ 这座桥**只发事件、不发 status/caps、不设 LWT**。
        #: 给 `forge watch` 用（`serve` 才是身份 owner）：`advertise()` 是唯一设 will 的地方
        #: （`homesdk.presence.advertise` 里 `client.will_set(...)` + retained status），两路都调
        #: 就会同主题互发 `online`/`offline`，谁断谁把对方读成掉线。
        self.presence = presence
        #: v1.28 R1 小爱腿入向的**落点根**（`<store>/answer_inbox/`，与 WebUI 腿同一目录 ⇒
        #: 消费侧仍是 `af_live.read_answer_inbox` 那一条，不新开第二条消费路）。
        #: None = 没接线 ⇒ 该主题拒收并留痕（契约 §7.2「禁止静默丢弃」），⛔ 不静默吞下。
        self.ask_answer_root = ask_answer_root
        self.subscribe_ask_answers = subscribe_ask_answers
        #: 在场/设备健康的落盘队列（`af_linkage_feed.LinkageFeed`，鸭子类型注入：桥不构造它，
        #: 所以没有 broker、没有可写盘的机器上桥照样能真跑）。None = 没接线 ⇒ 拒收并留痕，
        #: 不静默收下（契约 §7.2「禁止静默丢弃」）。
        self.linkage_sink = linkage_sink
        self.clock: TimeSource = clock if clock is not None else SystemTimeSource()
        self.subscribe_insights = subscribe_insights
        self.subscribe_linkage = subscribe_linkage
        self.started = False
        self.published: list[dict[str, Any]] = []
        self.rejected: list[dict[str, str]] = []
        self.errors: list[str] = []
        #: 当前生效的联动降级码（契约 §7.2 的 `ADM_ERR_*`，非空 ⇒ retained status 转 degraded）。
        self.degraded: list[str] = []  # bounded-cache: exempt(降级码环形清单：唯一写入口 `mark_degraded()` 经 `_keep()` 按 MAX_HISTORY 裁剪并去重，传输恢复即清空。没有 TTL 腿——broker 没回来就不该自行过期成"健康"，所以它不进 BOUNDED_CACHES 给一条不存在的腿盖章)
        self.caps: dict[str, Any] = {}  # bounded-cache: exempt(整体替换的 caps 快照：唯一写入口 `advertise()` 每次 `dict(caps)` 覆盖，键集 = `caps_payload()` 的 mcp/tools/version 三键，不做增量增长)
        self.counts: dict[str, int] = {
            "fired": 0,
            "failed": 0,
            "insights_in": 0,
            "insights_rejected": 0,
            "presence_in": 0,
            "device_health_in": 0,
            "behavior_state_in": 0,
            "prediction_in": 0,
            "linkage_rejected": 0,
            "ask_answer_in": 0,
            "ask_answer_rejected": 0,
            "publish_errors": 0,
            "forbidden_seen": 0,
        }

    # ── 出向：presence + 事件 ─────────────────────────────────────────
    def advertise(self, *, caps: Mapping[str, Any] | None = None, offline: bool = False) -> None:
        """发布 `adm/autoforge/status`（retained JSON）+ LWT；`offline=True` 用于优雅退出。

        传过的 `caps` 记在桥上：降级之后传输恢复要靠它重发同一份 caps，否则对端会看到
        "在线了，但 caps 空了"这种比降级更难读的状态。
        """
        if caps is not None:
            self.caps = dict(caps)
        if not self.presence:
            # AF-748：本进程不是身份 owner ⇒ 不设 LWT、不发 retained status（两路都发会互踩）。
            return
        _presence.advertise(self.client, PRESENCE_NAME, caps=dict(caps) if caps else None, offline=offline)

    def mark_degraded(self, code: str) -> None:
        """登记一条联动降级码（同码只留一份，队列有界）。"""
        if code not in self.degraded:
            self._keep(self.degraded, code)

    def publish_degraded(self) -> dict[str, Any]:
        """把 retained status 转成 `degraded` + `reasons` 带码（计划 §六 第 3 项，契约 §7.1/§7.3）。

        载荷出自 `homesdk.adm.status.encode_status`——AF 不手写 status schema（0.3.2 规格 §三.1）。
        broker 都不可达时这条同样发不出去：失败照旧计数、不抛，对端拿到的仍是 LWT 的 offline，
        而不是"AF 假装自己一切正常"。
        """
        text = encode_status(
            STATE_DEGRADED,
            version=str(self.caps.get("version") or PRESENCE_CAPS_VERSION),
            degraded=True,
            reasons=list(self.degraded),
        )
        if not self.presence:
            # AF-748：降级快照也是 `adm/autoforge/status`（retained）⇒ 非 owner 进程只留本地记账，
            # ⛔ 不抢发：否则 serve 报 online、watch 报 degraded，对端读到的是最后一次写入者。
            return {"published": False, "topic": STATUS_TOPIC, "reason": "presence_disabled"}
        try:
            _raise_if_refused(_mqtt.publish(self.client, STATUS_TOPIC, text, qos=1, retain=True), STATUS_TOPIC)
        except Exception as exc:  # noqa: BLE001 —— 降级播报失败不能把执行链拖崩，也不能反循环
            self.counts["publish_errors"] += 1
            self._keep(self.errors, f"{STATUS_TOPIC}: {type(exc).__name__}: {exc}")
            logger.warning("[mqtt] degraded 快照发布失败（已计入 publish_errors）：%r", exc)
            return {"published": False, "topic": STATUS_TOPIC, "error": repr(exc)}
        self._keep(self.published, {"topic": STATUS_TOPIC, "payload": text})
        return {"published": True, "topic": STATUS_TOPIC, "payload": text}

    def _account_publish_error(self, topic: str, exc: BaseException) -> dict[str, Any]:
        """发布失败的**同一套**记账（`_publish` 与 `inbox_publish` 共用）。

        分两处各写一遍＝两处可以各自决定"要不要标降级"，而"broker 断了却没人把 status 翻成
        degraded"正是契约 §7.3 要消灭的静默失败。返回体带 `code`：失败必须带码（契约 §7.2 纪律）。
        """
        self.counts["publish_errors"] += 1
        self._keep(self.errors, f"{topic}: {type(exc).__name__}: {exc}")
        logger.warning("MQTT_PUBLISH_FAILED [mqtt] 发布 %s 失败（已计入 publish_errors）：%r", topic, exc)
        self.mark_degraded(ADM_ERR_BROKER_UNREACHABLE)
        self.publish_degraded()
        return {
            "published": False,
            "topic": topic,
            "error": repr(exc),
            "code": ADM_ERR_BROKER_UNREACHABLE,
        }

    def _note_published(self, topic: str, payload: Any) -> None:
        """发成功后的**同一套**收尾：进有界流水 + 传输回来了就清降级位重报在线（`_publish` 与收件箱共用）。

        不清降级位等于让对端永远读着一张旧病历；不重发 caps 则恢复后对端看到的是
        "在线了，但 caps 空了"——比降级更难读。
        """
        self._keep(self.published, {"topic": topic, "payload": payload})
        if self.degraded:
            self.degraded.clear()
            self.advertise(caps=self.caps or None)

    def _publish(self, topic: str, payload: dict[str, Any]) -> dict[str, Any]:
        """发一条不 retained 的事件。发布失败**不冒到执行链**，但必须留痕（假绿即缺陷）。"""
        try:
            _raise_if_refused(_mqtt.publish(self.client, topic, payload, retain=False), topic)
        except Exception as exc:  # noqa: BLE001 —— broker 抖动不该让自动化崩
            return self._account_publish_error(topic, exc)
        self._note_published(topic, payload)
        return {"published": True, "topic": topic, "payload": payload}

    @staticmethod
    def _keep(bucket: list, item: Any) -> None:
        bucket.append(item)
        if len(bucket) > MAX_HISTORY:
            del bucket[: len(bucket) - MAX_HISTORY]

    def _envelope(self, *, automation_id: str, instance_id: str, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """载荷形态对齐 ADM 主题契约表 §1.2：`{trace_id, ts, automation_id, ref}`。

        `trace_id` 是**事件级**（裁定 20261004 §一 2 C）：每次发布现场生成，只做单事件关联，
        同一次部署的 `fired` 与 `failed` 也不必同一枚号。因果链靠 `ref`（实例级）与发布者
        自己的存储元数据（`ingest_insight()` 的稳定身份优先取契约新增的 `insight_id`，
        上游 `trace_id` 只在 MA 补发之前代位，代位事实记在 `transport.id_key`），
        不承担跨仓串联——把它当链路号会让下游"按 trace_id 拉一屏日志"的语义从 1:1 变 1:N。

        `ref` 按裁定 20261002 §三 ②A 定义为**实例 id**（保持本实现，一次部署会 fire 多次，
        所以 deploy ref 语义更错）。`instance_id` 是同值过渡字段，**删除时点 = AF v2.6**
        （改名/删除属破坏性变更，须与停机窗同做），在此之前两边同写、下游任选其一。
        `ts` 走家庭墙钟口径（契约 §四），不是机器时区也不是 UTC。
        """
        payload: dict[str, Any] = {
            "trace_id": uuid4().hex[:12],
            "ts": to_house_iso(self.clock.now()),
            "automation_id": automation_id,
            "ref": instance_id,
            "instance_id": instance_id,
        }
        if extra:
            payload.update({k: v for k, v in extra.items() if v is not None})
        return payload

    def publish_fired(self, *, automation_id: str, instance_id: str, **extra: Any) -> dict[str, Any]:
        return self._publish(FIRED_TOPIC, self._envelope(automation_id=automation_id, instance_id=instance_id, extra=extra))

    def publish_failed(self, *, automation_id: str, instance_id: str, error: str = "", **extra: Any) -> dict[str, Any]:
        payload = self._envelope(automation_id=automation_id, instance_id=instance_id, extra=extra)
        payload["error"] = str(error)
        return self._publish(FAILED_TOPIC, payload)

    def publish_inbox(
        self, kind: str, *, fields: Mapping[str, Any] | None = None, dry_run: bool = False
    ) -> dict[str, Any]:
        """实例方法形态的收件箱投递（记账与状态翻转都在桥上，见 `inbox_publish`）。"""
        return inbox_publish(kind, fields=fields, bridge=self, dry_run=dry_run)

    #: speak 主题（DB 只订三条精确主题之一；⛔ 变体，见交接单 §1 坑1）
    SPEAK_TOPIC = "butler/inbox/speak"

    def publish_speak(
        self,
        *,
        trace_id: str,
        text: str,
        room: str = "",
        source: str = "autoforge",
        priority: int = 1,
        device: str = "",
    ) -> dict[str, Any]:
        """经桥的 client 向 `butler/inbox/speak` 发一条播报（DB §3 最小载荷，QoS1 不 retain）。

        ★ 为什么 raw 发而不是走 `inbox_publish('speak')`：DB 交接单 §2/§3 的**线缆契约**读
        `room`（room→小爱的绑定，缺则不出声，§6 坑3）与 `source`（按来源分桶限流）。而本镜像
        装的 `homesdk==0.3.2` 的 `presence.speak()` 只产出 `{trace_id,ts,text,role?,priority?,expires_at?}`
        ——**没有 room/source**，且 `inbox_publish` 会把 `room`/`source` 当"契约外键"拒发。
        DB 读的是 JSON 里的键（§2「这些是代码真正读的字段」），不是 homesdk 的函数签名，所以
        按 DB §3 的 wire 形状 raw 发是正确的；`role`/`expires_at` 等 homesdk 字段 DB「当前代码不读」。
        记账/降级复用桥同一套（`_account_publish_error`／`_note_published`），失败⛔ 不冒到执行链。
        """
        payload: dict[str, Any] = {
            "trace_id": str(trace_id),
            "text": str(text),
            "source": str(source or "autoforge"),
            "priority": int(priority),
        }
        if room:
            payload["room"] = str(room)
        # AF-847（2026-12-12）：`device`＝点名哪台设备出声（如"凯文知识小课堂"）。
        # 线缆契约（DB 侧）：`device` 为可选键，**空/缺省＝不点名**（DB 按 room/默认策略选）；
        # ⛔ 空串不再上线缆——一个 `"device": ""` 在 DB 侧会被当成"点了台无名设备"。
        if device:
            payload["device"] = str(device)
        try:
            _raise_if_refused(
                _mqtt.publish(self.client, self.SPEAK_TOPIC, payload, qos=1, retain=False),
                self.SPEAK_TOPIC,
            )
        except Exception as exc:  # noqa: BLE001 —— broker 抖动不许弄崩 ask
            return self._account_publish_error(self.SPEAK_TOPIC, exc)
        self._note_published(self.SPEAK_TOPIC, payload)
        return {"published": True, "topic": self.SPEAK_TOPIC, "payload": payload}

    def publish_ask_pending(
        self,
        *,
        ask_id: str,
        room: str = "",
        prompt: str = "",
        source: str = _ask_bridge.ASK_SOURCE,
        priority: int = _ask_bridge.ASK_PRIORITY,
        timeout_remaining: float | None = None,
    ) -> dict[str, Any]:
        """向 `af/ask/pending` 发一条挂起问询（DCD 裁定 2026-11-04 §2.3 C1/C3/C6）。

        QoS=1、**retain=false**（同 speak 腿：retained 会让对端重连后重复问一遍）。
        载荷逐字按 **C3** `{ask_id, room, prompt, source, priority}` ＋ C6 点名的
        `timeout_remaining`；身份不合法（空/超 64）时 `build_pending_payload` **当场抛**——
        这里不吞：发一条 DB 认不出身份的挂起比不发更糟，而执行链侧只按"旁路失败"记一行。

        失败计数/降级复用桥同一套（`_account_publish_error`／`_note_published`），
        ⛔ 不冒到 ask 执行链。
        """
        payload = _ask_bridge.build_pending_payload(
            ask_id=ask_id,
            room=room or None,
            prompt=prompt,
            source=source,
            priority=priority,
            timeout_remaining=timeout_remaining,
        )
        try:
            _raise_if_refused(
                _mqtt.publish(self.client, ASK_PENDING_TOPIC, payload, qos=1, retain=False),
                ASK_PENDING_TOPIC,
            )
        except Exception as exc:  # noqa: BLE001 —— broker 抖动不许弄崩 ask
            return self._account_publish_error(ASK_PENDING_TOPIC, exc)
        self._note_published(ASK_PENDING_TOPIC, payload)
        return {"published": True, "topic": ASK_PENDING_TOPIC, "payload": payload}

    def observe_terminal(self, instance: Any, state: str) -> dict[str, Any] | None:
        """`Runtime.add_terminal_observer` 的适配器：done→fired，failed→failed，其余不发。

        标识只取 `instance.instance_id`——审计第一轮那条 P0 就是把 `instance.id` 当标识用。
        载荷字段就是契约表 §1.2 那一行，不多带：`current_node_id` 一度被当 `node_id` 多发，
        但它是"失败时刻实例停在哪"而不是"哪个节点失败"（两条路径不必相等），也没进过契约行
        （裁定 20261004 §一 2：删）。
        """
        automation_id = str(instance.automation.id)
        instance_id = str(instance.instance_id)
        if state == "done":
            self.counts["fired"] += 1
            return self.publish_fired(automation_id=automation_id, instance_id=instance_id)
        if state == "failed":
            self.counts["failed"] += 1
            return self.publish_failed(
                automation_id=automation_id,
                instance_id=instance_id,
                error=_failure_reason(instance),
            )
        return None

    # ── 入向：ma/insights + 在场/设备健康 ─────────────────────────────
    def start(self, *, caps: Mapping[str, Any] | None = None) -> None:
        """上线：presence 广播 + 订阅洞察与联动入向主题。订阅表在此收口，禁订族先判后订。

        重复 `start()` 直接拒（审计 BUG-07）：每次重订都会重发一份 retained 上线、重挂一次
        `on_message`，对端把同一条自动化看到多次上线，而桥这侧的计数无从分辨。
        """
        if self.started:
            raise BridgeUnavailable(
                "桥已在位：要换订阅表或重发 caps，请先 `stop()` 再 `start()`，不要重复上线"
            )
        for topic in FORBIDDEN_SUBSCRIPTIONS:
            if topic == INSIGHTS_TOPIC:  # 白名单若被误改，宁可启动失败也不越界
                raise BridgeUnavailable(f"{INSIGHTS_TOPIC} 不该出现在禁订清单里（请核对裁定）")
        self.advertise(caps=caps)
        ask_leg = self.subscribe_ask_answers and self.ask_answer_root is not None
        if self.subscribe_insights or self.subscribe_linkage or ask_leg:
            self.client.on_message = self.handle_message
        if self.subscribe_insights:
            self.client.subscribe(INSIGHTS_TOPIC, qos=_mqtt.QOS)
        if self.subscribe_linkage:
            # 走 `subscribe_topic()`（唯一订阅入口）而不是裸 `client.subscribe`：禁订族判定与
            # `forbidden_seen` 留痕都收在那里，两条入向线共用一个口才有办法一条腿判红。
            for topic in LINKAGE_TOPICS:
                self.subscribe_topic(topic)
        if ask_leg:
            # v1.28 R1：小爱腿入口。没接线（`ask_answer_root is None`）时**不订**——
            # 订了却没人接住，等于给对端一个"发过去了"的假信号（与 linkage 同一条纪律）。
            self.subscribe_topic(ASK_ANSWER_TOPIC)
        self.started = True

    def stop(self) -> None:
        """优雅下线：显式发 retained `offline`（LWT 只覆盖异常断连），然后把 paho 那条网络线程收掉。

        审计 BUG-07 的"只连不停"在这一格收口：`make_client()` 起的是 paho 自己的网络线程
        （`loop_start()`），而 homesdk 的 `get_client()` 明确把连接与循环交给调用方，所以收尾
        也是调用方的责任，不等库补。收不干净就是每次重连泄漏一条线程 + 一个套接字——NAS 这种
        常驻形态下是一周后才显形的慢泄漏。
        """
        if not self.started:
            return
        self.advertise(offline=True)
        self.started = False
        client = self.client
        # 先摘回调：断开是异步的，`on_message` 若还挂着，"已下线"之后仍会消费消息并翻计数，
        # 桥的状态自述与盘上读数就分叉了。
        client.on_message = None
        # 两条收尾都是 paho 的脸（`make_client()` 里起的就是它）。失败就抛穿：下线这条路
        # 不静默吞异常，否则又造出一个"说了 offline、其实线程还在跑"的假绿。
        for name in ("loop_stop", "disconnect"):
            hook = getattr(client, name, None)
            if callable(hook):
                hook()

    def subscribe_topic(self, topic: str) -> bool:
        """唯一订阅入口：禁订族一律拒，并计数留痕。"""
        if topic in FORBIDDEN_SUBSCRIPTIONS or topic.startswith(INBOX_PREFIX):
            self.counts["forbidden_seen"] += 1
            self._keep(self.rejected, {"topic": topic, "reason": "forbidden_subscription"})
            return False
        self.client.subscribe(topic, qos=_mqtt.QOS)
        return True

    def handle_message(self, _client: Any, _userdata: Any, msg: Any) -> dict[str, Any]:
        """paho 回调：只认 `ma/insights`、联动入向主题（`LINKAGE_TOPICS` 表）与 `af/ask/answer`，别的主题即使被误投也只是计数。"""
        topic = msg.topic.decode("utf-8", "replace") if isinstance(msg.topic, bytes) else str(msg.topic)
        if topic not in LINKAGE_TOPICS and topic != INSIGHTS_TOPIC and topic != ASK_ANSWER_TOPIC:
            if topic in FORBIDDEN_SUBSCRIPTIONS or topic.startswith(INBOX_PREFIX):
                self.counts["forbidden_seen"] += 1
                self._keep(self.rejected, {"topic": topic, "reason": "forbidden_topic_not_handled"})
            else:
                self._keep(self.rejected, {"topic": topic, "reason": "unhandled_topic"})
            return {"handled": False, "reason": "topic_not_mine", "topic": topic}
        try:
            raw = msg.payload
            text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            payload = json.loads(text)
        except Exception as exc:  # noqa: BLE001 —— 对端发坏 JSON 是常态，拒收并留痕
            if topic == INSIGHTS_TOPIC:
                return self._reject("undecodable_payload", repr(exc))
            if topic == ASK_ANSWER_TOPIC:
                return self._reject_ask_answer("undecodable_payload", repr(exc))
            return self._reject_linkage(topic, "undecodable_payload", repr(exc))
        if not isinstance(payload, Mapping):
            detail = type(payload).__name__
            if topic == INSIGHTS_TOPIC:
                return self._reject("payload_not_object", detail)
            if topic == ASK_ANSWER_TOPIC:
                return self._reject_ask_answer("payload_not_object", detail)
            return self._reject_linkage(topic, "payload_not_object", detail)
        if topic == INSIGHTS_TOPIC:
            self.counts["insights_in"] += 1
            return self.ingest_insight(payload)
        if topic == ASK_ANSWER_TOPIC:
            return self.ingest_ask_answer(payload)
        return self.ingest_linkage(topic, payload)

    def _reject(
        self, reason: str, detail: str = "", code: str = ADM_ERR_PAYLOAD_INVALID
    ) -> dict[str, Any]:
        """收件面 fail-closed：拒绝必须带 `ADM_ERR_*` 码并留痕（契约 §7.2 纪律「禁止静默丢弃」）。"""
        self.counts["insights_rejected"] += 1
        self._keep(self.rejected, {"reason": reason, "detail": detail, "code": code})
        logger.warning("[mqtt] 丢弃 ma/insights：%s %s（code=%s）", reason, detail, code)
        return {"handled": False, "reason": reason, "detail": detail, "code": code}

    def ingest_insight(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """洞察 → 候选 IR（有 intent 时经 `af_draft` 编译）→ 审批队列。永远只到 ask 档。

        键名以**契约表**为准：`ma/insights` 发的是 `{trace_id, ts, kind, persons[], room?, summary,
        evidence[], snapshot_url?}`。AF 早先自定的 `hypothesis_id` / `natural_language` 作为别名继续收
        （MA 侧承诺"旧键保留到 DB/AF 迁完"），两个方向都能进来，用的是哪个键记在 `transport` 里。

        稳定身份（去重与回灌用的那个键）按裁定 20261004 §五 Q2 的次序是
        `insight_id` → 旧键 `hypothesis_id` → `trace_id`（代位，见上）。
        """
        hypothesis_id_raw = payload.get("hypothesis_id")
        uses_legacy_id = hypothesis_id_raw is not None and str(hypothesis_id_raw).strip() != ""
        insight_id = str(payload.get("insight_id") or "").strip()
        # 稳定身份按裁定 20261004 §五 Q2 优先 `insight_id`；`trace_id` 是追踪号（每次现场生成），
        # 只在 MA 还没补发 `insight_id` 时代位，且代位这件事必须落在 `transport.id_key` 上可查——
        # 否则"用追踪号去重"这条临时口径会悄悄变成永久口径。
        hypothesis_id = insight_id or str(hypothesis_id_raw or payload.get("trace_id") or "").strip()
        if not hypothesis_id:
            return self._reject("missing_insight_id")
        natural_language = str(
            payload.get("natural_language") or payload.get("insight") or payload.get("summary") or ""
        ).strip()
        intent = payload.get("intent")
        if not natural_language and not isinstance(intent, Mapping):
            return self._reject("missing_natural_language_and_intent")
        conf, conf_reported = _conf_of_payload(payload)
        if conf is None:
            return self._reject("conf_out_of_range", str(payload.get("conf") or payload.get("confidence")))
        if self.proposal_sink is None:
            # 这不是对端的载荷有问题，是 AF 自己没接住——兜底码，别让 DB 以为是它发错了东西。
            return self._reject(
                "no_proposal_sink_wired", "AF 侧没接审批落点", code=ADM_ERR_INTERNAL
            )
        transport = _transport_of(
            payload,
            id_key=(
                "insight_id"
                if insight_id
                else "hypothesis_id" if uses_legacy_id else "trace_id"
            ),
            conf_reported=conf_reported,
        )

        capped = min(conf, INSIGHT_CONF_CAP)
        suggested_ir: dict[str, Any] | None = None
        summary = natural_language
        if isinstance(intent, Mapping):
            from . import af_draft  # 延迟 import：桥不该在 import 期拖进编译管线

            try:
                draft = af_draft.draft_intent(dict(intent), session_id=f"mqtt:{hypothesis_id}")
            except Exception as exc:  # noqa: BLE001 —— 候选编译失败就退回纯 NL 提案，但必须留痕
                self._keep(self.errors, f"draft_intent: {exc!r}")
                logger.warning("MQTT_INTENT_COMPILE_FAILED [mqtt] intent 编译失败，退回无 IR 提案：%r", exc)
            else:
                summary = str(draft.get("summary") or natural_language)
                staged = af_draft.get_staged(draft["ref"])
                suggested_ir = _graph_doc(staged.get("graph"))
        result = self.proposal_sink.submit(
            hypothesis_id=hypothesis_id,
            natural_language=summary,
            conf=capped,
            suggested_ir=suggested_ir,
            source="ma",
            transport=transport,
        )
        return {
            "handled": True,
            "proposal_id": str(getattr(result, "proposal_id", "") or ""),
            "conf_submitted": capped,
            "conf_reported": conf_reported,
            "had_ir": suggested_ir is not None,
        }

    def ingest_linkage(self, topic: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """在场 / 设备健康 / 事件族两条 → **落盘**。这里不碰总线、不触发任何自动化。

        收在 paho 回调线程、消费在常驻 tick 线程，而 `EventBus` 没有锁——所以回调只做"判形状 +
        原子写一条文件"，线程交接由 `poll_linkage()` 那条扫描完成（队列本身就是那条接缝，
        顺带给了"重启不丢"）。

        拒收口径只有**契约写死的**那几条（§1.2 两行 + 裁定 20261004 的 `trace_id` 事件级口径
        + 批一事件族 §三 的 `payload_version` **主版本**），AF 不自添必填——自添必填的对端代价是
        "整条入向线静默不生效"，那比收下半份更难查：
        - `trace_id` 空：各条载荷都列了它，跨仓排障靠它（§1.3 护栏 4）。
        - `members` 不是数组：在场快照没有成员集合，落成"家里没人"会让按在场写的自动化
          **反过来**动作，比丢一条更糟。**空数组是合法的**（真没人）。
        - `stable_id` 空：契约 §1.2 明写**必须非空**，迁移类事件靠它认身份。
        - `total` 不是整数：丢掉这一键照常收（它是展示项，不是身份也不是状态）。
        - `payload_version` 主版本不认（**只对事件族两条**）：契约 §三 写死"删字段/改语义＝major、
          须新旧双发期"，拿着不认的主版本去猜字段语义＝假绿。**不带该键照收**（过渡期，§三 的
          "AF 忽略未知键"同理）；现网两条（presence/device-health）⛔ 不走这条闸——本批不动它们。
        """
        kind = LINKAGE_KIND_BY_TOPIC.get(topic)
        if kind is None:  # 由 handle_message 的表守住；走到这里说明那张表被改坏了
            return self._reject_linkage(topic, "unknown_linkage_topic", repr(topic), ADM_ERR_INTERNAL)
        trace_id = _clip(str(payload.get("trace_id") or "").strip())
        if not trace_id:
            return self._reject_linkage(topic, "missing_trace_id", "载荷没有 trace_id")
        peer_event_id = ""
        if kind == _feed.KIND_PRESENCE:
            raw_members = payload.get("members")
            if not isinstance(raw_members, (list, tuple)):
                return self._reject_linkage(
                    topic, "members_not_list", f"收到 {type(raw_members).__name__}"
                )
            members = _feed.members_of(raw_members)
            data: dict[str, Any] = {"members": members}
            total = payload.get("total")
            if isinstance(total, int) and not isinstance(total, bool):
                data["total"] = total
            subject = _clip("，".join(
                str(item["member_id"]) for item in members if item.get("member_id")
            ))
        elif kind == _feed.KIND_DEVICE_HEALTH:
            stable_id = str(payload.get("stable_id") or "").strip()
            if not stable_id:
                return self._reject_linkage(topic, "missing_stable_id", "契约 §1.2 要求非空")
            data = _feed.device_data_of(payload)
            subject = _clip(str(data.get("device_id") or data.get("entity_id") or ""))
        elif kind == _feed.KIND_BEHAVIOR_STATE:
            bad = _payload_version_reject(payload)
            if bad is not None:
                return self._reject_linkage(topic, bad[0], bad[1])
            data = _feed.behavior_data_of(payload)
            subject = _clip(
                str(data.get("member_id") or data.get("member") or data.get("state") or "")
            )
            peer_event_id = _clip(str(payload.get("event_id") or "").strip())
        else:
            bad = _payload_version_reject(payload)
            if bad is not None:
                return self._reject_linkage(topic, bad[0], bad[1])
            data = _feed.prediction_data_of(payload)
            subject = _clip(str(data.get("room") or data.get("next_arrival") or ""))
            peer_event_id = _clip(str(payload.get("event_id") or "").strip())
        if self.linkage_sink is None:
            return self._reject_linkage(
                topic, "no_linkage_sink_wired", "生产入口要给 af_linkage_feed.LinkageFeed",
                ADM_ERR_INTERNAL,
            )
        record = _feed.LinkageRecord(
            # 事件族两条带契约信封 `event_id` ⇒ 用它做落盘身份（跨仓对齐同一次事件）；
            # 现网两条的历史形状是 AF 侧现场生成（⛔ 本批不动）。
            event_id=peer_event_id or uuid4().hex[:12],
            kind=kind,
            topic=topic,
            trace_id=trace_id,
            received_at=clock_now(self.clock),
            subject=subject,
            data=data,
        )
        self.linkage_sink.append(record)
        self.counts[IN_COUNT_BY_KIND.get(kind, "presence_in")] += 1
        return {
            "handled": True,
            "kind": kind,
            "topic": topic,
            "event_id": record.event_id,
            "subject": subject,
        }

    def poll_linkage(self, *, max_age_s: float = _feed.TRIGGER_MAX_AGE_S) -> list[Any]:
        """常驻侧取"本次进程还没消费过"的入向事件（tick 线程调，见 `af_cli` 的 watch 接线）。

        超龄条目只推进水位线、**不返回**：一条小时级的旧掉线快照若在开机瞬间被当成触发，
        就会拿着早已过期的事实去下发。"重启不丢"说的是记录，不是补触发。
        """
        if self.linkage_sink is None:
            return []
        return list(self.linkage_sink.poll_new(max_age_s=max_age_s))

    def linkage_stats(self) -> dict[str, Any]:
        """队列读数（`/api/health` 经 `linkage_status` 读这里）。没接线如实报 `wired: False`。"""
        if self.linkage_sink is None:
            return {"wired": False}
        return {"wired": True, **self.linkage_sink.stats()}

    def _reject_linkage(
        self,
        topic: str,
        reason: str,
        detail: str = "",
        code: str = ADM_ERR_PAYLOAD_INVALID,
    ) -> dict[str, Any]:
        """联动入向的 fail-closed 拒收：带码、留痕、单独计数，不落盘（契约 §7.2 禁止静默丢弃）。

        不共用 `_reject()`：那条记的是 `insights_rejected`。洞察与在场/健康是两条队列、两个对端契约，
        混进同一枚计数就分不清"MA 的洞察坏了"和"整条入向线根本没接上"——后者是要立刻查的。
        """
        self.counts["linkage_rejected"] += 1
        self._keep(self.rejected, {"topic": topic, "reason": reason, "detail": detail, "code": code})
        logger.warning("MQTT_LINKAGE_DROP [mqtt] 丢弃 %s：%s %s（code=%s）", topic, reason, detail, code)
        return {"handled": False, "topic": topic, "reason": reason, "detail": detail, "code": code}

    def ingest_ask_answer(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """小爱腿入向：`af/ask/answer` → 验形 + 签名落 `answer_inbox/`（消费侧仍是 ticker 那条）。

        **载荷逐字按 DCD 裁定 2026-11-04 §2.3 C4**：`{ask_id, answer:"yes"/"no", raw_text}`
        —— MVP 只两值，带参数回答整条拒（§八.3）。分类**归 DB**（C5），AF 只把 `verdict`
        落进被签名的 `answer` 格；读侧据此走 `executor.answer(verdict=…)`，⛔ 不对 `raw_text`
        二次分类（`homesdk` 会把 unknown 映成 `no`，再分一次可能把 yes 悄悄翻成 no）。

        ⛔ 本方法**不推进实例、不碰 runtime**：paho 线程只做"判形状 + 原子写一条"，交棒给
        `af_live.read_answer_inbox`（与 `ingest_linkage` 同一条纪律：回调线程不驱动执行链）。

        缺密钥（`AUTOFORGE_INBOX_KEY` 未配）⇒ **当场拒**，不写一份读侧必然丢的文件：
        那正是 AF-732 之前"接口 200、答案蒸发"的假绿形状，本件不复制它。
        """
        if self.ask_answer_root is None:
            return self._reject_ask_answer(
                "no_ask_answer_root_wired", "AF 侧没接应答落点（answer_inbox）", ADM_ERR_INTERNAL
            )
        try:
            normalized = _ask_bridge.parse_answer_payload(payload)
        except _ask_bridge.AnswerRejected as exc:
            return self._reject_ask_answer(exc.reason, exc.detail)
        try:
            written = _ask_bridge.write_answer_inbox_file(
                self.ask_answer_root,
                ask_id=normalized["ask_id"],
                # C4：`raw_text` 只当诊断原文，**投票以 `verdict` 为准**（C5：分类归 DB）；
                # 两者都落进被签名的载荷 ⇒ 分类结果与原文一起受签名保护（⛔ 不可篡改翻转）。
                text=normalized["raw_text"],
                room=payload.get("room"),
                verdict=normalized["verdict"],
                # 信道判定优先：本腿只可能是小爱，⛔ 不采信载荷自述（自称别的已在解析处拒）。
                via=_ask_bridge.ANSWERED_VIA_XIAOMI,
                require_key=True,
                now=clock_now(self.clock),
            )
        except _ask_bridge.AnswerRejected as exc:
            return self._reject_ask_answer(exc.reason, exc.detail, ADM_ERR_INTERNAL)
        except Exception as exc:  # noqa: BLE001 —— 落盘异常不冒到 paho 回调外
            # ⛔ 只记异常类型：detail 会进 `stats()` 的对端可读面，路径/正文一律不外泄。
            self._keep(self.errors, f"{ASK_ANSWER_TOPIC}: {type(exc).__name__}")
            return self._reject_ask_answer("write_failed", type(exc).__name__, ADM_ERR_INTERNAL)
        self.counts["ask_answer_in"] += 1
        return {
            "handled": True,
            "topic": ASK_ANSWER_TOPIC,
            "ask_id": normalized["ask_id"],
            "via": written["via"],
            "inbox": written["name"],  # 只回文件名，⛔ 不回绝对路径
        }

    def _reject_ask_answer(
        self, reason: str, detail: str = "", code: str = ADM_ERR_PAYLOAD_INVALID
    ) -> dict[str, Any]:
        """小爱腿入向的 fail-closed 拒收：带码、留痕、单独计数（契约 §7.2 禁止静默丢弃）。

        不共用 `_reject()`／`_reject_linkage()`：三条入向线三个对端，混进同一枚计数就分不清
        "小爱腿断了"与"洞察坏了"——前者意味着 ask 通道整条不生效。
        """
        self.counts["ask_answer_rejected"] += 1
        self._keep(
            self.rejected,
            {"topic": ASK_ANSWER_TOPIC, "reason": reason, "detail": detail, "code": code},
        )
        logger.warning(
            "MQTT_ASK_ANSWER_DROP [mqtt] 丢弃 %s：%s %s（code=%s）",
            ASK_ANSWER_TOPIC, reason, detail, code,
        )
        return {"handled": False, "topic": ASK_ANSWER_TOPIC, "reason": reason, "detail": detail, "code": code}

    def stats(self) -> dict[str, Any]:
        return {
            "started": self.started,
            "counts": dict(self.counts),
            "recent_published": list(self.published),
            "recent_rejected": list(self.rejected),
            "recent_errors": list(self.errors),
        }


def start_from_env(
    *,
    tools: tuple[str, ...] | list[str] = (),
    version: str = PRESENCE_CAPS_VERSION,
    proposal_sink: Any = None,
    linkage_sink: Any = None,
    ask_answer_root: str | Path | None = None,
    clock: TimeSource | None = None,
    allow_anonymous: bool = False,
    presence: bool = True,
    client_id_suffix: str | None = None,
    subscribe_insights: bool = True,
    subscribe_linkage: bool = True,
) -> AfMqttBridge | None:
    """按环境变量拉起桥；未开启时返回 None（AF 行为与接入联动前逐字相同）。

    开启但配置不齐 → 抛 `BridgeUnavailable`（fail-closed：宁可拒绝启动，也不静默降级成
    "看起来在跑、其实一句都没说"的假桥）。

    `version` 的默认值是**计划号本身**而不是空串：裁定 20261002 Q7 规定 `caps.version` = 计划号，
    而这条是 retained 发布——空串会被 DB 读成"AF 报了一个没有版本号的 caps"，且要等对端查账才看得见。
    """
    if not env_enabled():
        return None
    client = make_client(allow_anonymous=allow_anonymous, client_id_suffix=client_id_suffix)
    bridge = AfMqttBridge(
        client,
        proposal_sink=proposal_sink,
        linkage_sink=linkage_sink,
        ask_answer_root=ask_answer_root,
        clock=clock,
        presence=presence,
        subscribe_insights=subscribe_insights,
        subscribe_linkage=subscribe_linkage,
    )
    bridge.start(caps=caps_payload(tools=tools, version=version))
    return bridge


_BRIDGES: list[AfMqttBridge] = []


def current_observers() -> tuple[Callable[[Any, str], None], ...]:
    """Runtime 终态旁观者清单（进程级；单写者锁已保证同机单实例）。"""
    return tuple(bridge.observe_terminal for bridge in _BRIDGES)


def attach(bridge: AfMqttBridge) -> None:
    """让每个新 Runtime 的终态都流向这座桥（等价于"自动化一落地就吱一声"）。"""
    if bridge not in _BRIDGES:  # 按桥本体去重：bound method 每次取都是新对象
        _BRIDGES.append(bridge)


def current_bridge() -> AfMqttBridge | None:
    """健康面取桥用（裁定 20261007 §二 丁A）。

    取**最后** attach 的一座：`serve` 的顺序是 `build_app` → `_start_linkage_bridge`，
    桥在 app 装配完之后才存在，所以调用方只能在**每次请求时**回读这里，不能在装配期抓引用
    ——装配期抓到的一直是 None，`/health` 就会永远回答"没接线"。
    """
    return _BRIDGES[-1] if _BRIDGES else None


def linkage_status(bridge: "AfMqttBridge") -> dict[str, Any]:
    """健康面读数（契约 §7.3 degrade-flag 档，裁定 20261007 §二 丁A）。

    状态词汇取自 `homesdk.adm.status` 的三个常量——AF 不在这里抄第四套说法
    （0.3.2 规格 §三.1「删手写 ADM 常量/状态 schema」）。降级码就是 retained status
    载荷里那份 `reasons`，两处读到的必须同一来源，否则会出现"对端看到 degraded、
    本机 `/health` 说一切正常"这种自相矛盾的读数。
    """
    reasons = list(bridge.degraded)
    if not bridge.started:
        state = STATE_OFFLINE  # 桥对象在但没跑起来（connect 失败或已 stop）——不等于在线
    elif reasons:
        state = STATE_DEGRADED
    else:
        state = STATE_ONLINE
    return {
        "wired": True,
        "state": state,
        "degraded": bool(reasons),
        "reasons": reasons,
        "publish_errors": bridge.counts.get("publish_errors"),
        # 卡3 的入向半边：订了哪两条、收了多少、拒了多少、队列现在多重。
        # `feed.wired=False` 就是"桥在、但没给落盘队列"——此时每条入向事件都在拒收计数里，
        # 读数会显示 `rejected` 一路涨而 `presence_in` 恒零，这比"看着健康其实全丢了"好读。
        # 洞察那条线以前只有 `counts`、没有脸（`insights_in`/`insights_rejected` 自 `:805`/`:813`
        # 就在记，`stats()` 也带出，但健康面读不到）⇒ 现网只能证明"消息到过"，证不了"订了没有"。
        # 这三键把已有状态原样接出去：⛔ 不新造对外面、⛔ 不动 `state`/`degraded` 语义
        # （那面的形制由裁定 20261007 §二 丁A 定过），`insights_subscribed` 与 `subscribed` 同形（列表，未订＝空）。
        "inbound": {
            "subscribed": list(LINKAGE_TOPICS) if bridge.subscribe_linkage else [],
            "insights_subscribed": [INSIGHTS_TOPIC] if bridge.subscribe_insights else [],
            "presence_in": bridge.counts.get("presence_in"),
            "device_health_in": bridge.counts.get("device_health_in"),
            # 事件族两条（AF×MA 批一）：与上面两条同形——订阅清单直接来自 LINKAGE_TOPICS，
            # 计数来自 counts；⛔ 不新造对外面（挂既有 `/api/health` 的 inbound 块）。
            "behavior_state_in": bridge.counts.get("behavior_state_in"),
            "prediction_in": bridge.counts.get("prediction_in"),
            "insights_in": bridge.counts.get("insights_in"),
            "insights_rejected": bridge.counts.get("insights_rejected"),
            "rejected": bridge.counts.get("linkage_rejected"),
            "feed": bridge.linkage_stats(),
        },
    }


def detach(bridge: AfMqttBridge) -> None:
    if bridge in _BRIDGES:
        _BRIDGES.remove(bridge)

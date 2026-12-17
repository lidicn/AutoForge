"""`forge` CLI —— build / run / sim 三个子命令。

两道闸串行、**不可调换**（KICKOFF §2-4）：
    `forge build` 验**安全** → `forge sim` 验**逻辑**
`sim` / `run` 内部会先跑 `build`，安全闸不过就**根本不进仿真**。
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import sys
import threading
from pathlib import Path
from typing import Any

import typer

from .af_adapters import DEFAULT_HA_URL, DEFAULT_HTTP_ALLOWED_HOSTS, HAAdapter, HAStateProvider, HATransport
from .af_atomic import atomic_write_text
from .af_conf import ConfidenceStore, AUTO_MIN, SHADOW_LOW
from .af_ir import IRValidationError, load_graph
from .af_nl import render_graph
from .af_runtime import Runtime, build_runtime
from .af_scanner import DeviceGuardRegistry, StaticScanner, live_preflight
from .af_state import peek_state
from .af_time import SystemTimeSource
from .af_spec import SpecError, compile_spec, graph_to_raw, render_spec
from .af_store import DEFAULT_STORE_ROOT, GraphStore, diff_graphs
from .af_vhass import FakeHAAdapter, seed_from_graph
from .af_metrics import DEFAULT_BUFFER_DIR, Ingester, MetricsAggregator
from .af_config import get_config
from .af_error_knowledge import ErrorKnowledge
from .af_experience import ExperienceStore
from .af_telemetry import TelemetryStore

app = typer.Typer(no_args_is_help=True, help="AutoForge —— Agent 为中心的智能家居自动化平台")

EXIT_OK = 0
EXIT_SCAN_ERROR = 1
EXIT_IR_ERROR = 2


def _load(path: Path):
    try:
        return load_graph(path)
    except IRValidationError as exc:
        typer.echo(f"[IR 校验失败] {exc}", err=True)
        raise typer.Exit(code=EXIT_IR_ERROR)
    except FileNotFoundError:
        typer.echo(f"[找不到文件] {path}", err=True)
        raise typer.Exit(code=EXIT_IR_ERROR)


def _load_json_mapping(path: str | None) -> dict[str, str]:
    """加载 `{"entity_id": "..."}` 形态的 JSON（实体清单或 ACL 表）。"""
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        return {str(k): str(v) for k, v in data.items()}
    # 也接受数组形态的实体清单
    return {str(x): "rw" for x in data}


def _known_entities(path: str | None) -> set[str] | None:
    """加载实体白名单（数组或对象），无路径返回 None。"""
    if not path:
        return None
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        return {str(k) for k in data}
    return {str(x) for x in data}


def _gate(
    graph,
    show_nl: bool = True,
    entities_path: str | None = None,
    acl_path: str | None = None,
    guard_path: str | None = None,
    store_root: str = DEFAULT_STORE_ROOT,
) -> bool:
    """第一道闸：静态扫描 + NL 渲染（含覆盖率）。返回是否通过。"""
    known = None
    if entities_path:
        data = json.loads(Path(entities_path).read_text(encoding="utf-8"))
        known = set(data) if isinstance(data, list) else set(data)
    # v1.7.4：CLI build 也加载 entity_health，否则 TRIGGER_STALE 闸在 CLI 模式不生效
    try:
        from .af_catalog import DeviceCatalog
        entity_health = DeviceCatalog(store_root).health_map()
    except Exception:
        import logging
        logging.getLogger("autoforge.cli").warning(
            "device_health load failed, TRIGGER_STALE gate degraded", exc_info=True
        )
        entity_health = None

    # P0-8：CLI 也加载 device_guard（从 store 的 device_acl.json），让 Tier-0 规则在 CLI 模式生效
    # 显式 --guard 优先；否则尝试从 store_root 加载；都没有则用旧 entity_acl 兜底
    device_guard = None
    if guard_path:
        device_guard = DeviceGuardRegistry.from_file(guard_path)
    else:
        try:
            from .af_service import load_device_guard
            from .af_store import GraphStore
            device_guard = load_device_guard(GraphStore(store_root))
        except Exception:
            import logging
            logging.getLogger("autoforge.cli").warning(
                "device_guard load failed, gate running WITHOUT Tier-0 device protection", exc_info=True
            )
            device_guard = None

    if device_guard is not None:
        scanner = StaticScanner(graph, known_entities=known, device_guard=device_guard, entity_health=entity_health,
                                http_allowed_hosts=DEFAULT_HTTP_ALLOWED_HOSTS)
    else:
        scanner = StaticScanner(graph, known_entities=known, entity_acl=_load_json_mapping(acl_path) or None, entity_health=entity_health,
                                http_allowed_hosts=DEFAULT_HTTP_ALLOWED_HOSTS)
    result = scanner.scan()
    typer.echo("── 安全闸（forge build）──")
    typer.echo(result.render())
    if show_nl:
        typer.echo("\n── 自然语言（确定性渲染，『看到即跑的』）──")
        typer.echo(render_graph(graph).text)
    return result.ok


def _load_binding(path: Path, bind: bool, root: str):
    """v1.6.0（决策 3）：`--bind` 时先把「设备描述占位符」回填为真实 entity_id 再校验。

    **可选**：不启用 → 行为与 v1.1.0 完全一致（要求精确 entity_id），
    保住「离线编写 IR」与 G7 AF-Spec 零有损往返契约。
    fail-closed：歧义 / 无候选 → 保留占位符，交由安全闸（未知实体）拒编译。
    """
    if not bind:
        return _load(path)
    from . import af_service as svc

    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    result = svc.bind_ir(GraphStore(root), payload)
    for item in result["bound"]:
        typer.echo(f"· 已绑定 {item['from']} → {item['to']}（{item['matched_by']}）")
    for item in result["unresolved"]:
        typer.echo(f"⚠️ 未绑定 {item['from']}：{item['reason']}", err=True)
    if not result["bound"] and not result["unresolved"]:
        typer.echo("（IR 无设备描述占位符，binding 无需处理）")
    try:
        return load_graph(result["ir"])
    except IRValidationError as exc:
        typer.echo(f"[IR 校验失败] {exc}", err=True)
        raise typer.Exit(code=EXIT_IR_ERROR)


@app.command()
def build(
    path: Path = typer.Argument(..., help="IR 文件路径（.json）"),
    nl: bool = typer.Option(True, "--nl/--no-nl", help="是否渲染自然语言"),
    json_out: bool = typer.Option(False, "--json", help="以 JSON 输出诊断"),
    entities: str = typer.Option("", "--entities", help="已知实体清单 JSON（数组或对象），启用实体存在性校验"),
    acl: str = typer.Option("", "--acl", help="实体读写权限表 JSON：{entity_id: 'rw'|'r'|'-'}"),
    guard: str = typer.Option("", "--guard", help="设备保护规则 JSON（device_acl.json：规则数组 / {entity_id: perm}）"),
    bind: bool = typer.Option(
        False, "--bind",
        help="v1.6.0（可选）：把 IR 里的设备描述占位符（?书房吊灯 / ?light:书房吊灯）回填为真实 entity_id",
    ),
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="binding 用的 store 根（设备目录缓存）"),
):
    """编译期安全闸：Schema 校验 + 静态扫描 + 自然语言渲染。"""
    graph = _load_binding(path, bind, root)
    if json_out:
        known = None
        if entities:
            data = json.loads(Path(entities).read_text(encoding="utf-8"))
            known = set(data) if isinstance(data, list) else set(data)
        scanner = (
            StaticScanner(graph, known_entities=known, device_guard=DeviceGuardRegistry.from_file(guard), http_allowed_hosts=DEFAULT_HTTP_ALLOWED_HOSTS)
            if guard
            else StaticScanner(graph, known_entities=known, entity_acl=_load_json_mapping(acl) or None, http_allowed_hosts=DEFAULT_HTTP_ALLOWED_HOSTS)
        )
        result = scanner.scan()
        typer.echo(
            json.dumps(
                {
                    "ok": result.ok,
                    "errors": [d.__dict__ for d in result.errors],
                    "warnings": [d.__dict__ for d in result.warnings],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        raise typer.Exit(code=EXIT_OK if result.ok else EXIT_SCAN_ERROR)
    ok = _gate(graph, show_nl=nl, entities_path=entities or None, acl_path=acl or None, guard_path=guard or None)
    raise typer.Exit(code=EXIT_OK if ok else EXIT_SCAN_ERROR)


@app.command()
def conf(
    path: Path = typer.Argument(..., help="IR 文件路径（.json）"),
    decay_hours: float = typer.Option(0.0, "--decay-hours", help="模拟经过的小时数（触发置信度衰减）"),
    intervene: str = typer.Option("", "--intervene", help="模拟人工干预（负样本）的 automation id"),
):
    """G4 置信度分级自主：展示每个自动化的置信度、衰减后与自主级别。"""
    graph = _load(path)
    store = ConfidenceStore().seed(graph)
    if decay_hours:
        store.decay_all(decay_hours)
    if intervene:
        store.record_negative(intervene)

    typer.echo("── 置信度分级自主（G4）──")
    typer.echo(f"阈值：auto ≥ {AUTO_MIN}｜shadow ≥ {SHADOW_LOW}｜ask < {SHADOW_LOW}")
    for auto in graph:
        conf = store.get(auto.id)
        band = store.band(auto.id)
        typer.echo(f"· {auto.id}: confidence={conf:.3f} → [{band}]")
    if not list(graph):
        typer.echo("（空图）")


def _mirror_state(runtime: Runtime, entity_id: str, state: Any) -> None:
    """把回放事件的新状态同步进**仿真状态源**（只读状态源自动跳过）。

    为什么必须做：`for` 到期复查（`Scheduler._still_holds`）与实例内后续 `if`
    都从状态源读**当前值**。只发事件而不改状态，`for` 复查永远读到旧值 →
    「离家 10 分钟后」这类持续条件永不成立（2026-09-17 NL 实测 #4 实例从不触发）。
    vhass 驾驶台的 `emit()` 就是"先改状态再发事件"，CLI 这条链路此前漏了这一半。
    """
    provider = getattr(runtime, "states", None)
    setter = getattr(provider, "set", None) or getattr(provider, "set_state", None)
    if not callable(setter):
        return  # 真机/只读状态源：不回写（仿真不得改真实世界）
    try:
        setter(entity_id, str(state))
    except Exception:  # pragma: no cover - 状态源不接受写入时不影响事件回放
        return


def _replay(runtime: Runtime, events: list[dict[str, Any]]) -> None:
    """回放事件序列：`{"entity_id","state","advance_s"?}`。

    v1.7.1：事件词汇与 IR 触发对齐——
    - `to` 可代替 `state`（新状态）；
    - `from` 会作为 `old_state` 注入事件 payload（`trigger.from` 的校验需要它）。
    - `{"advance_s": 600}`（无 `entity_id`）表示"时间前进 600 秒并 tick"，用于驱动 `for` / `wait`。

    为什么必须对齐：`Scheduler._satisfied` 只比对 `event.state` 与 `trigger.to`。
    若调用方按触发词汇写 `"to": "on"`，而这里只认 `"state"`，则事件状态恒为空串，
    `!= trigger.to` 永远成立 → **实例从未触发**，仿真"跑过了"其实是"空跑"
    （2026-09-17 NL 实测：8 条里 6 条是空跑，报告却记为「实例到 done」）。
    """
    for item in events:
        advance = item.get("advance_s")
        if advance:
            runtime.advance(float(advance))
        if "entity_id" in item:
            payload = {
                k: v
                for k, v in item.items()
                if k not in {"entity_id", "state", "to", "from", "last_changed", "advance_s"}
            }
            if "from" in item and "old_state" not in payload:
                payload["old_state"] = item["from"]
            new_state = str(item.get("state", item.get("to", "")))
            # AF-849：先抓前值再改状态（`_mirror_state` 会覆盖状态，抓晚了就只剩新值）。
            provider = getattr(runtime, "states", None)
            if (
                "previous_state" not in payload
                and "old_state" not in payload
                and provider is not None
            ):
                previous = peek_state(provider, item["entity_id"])
                if previous is not None:
                    payload["previous_state"] = previous
            _mirror_state(runtime, item["entity_id"], new_state)
            runtime.emit(
                item["entity_id"],
                new_state,
                last_changed=item.get("last_changed"),
                **payload,
            )
        elif advance is None:
            runtime.tick()


def _make_runtime(
    graph,
    seed_path: str | None,
    vhass: str,
    *,
    live: bool = False,
    dry_live: bool = False,
    ha_url: str = DEFAULT_HA_URL,
    ha_token: str = "",
    persist_dir: str | None = None,
    cfg=None,
    undo: bool = False,
    store_root: str = DEFAULT_STORE_ROOT,
    bridge_role: str = "serve",
):
    if live or dry_live:
        # live：真时钟 + 真 HA 状态 + 真下发（dry_run=False）
        # dry_live：真时钟 + 真 HA 状态，但 do 只记意图不真下发——抓 live 代码路径的 bug，不动设备
        mode_label = "dry-live（真时钟/真状态，do 只记意图不下发）" if dry_live else "真机接线（dry_run=False，真实下发意图）"
        typer.echo(f"· {mode_label}：HA {ha_url}")
        # AF-844（2026-12-07）：**两腿都要显式传 `dry_run`**。这里原来靠 `build_runtime`
        # 的缺省值（`dry_run=True`），于是「真机接线」腿整份 Runtime 的适配器全是 dry-run：
        # af 只读取数族拿到的是干跑桩回执（`E_AF_DRYRUN`，没有 duration），v7 问询因此静默
        # 降级——而 d1 走 canary 的 HATransport 直连腿，把这个漏洞遮住了。
        # 口径：只有 `live=True`（真下发）才 `dry_run=False`；`dry_live` 腿保持 True（do 只记意图）。
        # AF-860（2026-12-17）：W45 实证 watch 装配腿没传 `http_allowed_hosts` ⇒ HTTP 适配器
        # 白名单恒空＝一律拒——`paul.ren` 谚语腿在 watch 进程里必死。显式传缺省词表
        # （`DEFAULT_HTTP_ALLOWED_HOSTS`；⛔ 不靠 build_runtime 缺省参数，装配点显式传是
        # AF-844 同款纪律）。
        runtime = build_runtime(
            graph, persist_dir=persist_dir, clock=SystemTimeSource(),
            store_root=store_root, dry_run=not live,
            http_allowed_hosts=DEFAULT_HTTP_ALLOWED_HOSTS,
        )
        provider = HAStateProvider(base_url=ha_url, token=ha_token, cfg=cfg)
        transport = HATransport(base_url=ha_url, token=ha_token, cfg=cfg)
        runtime.states = provider
        runtime.instances.states = provider
        runtime.scheduler.states = provider
        runtime.executor.states = provider
        adapter = HAAdapter(transport=transport, dry_run=dry_live)
        # F7：真实下发前快照捕获（仅真机 live 生效；dry_live 不触发 recorder）
        undo_deploy_id: str | None = None
        if undo:
            from .af_undo import UndoStore, deploy_id as _new_deploy_id

            _store = UndoStore(store_root)
            undo_deploy_id = _new_deploy_id()

            def _recorder(action, params, pre, _s=_store, _d=undo_deploy_id):
                _s.record_merge(_d, pre)

            adapter.undo_recorder = _recorder
        if dry_live:
            def _on_dry(action, params):
                logging.getLogger(__name__).debug("[DRY-LIVE 意图] %s %s", action, params)
            adapter.on_dry_run = _on_dry
        runtime.adapters.register(adapter)
        _start_linkage_bridge(clock=runtime.clock, store_root=store_root, role=bridge_role)   # 真机/ dry-live 才发事件；未开启即 no-op
        return runtime, undo_deploy_id

    seed: dict[str, str] = {}
    if seed_path:
        seed = json.loads(Path(seed_path).read_text(encoding="utf-8"))

    if vhass == "ha":
        # 真 vhass 依赖 pytest-homeassistant 的异步 `hass` 夹具，CLI 这条**同步**链路用不了；
        # 需要在 pytest 里用 VhassHarness（见 tests/acceptance/test_vhass_native.py）。
        try:
            import homeassistant  # noqa: F401
            from pytest_homeassistant_custom_component.common import async_fire_time_changed  # noqa: F401

            typer.echo("· 检测到 HA 环境，但 CLI 为同步链路，仍使用 FakeHA；"
                       "真 vhass 请在 pytest 中用 af_vhass.VhassHarness")
        except Exception as exc:
            typer.echo(f"· 未检测到可用 HA 环境（{exc}），使用 FakeHA")

    typer.echo("· 仿真底座：FakeHA（内置降级实现）")
    runtime = build_runtime(graph, persist_dir=persist_dir)
    ha = seed_from_graph(graph, seed, clock=runtime.clock)
    runtime.states = ha
    runtime.instances.states = ha
    runtime.scheduler.states = ha
    runtime.executor.states = ha
    # ⚠️ v1.7.1 关键修复：fake 链路必须注册 **FakeHAAdapter**。
    # 原实现只用 `build_runtime` 默认的 `HAAdapter(dry_run=True)`——它只记录下发**意图**，
    # 不翻转任何状态。后果：`do` 看似执行成功，实体状态原地不动，
    # `expect` 断言必然 fail/unverified，「跑完了」永远变不成「跑对了吗」。
    # 更隐蔽的是：未建模服务的登记（`unmodeled`）也只发生在 FakeHAAdapter 里，
    # 用 dry_run 适配器时**连「这个动作没法验证」都无从得知**
    # （2026-09-17 NL 实测 #7 的 `media_pause` 边界即此）。
    runtime.adapters.register(FakeHAAdapter(ha))
    return runtime, None


def _unmodeled_actions(runtime: Runtime) -> list[str]:
    """汇总仿真底座未建模的动作（诚实性：这些动作的后果没被验证过）。"""
    out: list[str] = []
    for adapter in runtime.adapters.values():
        out.extend(str(x) for x in (getattr(adapter, "unmodeled", ()) or ()))
    return sorted(set(out))


def _print_expects(graph, runtime: Runtime) -> bool:
    """渲染 `expect` 断言报告——**「跑对了吗」的答案**（v1.2.0 断言闭环在 CLI 的出口）。

    返回是否**全部验证通过**（`fully_verified`）。三态必须分开呈现：
    `pass`/`fail`/`unverified`——把「没验到」当「验过了」就是自欺。
    """
    from .af_expect import evaluate_graph_expects

    var_sources = [inst.ctx.vars for inst in runtime.instances.all()]
    report = evaluate_graph_expects(
        graph, runtime.states, var_sources, unmodeled_actions=_unmodeled_actions(runtime)
    )
    unmodeled = report.get("unmodeled_actions") or []
    if unmodeled:
        typer.echo(f"· 未建模动作（后果无法验证）：{'、'.join(unmodeled)}")
    if not report["declared"]:
        typer.echo("· 后置条件：未声明 expect → 本次只回答了「跑完了吗」，没回答「跑对了吗」")
        return True  # P1-13: no expect = pass (exit 0)
    typer.echo(
        f"· 后置条件（expect）：声明 {report['declared']} 条｜"
        f"通过 {report['passed']}｜失败 {report['failed']}｜未验证 {report['unverified']}"
    )
    for auto_id, per_auto in (report.get("automations") or {}).items():
        for item in per_auto.get("items", ()):
            status = str(item.get("status", "?"))
            if status == "pass":
                mark = "✓ pass"
            elif status == "fail":
                mark = "✗ fail"
            else:
                mark = "? unverified"
            target = item.get("target", "")
            if item.get("kind") == "entity":
                detail = f"期望状态 {item.get('expected')!r}，实际 {item.get('actual')!r}"
            elif item.get("kind") == "entity_attribute":
                detail = (
                    f"期望属性 {item.get('op')} {item.get('expected')!r}，"
                    f"实际 {item.get('actual')!r}"
                )
            else:
                detail = f"{item.get('op')} {item.get('expected')!r}，实际 {item.get('actual')!r}"
            line = f"    - [{mark}] {auto_id} · {target}：{detail}"
            reason = str(item.get("reason") or "")
            if reason:
                line += f"（{reason}）"
            typer.echo(line)
    if report["fully_verified"]:
        typer.echo("· 判定：fully_verified —— 声明过的断言**全部验过**")
    elif report["failed"]:
        typer.echo("· 判定：断言失败 —— 自动化没跑对（详见上面 ✗ 行）")
    else:
        typer.echo("· 判定：未能全部验证（有断言没验到）——不等价于通过")
    return bool(report["fully_verified"])


@app.command()
def sim(
    path: Path = typer.Argument(..., help="IR 文件路径（.json）"),
    seed: str = typer.Option(
        "",
        "--seed",
        help='初始状态 JSON：{"entity": "state"} 或 {"entity": {"state": "...", "attributes": {...}}}',
    ),
    events: str = typer.Option("", "--events", help="事件序列 JSON 文件路径"),
    vhass: str = typer.Option("ha", "--vhass", help="仿真底座：ha（pytest-homeassistant）| fake"),
    entities: str = typer.Option("", "--entities", help="已知实体清单 JSON"),
    acl: str = typer.Option("", "--acl", help="实体读写权限表 JSON"),
    live: bool = typer.Option(False, "--live", help="（sim 为仿真链路，忽略；真机请用 forge run --live）"),
):
    """逻辑闸：在仿真里跑一遍（**先过安全闸**）。"""
    graph = _load(path)
    if not _gate(graph, show_nl=False, entities_path=entities or None, acl_path=acl or None):
        typer.echo("\n安全闸未通过，拒绝进入仿真。", err=True)
        raise typer.Exit(code=EXIT_SCAN_ERROR)

    if live:
        typer.echo("· 注意：sim 是仿真链路，--live 被忽略；真机下发请用 `forge run --live`。")

    runtime, _ = _make_runtime(graph, seed or None, vhass)
    typer.echo("\n── 逻辑闸（forge sim）──")
    if events:
        _replay(runtime, json.loads(Path(events).read_text(encoding="utf-8")))
    else:
        runtime.tick()
    _print_stats(runtime)
    expect_ok = _print_expects(graph, runtime)
    # P1-13 修复：expect 断言失败时非 0 退出，外部编排可依赖返回码
    if not expect_ok:
        raise typer.Exit(code=EXIT_SCAN_ERROR)


@app.command()
def run(
    path: Path = typer.Argument(..., help="IR 文件路径（.json）"),
    seed: str = typer.Option(
        "",
        "--seed",
        help='初始状态 JSON：{"entity": "state"} 或 {"entity": {"state": "...", "attributes": {...}}}',
    ),
    events: str = typer.Option("", "--events", help="事件序列 JSON 文件路径"),
    vhass: str = typer.Option("fake", "--vhass", help="状态源：fake | ha"),
    entities: str = typer.Option("", "--entities", help="已知实体清单 JSON"),
    acl: str = typer.Option("", "--acl", help="实体读写权限表 JSON"),
    live: bool = typer.Option(False, "--live", help="真机下发（真实操作 HA，需 --confirm + 令牌 + 白名单）"),
    dry_live: bool = typer.Option(False, "--dry-live", help="真时钟/真 HA 状态，但 do 只记意图不下发（抓 live 代码路径 bug，不动设备）"),
    ha_url: str = typer.Option(DEFAULT_HA_URL, "--ha-url", help="HA 地址（--live/--dry-live 时生效）"),
    ha_token: str = typer.Option("", "--ha-token", help="HA 长期访问令牌（缺省读 HA_LONG_LIVED_TOKEN，旧 AUTOFORGE_HA_TOKEN 回退）"),
    confirm: bool = typer.Option(False, "--confirm", help="真机下发二次确认（--live 必需）"),
    live_allow: str = typer.Option(
        "",
        "--live-allow",
        help="真机可写实体白名单（逗号分隔）；缺省复用 --entities，先不开放全量",
    ),
    undo: bool = typer.Option(
        False, "--undo",
        help="F7：记录动作前快照，允许事后 `forge undo <id>` 回滚本次部署（仅 --live 真机下发生效）",
    ),
    auth_code: str = typer.Option(
        "", "--auth-code",
        help="授权码（DCD 裁定 2026-10-30：--live 真机下发必填；WebUI/mimo 生成后随此参数传入）。"
             "缺省读 env AUTOFORGE_AUTH_CODE（编排面注入；AF-714）",
    ),
    persist_dir: str = typer.Option(
        "", "--persist-dir", help="实例持久化目录（P1：重启后恢复 persist=true 的活跃实例）"
    ),
):
    """内存态 Runtime（回放事件后退出）；`--live` 时真实下发到 HA。"""
    graph = _load(path)
    if not _gate(graph, show_nl=True, entities_path=entities or None, acl_path=acl or None):
        raise typer.Exit(code=EXIT_SCAN_ERROR)

    undo_enabled = undo or os.getenv("AUTOFORGE_UNDO", "") == "1"
    if live or dry_live:
        # DCD 裁定 2026-10-30（AF-603）：CLI 真机下发补授权码——最后一扇敞开的门。
        # dry-live 不动设备，免码（与 start_watch 同口径）。
        if live:
            from .af_service import _auth_code_check, GraphStore as _GS
            try:
                # AF-714：与 forge watch 同口径——env 注入优先，--auth-code 人工面回退。
                _auth_code_check(_GS(persist_dir or DEFAULT_STORE_ROOT), _auth_code_of(auth_code),
                                 action="真机下发（forge run --live）")
            except Exception as _e:
                typer.echo(f"[真机预检拒绝] {_e}", err=True)
                raise typer.Exit(code=EXIT_IR_ERROR)
        token = ha_token or os.environ.get("HA_LONG_LIVED_TOKEN") or os.environ.get("AUTOFORGE_HA_TOKEN", "")
        allow = (
            {x.strip() for x in live_allow.split(",") if x.strip()}
            if live_allow
            else _known_entities(entities or None)
        )
        pre = live_preflight(
            graph,
            known_entities=allow,
            token=token,
            confirm=confirm or dry_live,  # dry-live 不动设备，预检 confirm 检查自动通过
            dry_live=dry_live,
        )
        typer.echo("\n── 真机预检（forge run {}）──".format("--live" if live else "--dry-live"))
        typer.echo(pre.render())
        if not pre.ok:
            typer.echo("真机预检未通过，拒绝启动。", err=True)
            raise typer.Exit(code=EXIT_SCAN_ERROR)
        runtime, undo_id = _make_runtime(
            graph, None, vhass, live=live, dry_live=dry_live,
            ha_url=ha_url, ha_token=token,
            persist_dir=persist_dir or None, undo=undo_enabled,
            store_root=persist_dir or DEFAULT_STORE_ROOT,
        )
    else:
        runtime, undo_id = _make_runtime(graph, seed or None, vhass, persist_dir=persist_dir or None)
    if runtime.persist is not None and runtime.restored:
        typer.echo(f"· 已从 {persist_dir} 恢复 {len(runtime.restored)} 个活跃实例")
    if undo_id:
        typer.echo(f"· 撤销 ID（如需回滚本次部署：forge undo {undo_id}）：{undo_id}")
    typer.echo("\n── Runtime（forge run）──")
    if events:
        _replay(runtime, json.loads(Path(events).read_text(encoding="utf-8")))
    else:
        runtime.tick()
    _print_stats(runtime)
    _print_expects(graph, runtime)


def _auth_code_of(cli_value: str) -> str:
    """授权码取值（AF-714 编排面）：`--auth-code` 显式给则用之；否则读 env `AUTOFORGE_AUTH_CODE`。

    NAS 崩溃循环（restart_count=329 / exit=2 /「需要授权码」）的根因是编排面
    没有凭据注入口：容器里不能敲 `--auth-code`，明文写进命令行又会被
    `docker inspect` 一览无余（G24 同族）。env 注入是编排面的正路；
    `--auth-code` 保留为人工启动面回退。HA 令牌同口径早已支持
    （HA_LONG_LIVED_TOKEN），本函数补齐授权码这一半。⛔ 真值永不进仓。
    """
    return cli_value or os.environ.get("AUTOFORGE_AUTH_CODE", "")


def _watch_targets_deployed(store: Any, graph: Any, *, approved_name: str = "") -> tuple[bool, str]:
    """第五面免码判据（DCD 20261031 §2.1；AF-855 修订 approve 场景）。

    判定分两档，返回 `(免码?, 理由)`：

    1. **approve 场景**（`approved_name` 非空，由 serve 经 env
       `AUTOFORGE_APPROVED_NAME` 安全传入、⛔ 不上命令行）：本次批准的**归档名**已在
       store 里（有已 approve 归档）即免码——approve 本身就是 owner 的授权动作，
       owner 批准的新图天然有码效（审计有 `approve_pending_applied approved_by=…`
       留痕）。修的是 2026-12-14/15 现场：新图首批准时合并 IR 是「N 条旧＋1 条新」，
       按 id 逐条判 ⇒ 新图永远不在 store ⇒ 整个 watch 走要码族 ⇒ 子进程 exit ⇒
       「批准一条新自动化、不等码、不重启、直接生效」那条路必死。
       ⛔ 名字不在 store ⇒ 仍 False（approve 之后 save 失败/回滚的那一档不该被免码放行）。
    2. **恢复场景**（AF-857：`AUTOFORGE_RESTORE_WATCH=1`，由 serve 启动恢复路径经 env
       注入，⛔ 不上命令行）：file 里 automation id **逐条**在 store 有已 approve 归档即免码。
       归档名表不新增数据面——就扫 store 现有归档目录（`history()`/`names()`）逐份载入
       graph 建 id → 归档名映射；归档名 ≠ automation id 的形状（现场：`homecoming` 存
       「回家场景」）由这条映射兜住。带 `archived` 标签的归档不进映射（⛔ 已归档件不算
       已部署）。无人值守免码的正当性来自 DCD 裁定 20261031 §2.2「serve 重启自动恢复
       特例」——与 `_restore_watch_after_restart` 的免码是同一条授权语义，此前只补了
       approve 场景、恢复场景漏接（现场：12-16 v1.30.36 部署重启后恢复 ok=False，
       watch.log `[监听启动被拒]`）。
       ⛔ id 查不到映射（归档被删/被隔离/坏记录）⇒ 仍要码（fail-closed）。
    3. **其余场景**（手工 watch）：维持 DCD 原口径——file 里 automation id **逐条**查
       store 已归档，任一缺失即要码（⛔ 不许"任一命中即免码"，那等于给部分未部署的
       动作放行）。store 打不开 / 归档查不到一律 False（fail-closed）。
    """
    try:
        auto_ids = {a.id for a in graph}
        if not auto_ids:
            return False, "graph 里没有 automation"
        if approved_name:
            try:
                _g = store.load(approved_name)
            except FileNotFoundError:
                return False, f"本次批准的归档 {approved_name!r} 不在 store（approve 可能已被回滚）"
            if _g is not None:
                return True, (
                    f"本次批准的归档 {approved_name!r} 已 approve 落库"
                    "（owner 的授权动作，码效已随 approve 收讫）"
                )
            return False, f"本次批准的归档 {approved_name!r} 不在 store（approve 可能已被回滚）"
        restore_mode = os.environ.get("AUTOFORGE_RESTORE_WATCH", "").strip() == "1"
        if restore_mode:
            # AF-857：恢复场景按「store 归档目录扫描」建 id → 归档名映射再逐条判——
            # 归档名 ≠ automation id 的形状在这里被兜住；archived 标签与读不出的归档
            # 不进映射（⛔ 已归档/坏记录不算已部署），id 查不到 ⇒ 要码（fail-closed）。
            archived_names = {
                n for n, ts in (store.all_tags() or {}).items() if "archived" in (ts or [])
            }
            id_map: dict[str, str] = {}
            for archive in store.names():
                if archive in archived_names:
                    continue
                try:
                    _g = store.load(archive)
                except Exception:
                    continue  # 坏记录/读不出 ⇒ 不算已部署（fail-closed）
                for _a in getattr(_g, "automations", []) or []:
                    _aid = str(getattr(_a, "raw", {}).get("id") or "")
                    if _aid and _aid not in id_map:
                        id_map[_aid] = archive
            missing = sorted(a for a in auto_ids if a not in id_map)
            if missing:
                return False, (
                    f"恢复场景：自动化 id {missing!r} 在 store 无活的已 approve 归档"
                    "（归档可能被删/被隔离/带 archived 标签）⇒ 仍要码（fail-closed）"
                )
            return True, (
                f"AF-857 恢复场景（DCD 20261031 §2.2 无人值守恢复特例）：全部 "
                f"{len(auto_ids)} 条 id 在 store 有已 approve 归档"
                f"（{sorted(id_map[a] for a in auto_ids)}）"
            )
        for aid in auto_ids:
            try:
                store.load(aid)
            except FileNotFoundError:
                return False, (
                    f"自动化 id {aid!r} 尚无已 approve 归档"
                    "（人工 watch 新文件要走要码路径；approve 链路应带 approve 上下文）"
                )
        return True, "watch 对象均已部署（store 有已 approve 归档）"
    except Exception:
        return False, "store 读不出已部署归档（fail-closed）"


#: AF-744（2026-11-08）：`forge watch` 关停时等后台写线程退出的预算（秒）。
WATCH_SHUTDOWN_JOIN_S = 2.0


def _release_lease_after_stop(
    coord: Any,
    ticker: Any,
    reconcile: Any = None,
    join_s: float = WATCH_SHUTDOWN_JOIN_S,
) -> bool:
    """关停收尾：**永不带活写者放租约**（AF-744）。

    旧实现在 `ticker.join(timeout=2.0)` 之后**不看 `is_alive()`** 就 `coord.release()`：
    tick 卡在 HA/MQTT IO 上超过 2 秒时，租约已经放掉、旧 daemon ticker 还在写 store；
    紧接着 `af_save` 热重载拉起的下一个 watch 进程立刻抢到锁 ⇒ **两个写者同写 store**
    （违反 `SERVE_LOCK_NAME` 自立的约）。

    判定：join 预算用尽后，只要**任何一个后台写线程**（ticker／IR 对账）还活着 ⇒ 跳过释放，
    靠本进程退出时 fd 关闭释放内核锁（flock 生命周期挂在打开文件描述上，进程退出即释放；
    本函数所在的 `watch` 命令紧接着就返回，不会把租约留在盘上）。

    返回 True＝真的放了租约；False＝有活写者、**故意没放**（⛔ 不是失败：这是更安全的那个选择）。
    """
    if ticker is not None:
        ticker.join(timeout=join_s)
    if reconcile is not None:
        reconcile.join(timeout=join_s)
    live = [t for t in (ticker, reconcile) if t is not None and t.is_alive()]
    if live:
        logging.getLogger("autoforge.cli").warning(
            "WATCH_RELEASE_SKIPPED 关停时仍有后台写线程存活，跳过租约释放"
            "（靠进程退出关闭 fd 释放内核锁）：threads=%s",
            ",".join(str(getattr(t, "name", "?")) for t in live),
        )
        return False
    coord.release()
    return True


@app.command()
def watch(
    path: Path = typer.Argument(..., help="IR 文件路径（.json）"),
    entities: str = typer.Option("", "--entities", help="已知实体清单 JSON"),
    acl: str = typer.Option("", "--acl", help="实体读写权限表 JSON"),
    ha_url: str = typer.Option(DEFAULT_HA_URL, "--ha-url", help="HA 地址（--live/--dry-live 时生效）"),
    ha_token: str = typer.Option("", "--ha-token", help="HA 长期访问令牌（缺省读 HA_LONG_LIVED_TOKEN，旧 AUTOFORGE_HA_TOKEN 回退）"),
    confirm: bool = typer.Option(False, "--confirm", help="真机下发二次确认（常驻监听必需；--dry-live 不需要）"),
    dry_live: bool = typer.Option(False, "--dry-live", help="真时钟/真 HA 状态常驻，do 只记意图不下发（不动设备）"),
    live_allow: str = typer.Option("", "--live-allow", help="真机可写实体白名单（逗号分隔）"),
    undo: bool = typer.Option(
        False, "--undo",
        help="F7：记录动作前快照，允许事后 `forge undo <id>` 回滚本监听会话的部署（仅真机下发生效）",
    ),
    tick_s: float = typer.Option(1.0, "--tick-s", help="计时器/超时巡检间隔（秒）"),
    auth_code: str = typer.Option(
        "", "--auth-code",
        help="授权码（DCD 裁定 2026-10-30：真机常驻监听与下发同权，必填；dry-live 免码）。"
             "缺省读 env AUTOFORGE_AUTH_CODE（编排面注入；AF-714）——命令行明文码会被 docker inspect 泄露",
    ),
    persist_dir: str = typer.Option(
        "", "--persist-dir", help="实例持久化目录（P1：重启后恢复 persist=true 的活跃实例）"
    ),
):
    """真机常驻监听：订阅 HA 事件流实时驱动自动化（需 --confirm + 令牌 + 白名单 + 授权码）。

    把 `forge run --live` 的一次性回放升级为常驻运行：持续订阅 HA SSE
    `/api/stream`，每个 `state_changed` 实时进入 Runtime 评估；后台线程按
    `--tick-s` 周期触发 `runtime.tick()` 驱动 `for`/`wait` 计时。Ctrl+C 优雅退出。

    传入 `--persist-dir` 后进程重启即恢复 `persist=true` 的活跃实例（含崩溃期间
    已错过的 `on_timeout`），把"常驻"升级为"崩溃可续跑"。
    """
    # AF-740（2026-11-07）：watch 子进程 logging 显式接 stderr（由 `start_watch` 重定向进
    # watch.log）——否则 `logger.info`（如 executor 的 `INSTANCE_LIFECYCLE` 阶段日志）在
    # 无 handler 的 root logger 上被丢弃（Python 默认 INFO 不出声），部署面 watch.log 零痕迹。
    # 只在常驻监听子进程配，⛔ 不污染 serve/一次性 CLI 的输出面。
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            stream=sys.stderr,
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
    graph = _load(path)
    if not _gate(graph, show_nl=True, entities_path=entities or None, acl_path=acl or None):
        raise typer.Exit(code=EXIT_SCAN_ERROR)
    if not confirm and not dry_live:
        typer.echo("真机常驻监听会**持续**真实操作 HA，必须显式 --confirm，拒绝启动。", err=True)
        raise typer.Exit(code=EXIT_SCAN_ERROR)
    # DCD 裁定 2026-10-30（AF-602 手动入口半）＋ 20261031（常驻监听启动面·第五面）：
    # forge watch 的码归属按**对象是否已部署**判定（⛔ 按"进程怎么起的"）——
    # 第五面（容器开机自起）免码的充要条件：watch 的 IR 在 store 里有**已 approve 的
    # 归档**（按 file 里 automation id 集合**逐条**查，⛔ 不许"任一命中即免码"）；
    # 未满足 ⇒ 走"要码"族（人工 watch 一个未部署文件＝新的一次真机动作）。
    # dry-live 不动设备，本就免码。
    # AF-855（2026-12-15）：approve 链路把「本次批准的归档名」经 env 传进来——approve 就是
    # owner 的授权动作，**本次批准的对象**已 approve 即免码（⛔ 不再看整个文件：新图首批准时
    # 合并 IR 是「N 旧＋1 新」，按 id 逐条判 ⇒ 新图永远不在 store ⇒ 首批准必死，现场四次实证）。
    # 人工 `forge watch`（env 无该键）维持原口径，闸没拆。
    if not dry_live:
        from .af_service import _auth_code_check, GraphStore as _GS
        _gs = _GS(persist_dir or DEFAULT_STORE_ROOT)
        _approved = os.environ.get("AUTOFORGE_APPROVED_NAME", "").strip()
        deployed, _why = _watch_targets_deployed(_gs, graph, approved_name=_approved)
        if deployed:
            typer.echo(
                "· 第五面免码（DCD 20261031 §2.1"
                + ("＋AF-855 approve 场景）：" + _why if _approved else "）：" + _why)
            )
        else:
            try:
                # AF-714：编排面经 env 注入（AUTOFORGE_AUTH_CODE）；--auth-code 仍是人工启动面回退。
                _auth_code_check(_gs, _auth_code_of(auth_code),
                                 action="真机常驻监听（forge watch）")
            except Exception as _e:
                typer.echo(f"[监听启动被拒] {_e}", err=True)
                raise typer.Exit(code=EXIT_IR_ERROR)

    cfg = get_config(persist_dir or DEFAULT_STORE_ROOT)
    token = ha_token or cfg.get_ha_token() or os.environ.get("HA_LONG_LIVED_TOKEN") or os.environ.get("AUTOFORGE_HA_TOKEN", "")
    allow = (
        {x.strip() for x in live_allow.split(",") if x.strip()}
        if live_allow
        else _known_entities(entities or None)
    )
    pre = live_preflight(graph, known_entities=allow, token=token, confirm=confirm or dry_live, dry_live=dry_live)
    typer.echo("\n── 真机预检（forge watch）──")
    typer.echo(pre.render())
    if not pre.ok:
        typer.echo("真机预检未通过，拒绝常驻监听。", err=True)
        raise typer.Exit(code=EXIT_SCAN_ERROR)

    undo_enabled = undo or os.getenv("AUTOFORGE_UNDO", "") == "1"
    runtime, undo_id = _make_runtime(
        graph, None, "fake", live=not dry_live, dry_live=dry_live,
        ha_url=ha_url, ha_token=token,
        persist_dir=persist_dir or None, cfg=cfg, undo=undo_enabled,
        store_root=persist_dir or DEFAULT_STORE_ROOT,
        bridge_role="watch",
    )
    if runtime.persist is not None and runtime.restored:
        typer.echo(f"· 已从 {persist_dir} 恢复 {len(runtime.restored)} 个活跃实例")
    if undo_id:
        typer.echo(f"· 撤销 ID（如需回滚本会话部署：forge undo {undo_id}）：{undo_id}")
    from . import af_live
    from .af_flock import owner_id

    # v0.9.0 多实例协调：同一 store/persist 目录只允许一个活跃 watcher
    coord = af_live.WatchCoordinator(
        Path(persist_dir) / "watch.lock" if persist_dir else Path(DEFAULT_STORE_ROOT) / "watch.lock",
        holder_info={"graph": str(path), "ha_url": ha_url},
    )
    if not coord.try_acquire():
        holder = coord.holder
        typer.echo(
            "另一 watcher 正在监听（协调锁被持有），拒绝启动第二个实供建监听：\n"
            f"  持有者：{holder.get('watcher', '?')} @ {holder.get('acquired_at', '?')}\n"
            f"  图：{holder.get('graph', '?')}　HA：{holder.get('ha_url', '?')}\n"
            "若持有进程已死，锁会随进程退出自动释放，稍后重试即可。",
            err=True,
        )
        raise typer.Exit(code=EXIT_SCAN_ERROR)
    typer.echo(f"· watcher 协调锁：{coord.info['watcher']}（唯一活跃实例）")

    stream = af_live.HAEventStream(base_url=ha_url, token=token, cfg=cfg)
    stop = threading.Event()

    def _on_sigterm(_signum, _frame):
        """SIGTERM 走与 Ctrl+C 同一条收尾路径（审计 BUG-06）。

        `os.kill(pid, 15)` 不会变成 KeyboardInterrupt，旧实现收到 SIGTERM 就死在半路：协调锁靠
        内核兜底、在途持久化不 flush、`finally` 里那句 `coord.release()` 根本不执行——把正常关闭
        走成了崩溃路径。这里把它接回同一个 `except KeyboardInterrupt`。
        Windows 上这一腿不会真投递（`os.kill` 在那边等价于强杀），所以 SIGTERM 的优雅语义只在
        POSIX（docker 面）成立，不在这里假装两边一样。
        """
        stop.set()
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _on_sigterm)
    typer.echo(f"\n── 常驻监听（forge watch）── 订阅 {ha_url}{af_live.SSE_STREAM_PATH}，Ctrl+C 退出")

    from . import af_mqtt_bridge

    def _tick() -> None:
        runtime.tick()
        # 联动入站事件由 tick 线程注总线，不在 paho 回调线程动运行时（`EventBus` 没有锁）
        af_live.pump_linkage(runtime, af_mqtt_bridge.current_bridge())

    ticker = af_live.start_ticker(runtime, max(tick_s, 0.1), stop, tick_fn=_tick, sidecar_dir=persist_dir or None)

    # watch 周期对账（PM 卡 20261102 腿 1）：跑的内容 vs store 现状，漂移 ⇒ 具名告警
    # ＋health 读数；⛔ 不自动重启（新 IR 须走审批/部署路径，授权契约不碰）。
    # daemon 线程随 `stop` 事件收尾；对账起不来不许弄死监听，但必须响一声。
    _reconcile = None
    try:
        from .af_service import ir_deployment_sha
        _reconcile = af_live.start_ir_reconcile(
            str(persist_dir or DEFAULT_STORE_ROOT),
            ir_deployment_sha({"automations": [dict(a.raw) for a in graph]}),
            stop,
        )
    except Exception as _re:  # noqa: BLE001
        typer.echo(f"⚠️ watch 对账线程未启动（不影响监听本身）: {_re!r}", err=True)

    def _on(ev, _rt):
        typer.echo(f"  · {ev.entity_id} = {ev.state}")

    try:
        result = af_live.run_watch(runtime, stream.events(), tick_each=0, on_event=_on, stop=stop)
    except KeyboardInterrupt:
        stop.set()
        result = {"published": -1, "stopped": True}
    finally:
        stop.set()
        # AF-744：join 之后必须验活；有活写者 ⇒ 不放租约（见 `_release_lease_after_stop`）。
        _release_lease_after_stop(coord, ticker, _reconcile)
    typer.echo(f"· 常驻监听结束，累计处理事件：{result.get('published')}")
    _print_stats(runtime)


@app.command()
def diff(
    old: Path = typer.Argument(..., help="旧 IR 文件（.json）"),
    new: Path = typer.Argument(..., help="新 IR 文件（.json）"),
):
    """G6 版本 diff：对比两份 IR 的节点/边/参数/元信息级差异。"""
    old_graph = _load(old)
    new_graph = _load(new)
    result = diff_graphs(old_graph, new_graph)
    typer.echo(f"── 版本 diff（{old.name} → {new.name}）──")
    typer.echo(result.render())


@app.command()
def undo(
    deploy_id: str = typer.Argument(..., help="forge run --live --undo 打印的撤销 ID"),
    confirm: bool = typer.Option(False, "--confirm", help="风险域（climate/cover/lock 等）二次确认"),
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="UndoStore 根目录（与部署时一致）"),
    ha_url: str = typer.Option(DEFAULT_HA_URL, "--ha-url", help="HA 地址（撤销真实下发到此）"),
    ha_token: str = typer.Option("", "--ha-token", help="HA 长期访问令牌（缺省读 HA_LONG_LIVED_TOKEN，旧 AUTOFORGE_HA_TOKEN 回退）"),
    auth_code: str = typer.Option("", "--auth-code", help="授权码（DCD 裁定 2026-10-30：撤销是真机回放，必填）。缺省读 env AUTOFORGE_AUTH_CODE（AF-714）"),
):
    """回滚一次部署的设备态（F7，决策 E）。

    fail-closed 四道闸：⓪ **授权码**（DCD 2026-10-30：撤销=真机回放，⛔ 借"关"的豁免——
    方向取决于下发前快照）；① 未知 deploy_id 拒绝；② 超过时间窗（默认 60s，
    AUTOFORGE_UNDO_WINDOW_S）拒绝，需重新走审批；③ 含风险域（climate/cover/lock）
    且未 --confirm 拒绝；④ 不可映射域跳过告警不阻断其余。
    """
    from .af_undo import UndoStore

    store = UndoStore(root)
    if not store.exists(deploy_id):
        typer.echo(f"[撤销失败] 未知 deploy_id：{deploy_id}", err=True)
        raise typer.Exit(code=EXIT_IR_ERROR)
    # DCD 裁定 2026-10-30（AF-601 CLI 侧）：撤销前先过服务层码闸——
    # 校验与 MCP/REST 同一条 _auth_code_check，码账本与 UndoStore 同根。
    from .af_service import _auth_code_check, GraphStore as _GS
    try:
        _code_tag = _auth_code_check(_GS(root), _auth_code_of(auth_code), action=f"撤销部署（forge undo {deploy_id[:12]}…）")
    except Exception as _e:
        typer.echo(f"[撤销被拒] {_e}", err=True)
        raise typer.Exit(code=EXIT_IR_ERROR)
    token = ha_token or os.environ.get("HA_LONG_LIVED_TOKEN") or os.environ.get("AUTOFORGE_HA_TOKEN", "")

    # 惰性适配器：仅在真正需要下发（revert 通过校验）时才构造 HATransport，
    # 这样 unknown/expired/risk 被拒的场景不要求 HA_URL 就绪。
    class _LazyHAAdapter:
        def call(self, action, params):
            from .af_adapters import HAAdapter, HATransport

            if not ha_url:
                raise RuntimeError(
                    "HA_URL 未配置：撤销需真实下发，请设置 AUTOFORGE_HA_URL 或 --ha-url"
                )
            adapter = HAAdapter(
                transport=HATransport(base_url=ha_url, token=token), dry_run=False
            )
            return adapter.call(action, params)

    result = store.revert(deploy_id, _LazyHAAdapter(), confirm=confirm)
    if not result.get("ok"):
        typer.echo(
            f"[撤销被拒] {result.get('reason')}：{result.get('message', '')}", err=True
        )
        raise typer.Exit(code=EXIT_IR_ERROR)
    typer.echo(f"· 已恢复 {len(result['restored'])} 个实体：{result['restored']}")
    if result.get("skipped"):
        typer.echo(f"· 跳过（无法映射，fail-closed）：{result['skipped']}")
    for p in result.get("partial") or []:
        typer.echo(
            f"· 部分恢复 {p['entity_id']}：已下发 {p['action']}，"
            f"快照里 {'/'.join(p['not_restored'])} 读不出、未回放",
            err=True,
        )
    if result.get("failed"):
        typer.echo(f"· 恢复失败：{result['failed']}", err=True)


store_app = typer.Typer(no_args_is_help=True, help="G6 版本化存储（Graph 快照 + 置信度）")
app.add_typer(store_app, name="store")


# ── v1.4.0 治理面：待批队列（部署前写操作先入队，人审后回放落盘）──
pending_app = typer.Typer(no_args_is_help=True, help="待人工审批的写操作队列")
app.add_typer(pending_app, name="pending")


# ── v1.4.0 治理面：凭据热重载（connection_revision 代数，免重启）──
credentials_app = typer.Typer(no_args_is_help=True, help="HA / API 凭据管理（原子写 + 掩码）")
app.add_typer(credentials_app, name="credentials")


@pending_app.command("list")
def pending_list(root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录")):
    """列出待人工审批的写操作。"""
    from .af_pending import PendingStore

    items = PendingStore(root).list()
    if not items:
        typer.echo("（无待批操作）")
        return
    for it in items:
        typer.echo(f"· {it['op_id']} [{it['tool']}] by={it['submitted_by']}")
        typer.echo(f"    {it['summary']}")
        typer.echo(f"    blast_radius={it['blast_radius']}")


@pending_app.command("approve")
def pending_approve(
    op_id: str = typer.Argument(..., help="待批操作 ID"),
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录"),
):
    """批准并回放落盘（只在 CLI / 服务层，MCP 面不注册）。"""
    from . import af_service as svc

    result = svc.approve_pending(GraphStore(root), op_id, reviewer="cli")
    typer.echo(f"· 已批准 {op_id}：{result.get('name', '')} v{result.get('version', '?')}")


@pending_app.command("reject")
def pending_reject(
    op_id: str = typer.Argument(..., help="待批操作 ID"),
    reason: str = typer.Option("", "--reason", help="拒绝理由"),
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录"),
):
    """拒绝并丢弃待批操作（不落盘）。"""
    from . import af_service as svc

    result = svc.reject_pending(GraphStore(root), op_id, reason=reason)
    typer.echo(f"· 已拒绝 {op_id}：{result}")


@credentials_app.command("show")
def credentials_show(root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录")):
    """显示凭据掩码 + 连接代数（绝不露明文 / 末 4 位）。"""
    info = get_config(root).describe()
    typer.echo(
        f"· ha_token={info['ha_token']}　api_token={info['api_token']}　"
        f"revision={info['connection_revision']}"
    )


@credentials_app.command("update")
def credentials_update(
    ha_token: str = typer.Option("", "--ha-token", help="新的 HA 长期访问令牌"),
    api_token: str = typer.Option("", "--api-token", help="新的 API 令牌"),
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录"),
):
    """原子更新凭据 + 自增连接代数（改令牌免重启 watcher）。"""
    cfg = get_config(root)
    cfg.update_credentials(ha_token=ha_token or None, api_token=api_token or None)
    typer.echo(f"· 凭据已更新，connection_revision={cfg.connection_revision}")


@store_app.command("save")
def store_save(
    path: Path = typer.Argument(..., help="IR 文件路径（.json）"),
    name: str = typer.Option("", "--name", help="归档名（缺省用文件名）"),
    note: str = typer.Option("", "--note", help="本次保存备注"),
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录"),
):
    """保存一个 Graph 版本 + 置信度快照。"""
    graph = _load(path)
    # R15-01 修复：CLI 归档同样过静态扫描闸（Tier-0 设备保护），与 MCP/HTTP/审批同源
    from .af_scanner import StaticScanner

    _scan_res = StaticScanner(graph, http_allowed_hosts=DEFAULT_HTTP_ALLOWED_HOSTS).scan()
    if _scan_res.errors:
        typer.echo("[静态扫描未通过] 拒绝归档（Tier-0 设备保护等）：", err=True)
        for _e in _scan_res.errors:
            typer.echo(f"  - {_e}", err=True)
        raise typer.Exit(code=EXIT_IR_ERROR)
    store = GraphStore(root)
    key = name or path.stem
    version = store.save(graph, key, note)
    store.save_conf(ConfidenceStore().seed(graph), key, note)
    typer.echo(f"· 已归档 {key} v{version}（root={root}）")


@store_app.command("log")
def store_log(root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录")):
    """列出归档历史。"""
    history = GraphStore(root).history()
    if not history:
        typer.echo("（无归档记录）")
        return
    for record in history:
        note = f"  {record['note']}" if record.get("note") else ""
        typer.echo(f"· {record['name']} v{record['version']} @ {record['saved_at']}{note}")


@store_app.command("tag")
def store_tag(
    name: str = typer.Argument(..., help="归档名"),
    tags: list[str] = typer.Option([], "--tag", "-t", help="标签（可重复；覆盖式设置）"),
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录"),
):
    """设置某归档的标签（v0.6.0；覆盖式）。"""
    store = GraphStore(root)
    store.set_tags(name, list(tags))
    typer.echo(f"· {name} 标签：{store.get_tags(name)}")


@store_app.command("tags")
def store_tags(root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录")):
    """列出全部标签 → 归档名映射（v0.6.0）。"""
    data = GraphStore(root).all_tags()
    if not data:
        typer.echo("（无标签）")
        return
    for name, ts in sorted(data.items()):
        typer.echo(f"· {name}: {ts}")


def _require_enable_auth(store: Any, names: list[str], code: str, *, action: str) -> None:
    """AF-785（2026-11-14）：CLI 批量**启用**的凭据闸（启用要码、禁用免码，AF-401）。

    闸为什么在 CLI 入口层、而不是 `svc_enable_disable` 里：那个函数是**纯函数**（本地
    直连 store 的库形调用），服务层的对应闸在 `svc.enable_by_tag`（AF-778 补的 consume）。
    两条入口是不同面：`enable_by_tag` 是网络面（MCP/REST，令牌身份 + 授权码），
    CLI 是**本机 owner 自用**面（没有令牌身份），凭据只证明"人手上有码"，不涉及归属。
    ⇒ 闸只装在本机入口，⛔ 不动纯函数本体（动了会把库调用也焊死）。

    顺序（与 AF-778 同形，⛔ 不许反）：先爆炸半径预检（超额拒时**不烧码**），
    再 validate（`_auth_code_check`，四因合一 + 失败计数），最后 consume（fail-closed）。
    """
    from .af_service import ServiceError, _check_blast, _auth_code_check

    if names:
        try:
            _check_blast(len(names), f"批量启用（{action}）")
        except ServiceError as exc:
            typer.echo(f"[爆炸半径超限] {exc}", err=True)
            raise typer.Exit(code=EXIT_IR_ERROR)

    try:
        _auth_code_check(store, code, action=action)
    except ServiceError as exc:
        typer.echo(f"[启用被拒] {exc}", err=True)
        raise typer.Exit(code=EXIT_IR_ERROR)

    from pathlib import Path as _Path

    from .af_auth import AuthCodeStore as _ACS

    acs = _ACS(_Path(str(getattr(store, "root", ""))) / ".auth" / "auth_codes.json")
    if not acs.consume(str(code or "").strip()):
        # validate 与 consume 是两步：中间可能被并发消耗/撤销（MCP 面 R17-01 同形状）
        typer.echo(
            f"[启用被拒] 无法消耗授权码（可能已被并发消耗/已撤销/已过期）：拒绝执行（fail-closed）",
            err=True,
        )
        raise typer.Exit(code=EXIT_IR_ERROR)


@store_app.command("enable")
def store_enable(
    tag: str = typer.Option("", "--tag", "-t", help="按标签批量启用（缺省对全部归档）"),
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录"),
    auth_code: str = typer.Option(
        "",
        "--auth-code",
        help="批量启用的授权码（AF-401：启用要码、禁用免码）；缺省读 env AUTOFORGE_AUTH_CODE（AF-714）",
    ),
):
    """批量启用自动化（v0.6.0）。--tag 限定标签，否则启用全部归档。

    AF-785（2026-11-14）：**启用要码**（与 `af_enable_by_tag`/REST 同一条纪律），
    并且过闸即 consume（短期码一次性、长期码计次）——修前这条 CLI 面完全无闸，
    等于把"启用的凭据要求"从本机侧绕开了。
    """
    store = GraphStore(root)
    names = _names_for_tag(store, tag)
    _require_enable_auth(store, names, _auth_code_of(auth_code),
                         action=f"CLI 批量启用自动化（tag={tag!r}）")
    affected = svc_enable_disable(store, names, True)
    typer.echo(f"· 已启用 {len(affected)} 个归档：{[a['name'] for a in affected]}")


@store_app.command("disable")
def store_disable(
    tag: str = typer.Option("", "--tag", "-t", help="按标签批量禁用（缺省对全部归档）"),
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录"),
):
    """批量禁用自动化（v0.6.0）。--tag 限定标签，否则禁用全部归档。"""
    store = GraphStore(root)
    names = _names_for_tag(store, tag)
    affected = svc_enable_disable(store, names, False)
    typer.echo(f"· 已禁用 {len(affected)} 个归档：{[a['name'] for a in affected]}")


def _names_for_tag(store: GraphStore, tag: str) -> list[str]:
    """--tag 非空取该标签归档名；空则取全部已归档名。"""
    if tag:
        return [n for n, ts in store.all_tags().items() if tag in ts]
    return _archive_names_safe(store)


def _archive_names_safe(store: GraphStore) -> list[str]:
    seen: list[str] = []
    for record in store.history():
        name = str(record.get("name", ""))
        if name and name not in seen:
            seen.append(name)
    return seen


def svc_enable_disable(store: GraphStore, names: list[str], enabled: bool) -> list[dict[str, Any]]:
    """对给定归档名批量翻转 enabled（直接落最新版本的新版本）。

    与 `af_service.enable_by_tag` 同源逻辑；CLI 这里已展开为具体名字列表，
    逐个保存新版本（API 层按标签入口走 `svc.enable_by_tag`）。
    """
    # R18-01 修复：CLI 批量启停同样受爆炸半径约束，避免 `forge store enable/disable` 绕过护栏
    from .af_service import _check_blast, ServiceError

    if names:
        try:
            _check_blast(len(names), "批量启用/禁用自动化")
        except ServiceError as exc:
            typer.echo(f"[爆炸半径超限] {exc}", err=True)
            raise typer.Exit(code=EXIT_IR_ERROR)
    affected: list[dict[str, Any]] = []
    for name in names:
        try:
            version = store.latest(name)
            if version is None:
                continue
            graph = store.load(name, version)
        except (FileNotFoundError, OSError):
            continue
        for auto in graph:
            auto.enabled = enabled
            auto.raw["enabled"] = enabled
        new_version = store.save(graph, name, note=f"v0.6.0 批量{'启用' if enabled else '禁用'}")
        affected.append({"name": name, "version": new_version})
    return affected


@store_app.command("export")
def store_export(
    out: str = typer.Option("", "--out", "-o", help="导出文件路径（.json）；缺省打印到 stdout"),
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录"),
):
    """v0.7.0 导出整个 store 为可携带 bundle（含 tags + 校验和）。"""
    store = GraphStore(root)
    bundle = store.export_bundle()
    rendered = json.dumps(bundle, ensure_ascii=False, indent=2)
    if out:
        atomic_write_text(Path(out), rendered)
        typer.echo(f"· 已导出 {len(bundle['entries'])} 个归档 → {out}（checksum={bundle['checksum'][:16]}…）")
    else:
        typer.echo(rendered)


@store_app.command("import")
def store_import(
    path: Path = typer.Argument(..., help="bundle 文件路径（.json）"),
    strategy: str = typer.Option("skip", "--strategy", help="冲突策略：skip（默认）/ overwrite / rename"),
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录（导入目标）"),
):
    """v0.7.0 导入 bundle（写操作）。导入前自动校验 checksum + IR Schema。"""
    store = GraphStore(root)
    try:
        bundle = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        typer.echo(f"[bundle 读取失败] {exc}", err=True)
        raise typer.Exit(code=EXIT_IR_ERROR)
    try:
        report = store.import_bundle(bundle, strategy)
    except ValueError as exc:
        typer.echo(f"[导入失败] {exc}", err=True)
        raise typer.Exit(code=EXIT_IR_ERROR)
    typer.echo(f"· 导入完成：imported={report['imported']} skipped={report['skipped']} "
               f"renamed={report['renamed']} errors={report['errors']}")
    residual_backups = report.get("residual_backups") or []
    if residual_backups:
        typer.echo(f"⚠ 旧归档的让位备份没被回收（新归档已落盘，但盘上多了一份读侧看不见的旧副本，"
                   f"日志里有残留明细）：{residual_backups}", err=True)


# ── v0.8.0：令牌管理（主体模型 + 撤销黑名单）──────────────────────────
auth_app = typer.Typer(no_args_is_help=True, help="v0.8.0 服务层令牌管理（主体摘要 / 撤销）")
app.add_typer(auth_app, name="auth")


# ── v1.0.1：MCP stdio 服务（供 Agent 接入实测）──────────────────────────
@app.command("mcp")
def mcp_serve(
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录（归档/标签/实例落盘位置）"),
):
    """以 stdio 模式启动 MCP server（供 Claude Desktop / CodeBuddy 等 agent 接入）。

    配置示例（agent 侧 mcpServers）：
        {"autoforge": {"command": "forge", "args": ["mcp"]}}
    写/live 工具受 v0.8.0 scope 限制：用含对应 scope 的访问密钥启动（AF_ACCESS_TOKENS，旧 AUTOFORGE_TOKENS）即可。
    """
    from .af_mcp import serve_mcp

    typer.echo("AutoForge MCP server（stdio）启动，等待 agent 连接…", err=True)
    serve_mcp(root)


@auth_app.command("list")
def auth_list():
    """列出 env 配置的令牌主体摘要（不含明文令牌）。"""
    from .af_auth import TokenRegistry

    subjects = TokenRegistry().subjects()
    if not subjects:
        typer.echo("（未配置任何访问密钥：AF_ACCESS_TOKEN / AF_ACCESS_TOKENS（旧 AUTOFORGE_API_TOKEN / AUTOFORGE_TOKENS）均为空，全站公开）")
        return
    for item in subjects:
        typer.echo(f"· {item['subject']}: scopes={item['scopes']}")


@auth_app.command("revoke")
def auth_revoke(
    token: str = typer.Argument(..., help="要撤销的明文令牌"),
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录（撤销黑名单落盘位置）"),
):
    """撤销令牌并落盘黑名单（v0.8.0）。

    注意：运行中的服务进程在启动时读取黑名单文件，CLI 落盘的撤销**重启后生效**；
    需要即时生效请用服务端 `POST /api/auth/revoke`。
    """
    from .af_auth import TokenRegistry

    registry = TokenRegistry(Path(root) / ".auth" / "revoked.json")
    revoked = registry.revoke(token)
    if revoked:
        typer.echo(f"· 已撤销并落盘 → {Path(root) / '.auth' / 'revoked.json'}")
    else:
        typer.echo("· 该令牌已在黑名单中（无变更）")


spec_app = typer.Typer(no_args_is_help=True, help="G7 AF-Spec（文本语法 ⇄ JSON IR）")
app.add_typer(spec_app, name="spec")


@spec_app.command("compile")
def spec_compile(
    path: Path = typer.Argument(..., help="AF-Spec 文本文件"),
    out: str = typer.Option("", "--out", "-o", help="输出 IR JSON 路径（缺省打印到 stdout）"),
    nl: bool = typer.Option(False, "--nl", help="同时渲染自然语言"),
):
    """AF-Spec → JSON IR（经 Schema 校验，唯一真相仍是 Graph）。"""
    text = Path(path).read_text(encoding="utf-8")
    try:
        graph = compile_spec(text)
    except SpecError as exc:
        typer.echo(f"[AF-Spec 语法错误] {exc}", err=True)
        raise typer.Exit(code=EXIT_IR_ERROR)
    except IRValidationError as exc:
        typer.echo(f"[IR 校验失败] {exc}", err=True)
        raise typer.Exit(code=EXIT_IR_ERROR)

    raws = graph_to_raw(graph)
    payload: Any = raws[0] if len(raws) == 1 else {"automations": raws}
    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    if out:
        atomic_write_text(Path(out), rendered)
        typer.echo(f"· 已写入 {out}")
    else:
        typer.echo(rendered)
    if nl:
        typer.echo("\n── 自然语言（确定性渲染）──")
        typer.echo(render_graph(graph).text)


@spec_app.command("render")
def spec_render(ir: Path = typer.Argument(..., help="IR JSON 文件（.json）")):
    """JSON IR → AF-Spec 文本。"""
    graph = _load(ir)
    typer.echo(render_spec(graph), nl=False)


scene_app = typer.Typer(
    no_args_is_help=True,
    help="v1.29 场景对象（SceneDef）：预设批量设备动作清单，一句话触发、每步独立过 grant",
)
app.add_typer(scene_app, name="scene")


@scene_app.command("save")
def scene_save(
    ir: Path = typer.Argument(..., help="SceneDef IR JSON 文件（.json）"),
    store_root: str = typer.Option(DEFAULT_STORE_ROOT, "--store-root",
                                   help="store 根（定义落 .scenes/defs/）"),
    caller: str = typer.Option("", "--caller",
                               help="归属主体（⛔ 缺省＝本机 owner 面无主体；agent 不能自签）"),
    replace: bool = typer.Option(False, "--replace",
                                 help="改已存在的定义（⛔ 静默覆盖：触发词还指着老定义）"),
):
    """落盘一份场景定义（构造期 fail-closed：查重／空 steps／未声明键／L3 与禁入域拒绝）。"""
    from . import af_service as svc

    payload = json.loads(Path(ir).read_text(encoding="utf-8"))
    record = svc.scene_def_save(GraphStore(store_root), payload, caller=caller, replace=replace)
    typer.echo(json.dumps(record, ensure_ascii=False, indent=2))


@scene_app.command("list")
def scene_list(
    store_root: str = typer.Option(DEFAULT_STORE_ROOT, "--store-root",
                                   help="store 根（定义落 .scenes/defs/）"),
):
    """列场景定义（owner 面全量；非 owner 面看自己的并报 hidden_count）。"""
    from . import af_service as svc

    typer.echo(json.dumps(svc.scene_def_list(GraphStore(store_root)), ensure_ascii=False, indent=2))


@scene_app.command("run")
def scene_run(
    phrase: str = typer.Argument(..., help="一句话触发词（主词或别名，精确匹配）"),
    grant_id: str = typer.Option(..., "--grant-id",
                                 help="执行授权 id（每步独立过 grant，⛔ 无授权空跑）"),
    agent: str = typer.Option("", "--agent", help="执行主体（缺省＝本机 owner 面）"),
    store_root: str = typer.Option(DEFAULT_STORE_ROOT, "--store-root",
                                   help="store 根（定义落 .scenes/defs/）"),
):
    """按一句话触发执行场景，打印回执（run_id/code/steps）。"""
    from . import af_service as svc

    receipt = svc.scene_run(
        GraphStore(store_root), phrase=phrase, agent=agent or "owner", grant_id=grant_id,
    )
    typer.echo(json.dumps(receipt, ensure_ascii=False, indent=2))


metrics_app = typer.Typer(no_args_is_help=True, help="v0.5.0 运行指标聚合与回灌 MA（生态闭环）")
app.add_typer(metrics_app, name="metrics")


def _metrics_snapshot(ir_path: Path, events: Path | None, seed: Path | None) -> dict[str, Any]:
    """本地 build runtime + 可选回放 events，聚合运行指标快照。"""
    graph = _load(ir_path)
    runtime = build_runtime(graph)
    seed_data = json.loads(Path(seed).read_text(encoding="utf-8")) if seed else {}
    states = seed_from_graph(graph, seed_data, clock=runtime.clock)
    runtime.states = states
    runtime.instances.states = states
    runtime.scheduler.states = states
    runtime.executor.states = states  # canary 漂移检测读同一份状态源
    runtime.adapters.register(FakeHAAdapter(states))
    if events:
        for item in json.loads(Path(events).read_text(encoding="utf-8")):
            advance = item.get("advance_s")
            if advance:
                runtime.advance(float(advance))
            entity_id = item.get("entity_id")
            if entity_id:
                state = str(item.get("state", ""))
                states.set(str(entity_id), state)
                runtime.emit(str(entity_id), state, last_changed=item.get("last_changed"))
            elif advance is None:
                runtime.tick()
    return MetricsAggregator(runtime).snapshot()


@metrics_app.command("show")
def metrics_show(
    ir: Path = typer.Argument(..., help="IR 文件路径（.json）"),
    events: Path = typer.Option(None, "--events", help="事件回放 JSON（同 forge sim 的 events 格式）"),
    seed: Path = typer.Option(None, "--seed", help="初始实体状态 JSON"),
):
    """聚合并打印本地运行指标（不推送）。"""
    snapshot = _metrics_snapshot(ir, events, seed)
    typer.echo(json.dumps(snapshot, ensure_ascii=False, indent=2))


@metrics_app.command("push")
def metrics_push(
    ir: Path = typer.Argument(..., help="IR 文件路径（.json）"),
    events: Path = typer.Option(None, "--events", help="事件回放 JSON"),
    seed: Path = typer.Option(None, "--seed", help="初始实体状态 JSON"),
    ma_url: str = typer.Option("", "--ma-url", help="MA 接收端点基址（如 http://192.168.2.200:8086），默认读 MA_METRICS_URL"),
    token: str = typer.Option(
        "", "--token",
        help="⛔ 已拒绝（AF-755）：令牌会进 argv；改用环境变量 BUTLER_TOKEN",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="只聚合不推送（验证用）"),
    buffer_dir: Path = typer.Option(DEFAULT_BUFFER_DIR, "--buffer-dir", help="离线缓冲目录"),
):
    """聚合运行指标并回灌 memory-agent（幂等 + 退避 + 离线缓冲）。"""
    # AF-755（v1.29 收口修）：`--token` 从「告警」升为**拒绝**（exit 2）。
    # 理由：告警只是提醒，老脚本照样把令牌塞进 argv、`ps` 一眼能读；⑤ 凭据红线
    # 不接受 warn-only。告警文案本身也⛔ 不含任何令牌片段。
    if token:
        typer.echo(
            "[错误] --token 已废弃：令牌会出现在进程 argv（ps 可见，AF-755／⑤ 凭据红线）——"
            "请改用环境变量 BUTLER_TOKEN（容器内 docker exec --env-file 注入）",
            err=True,
        )
        raise typer.Exit(code=2)
    snapshot = _metrics_snapshot(ir, events, seed)
    url = ma_url or os.getenv("MA_METRICS_URL", "")
    tok = token or os.getenv("BUTLER_TOKEN", "")
    if not dry_run and not url:
        typer.echo("[错误] 未提供 --ma-url 且环境无 MA_METRICS_URL", err=True)
        raise typer.Exit(code=1)
    ingester = Ingester(buffer_dir=buffer_dir)
    target = url or "http://localhost:8086"
    result = ingester.push(snapshot, ma_url=target, token=tok, dry_run=dry_run)
    if not dry_run:
        result["flush"] = ingester.flush_buffer(ma_url=target, token=tok)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


# ── v1.5.0 经验闭环：实体共现 + 遥测 ──────────────────────────────────
experience_app = typer.Typer(no_args_is_help=True, help="v1.5.0 经验：实体共现（只在成功落盘后采集）")
app.add_typer(experience_app, name="experience")

telemetry_app = typer.Typer(no_args_is_help=True, help="v1.5.0 经验：token/结果遥测 + 错误类别分布")
app.add_typer(telemetry_app, name="telemetry")


@experience_app.command("show")
def experience_show(
    limit: int = typer.Option(10, "--limit", help="各榜条数"),
    root: Path = typer.Option(DEFAULT_STORE_ROOT, "--root", help="store 根（默认 .forge）"),
):
    """打印实体共现经验摘要（top 共现对 / top 实体 / IR 模式）。"""
    data = ExperienceStore(root).summary(limit=limit)
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2))


@experience_app.command("export")
def experience_export(
    limit: int = typer.Option(200, "--limit", help="导出条数上限"),
    out: Path = typer.Option(None, "--out", help="写文件路径（缺省打印到 stdout）"),
    root: Path = typer.Option(DEFAULT_STORE_ROOT, "--root", help="store 根（默认 .forge）"),
):
    """结构化导出实体共现经验（喂 MA）。"""
    data = ExperienceStore(root).export(limit=limit)
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if out:
        atomic_write_text(Path(out), text)
        typer.echo(f"已导出到 {out}（{len(data['pairs'])} 对 / {len(data['entities'])} 实体）")
    else:
        typer.echo(text)


@telemetry_app.command("show")
def telemetry_show(
    days: int = typer.Option(30, "--days", help="统计窗口天数"),
    root: Path = typer.Option(DEFAULT_STORE_ROOT, "--root", help="store 根（默认 .forge）"),
):
    """打印 token/结果遥测（四维）+ 错误知识库类别分布。"""
    data = TelemetryStore(root).usage(days=days)
    data["knowledge"] = ErrorKnowledge(root).counts()
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2))


# ── v1.1.0：设备目录（自然语言设备名 → entity_id）──────────────────────
entities_app = typer.Typer(
    no_args_is_help=True,
    help="v1.1.0 设备目录：拉取 HA 设备清单 + 自然语言设备名 → entity_id（切断对 MA 的硬依赖）",
)
app.add_typer(entities_app, name="entities")


@entities_app.command("refresh")
def entities_refresh(
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录（目录缓存落 `{root}/.catalog/`）"),
    ha_url: str = typer.Option("", "--ha-url", help="HA 地址（缺省读 AUTOFORGE_HA_URL）"),
    ha_token: str = typer.Option("", "--ha-token", help="HA 长期令牌（缺省读 HA_LONG_LIVED_TOKEN，旧 AUTOFORGE_HA_TOKEN 回退）"),
    full: bool = typer.Option(True, "--full/--incremental", help="全量替换（默认）｜增量合并"),
    domain: str = typer.Option("", "--domain", help="可选：只刷新某域"),
    area: str = typer.Option("", "--area", help="可选：只刷新某房间"),
):
    """拉取 HA 全屋设备目录进本地缓存。首次连上 HA 后、设备大幅增减后调一次即可。"""
    from .af_catalog import DeviceCatalog

    catalog = DeviceCatalog(
        root,
        ha_url=ha_url or None,
        ha_token=ha_token if ha_token else None,
    )
    result = catalog.refresh(full=full, domain=domain, area=area)
    if not result.get("ok"):
        typer.echo(f"[刷新失败] {result.get('error')}", err=True)
        raise typer.Exit(code=EXIT_SCAN_ERROR)
    typer.echo(
        f"· 目录已刷新：total={result['total']} added={result['added']} "
        f"changed={result['changed']} removed={result['removed']} @ {result['freshness']}"
    )


@entities_app.command("summary")
def entities_summary(
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录"),
):
    """目录摘要：按域统计 + 区域列表 + 新鲜度（不 dump 全量实体）。"""
    from .af_catalog import DeviceCatalog

    snap = DeviceCatalog(root).snapshot()
    typer.echo(f"· 设备总数：{snap['total_entities']}　freshness：{snap['freshness'] or '（未刷新）'}")
    if snap["by_domain"]:
        typer.echo("· 按域统计：")
        for dom, cnt in snap["by_domain"].items():
            typer.echo(f"    {dom}: {cnt}")
    if snap["areas"]:
        typer.echo(f"· 已知区域：{snap['areas']}")


@entities_app.command("list")
def entities_list(
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录"),
    domain: str = typer.Option("", "--domain", help="按域过滤"),
    area: str = typer.Option("", "--area", help="按房间硬过滤（中文，只返回该房间实体）"),
    keyword: str = typer.Option("", "--keyword", "-k", help="模糊匹配 entity_id / 中文名"),
    limit: int = typer.Option(50, "--limit", help="每页条数（上限 200）"),
    offset: int = typer.Option(0, "--offset", help="分页偏移"),
):
    """全屋实体目录·过滤浏览（强制分页 + 透明截断回报）。"""
    from .af_catalog import DeviceCatalog

    result = DeviceCatalog(root).list_entities(
        domain=domain, area=area, keyword=keyword, limit=limit, offset=offset
    )
    if not result.get("ok"):
        typer.echo(f"[读取失败] {result.get('error')}", err=True)
        raise typer.Exit(code=EXIT_SCAN_ERROR)
    for item in result["entities"]:
        typer.echo(f"· {item['entity_id']}　[{item['state']}]　{item['friendly_name']}　({item['domain']})")
    more = f"　下一页 offset={result['next_offset']}" if result["truncated"] else ""
    typer.echo(
        f"—— matched={result['matched_count']} returned={result['returned']} "
        f"total={result['total']}{more}"
    )
    if result.get("area_warning"):
        typer.echo(f"⚠️ {result['area_warning']}")


@entities_app.command("resolve")
def entities_resolve(
    name: str = typer.Argument(..., help="自然语言设备名，如「书房吊灯」"),
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录"),
    area: str = typer.Option("", "--area", help="房间（中文，硬过滤：只返回该房间实体）"),
    domain: str = typer.Option("", "--domain", help="限定域（一般不要传，让它多返回候选）"),
    top_n: int = typer.Option(8, "--top-n", help="最多返回几个候选"),
):
    """自然语言设备名 → 候选 entity_id（写 IR 前必调）。"""
    from .af_catalog import DeviceCatalog

    result = DeviceCatalog(root).resolve(name, area=area, domain=domain, top_n=top_n)
    if not result.get("ok"):
        typer.echo(f"[解析失败] {result.get('error')}", err=True)
        raise typer.Exit(code=EXIT_SCAN_ERROR)
    if not result["candidates"]:
        typer.echo(f"（无候选）{result.get('note', '')}")
        return
    for item in result["candidates"]:
        risk = " ⚠️高危" if item.get("high_risk") else ""
        typer.echo(
            f"· {item['entity_id']}　{item['friendly_name']}　"
            f"state={item['state']}　[{item['confidence']}/{item['matched_by']}]{risk}"
        )
        typer.echo(f"    可切换状态：{item['possible_states']}")
        typer.echo(f"    可调服务：{item['services']}")
    if result.get("area_warning"):
        typer.echo(f"⚠️ {result['area_warning']}")


# ── v1.6.0 P0：别名沉淀（设备名 → entity_id 精确映射，下次直中）──────
@entities_app.command("remember")
def entities_remember(
    name: str = typer.Argument(..., help="自然语言设备名（用户原话），如「书房电脑」"),
    entity_id: str = typer.Argument(..., help="真实 entity_id（先用 forge entities resolve 取）"),
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录"),
):
    """把「设备名 → entity_id」的选择沉淀为别名（下次 resolve 直中）。"""
    from .af_catalog import DeviceCatalog

    result = DeviceCatalog(root).set_alias(name, entity_id)
    if not result.get("ok"):
        typer.echo(f"[失败] {result.get('error')}", err=True)
        raise typer.Exit(code=EXIT_SCAN_ERROR)
    typer.echo(f"· 已沉淀 {result['alias']!r} → {result['entity_id']}（共 {result['total']} 条别名）")


@entities_app.command("aliases")
def entities_aliases(
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录"),
):
    """列出已沉淀的别名映射。"""
    from .af_catalog import DeviceCatalog

    data = DeviceCatalog(root).list_aliases()
    if not data["aliases"]:
        typer.echo("（无别名）")
        return
    for name, eid in sorted(data["aliases"].items()):
        typer.echo(f"· {name} → {eid}")


@entities_app.command("forget")
def entities_forget(
    name: str = typer.Argument(..., help="要删除的别名（设备名）"),
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录"),
):
    """删除一条别名映射。"""
    from .af_catalog import DeviceCatalog

    result = DeviceCatalog(root).remove_alias(name)
    if not result.get("ok"):
        typer.echo(f"[失败] {result.get('error')}", err=True)
        raise typer.Exit(code=EXIT_SCAN_ERROR)
    typer.echo(f"· 已删除别名 {result['removed']!r}（剩 {result['total']} 条）")


@entities_app.command("state")
def entities_state(
    entity_id: str = typer.Argument(..., help="真实 entity_id，如 light.study_main"),
    root: str = typer.Option(DEFAULT_STORE_ROOT, "--root", help="存储根目录"),
):
    """查实体当前状态（实时优先，失败回退目录缓存并标注 source）。"""
    from .af_catalog import DeviceCatalog

    result = DeviceCatalog(root).get_state(entity_id)
    if not result.get("ok"):
        typer.echo(f"[读取失败] {result.get('error')}", err=True)
        raise typer.Exit(code=EXIT_SCAN_ERROR)
    typer.echo(f"· {result['entity_id']} = {result['state']}　（source={result['source']}）")
    if result.get("friendly_name"):
        typer.echo(f"· 名称：{result['friendly_name']}")
    typer.echo(f"· 可切换状态：{result['possible_states']}")
    if result.get("note"):
        typer.echo(f"⚠️ {result['note']}")


def _start_linkage_bridge(clock=None, store_root=DEFAULT_STORE_ROOT, role: str = "serve"):
    """ADM 联动第 1/2 步的进程级开关：`AUTOFORGE_MQTT=1` 才联网。

    未开启返回 None —— 那条路径下 AF 的行为与接桥前逐字相同（默认关，不是默认试连）。
    开启但 broker 配置不齐则抛 `BridgeUnavailable`：宁可拒绝启动，也不留一条
    "看着在跑、其实一句都没说"的假桥。

    **AF-748（2026-11-09 真机实证）**：同一个 AF 容器里 `forge serve` 与它拉起的 `forge watch`
    是**两个进程**，此前各自建桥且共用同一个 `MQTT_CLIENT_ID` ⇒ broker 每 5 秒按 client_id 踢掉
    旧连接（现读累计 28 万+ 次），发布撞在"刚被踢"的窗口就 `rc=4`（`MQTT_ERR_NO_CONN`），
    `butler/inbox/speak` 根本出不去（TTS 无声，AF-741 追了两轮的现场）。

    处置（PM 裁定 B 案，改动面最小）：`role="watch"` 的那一路
      * client_id 加 `-watch` 后缀 ⇒ broker 眼里是两个客户端，不互踢；
      * `presence=False` ⇒ 不设 LWT、不发 retained `status`/`caps`（身份 owner 只留 serve 一个，
        否则两路对同一主题各写一次 online/degraded，对端读到的是"最后一个写入者"）；
      * 不订入向主题（`ma/insights`、联动、ask 应答都归 serve，watch 侧订了就会双写提案/双入队）。
    """
    from . import af_mqtt_bridge
    from .af_mcp import TOOLS

    if not af_mqtt_bridge.env_enabled():
        return None
    watch_role = role == "watch"
    feed = af_mqtt_bridge.make_linkage_feed(store_root=store_root, clock=clock)
    bridge = af_mqtt_bridge.start_from_env(
        tools=[tool[0] for tool in TOOLS],
        version=af_mqtt_bridge.PRESENCE_CAPS_VERSION,
        proposal_sink=af_mqtt_bridge.make_durable_ask_sink(store_root=store_root, clock=clock),
        linkage_sink=feed,
        presence=not watch_role,
        client_id_suffix="watch" if watch_role else None,
        subscribe_insights=not watch_role,
        subscribe_linkage=not watch_role,
        # v1.28 R1（DCD 裁定 2026-11-04 阶段2 C2）：小爱腿入向 `af/ask/answer` 的落点。
        # 与 WebUI 腿同一目录（`<store>/answer_inbox/`）⇒ 消费侧仍是 ticker 那一条，
        # ⛔ 不新开第二条消费路。没给 store_root ⇒ 不订该主题（⛔ 不摆一条收不到的订阅）。
        ask_answer_root=store_root,
        clock=clock,
    )
    af_mqtt_bridge.attach(bridge)
    if watch_role:
        # AF-748：watch 只发事件，不碰身份面/入向面。这行回执就是"两路进程身份分离"的现场读数。
        typer.echo(
            f"· MQTT 事件桥已上线（role=watch，client_id 带 -watch 后缀）：只发 "
            f"{af_mqtt_bridge.FIRED_TOPIC}|{af_mqtt_bridge.FAILED_TOPIC} 与 speak；"
            f"⛔ 不发 adm/{af_mqtt_bridge.PRESENCE_NAME}/status（身份 owner 是 serve）、"
            f"⛔ 不订入向主题（洞察/联动/ask 应答归 serve）"
        )
        return bridge
    typer.echo(
        f"· MQTT 联动桥已上线：向 adm/{af_mqtt_bridge.PRESENCE_NAME}/status 发布在线态（retained），"
        f"发 {af_mqtt_bridge.FIRED_TOPIC}|{af_mqtt_bridge.FAILED_TOPIC}，"
        f"订 {af_mqtt_bridge.INSIGHTS_TOPIC} + {af_mqtt_bridge.PRESENCE_TOPIC}|{af_mqtt_bridge.DEVICE_HEALTH_TOPIC}"
        f" + {af_mqtt_bridge.ASK_ANSWER_TOPIC}（小爱腿应答，落 {Path(str(store_root)) / 'answer_inbox'}；"
        f"ask 挂起发 {af_mqtt_bridge.ASK_PENDING_TOPIC}）"
        f"（洞察提案落 {Path(str(store_root)) / 'insight_proposals'}，只读不部署；"
        f"在场/设备健康落 {feed.root}，只入队不触发——触发要 forge watch 的 ticker 来抽）"
    )
    return bridge


# 稳定性审计 §六 / 执行记录 §二之四十二：SSE 建流的令牌只能经 ?token= 传递
# （EventSource 发不了自定义头），于是 uvicorn 访问日志会把凭据原样记进磁盘。
_TOKEN_IN_URL = re.compile(r"([?&]token=)[^&\s\"']+")
_ACCESS_LOG = "uvicorn.access"


class AccessLogTokenMask(logging.Filter):
    """把访问日志里的 `?token=<值>` 替成 `?token=***`，其余一字不动。

    射程只有本进程：反代 / nginx 同样记完整 URL，那一半属 NAS 部署侧（铁律 #3），
    不要把这条读成"凭据不会进日志"。

    实现注记：uvicorn 的 `AccessFormatter.formatMessage` 会把 `record.args` 当五元组
    解包（uvicorn/logging.py，0.30+ 一直如此），所以**不能**走"把整行替好、args 置
    None"的路——掩码一命中，下游 formatter 解包就崩，容器日志里反复刷
    `TypeError: cannot unpack non-iterable NoneType object`（starlette 异常处理器
    落日志时被同一个 formatter 炸掉，噪音翻倍）。正确姿势是掩码 args 里的
    `full_path` 元素、模板与元组形状原样保留，任何 formatter（含色彩版）都不坏。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) == 5:
            # uvicorn access log 的真实调用形：'%s - "%s %s HTTP/%s" %d'。
            # 只替 args 里的 full_path（等）字符串元素，模板与元组形状原样保留。
            record.args = tuple(
                _TOKEN_IN_URL.sub(r"\1***", arg) if isinstance(arg, str) else arg
                for arg in record.args
            )
            return True
        # 非五元组形（自定义 fmt、别的 logger 复用）：只能替整条已格式化串。
        # args 置 None 后 getMessage() 不再做 % 展开，字面串里的 % 序列安全；
        # uvicorn 的 AccessFormatter 只格式化它自己发的那批五元组 record，到不了这条腿。
        line = record.getMessage()
        masked = _TOKEN_IN_URL.sub(r"\1***", line)
        if masked != line:
            record.msg = masked
            record.args = None
        return True


def install_access_log_token_mask(logger_name: str = _ACCESS_LOG) -> bool:
    """给 uvicorn 访问日志挂掩码 filter；返回本次是否新挂（重复调用不叠 filter）。"""
    lg = logging.getLogger(logger_name)
    for f in lg.filters:
        if isinstance(f, AccessLogTokenMask):
            return False
    lg.addFilter(AccessLogTokenMask())
    return True


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host", help="监听地址（容器内用 0.0.0.0）"),
    port: int = typer.Option(8787, "--port", help="监听端口"),
    store_root: str = typer.Option(DEFAULT_STORE_ROOT, "--store-root", help="G6 归档目录"),
    examples: str = typer.Option("", "--examples", help="启动时把样例 IR 幂等灌入归档的目录（**只认显式传参**；缺省不灌——2026-10-22 修复：演示数据混入生产 /data，删除后每次重启又回来）"),
    ui_dir: str = typer.Option("", "--ui-dir", help="前端构建产物 dist 目录；提供后一并托管 UI（SPA fallback，同源 /api）"),
    ui_user_dir: str = typer.Option("", "--ui-user-dir", help="用户视角 UI（ui-user-mimo）dist 目录；提供后挂到 /mimo 前缀下"),
):
    """启动**只读** HTTP 服务层（FastAPI，对齐 UI 开工令附录 A 契约）。

    端点见 `GET /docs`（Swagger UI）或 `GET /openapi.json`。
    传 --ui-dir 可把前端构建产物（dist）一并托管，单进程同时提供 API 与 UI。
    传 --ui-user-dir 把用户视角 UI 一并挂到 `/mimo`（两套 UI 同源共用 /api）。
    """
    try:
        import uvicorn
    except ImportError:
        typer.echo('缺少服务依赖，请先安装：pip install -e ".[api]"', err=True)
        raise typer.Exit(code=EXIT_IR_ERROR)

    from .af_api import build_app
    from .af_flock import FileLock, owner_id, serve_lock_path

    # 单写者租约（DCD 裁定一 A）：抢不到锁 → 降级只读，写操作由 API 层拒绝。
    _lock = FileLock(serve_lock_path(store_root))
    readonly = not _lock.try_acquire()
    if readonly:
        typer.echo(
            f"⚠️ 单写者锁被占，降级只读（持有者: {_lock.holder().get('owner')}）；写操作将被拒绝",
            err=True,
        )
    else:
        typer.echo(f"· 取得单写者锁（owner={owner_id()}）")

    # v2.6（2026-10-22）：样例灌入只认显式 --examples 传参，不再按 CWD 自动回退
    # examples/ir——容器 WORKDIR=/app 里恰好烘着 examples/，这个回退曾让「删掉的演示
    # 自动化每次容器重启都被灌回 /data 持久盘」（应用数据与用户数据混写的根因）。
    examples_path = examples
    app_ = build_app(store_root, examples_path or None, ui_dir or None, ui_user_dir or None, readonly=readonly)
    typer.echo(f"· AutoForge 只读服务层：http://{host}:{port}（文档 /docs，store={store_root}）")
    if ui_dir and Path(ui_dir).is_dir():
        typer.echo(f"· 前端静态托管：http://{host}:{port}/（dist={ui_dir}）")
    # 只 echo「传了参数」不够：参数指向的目录不存在时，请求面上会读到 503（af_api 的
    # requested-but-unmounted 分支）。这里就把两种情况分开报出来，别让启动日志假装挂上了。
    if ui_user_dir:
        from .af_api import UI_USER_PREFIX

        if Path(ui_user_dir).is_dir():
            typer.echo(f"· 用户端静态托管：http://{host}:{port}/{UI_USER_PREFIX}/（dist={ui_user_dir}）")
        else:
            typer.echo(
                f"⚠️ --ui-user-dir 指向的 {ui_user_dir!r} 不是目录 ⇒ /{UI_USER_PREFIX} 将返回 503（先构建 ui-user-mimo）",
                err=True,
            )
    bridge = _start_linkage_bridge(store_root=store_root)
    # 容器重启后自动恢复 watch：如果有已部署自动化，自动合并并起 watch
    # DCD 裁定 2026-10-30 §2.2：自动恢复走 `_restore_watch_after_restart`（免码特例，
    # ⛔ 扩权仅限 serve 启动序列）；公开 start_watch 已补码，这条若改回公开入口
    # 会在无人值守时拿不到码 ⇒ 假武装。
    try:
        from .af_service import _build_merged_ir, _restore_watch_after_restart
        from .af_store import GraphStore
        _store = GraphStore(store_root)
        _merged = _build_merged_ir(_store)
        if _merged and _merged.get("automations"):
            typer.echo(f"· 恢复 watch：检测到 {len(_merged['automations'])} 条已部署自动化，自动起 watch")
            _wr = _restore_watch_after_restart(ir=_merged, store_root=store_root)
            typer.echo(f"· watch 恢复结果: ok={_wr.get('ok')}")
    except Exception as _e:
        typer.echo(f"⚠️ watch 自动恢复失败（不影响 API）: {_e!r}", err=True)

    # catalog 自动刷新（巡检 #4）：serve 启动时刷一次，之后每 6h 增量刷。
    # 之前 freshness 永远停在最后一次手动刷（9-26），因为 refresh 只有手动 API/CLI 触发。
    def _catalog_auto_refresh_loop(_store_root: str):
        import time
        while True:
            try:
                from .af_service import _catalog
                from .af_store import GraphStore
                res = _catalog(GraphStore(_store_root)).refresh(full=False)
                if not res.get("ok"):
                    import sys
                    print(f"[catalog-auto] refresh returned not-ok: {res.get('error')}", file=sys.stderr, flush=True)
            except Exception as _e:
                import sys
                print(f"[catalog-auto] refresh failed: {_e!r}", file=sys.stderr, flush=True)
            time.sleep(6 * 3600)
    import threading as _threading
    _t = _threading.Thread(target=_catalog_auto_refresh_loop, args=(store_root,), daemon=True, name="catalog-auto-refresh")
    _t.start()
    typer.echo("· catalog 自动刷新：启动即刷一次，之后每 6h 增量")

    install_access_log_token_mask()
    import atexit
    # 裁定 20261011 §3 Q7.2 的第二条腿。SIGTERM 这一档**不在这里装处理器**，原因不是「装了不生效」：
    # 现读 uvicorn 0.53.0 `server.py:89` 把 `_serve` 包进 `capture_signals()`，:339 用 `signal.signal`
    # 接管 SIGINT／SIGTERM（:45-48），:343-344 出上下文时**还原成 `run()` 之前那枚**，:348-349 再
    # `signal.raise_signal` 重投。于是 Ctrl+C 走得回下面的 `finally`（还原到的是 Python 默认处理器，
    # 抛 KeyboardInterrupt），而 SIGTERM 还原到 SIG_DFL，进程当场以 143 死在 `uvicorn.run()` **里面**，
    # `finally`／`atexit` 两条腿都不跑。补一枚只翻旗子的处理器能把它接回 `finally`，代价是退出状态
    # 143→0、compose `restart:` 读到的语义跟着变 ⇒ ⛔ 不自决，那格记在 `docs/进程模型清单.md` §六 问 4。
    atexit.register(reap_watch_child, store_root, readonly)
    # AF-745（2026-11-08）：给 api／uvicorn 进程接日志线（与 AF-740 给 watch 子进程接的是同一条
    # 纪律）。位置刻意在 `atexit.register` **之后**：进程模型门的 F／E 锚点钉着上面那两处站点，
    # 插在它们之前会把行号钉位顶掉（本仓台账按行号对撞）。
    _configure_serve_logging()
    # 裁定 20261011 §3 Q8.1 的最小告警线：三档（ERROR／EXCEPTION／CRITICAL）进 owner 收件箱。
    # 射程、"没桥就不装"与去重口径都在 `af_alert`；这里只负责在 `uvicorn.run` 之前把它挂上。
    from .af_alert import install_owner_alert

    install_owner_alert(bridge)
    # v1.29.0 第二批：任务单引擎（【任务】到点执行）。**只在这里起**——serve 持单写者租约，
    # 每一步的 `live_run` 才不会被自己那道 503 拦住；MCP/CLI 进程⛔ 起。
    from .af_service import order_engine_start, order_engine_stop

    _order_engine = order_engine_start(store_root)
    typer.echo(f"· 任务单引擎：{_order_engine['tick_s']}s 轮询（{_order_engine['root']}）")
    try:
        uvicorn.run(app_, host=host, port=port, log_level="info")
    finally:
        # 收引擎要排在停桥**之前**：正在跑的那一步走的是桥，先摘桥会把它变成 no_bridge。
        _stop_res = order_engine_stop()
        if not _stop_res.get("ok"):
            import sys
            print("[order-engine] 引擎线程在停机预算内没退干净（见 af_service.order_engine_stop）",
                  file=sys.stderr, flush=True)
        if bridge is not None:
            bridge.stop()   # 显式 retained offline：LWT 只覆盖异常断连
        # 裁定 20261011 §3 Q7.1 的仓内兜底：子进程的**重启**归部署面（compose `restart:`），仓内不
        # 自建第二套 supervisor；但**收**不能等下一次有人调 `start_watch` 才发现。`start_new_session=False`
        # 让 watcher 留在本进程组，serve 死（含 kill -9）时 watcher 跟着死，不再孤儿持锁（巡检 #7）。
        reap_watch_child(store_root, readonly, where="finally")


#: `finally` 与 `atexit` 两条腿都可能走到，真收只做一次：`stop_watch` 自带 ≈4.4 秒等待预算
#（`_WATCH_EXIT_WAIT_S`），走两遍就是让退出白等一倍。用 Event 而不是集合，免得给有界缓存门添新键。
_SERVE_REAP_DONE = threading.Event()


def reap_watch_child(store_root: str, readonly: bool, where: str = "") -> dict[str, Any] | None:
    """serve 退出前收掉本 store 上的 watcher 子进程（裁定 20261011 §3 Q7.1 的仓内那一半）。

    裁定要求同时写清的三问：

    - **谁来收**：拿到单写者锁的那个 serve 进程。`readonly=True` 时 API 层拒绝写操作，本进程不可能
      拉起过 watcher，所以**一律不收**——去收就是误杀别人的子进程。这一格只「收」不「拉」，重启仍归
      compose，与「⛔ 不在仓内自建第二套 supervisor」那句不冲突。
    - **停多久**：复用 `af_service.stop_watch` 的既有退避表（合计 ≈4.4 秒），不另立第二套预算，
      免得两处说法各走各的；它内部先按 sidecar 的 `owner` 核验 PID，核验不过不发信号。
    - **停不完怎么答**：`stop_watch` 回 `exit_unconfirmed` 时保留 sidecar／PID 文件、不删锁、**刻意不升
      SIGKILL**（对方可能正在写持久化），这里把那句话原样打到 stderr——serve 的 stderr 就是容器日志。

    盘上没有 `watch.pid` 痕迹时直接返回 `None` 且一个文件都不碰：手工 `forge watch` 起的 watcher
    本来就没有 PID 文件，`stop_watch` 自己也拒绝对它动刀。
    """
    if readonly or _SERVE_REAP_DONE.is_set():
        return None
    if not (Path(store_root) / "watch.pid").exists():
        return None
    _SERVE_REAP_DONE.set()
    from . import af_service
    try:
        result = af_service.stop_watch(store_root=str(store_root))
    except Exception as exc:  # 收尾路径既不许把退出本身打崩，也不许假装收成功了
        typer.echo(f"⚠️ serve 退出收 watcher 失败（{where or 'exit'}）：{type(exc).__name__}: {exc}", err=True)
        return None
    if result.get("ok"):
        typer.echo(f"· serve 退出：已收掉 watcher（pid={result.get('pid')}，走 {where or 'exit'} 这条腿）")
    else:
        typer.echo(
            f"⚠️ serve 退出没把 watcher 收干净（{where or 'exit'}）："
            f"reason={result.get('reason') or result.get('exit')} "
            f"{result.get('error') or result.get('hint') or result.get('why') or ''}",
            err=True,
        )
    return result


def _print_stats(runtime: Runtime) -> None:
    stats = runtime.stats()
    typer.echo(f"· 自动化：{stats['automations']}")
    typer.echo(f"· 活跃实例：{stats['active_instances']}　挂起询问：{stats['pending_asks']}")
    typer.echo(f"· 总线：{stats['bus']['counts']}")
    if stats["audit"]:
        typer.echo("· 审计事件：")
        for event in stats["audit"]:
            typer.echo(f"    - [{event['type']}] {event['message']}")


def main() -> None:
    app()


def _configure_serve_logging(level: int | None = None) -> None:
    """AF-745（2026-11-08）：给 **api／uvicorn 进程**的 `autoforge.*` logger 接上 stderr 出口。

    现场（台账 §1.184）：出资人三连跑纯播报 IR，实例全部走到 e1 done，但 docker logs 里
    `LIVE RUN`／`AREA_UNRESOLVED`／`EMIT_SPEAK_PUBLISH_FAILED` **全部零命中**——不是事件没发生，
    而是 api 进程没有把它们送到 stderr：

    - uvicorn 只给 `uvicorn`／`uvicorn.error`／`uvicorn.access` 三个 logger 配 handler，root 一直空；
    - `af_alert.install_owner_alert` 装的是**收件箱腿**，而且只收 ERROR／EXCEPTION／CRITICAL；
    - 于是 `autoforge.*` 的 INFO 全丢、WARNING 也进不了 docker logs（AF-740 只接了 watch 子进程）。

    这里给 `autoforge` 这棵 logger 挂一枚 stderr handler（**幂等**：重复调用不再叠加），级别默认
    INFO，可用 `AUTOFORGE_LOG_LEVEL` 覆盖；行式带时间/级别/logger 名，与 watch 子进程那套同格式。
    ⛔ 不动 uvicorn 自己的 logger（那边 `log_level="info"` 已配好），⛔ 不给 root 加 handler
    （避免把第三方库的 INFO 一并放大）。
    """
    name = (os.environ.get("AUTOFORGE_LOG_LEVEL") or "").strip().upper()
    lvl = level if level is not None else (getattr(logging, name, logging.INFO) if name else logging.INFO)
    if not isinstance(lvl, int):  # 环境变量写了怪值 ⇒ 退回 INFO，⛔ 不抛
        lvl = logging.INFO
    lg = logging.getLogger("autoforge")
    lg.setLevel(lvl)
    if any(getattr(h, "_autoforge_stderr", False) for h in lg.handlers):
        return  # 幂等：同一进程重复调不叠加 handler
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(lvl)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    handler._autoforge_stderr = True  # 幂等锚点
    lg.addHandler(handler)


if __name__ == "__main__":  # pragma: no cover
    main()

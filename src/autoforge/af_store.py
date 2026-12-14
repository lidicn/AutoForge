"""G6 版本审计与 diff。

三件事：
1. **版本化存储**（JSON 文件）：`GraphStore` 按 `name` 归档每次保存的 Graph 快照，
   版本号自增、带 `saved_at` / `note`，可回读任意版本。
2. **置信度持久化**：G4 的 `ConfidenceStore` 原型期全内存，此处落盘（values + samples）。
3. **可寻址 + diff**：`automation_id:node_id` 寻址（`find_node`）；
   `diff_graphs(old, new)` 做节点/边/参数级差异，并渲染人类可读结果（`forge diff`）。

设计边界：全部 JSON 文件、无外部依赖；实例上下文沿用 `Instance.to_dict()`（可序列化红线）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .af_atomic import atomic_write_text
from .af_audit import record_conflict
from .af_conf import AUTO_MIN, SHADOW_LOW, ConfidenceStore
from .af_flock import FileLock, owner_id
from .af_instance import Instance, InstanceContext
from .af_ir import Graph, Node, load_graph
from .af_ir.models import IRValidationError, validate_automation

logger = logging.getLogger("autoforge.store")

__all__ = [
    "GraphStore",
    "GraphDiff",
    "WriteConflictError",
    "ArchiveNameConflict",
    "ArchiveOwnerUnknown",
    "BackupNotReclaimed",
    "diff_graphs",
    "find_node",
    "dump_confidence",
    "load_confidence",
    "instance_record",
    "restore_context",
]

DEFAULT_STORE_ROOT = ".forge"

# overwrite 导入的让位备份目录后缀（唯一真源：`_stash_archive` 与判据都读它，不另抄一份）
BACKUP_DIR_SUFFIX = ".__ovbak__"
# 报告/日志里最多带几处失败站点明细（残留个数永远按盘上现数，不受这个封顶影响）
BACKUP_ERROR_DETAIL_MAX = 20


class BackupNotReclaimed(ValueError):
    """overwrite 让位前清不掉上一轮遗留的备份目录 ⇒ 拒绝动正式归档（fail-closed）。

    旧形状是 `rmtree(backup, ...)` 删失败被抹平，紧接着把正式目录 `rename` 进那个**已存在且非空**
    的备份目录，于是抛出来的是 `FileExistsError: [WinError 183] '…/demo' -> '…/demo.__ovbak__/versions'`
    ——一条与真因（上一轮的备份没回收掉）毫不相干的"文件系统撞车"读数。这里在还没碰正式区之前
    就把真因说清楚，让人去处理那个目录，而不是让导入伪装成撞车失败。

    继承 `ValueError` 与 `FidelityNotComparable` 同一口径：调用方按既有的"导入被拒"处置接得住
    （CLI 那侧 `except ValueError` 会把它打成 `[导入失败] …` 而不是 traceback），而判据仍能点名这一枚。
    现读 `af_api.py:777-784` 的 `_svc` 只映射 `ServiceError`/`IRValidationError`，所以 HTTP 面这一格
    仍是 500——与 HEAD 同形（原来是 FileExistsError 的 500），接进 `:474` 那组 409 处理器要动在途文件。
    """


def _purge_tree(target: Path) -> tuple[bool, int, list[str]]:
    """删掉一棵子树，并把"没删掉"如实数出来：返回 (是否删干净, 盘上残留文件数, 失败站点明细)。

    本模块的备份生命周期原先全靠 `ignore_errors=True`，那一档吞的是 `rmtree` **遍历内部各站**的错误，
    于是"整份旧归档还躺在盘上"与"备份已回收"在调用方看来一模一样。残留个数按盘上现数，不拿
    `len(errors)` 代替——遍历可以只失败一半，两个数不是一回事。
    """
    errors: list[str] = []

    def _collect(_func, path, exc_info) -> None:  # noqa: ANN001 - shutil.rmtree 的 onerror 形状
        errors.append(f"{path}: {exc_info[0].__name__}")

    if target.is_dir():
        shutil.rmtree(target, onerror=_collect)
    elif target.exists():
        try:
            target.unlink()
        except OSError as exc:
            errors.append(f"{target}: {exc.__class__.__name__}")
    if target.is_dir():
        residual = sum(1 for p in target.rglob("*") if p.is_file())
    else:
        residual = 1 if target.exists() else 0
    return not target.exists(), residual, errors


def _detail(errors: list[str]) -> str:
    return "; ".join(errors[:BACKUP_ERROR_DETAIL_MAX])


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


#: 归档名里**绝不允许**出现的形状：路径分隔、`..`、NUL、前导点、超长。
#: 这些不是"清洗对象"而是"拒绝对象"——把 `../../etc/passwd` 折叠成 `etc_passwd`
#: 虽然逃不出去，但调用方会以为自己的名字被正常接受了（静默改写＝另一种谎报）。
_NAME_MAX = 120
_PATH_HOSTILE = ("/", "\\", "..", "\x00")


class InvalidArchiveName(ValueError):
    """归档名会改变落盘位置 ⇒ 直接拒绝。message **不含路径、不含归档名原文**（回执会外发给 agent）。

    AF-815（墨鉴 BUG-007／上游根因）：docstring 承诺「不含路径」、旧实现 `{name!r}` 却把原始
    name 整串拼进 message——归档名本身可能携带路径／`..`／NUL／凭据片段（`user:pass@`），
    agent 拿到的回执就把这些原文外泄了。修法：message 只报 **reason＋长度/首字符摘要**，
    ⛔ 不拼 name 原文；`self.name` 仍保留原始值供服务层定位（⛔ 不进 message）。
    """

    def __init__(self, name: str, reason: str) -> None:
        self.name = name
        _show = str(name or "")[:8]
        _len = len(str(name or ""))
        super().__init__(
            f"归档名非法（{reason}，长 {_len} 字符，首 {_show!r}）：名字要写进文件系统，"
            f"含 `/`、`\\`、`..`、NUL、前导点或超过 {_NAME_MAX} 字符一律拒绝（⛔ 不拼原名原文）"
        )


def normalize_archive_name(name: str) -> tuple[str, bool]:
    """→ (安全目录名, 是否被清洗过)。危险形状抛 `InvalidArchiveName`。

    保留 P1-18 的清洗（非 `[字母数字-_]` → `_`）——`isalnum()` 是 Unicode 感知的，
    中文名照常保留，历史目录名不变；但**路径级字符改为拒绝**，且清洗结果通过
    `dir_name` 回给调用方，不再静默。
    """
    raw = str(name or "").strip()
    if not raw:
        raise InvalidArchiveName(str(name), "空名字")
    if len(raw) > _NAME_MAX:
        raise InvalidArchiveName(raw[:24] + "…", f"超过 {_NAME_MAX} 字符")
    for bad in _PATH_HOSTILE:
        if bad in raw:
            raise InvalidArchiveName(raw, f"含路径字符 {bad!r}")
    if raw.startswith(".") or raw in {".", ".."}:
        raise InvalidArchiveName(raw, "以点开头或为相对路径标记")
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in raw).strip("_")
    if not safe:
        raise InvalidArchiveName(raw, "清洗后为空（全是分隔符）")
    return safe, safe != raw


def _graph_raw(graph: Graph) -> dict[str, Any]:
    """把 Graph 转回 IR 原始 JSON（统一用 `{"automations": [...]}` 容器形态）。"""
    return {"automations": [dict(auto.raw) for auto in graph]}


def _bundle_checksum(bundle: Mapping[str, Any]) -> str:
    """对 bundle 的规范化 JSON（排除 checksum 字段本身）做 SHA256。"""
    data = {k: v for k, v in bundle.items() if k != "checksum"}
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate_graph_dict(graph_dict: Any) -> None:
    """按 IR Schema 校验 graph dict（`{"automations":[...]}` 或单条 automation）。"""
    if not isinstance(graph_dict, dict):
        raise IRValidationError("graph 必须是对象")
    items = graph_dict.get("automations") if "automations" in graph_dict else [graph_dict]
    if not isinstance(items, list):
        raise IRValidationError("automations 必须是数组")
    for auto in items:
        validate_automation(auto)


# ─────────────────────────────────────────────────────────────────────
# 版本化存储
# ─────────────────────────────────────────────────────────────────────


class WriteConflictError(Exception):
    """v0.9.0 跨进程写入版本冲突：`expect_version` 与当前最新版本不符（拒绝覆盖写入）。"""


class ArchiveNameConflict(Exception):
    """两个不同归档名折叠进同一目录时拒绝写入/删除（v1.5.x，审计 §四「路径处理」那一项）。

    `_dir()` 的字符白名单是**多对一**映射：`"客厅 v2"` 与 `"客厅_v2"` 都是 `客厅_v2`，
    `"###"`、`"@@@"`、`""` 都落到兜底的 `graph`。穿越这一半在 HEAD 上盘过、不成立（保留集里没有
    `/` 与 `\\`）；成立的是这一半——两个不同名字共享同一个版本目录后，写是静默互相覆盖
    （新版本记录里的 `name` 还是上一个名字，别名就此隐身），而 `overwrite` 导入与
    `DELETE /api/automations/{name}` 走的是删除，删 A 连带把 B 的整条归档 rmtree 掉。
    ⇒ 判据落在"名字与目录的归属对不上"这一步，抛具名异常而不是继续写。
    """


def _alias_conflict(name: str, owner: str, dir_name: str) -> str:
    return (
        f"归档名 {name!r} 与 {owner!r} 折叠到同一目录 {dir_name!r}"
        f"（`_dir` 的字符白名单是多对一映射）；拒绝写入以免两条归档互相覆盖——"
        f"请改用不会被折叠的名字"
    )


class ArchiveOwnerUnknown(Exception):
    """F12（第十八轮端到端确证）：目录里**有**版本记录，却读不出它属于谁 ⇒ 写/删前无法核对别名。

    旧处置是"读不出 ⇒ 返回 None ⇒ 放行"，理由是"编造一个主人会让写检查假红"。那个理由只
    否定了「误报撞车」这一半，却没有给另一半定默认值：**归属未知时继续写**，落到别名共享的
    同一目录里就是覆盖别人的归档。第十八轮的 `poc_failopen` 把整条链路跑完了——损坏
    `v1.json` ⇒ `_dir_owner` 返回 None ⇒ 守卫放行 ⇒ `save("a_b")` 真的产出 v2。所以后果不是
    "守卫放行"，是**另一条归档被真覆盖**（第五轮只验到前半截）。
    ⇒ 正确的默认值是"不放行"，同时仍然不编造主人：本异常既不声称撞车（那是 `ArchiveNameConflict`
    的语义），也不假装目录干净。
    """


def _owner_unknown(name: str, dir_name: str, version: object, why: str) -> str:
    return (
        f"归档名 {name!r} 的目录 {dir_name!r} 里最新记录 v{version}.json {why}，"
        f"归属无法核对；拒绝写入/删除——`_dir` 的字符白名单是多对一映射，"
        f"归属未知时继续动盘就可能覆盖另一条归档。请先修复或移走该记录再重试"
    )


def append_jsonl(path: Path, obj: Any) -> None:
    """append-only 追加一行 JSON（单行写入不撕裂，供 telemetry/error_knowledge 复用）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(obj, ensure_ascii=False, default=str)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def read_jsonl_bounded(path: Path, limit: int) -> list[dict[str, Any]]:
    """读 JSONL，最多返回**最后** `limit` 行（有界内存）；坏行/非对象行跳过。"""
    if limit <= 0 or not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for raw in lines[-limit:]:
        raw = raw.strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


class GraphStore:
    """按名字归档 Graph 版本的 JSON 文件存储。

    目录结构：`{root}/{name}/v{version}.json`，文件内容：
    `{"name":..., "version":..., "saved_at":..., "note":..., "writer":..., "graph": {...}}`。

    v0.9.0 跨进程安全：版本号计算 + 写入在 `FileLock`（`{name}/.lock`）内完成，
    文件本体原子替换；`save(expect_version=...)` 提供乐观并发检测（冲突落审计日志并抛
    `WriteConflictError`）。
    """

    def __init__(self, root: str | Path = DEFAULT_STORE_ROOT, lock_timeout: float = 10.0):
        self.root = Path(root)
        self.lock_timeout = float(lock_timeout)
        #: R10-02：tags.json 损坏毒化标志——置位后 set_tags 拒写，避免 RMW 抹掉全部标签
        self._tags_broken = False

    def dir_name(self, name: str) -> str:
        """归档目录名（校验后的形态）。公开给回执用：清洗必须**可见**（体验者 P0-2）。"""
        return normalize_archive_name(name)[0]

    #: 隔离区目录名。删除=移进去而非物理删——agent 面开删除能力的前提是"删错还能捞回来"，
    #: 也避开本文件 rollback 那族老问题（rmtree 失败被抹平后，正式目录撞进半死的备份目录）。
    TRASH_DIR = ".deleted"

    def capture_write_state(self, name: str) -> dict[str, Any]:
        """AF-851：落盘**前**抓「这个名字在 store 里的字节状态」，供失败回滚用。

        为什么要它：`approve_pending` 的「写盘＋装载」是一个事务——装载失败（协调锁抢不到、
        停旧核验不过、子进程立刻退出）时只回滚运行面**不叫回滚**：盘上多出来的版本会留在
        那里，API 重启后 watch 会把新旧两份一起装进运行池（2026-12-14 真机误播的现场形状）。
        修法不是另造备份系统，而是把 save 会碰的那几件记下来，失败时原样退回去：
        `{name}/v*.json` 的版本集合、`{name}.conf.json` 的字节、`tags.json` 里这一格。

        ⛔ 不做深拷贝式"整 tree 快照"：那些文件是同一份数据的两处投影，抓三样就够覆盖
        `save()` 的全部写面（版本文件 / 置信度种子 / 标签）。
        """
        safe = self._dir(name)
        conf = self.root / f"{safe.name}.conf.json"
        return {
            "name": name,
            "dir_name": safe.name,
            "dir_existed": safe.is_dir(),
            "versions": self.versions(name),
            "conf_bytes": conf.read_bytes() if conf.is_file() else None,
            "tags": self.get_tags(name),
        }

    def restore_write_state(self, name: str, state: Mapping[str, Any]) -> dict[str, Any]:
        """把 `save()` 造成的写入退回到 `capture_write_state` 那一刻（AF-851 回滚腿）。

        两种形状分开处理，⛔ 不一把 rmtree 了事：
        - **目录此前不存在**（新归档）：整目录移进隔离区（复用 `quarantine`，人工可捞回），
          `.conf.json` 若先前没有就一并挪进那个隔离目录；返回 `quarantined_as`。
        - **目录此前已存在**（同归档新版本）：只删多出来的那几份版本文件，`.conf.json` 还原
          成当时的字节。
        两种都还原 `tags.json` 里这一格（`set_tags` 空列表＝删除该格）。

        ⛔ 不删 `.lock`／不重建目录结构；失败原样抛给调用方（调用方必须如实报「未回滚」，
        而不是把"回滚失败"写成"已回滚"）。
        """
        safe = self._dir(name)
        removed: list[int] = []
        quarantined_as: str | None = None
        if not state.get("dir_existed"):
            if safe.is_dir():
                _src, quarantined_as = self.quarantine(name)
        else:
            keep = set(state.get("versions") or [])
            for path in sorted(safe.glob("v*.json")) if safe.is_dir() else []:
                try:
                    ver = int(path.stem[1:])
                except ValueError:
                    continue
                if ver not in keep:
                    path.unlink()
                    removed.append(ver)
        conf = self.root / f"{safe.name}.conf.json"
        conf_bytes = state.get("conf_bytes")
        if conf_bytes is None:
            if conf.is_file():
                if quarantined_as is not None:
                    # 与刚隔离的目录放一起，别在 store 根留半个新归档的残件
                    conf.rename(self.root / GraphStore.TRASH_DIR / quarantined_as / "conf.json")
                else:
                    conf.unlink()
        else:
            # AF-851：**按字节**写回（⛔ 不走 `atomic_write_text`：文本解码会把 CRLF 折成 LF，
            # 现场 dev 树 conf 就是 CRLF，退回来一折行就成了"看起来回滚了、字节却变了"）。
            # 仍走 atomic 的写法（随机 tmp + os.replace），只是不过文本层。
            import tempfile

            fd, tmp_path = tempfile.mkstemp(dir=str(conf.parent), suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(conf_bytes)
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
                os.replace(tmp_path, conf)
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
        self.set_tags(name, list(state.get("tags") or []))
        return {"removed_versions": removed, "quarantined_as": quarantined_as}

    def quarantine(self, name: str) -> tuple[str, str]:
        """把某归档整体移入隔离区，返回 (原目录名, 隔离后目录名)。不存在抛 FileNotFoundError。"""
        src = self._dir(name)
        if not src.is_dir():
            raise FileNotFoundError(f"未找到归档 {name!r} 的目录")
        trash = self.root / GraphStore.TRASH_DIR
        trash.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        dst = trash / f"{src.name}--{stamp}"
        # 语义是"把整个现场挪走保留可恢复性"，正是本门自己举的那例；助手写文本内容，
        # 这里搬的是目录树，不适用。多行说明在此，豁免标记必须紧邻站点（门只往站点 ±2 行找）。
        # fixed-tmp: exempt(目录搬家非原子写：目标名带微秒戳唯一，无固定 tmp 截断风险)
        src.rename(dst)
        return src.name, dst.name

    def list_quarantined(self) -> list[str]:
        """隔离区清单（审计与人工恢复都要看得见，⛔ 不能把删除做成第二个黑箱）。"""
        trash = self.root / GraphStore.TRASH_DIR
        if not trash.is_dir():
            return []
        return sorted(p.name for p in trash.iterdir() if p.is_dir())

    def _dir(self, name: str) -> Path:
        safe, _changed = normalize_archive_name(name)
        return self.root / safe

    def _dir_owner(self, name: str) -> str | None:
        """该归档目录**最新**记录里的 `name`；目录不存在或**没有任何版本记录**时 None。

        None 只表示一种事实：「目录里没有版本记录」——没有主人可核对，也没有主人的东西可覆盖。
        有记录却读不出归属**不再返回 None**，改抛 `ArchiveOwnerUnknown`（F12：归属未知不等于
        归属无约束）。仍然不回退到更早的可读记录去"编造"一个主人，那种误报会让写检查假红。
        """
        directory = self._dir(name)
        if not directory.is_dir():
            return None
        target = self.latest(name)
        if target is None:
            return None
        try:
            record = json.loads((directory / f"v{target}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ArchiveOwnerUnknown(
                _owner_unknown(name, directory.name, target, "读不出/不可解析")
            ) from exc
        owner = record.get("name") if isinstance(record, dict) else None
        if isinstance(owner, str) and owner:
            return owner
        raise ArchiveOwnerUnknown(
            _owner_unknown(name, directory.name, target, "没有可用的 name 字段")
        )

    def _record_owner(self, name: str) -> str:
        """该归档最新记录里的 `owner`（归档归属主体）；无记录或无字段时空串。

        R20-01：与 af_service._existing_owner 同型，但在 store 层供 import_bundle
        overwrite 校验用，避免服务层重复遍历 bundle entries。
        """
        latest = self.latest(name)
        if latest is None:
            return ""
        try:
            record = self.load_record(name, latest)
        except (OSError, ValueError):
            return ""
        if not isinstance(record, dict):
            return ""
        if str(record.get("name", "")) != name:
            return ""  # 目录里混了别人的记录，不归当前 name 管（assert_deletable 会拦）
        owner = record.get("owner")
        return owner if isinstance(owner, str) else ""

    def _assert_name_owns_dir(self, name: str) -> None:
        """写入前的归属核对：目录里最新记录若属于另一个名字，就是别名撞车，拒绝继续写。

        只读**最新那一条**记录（一次 `json.loads`），不扫全目录——按版本数线性放大读是另一条账
        （第五轮审计判的正是"只增不减"那一族）。别名一旦出现，最新记录必然带着上一个主人的名字。

        两条拒绝分开：撞车 ⇒ `ArchiveNameConflict`；有记录但归属读不出 ⇒ `_dir_owner` 直接抛
        `ArchiveOwnerUnknown`（F12——这条不再走到"放行"那一支）。
        """
        owner = self._dir_owner(name)
        if owner is not None and owner != name:
            raise ArchiveNameConflict(_alias_conflict(name, owner, self._dir(name).name))

    def assert_deletable(self, name: str) -> None:
        """删除前的归属核对：目录里**每一条**记录都得属于这个名字。

        比写入那条严格（写入只看最新一条）：删除是不可逆的，而 `DELETE /api/automations/{name}`
        与 `overwrite` 导入会 `rmtree`/逐条 unlink 整个目录——只要目录里混进过别人的版本记录，
        删下去就是连带销毁另一条归档。

        F12 边缘实例：坏记录旧形状是 `continue`（"由加载路径各自处置"）。在删除这一侧那个默认值
        正好反了——读不出归属的那条**可能正是别人的归档**，跳过它等于"看不见就当不存在"。
        归属读不出 ⇒ 抛 `ArchiveOwnerUnknown`，不放行删除。
        """
        directory = self._dir(name)
        if not directory.is_dir():
            return
        for path in sorted(directory.glob("v*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ArchiveOwnerUnknown(
                    f"归档目录 {directory.name!r} 里的 {path.name} 读不出归属，"
                    f"拒绝按 {name!r} 删除（删除不可逆，归属未知的那条可能正是别人的归档）"
                ) from exc
            owner = record.get("name") if isinstance(record, dict) else None
            if isinstance(owner, str) and owner != name:
                raise ArchiveNameConflict(
                    f"归档目录 {directory.name!r} 里混有 {owner!r} 的版本记录，"
                    f"拒绝按 {name!r} 删除（删除不可逆，会连带销毁对方整条归档）"
                )
            if not isinstance(owner, str):
                raise ArchiveOwnerUnknown(
                    f"归档目录 {directory.name!r} 里的 {path.name} 没有可用的 name 字段，"
                    f"无法确认它属于 {name!r}，拒绝删除"
                )

    @property
    def conflicts_path(self) -> Path:
        """跨进程共享的 write_conflict JSONL 日志。"""
        return self.root / "write_conflicts.jsonl"

    def versions(self, name: str) -> list[int]:
        """列出某名字已保存的版本号（升序）。"""
        directory = self._dir(name)
        if not directory.is_dir():
            return []
        out: list[int] = []
        for path in directory.glob("v*.json"):
            try:
                out.append(int(path.stem[1:]))
            except ValueError:
                continue
        return sorted(out)

    def latest(self, name: str) -> int | None:
        versions = self.versions(name)
        return versions[-1] if versions else None

    def save(
        self,
        graph: Graph,
        name: str,
        note: str = "",
        tags: list[str] | None = None,
        expect_version: int | None = None,
        owner: str = "",
    ) -> int:
        """保存一个 Graph 版本，返回新版本号（自增）。

        `tags` 非空时一并写入该名字的标签元数据（v0.6.0）。
        `expect_version` 非空时校验当前最新版本（乐观锁，v0.9.0）：
        不匹配 → 写入 `write_conflicts.jsonl` 审计并抛 `WriteConflictError`。
        `owner`（v1.3.0）：**归档归属**——创建/持有该版本的主体（多 agent 接入后用于
        所有权隔离）。与 `writer`（落盘进程 id）不同，这是「谁建的」。
        """
        self._assert_name_owns_dir(name)
        directory = self._dir(name)
        directory.mkdir(parents=True, exist_ok=True)
        with FileLock(directory / ".lock", timeout=self.lock_timeout):
            latest = self.latest(name)
            if expect_version is not None and latest != expect_version:
                record_conflict(
                    self.conflicts_path,
                    name=name,
                    expected=expect_version,
                    actual=latest,
                    writer=owner_id(),
                    note="save(expect_version) 版本冲突",
                )
                raise WriteConflictError(
                    f"{name!r} 版本冲突：期望 v{expect_version}，实际最新 v{latest}"
                    f"（冲突已记入 {self.conflicts_path.name}）"
                )
            version = (latest or 0) + 1
            record = {
                "name": name,
                "version": version,
                "saved_at": _utc_now_iso(),
                "note": note,
                "writer": owner_id(),
                "owner": owner,  # v1.3.0 归档归属（谁建的）
                "graph": _graph_raw(graph),
            }
            atomic_write_text(
                directory / f"v{version}.json",
                json.dumps(record, ensure_ascii=False, indent=2),
            )
        if tags is not None:
            self.set_tags(name, tags)
        return version

    def resave_raw(self, name: str, mutate: Any) -> int:
        """加载最新记录、就地改 `graph` 子字典、以新版本落盘（"只翻一个旗子"的写）。

        为什么在 store 层而不是调用方：`.lock` 的纪律、版本号与原子写必须和写盘在同一处。
        调用方手抄这一段（旧形状在 `af_api._resave_graph_raw`）会同时丢掉锁与随机 tmp 名——
        两条并发启停算出同一个 `v{N}`、写同一个固定名 `v{N}.tmp`，最后一次 `os.replace`
        装上的就是被交错过的半截 JSON，而它带着合法的名字躺在目录里等着当最新记录读。
        """
        directory = self._dir(name)
        directory.mkdir(parents=True, exist_ok=True)
        with FileLock(directory / ".lock", timeout=self.lock_timeout):
            rec = self.load_record(name)
            # 别名核对在锁内、且**复用刚读出来的那条记录**——resave_raw 本来就要 load_record，
            # 归属检查这里一分钱 IO 都不多花（save 那侧才需要额外读）。
            owner = rec.get("name")
            if isinstance(owner, str) and owner != name:
                raise ArchiveNameConflict(_alias_conflict(name, owner, directory.name))
            if not isinstance(owner, str):
                # F12 同形态：这一支复用已读记录、不额外读盘，但"读不出归属"绝不能等于"无约束"——
                # 它紧接着要落一条新版本，别名共享目录时那就是覆盖别人的归档。
                raise ArchiveOwnerUnknown(
                    _owner_unknown(name, directory.name, rec.get("version"), "（锁内复用）没有可用的 name 字段")
                )
            mutate(rec.setdefault("graph", {}))
            version = (self.latest(name) or 0) + 1
            rec["version"] = version
            rec["saved_at"] = _utc_now_iso()
            atomic_write_text(
                directory / f"v{version}.json",
                json.dumps(rec, ensure_ascii=False, indent=2),
            )
        return version

    def load_record(self, name: str, version: int | None = None) -> dict[str, Any]:
        """读取某版本记录（缺省取最新）；不存在抛 FileNotFoundError。"""
        target = version if version is not None else self.latest(name)
        if target is None:
            raise FileNotFoundError(f"未找到 {name!r} 的任何版本")
        path = self._dir(name) / f"v{target}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def load(self, name: str, version: int | None = None) -> Graph:
        """读取某版本并重建 Graph。"""
        return load_graph(self.load_record(name, version)["graph"])

    def history(self) -> list[dict[str, Any]]:
        """全部归档记录索引（不含 graph 体），按保存时间升序。"""
        out: list[dict[str, Any]] = []
        if not self.root.is_dir():
            return out
        for path in sorted(self.root.glob("*/v*.json")):
            # 防御（§1.133 幽灵归档）：operator 把手工备份放在 store 根（点目录，如
            # `.qa_r4_backup_20261103/v1.json`）会被 `*/v*.json` 命中，列表报出幽灵条目
            # （`unavailable`＋导出空壳）。归档目录名恒不含前导点 ⇒ 跳过点目录派生的条目，
            # 正规归档与 `.deleted/<name>--<ts>/`（首层名不以点开头）不受影响。
            if path.parent.name.startswith("."):
                continue
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                continue
            out.append(
                {
                    "name": record.get("name", path.parent.name),
                    "version": record.get("version"),
                    "saved_at": record.get("saved_at", ""),
                    "note": record.get("note", ""),
                    "owner": record.get("owner", ""),  # v1.3.0 归档归属（所有权隔离/列表展示用）
                }
            )
        return out

    # ── 标签元数据（v0.6.0）────────────────────────────────────────────
    def _tags_path(self) -> Path:
        return self.root / "tags.json"

    def _read_tags(self) -> dict[str, list[str]]:
        # 文件不存在是正常情况（第一次 set_tags 前），不置毒化标志
        if not self._tags_path().is_file():
            self._tags_broken = False
            return {}
        try:
            data = json.loads(self._tags_path().read_text(encoding="utf-8")) or {}
        except (OSError, ValueError) as exc:
            # R10-02：文件存在但损坏时不能静默返回空——set_tags 拿到空会抹掉全部标签。
            # 置毒化标志，写路径拒写（fail-closed），直到文件被修复或隔离。
            logger.error("TAGS_LOAD_FAILED path=%s err=%s —— 标签写入已拒写，避免 RMW 抹掉全部标签",
                         self._tags_path(), exc)
            self._tags_broken = True
            return {}
        if not isinstance(data, dict):
            logger.error("TAGS_BAD_SHAPE path=%s type=%s —— 拒写", self._tags_path(), type(data).__name__)
            self._tags_broken = True
            return {}
        self._tags_broken = False  # 读成功即清除毒化标志
        return data

    def _write_tags(self, data: dict[str, list[str]]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        # v0.9.0：read-modify-write 是跨进程竞态窗口，整段拿锁 + 原子替换
        with FileLock(self.root / "tags.lock", timeout=self.lock_timeout):
            atomic_write_text(
                self._tags_path(),
                json.dumps(data, ensure_ascii=False, indent=2),
            )

    def set_tags(self, name: str, tags: list[str]) -> None:
        """设置某归档名字的标签（覆盖式）；空列表 = 清空。

        v0.9.0：read-modify-write 整体在锁内完成（读在锁外会有丢失更新竞态）。
        R10-02：tags.json 损坏时拒写——否则读空→写回会抹掉全部标签。
        """
        clean = sorted({str(t).strip() for t in (tags or []) if str(t).strip()})
        if self._tags_broken:
            raise ValueError("tags.json 已损坏，拒绝写入以保护已有标签；请修复或隔离该文件后重试")
        with FileLock(self.root / "tags.lock", timeout=self.lock_timeout):
            data = self._read_tags()
            if self._tags_broken:
                raise ValueError("tags.json 已损坏，拒绝写入以保护已有标签")
            if clean:
                data[name] = clean
            else:
                data.pop(name, None)
            atomic_write_text(
                self._tags_path(), json.dumps(data, ensure_ascii=False, indent=2)
            )

    def get_tags(self, name: str) -> list[str]:
        return list(self._read_tags().get(name, []))

    def all_tags(self) -> dict[str, list[str]]:
        return self._read_tags()

    # ── 已归档名字（v0.7.0）────────────────────────────────────────────
    def names(self) -> list[str]:
        """全部已归档名字（去重、保持出现顺序）。"""
        seen: list[str] = []
        for record in self.history():
            name = str(record.get("name", ""))
            if name and name not in seen:
                seen.append(name)
        return seen

    # ── 模板导出与备份恢复（v0.7.0）────────────────────────────────────
    def export_bundle(self) -> dict[str, Any]:
        """导出整个 store 为可携带 bundle（含 tags，v0.6.0 依赖）。

        bundle 形态（自描述 JSON）：
            {"format":"autoforge-bundle","version":1,"exported_at":...,"checksum":<sha256>,
             "entries":[{"name","tags","versions":[{"version","saved_at","note","graph"}]}, ...],
             "confs":[{"name","payload"}, ...]}
        `checksum` 为对 entries/confs 的规范化 JSON 做 SHA256（不含 checksum 字段本身），
        导入时复算并比对，可侦测传输/存储损坏。
        """
        entries: list[dict[str, Any]] = []
        for name in self.names():
            versions: list[dict[str, Any]] = []
            for v in self.versions(name):
                rec = self.load_record(name, v)
                versions.append(
                    {
                        "version": rec["version"],
                        "saved_at": rec.get("saved_at", ""),
                        "note": rec.get("note", ""),
                        "owner": rec.get("owner", ""),  # R20-01: 导出携带归档归属，备份恢复后隔离不失效
                        "graph": rec["graph"],
                    }
                )
            entries.append({"name": name, "tags": self.get_tags(name), "versions": versions})
        confs: list[dict[str, Any]] = []
        # AF70：conf 存在但读不出/解析失败的归档显式登记到 missing_confs。原来静默
        # `continue` ⇒ bundle 少这份 conf，而 checksum 按"导出时现状"计算，侦测不到；
        # 导入报告三条全成，a2 的 conf 却没了。现在导入侧据此报错，不再报假"全成"。
        missing_confs: list[str] = []
        for name in self.names():
            conf_path = self.root / f"{self._dir(name).name}.conf.json"
            try:
                payload = json.loads(conf_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue  # 该归档从未写过置信度快照——合法空缺，不是缺陷
            except (OSError, ValueError) as exc:
                logger.error("CONF_BACKUP_READ_FAILED path=%s err=%s —— 登记进 bundle.missing_confs",
                             conf_path, exc)
                missing_confs.append(name)
                continue
            confs.append({"name": name, "payload": payload})
        bundle: dict[str, Any] = {
            "format": "autoforge-bundle",
            "version": 1,
            "exported_at": _utc_now_iso(),
            "entries": entries,
            "confs": confs,
            "missing_confs": missing_confs,  # AF70：导出时就缺快照的归档，随 bundle 一起走
        }
        bundle["checksum"] = _bundle_checksum(bundle)
        return bundle

    def save_version_raw(
        self,
        name: str,
        graph_dict: Mapping[str, Any],
        version: int,
        saved_at: str,
        note: str,
        owner: str = "",
    ) -> int:
        """直接写入某版本记录（不经 Graph round-trip，保证 raw 级一致）。

        P1-18 修复：写入在 FileLock 内完成，防止并发写同一归档时版本号冲突。
        R20-01 修复：加 `owner` 形参并落盘——导入通道不再清零归档归属。
        """
        self._assert_name_owns_dir(name)
        directory = self._dir(name)
        directory.mkdir(parents=True, exist_ok=True)
        record = {
            "name": name,
            "version": version,
            "saved_at": saved_at,
            "note": note,
            "writer": owner_id(),
            "owner": owner,  # R20-01: 归档归属（导入通道与 save() 对称）
            "graph": dict(graph_dict),
        }
        with FileLock(directory / ".lock", timeout=self.lock_timeout):
            atomic_write_text(
                directory / f"v{version}.json", json.dumps(record, ensure_ascii=False, indent=2)
            )
        return version

    def save_conf_raw(self, name: str, payload: Mapping[str, Any]) -> Path:
        """直接写入置信度快照 payload（不经 ConfidenceStore round-trip）。

        conf 文件名同样过 `_dir()`，所以别名会写进同一个 `.conf.json`——这里也必须先核对归属。
        """
        self._assert_name_owns_dir(name)
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / f"{self._dir(name).name}.conf.json"
        atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))
        return path

    def _delete_archive(self, name: str) -> None:
        """彻底删除某归档名（版本目录 + 置信度文件 + 标签侧车），供 overwrite 导入。

        标签那半必须**整段在 `tags.lock` 内**读-改-写：读在锁外等于用一份可能过期的
        全量字典覆盖别人刚写进去的标签（`set_tags` 已经这样收口，见它的 docstring）。
        这里不套 `self._write_tags()`——它自己会再拿一次同一把锁，而 `FileLock` 不做
        重入引用计数，嵌套会由内层 `release()` 把外层的锁放开。
        """
        self.assert_deletable(name)
        directory = self._dir(name)
        if directory.is_dir():
            for p in directory.glob("v*.json"):
                p.unlink()
            try:
                directory.rmdir()
            except OSError:
                pass
        conf_path = self.root / f"{directory.name}.conf.json"
        if conf_path.exists():
            conf_path.unlink()
        with FileLock(self.root / "tags.lock", timeout=self.lock_timeout):
            data = self._read_tags()
            if name in data:
                data.pop(name, None)
                atomic_write_text(
                    self._tags_path(), json.dumps(data, ensure_ascii=False, indent=2)
                )

    # ── overwrite 导入的可回滚让位（新增审计 BUG-11）────────────────────
    def _stash_archive(self, name: str) -> Path | None:
        """把旧归档（版本目录 + conf 边车）改名让位，返回备份目录；无归档返回 None。

        `overwrite` 导入用它替代「先 `_delete_archive()` 再写」：删除不可逆，一旦
        后续写新版本失败，旧归档就永久没了。改成 rename 让位后，失败可原样回滚。
        调用前必须已通过 `assert_deletable()`（归属核对不能因为换实现而丢）。

        让位前那次"先清掉上一轮残留"是全模块**唯一**的备份回收触发点，而且只对同名、只有下次
        overwrite 才会走到——它一旦删失败，旧做法是让 rename 去撞一柄伪装的 `FileExistsError`
        （见 `BackupNotReclaimed`）。现在改成：清不干净就在碰正式区之前抛具名异常。
        """
        directory = self._dir(name)
        conf_path = self.root / f"{directory.name}.conf.json"
        if not directory.is_dir() and not conf_path.exists():
            return None
        backup = self.root / f"{directory.name}{BACKUP_DIR_SUFFIX}"
        if backup.exists():  # 上一轮未清理干净的残留，先清掉再让位
            reclaimed, residual, errors = _purge_tree(backup)
            if not reclaimed:
                raise BackupNotReclaimed(
                    f"overwrite 导入前清不掉上一轮遗留的备份目录 {backup}"
                    f"（盘上仍残留 {residual} 个文件，失败站点 {len(errors)} 处：{_detail(errors)}）；"
                    f"拒绝让位——正式目录 {directory} 尚未被改动，请先释放对备份目录里文件的占用"
                    f"（关闭占用进程/修权限）或人工移走它，再重试导入"
                )
        backup.mkdir(parents=True, exist_ok=True)
        moved = False
        if directory.is_dir():
            # fixed-tmp: exempt(overwrite 回滚用的归档「让位」，不是 tmp→正名的原子替换：目标名每次唯一且残留先清，崩溃只留可识别的备份目录，不会把正名写成半截)
            directory.rename(backup / "versions")
            moved = True
        if conf_path.exists():
            conf_path.rename(backup / "conf.json")
            moved = True
        if not moved:
            reclaimed, residual, errors = _purge_tree(backup)
            if not reclaimed:
                logger.warning(
                    "overwrite 让位没搬动任何东西，回收刚建的备份目录又失败：%s（残留 %d 个文件，站点 %d 处：%s）"
                    "——正式归档未被改动，但这个空壳会挡住下一次同名 overwrite 的让位",
                    backup, residual, len(errors), _detail(errors),
                )
            return None
        return backup

    def _unstash_archive(self, name: str, backup: Path | None) -> None:
        """写新失败：把备份改回原名，旧归档回到原位。"""
        if backup is None or not backup.is_dir():
            return
        directory = self._dir(name)
        conf_path = self.root / f"{directory.name}.conf.json"
        try:
            if (backup / "versions").is_dir():
                if directory.exists():
                    reclaimed, residual, errors = _purge_tree(directory)
                    if not reclaimed:
                        # 半截的新写入目录挡着，rename 回正名必然撞车；此时**不搬**，让备份整份留在原地可捞
                        logger.error(
                            "overwrite 导入失败后回滚受阻：写入中的目录 %s 清不掉"
                            "（残留 %d 个文件，站点 %d 处：%s），未做 rename——"
                            "旧归档仍完整保留在备份 %s，请按日志处理后重试",
                            directory, residual, len(errors), _detail(errors), backup,
                        )
                        return
                # fixed-tmp: exempt(回滚让位的逆操作，把备份改回正名；理由同 _stash_archive)
                (backup / "versions").rename(directory)
            if (backup / "conf.json").is_file():
                if conf_path.exists():
                    conf_path.unlink()
                (backup / "conf.json").rename(conf_path)
        except OSError:
            # 恢复失败必须留痕：备份目录还在，可人工捞回
            logger.error(
                "overwrite 导入失败后恢复旧归档出错，备份仍保留在 %s：%s", backup, name, exc_info=True
            )
            return
        reclaimed, residual, errors = _purge_tree(backup)
        if not reclaimed:
            logger.warning(
                "overwrite 导入已回滚、旧归档回到正式区，但备份目录没能回收：%s（残留 %d 个文件，"
                "站点 %d 处：%s）——盘上多出一份旧归档副本，读侧看不见它，下一次同名 overwrite 会再试一次回收",
                backup, residual, len(errors), _detail(errors),
            )

    def _drop_stash(self, backup: Path | None) -> dict[str, Any] | None:
        """写新成功：丢弃备份（此时旧归档已不再需要）。

        删不干净不再抹平：返回残留明细由 `import_bundle` 如实带进报告（导入本身确实做成了，
        这一格说的是"旧归档副本还躺在盘上"，两者是两件事，不合并进 `ok`）。
        """
        if backup is None or not backup.exists():
            return None
        reclaimed, residual, errors = _purge_tree(backup)
        if reclaimed:
            return None
        logger.warning(
            "overwrite 导入已落新归档，但旧归档的备份没能回收：%s（残留 %d 个文件，站点 %d 处：%s）"
            "——读侧看不见这份副本，下一次同名 overwrite 会再试一次回收",
            backup, residual, len(errors), _detail(errors),
        )
        return {
            "path": str(backup),
            "residual_files": residual,
            "errors": errors[:BACKUP_ERROR_DETAIL_MAX],
            "errors_total": len(errors),
        }

    def _unique_name(self, base: str) -> str:
        """为 rename 策略找一个未占用名字：`base_import` / `base_import2` …"""
        candidate = f"{base}_import"
        i = 1
        while self.versions(candidate):
            i += 1
            candidate = f"{base}_import{i}"
        return candidate

    def import_bundle(
        self,
        bundle: Mapping[str, Any],
        strategy: str = "skip",
        owner: str = "",
    ) -> dict[str, Any]:
        """导入 bundle（v0.7.0）。

        - 校验 `format == autoforge-bundle` 与 `checksum`（损坏即拒）；
        - 每个版本导入前经 IR Schema 校验（不通过的版本记入 errors，不落地）；
        - 冲突策略（目标 store 已存在同名归档时）：
            `skip`      ：跳过该归档（默认，最安全）；
            `overwrite` ：先删除已存在归档，再导入（版本号重置为原 v1…）；
            `rename`    ：导入到 `name_import` / `name_import2` … 新名字。
        - `owner`（R20-01）：导入操作者的归属主体。overwrite 时若现有归档归属
          与 `owner` 不同则拒绝（与 save_graph 的所有权隔离对称）；导入后新记录
          的 owner 字段写此值。
        返回报告：{imported, skipped, renamed, errors, residual_backups}。
        `residual_backups` 只有一格要说清：overwrite 的让位备份在写完新版本后应当被回收，
        回收失败**不影响**"新归档已落盘"这个事实，所以它不进 `errors`（那条会被读成"这个条目
        没导入成功"），也不动 `ok`；它单独占一格，因为盘上确实留着一份读侧看不见的旧归档副本。
        """
        if not isinstance(bundle, dict) or bundle.get("format") != "autoforge-bundle":
            raise ValueError("不是合法的 AutoForge bundle（缺少 format=autoforge-bundle）")
        expected = bundle.get("checksum")
        if expected and _bundle_checksum(bundle) != str(expected):
            raise ValueError("bundle 校验和不匹配（可能已损坏）")
        if strategy not in ("skip", "overwrite", "rename"):
            raise ValueError(f"未知冲突策略：{strategy!r}（skip/overwrite/rename）")

        report: dict[str, Any] = {
            "ok": True,
            "imported": [],
            "skipped": [],
            "renamed": {},
            "errors": [],
            "residual_backups": [],
        }
        for entry in bundle.get("entries", []):
            name = str(entry.get("name", ""))
            if not name:
                report["errors"].append({"name": name, "error": "bundle 条目缺少 name"})
                continue
            target = name
            if self.versions(name):
                if strategy == "skip":
                    report["skipped"].append(name)
                    continue
                elif strategy == "rename":
                    target = self._unique_name(name)
                    report["renamed"][name] = target
                # overwrite：P1-17 修复——先校验全部版本，通过后再删除旧归档
            # P1-17：先校验所有版本，非法版本跳过，合法版本仍写入
            validated = []
            entry_has_error = False
            for ver in entry.get("versions", []):
                graph_dict = ver.get("graph")
                try:
                    _validate_graph_dict(graph_dict)
                    validated.append((ver, graph_dict))
                except IRValidationError as exc:
                    report["errors"].append(
                        {"name": target, "version": ver.get("version"), "error": str(exc)}
                    )
                    entry_has_error = True
            # F-11（第三轮稳定性审计）：部分版本校验失败时，下面那道让位守卫因
            # `not entry_has_error` 不成立而跳过 stash，可合法版本照写不误——于是盘上新旧混档、
            # `latest()` 指回旧版本，而这条归档还被无条件记进 `imported`。
            # overwrite 的语义是"整档换掉或整档不动"，所以这里按整条归档判，一个版本都不写。
            if entry_has_error and strategy == "overwrite":
                failed = len(entry.get("versions", [])) - len(validated)
                report["errors"].append({
                    "name": target,
                    "error": (
                        f"overwrite 要求整档一致：{failed} 个版本校验未过，整条归档跳过，"
                        "正式目录与旧版本一个字节都没动（明细见同名的逐条错误）"
                    ),
                })
                continue
            # overwrite 策略：全部版本校验通过后才动旧归档，且**改名让位而非删除**——
            # 写新版本中途失败时旧归档可原样回滚，不留下不可逆的空洞
            # （新增审计 BUG-11；P1-17 的「先校验后删」只挡住了校验失败那一半）。
            # R20-01：所有权隔离——导入操作者不能覆盖他人归档（与 save_graph 对称）。
            stash: Path | None = None
            if self.versions(name) and strategy == "overwrite" and not entry_has_error:
                if owner:
                    prev = self._record_owner(name)
                    if prev and prev != owner:
                        report["errors"].append({
                            "name": name,
                            "error": f"归档 {name!r} 归属 {prev!r}，当前主体 {owner!r} 无权覆盖（所有权隔离）",
                        })
                        continue
                self.assert_deletable(name)  # 别名核对不能因为换实现而丢
                stash = self._stash_archive(name)
            try:
                # 合法版本仍然写入（非法版本已被跳过）
                for ver, graph_dict in validated:
                    self.save_version_raw(
                        target,
                        graph_dict,
                        int(ver.get("version", 1)),
                        ver.get("saved_at", ""),
                        ver.get("note", ""),
                        owner=owner,  # R20-01: 导入记录携带归属
                    )
                if entry.get("tags"):
                    self.set_tags(target, list(entry["tags"]))
            except Exception:
                self._unstash_archive(name, stash)
                raise
            dropped = self._drop_stash(stash)
            if dropped is not None:
                report["residual_backups"].append({"name": target, **dropped})
            report["imported"].append(target)

        # 置信度快照：跟随 rename 映射到新名字；skip 的归档不恢复其 conf
        renamed = report["renamed"]
        skipped = set(report["skipped"])
        for conf in bundle.get("confs", []):
            cname = str(conf.get("name", ""))
            if not cname:
                continue
            target = renamed.get(cname, cname)
            if cname in skipped:
                continue
            if target != cname and not self.versions(target):
                continue
            self.save_conf_raw(target, conf.get("payload", {}))
        # AF70：导出时就没带上 conf 的归档，导入侧不许装没事发生——报进 errors，
        # 让"导入全成"的报告带上这条窟窿（否则用户以为 conf 跟着归档一起恢复了）。
        for cname in bundle.get("missing_confs", []):
            report["errors"].append({
                "name": cname,
                "error": (
                    "导出时该归档的置信度快照读不出来，本 bundle 未携带这份 conf；"
                    "导入不会凭空补写——请到导出端修复该归档的 .conf.json 后重新导出"
                ),
            })
        # P1-17 修复：ok 由 errors 驱动（有错误即 ok=False，之前永为 True）
        report["ok"] = not report["errors"]
        return report

    # ── 置信度持久化（G4 ConfidenceStore）──────────────────────────────
    def save_conf(self, store: ConfidenceStore, name: str, note: str = "") -> Path:
        """把 ConfidenceStore 落盘到 `{root}/{name}.conf.json`。"""
        self._assert_name_owns_dir(name)
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / f"{self._dir(name).name}.conf.json"
        payload = {"name": name, "saved_at": _utc_now_iso(), "note": note, "conf": dump_confidence(store)}
        atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))
        return path

    def load_conf(self, name: str) -> ConfidenceStore:
        path = self.root / f"{self._dir(name).name}.conf.json"
        # R14-02：文件损坏/权限错误包成 ValueError，语义是"快照不可用"。但"快照还没写过"是
        # 另一种状态——`af_service._conf_of` 与 metrics 聚合都只兜 FileNotFoundError 并据此降级；
        # 把它一起包进 ValueError 等于把"首次运行"读成 500（NAS 现场即此）。
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or "conf" not in payload:
                raise ValueError(f"置信度快照格式错误 {path}: 缺少 conf 字段")
            # AF71b：这两行原来在 try 之外——load_confidence 遇到 values 里混了档位词
            # （'high'/'medium'/'low'）时 float() 直接炸成
            # `could not convert string to float: 'high'`，连"读哪份快照、哪个文件"都没有。
            # 现在收进同一道 R14-02 包装，报错带路径。
            return load_confidence(payload["conf"])
        except FileNotFoundError:
            raise
        except (OSError, ValueError) as exc:
            raise ValueError(f"置信度快照读取失败 {path}: {exc}") from exc


# ─────────────────────────────────────────────────────────────────────
# 置信度序列化
# ─────────────────────────────────────────────────────────────────────


def dump_confidence(store: ConfidenceStore) -> dict[str, Any]:
    """ConfidenceStore → 可 JSON 化 dict（samples 的 tuple 转 list）。"""
    return {
        "values": dict(store.values),
        "samples": {k: [[kind, value] for kind, value in v] for k, v in store.samples.items()},
    }


# AF71b：历史/手工 conf.json 的 values 可能写档位词（'high'/'medium'/'low'）而不是 0~1 浮点。
# 按三档自主阈值换算（high→auto 档下界 AUTO_MIN / medium→shadow 档下界 SHADOW_LOW / low→ask 档），
# 不再炸成 `could not convert string to float: 'high'`。真不可解析的值仍走原 float() 报错
# （由 load_conf 统一包成"置信度快照读取失败"，带路径）。
_BAND_STR_TO_FLOAT = {"high": AUTO_MIN, "medium": SHADOW_LOW, "low": 0.30}


def _conf_float(v: Any) -> float:
    if isinstance(v, (int, float)):
        return float(v)
    mapped = _BAND_STR_TO_FLOAT.get(str(v).strip().lower())
    if mapped is not None:
        return mapped
    return float(v)


def load_confidence(data: Mapping[str, Any]) -> ConfidenceStore:
    """dict → ConfidenceStore（samples 还原为 tuple）。"""
    values = {str(k): _conf_float(v) for k, v in (data.get("values") or {}).items()}
    samples: dict[str, list[tuple[str, float]]] = {}
    for key, items in (data.get("samples") or {}).items():
        samples[str(key)] = [(str(kind), _conf_float(value)) for kind, value in items]
    return ConfidenceStore(values=values, samples=samples)


# ─────────────────────────────────────────────────────────────────────
# 实例快照 / 可回放
# ─────────────────────────────────────────────────────────────────────


def instance_record(instance: Instance) -> dict[str, Any]:
    """实例的持久化形态（沿用 ctx.to_dict，保证可 JSON 化红线）。"""
    return instance.to_dict()


def restore_context(data: Mapping[str, Any]) -> InstanceContext:
    """从持久化形态还原 `InstanceContext`（用于审计回放/检查）。"""
    return InstanceContext(
        instance_id=str(data.get("instance_id", "")),
        automation_id=str(data.get("automation_id", "")),
        version=int(data.get("version", 1)),
        mode=str(data.get("mode", "single")),
        current_node=str(data.get("current_node", "")),
        state=str(data.get("state", "created")),
        snapshot=dict(data.get("snapshot") or {}),
        vars=dict(data.get("vars") or {}),
        context=dict(data.get("context") or {}),
        timers=list(data.get("timers") or []),
        created_at=str(data.get("created_at", "")),
        trace=list(data.get("trace") or []),
        trace_dropped=int(data.get("trace_dropped", 0)),
        segments=int(data.get("segments", 0)),
        steps=int(data.get("steps", 0)),
        cap_warned=bool(data.get("cap_warned", False)),
        owner=str(data.get("owner", "")),
        # AF-742（2026-11-08）：这两枚计数也必须往返——AF-739 只补了 `to_dict` 的 `actions`，
        # 恢复侧一直漏读 ⇒ 重启后 `actions` 归 0，`instance_no_action` 会把"重启前真发过动作"
        # 的实例误判成零动作。`failed_actions` 同批随行。
        actions=int(data.get("actions", 0)),
        failed_actions=int(data.get("failed_actions", 0)),
    )


# ─────────────────────────────────────────────────────────────────────
# 可寻址
# ─────────────────────────────────────────────────────────────────────


def find_node(graph: Graph, address: str) -> Node:
    """按 `automation_id:node_id` 寻址节点（也接受纯 `node_id` 的唯一匹配）。"""
    if ":" in address:
        automation_id, _, node_id = address.partition(":")
        automation = graph.get(automation_id)
        return automation.node(node_id)
    matches = [auto.node(address) for auto in graph if address in auto.nodes]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise KeyError(f"未找到节点：{address!r}")
    raise KeyError(f"节点 id {address!r} 在多条自动化中重复，请用 automation_id:node_id 寻址")


# ─────────────────────────────────────────────────────────────────────
# Graph diff
# ─────────────────────────────────────────────────────────────────────


@dataclass
class GraphDiff:
    """两份 Graph 的差异（节点/边/参数/元信息级）。"""

    added_automations: list[str] = field(default_factory=list)
    removed_automations: list[str] = field(default_factory=list)
    added_nodes: list[str] = field(default_factory=list)
    removed_nodes: list[str] = field(default_factory=list)
    changed_nodes: list[tuple[str, list[str]]] = field(default_factory=list)
    added_edges: list[str] = field(default_factory=list)
    removed_edges: list[str] = field(default_factory=list)
    meta_changes: list[tuple[str, str, Any, Any]] = field(default_factory=list)
    #: v1.3.0：节点 id 重命名（`(旧地址, 新地址)`）——靠签名兜底配对识别，
    #: 否则 Agent 重写 IR 改个 id 就会被误报成「删了旧的 + 加了新的」。
    renamed_nodes: list[tuple[str, str]] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not any(
            (
                self.added_automations,
                self.removed_automations,
                self.added_nodes,
                self.removed_nodes,
                self.changed_nodes,
                self.added_edges,
                self.removed_edges,
                self.meta_changes,
                self.renamed_nodes,
            )
        )

    def render(self) -> str:
        if self.empty:
            return "无差异"
        lines: list[str] = []
        for auto_id in self.added_automations:
            lines.append(f"+ 自动化 {auto_id}")
        for auto_id in self.removed_automations:
            lines.append(f"- 自动化 {auto_id}")
        for address in self.added_nodes:
            lines.append(f"+ 节点 {address}")
        for address in self.removed_nodes:
            lines.append(f"- 节点 {address}")
        for old_addr, new_addr in self.renamed_nodes:
            lines.append(f"≈ 节点 {old_addr} → {new_addr}（id 变更，按签名配对）")
        for address, fields in self.changed_nodes:
            lines.append(f"~ 节点 {address}：{', '.join(fields)}")
        for edge in self.added_edges:
            lines.append(f"+ 边 {edge}")
        for edge in self.removed_edges:
            lines.append(f"- 边 {edge}")
        for auto_id, field_, old, new in self.meta_changes:
            lines.append(f"~ {auto_id}.{field_}：{old!r} → {new!r}")
        return "\n".join(lines)


_META_FIELDS = ("mode", "version", "confidence", "snapshot", "persist", "meta")


def _node_fields(raw: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in raw.items() if k != "id"}


def _edge_key(edge: Any) -> tuple[str, str, str]:
    return (edge.from_, edge.to, edge.kind)


def _node_sig(node: Any) -> tuple[str, str, str]:
    """节点签名 —— **v1.3.0**：id 变了但其实是同一个节点时的兜底配对依据。

    痛点：AutoForge 的 node id（`a1` / `i1` / `d1`）是 **Agent 随手起的**。
    Agent 重写同一条自动化时把 `d1` 起成 `do1`，纯 id 比对就会报「删了 d1、加了 do1」——
    人审时看到一堆红绿，无法判断真实变更（参考前身 autoflow `flow_diff` 的做法）。

    签名 = `(kind, action|prompt|var, 主 entity_id)`。签名全空的节点（如纯 `pass`）
    不参与兜底，避免把两个不同用途的占位节点误配成对。
    """
    entities = sorted(node.target_entities()) if hasattr(node, "target_entities") else []
    if not entities and getattr(node, "trigger", None) is not None:
        entities = sorted(node.trigger.entity_ids())
    actionish = (
        str(getattr(node, "action", "") or "")
        or str(getattr(node, "prompt", "") or "")
        or str(getattr(node, "var", "") or "")
    )
    return (str(getattr(node, "kind", "")), actionish, entities[0] if entities else "")


def _pair_nodes(
    old_nodes: Mapping[str, Any],
    old_only: list[str],
    new_nodes: Mapping[str, Any],
    new_only: list[str],
) -> tuple[list[tuple[str, str]], set[str]]:
    """把「只在一边的节点」按签名配对，识别 **id 重命名**。

    返回 `(renames, taken)`：`renames` 为 `(旧 id, 新 id)`，`taken` 为已配对的新 id。

    **两轮，且都有防误配约束**：
    - 一轮：只配**非空签名**（`kind` + actionish + 主 entity_id 至少有一个非空）——
      这是主要场景（`d1` → `do1`），签名足够区分，可放心贪心；
    - 二轮：对剩余的按签名做 **1:1 配对**（含空签名如 `pass`）——
      **只有某签名在两侧各恰好剩 1 个时才配**，两个 `pass` 仍是 2:2，不会互配。
      这一轮让整条链路的边也能归一化（否则改名后 `d1→p1` 与 `do1→end1` 仍会被报成边增删）。
    """
    renames: list[tuple[str, str]] = []
    taken: set[str] = set()
    if not (old_only and new_only):
        return renames, taken

    def sig_new_map(ids: list[str]) -> dict[tuple[str, str, str], list[str]]:
        out: dict[tuple[str, str, str], list[str]] = {}
        for nid in ids:
            out.setdefault(_node_sig(new_nodes[nid]), []).append(nid)
        return out

    # 一轮：非空签名优先
    sig_new = sig_new_map(new_only)
    for oid in old_only:
        sig = _node_sig(old_nodes[oid])
        if not (sig[1] or sig[2]):
            continue
        for nid in sig_new.get(sig, ()):
            if nid in taken:
                continue
            renames.append((oid, nid))
            taken.add(nid)
            break

    # 二轮：剩余按签名 1:1 配对（含空签名）
    rest_old = [n for n in old_only if n not in {o for o, _ in renames}]
    rest_new = [n for n in new_only if n not in taken]
    sig_rest = sig_new_map(rest_new)
    for oid in rest_old:
        candidates = [n for n in sig_rest.get(_node_sig(old_nodes[oid]), ()) if n not in taken]
        if len(candidates) == 1:  # 仅 1:1 才配，防把同类节点互配
            renames.append((oid, candidates[0]))
            taken.add(candidates[0])

    return renames, taken


def diff_graphs(old: Graph, new: Graph) -> GraphDiff:
    """对比两份 Graph：节点/边/参数/元信息级差异。

    v1.3.0：当同一自动化内出现「只在一边的节点」时，先按 `_node_sig` 做**签名兜底配对**，
    把 id 重命名识别为 `renamed_nodes`（并据此归一化的边），而不是误报成删+加。
    """
    diff = GraphDiff()
    old_map = {a.id: a for a in old}
    new_map = {a.id: a for a in new}

    diff.added_automations = sorted(set(new_map) - set(old_map))
    diff.removed_automations = sorted(set(old_map) - set(new_map))

    for auto_id in sorted(set(old_map) & set(new_map)):
        old_auto, new_auto = old_map[auto_id], new_map[auto_id]

        for field_ in _META_FIELDS:
            old_value, new_value = getattr(old_auto, field_), getattr(new_auto, field_)
            if old_value != new_value:
                diff.meta_changes.append((auto_id, field_, old_value, new_value))

        old_nodes = {n.id: n for n in old_auto.nodes.values()}
        new_nodes = {n.id: n for n in new_auto.nodes.values()}

        # ── v1.3.0 签名兜底配对 ────────────────────────────────────────
        old_only = sorted(set(old_nodes) - set(new_nodes))
        new_only = sorted(set(new_nodes) - set(old_nodes))
        renames, taken = _pair_nodes(old_nodes, old_only, new_nodes, new_only)
        renamed_old = {o for o, _ in renames}
        diff.renamed_nodes.extend(
            (f"{auto_id}:{o}", f"{auto_id}:{n}") for o, n in renames
        )

        for node_id in sorted(set(new_only) - taken):
            diff.added_nodes.append(f"{auto_id}:{node_id}")
        for node_id in sorted(set(old_only) - renamed_old):
            diff.removed_nodes.append(f"{auto_id}:{node_id}")

        # 共用 id 的节点：按 id 比字段
        for node_id in sorted(set(old_nodes) & set(new_nodes)):
            _collect_node_change(diff, auto_id, node_id, old_nodes[node_id], new_nodes[node_id])
        # 重命名配上的节点：按新 id 比字段（id 差异已在 renamed_nodes 里体现）
        for oid, nid in renames:
            _collect_node_change(diff, auto_id, nid, old_nodes[oid], new_nodes[nid])

        # 边：把重命名映射施加上，避免整条边被误报成删+加
        id_map = {o: n for o, n in renames}

        def _map(nid: str) -> str:
            return id_map.get(nid, nid)

        old_edges = {(_map(e.from_), _map(e.to), e.kind) for e in old_auto.edges}
        new_edges = {_edge_key(e) for e in new_auto.edges}
        for from_, to, kind in sorted(new_edges - old_edges):
            diff.added_edges.append(f"{auto_id}:{from_}->{to}:{kind}")
        for from_, to, kind in sorted(old_edges - new_edges):
            diff.removed_edges.append(f"{auto_id}:{from_}->{to}:{kind}")

    return diff


def _collect_node_change(
    diff: GraphDiff, auto_id: str, address_id: str, old_node: Any, new_node: Any
) -> None:
    """比对同（或配对上的）节点的字段差异，追加到 `changed_nodes`。"""
    old_fields = _node_fields(old_node.raw)
    new_fields = _node_fields(new_node.raw)
    changed = sorted(
        key
        for key in set(old_fields) | set(new_fields)
        if old_fields.get(key) != new_fields.get(key) and key != "id"
    )
    if changed:
        diff.changed_nodes.append((f"{auto_id}:{address_id}", changed))

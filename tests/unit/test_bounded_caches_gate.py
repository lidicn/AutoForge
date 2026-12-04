"""有界缓存注册表门禁必须"能变红"（铁律 #8），红的必须是**下一个没登记的容器**，而不是已知那两个。

起因：第六轮审计 §三 把"新增有界缓存必须同时给 TTL 与硬上限，并在测试里断言纯写不读也被回收"
记成"约定 + 门禁可见"，可约定的两半里当时没有任何能判红的东西（只活在那份审计正文里）。
裁定 20261004 §一 3 判 B（注册表式）而非 C（统一基类）：天真静态口径首跑命中 76 个增长容器、
真正两条腿齐全的只有 2 个 ⇒ 硬扫"无界"只会得到一堆永久红加一张豁免表（而豁免表正是 §二之十九
扫掉的那族"第二份名单"）。所以本门不猜"有没有界"，只核对 `af_bounded_caches.py` 说没说实话。

五条判据各自单独可红（A 腿的名字不在模块里 / B 测试 id 不被收集 / C 新增容器没登记 /
D 固定键表的理由没写进代码、基线里的容器已消失 / E 死写容器），射程读不成退 2 不退 1。
反空洞：注册表为空、扫到 0 个容器、注册表读不出 ⇒ 一律 exit 2——"没有发现"不等于"没有问题"。

判据 F（裁定 20261011 §3 Q3 乙，本批新增，与 A–E 并列为第六条）核的是第三张表 `MONOTONIC_PERSISTENT_SETS`：那一档
**不给 TTL 与上限**，给的是落盘／重启恢复／坏档 fail-closed 三条腿——它按设计无界且不许淘汰。
`af_auth.py::TokenRegistry._revoked` 因此从基线冻结名单（114）移进这一档（113）。

判据 E（稳定性审计 §六 P1）是这一批新加的第五条：只写不读、又没登记裁剪的增长容器判红。
它与判据 C 的区别是 C 问"有没有登记"（基线里的 73 个全算登记过），E 问"有没有人读"
——`node_visits` 那一族正是躺在基线口径够不着的地方被删掉的。
"""
from __future__ import annotations

import importlib.util
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_bounded_caches.py"

# 一个真实存在于本仓的测试 id：判据 B 核对的是 pytest 的收集结果，不是文件里有没有那行字。
REAL_TEST_ID = "tests/unit/test_af_session_bounds.py::test_hard_cap_evicts_oldest_even_within_ttl"

DEMO_MODULE = '''
CAP = 100
TTL_S = 60.0


class Cache:

    def __init__(self):
        self._CACHE = {}

    def put(self, key, value):
        self._CACHE[key] = value

    def _trim(self):
        pass
'''

FIXED_KEY_MODULE = '''
class Counters:

    def __init__(self):
        self._stats = {"a": 0, "b": 0}

    def bump(self):
        self._stats["a"] += 1
'''

#: 「持久化单调集」档的表名（裁定 20261011 §3 Q3 乙）。写成字面量是故意的：门禁那边把名字改了，
#: 这里造的 fixture 就匹配不上、负控腿会立刻红——不让测试跟着脚本改名而一起漂走。
MONOTONIC_TABLE = "MONOTONIC_PERSISTENT_SETS"

#: 一个"无界＋持久化＋坏档拒绝"形状的合成样例：三条腿的名字都在模块里。
MONO_MODULE = DEMO_MODULE + '''

class Revoked:

    def __init__(self):
        self._revoked = set()
        self._revoked_poisoned = False

    def revoke(self, jti):
        self._revoked.add(jti)

    def is_revoked(self, jti):
        return jti in self._revoked

    def _persist_revoked(self):
        pass

    def _load_revoked_file(self):
        pass
'''


def _mono_entry(**over: str) -> str:
    row = {"module": "af_demo", "attr": "Revoked._revoked", "persist": "_persist_revoked",
           "reload": "_load_revoked_file", "poison": "_revoked_poisoned",
           "bound": "裁定 20261011-AF第六轮与第二期审计攒批十三问-裁定.md §3 Q3 乙",
           "why": "裁掉一条＝那一条可能重新被接受，是安全语义倒退"}
    row.update(over)
    return "    {" + ", ".join(f'"{k}": "{v}"' for k, v in row.items() if v != "") + "},\n"


def _mono_fixture(tmp_path, *, bounded: str = "", **over: str):
    """一个"该绿"的单调集 fixture：`Cache._CACHE` 走 BOUNDED_CACHES，`Revoked._revoked` 走单调集档。"""
    return _fixture(tmp_path, bounded=_entry() if bounded == "" else bounded,
                    demo=MONO_MODULE, monotonic=_mono_entry(**over))


def _gate():
    spec = importlib.util.spec_from_file_location("check_bounded_caches", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _registry(bounded: str, fixed: str = "") -> str:
    return f"BOUNDED_CACHES = [\n{bounded}\n]\nFIXED_KEY_CACHES = [\n{fixed}\n]\n"


def _entry(**over: str) -> str:
    row = {"module": "af_demo", "attr": "Cache._CACHE", "cap": "CAP", "ttl": "TTL_S",
           "trim": "_trim", "test": REAL_TEST_ID}
    row.update(over)
    return "    {" + ", ".join(f'"{k}": "{v}"' for k, v in row.items() if v != "") + "},\n"


def _fixture(tmp_path: pathlib.Path, *, bounded: str, fixed: str = "",
             demo: str = DEMO_MODULE, extra: dict[str, str] | None = None,
             monotonic: str | None = None) -> pathlib.Path:
    src = tmp_path / "autoforge"
    src.mkdir(parents=True, exist_ok=True)
    registry = _registry(bounded, fixed)
    if monotonic is not None:
        registry += f"{MONOTONIC_TABLE} = [\n{monotonic}\n]\n"
    (src / "af_bounded_caches.py").write_text(registry, encoding="utf-8")
    if demo:
        (src / "af_demo.py").write_text(demo, encoding="utf-8")
    for name, code in (extra or {}).items():
        (src / name).write_text(code, encoding="utf-8")
    return src


# ── 对照组：先证明"登记齐全的形状真的能绿"──────────────────────────────
def test_control_a_registered_two_legged_cache_is_green(tmp_path):
    """一个形状正确的登记必须让整条链走到绿：否则下面所有"红"都可能只是射程塌了。"""
    gate = _gate()
    src = _fixture(tmp_path, bounded=_entry())
    assert gate.main([str(src)]) == 0


def test_control_the_unregistered_container_would_be_scanned(tmp_path):
    """判据 C 的对照：同一个容器**不**登记时确实被扫到并判红——否则"登记才绿"可以只是扫不出来。"""
    gate = _gate()
    src = _fixture(tmp_path, bounded="")
    containers, _lines, errs = gate.scan(src)
    assert errs == []
    assert containers == {"af_demo.py::Cache._CACHE"}


# ── 判据 A：注册表给的那条腿必须真在模块里 ────────────────────────────
def test_a_leg_name_that_is_not_in_the_module_goes_red(tmp_path):
    gate = _gate()
    src = _fixture(tmp_path, bounded=_entry(ttl="TTL_S_BUT_RENAMED_AWAY"))
    bounded, _fixed, errs = gate.read_registry(src)
    assert errs == []
    findings = gate.check_legs(bounded, src)
    assert any("ttl" in f and "TTL_S_BUT_RENAMED_AWAY" in f for f in findings), findings


def test_a_half_written_entry_goes_red(tmp_path):
    """只写硬上限、不写 TTL ⇒ 半条约定，注册表不许给说法盖章。"""
    gate = _gate()
    src = _fixture(tmp_path, bounded=_entry(trim=""))
    bounded, _fixed, _errs = gate.read_registry(src)
    findings = gate.check_legs(bounded, src)
    assert any("缺字段 `trim`" in f for f in findings), findings


def test_a_pointing_at_a_missing_module_goes_red(tmp_path):
    gate = _gate()
    src = _fixture(tmp_path, bounded=_entry(module="af_moved_away"))
    bounded, _fixed, _errs = gate.read_registry(src)
    findings = gate.check_legs(bounded, src)
    assert any("模块不存在" in f for f in findings), findings


# ── 判据 B：测试 id 要真被 pytest 收集 ────────────────────────────────
def test_b_test_id_pointing_at_a_missing_file_goes_red(tmp_path):
    gate = _gate()
    src = _fixture(tmp_path, bounded=_entry(test="tests/unit/test_no_such_bounds.py::test_x"))
    bounded, _fixed, _errs = gate.read_registry(src)
    findings, errs = gate.check_tests(bounded)
    assert errs == []
    assert any("测试文件不存在" in f for f in findings), findings


def test_b_test_id_pytest_does_not_collect_goes_red(tmp_path):
    """文件名对、用例名是编的：`grep` 版判据会绿，收集版判据必须红。"""
    gate = _gate()
    bogus = "tests/unit/test_af_session_bounds.py::test_this_case_does_not_exist"
    src = _fixture(tmp_path, bounded=_entry(test=bogus))
    bounded, _fixed, _errs = gate.read_registry(src)
    findings, errs = gate.check_tests(bounded)
    assert errs == []
    assert any("没被收集" in f for f in findings), findings


def test_b_collect_failure_reads_as_scope_not_as_red(tmp_path):
    """收集失败（rc≠0）不能判成"这个测试没了"再退 1：那是把射程塌了说成代码有问题。"""
    gate = _gate()
    findings, errs = gate.check_tests(
        [{"module": "af_demo", "attr": "x", "cap": "c", "ttl": "t", "trim": "r",
          "test": "tests/conftest.py::nothing"}]
    )
    assert findings == []
    assert any("收集未成功" in e for e in errs), errs
    src = _fixture(tmp_path, bounded=_entry(test="tests/conftest.py::nothing"))
    assert gate.main([str(src)]) == 2


def test_b_scope_message_names_the_missing_precondition(monkeypatch):
    """射程消息要自己说出原因。run 68 在 CI 的 `quality-gates` 作业撞的是"那个作业没装 pytest"，
    原因写在 stderr、stdout 全空，而第一版只截 `stdout[-300:]` ⇒ 红消息停在冒号后面什么都没有。
    本机不制造"没装 pytest"的环境（也不许 pip install），这里替换的只是子进程返回值——要判红的
    是消息组装那一半。
    """
    gate = _gate()

    class _Proc:
        returncode = 1
        stdout = ""
        stderr = "/usr/bin/python3: No module named pytest\n"

    monkeypatch.setattr(gate.subprocess, "run", lambda *a, **k: _Proc())
    findings, errs = gate.check_tests(
        [{"module": "af_demo", "attr": "x", "cap": "c", "ttl": "t", "trim": "r",
          "test": REAL_TEST_ID}]
    )
    assert findings == []
    assert any("没有 pytest" in e for e in errs), errs


def test_b_scope_message_carries_whichever_stream_has_the_text(monkeypatch):
    """非"缺 pytest"那一半也不能丢：rc≠0 时贴出有字的那一路，两路都空要说"均为空"，
    否则下一个人读到的还是一条没有内容的冒号。"""
    gate = _gate()

    class _Proc:
        def __init__(self, out, err):
            self.returncode, self.stdout, self.stderr = 2, out, err

    monkeypatch.setattr(gate.subprocess, "run",
                        lambda *a, **k: _Proc("", "ImportError: cannot import name 'zzz'"))
    _f, errs = gate.check_tests([{"module": "m", "attr": "x", "cap": "c", "ttl": "t",
                                  "trim": "r", "test": REAL_TEST_ID}])
    assert any("ImportError" in e for e in errs), errs

    monkeypatch.setattr(gate.subprocess, "run", lambda *a, **k: _Proc("", ""))
    _f, errs = gate.check_tests([{"module": "m", "attr": "x", "cap": "c", "ttl": "t",
                                  "trim": "r", "test": REAL_TEST_ID}])
    assert any("均为空" in e for e in errs), errs


# ── 判据 C：新增增长容器必须登记 / 就地豁免 / 不在基线之外 ────────────
def test_c_new_container_without_registration_goes_red(tmp_path):
    gate = _gate()
    src = _fixture(tmp_path, bounded="")
    containers, lines, errs = gate.scan(src)
    assert errs == []
    findings = gate.check_membership(containers, set(), set(), set(), {}, lines)
    assert any("新增增长容器 af_demo.py::Cache._CACHE" in f for f in findings), findings


def test_c_in_line_exemption_is_enough_and_names_the_line(tmp_path):
    gate = _gate()
    src = _fixture(tmp_path, bounded="",
                   extra={"af_flagged.py": DEMO_MODULE.replace("_CACHE", "_BOX")})
    containers, lines, _errs = gate.scan(src)
    key = "af_flagged.py::Cache._BOX"
    assert key in containers
    findings = gate.check_membership(containers, set(), set(), set(),
                                     {f"af_flagged.py:{lines[key]}": "已裁定豁免"}, lines)
    assert not any(key in f for f in findings), findings
    assert any("af_demo.py::Cache._CACHE" in f for f in findings), findings


def test_c_baseline_shrinks_only(tmp_path):
    """基线里躺着一条已经改名的容器 ⇒ 必须判红，不许"扫不到就当放过"。"""
    gate = _gate()
    containers = {"af_demo.py::Cache._CACHE"}
    findings = gate.check_membership(containers, set(), set(),
                                     {"af_demo.py::Cache._GONE"}, {}, {})
    assert any("已经不存在" in f for f in findings), findings
    assert any("af_demo.py::Cache._CACHE" in f for f in findings), findings


# ── 判据 D：固定键表的理由必须真写进代码那一行 ────────────────────────
def test_d_reason_only_in_the_table_not_in_the_code_goes_red(tmp_path):
    """理由写在表里、没写进被豁免那一行 = 第二份名单：改名时它会静默放行。"""
    gate = _gate()
    row = '    {"module": "af_flagged", "attr": "Counters._stats", "reason": "键空间封闭"},\n'
    src = _fixture(tmp_path, bounded="", fixed=row, extra={"af_flagged.py": FIXED_KEY_MODULE})
    _bounded, fixed, errs = gate.read_registry(src)
    assert errs == [] and len(fixed) == 1
    assert gate._exempt_markers(src) == {}, "这份 fixture 里代码一行标记都没写"
    findings = gate.check_exemptions(fixed, gate._exempt_markers(src))
    assert any("找不到带" in f and "af_flagged.py" in f for f in findings), findings


def test_d_marker_in_the_code_satisfies_the_table(tmp_path):
    gate = _gate()
    code = FIXED_KEY_MODULE.replace(
        'self._stats = {"a": 0, "b": 0}',
        'self._stats = {"a": 0, "b": 0}  # bounded-cache: exempt(固定键计数器)',
    )
    src = _fixture(tmp_path, bounded="", extra={"af_flagged.py": code})
    markers = gate._exempt_markers(src)
    rows = [{"module": "af_flagged", "attr": "Counters._stats", "reason": "键空间封闭"}]
    assert gate.check_exemptions(rows, markers) == []
    other = [{"module": "af_flagged", "attr": "Counters._other", "reason": "键空间封闭"}]
    assert gate.check_exemptions(other, markers) != []


def test_d_registry_docstring_marker_is_not_counted_as_an_exemption(tmp_path):
    """注册表自己的文档必然要引用标记语法；数进"就地豁免"会让绿线报出一个虚数。"""
    gate = _gate()
    src = _fixture(tmp_path, bounded="")
    (src / "af_bounded_caches.py").write_text(
        '# 形如 # bounded-cache: exempt(理由)\n'
        + (src / "af_bounded_caches.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    assert gate._exempt_markers(src) == {}


# ── 判据 E：死写容器（BUG-01 那一族的防复发）────────────────────────
# 本节的口径是"按名字在全仓数读取点"（不分持有者）。更严的"只在容器所在文件里数"试过并被
# **否掉**，反例是真仓里两处跨文件读取：`af_vhass/harness.py:269` 读 `self.adapter.calls`、
# `af_executor.py:792` 读 `self.bus.emitted`——按文件数会把它们判成死写，那是假红。
# 保守方向的代价是真仓 `HAAdapter.intents` / `HTTPAdapter.intents` 被 `af_apply.py:271`
# 的同名局部变量掩护掉（本门抓不到它们，但同一批已按 BUG-01 同类收口，见
# tests/unit/test_diagnostic_ring_bounds.py）。盲区写在这里，不许当作没看见。

DEAD_WRITE_MODULE = '''
class Recorder:

    def __init__(self):
        self.log: list = []

    def record(self, item):
        self.log.append(item)
'''

READ_BACK_MODULE = '''
class Recorder:

    def __init__(self):
        self.log: list = []

    def record(self, item):
        self.log.append(item)

    def peek(self):
        return list(self.log)
'''

# `af_conflict.py:521` 的真实形状：setdefault 把已有内容交给调用方，那一次就是读取。
SETDEFAULT_MODULE = '''
class Arbiter:

    def __init__(self):
        self._release_log: dict = {}

    def note(self, key, now):
        log = self._release_log.setdefault(key, [])
        log.append(now)
        self._release_log[key] = [t for t in log if t >= now - 1]
'''

# 只有写入通道的模块：读取点收集器在这里必须数出 0（判据 E 的射程塌了要说出来）
WRITE_ONLY_MODULE = '''
class Recorder:

    def __init__(self):
        self.log: list = []

    def record(self):
        self.log.append(1)
'''

MASKING_MODULE = '''
def summarize(items):
    intents = {i for _, i in items}
    return sorted(intents)
'''


def _dead(gate, src, *, registry=frozenset(), fixed=frozenset(), markers=None):
    containers, lines, errs = gate.scan(src)
    assert errs == []
    reads, read_errs = gate.count_reads(src)
    assert read_errs == []
    return gate.check_dead_writes(containers, lines, reads, set(registry), set(fixed), markers or {})


def _only(tmp_path, **modules: str):
    """只放注册表 + 指定模块的树（`demo=""`）：判据 E 的每条腿都只对自己那份代码负责。"""
    return _fixture(tmp_path, bounded="", demo="", extra=modules)


def test_e_append_only_container_goes_red(tmp_path):
    gate = _gate()
    findings = _dead(gate, _only(tmp_path, **{"af_rec.py": DEAD_WRITE_MODULE}))
    assert any("af_rec.py::Recorder.log" in f and "死写容器" in f for f in findings), findings


def test_e_a_read_back_clears_it(tmp_path):
    """有消费者就不该判红：否则这条门的红线会被"全部加读取"这种装饰性改动绕过。"""
    gate = _gate()
    src = _only(tmp_path, **{"af_rec.py": READ_BACK_MODULE})
    findings = _dead(gate, src)
    assert findings == [], findings
    # 同一份树把读取那半删掉就必须红：证明绿的是那句 `list(self.log)`，不是这条门没射程
    src2 = _only(tmp_path / "second", **{"af_rec.py": DEAD_WRITE_MODULE})
    assert _dead(gate, src2) != []


def test_e_setdefault_counts_as_a_read(tmp_path):
    """真仓反例：`af_conflict.py:521` 的 `ConflictArbiter._release_log` 只被 `setdefault` 取出来消费。
    把它数成"只写"会给一条不存在的泄漏判红——`setdefault`/`pop`/`popitem` 会把已有内容交回调用方。
    """
    gate = _gate()
    assert _dead(gate, _only(tmp_path, **{"af_arb.py": SETDEFAULT_MODULE})) == []


def test_e_method_name_is_not_a_read_of_a_container_with_that_name(tmp_path):
    """`other.update()` 里的 `update` 是方法名，不是对同名容器的读取：把它数成读取，
    `self.update: list = []` 这种死写容器就蒙混过关了（本批首版正是这么漏的）。
    """
    gate = _gate()
    module = '''
class Bag:

    def __init__(self):
        self.update: list = []

    def put(self, other):
        self.update.append(other)
        other.update()
'''
    src = _only(tmp_path, **{"af_bag.py": module})
    findings = _dead(gate, src)
    assert any("af_bag.py::Bag.update" in f for f in findings), findings


def test_e_baseline_does_not_exempt_dead_writes(tmp_path):
    """基线冻的是"有没有界"，冻不掉"这份数据根本没人读"。

    HEAD 上被本判据抓到的 `af_scheduler.py::Scheduler.rejections` 正是一条**基线内**的容器：
    把它按基线放过，这条门对 BUG-01 那一族就等于没装。
    """
    gate = _gate()
    src = _only(tmp_path, **{"af_rec.py": DEAD_WRITE_MODULE})
    containers, lines, _errs = gate.scan(src)
    reads, _e = gate.count_reads(src)
    key = "af_rec.py::Recorder.log"
    assert key in containers
    findings = gate.check_dead_writes({key}, lines, reads, set(), set(), {})
    assert any("死写容器" in f for f in findings), findings
    assert "baseline" not in gate.check_dead_writes.__code__.co_varnames


def test_e_registered_cache_needs_no_reader(tmp_path):
    """注册表项带 trim（裁剪本身要读容器），所以"全仓没人读"对已登记的缓存不判红。"""
    gate = _gate()
    src = _only(tmp_path, **{"af_rec.py": DEAD_WRITE_MODULE})
    containers, lines, _errs = gate.scan(src)
    reads, _e = gate.count_reads(src)
    key = "af_rec.py::Recorder.log"
    assert gate.check_dead_writes(containers, lines, reads, {key}, set(), {}) == []
    assert gate.check_dead_writes(containers, lines, reads, set(), set(), {}) != []


def test_e_shared_name_in_another_module_masks_the_finding(tmp_path):
    """钉住盲区（口径按名字数，不分持有者）：别的模块里一个同名局部变量就能掩护它——
    真仓的 `HAAdapter.intents` / `HTTPAdapter.intents` 就是被 `af_apply.py:271` 的同名局部变量
    掩护掉的。记这一条是为了让"把它改严"的人先撞上反例（按文件数会把 `af_vhass/harness.py:269`
    跨文件读的 `calls`、`af_executor.py:792` 跨文件读的 `emitted` 判成假红），而不是撞上之后随手放宽。
    """
    gate = _gate()
    src = _only(tmp_path, **{
        "af_rec.py": DEAD_WRITE_MODULE.replace("self.log", "self.intents")
                                       .replace("Recorder", "Ring").replace("item", "thing"),
        "af_sum.py": MASKING_MODULE,
    }
    )
    containers, lines, _errs = gate.scan(src)
    assert containers == {"af_rec.py::Ring.intents"}
    reads, _e = gate.count_reads(src)
    assert reads.get("intents", 0) >= 1, "掩护用的读取点必须真被数到，否则这条自证是空的"
    assert gate.check_dead_writes(containers, lines, reads, set(), set(), {}) == []


def test_e_every_container_dead_collapses_the_range(tmp_path, capsys):
    """反空洞第二档：未登记容器**全部**被判成死写 ⇒ 是读取口径塌了，不是代码同时出问题。

    本门首版的手搓探针就是把 81 个容器数成 65 个"死写"的（两个方向各错一次：把 append 的
    接收者数成读取、又把模块级 Name 读取整个漏掉）。三棵树做实验：3 个全死 ⇒ 2；2 个全死 ⇒ 1。
    """
    gate = _gate()
    three = _fixture(tmp_path / "t3", bounded=_entry(), extra={
        f"af_r{i}.py": DEAD_WRITE_MODULE.replace("Recorder", f"Recorder{i}") for i in (1, 2, 3)
    })
    containers, _lines, errs = gate.scan(three)
    # af_demo.py 那份是已登记的（注册表项带 trim，不参与 E）；未登记的三个必须全部被判死写
    assert errs == [] and len(containers) == 4, containers
    assert gate.main([str(three)]) == 2
    assert "全部判成死写" in capsys.readouterr().out

    two = _fixture(tmp_path / "t2", bounded=_entry(), extra={
        f"af_r{i}.py": DEAD_WRITE_MODULE.replace("Recorder", f"Recorder{i}") for i in (1, 2)
    })
    assert gate.main([str(two)]) == 1
    out2 = capsys.readouterr().out
    assert "全部判成死写" not in out2 and "死写容器 af_r1.py" in out2


def test_e_empty_read_map_collapses_the_range(tmp_path, capsys, monkeypatch):
    """收集器数出 0 个读取点 ⇒ 退 2。真造不出一棵"有容器却一个读取点都没有"的树（连 `self`
    都是 Load），所以这一档替换的只是收集器的返回值——要判红的是"塌了要说，不许保持沉默"。
    """
    gate = _gate()
    src = _fixture(tmp_path, bounded=_entry())
    monkeypatch.setattr(gate, "count_reads", lambda _src: ({}, []))
    assert gate.main([str(src)]) == 2
    assert "数出 0 个读取点" in capsys.readouterr().out


def test_e_main_goes_red_on_a_dead_write_container(tmp_path, capsys):
    """端到端：判据 C 与 E 各自单独可红——同一个未登记的死写容器两条都响，说明 E 不是 C 的回声。

    注册表那份 `_entry()`（已登记的 `af_demo.py::Cache._CACHE`）留着：一是空名单会先撞上
    "注册表是空的"那档射程退 2，二是它同时是 E 的对照组——已登记的那条不响，未登记的这条响。
    """
    gate = _gate()
    src = _fixture(tmp_path, bounded=_entry(), extra={"af_rec.py": DEAD_WRITE_MODULE})
    assert gate.main([str(src)]) == 1
    out = capsys.readouterr().out
    assert "新增增长容器 af_rec.py::Recorder.log" in out
    assert "死写容器 af_rec.py::Recorder.log" in out
    assert "死写容器 af_demo.py::Cache._CACHE" not in out
    assert "共 2 处判红" in out


# ── 射程自证：读不出一律 2 ───────────────────────────────────────────
def test_scope_repo_baseline_does_not_leak_into_another_tree(tmp_path, capsys):
    """基线是本仓那一份扫描的冻结快照：拿它判另一棵树，整份"已经不存在"会把 1 条真红埋掉。"""
    gate = _gate()
    src = _fixture(tmp_path, bounded=_entry(),
                   extra={"af_other.py": DEMO_MODULE.replace("_CACHE", "_BOX")})
    assert gate.main([str(src)]) == 1
    out = capsys.readouterr().out
    assert out.count("[有界缓存] 新增增长容器") == 1
    assert "已经不存在" not in out
    # 判据 E 上线后，那个未登记容器同时是死写容器（两条判据各自单独响，不是回声）
    assert out.count("[有界缓存] 死写容器") == 1
    assert "共 2 处判红" in out


def test_scope_missing_registry_file_is_two(tmp_path):
    gate = _gate()
    src = tmp_path / "autoforge"
    src.mkdir(parents=True)
    (src / "af_demo.py").write_text(DEMO_MODULE, encoding="utf-8")
    assert gate.main([str(src)]) == 2


def test_scope_non_literal_registry_is_two(tmp_path):
    gate = _gate()
    src = _fixture(tmp_path, bounded="")
    (src / "af_bounded_caches.py").write_text(
        'BOUNDED_CACHES = [build_row("af_demo")]\nFIXED_KEY_CACHES = []\n', encoding="utf-8"
    )
    assert gate.main([str(src)]) == 2


def test_scope_empty_registry_is_two(tmp_path):
    """空名单会让本门永远绿——那正是 §二之十一 记过的"正文里的约定"。"""
    gate = _gate()
    src = _fixture(tmp_path, bounded=_entry())
    (src / "af_bounded_caches.py").write_text(
        "BOUNDED_CACHES = []\nFIXED_KEY_CACHES = []\n", encoding="utf-8"
    )
    assert gate.main([str(src)]) == 2


def test_scope_zero_containers_scanned_is_two(tmp_path):
    gate = _gate()
    src = _fixture(tmp_path, bounded=_entry(), demo="")
    assert gate.main([str(src)]) == 2


# ── 真仓读数：绿线里的每个数字都要能自证 ────────────────────────────
def test_real_repo_is_green(tmp_path):
    assert _gate().main([]) == 0


def test_real_repo_measurements_are_pinned():
    """钉住本批实测：注册表 3 / 固定键 3 / 持久化单调集 1 / 扫到 129 / 基线 113。

    数字变了只有两种可能：新增了一个容器（那要走登记或豁免），或者有人动了基线。两者都不该
    悄悄发生——第六轮审计那句"四处现状已是两条腿"就是靠这种核对才没被本门照抄成假账。

    基线 113（本批 114→113）：73 自稳定性批次起未动过（`af_executor.py::NodeExecutor.node_visits` 那条删掉时
    扫到数与基线各减 1）；BUG-21 收口（20261006）关闭 dataclass 字段容器盲点后新增 41 个冻结
    （见 `scripts/check_bounded_caches.py` 尾部注释）。扫到数 81 → 122：F14 的 `af_nl_parse.py`
    （commit 9742102）带进来 6 个容器已就地豁免带理由；BUG-21 收口后 `_scan_class` 开始识别类级
    `Name = field(default_factory=容器)` 这一整类，多扫到 41 个 dataclass 字段容器，冻结进基线。

    这 41 个里 `ConfidenceStore.samples` / `HealthEngine.demote_errors` / `InterventionDetector.records`
    已由 BUG-14/18 加 count 上限（有界）；其余多为随实例生命周期回收的诊断/状态容器。它们按
    DCD 裁定逐个转 `BOUNDED_CACHES`（补 TTL 腿 + 测试）或就地豁免，基线只减不增。

    注册表 2 → 3（裁定 20261006 §一 B 的匿名配对面把 `RateLimiter._blocked` 从"只随窗口滑动"
    改成"超限即锁定"，锁定表是新增容器）：它按 DCD 裁定走两条腿——`lock_s` 给 TTL、
    `LOCK_MAX_KEYS` 给硬上限、`_prune_blocked` 回收，测试是
    `tests/unit/test_dcd_20261006_pairing_bootstrap.py::test_blocked_map_is_pruned_without_any_read`。

    固定键 2 → 3、扫到 123 → 125（20261007，计划 §六 第 3 项的联动降级面）：`af_mqtt_bridge.py`
    新增两个容器，各按自己的形状登记，**没有一条是靠挪数字抹平的**——
    - `AfMqttBridge.caps`：整体替换的 caps 快照（唯一写入口 `advertise()` 每次 `dict(caps)` 覆盖，
      键集 = `caps_payload()` 的 mcp/tools/version 三键）⇒ 进 `FIXED_KEY_CACHES`，理由同时写在
      被豁免那一行；判据 D 会核对两处口径，删掉注释就让表项判红。
    - `AfMqttBridge.degraded`：降级码环形清单（`mark_degraded()` 去重 + `_keep()` 按 `MAX_HISTORY`
      裁剪、传输恢复即清空）。它**不进** `BOUNDED_CACHES`：那条 `ttl` 腿写不出诚实的值——broker
      没回来时降级码不该自行过期成"健康"，给一条不存在的腿盖章正是注册表 docstring 拒绝的那种假账。
      所以走就地豁免，理由写在声明行；那条封顶腿由
      `tests/unit/test_diagnostic_ring_bounds.py::test_bridge_degraded_ring_is_capped_without_reads`
      钉住（同一批：`_keep` 此前在全仓没有任何"纯写不读也被回收"的测试）。

    扫到 125 → 129（20261009，计划 §七 卡1/卡3 两批 + 裁定 20261008 §五 的冷却守卫，共四个新容器，
    逐条按各自形状登记，没有一条是靠挪数字抹平的）：
    - `InboxAdapter.intents`（卡1，`af_adapters/inbox.py`）：dry_run 意图环形清单，唯一写入口
      `_remember()` 按 `INTENTS_MAX` 裁头 ⇒ 就地豁免（没有 TTL 腿：dry_run 记的就是"本会发什么"，
      不该自行过期成"没打算发"）。封顶腿是
      `tests/unit/test_inbox_adapter.py::test_intents_ring_is_capped`。
    - `_RecordingInboxClient.records`（卡1）：按次创建的记录代理，生命周期 = 一次投递 ⇒
      有界性来自构造方式而不是裁剪代码，所以走就地豁免、不进 `BOUNDED_CACHES`。
    - `ConflictArbiter._cooldown_pending`（裁定 §五，本批补上标记）：冷却登记待补态的实体集，
      唯一写入口 `on_user_override()` 的失败分支 add / 成功分支 discard ⇒ 同一实体反复失败不增长。
      给它加硬上限等于把实体从 fail-closed 守卫里放出去，正是该裁定要防的那件事。
    - `LinkageFeed.unreadable`（卡3）：坏文件诊断环形清单，唯一写入口 `_load()` 就地按
      `UNREADABLE_MAX` 裁头、只在读侧产生、不参与任何判定；封顶腿是
      `tests/unit/test_linkage_feed.py::test_unreadable_ring_is_bounded`。同样不给 TTL——
      "盘上有一条读不出来"不该自行愈合。

    注册表 3 → 4、扫到 129 → 130（裁定 20261011 §3 Q8.1 的最小告警线）：`af_alert.py` 里
    `OwnerAlertHandler.deduped`（同型告警去重表）是唯一被封顶的新容器——`ALERT_MAX=256` 给硬上限、
    `ALERT_TTL_S=900` 给 TTL、`_trim_alert_dedupe()` 在**投递路径上**修剪（这条线没有读侧，
    只在写侧回收），封顶＋到期腿是
    `tests/unit/test_owner_alert.py::test_dedupe_is_capped_and_expires_without_reads`。
    ⛔ 同一枚键**不许**再挂就地豁免注释：注册表＋源码内标记＝两份口径，将来注册表被删时门却照样绿。

    扫到 130 → 131（裁定 20261011 §3 Q2 乙的落地腿）：`af_scheduler.py::Scheduler._delayed`
    是延迟回调队列。它不是缓存——每次 `tick()` 由 `_run_delayed()` 按 deadline 排空，读点就在同一方法；
    封顶腿是 `DELAYED_MAX`，满了**抛**而不是静默淘汰，调用方（`af_conflict_runtime.py` 那条重试线）
    退回同步重试。不给 TTL：到点前把它抹掉等于让一次重试悄悄消失，那正是 BUG-01 那一族的反面。
    封顶不丢单腿是 `tests/unit/test_stability_r3_20261011_batch2.py::test_delayed_queue_cap_raises_without_dropping_queued_work`。

    注册表 4 → 5、扫到 131 → 132（第四期审计 AF38-R）：`af_auth.py::AuthCodeStore._lockout_until_mono`
    是软锁定的**进程内单调钟副本**（墙钟腿 locked_until 落盘、单调钟腿抗 NTP 阶跃）。它随"被锁过的码数"
    开，TTL 腿就是 `LOCKOUT_S`，写侧 `record_failure` 必经 `_prune_lockout_mono` 回收（判据 E：纯写不读
    也被回收）；不给落盘——单调钟跨进程无意义。封顶腿是
    `tests/unit/test_af4_auth_security_fixes.py::test_lockout_mono_map_is_pruned_on_write_without_reads`。

    工作树里若躺着未提交的 WIP 模块，扫到数会比 133 更大而基线仍是 113——那种红的意思是
    "新容器没登记"，不是这行数字错了，登记处置归那一批自己，不许靠挪动这里的数字把它抹平。

    扫到 132 → 133（路线图 G-AF-01／AF-01 R1）：新增 `af_adapters/ma.py::MaAdapter.intents`，
    与 `InboxAdapter.intents`／`HTTPAdapter.intents` 同一形状——dry_run 意图环形清单，唯一写入口
    `call()` 按 `INTENTS_MAX` 裁头，那一行带就地豁免标记（⛔ 不进注册表：它不落盘、不给 TTL，
    记的是"本会发什么"，到点抹掉等于把一次未下发的意图悄悄藏起来）。封顶与不丢单读侧的腿是
    `tests/unit/test_ma_query_adapter.py::test_intent_ring_is_bounded`。

    基线 114 → 113（裁定 20261011 §3 Q3 乙）：`af_auth.py::TokenRegistry._revoked` 从基线移出，改进
    `MONOTONIC_PERSISTENT_SETS`。挪走的不是数字，是**性质**——基线冻的是"这一枚先当作有界的存量"，
    而撤销黑名单按设计无界且不许淘汰（裁掉一条 = 那个 jti 可能重新被接受）。

    扫到 134 → 136（v1.27 D10，2026-11-06）：`af_scheduler.py::Scheduler._cooldown`／`._last_met`
    是 D10 派发闸的两枚**按自动化 id 记账**的内存表（键＝自动化 id、成员数上界＝图内自动化总数、
    覆盖写不新增键），声明行带就地豁免标记（⛔ 不进注册表：两枚都不给 TTL——冷却到点前抹掉会让
    自动化立刻重派、等于把冷却关了；`_last_met` 的落盘持久化由 `met_io` 管，内存版只是 serve
    未接线时的单测退回）。封顶与语义腿见 `tests/unit/test_dispatch_cooldown_gate_20261106.py`。

    扫到 136 → 139（v1.29 批 3 场景对象，2026-11-11）：新增 `af_scene_kit.py` 三个容器，逐条按
    各自形状处置，**没有一条是靠挪数字抹平的**：
    - `SceneRegistry._defs`（场景定义注册表）：写入口 `add()` 既查重（scene_id 唯一）又按
      `SCENE_MAX_DEFS` 封顶、超限即拒 ⇒ 就地豁免（没有 TTL 腿——人配的场景定义不该自己过期
      消失；淘汰一条等于口令消失）。封顶腿是
      `tests/test_scene_kit.py::test_scene_registry_rejects_beyond_cap`。
    - `SceneAskSession._steps`／`._aliases`（配置期 ask 暂存器）：随 `commit()` 产出定义或
      `cancel()` 清空即失引，上界＝`ASK_MAX_STEPS`／`ASK_MAX_ALIASES`、超出即拒 ⇒ 就地豁免
      （⛔ 不是跨请求缓存，没有 TTL 腿）。封顶腿是
      `tests/test_scene_kit.py::test_ask_session_rejects_beyond_step_cap`。
    """
    gate = _gate()
    src = ROOT / "src" / "autoforge"
    bounded, fixed, errs = gate.read_registry(src)
    containers, _lines, scan_errs = gate.scan(src)
    assert errs == [] and scan_errs == []
    # 批 2（D6）：TokenRegistry._issued（运行期签发令牌摘要索引）登记进 BOUNDED_CACHES
    # （cap=MAX_ISSUED / ttl=ISSUED_TTL_S / trim=_purge_expired_locked）⇒ bounded 5→6、扫到容器 133→134。
    # 扫到 136 → 140（2026-11-12 v1.29.0 并集）：log_storm 的 `af_live._REJECT_WARNED`（+1）
    # 与批 3/批 4 的场景对象容器（+3）同批合入——v1.29 合线 pin 按并集重钉，⛔ 取任何单支。
    # 140 → 141（2026-11-13 v1.30.1 启停旁车批）：`af_watch_toggle.EnabledOverrideGate._map`
    # （旁车 override 的内存镜像，随 `_refresh` 整体替换）多扫到一枚容器。
    # 141 → 142（2026-11-17 AF×MA 批一）：`af_adapters.ma.MaAdapter.freshness_overrides`
    # （新鲜度阈值覆盖表：键集 ⊆ 三枚门面读、构造期校验后只读不再增）⇒ 就地豁免带理由，
    # ⛔ 不进 BOUNDED_CACHES（它是配置不是缓存，没有 TTL 腿）；基线名单一个数字没动。
    # 142 → 143（2026-11-30 AF-835 批）：`af_service._HA_SERVICE_REGISTRY_CACHE`（派发前 HA 服务
    # 注册表校验的取数缓存：键=ha_url、cap=8、ttl=300s、trim 写路径回收）⇒ 进 BOUNDED_CACHES 第 7 项
    # （双腿齐全＋测试腿 T9）；bounded 6→7。基线名单一个数字没动（新容器注册、不进基线）。
    # 143 → 146（2026-12-01 AF-839 批）：`af_change_log.py::ChangeLedger` 的三枚近窗留痕
    # （`_changes`／`_dispatches`／`_voices`，问询前置条件「谁改的设备」的判据源）。三条 deque
    # 都钉了 `deque(maxlen=DEFAULT_CAPACITY)` 硬上限，写侧 `_prune()` 按 `DEFAULT_RETENTION_S`
    # 回收 ⇒ 一性同源，进 BOUNDED_CACHES 第 8/9/10 项（cap/ttl/trim 三腿＋
    # `tests/unit/test_af839_ask_semantics_gate_20261201.py::test_t15b_ledger_trims_without_reads`）。
    # ⛔ 基线名单一个数字没动（新增即注册，不进基线）。
    # 146 → 147（2026-12-04 AF-841 批）：`af_adapters.af.AfAdapter.intents`（`adapter:"af"`
    # 只读取数族的 dry_run 意图环形清单，唯一写入口 `call()` 按 32 条裁头）⇒ 就地豁免带理由，
    # ⛔ 不进 BOUNDED_CACHES（dry_run 记的就是「本会查什么」，没有诚实的 TTL 腿）；封顶腿是
    # `tests/unit/test_af841_ask_interp_gate_20261205.py::test_t10e_dry_run_intent_ring_is_capped`。
    # ⛔ 基线名单一个数字没动（新增即豁免，不进基线）。
    assert len(bounded) == 10 and len(fixed) == 3
    assert len(containers) == 147 and len(gate.BASELINE) == 113

    registered = {gate._registry_key(e["module"], e["attr"]) for e in bounded}
    assert registered <= containers, "注册表指向的容器扫不到：那条登记是给空气盖章"
    assert registered.isdisjoint(gate.BASELINE), "已登记的容器不许同时躺在基线里（两份口径各说各话）"


def test_real_repo_has_no_dead_write_container():
    """判据 E 在已提交树上的读数必须是 0——不是"这条门没射程"，是它扫过、找到了、已收口。

    本批收口的三处：`HAAdapter.intents`、`HTTPAdapter.intents`（这两处 E 因同名局部变量掩护抓不到，
    按同一形状一并封顶）、`Scheduler.rejections`（HEAD 上被 E 当场抓到的一处）。
    外加 `tests/unit/test_diagnostic_ring_bounds.py` 里"纯写不读也被回收"的断言。
    """
    gate = _gate()
    src = ROOT / "src" / "autoforge"
    bounded, fixed, _errs = gate.read_registry(src)
    containers, lines, _scan_errs = gate.scan(src)
    reads, read_errs = gate.count_reads(src)
    assert read_errs == []
    dead = gate.dead_write_keys(
        containers, lines, reads,
        {gate._registry_key(e["module"], e["attr"]) for e in bounded},
        {gate._registry_key(e["module"], e["attr"]) for e in fixed},
        gate._exempt_markers(src),
    )
    assert dead == set(), f"死写容器没收口：{sorted(dead)}"
    for token, path in (("INTENTS_MAX", "af_adapters/ha.py"), ("INTENTS_MAX", "af_adapters/http.py"),
                        ("REJECTIONS_MAX", "af_scheduler.py")):
        assert token in (src / path).read_text(encoding="utf-8"), f"{path} 里那条封顶腿不见了"


# ── 判据 F：「持久化单调集」那一档（裁定 20261011 §3 Q3 乙）────────────────
# 这一档给的三条腿是**落盘入口 / 重启恢复入口 / 坏档 fail-closed 标志位**，不是 TTL 与硬上限：
# 它按设计无界、也不许有淘汰路径。把它留在基线里 = 门禁默认它"有界"，正是要拆掉的那枚章。


def test_f_control_monotonic_tier_shape_is_green(tmp_path):
    """正控：三条腿齐全 + 依据指得到裁定 ⇒ 整条链走到绿。下面每一条红都以这一条为对照。"""
    gate = _gate()
    src = _mono_fixture(tmp_path)
    assert gate.main([str(src)]) == 0


def test_f_missing_field_goes_red(tmp_path):
    """半条腿都不许空着——这一档存在的全部理由就是那三条可核对的腿。"""
    gate = _gate()
    src = _mono_fixture(tmp_path, poison="")
    mono, errs = gate.read_monotonic(src)
    assert errs == []
    findings = gate.check_monotonic(mono, src, {"af_demo.py::Revoked._revoked"}, set(), set(), set())
    assert any("缺字段 `poison`" in f for f in findings), findings


def test_f_leg_name_not_in_module_goes_red(tmp_path):
    """注册表不许给说法盖章：写出来的那条腿名字必须真在模块里出现。"""
    gate = _gate()
    src = _mono_fixture(tmp_path, poison="_revoked_poisoned_renamed_away")
    mono, _errs = gate.read_monotonic(src)
    findings = gate.check_monotonic(mono, src, {"af_demo.py::Revoked._revoked"}, set(), set(), set())
    assert any("poison" in f and "_revoked_poisoned_renamed_away" in f for f in findings), findings


def test_f_bound_needs_a_ruling_reference(tmp_path):
    """「无界」是裁定下来的性质：`bound` 要同时含「裁定」与八位日期编号，缺一样都红。"""
    gate = _gate()
    for bad in ("无界，因为它一直长", "裁定 §3 Q3 乙（没有八位日期编号）"):
        src = _mono_fixture(tmp_path, bound=bad)
        mono, _errs = gate.read_monotonic(src)
        findings = gate.check_monotonic(mono, src, {"af_demo.py::Revoked._revoked"}, set(), set(), set())
        assert any("没指到一份裁定" in f for f in findings), (bad, findings)


def test_f_same_key_in_baseline_goes_red(tmp_path):
    """负控核心：谁把这枚容器挪回基线冻结名单（= 又当作"有界的存量"），当场判红。"""
    gate = _gate()
    src = _mono_fixture(tmp_path)
    mono, _errs = gate.read_monotonic(src)
    findings = gate.check_monotonic(mono, src, {"af_demo.py::Revoked._revoked"},
                                    set(), set(), {"af_demo.py::Revoked._revoked"})
    assert any("基线冻结名单" in f for f in findings), findings


def test_f_same_key_in_another_table_goes_red(tmp_path):
    """同键不许双档：既声称"无界且不许淘汰"又声称"有 TTL 与上限"是两份口径各说各话。"""
    gate = _gate()
    src = _mono_fixture(tmp_path)
    mono, _errs = gate.read_monotonic(src)
    findings = gate.check_monotonic(mono, src, {"af_demo.py::Revoked._revoked"},
                                    {"af_demo.py::Revoked._revoked"}, set(), set())
    assert any("两份口径各说各话" in f for f in findings), findings


def test_f_stale_entry_goes_red(tmp_path):
    """扫描器已经够不着它 ⇒ 这一档是给空气盖章，必须显式过期。"""
    gate = _gate()
    src = _mono_fixture(tmp_path)
    mono, _errs = gate.read_monotonic(src)
    findings = gate.check_monotonic(mono, src, set(), set(), set(), set())
    assert any("过期登记" in f for f in findings), findings


def test_f_dropping_the_whole_tier_goes_red(tmp_path, capsys):
    """反空集：删掉整张表**不等于**"这档没问题"——那枚容器立刻变成判据 C 的未登记新增容器。

    这条是这一档的防蒸发腿：表可以整张没有（合成树本来就没有），但真仓删了它，红的是判据 C，
    不是"本门失去射程"。
    """
    gate = _gate()
    src = _fixture(tmp_path, bounded=_entry(), demo=MONO_MODULE)
    mono, errs = gate.read_monotonic(src)
    assert mono == [] and errs == []
    assert gate.main([str(src)]) == 1
    assert "af_demo.py::Revoked._revoked" in capsys.readouterr().out


def test_f_unreadable_table_reads_as_scope_not_as_red(tmp_path):
    """表写成非字面量 ⇒ 退 2：射程塌了不许被说成"代码有 bug"（退 1）或"没问题"（退 0）。"""
    gate = _gate()
    src = _mono_fixture(tmp_path)
    (src / "af_bounded_caches.py").write_text(
        _registry(_entry()) + f"{MONOTONIC_TABLE} = build_rows()\n", encoding="utf-8")
    mono, errs = gate.read_monotonic(src)
    assert mono == [] and any("不是字面量列表" in e for e in errs), errs
    assert gate.main([str(src)]) == 2


def test_real_repo_revoked_sits_in_the_monotonic_tier_and_out_of_baseline():
    """裁定 20261011 §3 Q3 乙的落点读数：撤销黑名单在**新档**、已从基线移出、门在这一档上判绿。

    三条腿的名字（`_persist_revoked` / `_load_revoked_file` / `_revoked_poisoned`）在已提交树上就在
    `af_auth.py` 里，与并发在途那半条线无关 ⇒ 这一条是真仓腿，可以进 CI。
    """
    gate = _gate()
    src = ROOT / "src" / "autoforge"
    mono, errs = gate.read_monotonic(src)
    assert errs == []
    assert len(mono) == 1, f"持久化单调集只放「无界＋持久化＋不许淘汰」的安全集，现读 {len(mono)} 项"
    key = gate._registry_key(mono[0]["module"], mono[0]["attr"])
    assert key == "af_auth.py::TokenRegistry._revoked"
    assert key not in gate.BASELINE, "还躺在基线里 ⇒ 门禁默认它有界，正是这一档要拆掉的那枚章"
    containers, _lines, scan_errs = gate.scan(src)
    assert scan_errs == [] and key in containers
    bounded, fixed, _errs = gate.read_registry(src)
    assert gate.check_monotonic(
        mono, src, containers,
        {gate._registry_key(e["module"], e["attr"]) for e in bounded},
        {gate._registry_key(e["module"], e["attr"]) for e in fixed},
        set(gate.BASELINE),
    ) == []
    auth = (src / "af_auth.py").read_text(encoding="utf-8")
    for token in ("_persist_revoked", "_load_revoked_file", "_revoked_poisoned"):
        assert token in auth, f"三条腿少了 `{token}`"


def test_f_registration_does_not_excuse_a_dead_write(tmp_path, capsys):
    """判据 E **不看**这一档：登记"它无界但持久化"没有回答"有没有人读这份数据"。

    这一条是这一档与基线最容易混的地方——基线冻的是"有没有界"，E 问的是"有没有人读"。
    合成模块里去掉那个读取方法（容器还在、三条腿还在、依据还在），必须仍然被 E 判红。
    """
    gate = _gate()
    unread = MONO_MODULE.replace(
        "    def is_revoked(self, jti):\n        return jti in self._revoked\n", "")
    assert unread != MONO_MODULE, "去掉读取方法的注入没生效，这条腿成了空转"
    src = _fixture(tmp_path, bounded=_entry(), demo=unread, monotonic=_mono_entry())
    assert gate.main([str(src)]) == 1
    out = capsys.readouterr().out
    assert "死写容器 af_demo.py::Revoked._revoked" in out, out

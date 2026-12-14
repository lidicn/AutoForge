# -*- coding: utf-8 -*-
"""AF-849 回归（flaky 收口）：AF-774 W1/W2 不得被同树 gate 锁串扰（并发跑批时 rc=3）。"""
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GATES = REPO / "gates.sh"


def _bash() -> str | None:
    for cand in (r"C:\Program Files\Git\bin\bash.exe", "/bin/bash", "/usr/bin/bash"):
        if Path(cand).is_file() or (not cand.startswith("C:") and Path("/bin").is_dir()):
            return cand
    return None


BASH = _bash()


def _msys(win_path: str) -> str:
    """Windows 路径 → Git-bash 认的 `/c/...` 形式（`C:\\`／`C:/` 会被它归一回默认 Temp）。"""
    p = str(win_path)
    return "/" + p[0].lower() + p[2:].replace("\\", "/")


def _msys_to_win(msys_path: str) -> str:
    """`/c/Users/...` → `C:\\Users\\...`（另一方向）。"""
    drive, rest = msys_path[1], msys_path[3:]
    return f"{drive.upper()}:\\" + rest.replace("/", "\\")


def _default_lock_dir() -> Path:
    """门禁在**默认环境**下会用的锁目录（= git-bash 的 `/tmp` = Windows 用户 Temp）。

    锁键 = `cksum <REPO 的 MSYS 路径>`（gates.sh:49），这里直接复算。
    实测（2026-12-14）：`TMPDIR=C:...\\Temp` 与不设 TMPDIR 落的是**同一个**物理目录，
    所以「默认锁目录」不能用 `tempfile` 去造——那正好是同一处。
    """
    repo_msys = subprocess.run([BASH, "-c", "pwd"], capture_output=True, text=True,
                               cwd=str(REPO)).stdout.strip()
    key = subprocess.run([BASH, "-c", "cksum"], input=repo_msys, capture_output=True,
                         text=True).stdout.split()[0]
    win_tmp = subprocess.run([BASH, "-c", 'cygpath -w "${TMPDIR:-/tmp}"'], capture_output=True,
                             text=True).stdout.strip()
    return Path(win_tmp) / f"af-gates-lock-{key}.d"


@pytest.mark.skipif(BASH is None, reason="本机没有 bash")
def test_af774_w1_isolates_itself_from_a_concurrent_gate_lock(tmp_path):
    """AF-849（2026-12-14）：全量跑时若同批 `gates.sh` 正持着同树的锁，AF-774 的 W1
    只设 GATES_PYTHON、不换 TMPDIR，门禁按设计**先撞锁退出 3** ⇒ W1 实得 3 而非 2
    （单跑本文件恒绿，并发/全量偶红）。修法：用例给**自己的物理独立 TMPDIR**。

    本条是这个修法本身的判据：**在「默认锁目录正被占着」的条件下**，
    ① 旧形状（不换 TMPDIR）必须实得 rc=3 —— 证明那个干扰真的存在且这条腿有牙；
    ② AF-774 的实际跑法（`_run_gates_without_python`）必须实得 rc=2 —— 证明修法接得住。
    """
    import importlib.util
    import shutil
    import tempfile as _tmpmod

    spec = importlib.util.spec_from_file_location(
        "af774", REPO / "tests" / "unit" / "test_af774_gates_diagnosis_gate_20261114.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    default_lock = _default_lock_dir()
    if default_lock.exists():
        pytest.skip(f"默认锁目录已被占（多半真有门禁在跑）：{default_lock}")
    default_lock.mkdir(parents=True)
    (default_lock / "holder").write_text("test", encoding="utf-8")
    try:
        old = subprocess.run(
            [BASH, "-c", f'GATES_PYTHON=definitely_no_such_python_zzz bash "{GATES}"'],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, cwd=str(REPO),
        )
        old_out = (old.stdout or "") + (old.stderr or "")
        assert old.returncode == 3, (
            f"前提不成立：持锁时旧形状应得 3（并发互斥），实得 {old.returncode}：{old_out[:200]}"
        )
        isolated = Path(tmp_path) / "gates-tmp"
        isolated.mkdir()
        orig = _tmpmod.TemporaryDirectory
        try:
            _tmpmod.TemporaryDirectory = lambda *a, **k: _Ctx(str(isolated))
            new = mod._run_gates_without_python()
        finally:
            _tmpmod.TemporaryDirectory = orig
        new_out = (new.stdout or "") + (new.stderr or "")
        assert new.returncode == 2, (
            f"修法没接住：持锁时 AF-774 的跑法仍被串扰，实得 {new.returncode}：{new_out[:200]}"
        )
        assert "不在 PATH" in new_out
    finally:
        shutil.rmtree(default_lock, ignore_errors=True)


class _Ctx:
    """最小 TemporaryDirectory 替身：`with … as tmp` 直接给固定路径（enter 不再建子目录）。"""

    def __init__(self, base_win: str):
        self.base_win = base_win

    def __enter__(self) -> str:
        # 与 `tempfile` 同形：建一个新的唯一子目录并返回（**Windows 形式**——`_run_gates_without_python`
        # 会自己再把它转成 MSYS 形式交给 TMPDIR；传 MSYS 形式进来它转不了）。
        # ⚠️ 先 mkdir 基目录：Windows 侧不认 `/c/...`，而 base 已是 Windows 形式。
        import tempfile as _t

        Path(self.base_win).mkdir(parents=True, exist_ok=True)
        return _t.mkdtemp(dir=self.base_win, prefix="af774-lock-")

    def __exit__(self, *exc) -> bool:
        return False

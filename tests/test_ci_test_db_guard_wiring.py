"""#1664：CI 接线 × 测试库护栏的契约守卫（PR 路径）。

背景：#1547 夜间 `backend-test` 被 `backend/tests/conftest.py` 导入期的
`db_url_guard` 拒载（`TEST_DATABASE_URL` 与 `DATABASE_URL` 同库 → pytest exit 4，
同 job 的 agent / 仓库级测试因 `if: success()` 全部 skipped）。接线本身已由
PR #1566 修好，但**该类回归在 PR 路径上仍零覆盖**——`pr-agent-tests` 与
`pr-migrate-empty-db` 都不 import `backend/tests/conftest.py`，`db_url_guard`
的单测又在只在夜间跑的 `backend/tests/core/` 下。

本文件把该契约锚在 PR 路径上，覆盖两个方向：

1. **护栏语义**：同库必须拒载、不同库放行、库名不含 test 必须拒载——直接测
   `db_url_guard` 纯函数（不 import conftest，故不触发 testcontainers）；
2. **CI 接线**：`ci.yml` 的 `backend-test` job 级 env **不得**出现 `DATABASE_URL`
   （它与 `TEST_DATABASE_URL` 同库，正是 #1547 的拒载成因），且 `TEST_DATABASE_URL`
   必须就位。

第 2 点是本文件的主力：它把「撤销 #1566 那一行」这类改动变成 PR 可拦的红灯，
而不是只能等下一次夜间全量。纯离线、无 docker、无 DB（见 tests/README 判据）。
"""
from __future__ import annotations

import importlib.util
import re

from tests.repo_scan import iter_scanned
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
GUARD_PATH = REPO_ROOT / "backend" / "core" / "db_url_guard.py"
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _load_guard():
    """按文件路径加载 db_url_guard，避免 import backend 包触发其它副作用。"""
    spec = importlib.util.spec_from_file_location("db_url_guard_under_test", GUARD_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["db_url_guard_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


_guard = _load_guard()

_SAME_DB = "postgresql+psycopg://postgres:postgres@localhost:5432/stability_test"
_OTHER_DB = "postgresql+psycopg://postgres:postgres@localhost:5432/stability_test_e2e"


class TestGuardSemantics:
    """护栏本身的行为（#1547 的直接成因）。"""

    def test_identical_runtime_url_is_rejected(self):
        """同库拒载——#1547 的报错本体。"""
        with pytest.raises(_guard.UnsafeTestDatabaseUrl, match="identical"):
            _guard.guard_test_database_url(_SAME_DB, runtime_database_url=_SAME_DB)

    def test_distinct_runtime_url_is_allowed(self):
        """不同库放行（库名含 test，满足隔离命名约定）。"""
        assert (
            _guard.guard_test_database_url(_OTHER_DB, runtime_database_url=_SAME_DB)
            == _OTHER_DB
        )

    def test_absent_runtime_url_is_allowed(self):
        """未提供运行时 URL 时不做同库判定——这正是 #1566 采用的 CI 接线形态。"""
        assert _guard.guard_test_database_url(_SAME_DB, runtime_database_url=None) == _SAME_DB
        assert _guard.guard_test_database_url(_SAME_DB, runtime_database_url="") == _SAME_DB

    def test_dbname_without_test_is_rejected(self):
        """库名不含 test → 拒载（隔离命名约定的另一半）。"""
        bad = "postgresql+psycopg://postgres:postgres@localhost:5432/stability_app"
        with pytest.raises(_guard.UnsafeTestDatabaseUrl, match="must contain 'test'"):
            _guard.guard_test_database_url(bad, runtime_database_url=None)

    def test_non_postgres_scheme_is_rejected(self):
        with pytest.raises(_guard.UnsafeTestDatabaseUrl, match="must be a PostgreSQL URL"):
            _guard.guard_test_database_url("mysql://u:p@h/db_test", runtime_database_url=None)

    def test_control_plane_loopback_is_rejected(self):
        """#2632 缺口③：本机是控制面时，loopback 的显式测试库就是生产实例。

        事故形态：`postgres@127.0.0.1:5432/stp_test`——库名含 test（过第 1 闸）、
        与运行时不同库（过第 2 闸），而本机 127.0.0.1:5432 就是生产 PG。
        """
        incident = "postgresql+psycopg://postgres:postgres@127.0.0.1:5432/stp_test"
        with pytest.raises(_guard.UnsafeTestDatabaseUrl, match="loopback"):
            _guard.guard_test_database_url(
                incident, runtime_database_url=None, on_control_plane_host=True
            )

    def test_loopback_allowed_when_not_control_plane(self):
        """CI/普通开发机（无 .env.backend）必须原样放行——否则 runner 全红。"""
        assert (
            _guard.guard_test_database_url(
                _SAME_DB, runtime_database_url=None, on_control_plane_host=False
            )
            == _SAME_DB
        )


def _backend_test_job_env_keys() -> set[str]:
    """取出 ci.yml 中 `nightly-backend-tests` job 的**job 级** env 键名。

    只解析缩进到 job 直属层级的 `env:` 块——步骤级 env（alembic migrate
    刻意注入 DATABASE_URL）不在其中，它们正是 #1566 的正确形态。
    """
    lines = CI_YML.read_text(encoding="utf-8").splitlines()
    try:
        start = next(i for i, ln in enumerate(lines) if re.match(r"^  nightly-backend-tests:\s*$", ln))
    except StopIteration:  # pragma: no cover - ci.yml 结构被改名时明确报错
        raise AssertionError("ci.yml 中未找到 nightly-backend-tests job（结构被改名？）") from None

    # job 块在下一个同为 2 空格缩进的键处结束
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if re.match(r"^  \S", lines[i]):
            end = i
            break

    keys: set[str] = set()
    in_env = False
    for ln in lines[start:end]:
        # job 直属的 `    env:`（4 空格）开启块；更深缩进属步骤级，不在此列
        if re.match(r"^    env:\s*$", ln):
            in_env = True
            continue
        if in_env:
            if re.match(r"^    \S", ln) and not ln.startswith("      "):
                in_env = False
                continue
            m = re.match(r"^      ([A-Z][A-Z0-9_]*):", ln)
            if m:
                keys.add(m.group(1))
    return keys


def _backend_test_step_env_keys(step_name: str) -> set[str]:
    """取出 `nightly-backend-tests` job 中指定 step 的**步骤级** env 键名（#1716）。

    为什么要补这一层：真正的失败条件是「import `backend/tests/conftest.py` 的进程里
    `DATABASE_URL` 与 `TEST_DATABASE_URL` 同库」——而 YAML 允许把 `DATABASE_URL`
    写在**步骤级** `env:`，job 级解析器完全看不到，守卫会静默放行、#1547 原样复发
    （实测：注入到 `Run backend tests` 步骤后守卫仍 7 passed，而
    `pytest backend/tests/` 立刻 exit 4）。

    解析按 `- name: <step_name>` 定位步骤块（6 空格缩进的 `- name:`），取其下
    8 空格 `env:` 直属的 10 空格键。
    """
    lines = CI_YML.read_text(encoding="utf-8").splitlines()
    try:
        job_start = next(i for i, ln in enumerate(lines) if re.match(r"^  nightly-backend-tests:\s*$", ln))
    except StopIteration:  # pragma: no cover
        raise AssertionError("ci.yml 中未找到 nightly-backend-tests job（结构被改名？）") from None

    job_end = len(lines)
    for i in range(job_start + 1, len(lines)):
        if re.match(r"^  \S", lines[i]):
            job_end = i
            break

    step_start = None
    for i in range(job_start, job_end):
        m = re.match(r"^      - name: (.*)$", lines[i])
        if m and m.group(1).strip() == step_name:
            step_start = i
            break
    if step_start is None:
        raise AssertionError(f"backend-test job 中未找到 step {step_name!r}（改名或删除？）")

    step_end = job_end
    for i in range(step_start + 1, job_end):
        if re.match(r"^      - name: ", lines[i]):
            step_end = i
            break

    keys: set[str] = set()
    in_env = False
    for ln in lines[step_start:step_end]:
        if re.match(r"^        env:\s*$", ln):
            in_env = True
            continue
        if in_env:
            if re.match(r"^        \S", ln) and not ln.startswith("          "):
                in_env = False
                continue
            m = re.match(r"^          ([A-Z][A-Z0-9_]*):", ln)
            if m:
                keys.add(m.group(1))
    return keys


CONFTEST = REPO_ROOT / "backend" / "tests" / "conftest.py"


class TestControlPlaneWiring:
    """#2632 缺口③：conftest 必须真的把控制面信号传进守卫。

    语义测试测不出「接没接线」——conftest 漏传参数时守卫默认 False，第 3 道闸
    静默失效且所有用例照样绿（与 #1716 同一类口子），故按源码断言接线的存在。
    """

    def test_conftest_passes_control_plane_signal(self):
        src = CONFTEST.read_text(encoding="utf-8")
        assert "control_plane_env_file_present(" in src, (
            "backend/tests/conftest.py 未调用 control_plane_env_file_present——"
            "循环依赖/参数被删会让「控制面 loopback 拒载」静默失效（#2632 缺口③）"
        )
        assert "on_control_plane_host=" in src, (
            "backend/tests/conftest.py 未把 on_control_plane_host 传给 "
            "guard_test_database_url，第 3 道闸不会生效"
        )


class TestReaderSurface:
    """#2794：`TEST_DATABASE_URL` 的读取面必须**显式**——新增即红。

    旧缺口：守卫只在 `backend/tests/conftest.py` 接线，而「谁还会读到这个变量」没有
    判据；将来新增一个会写库的入口（脚本/夹具）不会被任何检查看见。这里把「非测试
    模块的读取方」钉进登记表：新读取方要么接守卫，要么在表里写清只读理由。
    测试模块（`backend/tests/` 下）读取它只用于连通性判断，不直接建会话，故豁免。
    """

    #: 非测试模块的 `TEST_DATABASE_URL` 读取方 → 处置理由。
    _READERS_OUTSIDE_TESTS = {
        "backend/scripts/check_schema_sync.py": "只读诊断（schema 比对），不 TRUNCATE",
    }

    def test_readers_outside_tests_are_registered(self):
        pattern = re.compile(r'os\.(?:environ\.get|getenv)\(\s*["\']TEST_DATABASE_URL["\']')
        found: set[str] = set()
        # 扫描面 = 仓库跟踪内容（#2870）。原先的 REPO_ROOT.rglob 会把 `.wt/*` 里整仓副本
        # 读进来：本机 10 个 worktree = 60 项差异全来自副本 ⇒ 本机恒红、CI 恒绿，
        # 真回归与噪声不可分。
        for path in iter_scanned(
            (".py",), root=REPO_ROOT, exclude_prefixes=("backend/tests/", "tests/")
        ):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if pattern.search(path.read_text(encoding="utf-8", errors="ignore")):
                found.add(rel)
        assert found == set(self._READERS_OUTSIDE_TESTS), (
            "非测试模块读取 TEST_DATABASE_URL 的清单漂移——若新读取方会写库，"
            "必须接 guard_test_database_url；只读的在此登记理由。差异："
            f"{sorted(found ^ set(self._READERS_OUTSIDE_TESTS))}"
        )


class TestCiWiring:
    """ci.yml 接线契约——#1547 的防复发主守卫。"""

    def test_backend_test_has_no_job_level_database_url(self):
        keys = _backend_test_job_env_keys()
        assert "TEST_DATABASE_URL" in keys, "backend-test 必须提供 TEST_DATABASE_URL"
        assert "DATABASE_URL" not in keys, (
            "backend-test 的 job 级 env 不得提供 DATABASE_URL——它与 TEST_DATABASE_URL "
            "同库，会让 backend/tests/conftest.py 导入期触发 db_url_guard 同库拒载"
            "（#1547，pytest exit 4，同 job 后续测试全部 skipped）。确需 DATABASE_URL "
            "的步骤（alembic migrate / agent tests）请用步骤级 env 注入。"
        )

    def test_run_backend_tests_step_has_no_step_level_database_url(self):
        """#1716：步骤级注入同样会复发 #1547，必须一并断言。

        真正的失败条件是「import `backend/tests/conftest.py` 的进程里两库相同」，
        与该变量写在 job 级还是步骤级无关——只看 job 级会留下静默绕过的口子。
        """
        keys = _backend_test_step_env_keys("Run backend tests")
        assert "DATABASE_URL" not in keys, (
            "`Run backend tests` 步骤不得注入 DATABASE_URL——该步骤正是 import "
            "backend/tests/conftest.py 的进程，注入同库 URL 会触发 db_url_guard 拒载"
            "（#1547 原样复发，pytest exit 4）。job 级已不设该变量，此步骤无需它："
            "conftest.py 会在解析后把 os.environ['DATABASE_URL'] 覆盖为测试库。"
        )

    def test_run_backend_tests_step_is_locatable(self):
        """防止步骤解析静默失效（step 改名/删除后应明确报错，而非静默返回空集）。"""
        assert "DATABASE_URL" not in _backend_test_step_env_keys("Run backend tests"), (
            "Run backend tests 步骤解析异常"
        )
        # 该步骤当前无步骤级 env；解析器必须能定位到它本身（找不到会 raise）
        _backend_test_step_env_keys("Run backend tests")

    def test_ci_yml_is_parseable_and_job_found(self):
        """防止上面的结构解析静默失效（改名/重排后仍应找得到 job）。"""
        assert _backend_test_job_env_keys(), "backend-test job 级 env 解析为空，解析器已失效"

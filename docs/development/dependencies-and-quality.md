# 依赖与本地质量检查

本文记录依赖清单分工、锁文件更新和本地质量检查。测试命令与隔离数据库要求见
[`testing.md`](./testing.md)，CI 实际参数以 [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml)
为准。

## 后端依赖清单

| 文件 | 内容 | 使用方 |
|---|---|---|
| `backend/requirements.txt` | 仅运行时依赖 | 生产后端镜像 |
| `backend/requirements.lock` | 运行时依赖的精确版本与 hash | 生产镜像 `--require-hashes` 安装 |
| `backend/requirements-dev.txt` | 运行时依赖 + 测试、lint 工具 | 本地开发 |
| `backend/requirements-dev.lock` | 开发依赖的精确版本与 hash | CI |

本地追新使用：

```bash
pip install -r backend/requirements-dev.txt
```

需要与 CI 逐版本对齐时使用：

```bash
pip install --require-hashes -r backend/requirements-dev.lock
```

本地环境不一定比 CI 新；排查“本地绿、CI 红”时必须先比较实际工具版本。

修改 `requirements.txt` 或 `requirements-dev.txt` 后，必须按 lock 文件抬头命令在
Python 3.11 下重新生成对应 lock。日常重生成沿用已有 pin；只有有意刷新整个允许区间
时才使用 `--upgrade`。Dependabot PR 由 `regenerate-locks.yml` 调用
`scripts/ci/regenerate-lock.sh` 补齐 lock。

`tests/test_requirements_lock.py` 与 `tests/test_requirements_dev_lock.py` 校验 source/lock
同步；测试和 lint 依赖不得加入生产 `requirements.txt`。

### 依赖收敛台账（#739 面③）

两项已知的依赖收敛/跟踪项，完整判据、三阶段路径与出口见
[`2026-09-20-dependency-convergence-739.md`](../notes/process/2026-09-20-dependency-convergence-739.md)：

| 依赖 | 现状 | 触发条件（命中任一即评估/排期） |
|---|---|---|
| `xlwt` / `xlrd` | 生产使用面仅 `backend/services/dedup_{scan,extract}.py` 读写 `.xls`（merge 报告写回）；`xlwt` 自 2017 无维护；`openpyxl` 不能读写 `.xls` ⇒ 替换 = 产物格式迁移 | Toolkit 侧支持 `.xlsx` 产物 / 产线不再消费 `.xls` / 两库在目标 Python 上失效 |
| `apscheduler` | pin `>=4.0.0a6,<5.0`（4.x 仍为预发布） | 4.0 首个非预发布发布 / 使用面（执行器路由、动态作业、调度生命周期）出现缺陷或 CVE |

`tests/test_excel_dependency_inventory.py` 冻结 `xlrd`/`xlwt` 的**生产**使用面：新增耦合必须先更新
台账与迁移规划（测试夹具用这两个库不受限）。

## Lint 与本地门禁

- Ruff 与 ESLint 都是阻塞门禁，ESLint 使用 `--max-warnings 0`；
- Ruff 规则取向见 `ruff.toml`，实际 CI 参数见 workflow；
- 前端脚本以 `frontend/package.json` 为准；
- 本地使用[项目 Python 入口](local-development.md#项目-python-入口)运行 `scripts/run_gates.py check:quick|pr|full`；
- **新增门禁要写明它合并或替代了哪一条**（门禁预算，2026-09-25）：门禁多数是针对单次事故的
  正确回应，但总量只增不减时，治理面本身会变成没人能完整掌握的负担。新增门禁的 PR 描述回答
  「这条与哪条既有门禁同类、能否并入」；能用结构性规则覆盖的（如 `.importlinter` 的一条合约）
  优先于新写一个扫描脚本。每月结合 `tools/dev/structure_digest.py` 第 4 节看一次新增门禁，
  以及各门禁近 30 天是否拦截过真实问题，从未拦截的考虑合并或退役；
- **每个本地门禁都要回答「CI 对应物在哪」**（治理面 S5x，`GATE_TO_CI_ANCHOR`）：锚点登记
  `("ci.yml", "<step name>")`，step name 太通用时 pin 到 job——`("ci.yml", "<job>", "<step name>")`；
  有意仅本地（数据源只在本机）登记 `None` 并写理由。判据匹配的是**某 job 里真实的 step name**，
  且 `check:quick`/`check:pr` 成员的锚点必须落在 `pull_request` 事件可达的 job 里——注释、
  `run:` 命令体、夜间专用 job 的同名词都不算数（#2445：旧的 workflow 全文子串判据下，删掉
  PR 路径那一步仍然全绿）；
- `check:quick` / `check:pr` 首项是 `schema-at-head`（#1938）：比对代码 head
  与本地配置库的 `alembic_version`（`DATABASE_URL` 取自 ambient 环境 /
  `.env.backend` / `.env`）；未配置即跳过，未对齐即红——生产工作树 pull 到
  含新迁移的 main 后漏跑迁移会被这一项拦住；
- **alembic revision 不可变**（`check:pr` 的 `alembic-immutability`，CI 在 lint job，
  #2258 / #2046）：`backend/alembic/versions/*.py` 中**已合入 main** 的文件被改写/删除
  即红——停在该 revision 之后的库不会再执行被插入的祖先，而上面的 `schema-at-head`
  只做等值判定、判不出来。rechain 只应在**未发布**的 revision 上做；确需改写已合入的
  revision 时，同一 PR 必须附**重放迁移**（新增 revision 的 `down_revision` 指向被改写者，
  body 用「命中才写」的幂等自愈），门禁据此豁免。先例：#1717 为 `dd44ee55ff66` 补的
  `f6a5b4c3d2e1`；
- **另有五个门禁已进 `check:quick` / `check:pr` 成员表**（`#2659` 补齐——此前本节对它们
  0 命中，读者无法从本节得知其存在）：
  - **`layering`**（`check:pr`，#1519）：`backend/services/` 不得 import
    `backend.api.routes`——分层边界，防「服务层反向依赖路由层私有符号」；
  - **`orphan-models`**（`check:quick` + `check:pr`，#1890-B/#734）：`backend/models/` 下
    继承 `Base` 的模型类若在非 models/tests/alembic 范围**零引用**即红（幽灵模型）；
  - **`god-files`**（`check:quick` + `check:pr`，#736）：`CEILINGS` 所列文件的行数封顶，
    且是**棘轮**——下沉逻辑的同一 PR 应调小，**上调必须写明理由**；
  - **`prom-alerts`**（`check:pr`）：`tests/test_prometheus_alerts_contract.py`——
    告警规则契约（阈值/时间窗语义与文档一致）；
  - **`agent-tests-collect`**（`check:pr`）：以 `env -i` 裸环境**仅收集** Agent 测试
    （`--collect-only`），捕获「只在被污染的 ambient 环境里能 import」的收集期回归
    （#739 §1.1 的干净环境自闭环）；
- 验证顺序：Agent tests → TypeScript check → frontend build → 必要时 backend tests。
- **本机解释器比 CI 新，语法子集不对称**：CI 的 Python job（`lint` /
  `pr-compileall` / `pr-agent-tests` 及其并行子作业 / `pr-migrate-empty-db` 与后端测试 job）统一用
  Python 3.11，`ruff.toml` 亦 `target-version = "py311"`；`pr-agent-tests` 的前置子作业 `pr-agent-preflight`
  另有步骤在 3.10 下限解释器上导入安装器闭包并解析 Agent 依赖（版本与 `tools/site_config/preflight.MIN_PYTHON`
  一致，由 `tests/test_site_installer_python_floor.py` 与 `tests/test_agent_requirements_python_floor.py` 钉住，#2268 / #4011）；`pr-typecheck` 是
  前端 TypeScript 检查，不涉及 Python。本机 venv 是 3.13。3.12+ 才允许的写法（PEP 701 的同类型引号嵌套，如 `f"{item["k"]}"`）在 3.11
  直接是 `SyntaxError`——本机 `check:quick` 的 `compileall` 全绿、推上去必红。
  提交前用 CI 同版自查：

  ```bash
  docker run --rm --user "$(id -u):$(id -g)" -v "$PWD":/w -w /w python:3.11-slim \
    python -m compileall -q backend tools scripts tests
  ```

  `--user` 不是可选项：容器默认以 root 运行，会把宿主工作区里的 `__pycache__` 写成
  root 属主，之后本机 `check:quick` 的 `compileall` 门禁直接 `PermissionError` 红，
  清理还要 sudo（2026-09-17 在 worktree 内实测踩到，污染 206 个目录）。

  反向不对称也存在（个别 f-string 组合在 3.13 报错而 3.11 通过，实测见
  [2026-09-16 退役判据 note](../notes/process/2026-09-16-script-retirement-guard-and-executor.md)）；
  结论一样：**别在 f-string 里内嵌引号字典键，先取局部变量**。

- **门禁的「文件集」也是本地与 CI 的不对称面**（#2432）：`ip-leak` 一类基于
  `git ls-files` 的门禁，默认扫描集原先**只含已跟踪文件**——新文件在 `git add`
  之前对门禁完全失明，于是「本地 `check:quick` 全绿、推上去 CI `lint` 才红」在
  新文件上是**必然**而不是偶然。现默认集已改为「已跟踪 ∪ 未跟踪（仍排除
  `.gitignore` 命中项，避免读进 `.venv`/`node_modules`/`.wt` 并行 worktree）」。
  同一条不对称也可能出现在别的 `ls-files` 型检查上：**新文件的红线要在 `git add`
  之后本地复跑一次**，或直接把 CI 的调用姿势抄过来跑。

## 本地检查与 required CI

本节定义覆盖关系；成员与实际参数分别以 [`run_gates.py`](../../scripts/run_gates.py) 的
`PROFILES/GATES`、[CI workflow](../../.github/workflows/ci.yml) 和
[GitHub 托管的 CodeQL workflow](https://github.com/DUElost/stability-test-platform/actions/workflows/github-code-scanning/codeql)
为准，不用本地命令的 exit 0 推断服务器状态。

- `check:quick` 是快速反馈：静态/前端类型/语法/治理等检查；不运行 Agent 测试、
  空库迁移或 CodeQL，不能作为合入验收的充分条件。
- `check:pr` 是更完整的本地预检：叠加 Agent 测试与收集、迁移等检查；pytest 共用
  `scripts/run_pytest.py` 的内存保护。仍不是六项 required CI 的等价重放。
- required CI 是当前 PR head 的 `lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、
  `pr-agent-tests`、`pr-migrate-empty-db`。只有对应 head 的最终成功状态才算通过；
  排队、进行中、超时、调用失败、被跳过均不能写成通过。

本地 profile 对 lint/类型/语法有部分对应；CI 按 job 的锁定环境执行，项目 Python 入口
不会把本机解释器变成 CI 版本。`check:pr` 不包含 `repo-tests`，而 `pr-agent-tests` 通过并行子作业运行
根 `tests/` 离线子集（3 路分片）、`backend/agent/tests/`（2 路分片）、`agent-go` 与 3.10 下限/OpenAPI 校验；`pr-migrate-empty-db` 还有 PG 并发回归，本地 `pr-migrate` 不涵盖该部分。
CodeQL 由独立 workflow 承担，没有本地 profile 等价项；frontend build/vitest/全量 backend
也不因这六项成功而自动算已验收，按改动范围另跑。

`schema-at-head` 未配置隔离数据库、`pr-migrate` 无 Docker 时会明确跳过；这只说明当前
检查不可用，不证明库状态或迁移正确。不得为消除跳过而加载生产连接串。报告实际命令、
profile 和每项跳过/未跑原因，再读回当前 head 的 required checks；本文不新增 gate 或 profile。

## 空行污染

编辑器异常可能逐行插入空行。检查或清理：

```bash
python tools/dev/collapse-blank-pollution.py [--check] <file.py>
```

脚本只处理空行并用 AST 比对语义。CI 已阻塞检查；本地钩子为 **opt-in**，文件
存在不代表当前 Git 已启用。开发者选择启用后显式配置并自检：

```bash
.venv/bin/python tools/dev/check_git_hooks.py
git config --local core.hooksPath .githooks
.venv/bin/python tools/dev/check_git_hooks.py --self-test
```

状态与自检的权威语义见 [repository-workflow](./repository-workflow.md#git-hooks-的-opt-in-状态与自检)；
自检只写临时隔离仓库，不默认启用宿主 hooks，也不替代 CI。

事故背景见
[`2026-08-14-blank-line-pollution.md`](../notes/bug-fix/2026-08-14-blank-line-pollution.md)。

#!/usr/bin/env python3
"""STP 质量门禁单一入口：本地矩阵先行，CI 侧后续逐 job 接入对应 profile。

用法:
    python scripts/run_gates.py check:quick    # 最快一轮（静态 + 库对齐探针，含 knip）
    python scripts/run_gates.py check:pr       # 推送前默认：与 PR CI 现有检查逐项重叠
    python scripts/run_gates.py check:gov      # 治理面专项（结构 + skill 用量探针 + Harness 摄取矩阵）
    python scripts/run_gates.py check:full     # 夜间全量：main 全量 CI 的本地可跑部分
                                               # + 本机专属 gate（FULL_EXCLUDE 除外，#825）
    python scripts/run_gates.py --list

设计约束（与 ci.yml 现状一一对应，不改变任何门禁的语义）:
- 本地默认不跑 PG 套件 / vitest / build / docker —— 这些归 check:full，
  白天全量 CI 只在夜间出现（注意力优先）。pr-migrate 例外地进 check:pr：
  docker 可用则真跑、不可用显式 SKIP（#825——迁移回归是 PR 阶段唯一拦截点）。
- 每个 gate 顺序执行，失败即停（单人场景默认合理）。
- `schema-at-head`（#1938）是**部署态探针**而非 PG 套件：有 `DATABASE_URL`
  （ambient / `.env.backend` / `.env`）时比对代码 head 与库 `alembic_version`，
  未配置则 WARN 跳过——他机/工作树/CI 恒绿，本机（=生产控制面）不对齐即红。
  一次只读 SELECT、秒级，故进 quick/pr；与 #1882 的
  systemd 硬门禁、`check-deploy-source.sh` 构成同族三守卫。
- ruff 用当前解释器的 `python -m`，pytest 经 run_pytest.py 核实硬顶后内部
  使用当前解释器的 `-m pytest`，禁止在 gate 中直接裸跑 pytest。
- CI 侧尚未调用本脚本（接入见 docs/notes/process/2026-08-14-repo-gate-runner.md）；
  脚本不可变门禁的 base 由环境变量 STP_GATE_BASE_REF 覆盖（CI 用 PR base）。
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONTEND = os.path.join(ROOT, "frontend")
PY = sys.executable  # 用当前解释器跑 -m，规避 PATH 落到别的 python
PYTEST = f"{shlex.quote(PY)} {shlex.quote(os.path.join(ROOT, 'scripts/run_pytest.py'))}"
BASE_REF = os.environ.get("STP_GATE_BASE_REF", "origin/main")

# PG 门禁（backend-tests / integration）不传 env：本地由 conftest 走
# testcontainers 隔离库（或本地配置），CI 侧由 job 级 env 自行设置。
# 曾经的 AGENT_TEST_ENV（注入 TESTING/JWT_SECRET_KEY/DATABASE_URL 给 agent-tests）
# 已随 #2428 删除：那层注入正是遮蔽「agent 套件依赖 ambient 凭据」的机制本身。

# 顺序即执行顺序；check:full = 全部按此顺序。
GATES = {
    # 扫描集含 tests/（根目录契约测试）——此前只在 backend/tools/scripts 上跑，
    # 根 tests/ 的 lint 债因此长期不可见（#2535 清了三处才补上这一步）。
    # 与 ci.yml 的 Ruff step 保持逐字一致（gate-parity）。
    "ruff": (
        f"{PY} -m ruff check backend/ tools/ scripts/ tests/",
        ROOT,
        None,
    ),
    "eslint": (
        "npm run lint -- --max-warnings 0",
        FRONTEND,
        None,
    ),
    "tsc": (
        "npm run type-check",
        FRONTEND,
        None,
    ),
    "knip": (
        "npm run knip",
        FRONTEND,
        None,
    ),
    # 分层门禁：仓库根 .importlinter 的 import 边界合约（C1 分层 / C2 services 不依赖
    # HTTP / C3 控制面不进 agent / C4 core 不依赖 web 框架 / C5 services 无环），
    # 取代原 check_layering.py（#1519 单条规则，已被 C1/C2 覆盖）。纯静态、<1s；
    # --no-cache 避免在仓库根留下 .import_linter_cache。CI 对应物=ci.yml lint job「分层检查」。
    "layering": (
        f'{PY} -c "from importlinter.cli import lint_imports_command as c; c([\'--no-cache\'])"',
        ROOT,
        {"PYTHONPATH": ROOT},
    ),
    # 孤立 ORM 模型挂载门禁（#1890-B / #734）：模型类零消费方即红（幽灵模型的
    # 镜像形态）。纯 AST/文本扫描、毫秒级；--self-test 红绿双向自证。
    "orphan-models": (
        f"{PY} tools/dev/check_orphan_models.py",
        ROOT,
        None,
    ),
    # 代码↔库对齐探针（#1938，承接 #1882）：pull 到含新迁移的 main 后漏跑迁移
    # 即半部署态——本机 routine 门禁此前全绿放行（2026-09-14 心跳 500 事故）。
    # 有 DATABASE_URL 才比对（ambient / .env.backend / .env），未配置 WARN
    # 跳过；profile 列表置首位做 fail-fast。
    "schema-at-head": (
        f"{PY} tools/dev/check_alembic_at_head.py",
        ROOT,
        None,
    ),
    # 环境变量清单漂移门禁（#737 文档切片）：代码新增 `os.getenv` 读取名而
    # docs/development/environment-variables.md 的生成附录未刷新即红；命令内
    # 串 self-test（红绿自证）后跑 --check。
    "env-inventory": (
        f"{PY} tools/dev/env_inventory.py --self-test && "
        f"{PY} tools/dev/env_inventory.py --check",
        ROOT,
        None,
    ),
    # env **键集**漂移：真身 vs 入库模板（只读键名，不读值）。补的是「生产 env 真身
    # 无备份、丢失后无从判断缺什么」这个可观测性缺口——本门禁不要求真值可恢复，只要求
    # 缺键这件事本身是机器可判的事实。self-test 先行（同 env-inventory 的形状）。
    # 定位不到真身时脚本自身返回 0（CI runner / 开发机没有生产 env，属正常形态）。
    "env-key-drift": (
        f"{PY} tools/dev/check_env_key_drift.py --self-test && "
        f"{PY} tools/dev/check_env_key_drift.py --check",
        ROOT,
        None,
    ),
    # 扫描集含根 tests/（#2535 之后的同批收口）：此前只在 backend/tools/scripts 上跑，
    # 根 tests/ 的语法错误在 check:quick 里看不见（实测：注入语法错误后旧命令仍绿）。
    "compileall": (
        f"{PY} -m compileall -q backend/ tools/ scripts/ tests/",
        ROOT,
        None,
    ),
    # 同上：`tests` 已加入 find 列表（此前只在 backend/tools/scripts/frontend/src 上跑，
    # 实测把一个空行率 49% 的文件放进 tests/ 时旧命令零命中）。
    "pollution": (
        "find backend tools scripts frontend/src tests -type f "
        "\\( -name '*.py' -o -name '*.ts' -o -name '*.tsx' -o -name '*.js' -o -name '*.jsx' \\) "
        "-not -path '*/resources/*' -not -path '*/__pycache__/*' -not -path '*/node_modules/*' "
        f"| xargs {PY} tools/dev/collapse-blank-pollution.py --check -q",
        ROOT,
        None,
    ),
    # ADR-0033 D2：Tool Contract **fixture 自检**（#3094 如实命名）：本 gate 只证
    # 验证器红绿可测 + fixture 自身合规；真实新族 entrypoint 的契约验证未接线，
    # 触发器 = 首个 kind=tool 族按 ADR-0033 D2 契约登记进 tool_manifest.json
    # 时，同 PR 对其接 --entrypoint（#3075 Package Store 准入的正主）。
    "tool-contract-fixture": (
        f"{PY} tools/dev/verify_tool_contract.py --self-test && "
        f"{PY} tools/dev/verify_tool_contract.py",
        ROOT,
        None,
    ),
    # ADR-0051 D8：过渡登记簿——lint + 到期执法（due 过了仍 active 即红；exit 锚必须可解析）。
    "transitions": (
        f"{PY} tools/dev/check_transitions.py --self-test && "
        f"{PY} tools/dev/check_transitions.py",
        ROOT,
        None,
    ),
    # ADR-0075 D5：V2 跨语言 Protobuf 契约漂移守卫（contracts/proto/agent_v2.proto ↔ backend/core/proto_v2）。
    "proto-drift": (
        f"{PY} tools/dev/gen_proto_v2.py --self-test && "
        f"{PY} tools/dev/gen_proto_v2.py --check",
        ROOT,
        None,
    ),
    # ADR-0074 D2：控制面同步 DB 调用面静态棘轮（严禁新路由/服务引入 SessionLocal / get_db / sync engine）。
    "sync-db-ratchet": (
        f"{PY} tools/dev/check_sync_db_ratchet.py --self-test && "
        f"{PY} tools/dev/check_sync_db_ratchet.py",
        ROOT,
        None,
    ),
    # ADR-0078 D1：FastAPI OpenAPI 3.1 唯一契约与 openapi-typescript 自动生成零漂移守卫。
    "openapi-drift": (
        f"{PY} tools/dev/export_openapi.py --self-test && "
        f"{PY} tools/dev/export_openapi.py --check --require-live --require-ts",
        ROOT,
        None,
    ),
    # ADR-0033 Phase B（#3075）：tool_manifest 唯一事实源的 schema lint +
    # append-only（退役仅 retired 单向翻转；artifact 布局=C4；契约字段禁混装=C5）。
    # ADR-0051 Phase 2a：平台脚本版本目录 ⇄ 包登记的等价检查并入本门禁（重建 sha ==
    # 登记 sha；未登记 / 幽灵条目红），不另立 gate（D8 治理面做减法）。
    # B4/G2（#3321 / #3601 v1.1 C1）：资源 authority 离线守卫并入本门禁——四专项
    # APK 默认根、工具包根、包内伴随文件与 import/schema/部署源的有限 AST 溯源；
    # --base 只做增量防新增与 legacy 例外防扩张，全量 census 恒定执行。
    "tool-manifest": (
        f"{PY} tools/dev/check_tool_manifest.py --self-test && "
        f"{PY} tools/dev/check_tool_manifest.py --base {BASE_REF} && "
        f"{PY} tools/dev/check_script_packages.py --self-test && "
        f"{PY} tools/dev/check_script_packages.py && "
        f"{PY} tools/dev/check_resource_anchors.py --self-test && "
        f"{PY} tools/dev/check_resource_anchors.py --base {BASE_REF}",
        ROOT,
        None,
    ),
    # alembic revision 不可变门禁（#2258，承接 #2046）：已合入 main 的 revision 被
    # 改写/删除即红——停在其后的库不会再执行被插入的祖先，而 check_alembic_at_head
    # 只做等值判定、判不出来。唯一豁免 = 同一 diff 为被改写者附了重放迁移（#1717 形态）。
    "alembic-immutability": (
        f"{PY} tools/dev/check_alembic_revision_immutability.py --self-test && "
        f"{PY} tools/dev/check_alembic_revision_immutability.py --base {BASE_REF}",
        ROOT,
        None,
    ),
    # 差异面不变量检查（#855 收口，覆盖图 §7.1 的差集收缩）：context-only
    # 不变量中可静态判定子集的「新增行」检查——S11 的产物侧对偶。
    # 2026-09-07 升格 BLOCK（违规 exit 1；--advisory 留痕放行）：精度以全库
    # 枚举静态验证（观察期对差异面 gate 结构性失效，见该脚本抬头），
    # CI 对应物=ci.yml lint job「差异面不变量检查」step。
    "invariant-diff": (
        f"{PY} tools/dev/check_invariant_diff.py --base {BASE_REF}",
        ROOT,
        None,
    ),
    # 治理面结构门禁（synthesis C-G1 L0）：@import 行内失效等事故的确定性拦截。
    # 纯文本检查、毫秒级；--self-test 正反样例自证见该脚本抬头。
    # S15⑦/③ diff 通道（#3093②/#3204）：base 由 STP_GATE_BASE_REF 覆盖
    # （CI 用 PR base）；base 不可得时工具自行降级并打印射程 NOTE。
    "gov-surface": (
        f"{PY} tools/dev/check_governance_surface.py --check --base {BASE_REF}",
        ROOT,
        None,
    ),
    # Execution Registry 自测（ADR-0034 P1，execution-contract.md §2-§5 纯函数）：
    # 离线红绿双向（scope/overlap/真值表/codec/原子写）；不触网、不写真实 registry。
    "ai-work": (
        f"{PY} tools/dev/ai_work.py --self-test",
        ROOT,
        None,
    ),
    # 函数体局部 import 棘轮（#738）：函数体内 import 总数不得超过基线（只降不升）。
    # 局部 import 常被用来绕开循环依赖——能把代码跑起来，但依赖关系藏进运行时，
    # 分层/依赖图类门禁都看不见。毫秒级纯 AST 读；--self-test 四态自证。
    "inner-imports": (
        f"{PY} tools/dev/check_inner_imports.py --self-test && "
        f"{PY} tools/dev/check_inner_imports.py",
        ROOT,
        None,
    ),
    # 上帝文件行数封顶棘轮（#736）：超限/条目过期 → 红；毫秒级纯读。
    # 棘轮语义（只许下调、上调须写明理由）与基线见该脚本抬头。
    "god-files": (
        f"{PY} tools/dev/check_god_files_ceiling.py --self-test && "
        f"{PY} tools/dev/check_god_files_ceiling.py",
        ROOT,
        None,
    ),
    # Harness 摄取矩阵探针（ADR-0034 P2 验收/#855-b 落地）：黑盒双题探针 +
    # EXPECTED 偏离检测（行为漂移监测，含 #857 上游修复对照行）。真实 LLM
    # 会话分钟级 × 外部依赖——仅 check:gov 手跑，不进 quick/pr/full
    # （FULL_EXCLUDE 同步排除，#1046——此前 check:full 实际会跑到本 gate）。
    "harness-ingest": (
        f"{PY} tools/dev/harness_probe.py",
        ROOT,
        None,
    ),
    # P3 drift gate（ADR-0034 §2.7 P3）：freshness/declaration-drift/coverage-mismatch/
    # overlap 顶层 hint，**advisory 不阻塞**（exit 0）——只在 check:full（夜间全量）
    # 留痕输出；不进 quick/pr（守合入路径 ~2min 注意力预算）。转 required 须独立裁决。
    "ai-drift": (
        f"{PY} tools/dev/ai_work.py drift",
        ROOT,
        None,
    ),
    # pr-migrate-empty-db 本地等价（#825/#644）：docker 可用则真跑（空库 alembic
    # upgrade head + ORM schema 比对，postgres:16 一次性容器）；docker 不可用则
    # 显式 SKIP（exit 0 并注明）——推送前能拦迁移回归的环境拦，拦不了的不假绿。
    # 正反样例自证：--self-test
    "pr-migrate": (
        f"{PY} tools/dev/check_pr_migrate.py",
        ROOT,
        None,
    ),
    # public 仓库内网主机地址扫描（#538/#550/#557 收尾）：纯文本正则、秒级。
    # 只拦四段齐全的具体主机地址，CIDR 网段常量与标准地址放行；
    # ADR-0020 脚本目录 / 已锁定迁移 / 测试夹具走白名单。
    # 正反样例自证：--self-test
    "ip-leak": (
        f"{PY} tools/dev/check-internal-ip-leak.py --check -q",
        ROOT,
        None,
    ),
    # Prometheus 告警规则契约（#1257/R14-F11）：规则选择器与 backend 指标
    # 注册表逐条比对——未知指标/标签、直方图裸用基础名即红；promtool 可用时
    # 追加场景触发测试（无 promtool 的机器该子项 skip，结构层恒跑）。
    "prom-alerts": (
        f"{PYTEST} tests/test_prometheus_alerts_contract.py -q",
        ROOT,
        None,
    ),
    # skill 用量探针（防建而不用，#2785 多源化+分型）：强信号=Claude Skill
    # 工具调用（判洞唯一依据），弱信号=Codex 读取会话（仅作删留裁决上下文）；
    # HOLLOW 观察窗按 frontmatter type 分型：persistent 14 天 / event 60 天。
    # 空洞处置二选一：删 skill 或改写触发词使其真实可命中；--self-test 先行
    # 红绿自证扫描与判洞逻辑本身。
    # （gov-evals 行为 eval 已于 2026-09-06 移除——S11 锚点承接不变量保全，
    #   残余缺口见 #855 与 docs/notes/simplification/2026-09-06-gov-eval-l1-removal.md）
    "gov-skills": (
        f"{PY} tools/dev/skill_usage_report.py --self-test && "
        f"{PY} tools/dev/skill_usage_report.py --strict",
        ROOT,
        None,
    ),
    # #739：agent 测试的环境自闭环——剥离全部环境变量（含 JWT_SECRET_KEY /
    # DATABASE_URL）后只做 --collect-only，秒级。
    #
    # 能力边界（#739 残余复核，2026-09-17 实测）：**本 gate 已拦不住「agent 测试
    # import 控制面」**——conftest 在收集期就 setdefault 了 DATABASE_URL /
    # JWT_SECRET_KEY（#2428，有意为之），越界 import 因此能正常完成收集
    # （实测：注入 `import backend.api.routes.agent_api` 后仍 2130 全收集通过）。
    # 它现在拦的是「与 env 无关的 import 期失败」（缺依赖、语法/导入链断裂）。
    # agent **生产代码**的 import 边界由静态守卫
    # tests/test_agent_import_boundary.py 钉住（不依赖运行时表现）；
    # agent **测试**侧的控制面 import 已清零（#739 面① 两批：迁移 12 + 就地解耦 2；
    # 终态守卫见 tests/test_agent_test_import_ratchet.py），见 backend/agent/AGENTS.md。
    # CI 对应物=ci.yml pr-agent-tests job「Collect agent tests in clean env」step。
    "agent-tests-collect": (
        f'env -i PATH="$PATH" PYTHONPATH=. {PYTEST} '
        "backend/agent/tests/ --collect-only -q",
        ROOT,
        None,
    ),
    # #2428：这里**不再注入** AGENT_TEST_ENV。agent 套件的 env 边界归它自己的
    # `backend/agent/tests/conftest.py` 所有（#1295 的 DATABASE_URL 同形）；由 gate
    # 代注入等于替套件把缺口遮掉——本地缺 env 时红 23 例、CI 却全绿，两边都读不到真话。
    # 改成与上面 agent-tests-collect 同口径的 `env -i` 真跑：CI 对应物=ci.yml
    # pr-agent-tests 的「Run agent tests」step，二者一致性由
    # tests/test_agent_env_selfsufficiency.py 守。
    "agent-tests": (
        f'env -i PATH="$PATH" PYTHONPATH=. {PYTEST} backend/agent/tests/ -q',
        ROOT,
        None,
    ),
    # ── 以下仅 check:full ──
    "backend-tests": (
        f"{PYTEST} backend/tests/ -v",
        ROOT,
        None,
    ),
    "integration": (
        f"{PYTEST} "
        "backend/tests/integration/test_main_chain_happy_path.py "
        "backend/tests/integration/test_pending_timeout_socketio.py "
        "backend/tests/integration/test_plan_chain_e2e.py "
        "backend/tests/test_seed_and_smoke.py -v",
        ROOT,
        None,
    ),
    # 根 tests/ 离线子集（#1569）：与 ci.yml pr-agent-tests 的「Run repo-level
    # tests」step 同口径——排除真实起 testcontainer 的文件
    # （test_alembic_upgrade.py / test_script_seed_governance.py /
    # test_diag_readonly_role_pg.py / test_seed_default_params_face_3289.py /
    # test_disarm_guard_migration_3752.py，
    # 无 docker 会硬失败，归夜间 backend-test）。本地与 CI 取同一集合，避免
    # 口径漂移造成的「本地绿、CI 红」。名单与 ci.yml 的对应关系由
    # tests/test_offline_subset_guard.py 守（#1707）。
    "repo-tests": (
        f"{PYTEST} tests/ -q "
        "--ignore=tests/test_alembic_upgrade.py "
        "--ignore=tests/test_script_seed_governance.py "
        "--ignore=tests/test_diag_readonly_role_pg.py "
        "--ignore=tests/test_seed_default_params_face_3289.py "
        "--ignore=tests/test_disarm_guard_migration_3752.py",
        ROOT,
        None,
    ),
    "vitest": (
        "npx vitest run",
        FRONTEND,
        None,
    ),
    "frontend-build": (
        "npm run build",
        FRONTEND,
        None,
    ),
    "docker-build": (
        "docker build -f Dockerfile.backend -t stability-backend . && "
        "docker build -f Dockerfile.frontend -t stability-frontend .",
        ROOT,
        None,
    ),
}

PROFILES = {
    "check:quick": [
        "schema-at-head", "env-inventory",
        "ruff", "eslint", "tsc", "knip", "compileall", "layering", "orphan-models",
        "gov-surface", "ai-work", "god-files", "inner-imports",
        "tool-contract-fixture", "tool-manifest", "transitions", "proto-drift",
        "sync-db-ratchet", "openapi-drift",
    ],
    "check:pr": [
        "schema-at-head", "env-inventory",
        "ruff", "eslint", "tsc", "knip", "compileall", "layering", "orphan-models",
        "pollution", "tool-contract-fixture",
        "tool-manifest",
        "alembic-immutability", "invariant-diff",
        "gov-surface", "ip-leak", "prom-alerts", "agent-tests-collect", "agent-tests",
        "pr-migrate", "god-files", "inner-imports", "transitions", "proto-drift",
        "sync-db-ratchet", "openapi-drift",
    ],
    # 治理面专项：结构门禁 + skill 用量探针 + Harness 摄取矩阵（手跑，分钟级）
    "check:gov": ["gov-surface", "gov-skills", "harness-ingest"],
    # check:full = main 全量 CI 的本地可跑部分 + 本机专属 gate，但排除
    # 数据源物理仅在本机的 gate（#825：他机跑 check:full 不得确定性红灯）
    # 与须手跑外部依赖的 gate（#1046）。gov-skills 依赖本机会话转录
    # （~/.claude + ~/.codex，缺源自动跳过但判洞失义）；
    # harness-ingest 每形态一次真实非交互 LLM 会话（分钟级 × 外部依赖），
    # 仅 check:gov 手跑；ai-drift 在无 registry 数据的机器上 no-op 绿，故保留。
    "check:full": None,  # = 全部 GATES - FULL_EXCLUDE，按 GATES 顺序
}

# 显式排除表（#825/#1046）：仅本机数据源/他机必红/须手跑外部依赖的 gate
FULL_EXCLUDE = {"gov-skills", "harness-ingest"}


def resolve_gate_names(profile: str) -> list[str]:
    """profile → 实际执行的 gate 名列表（check:full 由 GATES − FULL_EXCLUDE 构造）。

    #2030：main() 与接线守卫测试共用本函数——守卫此前自行重算同一表达式，
    「check:full 会跑 schema-at-head」的断言由上一行蕴含、不能独立失败。
    """
    return PROFILES[profile] or [g for g in GATES if g not in FULL_EXCLUDE]


def run_gate(name: str, cmd: str, cwd: str, env: dict | None) -> bool:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    print(f"\n== {name} ==", flush=True)
    proc = subprocess.run(cmd, shell=True, cwd=cwd, env=full_env)
    return proc.returncode == 0


def main() -> int:
    if "--list" in sys.argv:
        for profile, gate_names in PROFILES.items():
            print(f"{profile} -> {gate_names or 'all gates'}")
        return 0
    profile = next(
        (arg for arg in sys.argv[1:] if arg.startswith("check:")),
        "check:pr",
    )
    if profile not in PROFILES:
        print(f"unknown profile: {profile}", file=sys.stderr)
        return 2
    gate_names = resolve_gate_names(profile)
    for name in gate_names:
        cmd, cwd, env = GATES[name]
        if not run_gate(name, cmd, cwd, env):
            print(f"\n[FAIL] {name} ({profile})", file=sys.stderr)
            return 1
    print(f"\n[OK] {profile} ({len(gate_names)} gates)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

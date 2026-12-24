# 设备租约与归还欠账并发状态机形式化模型检查试点（P3）

Status: implemented
Class: testing

## Decision

针对 STP 历史上并发交错代价最高的「单设备租约 × 归还欠账 × 退役/复役 × 迟到确认」（ADR-0019 / ADR-0057 / ADR-0061 D5）状态机，试点落地一套**零外部依赖、本机与离线 CI 100% 可复跑**的形式化模型检查闭环：

1. **显式状态空间模型检查器 `tools/dev/verify_device_lease_model.py`**：
   - 采用纯 Python 标准库 BFS 穷举全部可达状态与并发动作交错（有界范围：单设备、2 个义务族、最多 2 轮 Job、`MAX_GEN=5`），核验 6 条核心安全不变量（`I1` 互斥一致、`I2` 退役无活跃租约、`I3` 在役有债必有盾、`I4` 无债不留幽灵欠账租约、`I5` 令牌单调防旧写、`I6` 紧急释放不绕过欠账保护）；
   - 违例时自动回溯并打印最短反例路径；支持 `--mermaid` 输出抽象状态转移图（`stateDiagram-v2`）；
   - 内置 `--self-test` 跑 5 组关键防线故障注入变异体（移除 `acquire_lease` 退役 CAS、移除 `unretire` 欠账恢复、移除 `JOB→DEBT` 代次递增、移除清偿后释租、移除紧急释放欠账守卫），证明每条安全属性均能抓到真实缺陷；
   - 文件头记录 `SYNC_COMMIT` 与 `COVERED_SOURCE_ANCHORS`，防模型与真源代码悄然脱节。
2. **离线回归套件 `tests/test_device_lease_formal_model.py`**：
   - 将全量 BFS 穷举、5 组故障注入红/绿自证、Mermaid 输出与 AST 真源函数符号漂移检查纳入根目录 `tests/`。
3. **显式项目验证 Skill `.claude/skills/verify-device-lease-model/SKILL.md`**：
   - 设置 `disable-model-invocation: true`（零常驻上下文税），写明覆盖范围、6 条不变量的人类可读事故后果、漂移核对命令与更新 `SYNC_COMMIT` 流程。

## Alternatives

- **使用外部 TLA+（`tla2tools.jar` + JVM TLC）建模**：否决——当前仓库与离线 CI 未预装 `tla2tools.jar`；强依赖手工下载 jar 包会造成 CI 跑不到、开发机易缺环境，重复「建而不用」风险。纯标准库 BFS 模型检查器在百毫秒级即可穷举全部有界交错并直接随 `pytest` 每次运行。
- **使用 `hypothesis` 模糊状态机测试**：否决——项目环境未安装 `hypothesis`，且随机采样不如确定性 BFS 穷举在几千状态的小模型上完备、可复现。

## Verification

- `./scripts/project_python.sh tools/dev/verify_device_lease_model.py --self-test` → `[OK] self-test 通过：基线穷举 102 状态 / 307 转移零违例，5 组故障注入均命中预期不变量`
- `./scripts/project_python.sh tools/dev/verify_device_lease_model.py --mermaid` → 输出合法 `stateDiagram-v2` 抽象状态转移图
- `./scripts/project_python.sh scripts/run_pytest.py tests/test_device_lease_formal_model.py tests/test_source_scan_anchor_ratchet.py tests/test_doc_search.py -q` → **25 passed**
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py` → 通过（4907 个文件无真实内网主机地址）
- `./scripts/project_python.sh tools/dev/check_governance_surface.py --check --base origin/main` → OK（S1–S15、S5x 阻塞项全绿）
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`**（worktree 未配 `DATABASE_URL`，`schema-at-head` 按契约 WARN 跳过）
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）

## Revisit

- 当 `lease_manager.py`、`device_return.py`、`device_retirement.py` 或 `device_lease_emergency_release.py` 发生状态机语义演进时，运行 `/verify-device-lease-model` 同步模型并前移 `SYNC_COMMIT`；
- 若后续需要验证**多设备跨表死锁**或更大规模的 V2 六阶段工作流（ADR-0073）状态机，可沿用本套「纯标准库有界 BFS + 故障注入自证 + 项目验证 Skill」模板独立建模型，不混入单设备租约模型。

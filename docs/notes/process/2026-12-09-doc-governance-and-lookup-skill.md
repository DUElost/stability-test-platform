# 文档治理：无价值文件清理、导航索引预算与逻辑分层检索 Skill

Status: implemented
Class: process

检索词：文档治理、文档膨胀、DOC-MAP、adr README、S6 预算、doc_search、doc-lookup、逻辑分层、检索 skill。

## Decision

针对仓库 `docs/` 文件数膨胀（2,146 文件）、导航索引演变为巨型编年史（`docs/adr/README.md` 80.4 KB、`docs/DOC-MAP.md` 39.0 KB）导致 AI 会话上下文浪费与检索迷失的问题，实施四步非破坏性治理（保留全部有效 bugfix 追溯与 `docs/reviews/` 历史代码快照，不做一刀切物理冷热搬迁）：

1. **清理确认的无价值文件与一次性二进制证据包**：
   - 删除纯工作站桌面端无关事故 `docs/operations/incident-2026-11-30-chatgpt-desktop-new-chat-hang.md` 并同步清理 `docs/operations/README.md`；
   - 删除 0 引用孤儿静态原型目录（`docs/design/plan-execute-ux-preview/`、`docs/reviews/mockups/2026-08-28-ai-assistant/`）与行政申报书（`docs/archive/innovation-project-*`）；
   - 删除已完结 PR 的一次性二进制验收截图与日志目录（`docs/notes/feature/evidence/pr3705-r1-*`、`docs/notes/feature/2026-10-20-b6-u6-browser-evidence/`），保留对应验收 Note 正文并更新链接说明，确保 S2 门禁全绿。
2. **导航索引去编年史化与 S6 硬预算门禁**：
   - 瘦身 `docs/adr/README.md`（80.4 KB → 19.7 KB）与 `docs/DOC-MAP.md`（39.0 KB → 5.4 KB）：索引只保留当前状态、规范位版本号与一句话要点，历史版本演进留在各 ADR 正文与 git 历史；
   - 在 `tools/dev/check_governance_surface.py` S6 中纳入 `docs/DOC-MAP.md`、`docs/adr/README.md`、`docs/README.md` 体积预算，并新增 `check_index_row_budget()`（单行上限 420 bytes）与红绿双向自测。
3. **建立零外部依赖的逻辑分层检索引擎 `tools/dev/doc_search.py`**：
   - 纯 Python stdlib + 当前用户独占目录（`$XDG_CACHE_HOME/stp-doc-search` 或 `~/.cache/stp-doc-search`，目录 `0700` / 文件 `0600`）SQLite 增量缓存（不污染工作树、防共享 `/tmp` 泄露未提交文档正文），自动解析全仓 Markdown 建立 L1（现行权威）/ L2（变更与事故追溯）/ L3（历史快照、评审与未定稿设计草案）/ L4（归档与已取代）四层视图；
   - 识别 `docs/design/` 显式状态（按状态行主词优先，将「设计草案」归 L3、将「历史记录 / 已由…取代」与 `docs/operations/` 头部 `> **已过期**` 声明降 L4）、支持 `Superseded by [ADR-xxxx](...)` 英文链接、`/issues/<N>` URL 与 Note 文件名 `-<N>.md` 后缀反查；
   - 缓存读取用 `contextlib.closing` 管理连接，坏缓存降级捕获 `(sqlite3.Error, json.JSONDecodeError, TypeError, KeyError, OSError)`；拦截 `limit <= 0`；`--audit` 新增 L1 导语疑似过期/取代措辞巡检。
   - 支持 `current` / `trace` / `review` / `all` 四模式检索、`--class`/`--issue`/`--file`/`--since`/`--status`/`--include-archived` 过滤、多层级均衡配额、`--audit` 体检与 `--self-test` 自测，配套单元测试 `tests/test_doc_search.py`。
4. **落地专用检索 Skill `.claude/skills/doc-lookup/SKILL.md`**：
   - 经 `.agents/skills` 软链共享给多 Harness，规范“先定意图选模式 → 先看卡片再精读 → L2/L3 结论须回源码核验 → 写前查重防碎片”的检索闭环；文案按 `docs/development/writing-conventions.md`（ADR-0059）编写并自查。
5. **C 类 Agent Note 元数据状态校准（后续独立收口）**：
   - 逐篇对照现行代码、ADR 头部、CI workflow 与 GitHub Issue 状态核验全部 69 份非 `implemented`/`legacy` 的 Note（52 份 `proposed`、11 份 `preview`、5 份 `accepted`、1 份 `in progress`）：将其中 **64 份**已实证落地的条目校准为 `Status: implemented`（8 份原起草/预览快照文首加一行 `状态校准（2026-12-09）` 引用块保留历史正文原貌），避免检索时将已合入特性误报为未落地草案；
   - 保留 **5 份**确属未完结提案或活台账为 `Status: proposed`（`2026-09-03-platform-risk-register.md`、`2026-09-15-center-storage-and-merge-locus-proposal.md`、`2026-09-20-device-quarantine-proposal.md`、`2026-09-15-device-log-flow-issue-backlog.md`、`2026-09-20-dependency-convergence-739.md`）；另经核对 `docs/acceptance/2026-plan-c-sprint4-real-device.md` 仅 2 步被 #213 取代、其余仍为历史验收记录，维持原样。

## Alternatives

- **方案 A：将 `docs/notes/` 与 `docs/reviews/` 剥离至外部 Obsidian + MCP Server** — 放弃。对于“控制文档膨胀与防 AI 迷失”核心痛点，外迁无法解决源头索引老化，且会引入多 Harness/云端 M2/CI 盲区与 MCP 漏检风险（违反 `harness-adapters.md` 本地配置不得成为唯一来源的原则）。
- **方案 B：强行物理切分热区与冷区、整体迁出 `docs/notes/` 与 `docs/reviews/`** — 放弃。用户明确需要保留 bugfix 追溯与历史代码状态快照原地可查，仅清理对项目无价值的文件；采用逻辑分层检索引擎可零断链达成同样降噪效果。
- **方案 C：使用 SQLite FTS5 默认 `unicode61` 做全文检索** — 放弃。`unicode61` 不对中文做子串分词，会导致中文检索召回率严重下降；改为临时目录缓存元数据与正文 + 纯 Python 多词加权子串匹配，实测全仓 2,071 篇热查询 ~0.13s 且中英文/代码路径召回稳定。

## Verification

- `python tools/dev/check_governance_surface.py --self-test`（通过）与 `--check --base origin/main`（S1–S15、S5x 全绿）
- `python tools/dev/doc_search.py --self-test`（通过）与 `--audit`（逻辑分层统计与索引占用率正常）
- `python scripts/run_pytest.py tests/test_adr_index_status_2989.py tests/test_governance_m7_board_3205.py tests/test_doc_search.py -v`（14 passed，含 0700/0600 独占缓存权限、设计草案排除出 current、英文 `Superseded by` 与 `/issues/<N>` URL 回归测试）
- `python scripts/run_pytest.py tests/ -q`（完整 CI 同口径离线子集，排除 5 个 PG 容器测试）：**2758 passed, 19 skipped**
- `ruff check backend/ tools/ scripts/ tests/`、`python -m compileall -q backend/ tools/ scripts/ tests/`、`check-internal-ip-leak.py --check`、`check_invariant_diff.py --base origin/main`、`check_transitions.py`、`collapse-blank-pollution.py --check`（全部通过；隔离 worktree 未安装 `frontend/node_modules`，`eslint`/`tsc`/`knip` 交由 PR required CI 核验）
- C 类状态校准轮（2026-12-09）：`doc_search.py --audit --no-cache` 确认 `docs/notes/` 状态收敛为 `implemented=1612 / legacy=51 / proposed=5`（0 `preview`/`accepted`/`in-progress`）；`check_governance_surface.py --check --base origin/main`（S1–S15、S5x 全绿）；`scripts/run_pytest.py tests/test_doc_search.py tests/test_excel_dependency_inventory.py tests/test_alert_count_claims_are_live.py tests/test_memory_lint.py -q`（69 passed）；`check:quick` 非前端 13/16 项门禁及 `ip-leak` / `invariant-diff` / `collapse-blank-pollution` 全绿（`schema-at-head` 因隔离环境未配 `DATABASE_URL` 跳过，`eslint`/`tsc`/`knip` 因 worktree 无 `frontend/node_modules` 交由 PR required CI）。

## Revisit

- 剩余 5 份 `Status: proposed` 均为真实未完结提案/活台账（`#777` Risk Register、`#2188` 中心存储 A 步与日志流转台账、设备隔离位提案、`#739` xlwt→openpyxl 阶段 1–3）；后续对应事项落地或否决时按 `docs/notes/README.md` 校准为 `implemented` 或 `rejected`。
- 若未来 `docs/adr/` 数量增长超过 120 篇触及 `docs/adr/README.md` 的 240 行 / 32 KB S6 预算，届时按实际 ADR 规模同步调参，不得放宽单行 420 bytes 编年史上限。
- 若后续需要承接含真实内网 IP/主机清单/个人运维笔记的私有知识库，可再独立评估外置私有 Vault，不与本仓公开文档混用。

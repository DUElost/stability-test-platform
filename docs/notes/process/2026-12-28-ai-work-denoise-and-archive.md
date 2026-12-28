# ai_work.py 降噪三件套与显式冷归档（Execution Contract v1.17）

Status: implemented
Class: process

## Decision

在 `tools/dev/ai_work.py` 落地三项低侵入降噪改进，并按 `execution-contract.md` §10 先后纪律同 PR 将执行契约（`execution-contract.md`、`execution-contract-annex.md`、`docs/DOC-MAP.md`）同步演进至 **Living v1.17**（不改持久字段集、不改变风险窗口真值表）：

1. **`--scope` 逗号拼接硬拒绝**：`normalize_scope()` 拒绝含 `,` 的单参数值（如 `--scope a.py,b.py`）并给出拆分指引；`validate()` 不拦存量历史记录（本机 1,763 条中实测 430 条含逗号，读取与归档零破坏）。
2. **`docs/notes/` 强制随附物对齐 A.2 与 overlap 降噪**：`declaration_drift()` 按附录 A.2 豁免 `docs/notes/` 域路径；`overlap_hits()` 与 `top_dirs_for_overlap()` 对 `docs/notes/` 目录泛声明、不同具体 Note 文件及父目录 `docs` 降噪，仅在双方同时指向同一具体 Note 文件时保留 overlap 提示。
3. **显式历史冷归档子命令 `archive [--before 30d] [--dry-run]`**：仅基于持久 `not in_risk(lifecycle, integration_cache)` 且活动时间早于阈值的已出窗终态记录，在 `registry.lock` 下两阶段原子迁移至同目录 `registry-archive.yaml`（先落盘冷归档、再更新主 `registry.yaml`，同名不同内容追加 `@archived-<ts>` 防覆盖），绝不迁移仍在窗记录或绕过 T6 的 `stale-cache` 记录。

## Alternatives

- **逗号拼接自动拆分而非拒绝**：拒绝优先于静默拆分（同 `normalize_worktree()` 拒绝相对路径的先例），避免把含错误分隔或误传参数的输入静默写入难以察觉的错路径。
- **自动在 `declare`/`update` 时后台归档**：违背显式人工动作与可预测写路径原则；改为独立显式 `archive` 子命令且支持 `--dry-run` 预览。
- **直接删除老记录而非迁入冷归档**：直接丢弃会损失本地历史审计线索；迁移至同目录 `.git/ai-work/registry-archive.yaml` 既减小主 `registry.yaml`（本机 1.29 MB / 1,763 条中 86.5% 超过 30 天），又保持全部历史可追溯且零 Git 跟踪污染。

## Verification

- `./scripts/project_python.sh tools/dev/ai_work.py --self-test`
- `./scripts/project_python.sh scripts/run_pytest.py tests/test_ai_work_denoise.py -q`
- `./scripts/project_python.sh tools/dev/check_governance_surface.py --check --base origin/main`（核验 S6 行/字节预算与 S13 契约三处版本同步）
- `./scripts/project_python.sh scripts/run_gates.py check:quick`

## Revisit

- 若未来需要跨冷热归档联合查询某条历史 requirement，可在不引入持久新字段的前提下为 `status` 增加只读 `--include-archived` 选项；
- 若出现其他高频目录级强制随附物造成同类 overlap 噪声，须先修订 `execution-contract-annex.md` A.2 清单再同步实现。

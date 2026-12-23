# 修复 logfunnel UTF-8 截断、ADR-0045 频次升级 A 与 Stage B 导出阻塞（#4624 U5）

Status: implemented
Class: bug-fix

## Decision

按批次 `#4624`（v1.1）§3 U5 与 §4.2 U5 验收项，收口 `#4608` P1 #1/#2/#3 中 M5/M6 形态缺陷，不扩面、零新表迁移：

1. **Go logfunnel UTF-8 截断（`Refs #4608` P1 #1 / §1 M5）**：
   - `agent-go/internal/logfunnel/types.go` 新增 `truncateUTF8Runes`（与 `exporter/extract.go:1022` 同实现），`BuildIssueSignature` 的 detail 与 `truncateSummary` 改为按 rune 边界截断（120 / `maxLen` 个 rune），多字节中文截断后 `utf8.ValidString` 恒为真，`proto.Marshal` 零错误。
2. **ADR-0045 频次升级 A 级（`Refs #4608` P1 #3 / §1 M5）**：
   - `backend/services/report_service.py` 新增公开 `classify_event_risk_level(label, count)`：复用 `_RISK_RATING_RULES` 的阈值与 `_SINGLE_EVENT_RISK_PATTERNS` 同款词边界正则（`ANR >= 10`、`Java/JE >= 3`、`Native/NE >= 2` 升 `A`；单事件 `S` 规则含 `ke`/`hw reboot` 别名；未知/无匹配返回 `None`，绝不折 `B`）。旧私有 `_classify_subtype` 对 V1 的存量行为不动。
   - `backend/services/delivery_v2.py` 在按 `issue_signature_id` 组聚合处（原 `1742-1743`）改调 `_aggregate_group_risk_label`：按组 `count` 与事件子类型调用上述函数并取 `max`，不降级单事件 `S`，未知事件保持 `UNKNOWN`；`L646,655` 投影字段与既有输出契约不动。
3. **Stage B 导出三大阻塞（`Refs #4608` P1 #2 / §1 M6，零表结构变更、不改 `export_receipt` schema、保持 `V2DeliveryPackage -> V2DeliveryExport` 固定锁序）**：
   - **(a) 50s 死锁**：`agent-go/internal/exporter/daemon.go` 将 `STP_JOBS` 消费者 `MaxDeliver` 由 `10` 扩为 `120`、默认 `NakDelay` 由 `5s` 扩为 `10s`（约 20 分钟重投窗口）。`backend/services/delivery_export_v2.py:request_delivery_export` 在持锁检查 active 行时执行惰性回收：`PENDING`（`claim_expires_at IS NULL`）按 `created_at` 超过受控阈值 `PENDING_EXPORT_STALE_TIMEOUT = 300s` 判僵死，`RUNNING` 按 `claim_expires_at <= now`（或为空）判过期；回收行标 `FAILED` + 写审计后再 flush 释放 `uq_v2_delivery_export_one_active_per_pkg` 并创建新导出。审计复用 `backend/scheduler/audit_log_cleanup.py:130` 已登记的 `action="v2_delivery_export_failed"`，在 `details.reclaim_reason` / `error_code` / `previous_status` 注明回收原因；未改审计白名单文件、零新调度器。
   - **(b) 复用目录冲突**：`agent-go/internal/exporter/runner.go` 在单切片内跟踪已发布 `(serial, entry)`：后续代表先用既有 `PublishRepresentativeDirSafe` 按非 `.DEC` 清单比较，内容一致直接复用（`skipped`，含不同归档字节但非 DEC 清单相同的情况）；仅当同切片内内容不同，才使用确定性白名单安全后缀 `<entry>__<archive sha256[:8]>`（经 `ValidateSafeSegment` 校验）落盘。控制面 `delivery_export_v2._validate_resolved_vendor_path` 同步只接受原 `entry` 或与该代表自身归档 `sha256[:8]` 精确匹配的后缀，其余后缀/路径穿越 400 `delivery_export_invalid_vendor_path` 拒绝。`export_receipt` schema 不变，回执 `Entry` 保留 manifest 原始 `entry` 身份、`VendorPath` 记录实际落盘后缀目录，`tryResumeCompletedCreateNew` 经 `VendorPath` 校验兼容。
   - **(c) 900s 预签名过期 403**：`runner.go` 改为三阶段执行——先全切片校验并以既有 `ExtractLimits.MaxExtractedBytes`（默认 8 GiB）作为全切片预下载汇总上限，再下载并 SHA-256 校验**全部切片**代表压缩包，最后串行执行解压/发布/`aee_extract`/本盘路径校验；每个压缩包解压后即删、每个解压目录发布后即删，任何阶段失败均由 `defer os.RemoveAll(scratchDir)` 彻底回收 scratchDir（新建目标目录亦由既有 defer 清理）。

## Alternatives

- **保留字节上限、仅回退到前一个完整 rune 边界**：否决——`extract.go:1022` 的 `truncateUTF8Runes` 已是同形参照且以 rune 数为上限；按 rune 截断语义更清晰，且中文字符上限从「最多 40 个汉字」恢复为 120 个。
- **保留 403 重领续签路径并在重领后刷新 `claim.Attempt`**：未采用——方案已给出「全切片先下载校验再串行 `aee_extract`」主路径，可从根因消解长时间提取导致的 URL 过期；不引入重领状态机即无需处理 `claim.Attempt` 与 `409 delivery_export_stale_attempt` 的同步问题，也避免扩大边界。
- **新增数据库列/后台调度器回收僵死导出，或把 300s 阈值做成新配置项**：否决——方案要求零新表/零新调度器且本单元 scope 不含 `backend/core/settings/v2_infra.py`；`request_delivery_export` 持固定锁序的惰性回收已覆盖发起重试主路径，阈值常量化并在 Revisit 留出口。
- **控制面按任意 8 位十六进制后缀放行**：否决——后缀必须与该代表自身归档 `sha256[:8]` 精确匹配才是确定性且可双端独立计算的白名单；任意 8 hex 会放宽路径面。

## Verification

- **修前红单测（先坐实 `[未复现-候选]`）**：
  - `cd agent-go && go test -run 'TestU5UTF8' -count=1 ./internal/logfunnel/` → 红：`BuildIssueSignature produced invalid UTF-8: "...中...\xe4\xb8"`。
  - `go test -run 'TestU5RunnerReuseDirCollision' -count=1 ./internal/exporter/` → 红：UNISOC/MTK 均报 `ErrOverwriteRejected`（`src=2 dst=2 files` / `src=1 dst=1 files`）。
  - `go test -run 'TestU5RunnerPrefetches' -count=1 ./internal/exporter/` → 红：切片 2 下载 `presigned GET returned HTTP 403: Request has expired`。
  - `go test -run 'TestU5RunnerScratchCap' -count=1 ./internal/exporter/` → 红：汇总 scratch 超限仍返回 `<nil>`。
  - `go test -run 'TestU5DaemonRetriesBeyondTenDeliveries' -count=1 ./internal/exporter/` → 红：`got 10 deliveries`（旧窗口耗尽后不再重投）。
  - `./scripts/project_python.sh scripts/run_pytest.py tests/test_delivery_v2_risk_escalation.py -q` → 红（30 failed：缺少公开频次评级函数与聚合入口；旧 `_classify_subtype` 保持行为用例已通过）。
- **修后绿单测与门禁（实际运行结果）**：
  - `cd agent-go && go test -race -count=1 ./...` → **全部包 ok**（含 `internal/logfunnel`、`internal/exporter`）。
  - `./scripts/project_python.sh scripts/run_pytest.py tests/test_delivery_v2_risk_escalation.py -q` → **31 passed**。
  - `env -u TEST_DATABASE_URL -u DATABASE_URL TESTING=1 JWT_SECRET_KEY=test-secret-key-for-ci-32-bytes-ok AGENT_SECRET= ./scripts/project_python.sh scripts/run_pytest.py backend/tests/test_delivery_export_v2_precanary.py -q`（testcontainers 隔离 PG）→ **4 passed**（含冻结包端到端 `ANR × 10` 升 `A`、`NONE × 5` 保持 `UNKNOWN`、惰性回收与复用后缀渲染校验）。
  - 受影响既有套件：`... scripts/run_pytest.py backend/tests/test_delivery_export_v2.py backend/tests/test_delivery_v2.py -q`（testcontainers 隔离 PG）→ **28 passed**。
  - `./scripts/project_python.sh scripts/run_pytest.py tests/ -q` → **2829 passed, 20 skipped**。
  - `./scripts/project_python.sh tools/dev/check_sync_db_ratchet.py --self-test && ./scripts/project_python.sh tools/dev/check_sync_db_ratchet.py` → **self-test 通过；存量 77 / 基线 77，零新增回流，V2 同步鉴权引用 0**。
  - `./scripts/project_python.sh scripts/run_gates.py check:quick` → **FAIL at `knip`**：`openapi-typescript` 被报 unused devDependency / unlisted binary；同一失败在主检出（`fix/scan-membership-exp-type`）复现，且共享 `frontend/node_modules` 缺少 `openapi-typescript`（近期依赖 bump 后未重装），与本次 diff 无关。其余 quick 门禁逐项手跑：`compileall`、`layering`（5 contracts kept）、`orphan-models`、`gov-surface`、`ai-work --self-test`、`god-files`、`inner-imports`、`tool-contract-fixture`、`tool-manifest`（含 script-packages / resource-anchors）、`transitions`、`proto-drift`、`sync-db-ratchet` 均通过；`openapi-drift` 因同一缺失 `openapi-typescript` 失败。
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）与 draft 独立复核。

## Revisit

- 若 15.201 预演出现合法导出器停机超过 300s 导致 `PENDING` 被提前懒回收，可调整 `PENDING_EXPORT_STALE_TIMEOUT` 或后续另单提升为可配设置；当前保持常量以免越出 U5 scope。
- 全切片预下载的 scratch 峰值以既有 `ExtractLimits.MaxExtractedBytes`（默认 8 GiB）为汇总上限；若未来单包切片数/单包体积显著增大，需评估独立 scratch 限额与本地临时盘监控。
- 未保留 S3 403 重领续签兜底；若后续出现「全部压缩包自身下载总时长就可能超出预签名 TTL」的规模，再补重领并同步刷新 `claim.Attempt`。
- `#4608` P2 项（`SpoolManager` 配额、`STP_LOG_FUNNEL_ENABLED` 默认值、`ExtractTarZstdSafe` 目录数上限等）按 `#4624` §6 明确不在本单元范围，留归 `#4608` 后续收口。

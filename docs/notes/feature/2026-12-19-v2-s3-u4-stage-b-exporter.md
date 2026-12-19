# Agent Note: V2-S3-U4 零挂载 A→B 产物交接与 15.4/8.31 同机本盘 B 段受控导出执行器

Status: implemented
Class: feature
Date: 2026-12-19
Related: [ADR-0076](../../adr/ADR-0076-v2-zero-mount-object-store-and-log-funnel.md)、[ADR-0077](../../adr/ADR-0077-v2-root-tree-finalization-and-jira-delivery.md)、[ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md)、[ADR-0075](../../adr/ADR-0075-v2-go-agent-and-privilege-runtime.md)、backend/services/delivery_v2.py、backend/services/delivery_export_v2.py、agent-go/cmd/stp-exporter/main.go

## Decision

落地竖切 3 第四单元（V2-S3-U4），一并解决 PR #4536 独立复核 C 节指出的 A→B 零挂载交接张力，并交付 15.4/8.31 同机本盘 B 段受控导出全链路（ADR-0076 D4 & ADR-0077 D3）：

1. **零挂载 A 段不可变产物对象存储后端（backend/core/object_store.py、backend/services/delivery_v2.py、h20261219a3u4）**：
   - `ObjectStoreClient` 补齐 `put_bytes` / `get_bytes`（有界读取 + 必释放连接）/ `delete_object`（全部走 `asyncio.to_thread`）；
   - `v2_delivery_package` 新增显式 `storage_backend` 列（`local` / `object_store`）；当 `STP_V2_OBJECT_STORE_ENABLED=1` 且未显式传 `storage_root` 时，A 段冻结包（`manifest.json`、15 列预览 `.xls`、5 页签复核工作簿）直接写入 `stp-evidence` 的 `runs/<root_plan_run_id>/delivery/<package_id>/` 前缀，详情与下载接口零挂载验签返回（仍强制 `manifest_sha256` 与 artifact `sha256` fail-closed）；未启用或显式传 `storage_root` 时保持既有本地目录过渡兼容。
2. **控制面 B 段受控导出编排与围栏（backend/models/delivery_v2.py、backend/services/delivery_export_v2.py、backend/api/routes/delivery_v2.py）**：
   - 新增单数表 `v2_delivery_export`（ADR-0056 无级联外键；局部唯一索引 `uq_v2_delivery_export_one_active_per_pkg` 禁止同包并发导出；单调递增 `attempt` 围栏 + `claim_expires_at` 租期防止旧执行器乱序覆盖）；
   - 6 个纯异步端点（全部 `AsyncSession` / `get_async_db`，保持 `sync-db-ratchet` 77/77 零新增回流）：
     - 用户侧（`get_current_active_user`）：`POST /api/v2/delivery/freeze-packages/{package_id}/exports`（三方强校验 `manifest_sha256`、目录名安全校验防内网 IP/穿越、验证全部切片支持且代表证据已 `VERIFIED`、经 NATS `STP_JOBS` `stp.jobs.delivery.export` 派发，发布失败自动转 `FAILED` 不留孤儿 `PENDING`）、`GET /freeze-packages/{package_id}/exports`、`GET /exports/{export_id}`；
     - 执行器侧（`X-STP-Exporter-Token` 常量时间核验，未配置 503 fail-closed）：`POST /exports/{export_id}/claim`（原子递增 `attempt` 并实时签发短时效 `stp-evidence` 预签名 GET URL）、`POST /exports/{export_id}/render-final-xls`（强校验本盘回传 Path 与 `<vendor_prefix>/<target>/<platform>_<build_slug>/...` 布局后，复用 `delivery_v2.render_final_form_xls_bytes` 渲染 100% 同源 `xlwt` 终稿 `.xls`，不新增 `xlwt` 消费点）、`POST /exports/{export_id}/complete`（固定锁序先锁 `v2_delivery_package` 再锁 `v2_delivery_export`，仅 `SUCCEEDED` 且全切片回执齐备才原子推进 `PENDING_EXPORT → EXPORTED` + 审计；失败保持 `PENDING_EXPORT` 可重试）。
3. **15.4 / 8.31 本机零 CGo 执行器（agent-go/internal/exporter/、agent-go/cmd/stp-exporter/、deploy/storage-154/systemd/stp-exporter.service）**：
   - 静态零 CGo 单二进制，不引入任何新 Go 依赖，生产依赖图零 `nats-server/v2`；不持有任何长期 S3 root 凭据，通过 `STP_EXPORTER_S3_DIAL_ADDR=127.0.0.1:9000` 保留 SigV4 `Host` 头走本机回环直读同机 SeaweedFS（零跨网拷贝）；
   - 流式下载代表 `.tar.zst` → `SHA256` + `size_bytes` 强校验 → 安全流式解压（拒绝对路径/`..`/symlink/硬链/特殊节点/zip-bomb 上限）→ 物理隔离写入 `<export_root>/<target_folder_name>/<platform>_<build_slug>/`（彻底根治 `#4266` 多 Build 覆盖）→ 非 `.DEC` 不覆盖保护（一致跳过、分歧 fail-closed）；UNISOC 核验非空目录绝不调 `aee_extract`，MTK 核验唯一 `*.DEC/__exp_main.txt` 并支持显式配置本机单并发 `flock` `aee_extract` 过渡补解；
   - 全部 Path 本盘 `Lstat` 可达后拉取并核验终稿 `.xls` SHA-256 → 备份既有 `Result_*.xls` 为 `.bak-<ts>` 并二次验签 → 原子写入终稿 `.xls` 与 `export_receipt.json`；JetStream 消费端采用 `Fetch(1)` + `InProgress()` 续租 + Broker 重启自动续连。

## Alternatives

1. **在 Go `stp-exporter` 内部自研 BIFF8 `.xls` 写器**：不采用。BIFF8 格式历史包袱极重，容易与下游厂商 JIRA 工具出现字节级兼容性回归；通过受鉴权 `render-final-xls` 回调复用控制面已有 `xlwt` 渲染器仅传输几十 KB，零大文件跨网且 100% 保证 15 列格式同源（不新增 `test_excel_dependency_inventory.py` 债）。
2. **让 `stp-exporter` 持有长期 S3 root AccessKey/SecretKey 直连 SeaweedFS**：不采用。扩大长期凭据暴露面；由控制面 `claim` 实时签发短时效预签名 GET URL 配合本机 loopback dial 兼得最小权限与零跨网零延迟。
3. **继续依赖控制面挂 15.4 CIFS 传递 A 段 manifest**：不采用。违背 ADR-0076 D1 全网零挂载目标，且阻塞无挂载的 8.31 预演场（V2-S3-U5）。

## Verification

- Go 零 CGo 构建与测试（`agent-go`）：`go vet ./...`、`go test -race -count=5 ./internal/exporter ./cmd/stp-exporter`、`go test -race -count=1 ./...`（涵盖 R1 `os.OpenRoot` + `unix.O_NOFOLLOW` + 中间 `..` 拒收、R2-A/B/C 传输层 `connection refused` NAK、瞬态 503/SIGTERM 禁抢先打 `FAILED`、`create_new` 同 `export_id` 验签回执幂等续传、N4 `ctx` 感知 `flock` 与多 `.dbg` 隔离、SigV4 loopback、双平台多 Build 物理隔离/不覆盖/备份、嵌入式 NATS 重启续连）、`CGO_ENABLED=0 go build ./cmd/stp-exporter` 及生产依赖图零 `nats-server`/`testing` 核验；
- Python 保护 pytest（独立 testcontainers PostgreSQL）：`backend/tests/test_delivery_export_v2.py`（涵盖 R3 并发 TOCTOU 禁二次派发 + N2 已 `EXPORTED` 换参 409 + 回执身份与 `verified_path_count` 类型防 500 + N3 无损 503 claim、R4 真实闭口 TCP 端口 `ObjectStoreClient` 传输异常映射 503、R5 `vendor_path_prefix` 双端规范化一致）、`backend/tests/test_delivery_v2.py`、`backend/tests/test_object_store_v2.py`、`backend/tests/test_artifacts_v2_api.py`、`backend/tests/test_log_funnel_v2.py`、`tests/test_excel_dependency_inventory.py`、`tests/test_lock_order_collection_total_order.py`、`backend/tests/test_audit_action_retention_guard_3017.py`、`backend/tests/test_audit_resource_type_guard.py`；
- 空库迁移门禁：`alembic upgrade head` + `backend.scripts.check_schema_sync`（`h20261219a3u4` 线性衔接 `g20261218a3u3`，ORM 与 PG schema 零新增漂移）；
- 仓内静态/治理/OpenAPI 门禁：`ruff`、`compileall`、`import-linter`、`orphan-models`、`env-inventory`、`sync-db-ratchet`（77/77）、`gov-surface`、`transitions`、`proto-drift`、`inner-imports`、`god-files`、`alembic-immutability`、`invariant-diff`、`ip-leak`、`export_openapi --check --require-live --require-ts`（275 路径 / 559 Schemas）。

## Revisit

- 竖切 3 收官单元 **V2-S3-U5** 将在 8.31 预演场以 2 台真机（MTK + UNISOC）串联运行 `V2-S3-U1..U4` 全链路（含 `stp-exporter` 在 8.31 本机直读 SeaweedFS 导出至 `/var/lib/stp-staging-export`），验收通过后再安排生产 15.4 窗口部署。
- 单机 `stp-exporter` 在瞬态 503 / SIGTERM 触发 `NakWithDelay` 后需在 1800s 租期内以同一 `exporter_host_id` 重试认领并推进 `attempt`，故 `claim_delivery_export` 保留同 `host` 重认领通道；`V2-S3-U5`/`V2-S4` 计划补齐针对 `PENDING`/`RUNNING` 耗尽 `MaxDeliver` 孤儿导出的管理员手动中止与超时收割逃生通道，以及未来启用 HTTPS S3 预签名时的 TLS SNI 与禁用跨主机重定向护栏。

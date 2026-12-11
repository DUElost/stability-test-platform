# V2 竖切 1 首批（U1 + U2）：NATS JetStream 核心端口、S3 对象存储预签名 API 与 8.31 预演/15.4 部署模板

Status: implemented
Class: feature

## Decision

落实 [`ADR-0074`](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md) D1 与 [`ADR-0076`](../../adr/ADR-0076-v2-zero-mount-object-store-and-log-funnel.md) v1.1 D1 的控制面基础设施底座，全部新能力默认经开关关闭（`STP_V2_NATS_ENABLED=0`、`STP_V2_OBJECT_STORE_ENABLED=0`），确保现网 V1 控制面与 15.4 Samba 零影响，可在 8.31 预演宿主机与本地 Docker 隔离栈启用验证：

1. **ADR-0042 分域配置**：新增 `backend/core/settings/v2_infra.py`（`NatsSettings`、`ObjectStoreSettings`），同步更新 `backend/.env.example` 与 `docs/development/environment-variables.md`。
2. **NATS JetStream 核心端口（`backend/core/nats_bus.py`）**：位于 `backend.core`（符合 `.importlinter` C1/C4），幂等建置 3 个有界 Stream（`STP_EVENTS`、`STP_JOBS` WorkQueue、`STP_COMMANDS`）与 4 个 KV Bucket（`device_presence`、`host_capabilities`、`job_progress`、`rate_limits`），提供 JetStream `Nats-Msg-Id` 去重发布、核心扇出发布、KV 读写（含 `KeyDeletedError`/`NoKeysError` 精确处理）与脱敏健康探针。
3. **单节点 S3 兼容对象存储端口与预签名契约 API**：
   - `backend/core/object_store.py`：基于标准 S3 SigV4 协议（客户端采用 Apache-2.0 `minio` Python SDK，零服务端绑定），分离内部管理端点与对外预签名端点（显式设置 `region` 实现离线纯 CPU SigV4 签名，避免 `Host` 漂移导致 `SignatureDoesNotMatch`），全部同步 S3 I/O 经 `asyncio.to_thread` 卸载不阻塞事件循环；幂等建置 4 桶并为 `stp-custom-artifacts` 自动配置 14 天生命周期 TTL；
   - `backend/services/artifact_store_v2.py` + `backend/api/schemas/artifacts_v2.py` + `backend/api/routes/artifacts_v2.py`：暴露 `/api/v2/artifacts/{presign-upload,complete-upload,presign-download,infra-health}`，强校验对象键路径穿越、角色前缀归属、跨 `plan_run_id` 越权、大小上限与 `stat_object` 实际落盘字节对齐，并在 NATS 就绪时向 `STP_EVENTS` 投递 Protobuf `RepresentativeUploadReceipt` 事件；
   - `backend/main.py`：在 `lifespan` 启动/清理段及 `/health` 按开关接线（默认关时行为与 V1 完全一致）。
4. **ADR-0076 v1.1 修订、8.31 双候选实测与生产调优固化**：
   - 2026-12-10 实测确认 MinIO 社区版已转源码模式，`dl.min.io` 返回 `410 Gone` 且公开容器镜像下架；随后在 `8.31`（机械硬盘 + 千兆内网）对 **SeaweedFS `4.57`（`weed mini`）** 与 **RustFS `1.0.7`** 跑完同口径 5 项基准与 `kill -9` 混沌实测，SeaweedFS 8 路并发 PUT `110.3 MiB/s`（RustFS `34.4 MiB/s`，快 3.2×）、2 GiB 单流 PUT `102.7 MiB/s`（RustFS `55.1 MiB/s`，快 1.86×），且双方均通过 `kill -9` 3/3 锚点完整与零脏对象门槛；
   - 据此将 `ADR-0076` 修订为 `v1.1`，首选服务端定为 Apache-2.0 单二进制 **SeaweedFS `4.57+`（`weed mini`）**（作者 `chrislusf` 于 Discussion `#9259` 确认其单节点 S3 生产适用性与内置 maintenance worker；`4.57` 已覆盖 `CVE-2026-58372` 修复基线 `4.34+`），RustFS 保留为备选；
   - 采纳外部评审修正：内存限顶采用 `GOMEMLIMIT=1GiB`，刻意**不预设 `-s3.readerCacheSizeMB=256`**（遵循上游 `PR #11384` 默认 `0` 无界，避免复现 4.47 并发 GET 读放大回归），并明文记录多 master HA 时迁移至 `weed server` 分离模式的触发边界；
   - 新增 `nats-py>=2.9.0,<3.0` 与 `minio>=7.2.10,<8.0` 并刷新两份 `.lock`；落地 `deploy/dev/docker-compose.v2.yml`（`nats:2.10-alpine` + `chrislusf/seaweedfs:4.57`）、`deploy/dev/seaweedfs-s3.dev.json`、`deploy/control-plane/{nats,systemd}/`、`deploy/storage-154/` 与 `deploy/staging-v2/README.md`。

## Alternatives

- **备选 1（继续硬绑定 MinIO 社区版二进制/Docker Hub 镜像）**：放弃。实测 `dl.min.io` 返回 HTTP `410 Gone`、`quay.io/minio/minio` 返回 `401 Unauthorized`、Docker Hub 公开镜像已下架。
- **备选 2（以 RustFS `1.0.7` 为首选服务端）**：保留为备选，不作 HDD 首选。8.31 实测 RustFS 读满千兆且删后 2 秒即回收空间、峰值内存更低（`260 MiB`），但在机械盘 8 路并发写下吞吐仅 `34.4 MiB/s`（较 SeaweedFS `110.3 MiB/s` 慢 3.2×），且项目仍处 `1.0.x` 早期；控制面协议层保持标准 S3 SigV4 零绑定，未来随时可切换。
- **备选 3（为 SeaweedFS 预设 `-s3.readerCacheSizeMB=256`）**：放弃。上游 4.47 曾因隐式 256 MiB reader cache budget 在高并发 GET 下引发 `reserve()` 序列化超时与读放大，已由 `PR #11384` 回退为默认 `0` 无界；改由 `GOMEMLIMIT=1GiB` 控制 Go 堆总量。
- **备选 4（直接在 15.4 现网启用对象存储调试）**：放弃。15.4 `/home` 生产 Samba 盘使用率 94%，全部 V2 竖切 1–3 预演先在独立空载 `8.31` 完成验收后再切上 `15.4`。

## Verification

- `tools/dev/env_inventory.py --write` 同步 `docs/development/environment-variables.md` 并通过 `env-inventory` 与 `check_env_key_drift.py --self-test`；
- `docker run --rm ... nats:2.10-alpine -t -c deploy/control-plane/nats/nats-server.conf` 校验 NATS 配置语法合法；
- **隔离双容器 E2E**：`docker compose -f deploy/dev/docker-compose.v2.yml`（`nats:2.10-alpine` + `chrislusf/seaweedfs:4.57` `weed mini`）跑 `scripts/run_pytest.py` 全量通过 43/43 用例（此前亦已在 `rustfs/rustfs:1.0.7` 容器上 43/43 通过）；
- **8.31 真机跨网对照实测**：本机 ↔ `8.31` 原生 `nats-server v2.15.3` + `weed mini 4.57`（含 `GOMEMLIMIT=1GiB`）通过 23/23 跨机集成用例及 2 GiB 单流 / 8 路并发 / Vacuum 回收 / `kill -9` 混沌恢复全套实测；
- `scripts/run_gates.py check:quick`（全 17 项门禁含 `layering` C1–C5、`inner-imports` 602/602、`ruff`、`gov-surface`、`proto-drift`）+ `check-internal-ip-leak.py`、`check_invariant_diff.py`、`collapse-blank-pollution.py`、`requirements_digest.py`、`backend/agent/tests --collect-only`（3963 tests）。

## Revisit

- 竖切 1 下一批（`V2-S1-U3`）将消费本单元的 `NatsBus`（`KV_DEVICE_PRESENCE` / `KV_HOST_CAPABILITIES` / `STREAM_JOBS`）落地心跳 KV 卸载与零同步 RPC 异步准入；
- 竖切 2 上线每主机 mTLS / Ed25519 身份后，将 `/api/v2/artifacts/*` 的鉴权依赖由 `verify_agent_secret` 平滑升级为每主机证书/公钥身份核验；
- 若 8.31 / 15.4 后续观测到 `weed mini` 触及 `GOMEMLIMIT=1GiB` 并伴随 GC 压力，再评估启用 `≥768 MiB` 的 `-s3.readerCacheSizeMB` 并同步监控 S3 GET p95；出现多 master HA 需求时迁移至 `weed server` 分离模式。

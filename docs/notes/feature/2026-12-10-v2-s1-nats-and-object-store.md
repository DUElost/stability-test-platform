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
4. **ADR-0076 v1.1 修订与可实操部署模板**：
   - 2026-12-10 实测确认 MinIO 社区版已转为源码模式，`dl.min.io` 返回 `410 Gone` 且 Docker Hub / Quay 公开镜像已下架；据此将 `ADR-0076` 修订为 v1.1，默认单节点 S3 兼容服务端采用 **Apache-2.0 单二进制 RustFS（v1.0.7+）**，协议层严格标准 S3 SigV4 零绑定；
   - 新增 `nats-py>=2.9.0,<3.0` 与 `minio>=7.2.10,<8.0` 至 `backend/requirements.txt` 并经 `scripts/ci/regenerate-lock.sh` 同步两份 `.lock`；
   - 新增 `deploy/dev/docker-compose.v2.yml`（`nats:2.10-alpine` + `rustfs/rustfs:1.0.7`）、`deploy/control-plane/nats/nats-server.conf`、`deploy/control-plane/systemd/nats-server.service`、`deploy/storage-154/systemd/stp-object-store.service`、`deploy/storage-154/README.md` 与 `deploy/staging-v2/README.md`（8.31 独立预演场部署指南）。

## Alternatives

- **备选 1（继续硬绑定 MinIO 社区版二进制/Docker Hub 镜像）**：放弃。实测 `dl.min.io` 返回 HTTP `410 Gone`、`quay.io/minio/minio` 返回 `401 Unauthorized`、Docker Hub 镜像已移除；采用协议中立的标准 S3 SigV4 + Apache-2.0 RustFS 单二进制与官方镜像，既消除上游停供风险又保留随时切换任意 S3 服务端的自由。
- **备选 2（预签名直接对内部端点签名再字符串替换 Host）**：放弃。S3 SigV4 将 `Host` 头纳入签名计算，字符串替换会导致跨机 Agent HTTP PUT 返回 `SignatureDoesNotMatch`；采用独立 `_signer_client` 配合显式 `region` 可零网络往返生成合法跨机签名。
- **备选 3（直接在 15.4 现网启用对象存储调试）**：放弃。15.4 `/home` 生产 Samba 盘当前使用率 94%，Owner 裁定全部 V2 竖切 1–3 预演先在独立空载的 `8.31` 宿主机完成，验收后再按 `deploy/storage-154/README.md` 切上 `15.4`。

## Verification

- `tools/dev/env_inventory.py --write` 同步 `docs/development/environment-variables.md` 并通过 `env-inventory` 与 `check_env_key_drift.py --self-test`；
- `docker run --rm ... nats:2.10-alpine -t -c deploy/control-plane/nats/nats-server.conf` 校验 NATS 配置语法合法；
- 真实隔离双容器（`docker compose -f deploy/dev/docker-compose.v2.yml` 实跑 `nats:2.10-alpine` 与 `rustfs/rustfs:1.0.7`）执行 `scripts/run_pytest.py` 全量通过 43/43 用例（覆盖 `test_nats_bus_v2.py`、`test_object_store_v2.py`、`test_artifacts_v2_api.py` 端到端预签名 PUT → `stat_object` → NATS `RepresentativeUploadReceipt` 校验 → GET SHA256 核验、既有 `test_health_saq.py` 回归及 `test_proto_v2_contract.py`）；
- `scripts/run_gates.py check:quick`（全 17 项门禁含 `layering` C1–C5、`inner-imports` 602/602、`ruff`、`gov-surface`、`proto-drift`）+ `check-internal-ip-leak.py`、`check_invariant_diff.py`、`collapse-blank-pollution.py`、`requirements_digest.py`、`backend/agent/tests --collect-only`（3963 tests）。

## Revisit

- 竖切 1 下一批（`V2-S1-U3`）将消费本单元的 `NatsBus`（`KV_DEVICE_PRESENCE` / `KV_HOST_CAPABILITIES` / `STREAM_JOBS`）落地心跳 KV 卸载与零同步 RPC 异步准入；
- 竖切 2 上线每主机 mTLS / Ed25519 身份后，将 `/api/v2/artifacts/*` 的鉴权依赖由 `verify_agent_secret` 平滑升级为每主机证书/公钥身份核验。

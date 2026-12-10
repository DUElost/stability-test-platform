# V2 独立预演宿主机（8.31）部署指南

> **定位**：Owner 2026-12-10 裁定将独立空载主机 `8.31`（Debian 13 / 8C / 31 GiB RAM / 772G 可用磁盘 / 千兆内网 / 无现网业务）作为 V2 竖切 1–3 全链路预演与基准压测场地，与现网 V1 控制面和 `15.4` 生产 Samba 完全物理隔离。

## 1. 预演场组件布局（单机全套 V2 基础设施）

| 组件 | 部署形态 | 监听端口 | 数据目录 |
|---|---|---|---|
| **NATS JetStream** | 原生单二进制 `v2.15.3+` + `deploy/control-plane/systemd/nats-server.service` | `4222`（客户端）、`127.0.0.1:8222`（监控） | `/var/lib/stp-nats/jetstream` |
| **S3 对象存储（SeaweedFS `weed mini`）** | Apache-2.0 原生单二进制 `4.57+` + `deploy/storage-154/systemd/stp-object-store.service`（`GOMEMLIMIT=1GiB`，`-s3.readerCacheSizeMB` 保持默认 `0` 无界） | `9000`（S3 API）、`127.0.0.1:12535`（Admin UI） | `/var/lib/stp-object-store` |
| **V2 预演控制面** | 独立隔离 PostgreSQL + `uvicorn`（开启 `STP_V2_NATS_ENABLED=1`、`STP_V2_OBJECT_STORE_ENABLED=1`） | `18000`（与生产端口隔离） | 独立预演库 `stp_v2_staging` |

## 2. 预演控制面最小环境变量（严禁复用生产库或生产凭据）

```bash
STP_V2_NATS_ENABLED=1
STP_V2_NATS_URL=nats://<staging-host>:4222
STP_V2_NATS_TOKEN=<staging-nats-token>

STP_V2_OBJECT_STORE_ENABLED=1
STP_V2_OBJECT_STORE_ENDPOINT=<staging-host>:9000
STP_V2_OBJECT_STORE_PUBLIC_ENDPOINT=<staging-host>:9000
STP_V2_OBJECT_STORE_ACCESS_KEY=<staging-s3-access-key>
STP_V2_OBJECT_STORE_SECRET_KEY=<staging-s3-secret-key>
STP_V2_OBJECT_STORE_SECURE=0
```

## 3. 验收检查项

1. 启动 `nats-server.service` 与 `stp-object-store.service`，确认 `GET /api/v2/artifacts/infra-health` 返回 `nats_ready=true` 且 `object_store_ready=true`、`missing_buckets=[]`；
2. 核验 3 个 JetStream Stream（`STP_EVENTS`、`STP_JOBS`、`STP_COMMANDS`）与 4 个 KV Bucket（`device_presence`、`host_capabilities`、`job_progress`、`rate_limits`）均幂等就绪；
3. 从任意测试机验证预签名 `PUT` → 真实写入对象存储 → `complete-upload` 校验落盘与大小一致 → `presign-download` 校验读取内容一致，并核验 `stp-custom-artifacts` 14 天 S3 Lifecycle 规则持久化可读。

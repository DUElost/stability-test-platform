# 15.4 生产存储机单节点 S3 对象存储部署规范（ADR-0076 v1.1 D1）

> **生产保护红线**：在 8.31 预演场完成竖切 1–3 全链路验证前，部署者不得对 15.4 现网存储机做任何变更。本文记录 15.4 实测基线、8.31 双候选对照实测结论与后续生产切量标准部署规范。

## 1. 15.4 实测基线（2026-12-10 只读探测）

- **系统与硬件**：Ubuntu 22.04.2 LTS（`systemd 249`），12 核 / 15 GiB RAM（11 GiB 可用），千兆网卡 `1000 Mbps`（实测满速 ~109 MiB/s），未装 Docker（采用原生单二进制 + `systemd`）。
- **磁盘布局**：
  - `/`（NVMe SSD `231G`）：剩余 **`203G`**（8%），顺序读 0.9–3.3 GB/s，4K 随机读 25,536 IOPS；
  - `/home`（14TB 企业级氦气盘）：已用 12T（**94%**），剩余 **`762G`**，顺序读 215–229 MB/s，4K 随机读 146.7 IOPS。
- **现网共享边界**：Samba 唯一业务共享 `[jxtinno]` → `/home/jxtinno`；`9000` 端口空闲。

## 2. 服务端选型与 8.31 实测依据（SeaweedFS `4.57+` `weed mini`，RustFS 备选）

- 2026-12-10 实测确认 MinIO 社区版已转源码模式，`dl.min.io` 返回 `410 Gone` 且公开容器镜像已下架；平台控制面与 Go Agent 仅依赖标准 **S3 SigV4** 协议，零服务端绑定。
- 2026-12-10 在 `8.31`（1TB 机械盘 + 千兆内网）对 **SeaweedFS `4.57`（`weed mini`）** 与 **RustFS `1.0.7`** 跑完同口径 5 项基准与 `kill -9` 混沌实测：
  - 8 路并发 × 128 MiB 预签名 PUT：**SeaweedFS `110.3 MiB/s`（满千兆线速）** vs RustFS `34.4 MiB/s`（**3.2×**，Haystack 顺序追加消除机械盘并发随机写放大）；
  - 2 GiB 固件单流 PUT：**SeaweedFS `102.7 MiB/s`** vs RustFS `55.1 MiB/s`（**1.86×**）；GET 双方均跑满 ~110 MiB/s；
  - `kill -9` 写中强杀重启：双方均 3/3 锚点 SHA256 完整、无中断脏对象、重启立写；
  - 作者 `chrislusf`（Discussion `#9259`）明确确认 `weed mini` 适用于单节点 S3 + 预签名 URL 生产场景，并内置 Admin UI 与 maintenance worker（自动 Vacuum）；`4.57` 已高于 `CVE-2026-58372` 修复基线（`4.34+`）。

## 3. 目录选址、内存纪律与扩展边界

1. 部署者**不得**将 `STP_S3_DATA_DIR` 指向 `/home/jxtinno` 或其任意子目录。
2. 推荐两段式选址：
   - **首期切量（低风险）**：使用空闲 NVMe `/var/lib/stp-object-store`（不碰 94% 满的 `/home`），或使用独立目录 `/home/stp-object-store`（需同步在 unit 文件 `ReadWritePaths` 追加该路径并配合总容量配额 ≤ 300G）；
   - **竖切 3 退役 `CURRENT` 释放 `/home` 数 TB 空间后**：定位于 `/home/stp-object-store`（与 `/home/jxtinno` 同处企业级大盘、目录物理隔离，支持同盘零跨网 B 段导出）。
3. **内存调优硬约束（SeaweedFS `PR #11384`）**：
   - 使用 `GOMEMLIMIT=1GiB` 限制 Go 堆软上限；
   - **不得**预设 `-s3.readerCacheSizeMB=256`（保持默认 `0` 无界，避免复现 4.47 并发 S3 GET 读放大回归；若后续观测到真实内存压力确需开启预算，建议从 `≥768 MiB` 起步并监控 S3 GET p95，一旦劣化立即回退为 `0`）。
4. **单 master 扩展触发点**：`weed mini` 为单 master 设计，适合单节点 8.31/15.4 部署；未来若需要多 master 高可用或单机 CPU/磁盘触顶，须迁移至 `weed master / volume / filer / s3` 分离部署模式。
5. **端口固定与重启边界（8.31 演练实证加固）**：
   - `weed mini` 若未显式传入 `-master.port` / `-volume.port` / `-filer.port`，在强杀后秒级重启遇到端口瞬态占用时会自动漂移至相邻端口（如 `:9333` → `:9334`）并创建新元数据目录 `m9334`，引发 `TopologyId` 失配与 `volume growth frozen`，在旧空卷被 Vacuum 回收后导致新对象 PUT 超时失败；
   - 部署者**必须**通过 `stp-object-store.service` 显式固定 `-master.port=9333`、`-volume.port=9340`、`-filer.port=8888`、`-s3.port=9000`、`-admin.port=12535`，并配合 `KillMode=control-group`、`TimeoutStopSec=30` 与 `RestartSec=5`，确保端口冲突时 `mini` 直接以 `rc=1` 快速失败并在旧进程组清理完成后重试，**不得**回退为依赖默认隐式端口分配；
   - 运维巡检建议核查 `${STP_S3_DATA_DIR}` 下仅存在单一 master 目录 `m9333`（无 `m9334` 等漂移目录），且 `journalctl -u stp-object-store` 不含 `volume growth frozen`；若因历史非托管拉起触发冻结，先停掉异常实例并确认原 `9333` master 恢复后，再执行 `echo "volume.growth.resume" | weed shell -master=127.0.0.1:9333` 解冻。

## 4. 标准安装步骤（生产窗口执行）

1. 创建最小权限系统账号 `stp-s3` 与独立数据目录 `/var/lib/stp-object-store`（权限 `0750`）。
2. 从官方 GitHub Releases（`seaweedfs/seaweedfs`，版本 `≥4.57`）下载 `linux_amd64.tar.gz`，校验 SHA256 后安装 `weed` 至 `/usr/local/bin/weed`。
3. 创建 `/etc/stp-object-store/s3.env`（权限 `0600`，严禁入仓）：
   ```bash
   STP_S3_DATA_DIR=/var/lib/stp-object-store
   ```
4. 创建 `/etc/stp-object-store/s3.json`（权限 `0600`，严禁入仓）：
   ```json
   {
     "identities": [
       {
         "name": "stp_prod_s3",
         "credentials": [
           {
             "accessKey": "stp_prod_s3",
             "secretKey": "<strong-random-secret>"
           }
         ],
         "actions": ["Admin", "Read", "List", "Tagging", "Write"]
       }
     ]
   }
   ```
5. 安装 `deploy/storage-154/systemd/stp-object-store.service` 并启用启动；核验 `127.0.0.1:9000`（S3）与 `127.0.0.1:9333/cluster/status`（Master）正常响应，Admin UI 仅绑定回环（`-admin.allowInsecureBind=false`）。
6. 核验 `POST /api/v2/artifacts/presign-upload` → Agent 直传 500 MB `zstd` 归档 → `complete-upload` 核验落盘与 SHA256，确认 `/home/jxtinno` 零改动。

## 5. B 段同机本盘受控导出执行器（`stp-exporter.service`，V2-S3-U4）

1. 将零 CGo 静态编译产物 `stp-exporter`（`CGO_ENABLED=0 go build -trimpath -o stp-exporter ./cmd/stp-exporter`）安装至 `/usr/local/bin/stp-exporter`。
2. 创建最小权限系统账号 `stp-exporter`（加入对目标共享根具备写权限的属组）与本地工作目录 `/var/lib/stp-exporter/work`（权限 `0750`）。
3. 创建 `/etc/stp-exporter/exporter.env`（权限 `0600`，严禁入仓），配置 `STP_EXPORTER_HOST_ID`、`STP_EXPORT_ROOT`、`STP_CP_URL`、`STP_EXPORTER_TOKEN`（与控制面 `STP_V2_DELIVERY_EXPORTER_TOKEN` 一致）、`STP_NATS_URL`（及对应 NKey/mTLS/Token 凭据）与 `STP_EXPORTER_S3_DIAL_ADDR=127.0.0.1:9000`。
   - **零 S3 长期凭据原则**：`stp-exporter` 不配置任何 S3 AccessKey/SecretKey；代表证据一律经控制面签发的短时效预签名 GET URL，并通过 `STP_EXPORTER_S3_DIAL_ADDR=127.0.0.1:9000` 保留 SigV4 `Host` 头走本机回环读取同机 SeaweedFS（零跨网拷贝）。
   - **8.31 预演隔离**：在 8.31 预演场执行 `V2-S3-U5` 时，必须将 `STP_EXPORT_ROOT` 指向独立预演目录（如 `/var/lib/stp-staging-export`），不得指向 15.4 现网 `/home/jxtinno`。
4. 安装并启用 `deploy/storage-154/systemd/stp-exporter.service`，启动前可运行 `/usr/local/bin/stp-exporter --healthcheck` 核验本地导出根与 NATS `STP_JOBS` 连通性。

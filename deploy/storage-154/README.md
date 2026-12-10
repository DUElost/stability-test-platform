# 15.4 生产存储机单节点 S3 对象存储部署规范（ADR-0076 v1.1 D1）

> **生产保护红线**：在 8.31 预演场完成竖切 1–3 全链路验证前，部署者不得对 15.4 现网存储机做任何变更。本文记录 15.4 实测基线与后续生产切量标准部署规范。

## 1. 15.4 实测基线（2026-12-10 只读探测）

- **系统与硬件**：Ubuntu 22.04.2 LTS（`systemd 249`），12 核 / 15 GiB RAM（11 GiB 可用），千兆网卡 `1000 Mbps`（实测满速 ~109 MiB/s），未装 Docker（采用原生单二进制 + `systemd`）。
- **磁盘布局**：
  - `/`（NVMe SSD `231G`）：剩余 **`203G`**（8%），顺序读 0.9–3.3 GB/s，4K 随机读 25,536 IOPS；
  - `/home`（14TB 企业级氦气盘）：已用 12T（**94%**），剩余 **`762G`**，顺序读 215–229 MB/s，4K 随机读 146.7 IOPS。
- **现网共享边界**：Samba 唯一业务共享 `[jxtinno]` → `/home/jxtinno`；`9000` 与 `9001` 端口均空闲。

## 2. 服务端选型说明（RustFS Apache-2.0，协议层标准 S3 SigV4）

- 2026-12-10 实测验证：MinIO 社区版已转为源码模式，官方下载源 `dl.min.io` 返回 `410 Gone` 且 Docker Hub / Quay 公开镜像已下架。
- 平台控制面与 Go Agent 仅依赖标准 **S3 SigV4** 协议（预签名 PUT/GET、`HeadObject`、Bucket Lifecycle XML），不绑定任何特定服务端。默认生产与预演服务端选用 **RustFS v1.0.7+**（Apache-2.0 开源协议，官方 GitHub Releases 提供 Linux `x86_64` 原生单二进制 `.zip` 与 `.deb` 包，内置 S3 API `:9000` 与 Web Console `:9001`）。

## 3. 目录选址与隔离红线

1. 部署者**不得**将 `RUSTFS_VOLUMES` 指向 `/home/jxtinno` 或其任意子目录。
2. 推荐两段式选址：
   - **首期切量（低风险）**：使用空闲 NVMe `/var/lib/stp-object-store`（不碰 94% 满的 `/home`），或使用独立目录 `/home/stp-object-store` 并配置总容量配额（≤ 300G）与对象生命周期 TTL；
   - **竖切 3 退役 `CURRENT` 释放 `/home` 数 TB 空间后**：定位于 `/home/stp-object-store`（与 `/home/jxtinno` 同处企业级大盘、目录物理隔离，支持同盘零跨网 B 段导出）。

## 4. 标准安装步骤（生产窗口执行）

1. 创建最小权限系统账号 `stp-s3`、独立数据目录 `/var/lib/stp-object-store` 与日志目录 `/var/log/stp-object-store`（权限 `0750`）。
2. 从官方 GitHub Releases（`rustfs/rustfs`）下载对应版本 Linux `x86_64` 单二进制压缩包或 `.deb` 安装包，校验 SHA256 后安装至 `/usr/local/bin/rustfs`。
3. 创建 `/etc/stp-object-store/s3.env`（权限 `0600`，严禁入仓）：
   ```bash
   RUSTFS_ACCESS_KEY=stp_prod_s3
   RUSTFS_SECRET_KEY=<strong-random-secret>
   RUSTFS_ADDRESS=:9000
   RUSTFS_CONSOLE_ADDRESS=127.0.0.1:9001
   RUSTFS_CONSOLE_ENABLE=true
   RUSTFS_VOLUMES=/var/lib/stp-object-store
   RUSTFS_OBS_LOG_DIRECTORY=/var/log/stp-object-store
   ```
4. 安装 `deploy/storage-154/systemd/stp-object-store.service` 并启用启动；核验 `http://127.0.0.1:9000/health` 返回 `200`，Console 仅监听 `127.0.0.1:9001`。
5. 核验 `POST /api/v2/artifacts/presign-upload` → Agent 直传 500 MB `zstd` 归档 → `complete-upload` 核验落盘与 SHA256，确认 `/home/jxtinno` 零改动。

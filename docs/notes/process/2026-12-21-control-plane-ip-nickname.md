# 控制面地址从 8.202 改到 15.200 后的现行文档口径

Status: implemented
Class: process

检索词：控制面、15.200、8.202、STP_FILE_SERVER_ADDRESS、Samba、书签

## Decision

2026-12-21 生产控制面从 `8.202` 迁到 `15.200`。现行 L1 文档与健康页 schema 注释把控制面写成 **15.200**；中心存储现网写成 **15.4**。公开仓库继续只用缩写外号，不写完整 RFC1918 主机地址。

涉及文件：`docs/development/environment-variables.md`、`docs/design/2026-storage-roles-and-aliases.md`、`docs/design/00-system-overview.md`、`docs/design/2026-plan-c-storage-and-access.md`、`docs/prd/2026-plan-c-storage-and-archive.md`、`docs/design/2026-12-08-test-plan-workflow-skeleton.md`、`docs/adr/ADR-0025-phase4-architecture-alignment.md` Living 注记、`backend/api/schemas/file_server.py` 及其 OpenAPI / TS 生成物。

`docs/notes/` 与 `docs/reviews/` 保留当时原文。NFS 导出继续保留 `8.0/23`，供后续该网段 host 接入。仓根 `.env.backend` 与 `backend/.env` 是本机开发配置，已改到新控制面地址，不入库。

## Alternatives

- **只改控制面外号、保留「过渡 UNC 在控制面」**：否决。现网日志根已在 15.4，只换 IP 会把过期拓扑写成新地址。
- **改写 notes / reviews 原文**：否决。写作约定禁止改写这些历史原文。
- **删除 NFS `8.0/23` 导出**：否决。Owner 要求保留，后续仍可能接入该网段 host。

## Verification

- 仓根 `.env.backend` 的 `CORS_ORIGINS` 与 `STP_FILE_SERVER_ADDRESS` 不再含旧控制面地址。
- `GET /api/v1/stats/file-server`：控制面 `15.200`，中心存储 `15.4`，Agent 挂载 78/78。
- 控制面 `http://15.200/` 与 `:8081` 返回 200；Samba `\\15.200\apk-incoming` 可列出。
- `exportfs` 仍同时导出 `8.0/23` 与 `14.0/23`。

## Revisit

控制面再迁址，或中心存储离开 15.4 时，同步改 L1 外号与站点 env。浏览器书签与客户端 Samba 映射由使用者改到 `15.200`。

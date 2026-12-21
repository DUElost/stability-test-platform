# Agent Note: SeaweedFS `weed mini` 端口固定与 `systemd` 重启边界加固

Status: implemented
Class: bug-fix
Date: 2026-12-17
Related: [ADR-0076](../../adr/ADR-0076-v2-zero-mount-object-store-and-log-funnel.md)（v1.1）、`deploy/storage-154/systemd/stp-object-store.service`

## Decision

针对 `8.31` 预演场中 SeaweedFS `4.57`（`weed mini`）强杀后秒级重启暴露的隐式端口漂移故障，对生产 `systemd` 单元与本地开发 Compose 配置做最小确定性加固：

1. 在 `deploy/storage-154/systemd/stp-object-store.service` 与 `deploy/dev/docker-compose.v2.yml` 中显式固定全部核心 HTTP 监听端口：`-master.port=9333`、`-volume.port=9340`、`-filer.port=8888`、`-s3.port=9000`、`-admin.port=12535`。
2. 在 `stp-object-store.service` 中显式声明 `KillMode=control-group` 与 `TimeoutStopSec=30`，配合既有的 `Restart=always`、`RestartSec=5`、`StartLimitIntervalSec=300`、`StartLimitBurst=5`，确保旧进程组彻底退出并留出端口释放窗口后再拉起新实例。
3. 保持既有内存与安全基线不变：`GOMEMLIMIT=1GiB`、不预设 `-s3.readerCacheSizeMB`（遵循 SeaweedFS PR `#11384` 默认 `0` 无界）、`-admin.allowInsecureBind=false`、数据目录与 `/home/jxtinno` 严格隔离。
4. 在 `deploy/storage-154/README.md` 补充端口固定约束与 `m9333` / `volume growth frozen` 巡检及解冻命令，并在 `backend/tests/test_object_store_v2.py` 增加静态回归测试守卫上述不变量。

## Alternatives

1. **维持现状仅靠文档提醒重启间隔**：无法阻止非托管/异常重拉触发的静默端口漂移；`weed mini` 未显式指定 `-master.port` 时一旦遇到 `:9333` 瞬态占用即自动切至 `:9334` 并创建新目录 `m9334`（带新 `TopologyId`），卷服务器回报旧 `TopologyId` 引发 `volume growth frozen`，在旧空卷被 Vacuum 后直接导致新对象 PUT 超时失败。
2. **改用 `weed server -master -volume -filer -s3` 或分离四进程**：违背 ADR-0076 v1.1 单节点最小运维面结论，也会丢失 `weed mini` 内置 maintenance worker（自动 Vacuum）与 Admin UI，仅应在未来触发多 master HA 扩展边界时迁移。
3. **同时强钉 `*.port.grpc` 端口**：经 `8.31` 实测 SeaweedFS `4.57`（`mini.go:1273`）在 gRPC 端口被占时仍会查找备选端口，且 master 元数据目录名 `m9333` 仅由 HTTP `-master.port` 决定；不引入无效参数以保持配置最小化。

## Verification

1. **SeaweedFS `4.57` 实机阴性/阳性验证（`8.31` 隔离临时目录与临时端口）**：
   - 预占 `-master.port` / `-volume.port` / `-filer.port` 任一端口时，`weed mini` 均在 `mini.go:1576` 直接 fail-closed 退出（`rc=1`），不产生漂移目录（如 `m19334`）；
   - 全部端口空闲时，显式参数组合正常拉起 `Master` / `Volume` / `Filer` / `S3` 且仅生成单一 `m<port>` 目录。
2. **本地单元测试与全量快速门禁**：
   - 使用项目 Python 入口运行 `backend/tests/test_object_store_v2.py`（含新增 `systemd` 与 `docker-compose.v2.yml` 守卫用例）；
   - 运行 `systemd-analyze verify` 语法/语义核验（或等效 unit 校验）与 `check:quick`。

## Revisit

- 当 `15.4` 正式启用 `stp-object-store.service` 时，在生产窗口实测一次 `systemctl restart stp-object-store` 与异常 `SIGKILL` 恢复，确认 `${STP_S3_DATA_DIR}` 下始终仅存 `m9333` 且无 `volume growth frozen`。
- 若后续升级 SeaweedFS 主版本修改 `mini` 端口参数名或默认端口，同步更新 unit 文件与 `backend/tests/test_object_store_v2.py` 守卫。

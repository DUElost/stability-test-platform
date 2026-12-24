# 登记 Start-Log-Scan 2.1.2-runtime-20261224：解压安全加固与流式清理

Status: implemented
Class: feature

## Decision

登记并发布外部工具包 `Start-Log-Scan@2.1.2-runtime-20261224`（append-only），对应
automation-toolkit 合入 PR #44（merge `f5e902fac4d5b59a273b50dff40dc0c8961cd6de`），
tag `start-log-scan/v2.1.2`（`V2.1.2_20261214`）。版本内容包括：

- `aee_extract` 记录截断后的 `stderr/stdout`，识别 `ENOSPC` 为 `extract_enospc`；
  新增 `EXIT_CODE_DISK_FULL(-4)` / `EXIT_CODE_LOCK_CONFLICT(-5)`。
- 解压前磁盘水位预检（`--min-free-gb`，默认 2.0 GB）与运行期 ENOSPC / 低水位 fail-fast；
  流式解压（`--clean-dec` / `--work-dir` / `-w`）与同目录非阻塞 `flock` 防双开（`--no-lock`）。
- 流式模式成功解析后清理/替换历史残缺 `.DEC`，并保留逻辑路径供版本/BiHash 路径兜底；
  `-w`、`--min-free-gb` 对全部扫描模式生效，非 AEE/TNE 模式显式告警忽略流式专属参数。
- 去重：`FallbackAeeResult` 不再进入 O(n²) 相似度比较；按 `(ExpClass, Package)` 分桶并复用
  预规范化字符串；`_get_blacklist` 离线条件反转导致截断本地 `config/blacklist.txt` 修复。
- `VERSION` 升至 `V2.1.2_20261214`。

部署与登记产物：

- 标准导出：`/home/debian13/start-log-scan-releases/2.1.2`（tag 导出，179 文件，
  `release.json`：`version=2.1.2`、`tag=start-log-scan/v2.1.2`、`git_dirty=false`）。
- 运行副本（控制面/Agent 可见）：
  `/home/debian13/start-log-scan-releases/2.1.2-runtime-20261224` 与
  `/mnt/stp-aee/tools/Start-Log-Scan-releases/2.1.2-runtime-20261224`；
  在标准导出上叠加双版本 `venv`（Python 3.10/3.13 `site-packages`，`bin/python -> /usr/bin/python3`）
  与生产 `config/pkglist.txt`（5149 行，sha256
  `f9d6525025524065c8ba67ceef904ef29a4d65e94a50a6ceb9a9e6bb939dabcd`；上游 git 值
  `586a2af6…` 保留在 `release.json`），并写入 `DEPLOYMENT-OVERLAY-20261224.txt`。
- 站点包：`/mnt/stp-aee/packages/Start-Log-Scan/2.1.2-runtime-20261224.tar.gz`
  （`package_sha256` = `a4fa800260c636f7f31f32483a74b3c63d4e786690ba52414de6173ed76f7d47`，
  `file_count=770`，`bytes=4207378`）；`tool_manifest.json` 追加
  `Start-Log-Scan@2.1.2-runtime-20261224`（`kind=tool`、`python=venv/bin/python`、
  `script=start_log_scan.py`、`retired=false`），站点 `packages/manifest.json` 由
  `package_tool_asset.py` 派生同步。

## Alternatives

- **原地修改 `2.1.1-runtime-20261106` 或标准导出**：否决。已发布版本不可原地修改；使用独立
  `2.1.2-runtime-20261224` 运行副本与独立标准导出，保留旧版本用于回退。
- **仅登记标准导出、不叠加 venv/生产 pkglist**：否决。生产环境 `Start-Log-Scan` 通过
  `STP_*_DEDUP_SCAN_{PYTHON,SCRIPT}` env 路径执行，标准导出无 `venv` 且 `pkglist.txt` 仅 406 行；
  必须保留既有双版本运行环境与生产白名单覆盖，避免 3.10 主机导入失败或结果集合变化。
- **本次直接启用 `STP_AGENT_DEDUP_SCAN_PACKAGE_REF` 并移除 env 路径键**：暂缓。该迁移属
  #3075 过渡项（当前 still active），本次仅完成包登记与 env 路径部署；包引用启用与
  `EvidenceUploader` 全机队验证另单推进。

## Verification

- automation-toolkit：`python -m unittest discover -s tests`（runtime venv）→
  **132 tests OK (skipped=1)**；PR #44 CI checks 通过；工作树 `main` 于 `f5e902f`。
- 运行副本校验：179 个 `release.json` 文件中 178 个哈希一致；仅 `config/pkglist.txt` 为已登记的
  生产 overlay（哈希 `f9d652…`）；三个 ELF 工具均为 0755 且可执行；`venv` 同时含
  `python3.10/python3.13` site-packages，`import xlrd,xlwt,pymysql` 通过；`-h` 显示新参数。
- 控制面配置：备份 `env.backend.bak-20261224-sls212`；切换 `STP_BACKEND_DEDUP_SCAN_*` 与
  `STP_AGENT_DEDUP_SCAN_*` 到 `2.1.2-runtime-20261224`；重启 `stability-backend` 后 `/health`
  200 healthy，`resolve_scan_tool()` 返回新运行副本且 `supports_merge_files_list=True`。
- Agent 下发：`batch_hot_update --direct --force` → `ok=46 fail=0 skipped=32`
  （32 台有在途 Job，保持旧路径）；抽查 `172.21.15.43` Agent `.env` 已为
  `STP_DEDUP_SCAN_{PYTHON,SCRIPT}` → 新运行副本路径；`172.21.15.56`（跳过）仍为 2.1.1 路径。
- 平台门禁：`check_tool_manifest.py --self-test`、`--base origin/main`、
  `check_script_packages.py` 均通过。

## Revisit

- 32 台有在途 Job 的主机需在空闲后再次热更新（`--direct --force`）以收敛到
  `2.1.2-runtime-20261224`；旧 `2.1.1-runtime-20261106` 目录与标准导出保留用于回退。
- `STP_AGENT_DEDUP_SCAN_PACKAGE_REF` 尚未启用（`dedup-scan-env-fallback-window` / #3075
  仍 active）；后续在启用包引用、验证全机队（含 `EvidenceUploader._resolve_aee_extract_tool`）
  后再移除 env 路径回退并把过渡项转 `done`。
- `monkey-aee-dedup-handoff` SOP 阶段 C 的 `<version>` 可更新为可运行副本目录名
  `2.1.2-runtime-20261224`（或后续部署路径），并清理旧 V2.0.9 过渡说明；该改名/文档改动另行处理。

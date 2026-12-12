# B20 W3-U4：脚本库按族折叠/依赖包只读页签与定时调度弹窗现代化

Status: implemented
Class: feature
Refs: #4447

## Decision

按批次 B20（载体 #4447）与领域/前端 IA 重构总纲 v1.2 §5.4 实施 `W3-U4`：

1. **后端新增只读依赖包清单端点 `GET /api/v1/scripts/tool-packages`（零迁移，严格只读）**：
   - 在 `backend/services/script_catalog.py` 新增 `list_tool_packages()`，仅读取 `tool_manifest.json` 中 `kind == "tool"` 族（刷机、日志扫描等外置宿主工具链），按版本号语义降序（同版本号按 manifest 登记逆序）整理 `versions`，计算未退役 `latest_version`（全退役族恒为 `None`，不回退退役版本）与 `active_version_count`，不写入 `script` 业务表；
   - 在 `backend/api/routes/scripts.py` 注册 `GET /api/v1/scripts/tool-packages`（鉴权 `get_current_active_user`，置于 `/{script_id}` 之前），在 `frontend/src/utils/api/types.ts`、`index.ts`、`tools.ts` 同步定义并登记 `tests/test_api_response_shape_contract.py` 双向对拍（`ToolPackageVersionOut` / `ToolPackageFamilyOut`）；
   - 同步补齐 `Dockerfile.backend` 的 `COPY tool_manifest.json ./` 与 `tools/dev/ui_review_env.py` 归档路径，修复容器化后端缺少 `/app/tool_manifest.json` 导致只读清单返回空列表的问题。
2. **`ScriptManagementPage` 升级为「脚本库」（ADR-0051 只读包源语义）**：
   - 删除 ADR-0051 前遗留的手动新建版本弹窗 `ScriptVersionDialog.tsx` 与前端 `api.scripts.createVersion`，杜绝前端原地建版本入口；
   - 顶栏标题同源 `ENTITY_LABELS.script`，页内 2 个 URL 同步页签（`?tab=scripts|packages`）：
     - **测试脚本（`kind=script`）**：按脚本族折叠多版本，默认展示最新版本、版本计数与整包 SHA256；通过 `FilterWorkbench` 提供统一「搜索 × 角色 × 专项 × 平台」URL 同步筛选；点击行或「参数详情」在标准 Radix `Sheet` 内切换活跃版本、查看只读 `parameter_projection.safe_debug`（保留 `B5 U3` 不回退 raw 参数与 `#3350` `?name=&version=` 深链）及近 30 天使用统计（保留 `#3496` 失败态与重试）；
     - **依赖包（`kind=tool`）**：按需消费 `GET /api/v1/scripts/tool-packages`，展示外置工具链族清单及只读版本抽屉（含活跃/已退役标记），接口报错时显示 `ErrorState` 而非空表。
3. **`SchedulesPage` 升级为「定时调度」工作台**：
   - 标题同源 `ENTITY_LABELS.schedule`，将违背 UI 治理契约 §2.2.4 的顶部内联表单迁移为标准居中 Radix `Dialog`；
   - 新增 `FilterWorkbench`（全部 / 已启用 / 已停用快捷视图 + 关键词搜索，URL 同步 `?q=&status=`）；
   - 在列表与新建/编辑弹窗中显式标识 ADR-0055 选机模式——当前生效「固定名单（`fixed`）」，并将「动态条件（`selector`）」标注为待 `#2909` 库表迁移接入（只读禁用态，零虚假持久化）；完整保留 `#627`、`#750`、`#820`、`#3195` 回归保障。

## Alternatives

- **将 `kind=tool` 依赖包写入 `script` 数据库表**：违背 ADR-0051 及 `script_catalog.py` 现有「工具包不入库 `script` 表」设计边界，还会污染 Plan 步骤选择器候选集；改为只读端点直读 `tool_manifest.json` 更干净且零迁移。
- **在 `W3-U4` 同步改造 `task_schedules` 库表实现 ADR-0055 动态 `selector` 调度**：超出 B20 `#4447` 零迁移边界且属 `#2909` 独立后端需求；本单仅升级前端表单容器、筛选工作台与诚实的双模式状态标识。

## Verification

- 后端与契约测试：`scripts/run_pytest.py backend/tests/api/test_scripts.py tests/test_api_response_shape_contract.py tests/test_frontend*.py` **75 passed**（含全退役族 `latest_version=None`、乱序多版本语义降序与前端防护断言）。
- 前端静态检查与单测：`npm --prefix frontend run type-check`、`eslint --max-warnings 0`、`knip --include files --dependencies`（0 问题）、定向 Vitest **2 files / 19 passed**、全量 Vitest（首轮基线）**170 files / 1603 passed**。
- 仓级门禁：`scripts/run_gates.py check:quick` **17/17 gates PASS**。
- 隔离实机预览（`stp-ui-review`）：首轮实机探针捕获容器镜像缺少 `/app/tool_manifest.json` 与 `display_name === name` 重复副标题，修复并重建预览后复跑 Playwright 双视口（`1440×900` & `1280×800`）双主题（亮/暗）定向探针 **21/21 PASS**（含 7 族 `kind=tool` 依赖包实时加载、`Sheet`/`Dialog` Esc 关闭、`docOverflow === 0`、0 `pageerror`、0 `console.error`、0 HTTP 5xx），`ux_invariant_crawler.mjs` **14 routes / 0 errors**，并人工审阅全部实机截图；预览容器已通过 `ui_review_env.py down` 清理。
- 远端 required CI：待返修提交推送后观察 6 项 required checks。

## Revisit

- 待 `#2909`（ADR-0055 `task_schedules` 选机模式迁移与调度器动态选机）合入后，在 `SchedulesPage` 弹窗解除「动态条件（`selector`）」禁用态并对接真实 `selector` 提交字段。

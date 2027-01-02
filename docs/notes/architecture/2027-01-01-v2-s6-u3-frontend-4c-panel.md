# V2-S6 U3：前端 PlanRun 监控页 4C 自定义循环摘要与产物下载只读子组件

Status: implemented
Class: architecture
Date: 2027-01-01
Requirement: `V2-S6`（`#4767` v1.2 / `#4770`）；来源构想 `#4523`
Related ADRs: [ADR-0058](../../adr/ADR-0058-planned-batch-execution.md), [ADR-0078](../../adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md)

- **底座声明（ADR-0058 D13.2）**：本单元属「底座就绪（用户诉求未交付）」。U3 合入只交付 PlanRun 监控页内的 4C 只读观测与下载子面板底座，不代表 `#4523` 原始 4C 用户诉求闭环；须 U1–U4 全部生效、`15.201` 同 SHA 部署与脚本发包后由独立验收面执行 L4。
- **前置与边界**：开工时确认 U2（PR `#4773`）已 MERGED（合并提交 `c2037de06` 即当时 `origin/main` 顶点），本分支从该提交切出；已查开放 PR 与 `ai_work.py status --risk` 无 scope/issue 重叠并完成 `declare`。严格只改派单允许的 9 个文件，零改 `types.ts`/`schema.d.ts`/`backend/`、零新路由/页面/菜单、零触碰 V1 `useSocketIO` 与 `usePlanRunDetailData.ts`。

## Decision

1. **OpenAPI 派生类型与用户态客户端（`frontend/src/utils/api/v2Client.ts`）**：
   - 从 `./generated/schema` 派生导出 `V2Custom4CEventOut`、`V2Custom4CStepSummaryOut`、`V2Custom4CJobSummaryOut`、`V2CustomArtifactItemOut`、`V2CustomArtifactListOut`、`V2CustomArtifactDownloadUrlOut`，以及 `V2PlanRunCustomArtifactsQuery`、`V2PlanRunCustomArtifactDownloadUrlQuery`（后者两个按 prompt 指定的 `paths[...]['get']['parameters']['query']` 索引类型定义）。
   - 在 `v2Api.monitoring` 新增 `planRunCustomArtifacts(planRunId, query?, config?)`（`GET /api/v2/plan-runs/${planRunId}/custom-artifacts`）与 `planRunCustomArtifactDownloadUrl(planRunId, query, config?)`（`GET .../custom-artifacts/download-url`），统一走既有 `v2Request`（复用 HttpOnly Cookie / CSRF / `unwrapApiResponse` 同源会话链），**绝不调用** agent-secret 的 `/api/v2/artifacts/presign-download`。
2. **Query Key 与 WS 定向失效（`queryKeys.ts`、`useRealtimeV2.ts`）**：
   - `v2Keys.planRunCustomArtifactsAll(runId)` 产出 `['v2', 'plan-run-custom-artifacts', runId]`，`v2Keys.planRunCustomArtifacts(runId, params)` 在其后追加 `params`（默认 `{}`）。按 React Query 逐段前缀匹配，前缀失效覆盖该 run 全部筛选/分页变体且不误伤其他 run。
   - 新增 `case 'v2.custom_artifact.uploaded'`：`runId` 优先取 `payload.plan_run_id`，缺失时回退 `planRunIdFromMessage(message)`（解析 `plan_run:<id>` 房间名）；非空时同时失效 `planRunCustomArtifactsAll(runId)` 与 `planRunLiveState(runId)`（后者驱动 `live.jobs[].custom_4c` 刷新）。
   - 在既有 `case 'v2.job.completed'` 同步失效 `planRunCustomArtifactsAll(runId)`，保证 5B 排空与终态收尾直传落桶后产物列表收敛；保留原有 log-monitor 与缓存 patch 不变。
3. **门控、摘要与事件（`V2Custom4CPanel.tsx`，挂载于 `V2RunMonitoringPanel.tsx` 底部）**：
   - 父组件底部以 `<V2Custom4CPanel runId={runId} live={live} />` 挂载于既有 `v2-run-monitoring-panel` section 内（子面板用顶部分隔线区分，不另嵌卡片边框，保持父布局）。子组件所有 hooks 无条件执行，仅当 `live && live.v2_enabled !== false && (live.execution_engine === 'v2' || live.execution_engine === 'mixed')` 且 `runId > 0` 时 `shouldQuery=true`；否则 `useInfiniteQuery` 的 `enabled: false` 且组件返回 `null`（纯 V1 / `v2_enabled=false` 零网络请求）。子组件从不调用 `planRunLiveState`。
   - 4C 摘要与事件直接读父组件已下发的 `live.jobs[].custom_4c`：按作业展示 `ticks / errors / upload_ok / upload_errors` chip 与 `device_serial`；按步骤展示 `action_name@action_version`、`step_key`、`last_outcome`（语义色 chip）、`last_tick_unix_ms`（`formatTimeFromMs` 展示并附 `data-last-tick-ms` 与 title 原值）、`last_message` 与标量 `last_metrics` 摘要（优先 `decision`、`recovery_count` 再按字母序，`key=value` 形式最多 8 项）。非 `live` 或空摘要显示克制空态文案。
   - 事件列表跨作业汇总 `events[]`，按 `ts_unix_ms` 倒序最多取 20 条，展示事件名、`job_id`/`step_id`、`detail`、时间（附 `data-ts-unix-ms`）；匹配 `/restart|recover|heal|reboot|kill/i`（含 `systemui_restarted`）的事件加 `STATUS_CHIP.warning` 的「自愈」角标与警示底色，普通事件用 muted chip。
4. **产物列表、筛选、降级横幅与下载安全**：
   - 列表用 `ui/table` 原语渲染 `filename`（附 `rel_path` 与 `object_key` title）、`job_id`、`step_key`、`size_bytes`（`formatBytes` + `data-size-bytes` 原值）、`last_modified`（`formatDateTimeFull` + `data-last-modified`）。用 `ui/searchable-select`（Portal 浮层，不被 `overflow-hidden` 面板裁切，符合动态列表筛选规范）按 `job_id` 筛选；候选项取 `live.jobs` 并兼容当前列表/筛选态中额外出现的 `job_id`。
   - 游标分页：当末页 `truncated && next_cursor` 时展示「加载更多」，点击调用 `fetchNextPage()`（传 `cursor`），加载后按 `object_key` 去重拼接；WS 失效时按最新页 `next_cursor` 顺序重取已加载页。运行非终态且列表 `v2_enabled !== false` 时 `refetchInterval=30_000`，终态停轮询但保持 WS 失效触发活跃查询刷新。
   - `degraded === true`（任一页降级）展示 `ALERT_BOX.warning` 横幅：只对 `degraded_code` 做白名单正则 `/^[A-Z][A-Z0-9_]{0,63}$/` 放行显示（否则固定显示 `DEGRADED`），说明文案仅取内置中文映射，不拼接任何原始异常串/endpoint/IP。
   - 下载交互：点击行内「下载」调用用户态 `planRunCustomArtifactDownloadUrl(runId, { object_key })`；返回的 `download_url` 必须同时通过 `http://`/`https://` 前缀检查与 `new URL().protocol ∈ {http:, https:}` 检查，再交给模块级纯函数 `triggerBrowserDownload`：创建临时 `<a href rel="noopener noreferrer">`、挂入 `document.body`、原生 `click()`、在 `finally` 中立即 `remove()`。**全程不发 `fetch`/`axios` XHR**，靠服务端 `Content-Disposition` 附件头由浏览器原生导航下载避开 CORS。
   - 防双击与非阻塞错误恢复：以 `useState(() => ({ keys: new Set<string>() }))` 持有稳定可变 Set，在进入 `await` 前同步 `has/add` 拦截同拍双击，并以 `downloadingKeys` state 同步按钮 `disabled`/spinner（仅当前 `object_key` 置 loading，其他行按钮不禁用）；出错时仅显示组件内固定中文 `role="alert"` 横幅（不回显 `err.message`，可手动关闭或下次下载自动清除），`finally` 恢复该行可点击状态。
5. **语义 Token 合规**：全部表面、边框、文字与状态色取 `@/design-system/tokens`（`TEXT`、`STATUS_CHIP`、`ALERT_BOX`）与既有 Tailwind 语义类（`border-border`、`bg-background`、`bg-muted/30`），零 `red-500`/`slate-*` 硬编码色板，亮/暗主题随 CSS 变量自适应。

## Alternatives

- **复用 `v2Api.artifacts.presignDownload`**：拒绝。该端点要求 `X-Agent-Secret` 且无 `plan_run_id` 围栏，浏览器普通登录用户既无权限也不应接触 Agent 密钥，且绕过 run 前缀隔离。
- **对预签名 `download_url` 发 `fetch`/`axios` 取 Blob 再保存**：拒绝。对象存储跨源预签名 GET 走脚本读取需对方开启 CORS，极易触发浏览器拦截；改用服务端 `response-content-disposition` 配 `<a href>` 原生导航下载不读取响应体、不受 CORS 限制。
- **用普通 `useQuery` + 组件 state 手工累加多页**：放弃。WS 触发 `planRunCustomArtifactsAll` 前缀失效时普通 `useQuery` 只刷新当前 cursor 单页，已累加在 state 里的后续页仍是旧快照且游标漂移会产生重复/空洞；`useInfiniteQuery` 原生按序重取全部已加载页并传递最新 `next_cursor`（此偏离已按 D12 写入 PR「偏离说明」）。
- **用 `useRef<Set>` 做防双击集合**：放弃。实测 ESLint `react-hooks/refs` 会把闭包读取 `useRef.current` 的回调经自定义组件 `<Button onClick={...}>` 调用判为渲染期访问 ref（原生小写 `<button>` 不报、`<Button>` 必报）；改用惰性 `useState` 持有稳定可变 Set 达到相同的同步互斥效果且零 lint 豁免。
- **原生 `<select>` 做 job_id 筛选**：未选。候选作业数随 run 动态变化且可能超过 8 项，且父卡片 `overflow-hidden` 会裁切非 Portal 下拉；`SearchableSelect` 为仓内 D1 规范控件。

## Verification

以下命令均在本 worktree（`.wt/v2-s6-u3-frontend-4c-panel`，基线 `origin/main@c2037de06` 含 U2 合并）实际运行：

1. 单测（`frontend/`）：`npm exec vitest -- run src/hooks/useRealtimeV2.test.tsx src/components/plan-run/V2RunMonitoringPanel.test.tsx src/components/plan-run/V2Custom4CPanel.test.tsx` → **PASS（3 文件 24 passed）**（`useRealtimeV2` 7、`V2RunMonitoringPanel` 9、`V2Custom4CPanel` 8）。
2. 邻接回归（`frontend/`）：`npm exec vitest -- run src/pages/execution/PlanRunDetailPage.test.tsx src/components/plan-run` → **PASS（22 文件 287 passed）**，含 `PlanRunDetailPage` 纯 V1 不挂载 V2 监控与 V2 挂载监控的既有集成用例。
3. 类型检查与构建（`frontend/`）：`npm run type-check`（`tsc --noEmit && tsc --noEmit -p tsconfig.node.json`）与 `npm run build` → **均 exit 0**。注：派单写的 `npm run typecheck` 在本仓 `package.json` 不存在同名脚本（实跑返回 missing script 并提示 `type-check`），故按真实脚本 `type-check` 执行。
4. ESLint（`frontend/`）：`npx eslint <本次改动的 8 个 TS/TSX 文件> --max-warnings 0` → **PASS（exit 0，0 warning）**。
5. 前端守卫 pytest：派单给的 `backend/tests/test_frontend_filter_workbench_guard.py` 不存在，实际文件为仓库根 `tests/test_frontend_filter_workbench_guard.py`；实跑 `.venv/bin/python scripts/run_pytest.py tests/test_frontend_filter_workbench_guard.py` → **PASS（8 passed）**，验证无原生 `<table>`、无可点击 `TableRow` 误用、无硬编码 Tailwind 色板、无 `window.alert/confirm`、无自定义 `aria-modal`。
6. 内网 IP 脱敏：`.venv/bin/python tools/dev/check-internal-ip-leak.py --check` → **PASS（5159 个文件无真实内网主机地址）**。
7. 快速门禁：`.venv/bin/python scripts/run_gates.py check:quick` → **PASS（`[OK] check:quick (19 gates)`，含 gov-surface、knip、tsc、eslint、openapi-drift 等）**。说明：首次跑 `check:quick` 在 `knip` 红于 `openapi-typescript` Unused/Unlisted binary——根因是本机主 checkout 的共享 `frontend/node_modules` 尚未安装 `package.json` 已声明的 `openapi-typescript@7.13.0`（干净 `origin/main` 的主 checkout 跑 `npm run knip` 同样红），与本单元 diff 无关；为避免改动共享 `node_modules` 或 `package-lock.json`，在本 worktree 内建立独立 `node_modules` 目录（既有包软链、`openapi-typescript` 及其缺失依赖从本机 U2 worktree 复制/链接），随后 `knip` 与完整 `check:quick` 全绿。源码 `package.json`/lockfile 零改动。
8. 负向变异自证（python 备份原字节 → 改入 → 跑对应 vitest → `finally` 还原并校验 sha256 一致）：
   - M1（`enabled: shouldQuery` 改为 `enabled: true`）→ `V2Custom4CPanel.test.tsx` **红（rc=1）**。
   - M2（绕过 `isSafeHttpUrl` 协议白名单）→ **红（rc=1）**（`javascript:`/`data:` 用例抓到 `<a>` 点击）。
   - M3 初版（仅去掉 `inFlightGuard.keys.has` 检查、保留按钮 `disabled`）→ **仍为绿（rc=0）**：说明组件同时存在 `Set` 守卫与按钮 `disabled` 两层防双击冗余，去掉一层后 `disabled` 仍拦截浏览器双击。随后 M3b **同时移除两层** → **红（rc=1）**（两次点击发出 2 次请求被防双击用例抓到）。
   - M4（下载路径改调 `v2Api.artifacts.presignDownload`）→ **红（rc=1）**（静态源码断言与 mock 调用双重拦截）。
   - M5（删除/改名 `v2.custom_artifact.uploaded` case）→ `useRealtimeV2.test.tsx` **红（rc=1）**。
   - M6（`v2.job.completed` 去掉 `planRunCustomArtifactsAll` 失效）→ `useRealtimeV2.test.tsx` **红（rc=1）**。
   所有变异文件均已还原且 sha256 校验一致，复跑三份测试全绿。
9. 隔离预览真实浏览器核验（ADR-0078 D4.2 / `ui-preview-review`）：以 `tools/dev/ui_review_env.py up --sha <提交SHA>` 拉起独立 compose 栈 `stp-ui-review`（不触碰生产 `127.0.0.1:8000` 与 `dist-prod`），用 Chromium（Playwright）拦截 run API 注入共享向量，在亮色与暗色主题下核验 4C 摘要、自愈标注、降级横幅、筛选与分页渲染、`1440×900` 与 `1280×800` 视口 `scrollWidth <= clientWidth`、点击下载触发真实浏览器 download 事件且字节一致、零 console error、零对预签名 URL 的脚本 `fetch`；核验完成后执行 `ui_review_env.py down` 清理容器。实测数值记录于 PR 正文。

## Revisit

- 待 U4 三个业务脚本族完成登记/发布、`15.201` 同 SHA 部署后，由未参与实现的独立面在真实用户入口执行 #4767 §5 的 L4（S-A–S-D，含 admin/非 admin Chromium 下载与脱敏核对），通过后方可汇报 `#4523` 用户诉求闭环；未通过 L4 前本单元任何交付状态都不得标为「4C 用户闭环」。
- **WS 失效节流观察（非阻塞）**：图层快照一次产出 11 个文件并逐个触发 `v2.custom_artifact.uploaded`，当前按方案对每条事件立即失效 `planRunCustomArtifactsAll` 与 `planRunLiveState`。TanStack Query 对同键并发 refetch 有合并/取消语义，短窗口内不会无限叠加；但若 L4 或后续压测观测到监控页 `live-state`/`custom-artifacts` 请求频率明显尖峰，可在 `useRealtimeV2` 内按 `runId` 加 200–500ms trailing debounce（不改变事件契约与键结构）。
- 若单作业产物规模长期远超单页 50 条且频繁翻页，再评估后端按修改时间增量拉取或缩小默认页大小；当前游标分页 + 有界页大小已满足只读观测入口。

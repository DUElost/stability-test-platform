# #4708 V1 jira-handoff ExpTime Java Date 解析与展示归一化（V1 冻结期最小过渡补丁）

Status: implemented
Class: bug-fix
Related: #4708, #4689, #4710

## Decision

> **过渡定位**：本变更按 Owner 在 #4708 评论（2026-12-28）的 **V1 裁决**实施，属于 **V1 冻结期最小数据正确性过渡补丁**（依据 #4689 冻结期最小数据正确性特例授权留痕）。**终态出口 = #4689 Tier 2 随 V2 切量退役**；V2 同源根治（V2 Go Agent MTK 采集器 `collector_mtk.go` 硬编码 `OccurredAtUnixMs` 等设备事件时间链路）见追踪单 **#4710**。V1 冻结期不借机扩展架构重构范围。

修复 V1 交付侧 `parse_exp_time_utc` 无法解析上游扫描报表中 Java `Date.toString()` 格式 `ExpTime`（如 `"Sat Dec 19 21:19:43 CST 2026"`）的问题。此前该格式一律返回 `None`，触发 `classify_event_baseline` 的 `clock_fallback=True` 并误回退 `DLE.detected_at`（平台首次观测时间）判定 `current/baseline`，导致时钟正常事件被标「坏钟回退=是」、历史残留归属随观测时间漂移。

变更范围严格限定在 Owner 裁决白名单（2 个源文件 + 1 个测试文件 + 本 note）：

- `backend/services/jira_handoff_identity.py`
  - 新增模块内私有正则与查表常量：`_JAVA_DATE_EXP_TIME_RE`、`_EXP_TIME_MONTHS`（显式英文月份 `jan`–`dec` 映射，不依赖 C locale `strptime("%b")`）、`_EXP_TIME_TZ_OFFSET_HOURS`（`UTC/GMT/Z=0`、`CST/CT/HKT/SGT=8`、`JST/KST=9`）与 `_EXP_TIME_TZ_OFFSET_RE`（`±HHMM` / `±HH:MM`）。在模块内纯函数实现，**不 import `backend.agent.aee`**（保持 `backend/services` 对 `backend/agent/aee` 零反向依赖）。
  - `parse_exp_time_utc`：保留原有 ISO（含 `Z` / 显式 offset）与 `_EXP_TIME_FORMATS` 5 种无时区数字格式行为不变（无时区按 `_SHANGHAI` 解释）；末尾追加 Java Date 分支——无 `tz` token 按 `_SHANGHAI`（`+08:00`），已知缩写按上表，显式偏移经 `%z` 解析；未识别的非空时区缩写（如 `PST`、`UNKNOWNTZ`）与非法日期（如 `Feb 30`）返回 `None`。返回 UTC aware `datetime`。
  - 新增纯函数 `normalize_exp_time_display` 并加入 `__all__`：`None` / 空白返回 `""`；`parse_exp_time_utc` 成功返回 `YYYY-MM-DD HH:MM:SS`（转 `_SHANGHAI`），失败原样返回去空白后的原文（不静默丢弃，`2010-01-01 00:00:00` 往返不变，不影响 `< _BAD_CLOCK_FLOOR_UTC` 坏钟回退语义）。
  - 接入点 1：`_read_org_xls_rows` 的 `"ExpTime"` 列改用 `normalize_exp_time_display(_cell(vals, "ExpTime"))`，使下游 `classify_event_baseline`、事件排序键、`manifest.builds[].events[].exp_time`、`review_workbook` Sheet 4（全部唯一事件）及 `_write_build_org_input_xls` 合并输入统一拿到归一化值。
- `backend/services/jira_handoff_builder.py`
  - 接入点 2：`issues[].form_fields["ExpTime"]` 以 `normalize_exp_time_display(final_fields.get("ExpTime") or rep_event.fields.get("ExpTime", ""))` 兜底，防止上游 `-dedup_org` 的 `final_xls` 透出未归一化原串，同时覆盖 `preview_xls` 与 `manifest.builds[].issues[].form_fields.ExpTime`。
- `backend/tests/services/test_jira_handoff_b11_u1.py`：新增 `parse_exp_time_utc` 参数化正反例、`normalize_exp_time_display` 契约测试、`classify_event_baseline` #4708 真实样本归属测试，以及混含 Java Date 历史 SWT 与数字格式本次 ANR 的 `create_handoff_bundle` 端到端集成测试（断言 4 处产物列全部 `YYYY-MM-DD HH:MM:SS`、历史 SWT 判 `baseline` 且坏钟回退列为 `"否"`、事件按 `ExpTime` 排序历史在前）。

未触碰 `backend/agent/`、`jira_handoff_export.py`、DB 模型 / 迁移、DLE、V2 文件与前端文件。

## Alternatives

- **直接复用 `backend.agent.aee.timestamp.parse_timestamp`**：放弃。Owner 裁决明确禁止 `backend/services/` 反向 `import backend.agent.aee`（`jira_handoff_identity.py` 现有 `backend.agent.contracts.*` 纯契约导入不属此列，但 `timestamp.py` 位于 `backend/agent/aee/`）；且该函数对未识别时区保持 naive 而不返回 `None`，与交付侧 fail-closed 回退契约不同。本地模块内查表纯函数改动最小且无分层穿透。
- **用 `strptime("%a %b %d %H:%M:%S %Z %Y")` 解析**：放弃。`%b` 依赖宿主 C locale（非英语 locale 下解析英文月份缩写失败），`%Z` 在 glibc 下对 `CST` 等缩写的处理不可移植且常静默忽略未知时区，无法保证「未识别时区返回 `None`」。
- **顺带在 V1 修 `device_timestamp` 回填与面板展示（原 #4709 方向）**：放弃。Owner 已裁决 #4709 不在 V1 实施、合并转入 V2 单 #4710；且超出本次白名单与 #4689 冻结期最小特例边界。
- **在导出层（`jira_handoff_export.py`）统一清洗**：放弃。白名单严禁修改 `jira_handoff_export.py`；在 `_read_org_xls_rows` 入口归一化可同步修正 `classify_event_baseline` 的输入时间，若只在导出层清洗则归属判定仍用错 `detected_at`，治标不治本。

## Verification

- 单元与集成测试文件 `backend/tests/services/test_jira_handoff_b11_u1.py`：经 `env -i PATH="$PATH" PYTHONPATH=. .venv/bin/python scripts/run_pytest.py backend/tests/services/test_jira_handoff_b11_u1.py -q` 实跑 **54 passed**（原 27 项 + 新增参数化展开后 27 项）。
- Mutation 反向验证（每次变更与恢复均清除 `__pycache__/test_jira_handoff_b11_u1*.pyc`）：
  - 将 `m = _JAVA_DATE_EXP_TIME_RE.match(text)` 临时改为 `m = None`：`-k 4708` 下 **13 failed, 14 passed**（Java Date 解析、`classify_event_baseline` 与端到端用例如期变红）；
  - 仅去掉 `_read_org_xls_rows` 的 `normalize_exp_time_display` 调用：端到端用例如期失败于 `exp_time` 列表顺序与归一化断言（未归一化时 `"Sat Dec..."` 字典序排在 `"2026-..."` 之后）；
  - 恢复后重跑 **54 passed**。
- 全套交付测试：经内存保护 runner 实跑 `env -i PATH="$PATH" PYTHONPATH=. .venv/bin/python scripts/run_pytest.py backend/tests/services/test_jira_handoff*.py -q`（共 5 个文件 `b11_u1` / `b11_u3` / `evidence_publication` / `periodic_snapshot` / `placeholder_device_id`），结果 **93 passed，EXIT=0**（43.43s）。
- 静态门禁：`./scripts/project_python.sh scripts/run_gates.py check:quick` 实跑 **[OK] check:quick (19 gates)** 全绿（含 ruff、eslint、tsc、knip、layering、gov-surface、openapi-drift 等）。注：本 worktree 初次软链主检出 `node_modules` 时因主检出依赖未随 12-09 后的 `package.json` 更新、缺 `openapi-typescript` 导致 `knip` 基线红；已在 worktree 内 `cp -al` 隔离后离线补装依赖（未改主检出依赖目录，且已还原 `npm install` 顺带变动的非白名单 `package-lock.json`）后复跑通过。

## Revisit

- **#4689 Tier 2 随 V2 切量退役**时，本模块的 V1 Java Date 解析/展示兜底随 V1 handoff 链一并退役评估，不将过渡分支搬进 V2。
- 在退役前，若上游扫描工具后续把 `ExpTime` 统一改为无时区数字格式或新增其它非 Java Date 文本（如带毫秒的 ISO 变体、其它时区缩写），`parse_exp_time_utc` 的白名单策略（未知时区返回 `None` 走显式 `clock_fallback`）仍能保证坏值显式回退而不误判 `current`；届时先按真实样本扩充格式表并同步补单测。

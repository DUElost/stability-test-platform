# #4611 T1-5a-cp：现网 MTK 去重/上传与 15.4 导出安全止血

Status: implemented
Class: bug-fix

## Decision

按 #4611 定稿（`issuecomment-7938970017` / `issuecomment-7949368640`）拆分单元 **T1-5a-cp** 的范围，仅修纯控制面急症（不改 Agent 目录、不改前端 `types.ts`/`schema.d.ts`、零数据库迁移）：

1. **`#4601-1`**：`agent_device_log_events._should_suppress_auto_upload` 先判 `event_type == "UNIVIEW"` 归属 `unisoc`，避免 `platform=""`/`"UNKNOWN"` 的 `UNIVIEW` 经 `dedup_platform_for_device_platform` 兜底成 `mtk` 而误入 MTK 策略。
2. **`#4601-4`**：`saq_tasks.upload_task` SQL 引入 `_effective_platform_sql`，把空/`UNKNOWN` 平台归一化为 `mtk`，同时作用于 held 平台排除与 `partition_mode DEDUP_FIRST` 判定，空/`UNKNOWN` 平台的 MTK DLE 不再漏拦而被误标 `UPLOAD_PENDING`。
3. **`#4601-3`**：`dedup_extract._select_upload_scan_artifacts` 按 `(host, platform, scan_round_id)` 分组做轮次隔离，`scan_round_id IS NULL` 存量行自成一桶（不抛错、不误丢）；`*_dedup_org_*.xls` 增加 xlrd 可读性校验，损坏/截断的非空去重表回退原始表；`collect_upload_event_dir_names` 的 `target_host_ids` 过滤保留 `host_id IS NULL`/空串历史行并按文件名主机键匹配。
4. **`#4602-1`**：`jira_handoff_identity.extract_serial_and_entry` 拒收 `.`/`..` 与非法路径段；`jira_handoff_export` 对 manifest 中 `serial`/`entry` 做单一安全路径段校验，并在 `_copy_representative_dir_safe` 的 `exists` 分支与 `mkdir` 前、以及 `_prepare_final_form_issues` 的 UNISOC/MTK 终验分支执行全祖先无软链校验。
5. **`#4602-2`**：`_DETAIL_DEVICE_ID_RE` 收敛为 `scan_membership.DETAIL_DEVICE_ID_RE` 单一共享常量（不要求行首锚定，且不吞 `,`/`;`/空白/换行），`jira_handoff_identity` 直接引用同一对象。
6. **`#4602-3`**：`ensure_dec_for_entry` 将 `_ACTIVE_EXTRACT_COUNT` 的进入/退出纳入 `try/finally`，`mkdtemp` 异常（如 `ENOSPC`）不再永久泄漏计数；`_resolve_dec_extract_work_base` 拒绝相对路径/`..` 的 `work_dir`，并按选中 `.dbg` 的 `size * 8.3` 膨胀估算参与空间前检。
7. **`#4609-2`**：`plan_run_result_views._read_dle_uniview_summary` 复检 `resolved.exists()`，路径不存在时不再上浮父目录，并复检 `entry_dir.is_relative_to(allowed_root)` 防白名单存储根未挂载时越界读取。

## Alternatives

- **`UNKNOWN`/空平台继续按 `dedup_platform_for_device_platform` 统一兜底**：否决。`UNIVIEW` 的平台归属在事件类型上无歧义，平台字段为空/`UNKNOWN` 只代表 ADB 抖动，不应覆盖事件类型的平台归属。
- **`_select_upload_scan_artifacts` 将 `scan_round_id IS NULL` 视作通配匹配任意轮次**：否决。那会让历史轮次去重表继续遮蔽新轮原始表，重演跨轮遮蔽静默丢数；NULL 自成一桶既兼容存量又隔离新轮。
- **`upload_task` 只在 `NOT EXISTS` 或只在 held 子句归一化平台**：否决。两处守卫都按 `platform` 判断分区归属，只修一处会在另一半路径继续漏拦。
- **导出路径仅校验叶子符号链接**：否决。`merge_existing` 下 `folder_dir/<serial>` 为符号链接时，叶子检查看不到祖先越界且会在外部目标内建目录；必须全祖先校验，且 `mkdir` 前先校验。
- **DEC 补解仅把 `MIN_FREE_MB` 调大**：否决。`.dbg` 大小差异可达数十倍，固定阈值要么浪费要么仍写满；按实际 `.dbg` 膨胀估算才能同时保护根盘与小文件场景。

## Verification

- 新增无 DB 回归单测：`tests/test_t1_5a_cp_dedup_handoff_safety.py`（39 例，覆盖上述 7 项，含 SQLite 内存库直跑 `upload_task` SQL、`mkdtemp` ENOSPC 计数归零、损坏 `.xls` 回退、`scan_round_id IS NULL` 兼容、`entry=".."` 与软链越界、`_read_dle_uniview_summary` 越界拒绝）。
- 补充 DB 回归：`backend/tests/services/test_dedup_extract.py`（`host_id IS NULL` 历史行定向过滤）、`backend/tests/services/test_jira_handoff_b11_u3.py`（`entry`/`serial=".."` 拒导出、`merge_existing` 符号链接祖先拒写且不落 `.DEC`）。
- 实跑命令与结果见 PR 正文。

## Revisit

- 本单元为纯控制面部署即生效；Agent 侧 `UNKNOWN→mtk`（`#4600-8`）与前端 `types.ts` 清理已按 Owner 拆分至 `T1-5a-agent` / `T1-5a-fe`，不在本 PR。
- `#4601` 剩余的混跑准入（`partition_mode_admission` 平台归一化）与空候选单 500 仍按第二梯队 B21 多主机展锐门禁推进；`#4602` 其余权限/并发项与 `#4609` 其余可观测性项维持原单跟踪。

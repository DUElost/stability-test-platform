# `-match_issues` 请求透传 ExpType：build_request 补充 exp_type

Status: implemented
Class: feature

## Decision

控制面 `backend/services/scan_membership.py` 的 `build_request()` 在构造
`stp.issue_match_request` 时，为每条 `existing` 问题签名和待匹配 `rows` 补充可选
`exp_type` 字段：

- `existing`：从 `issue.signature_raw` JSON 读取 `exp_type`，缺省为 `""`；
- `rows`：从成员关系 sidecar 的 `representative_signature` 读取 `exp_type`，缺省 `""`。

在 Scan-Result-GT `RULE_VERSION=2` 下，去重前置键已固定为
`ExpClass + ExpType + Package`；控制面若不透传 `exp_type`，`-match_issues` 收到的
所有请求行都会落入空子类型，无法实现跨子类型隔离。请求 schema 保持
`stp.issue_match_request` v1.0，字段为可选增量；旧签名/旧 sidecar 缺省值仍可运行，
但缺省值视为空子类型，不与带具体 `ExpType` 的条目交叉匹配。

## Alternatives

- **保持 build_request 不传 exp_type**：否决。工具无法区分跨 ExpType 的旧问题，
  会使去重 v2 的隔离在控制面匹配路径失效。
- **把 exp_type 设为必填并升级 schema**：不采用。会破坏已有 v1.0 调用方与旧签名，
  先以可选字段兼容上线；后续若要求强制字段，再按契约版本流程推进。
- **在控制面本地做 ExpType 合并判断**：不采用。匹配规则只能由受版本管理的工具提供，
  控制面只负责透传平台字段。

## Verification

- `backend/tests/services/test_b21_unisoc_dedup_first.py` +
  `backend/tests/services/test_shadow_merge.py`：`42 passed`
- 单测覆盖 `existing`/`rows` 的 `exp_type` 透传、缺失签名/旧格式默认 `""`、
  `read_report` 与 `match_issues` 路由
- `git merge-tree --write-tree origin/main HEAD` 通过，无冲突
- 上游 Scan-Result-GT 2.1.2 已发布并登记（`tool_manifest.json`）；控制面配置已切换到
  `Scan-Result-GT/2.1.2`

## Revisit

- 合并部署后抽查 `-match_issues` 请求体与匹配结果，确认携带 `exp_type` 的 ANR/JE/NE/SWT/KE
  代表按 `(ExpClass, ExpType, Package)` 隔离；旧问题签名缺少 `exp_type` 时可能只能按空子类型参与，
  需要通过重新扫描/签名回填获得完整字段。

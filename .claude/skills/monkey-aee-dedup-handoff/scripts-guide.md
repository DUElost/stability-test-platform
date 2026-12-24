# monkey-aee-dedup-handoff 固化参考脚本（scripts/，按需参考）

本文承接 [SKILL.md](SKILL.md) 附录，列出 `scripts/` 下 6 个清洗版实跑脚本的用途、数据链与使用红线。仅当执行者需要参照 `per-build` 管线样本脚本编写本批次脚本时读取本文。

`scripts/` 收录 2026-11 实跑 `per-build` 管线的清洗版（6 个脚本）：去掉硬编码口令与内网 IP 全地址、
标注 `CONFIG` 区与来源，供执行者按 [SKILL.md](SKILL.md) §2 的命令模板对照复用。执行者不得把它们当成通用工具原样执行。
`batch` 形态（单批次 5 页汇总工作簿、厂商表单回填）的上游脚本未收录，执行者按 [SKILL.md](SKILL.md) §2 命令模板自行实现。

数据链：`master_frozen.json` → `merge_input/<build>_org.xls` → `*_dedup_org_*.xls` + `*_members.json` → `result.json`。

| 脚本 | 作用 | 对应 SOP |
|---|---|---|
| `01_freeze_events.py` | 冻结 `CUT` 快照、查 PG 写 `master_frozen.json`、按 build 汇总 | 阶段 A |
| `02_stage_events.py` | 中心存储最小文件集 + Agent host tar 拉取到 `$STAGING` | 阶段 B |
| `03_consolidate_dedup.py` | 生成合并输入 `_org.xls` 并跑 `-dedup_org` | 阶段 D |
| `04_copy_representatives.py` | 整目录复制代表事件 + `.DEC`，记录失败清单 | 阶段 G |
| `05_make_jira_form.py` | 直接生成含真实 `Count`/`DeviceCount` 的 Jira 表单 | 阶段 H 步骤 20 |
| `06_verify_forms.py` | 校验各 build 表单行数、计数与 `Path` 存在 | 后置验证 |

红线：

- **执行者必须先按现场改 `CONFIG` 区**（run 集合、`CUT`、锚点 run、build / folder / 目录名、工作目录），再运行脚本；执行者不得原样执行 2026-11 的常量。
- **执行者必须用 `/home/debian13/start-log-scan-releases/2.1.0/venv/bin/python` 运行这些脚本**（含 `xlrd` / `xlwt`）；仓库 `venv/bin/python` 不带这两个库。
- **执行者必须经环境变量 `PGHOST` / `PGUSER` / `PGDATABASE` / `PGPASSWORD` 提供查库目标与凭据**；`01_freeze_events.py` 缺失任一即 fail-closed 退出，`PGUSER` 必须取只读角色。执行者不得把值写回脚本、命令行或文档。
- **执行者不得把 `scripts/` 里的参考实现当作生产工具或 CI 门禁**。脚本未参数化、未写测试、未在现场参数下复跑，只作可检索的实跑样本；权威逻辑以 [SKILL.md](SKILL.md) §2 的命令模板为准。
- **执行者不得把内网 IP 全地址写回 `scripts/`**；UNC 用 `172.21.x.x` 脱敏形态。

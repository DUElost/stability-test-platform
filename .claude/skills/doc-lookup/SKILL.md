---
name: doc-lookup
description: 仓库文档按权威分层（L1 现行权威 / L2 变更与事故追溯 / L3 历史快照与评审 / L4 归档与已取代）检索 SOP。触发时机：需要查现行架构 ADR、模块设计契约、运维手册或环境变量规范，追溯历史 bugfix 原因、某 GitHub Issue 或代码文件的决策背景，查阅 docs/reviews 历史代码状态快照与评审结论，或撰写新 Agent Note / ADR 前核查既有先例时。
---

# 仓库文档逻辑分层检索 SOP

适用条件：执行者检索仓库内任意规范、设计、历史 bugfix 笔记、现场事故复盘、历史评审快照或归档文档时使用本流程。

> 警告：执行者不得直接整篇读取大型索引或用无过滤全局搜索把 L1 现行权威与 L2/L3 历史快照混为一谈。误将历史评审快照或已被取代的 ADR 当作现行规范，会导致错误实现。

## 逻辑权威分层（工具自动判定）

| 层级 | 覆盖范围 | 回答的问题 |
|---|---|---|
| **L1 现行权威** | `AGENTS.md`、状态为 `Accepted`/`Proposed` 的 `docs/adr/`、`docs/design/` 现行正本（含 `Living`/`Accepted`/`已实施`）、`docs/development/`、`docs/operations/` 常驻手册、`docs/prd/`、`docs/acceptance/`、`.claude/skills/` | 现在的设计、契约或流程是什么 |
| **L2 变更与事故追溯** | `docs/notes/{bug-fix,feature,architecture,process,testing,simplification}/` 与 `docs/operations/incident-*` | 为什么当年这样修改、踩过什么坑、放弃了什么备选 |
| **L3 历史快照、评审与草案** | `docs/reviews/` 与 `docs/design/` 中明示为「设计草案」的未定稿设计 | 过去某基线时点的代码状态快照、多轮评审记录或设计草案 |
| **L4 归档与已取代** | `docs/archive/`、`docs/notes/archived/`、`Superseded`/`Deprecated` ADR、带 `Superseded-By:` 或 `Status: rejected` 的文档 | 仅用于历史考古，不作为现行实现依据 |

## 检索流程

按顺序执行以下步骤：

1. 判定本次检索意图，选择对应模式。
   - 如果查询现行规范、架构契约、环境变量或操作手册，使用 `--mode current`（仅检索 L1）。
   - 如果追溯历史 bugfix 根因、设计取舍、某 Issue 或某代码文件的踩坑记录，使用 `--mode trace`（仅检索 L2）。
   - 如果查阅历史代码状态快照或过往专项评审结论，使用 `--mode review`（仅检索 L3）。
   - 如果跨层级关联查找同一主题，使用 `--mode all`（按 L1 → L2 → L3 分组返回，默认排除 L4）。
2. 使用项目 Python 入口运行 `tools/dev/doc_search.py` 获取紧凑摘要卡片。

```bash
# 1) 查现行契约与设计（L1）
.venv/bin/python tools/dev/doc_search.py "<关键词>" --mode current --limit 8

# 2) 查历史 bugfix 与事故追溯（L2），可组合 --class / --issue / --file / --since
.venv/bin/python tools/dev/doc_search.py "<关键词>" --mode trace --class bug-fix --limit 8
.venv/bin/python tools/dev/doc_search.py --issue 4280 --mode all --limit 8
.venv/bin/python tools/dev/doc_search.py --file backend/services/device_return.py --mode trace

# 3) 查历史代码状态快照与评审（L3）
.venv/bin/python tools/dev/doc_search.py "<关键词>" --mode review --limit 6

# 4) 需考古已取代 ADR 或历史归档（L4）时显式放开
.venv/bin/python tools/dev/doc_search.py "<关键词>" --mode all --include-archived --limit 10
```

   预期：命令输出按层级分组的紧凑卡片（路径、层级、状态/版本、日期、摘要与命中行号）。
3. 如果结果为空且当前模式为 `current`，切换为 `--mode all` 或精简关键词重试。
4. 如果命中卡片带有 `⚠ 已取代 → <目标>`，转而优先检索并读取目标文档。
5. 根据卡片摘要与命中行号，筛选最相关的 1–3 篇文档，按需读取对应章节原文。

> 警告：下一步涉及将文档结论用于代码修改或事实陈述。执行者不得把 L2 历史笔记、L3 评审快照或 L4 归档中的字段名、行号、接口形态直接当作现行代码事实；引用过时结论会导致错误修改或误导排障。

6. 如果准备引用 L2 或 L3 文档中的代码行为、配置项或状态机断言，使用源码搜索或 `Read` 对照当前仓库源码与测试交叉核验。
   预期：每一条将用于决策或回复的实现断言，均已在当前代码与测试中得到证实；文档与代码冲突时，以代码与测试为准。

## 写新文档前的防重复检查

作者新建 Agent Note、运维手册或 ADR 前，按顺序执行以下步骤：

1. 运行同主题检索，检查仓库是否已有现存文档。

```bash
.venv/bin/python tools/dev/doc_search.py "<主题关键词>" --mode all --limit 8
```

2. 如果已有同主题有效 Agent Note，优先在原文档追加或更新，避免同类问题分散在多份碎片文件中。
3. 如果新文档完全取代旧笔记或旧方案，在旧文档头部增加 `Superseded-By: <新文档路径>`，使检索工具自动降权并提示新入口。
4. 作者建议在排障类或易混术语类 Agent Note 头部补充一行 `检索词：词1、词2`，提升后续召回精度。

## 文档健康体检

执行者检查文档分层规模、导航索引预算占用与 `proposed`/`preview` 滞留状态时，运行体检命令：

```bash
.venv/bin/python tools/dev/doc_search.py --audit
```

预期：输出 L1–L4 文档数量分布、核心导航索引字节占用率与待核销状态清单。

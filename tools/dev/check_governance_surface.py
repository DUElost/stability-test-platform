#!/usr/bin/env python3
"""治理面结构检查（synthesis C-G1 的 L0 层）。

治理面 = CLAUDE.md / AGENTS.md / Harness 适配说明 / .cursor/rules /
AI 门禁 workflow——所有 AI 会话行为的上游事实源。本脚本只做**确定性结构检查**，
不用 LLM：

  S1  CLAUDE.md `@import` 必须独占一行且目标存在
      （事故：写在中文行内静默失效，只能人肉 /context 发现）
  S2  根治理文档、文档地图与 Harness 适配说明的相对链接目标必须存在
      （实测发生过 DOC-MAP 断链）
  S3  .cursor/rules/*.mdc frontmatter 三字段齐全，alwaysApply!=true 时 globs 非空
      （坏 frontmatter = 规则静默不加载，与 S1 同故障类）
  S4  pr-agent.yml 不得存在（advisory review 已下线；回潮须独立裁决）
  S5  required checks 文档↔workflow 互检：ci.yml 定义的 job id
      未在 AGENTS.md 记载，或反之缺 job
  S5x 本地门禁 ↔ CI 对应物配对：每个 GATES key 必须登记锚点，且锚点必须是某 job 的
      真实 step name（合入前门禁还要求所在 job 在 pull_request 事件可达）——#2445
      前用的是 workflow 全文子串，夜间 job 的同名 step 会顶替被删掉的 PR 路径步骤
  S6  常驻入口行数/字节预算，防止按需细节重新膨胀进启动上下文
  S7  .claude/skills/*/SKILL.md frontmatter：name 与目录一致、description 非空
      （写坏 = skill 对 agent 静默不存在，与 S1/S3 同故障类）
  S8  CLAUDE.md 双形态（#857）：指向 AGENTS.md 的 symlink（内容直读，子目录
      ancestor 加载即送达）或恰含 `@AGENTS.md` 单条 import——不得递归导入
  S9  根入口只允许固定的启动级章节；三级及以下（含 ####+ 深层）一律禁止
  S10 class 目录内 Agent Note 必须日期命名（yyyy-mm-dd-主题.md），且 2026-09-05 起
      新增 Note 的 Status/Class 头部与 class 目录一致、四节（Decision/Alternatives/
      Verification/Revisit）齐备（#1299）
  S11 AGENTS.md 锚点逐条在场（硬不变量 + 总原则「已发布脚本不可删改」；防整条删除/改写静默丢失——S4 同模式）
  S12 ADR 索引一致性：头部状态行 ↔ adr/README 主表/DOC-MAP/M7 看板（status 词级
      + 规范位版本），头部行 ↔ 版本记录块**最新版本**（按版本号取最大：书写顺序
      在各形态间不一致，#861/#867 五次复发后的确定性收口）；
      **头部状态行自身必须在场且可解析**（#1524：此前键位粗体/表格形态会让取行
      失败 → 该 ADR 静默退出全部索引校验）；**索引行状态 cell 自身也须在场且可
      解析**（#2035：``**Accepted**`` 这种粗体单元格与裸词不等 → 该行静默退出
      状态比对，实测 8 行）
  S14 代码注释里的 ADR 版本引用 ∈ 该 ADR **已发布版本集合**（#2154 收口，
      #2249 放宽判据）：ADR-0043 v1.1 落地时注释同步漏改一处（同文件另两处已是
      v1.1），全靠人肉 grep 才发现——S12 只管索引面，注释面无人被迫同步。判据
      原为「== 头部规范位版本」，头部 bump 后会把**刻意引用历史版本**的合法注释
      判红（ADR-0032 头部 v0.9、代码引 v0.8 即现实例），也使「给头部补版本」的
      努力制造大面积红灯（#2250），故改为「∈ 项目符版本记录块 ∪ 修订记录章节 ∪
      头部规范位版本」——三种写法都在用（单行罗列 / 续行 / 缩进子项），只读其中
      一种会漏掉整篇 ADR 的已发布版本。
      头部不带版本者不约束（同 S12）；只绑「紧跟 ADR 号的第一个 vX.Y」（沿革叙述
      里的 vX.Y 不误绑）。已发布脚本版本目录（backend/agent/scripts/）内容冻结
      （ADR-0020），扫进去会产出「红灯但不可修」的死结，故排除。
  S15 语义归属表（#2546）：`docs/design/2026-semantic-ownership.md` 表内
      ④ 每行「复议触发器」非空（登记即僵化是真风险，行数不是；#3014 案 2A）
      ⑤ 锚目标若为 docs/adr/ADR-* 则其头部状态必须是 Accepted——表守得住「锚还在」，
        守住不住「锚还指向有效权威」（ADR-0048 v1.1 改标题即实例；#3014 案 2A）。
        非 ADR 目标只由 ② 管存在性与命中数，不重复判状态
      ⑦ 新建 ADR（头部日期 ≥ OWNERSHIP_FIELD_CUTOFF）必须写 `归属域：` 行——
        模板早已列该字段，但「可选」使其 1/51 落地、③ 实际休眠；按 S10 的
        日期 cutoff 先例只约束新建，零 retroactive 红灯（#3014 案 1A）。
        #3093②：日期行由被检 ADR 自己填（改一行即整体消失），故 PR 通道
        （--base）另加 merge-base..HEAD `--diff-filter=A` 的新增判定——
        新增文件一律要求归属域、不读自填日期；base 不可得时打印射程 NOTE。
      ① key 唯一；② 非 TBD 行的 `path :: 定位` 锚可解析且命中恰 1（自带解析器，
      **不**复用 S2）；③ ADR 头部已写 `归属域：semantic-ownership <key>` 时 key
      必须落在表内（字段驱动；未写不报错）。文件缺失则跳过（叠合入 #2751 前）。
        #3204：S15③ 另有 diff 联动面——头部版本号相对 base 变化且带归属域的
        ADR，归属表必须出现在同 PR diff（只在 PR 通道判定；quick 保持现状）。

用法:
    python tools/dev/check_governance_surface.py --check     # 门禁模式
    python tools/dev/check_governance_surface.py --self-test # 正反样例自证

verify-before-asserting: --self-test 对每条规则构造"已知坏样例必红 +
已知好样例必绿"，先证明检查器自身会失败，才允许它去拦别人。
"""
from __future__ import annotations

import datetime
import os
import re
import subprocess
import sys
import tempfile
from urllib.parse import unquote

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# ── 检测器（纯函数，输入文本，输出问题列表；供 --check 与 --self-test 共用）──

# 类 import token：@ 起头 + 含 `/` 或以 .md 结尾（排除纯 @提及、@user 无斜杠）
_IMPORT_TOKEN = re.compile(r"@[\w][\w./-]*(?:/[\w./-]+|\.md)")


def check_imports(text: str, resolve) -> list[str]:
    """S1: CLAUDE.md 中 @import 必须独占一行（裸露形式）；目标须存在。

    反引号包裹的 `` `@path` `` 视为文档转义，放行——那是在解释语法而非使用它。
    跳过 ``` 围栏代码块。
    """
    issues: list[str] = []
    in_fence = False
    for lineno, line in enumerate(text.splitlines(), 1):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        stripped = line.strip()
        tokens = _IMPORT_TOKEN.findall(stripped)
        if not tokens:
            continue
        if stripped.startswith("`"):
            continue  # 文档转义形式
        if stripped != tokens[0]:
            issues.append(
                f"S1 line {lineno}: @import 写在行内会静默失效（{stripped!r}），"
                f"必须独占一行"
            )
            continue
        target = resolve(tokens[0][1:])
        if not os.path.exists(target):
            issues.append(f"S1 line {lineno}: import 目标不存在: {tokens[0]}")
    return issues


def check_resident_imports(text: str) -> list[str]:
    """S8（经典形态）：常驻 CLAUDE import 只允许最小共享启动契约。"""
    imports = []
    in_fence = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence and line.strip().startswith("@"):
            imports.append(line.strip()[1:])
    allowed = ["AGENTS.md"]
    if imports != allowed:
        return [
            f"S8 CLAUDE.md: @import 必须且只能是 {allowed!r}，实际 {imports!r}"
            "（或改为指向 AGENTS.md 的 symlink，见 #857 双形态）"
        ]
    return []


def check_claude_entry_form(
    text: str, is_symlink: bool, link_target: str = "", entry_path: str | None = None,
) -> list[str]:
    """S8 双形态（#857 根契约绕过，G2 真身+薄壳上移到根）：

    - symlink 形态：CLAUDE.md → AGENTS.md，内容直读零 @import——子目录会话
      经 ancestor 加载即送达根契约（@import 仅 cwd 级生效的上游缺陷无法命中）；
    - 经典形态：恰含 `@AGENTS.md` 单条 import（根 cwd 启动时展开）。"""
    if is_symlink:
        entry_dir = os.path.dirname(entry_path or os.path.join(ROOT, "CLAUDE.md"))
        canonical = os.path.abspath(os.path.join(entry_dir, "AGENTS.md"))
        target = os.path.realpath(os.path.join(entry_dir, link_target))
        if target != canonical or not os.path.isfile(target):
            return [
                f"S8 {entry_path or 'CLAUDE.md'}: symlink 必须解析到同目录 AGENTS.md 真身"
                f"（实际 {link_target!r}）"
            ]
        return []
    return check_resident_imports(text)


_MD_LINK = re.compile(r"\]\(([^)\s]+)\)")
_INLINE_CODE = re.compile(r"`[^`]*`")


def _strip_inline_code(line: str) -> str:
    """去掉行内 code span 后再扫链接（#2042）：`` `[标题](file.md)` `` 是示例，
    不是渲染出来的链接，不该按断链处理。"""
    return _INLINE_CODE.sub("", line)


def check_links(text: str, basedir: str, label: str) -> list[str]:
    """S2: markdown 相对链接目标存在。跳过 http(s)/mailto/# 锚点。"""
    issues: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if line.strip().startswith("```"):
            continue  # 代码块内的示例路径不校验
        for m in _MD_LINK.finditer(_strip_inline_code(line)):
            raw = m.group(1)
            if raw.startswith(("http://", "https://", "mailto:", "#")):
                continue
            path_part = unquote(raw.split("#", 1)[0])
            if not path_part:
                continue  # 纯锚点 [x](#sec)
            target = os.path.normpath(os.path.join(basedir, path_part))
            if not os.path.exists(target):
                issues.append(f"S2 {label} line {lineno}: 断链 {raw}")
    return issues


# #2042：docs/reviews 与 docs/notes 是事故/决策的按需留档面，此前不在 S2 覆盖内
# （固定白名单只列常驻索引与契约文档），窗口内 6 处失效相对链接全部落在两树下。
# #2546 / e82515：docs/adr 纳入同一引用面——ADR 关联行幽灵文件名此前无人拦（实测
# ADR-0044/0045 指向不存在的 ADR-0025-run-console-and-command-execution.md）。
LINK_TREES = ("docs/reviews", "docs/notes", "docs/adr")


def check_mdc_frontmatter(filename: str, text: str) -> list[str]:
    """S3: .mdc frontmatter 必含 description/globs/alwaysApply 且语义合法。"""
    issues: list[str] = []
    if not text.startswith("---"):
        issues.append(f"S3 {filename}: 缺 frontmatter")
        return issues
    end = text.find("\n---", 3)
    if end < 0:
        issues.append(f"S3 {filename}: frontmatter 未闭合")
        return issues
    block = text[4:end]

    def _clean(v: str) -> str:
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            return v[1:-1]
        return v

    fields: dict[str, str] = {}
    for m in re.finditer(r"^([\w-]+):\s*(.*)$", block, re.M):
        fields[m.group(1)] = _clean(m.group(2))
    if not fields.get("description"):
        issues.append(f"S3 {filename}: description 为空")
    aa = fields.get("alwaysApply", "").strip().lower()
    if aa not in ("true", "false"):
        issues.append(f"S3 {filename}: alwaysApply 必须是 true/false，得 {aa!r}")
    elif aa == "false" and not fields.get("globs"):
        issues.append(f"S3 {filename}: alwaysApply:false 但 globs 为空 → 规则永不激活")
    return issues


RESIDENT_BUDGETS = {
    "AGENTS.md": (80, 8000),
    "CLAUDE.md": (60, 6000),
    ".cursor/rules/00-project-context.mdc": (30, 3000),
    ".cursor/rules/backend-python.mdc": (30, 3000),
    ".cursor/rules/frontend-typescript.mdc": (30, 3000),
    ".cursor/rules/agent-runtime.mdc": (30, 3000),
    ".cursor/rules/agent-scripts.mdc": (30, 3000),
    "docs/development/ai/harness-adapters.md": (100, 10000),
    # execution-contract.md 是执行语义**唯一权威源**（ADR-0034 P0a）。预算沿革：
    # v1.8（#906）落地时已达 19638/20000（98%），2026-09-09 用户裁决上调至
    # 260 行/26KB；2026-09-10 用户裁决走**契约分层**（方案 A，#1238）——实现级
    # 细则迁入 execution-contract-annex.md，正文只留语义面，预算随之下调至
    # 210 行/24500（收紧而非继续抬：语义增补放不下时，先迁细则或去冗余，
    # 不许再靠抬预算过关）。
    "docs/development/ai/execution-contract.md": (210, 24500),
    # 规范附录（#1238）：**非常驻**（harness 不自动加载，按需查阅），但同样设上限
    # ——附录的定位是「实现级细则的容身处」，无上限会退化成新的垃圾场。
    "docs/development/ai/execution-contract-annex.md": (200, 20000),
    "backend/agent/AGENTS.md": (40, 5000),
    "backend/agent/aee/AGENTS.md": (100, 10000),
    # 导航索引预算：防止地图与 ADR 索引退化为历史版本编年史，毒害 AI 会话首轮上下文。
    # 历史版本演进留在各 ADR 正文与 git 历史，索引只保留当前状态、规范位版本号与一句话要点。
    "docs/DOC-MAP.md": (120, 10000),
    "docs/adr/README.md": (240, 32000),
    "docs/README.md": (220, 22000),
}

#: S6 索引表格单行字节上限：(行前缀, 单行最大 UTF-8 字节数)。
#: 防止单条 ADR / 地图条目被塞入多版本流水账（实测曾出现单行 >1500 字的编年史）。
INDEX_ROW_BUDGETS: dict[str, tuple[str, int]] = {
    "docs/DOC-MAP.md": ("|", 420),
    "docs/adr/README.md": ("| [ADR-", 420),
}


def check_resident_budget(label: str, text: str) -> list[str]:
    """S6: 根入口、Harness 适配或核心导航索引超过预算即阻塞。"""
    max_lines, max_bytes = RESIDENT_BUDGETS[label]
    lines = len(text.splitlines())
    size = len(text.encode("utf-8"))
    issues = []
    if lines > max_lines:
        issues.append(f"S6 {label}: {lines} 行超过预算 {max_lines}")
    if size > max_bytes:
        issues.append(f"S6 {label}: {size} bytes 超过预算 {max_bytes}")
    return issues


def check_index_row_budget(label: str, text: str) -> list[str]:
    """S6: 核心索引表的单行字节预算，防止把多版本编年史塞进索引单元格。"""
    prefix, max_row_bytes = INDEX_ROW_BUDGETS[label]
    issues = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.startswith(prefix):
            continue
        size = len(line.encode("utf-8"))
        if size > max_row_bytes:
            issues.append(
                f"S6 {label} line {lineno}: 索引行 {size} bytes 超过单行上限 {max_row_bytes}"
                "（索引只写当前状态/版本与一句话要点，历史沿革请写入正文）"
            )
    return issues


ROOT_HEADING_ALLOWLIST = {
    "AGENTS.md": {"总原则", "硬不变量", "开始任务时", "按需入口", "提交前"},
    "CLAUDE.md": {"按需读取"},
}


_HEADING = re.compile(r"^(#{2,})\s+(.*)$")


def check_root_headings(label: str, text: str) -> list[str]:
    """S9: 根入口只保留启动级固定章节；三级及以下一律禁止（含 ####+ 深层）。"""
    issues = []
    allowed = ROOT_HEADING_ALLOWLIST[label]
    for lineno, line in enumerate(text.splitlines(), 1):
        m = _HEADING.match(line)
        if not m:
            continue
        depth = len(m.group(1))
        if depth >= 3:
            issues.append(
                f"S9 {label} line {lineno}: 禁止{depth}级章节，细节应迁往按需文档"
            )
        else:
            heading = m.group(2).strip()
            if heading not in allowed:
                issues.append(f"S9 {label} line {lineno}: 非启动章节 {heading!r}")
    return issues


# S11: 锚串刻意取 AGENTS.md 原文——改写措辞必须连锚一起改，
# 让「条款静默消失/被改写」这件事本身过不了门禁（S9 只查章节名、S6 只查体量）。
# 主体覆盖 ## 硬不变量；另含 ## 总原则「已发布脚本不可删改」一句（#2546 / e82515 F5：
# 该句不在硬不变量节、此前无锚；ADR-0051 v1.0 改写为「发布单元」措辞，Phase 3（2026-09-23）去过渡句并同步本锚）。
HARD_INVARIANT_ANCHORS = [
    ("ASGI 入口", r"socketio\.ASGIApp\(sio_server, fastapi_app\)"),
    ("Pipeline 顶层与 V2 六阶段", r"V1 Pipeline 顶层只接受 `lifecycle`.*ADR-0073"),
    ("action 形态（V1/V2）", r"`script:<name>`.*`builtin:\*`/`script:\*`"),
    ("Plan 不存 lifecycle", r"Plan 不存 lifecycle"),
    ("dispatcher 组装 lifecycle", r"pipeline_def\.lifecycle"),
    ("NATS/Redis 瞬时边界", r"NATS JetStream（ADR-0074）与过渡 Redis 只承载队列/总线/瞬时态"),
    ("生产 cookie/CSRF guard", r"secure cookie、受限 SameSite 和 CSRF guard"),
    ("Pydantic v2 only", r"Pydantic 只使用 v2 API"),
    ("业务表名单数", r"数据库业务表名使用单数"),
    ("default_params 不可原地修改", r"`default_params` 不可原地修改"),
    ("前端类型入口（OpenAPI + 过渡）", r"OpenAPI 自动生成（ADR-0078）.*frontend/src/utils/api/types\.ts"),
    (
        "已发布发布单元不可原地修改（ADR-0051）",
        r"已发布的发布单元不可原地修改（ADR-0051）[\s\S]{0,160}?"
        r"`backend/agent/scripts/<name>/` 是可演进的族源码树，改了树必须登记新版本",
    ),
]


def check_hard_invariant_anchors(text: str) -> list[str]:
    """S11: AGENTS.md 锚点逐条在场（硬不变量 + F5 总原则脚本不可删改句）。"""
    return [
        f"S11 AGENTS.md: 锚点缺失「{label}」（{pattern}）——"
        f"确认是否被删除/改写；有意改写须同步更新锚点表"
        for label, pattern in HARD_INVARIANT_ANCHORS
        if not re.search(pattern, text)
    ]


# S12: ADR 索引一致性。ADR 头部「状态」行是 status+版本的权威写法，adr/README
# 主表、DOC-MAP 行、M7 看板行是派生面——#861/#867 五次复发证明「PR 内记得同步」
# 不可靠（含文内形态：头部行停 v1.3 而版本记录块已到 v1.6）。规则取最小可靠面：
# status 词级同步到所有在场派生面；版本仅当头部行携带**规范位**版本（紧跟状态词的
# **Status（vX.Y）** 或 **Status**（vX.Y：…））时才约束派生面——0029/0030 等
# 注解散文里的 vX.Y（「历经 v1 评审 → v2.1 → …」）不视作头部版本，避免误报。
_ADR_STATUSES = {"Proposed", "Accepted", "Superseded", "Deprecated"}
_ADR_STATUS_LINE = re.compile(
    r"-\s*状态[：:]\s*\*{0,2}(Proposed|Accepted|Superseded|Deprecated)\*{0,2}(.*)$"
)
_ADR_VERSION_TOKEN = re.compile(r"v(\d+\.\d+)")
_ADR_README_LINK = re.compile(r"\((?:\./)?(ADR-\d{4}[^)]*\.md)\)")
_ADR_DOCMAP_LINK = re.compile(r"\((?:\./)?adr/(ADR-\d{4}[^)]*\.md)\)")
_ADR_M7_ENTRY = re.compile(
    # M7 看板行两种实存形态（#3205）：完整 `ADR-0036（**Accepted** v1.0…` 与紧凑
    # `**0051**（v1.8；…` / `**ADR-0047**（v1.3：…`——原正则只认完整形态，对整行
    # finditer 0 命中，看板状态/版本比对对**全部** ADR 静默失明。紧凑形态无状态词，
    # status=None（状态比对跳过、版本照比）。
    r"\*{0,2}(?:ADR-)?(\d{4})\*{0,2}（(?:\*\*(Proposed|Accepted|Superseded|Deprecated)\*\*\s*)?v(\d+\.\d+)"
)


def parse_adr_status_line(line: str) -> tuple[str, str] | tuple[None, None]:
    """S12 辅助：ADR 头部「状态」行 → (status, 规范位版本)；无版本则 version=None。"""
    m = _ADR_STATUS_LINE.match(line.strip())
    if not m:
        return None, None
    rest = m.group(2).lstrip("*（ (")
    vm = _ADR_VERSION_TOKEN.match(rest)
    return m.group(1), vm.group(1) if vm else None


def _ver_key(ver: str) -> tuple[int, int]:
    """版本号排序键：字典序会把 v1.10 排到 v1.9 前面（S12 取最新 / S14 报错展示共用）。"""
    major, minor = ver.split(".")
    return int(major), int(minor)


_RECORD_CONTINUATION = re.compile(r"^(?:-\s+)?\*{0,2}v(\d+\.\d+)")
#: 「修订记录」章节标题——表格形态的版本历史，与 `- 版本记录：` 项目符形态并存
_REVISION_HEADING = re.compile(r"^#{2,4}\s*修订记录")
#: 修订记录章节的终止：下一个 H1/H2 标题
_SECTION_END = re.compile(r"^#{1,2}\s")


def _record_version_tokens(text: str) -> list[str]:
    """S12/S14 共用：「版本记录」块内的版本 token（按行序，顺序不承载语义）。

    结构口径（#1058；#2249 增补缩进形态）：

    - 标题行取「版本记录」标签后**全部** token（ADR-0024/0034 式单行罗列）；
    - 块内其他行只认**行首**版本 token（ADR-0034 式 `**vX.Y 本版：…**`、
      ADR-0035 式缩进续行 `  **vX.Y…**；`、ADR-0038/0042 式缩进子项
      `  - vX.Y：…`）——行尾的引用 token（「本版号 v1.8 已被占用，重编 v1.9」
      里另一处 vX.Y）不是该 ADR 发布过的版本，不计入（拿它当已发布版本会让伪造
      引用通过）；
    - 块终止看**同级或更外层**的 `- ` 项：缩进子项是块**内容**（ADR-0038/0042
      式），此前被误当块结束 → 整块零 token。

    调用方按需自行排序：tip 取最大值（书写顺序在各形态下不一致），集合无顺序。
    标题行行尾引用污染在单行罗列形态下仍无法机械区分，靠书写纪律。
    """
    title_tokens: list[str] = []
    tokens: list[str] = []
    in_record = False
    block_indent = 0
    for line in text.splitlines():
        s = line.strip()
        if not in_record:
            if s.startswith("- 版本记录") or s.startswith("- **版本记录**"):
                in_record = True
                block_indent = len(line) - len(line.lstrip())
                title_tokens = _ADR_VERSION_TOKEN.findall(s)
            continue
        indent = len(line) - len(line.lstrip())
        if s.startswith("- ") and indent <= block_indent:
            break  # 同级/更外层的新项 = 块结束
        m = _RECORD_CONTINUATION.match(s)
        if m:
            tokens.append(m.group(1))
    return title_tokens + tokens


def parse_adr_record_tip(text: str) -> str | None:
    """S12 辅助：该 ADR 的**最新**版本 token = 项目符块 ∪ `## 修订记录` 表格（锚列位）。

    取**版本号最大**者，而不是「最后一个 token」：书写顺序在各形态下不一致
    ——线性形态最新在后（ADR-0034 续行）、缩进子项形态最新在前（ADR-0038/0042
    `  - vX.Y：…`）、ADR-0035 式缩进续行又是最新在后；按位置取末项会随书写形态
    摇摆（实测：对 ADR-0035 取末项得 v1.0、头部 v1.2，产生假红）。按版本号取最大
    与该规则本意（头部行 = 最新版本）一致，且对现有线性形态零行为变化。

    #2304：表格形态此前不进本函数 → 该条比对对 6 篇表格 ADR **结构性无法触发**
    （ADR-0027 例外：它另有单行 `- 版本记录：`）。
    """
    tokens = _record_version_tokens(text) + _revision_table_version_tokens(text)
    return max(tokens, key=_ver_key) if tokens else None


def parse_adr_record_versions(text: str) -> set[str]:
    """S14 辅助（#2249/#2304）：该 ADR 已发布版本集合。

    两种形态都要读：``- 版本记录：`` 项目符块（单行罗列 / 续行 / 缩进子项三种写法）
    与 ``## 修订记录`` 表格（7 篇）。表格按**列位**取值（#2304）——整章取 token 会把
    正文列里的跨 ADR 引用算成自己的版本（ADR-0030 的 v1.1 行写「对齐 ADR-0029
    v2.3.1 教训」，整章扫描得 2.3 → 既假红 tip 又让伪造引用 `ADR-0030 v2.3` 通过）。

    已知不覆盖：表格里 ``v0.1–v0.4.1`` 这类**区间**只取到两端字面 token
    （v0.2/v0.3/v0.4.1 不在集合内，引用它们仍会报）——留待 Revisit。
    """
    tokens = set(_record_version_tokens(text))
    tokens |= set(_revision_table_version_tokens(text))
    return tokens


#: 表格 cell 的**行首**版本 token（无「版本」列的表格退回此判定）
_CELL_LEAD_VERSION = re.compile(r"\*{0,2}v(\d+\.\d+)")


def _split_table_row(row: str) -> list[str]:
    """markdown 表格行 → cell 列表（剥首尾 `|` 后逐 cell strip）。"""
    return [c.strip() for c in row.strip().strip("|").split("|")]


def _is_table_separator(cells: list[str]) -> bool:
    """`|----|:---:|` 形态的对齐分隔行。"""
    return bool(cells) and all(set(c) <= set("-: ") for c in cells)


def _revision_table_version_tokens(text: str) -> list[str]:
    """S12/S14 辅助（#2304）：``## 修订记录`` 表格内的版本 token，**锚列位**。

    表格有三种列布局（`版本|日期|变更` / `日期|版本|内容` / 无版本列），故先按表头
    定位「版本」列，只取该列的 token；无该列者（ADR-0026/0027）退回「cell 行首
    token」——ADR-0027 每个变更 cell 以 `vX.Y（…）：` 开头，仍能取全（实测 1.1–1.7）。

    为什么必须锚列位：整章取 token 会把**正文列**里的跨 ADR 引用当成自己的版本——
    ADR-0030 的 v1.1 行里「（对齐 ADR-0029 v2.3.1 教训）」使整章扫描得到 2.3，
    大于它自己的最新 v1.9，据此判定即假红（#2304 实测）。
    """
    rows = [
        l for l in _revision_section_text(text).splitlines() if l.strip().startswith("|")
    ]
    version_idx: int | None = None
    for i, row in enumerate(rows):
        cells = _split_table_row(row)
        idx = next((j for j, c in enumerate(cells) if c.strip("* ") == "版本"), None)
        if idx is not None:
            version_idx = idx
            rows = rows[i + 1:]  # 表头之后才是数据行
            break
    tokens: list[str] = []
    for row in rows:
        cells = _split_table_row(row)
        if _is_table_separator(cells):
            continue
        if version_idx is not None:
            if version_idx < len(cells):
                tokens.extend(_ADR_VERSION_TOKEN.findall(cells[version_idx]))
        else:
            for cell in cells:
                m = _CELL_LEAD_VERSION.match(cell)
                if m:
                    tokens.append(m.group(1))
    return tokens


def _revision_section_text(text: str) -> str:
    """截取「修订记录」章节正文（标题行到下一个 H1/H2 标题，不含标题行）。"""
    lines: list[str] = []
    inside = False
    for line in text.splitlines():
        if not inside:
            if _REVISION_HEADING.match(line):
                inside = True
            continue
        if _SECTION_END.match(line):
            break
        lines.append(line)
    return "\n".join(lines)


def _norm_status_cell(cell: str) -> str:
    """状态 cell 归一：剥空白与 markdown 强调标记（#2035）。

    粗体写法 ``**Accepted**`` 与裸词此前不等值 → 索引行静默退出状态比对。
    只剥首尾标记，不改 cell 内部——摘要 cell 里嵌的状态词仍不误取。
    """
    return cell.strip().strip("*").strip()


def parse_adr_readme_row(line: str) -> tuple[str, str, str] | tuple[None, None, None]:
    """S12 辅助：adr/README 主表行 → (文件名, status, 摘要版本前缀)。

    status 取链接 cell 之后的第一个精确状态 cell（#1058）——不锚列位时，
    状态 cell 缺席而摘要先出现状态词会被取错比对对象。cell 经 ``_norm_status_cell``
    归一后比对，粗体/斜体与裸词同判（#2035）。"""
    if "ADR-" not in line:
        return None, None, None
    link = _ADR_README_LINK.search(line)
    if not link:
        return None, None, None
    cells = [c.strip() for c in line.split("|") if c.strip()]
    link_idx = next((i for i, c in enumerate(cells) if "ADR-" in c), None)
    tail = cells[link_idx + 1:] if link_idx is not None else cells
    status = None
    for cell in tail:
        norm = _norm_status_cell(cell)
        if norm in _ADR_STATUSES:
            status = norm
            break
    summary = cells[-1] if cells else ""
    vm = re.match(r"v(\d+\.\d+)：", summary)
    return link.group(1), status, vm.group(1) if vm else None


def parse_docmap_adr_row(line: str) -> tuple[str, list[str]] | tuple[None, None]:
    """S12 辅助：DOC-MAP 中指向 adr/ 的行 → (文件名, 行内全部 vX.Y token)。"""
    if "/adr/" not in line:
        return None, None
    link = _ADR_DOCMAP_LINK.search(line)
    if not link:
        return None, None
    return link.group(1), _ADR_VERSION_TOKEN.findall(line)


def check_adr_surface_sync(
    num: str,
    header_status: str | None,
    header_version: str | None,
    record_tip: str | None,
    row_status: str | None,
    row_version: str | None,
    docmap_versions: list[str] | None,
    m7_status: str | None,
    m7_version: str | None,
) -> list[str]:
    """S12: ADR 头部 ↔ 派生索引面一致性。不在场（None）的派生面不约束。"""
    issues: list[str] = []
    where = f"S12 ADR-{num}"
    if record_tip and header_version and record_tip != header_version:
        issues.append(
            f"{where}: 头部状态行 v{header_version} ≠ 版本记录块最新版本 v{record_tip}"
            "——bump 版本必须同步头部行（#867 文内漂移形态）"
        )
    if header_status and row_status and header_status != row_status:
        issues.append(
            f"{where}: adr/README 主表状态 {row_status} ≠ 头部 {header_status}"
        )
    if header_version:
        if row_version is None:
            issues.append(
                f"{where}: adr/README 主表行缺版本前缀（头部 v{header_version}）"
            )
        elif row_version != header_version:
            issues.append(
                f"{where}: adr/README 主表 v{row_version} ≠ 头部 v{header_version}"
            )
        if docmap_versions is not None and header_version:
            if not docmap_versions:
                issues.append(
                    f"{where}: DOC-MAP 行缺版本 token（头部 v{header_version}）"
                    "——改 ADR 必带 DOC-MAP 版本行（#1058，此前静默跳过）"
                )
            elif docmap_versions[-1] != header_version:
                issues.append(
                    f"{where}: DOC-MAP 行 v{docmap_versions[-1]} ≠ 头部 v{header_version}"
                )
        if m7_status and header_status and m7_status != header_status:
            issues.append(f"{where}: M7 看板行状态 {m7_status} ≠ 头部 {header_status}")
        if m7_version is not None and m7_version != header_version:
            issues.append(f"{where}: M7 看板行 v{m7_version} ≠ 头部 v{header_version}")
    return issues


def check_adr_status_line_present(num: str, status_line: str | None) -> list[str]:
    """S12: ADR 头部状态行必须在场且可解析（#1524）。

    两个盲区此前都表现为**静默跳过**：`- **状态**：`（键位粗体——那是执行契约文档
    的形态，归 S13；ADR 不适用）与表格形态 `| Status | Accepted |` 都让取行失败 →
    ``header_status=None`` → 「不在场不约束」使该 ADR 退出**全部**索引一致性校验，
    却不留任何信号（ADR-0035 / ADR-0022 实测：两者各自静默无覆盖）。

    故把「状态行在场且可解析」提升为 S12 的显式前提：缺行/不可解析即报，不再退化
    成无信号。规范写法 `- 状态：<Proposed|Accepted|Superseded|Deprecated>`。
    """
    if status_line is None:
        return [
            f"S12 ADR-{num}: 缺头部状态行（或形态不可取行：键位粗体 `- **状态**：` / "
            "表格 `| Status |` 都会取行失败）——会静默退出全部索引一致性校验；"
            "规范写法 `- 状态：<Proposed|Accepted|Superseded|Deprecated>`"
        ]
    if not _ADR_STATUS_LINE.match(status_line.strip()):
        return [
            f"S12 ADR-{num}: 头部状态行不可解析：{status_line.strip()[:60]!r}"
            "——需为 `- 状态：<Proposed|Accepted|Superseded|Deprecated>`"
        ]
    return []


def check_adr_readme_status_present(
    fn: str, row_status: str | None, raw_line: str = ""
) -> list[str]:
    """S12: adr/README 主表行的状态 cell 必须在场且可解析（#2035）。

    与头部状态行（#1524）同一纪律——「解析不到」此前退化成「不在场不约束」，
    该行于是静默退出状态比对、不留信号。2026-09-16 实核：45 行索引里 8 行的状态
    写作粗体 ``**Accepted**``，全部静默跳过（#2035 开单时点为 5 行，其后新增的
    ADR-0041..0044 沿用了该风格）。归一只剥标记，判据不变。

    只对**在场**的索引行生效：行整体缺席属 S2 断链面，不在此处重复报。
    """
    if row_status is not None:
        return []
    return [
        f"S12 {fn}: adr/README 主表行状态 cell 不可解析（{raw_line.strip()[:90]!r}）"
        "——该行会静默退出状态一致性校验；状态词须为 "
        f"{'/'.join(sorted(_ADR_STATUSES))}（可带粗体标记）"
    ]


def check_adr_head_version_present(
    num: str,
    header_version: str | None,
    row_version: str | None,
    docmap_versions: list[str] | None,
    m7_version: str | None,
) -> list[str]:
    """S12 **反向**检查（#2304）：派生索引面带规范位版本而头部没有 → 报。

    S12 一直只查「头部有版本时索引面是否跟上」；反向不查，于是索引面的版本前缀
    可以是**无权威可比**的孤值——ADR-0031 实测：头部无版本，adr/README 主表却写着
    v1.5，而它自己的修订记录已达 v1.7，两个方向都无人拦。收口方式只有两种：补头部
    规范位版本（并同步索引面），或去掉索引面的版本前缀。

    头部无版本、索引面也无版本时不报（「不约束」的既有纪律不变）。
    """
    if header_version:
        return []
    sides: list[str] = []
    if row_version:
        sides.append(f"adr/README 主表 v{row_version}")
    if docmap_versions:
        sides.append(f"DOC-MAP v{docmap_versions[-1]}")
    if m7_version:
        sides.append(f"M7 看板 v{m7_version}")
    if not sides:
        return []
    return [
        f"S12 ADR-{num}: 头部无规范位版本，而索引面带 {' / '.join(sides)}"
        "——索引面的版本无权威可比（补头部「规范位版本」或去掉索引前缀）"
    ]


# S13: 执行契约版本一致性（#1238 增）。执行契约不是 ADR，S12 不覆盖它——
# 但「头部 Living vX.Y ↔ 它自己的版本记录首项 ↔ 附录 ↔ DOC-MAP 行」是同一类
# 漂移面，且已复发三次（2026-09-07 七日审计发现 5 残面 / v1.4 note 收口存量
# 漂移 / #1232–#1238 期间又一次：加了 v1.11 变更条目却没改 Living token）。
# 取最小可靠面：状态行是权威写法，其余三处同步。

_CONTRACT_LIVING = re.compile(r"Living v(\d+\.\d+)")
_CONTRACT_CHANGE_HEAD = re.compile(r"v(\d+\.\d+) 变更：")
_ANNEX_LIVING = re.compile(r"当前 v(\d+\.\d+)")


def parse_contract_status_line(text: str) -> tuple[str, str | None]:
    """S13 辅助：执行契约状态行 → (原文行, 规范位版本)。"""
    line = next((l for l in text.splitlines() if l.strip().startswith("- **状态**")), "")
    m = _CONTRACT_LIVING.search(line)
    return line, (m.group(1) if m else None)


def parse_contract_change_head(text: str) -> str | None:
    """S13 辅助：状态行所在行内**首个** `vX.Y 变更：`（= 最新版本条目）。"""
    line, _ = parse_contract_status_line(text)
    m = _CONTRACT_CHANGE_HEAD.search(line)
    return m.group(1) if m else None


def parse_docmap_contract_version(text: str) -> str | None:
    """S13 辅助：DOC-MAP 中「执行契约」行 → Living 版本。

    注意：`ADR-0034-multi-harness-execution-contract.md` 的文件名**也含**
    `execution-contract.md` 子串（#1238 实测踩坑：按子串取首行会命中架构 ADR 行），
    故先排除 adr/ 行，再取 Living token。
    """
    for line in text.splitlines():
        if not line.lstrip().startswith("|") or "execution-contract.md" not in line:
            continue
        if "/adr/" in line:
            continue
        m = _CONTRACT_LIVING.search(line)
        if m:
            return m.group(1)
    return None


def check_contract_version_sync(header_version: str | None, change_head: str | None,
                                annex_version: str | None,
                                docmap_version: str | None) -> list[str]:
    """S13: 执行契约状态行 ↔ 版本记录首项 / 附录 / DOC-MAP 行（不在场的派生面不约束）。"""
    issues: list[str] = []
    if header_version is None:
        return ["S13 执行契约: 状态行缺 `Living vX.Y` token（版本权威写法缺失）"]
    if change_head is not None and change_head != header_version:
        issues.append(
            f"S13 执行契约: 状态行 v{header_version} ≠ 头部版本记录首项 v{change_head}"
            "——bump 版本必须同步状态行（#1232–#1238 实测的文内漂移形态）"
        )
    if annex_version is not None and annex_version != header_version:
        issues.append(
            f"S13 执行契约附录: 当前 v{annex_version} ≠ 正文 v{header_version}"
            "（附录与正文同版本演进）"
        )
    if docmap_version is None:
        issues.append(
            f"S13: DOC-MAP 执行契约行缺 `Living vX.Y`（正文 v{header_version}）"
            "——改契约必带 DOC-MAP 版本同步"
        )
    elif docmap_version != header_version:
        issues.append(
            f"S13: DOC-MAP 执行契约行 v{docmap_version} ≠ 正文 v{header_version}"
        )
    return issues


# S14: 代码注释里的 ADR 版本引用（#2154 收口）。ADR-0043 升 v1.1 时，注释同步
# 漏了一处 v1.0（同文件另两处已是 v1.1）——S12 覆盖索引面、覆盖不到注释面，
# 于是「bump 版本必须同步注释」只剩自觉。取最小可靠面：只绑 ADR 号后**首个**
# vX.Y（「v1.0 → v1.1 沿革」这类叙述里的第二个 token 不误绑到该 ADR）；头部
# 无版本者不约束。判据由「== 头部规范位版本」放宽为「∈ 已发布版本集合」
# （#2249：头部 bump 后刻意引用历史版本是合法的，旧判据反把正确注释判红）。
_ADR_CODE_REF = re.compile(r"ADR-(\d{4})(?:[^0-9\n]{0,24}?)v(\d+\.\d+)")


CODE_SCAN_ROOTS = ("backend", "frontend/src")
CODE_SCAN_EXTS = (".py", ".ts", ".tsx", ".js", ".jsx", ".vue")
CODE_SCAN_SKIP_DIRS = {"node_modules", "__pycache__", ".venv", "dist", "build"}
#: 脚本族树（ADR-0051 Phase 3 起无版本目录；改树须登记新版本，由 tool-manifest 门禁
#: 门禁——本规则若扫进去，一旦红灯便是「必须改、又不许改」的死结，故整枝排除。
#: **永久豁免**（#2250 登记）：排除面现有 6 处 ADR 引用——`mtbf_setup`
#: v1.0.0–v1.4.1 各一处 `ADR-0029 v2.2`（v2.2 补偿机制注记），随版本退役自然淘汰，
#: 不追求覆盖；此处登记以免后人读本常量时误判为漏扫。
CODE_SCAN_SKIP_PREFIXES = ("backend/agent/scripts/",)


def collect_adr_code_refs(root: str = ROOT) -> list[tuple[str, int, str, str]]:
    """S14: 收集源码注释中对 ADR 的首个版本引用 → [(路径, 行号, ADR 号, 版本)]。

    只做 IO 与行扫描，判定逻辑留给 check_adr_code_refs（纯函数，可离线自测）。
    """
    refs: list[tuple[str, int, str, str]] = []
    for rel_root in CODE_SCAN_ROOTS:
        base = os.path.join(root, rel_root)
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in CODE_SCAN_SKIP_DIRS]
            rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
            if any(rel_dir.startswith(p) for p in CODE_SCAN_SKIP_PREFIXES):
                dirnames[:] = []  # 冻结目录不再下钻
                continue
            for fn in sorted(filenames):
                if not fn.endswith(CODE_SCAN_EXTS):
                    continue
                path = os.path.join(dirpath, fn)
                try:
                    text = open(path, encoding="utf-8").read()
                except (OSError, UnicodeDecodeError):
                    continue
                rel = os.path.relpath(path, root).replace(os.sep, "/")
                for lineno, line in enumerate(text.splitlines(), 1):
                    m = _ADR_CODE_REF.search(line)
                    if m:
                        refs.append((rel, lineno, m.group(1), m.group(2)))
    return refs


def check_adr_code_refs(
    refs: list[tuple[str, int, str, str]], adr_versions: dict[str, set[str]]
) -> list[str]:
    """S14: 注释引用版本 ∉ 该 ADR **已发布版本集合**即报；头部无版本者不约束（同 S12）。

    集合 = 版本记录块 / 修订记录章节 token ∪ 头部规范位版本（#2249）。旧判据「== 头部
    规范位版本」在头部 bump 后把**刻意引用历史版本**的合法注释判红——ADR-0032 头部
    v0.9、代码引 v0.8（B3 spike 的裁决确属 v0.8）即现实例；而「给头部补规范位版本」
    的努力会因此制造大面积红灯（#2250 的 57 处），反过来让覆盖缺口永久存在。故判定
    面收在「引用的版本真的发布过吗」：伪造/笔误版本（该 ADR 从未发布）仍拦。
    """
    issues: list[str] = []
    for path, lineno, num, ver in refs:
        published = adr_versions.get(num)
        if not published:
            continue
        if ver not in published:
            allowed = "/".join("v" + v for v in sorted(published, key=_ver_key))
            issues.append(
                f"S14 {path}:{lineno}: 注释引用 ADR-{num} v{ver} 不在已发布版本集合"
                f"（{allowed}）——引用须指向该 ADR 发布过的版本"
                "（#2154 实测：同文件一处漏改，只能人肉 grep 发现）"
            )
    return issues


# ── S15: 语义归属表（#2546）──────────────────────────────────────────────

OWNERSHIP_DOC = os.path.join("docs", "design", "2026-semantic-ownership.md")
_OWNERSHIP_KEY_CELL = re.compile(r"^`([a-zA-Z0-9][a-zA-Z0-9._-]*)`$")
_OWNERSHIP_ANCHOR = re.compile(
    r"(docs/[A-Za-z0-9_./-]+\.md)\s*::\s*(.+?)(?=\s*(?:；|;|$))"
)
_ADR_ANY_STATUS_LINE = re.compile(r"^\s*-\s*状态[：:].*$", re.M)
#: #3014 案 1A：新建 ADR 必须写 `归属域：`（按头部日期 cutoff，同 S10 先例）。
#: 取裁决落地次日，避免把裁决前已存在的 ADR 判成 retroactive 红灯。
OWNERSHIP_FIELD_CUTOFF = "2026-09-22"
_ADR_DATE_LINE = re.compile(r"^\s*-\s*日期[：:]\s*(\d{4}-\d{2}-\d{2})", re.M)
_OWNERSHIP_DOMAIN_NA = re.compile(r"^\s*-\s*归属域[：:]\s*n/a\b", re.I)
_OWNERSHIP_DOMAIN = re.compile(
    r"^-\s*归属域：\s*semantic-ownership\s+(`?)([a-zA-Z0-9][a-zA-Z0-9._-]*)\1\s*$"
)


def parse_ownership_table(text: str) -> list[tuple[str, str, str]]:
    """解析 ownership 表 → [(key, owner_anchor_cell, trigger_cell)]。"""
    rows: list[tuple[str, str, str]] = []
    in_table = False
    for line in text.splitlines():
        if line.startswith("| key |") or line.startswith("|key|"):
            in_table = True
            continue
        if not in_table:
            continue
        if not line.startswith("|"):
            if rows:
                break
            continue
        if re.match(r"^\|\s*---", line):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 4:
            continue
        km = _OWNERSHIP_KEY_CELL.match(cells[0])
        if not km:
            continue
        trigger = cells[4] if len(cells) > 4 else ""
        rows.append((km.group(1), cells[3], trigger))
    return rows


def _ownership_anchor_is_tbd(anchor_cell: str) -> bool:
    s = anchor_cell.strip()
    return s.startswith("TBD") or "TBD →" in s or "TBD->" in s


def check_ownership_table(text: str, resolve_path) -> list[str]:
    """S15①②：表内 key 唯一；非 TBD 行的 path :: 定位命中恰 1。"""
    issues: list[str] = []
    rows = parse_ownership_table(text)
    if not rows:
        return ["S15 语义归属表: 未解析到任何 ownership 数据行"]

    seen: dict[str, int] = {}
    for key, _, _ in rows:
        seen[key] = seen.get(key, 0) + 1
    for key, n in sorted(seen.items()):
        if n > 1:
            issues.append(f"S15 语义归属表: key `{key}` 出现 {n} 次（须恰好 1）")

    for key, anchor_cell, trigger_cell in rows:
        # ④：登记即僵化——每行必须写「复议触发器」，否则该列会永久沉默
        if not trigger_cell.strip() or trigger_cell.strip() in {"—", "-", "–"}:
            issues.append(
                f"S15 `{key}`: 复议触发器为空（每行须写触发条件或「无」的显式理由）"
            )
        if _ownership_anchor_is_tbd(anchor_cell):
            continue
        anchors = list(_OWNERSHIP_ANCHOR.finditer(anchor_cell))
        if not anchors:
            issues.append(
                f"S15 `{key}`: 非 TBD 行缺少 `path :: 定位` 锚（见设计 §4.3）"
            )
            continue
        for m in anchors:
            rel, locator = m.group(1), m.group(2).strip()
            # 表内常把整段 `path :: 定位` 包在反引号里；定位尾巴会吃到闭合 `
            locator = locator.replace("\\`", "`").rstrip("`").strip()
            abs_path = resolve_path(rel)
            if not os.path.isfile(abs_path):
                issues.append(f"S15 `{key}`: 锚目标不存在 {rel}")
                continue
            body = open(abs_path, encoding="utf-8").read()
            hits = body.count(locator)
            if hits != 1:
                issues.append(
                    f"S15 `{key}`: 锚 `{rel} :: {locator}` 命中 {hits} 处（须恰 1）"
                )
            # ⑤：ADR 型锚的状态必须是 Accepted（非 ADR 目标由 ② 管存在性即可）
            base = os.path.basename(rel)
            if base.startswith("ADR-"):
                sl = _ADR_ANY_STATUS_LINE.search(body)
                if sl is None:
                    issues.append(
                        f"S15 `{key}`: 锚目标 {base} 无头部「- 状态」行，"
                        f"无法判定 owner 是否仍有效"
                    )
                else:
                    status, _ver = parse_adr_status_line(sl.group(0))
                    if status != "Accepted":
                        issues.append(
                            f"S15 `{key}`: 锚目标 {base} 状态为 {status or '无法解析'}"
                            f"（须 Accepted；owner 漂移到 Superseded/Proposed）"
                        )
    return issues


def check_ownership_field_on_new_adrs(adr_texts: dict[str, str]) -> list[str]:
    """S15⑦：头部日期 ≥ cutoff 的新建 ADR 必须写 `归属域：`（或显式 n/a）。"""
    issues: list[str] = []
    for fn, text in sorted(adr_texts.items()):
        dm = _ADR_DATE_LINE.search(text)
        if dm is None or dm.group(1) < OWNERSHIP_FIELD_CUTOFF:
            continue  # 无日期行 / cutoff 前的存量：不追溯
        has = any(
            _OWNERSHIP_DOMAIN.match(line.strip()) or _OWNERSHIP_DOMAIN_NA.match(line.strip())
            for line in text.splitlines()
        )
        if not has:
            issues.append(
                f"S15 {fn}: 新建 ADR（日期 {dm.group(1)} ≥ {OWNERSHIP_FIELD_CUTOFF}）"
                f"缺 `归属域：semantic-ownership <key>` 或 `归属域：n/a（理由）`"
            )
    return issues


def check_ownership_domain_fields(
    adr_texts: dict[str, str], owned_keys: set[str]
) -> list[str]:
    """S15③：已写 `归属域：semantic-ownership <key>` 的 ADR → key 须在表内。"""
    issues: list[str] = []
    for fn, text in sorted(adr_texts.items()):
        for line in text.splitlines():
            m = _OWNERSHIP_DOMAIN.match(line.strip())
            if not m:
                continue
            key = m.group(2)
            if key not in owned_keys:
                issues.append(
                    f"S15 {fn}: 归属域 key `{key}` 不在语义归属表（字段驱动）"
                )
    return issues


# ── S15⑦/③ diff 通道（#3093② / #3204）───────────────────────────────────
#: #3093②：「新建 ADR」不得由 ADR 自己头部填的 `- 日期：` 判定（改一行即整体
#: 消失）。PR 通道（--base 可得）改用版本控制系统事实：相对 merge-base 新增
#: （`--diff-filter=A`）的 docs/adr/ADR-*.md 一律要求归属域字段；无 base 的
#: 通道退回日期 cutoff 旧行为，并在输出里如实声明射程（不得静默）。
_OWNERSHIP_DIFF_ROOTS = ("docs/adr",)


def _adr_head_version(text: str) -> str | None:
    """ADR 头部「状态」行的规范位版本（S12 同源解析；无状态行/无版本 → None）。"""
    for ln in text.splitlines():
        if _ADR_ANY_STATUS_LINE.match(ln):
            return parse_adr_status_line(ln)[1]
    return None


def _added_and_bumped_adr_facts(
    base: str,
) -> tuple[
    list[str] | None,
    dict[str, tuple[str | None, str | None]],
    dict[str, bool],
    bool,
    str,
]:
    """S15⑦/③ 的 git 事实采集（cwd=ROOT）。

    返回 (added_adrs, version_bumps, has_domain, ownership_doc_changed, note)；
    git 不可得时 added_adrs 为 None、其余为空并附原因——调用方必须打印射程
    NOTE，不得静默当空集（#3093②）。

    - added_adrs：merge-base(base, HEAD)..HEAD 以 `--diff-filter=A` 新增的
      docs/adr/ADR-*.md（相对路径）；
    - version_bumps：同 diff 中内容有改动的 ADR，头部「状态」行规范位版本
      base→HEAD 变化的文件 → (旧版本, 新版本)——S15③ 的版本 bump 判定；
    - has_domain：HEAD 文本是否带 `归属域：` 行（S15③ 联动的前提字段）；
    - ownership_doc_changed：OWNERSHIP_DOC 是否出现在同一 diff。
    """
    try:
        merge_base = subprocess.run(
            ["git", "merge-base", base, "HEAD"],
            cwd=ROOT, capture_output=True, text=True, check=True,
        ).stdout.strip()
        # diff 取「merge-base → 工作树」（省略第二个端点）：本地 gate 未提交的
        # 变更同样入射程（与磁盘读面的既有语义一致）；CI 干净检出时与
        # mb..HEAD 等价。未跟踪新文件不入 git diff，由日期 cutoff 通道兜底。
        changed = subprocess.run(
            ["git", "diff", "--name-only", merge_base, "--", *_OWNERSHIP_DIFF_ROOTS],
            cwd=ROOT, capture_output=True, text=True, check=True,
        ).stdout.splitlines()
        ownership_changed = subprocess.run(
            ["git", "diff", "--name-only", merge_base, "--", OWNERSHIP_DOC],
            cwd=ROOT, capture_output=True, text=True, check=True,
        ).stdout.splitlines()
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = (getattr(exc, "stderr", "") or str(exc)).strip()
        return None, {}, {}, False, f"git 不可得：{detail[:120]}"

    def _added(rel: str) -> bool:
        out = subprocess.run(
            ["git", "diff", "--diff-filter=A", "--name-only", merge_base, "--", rel],
            cwd=ROOT, capture_output=True, text=True, check=True,
        ).stdout.strip()
        return bool(out)

    added_adrs: list[str] = []
    version_bumps: dict[str, tuple[str | None, str | None]] = {}
    has_domain: dict[str, bool] = {}
    for rel in sorted(
        ln.strip()
        for ln in changed
        if ln.strip().startswith("docs/adr/ADR-") and ln.strip().endswith(".md")
    ):
        disk = os.path.join(ROOT, rel)
        if not os.path.isfile(disk):
            continue  # 本 diff 删除的文件：字段判定无对象
        new_text = open(disk, encoding="utf-8").read()
        has_domain[os.path.basename(rel)] = any(
            _OWNERSHIP_DOMAIN.match(ln.strip()) or _OWNERSHIP_DOMAIN_NA.match(ln.strip())
            for ln in new_text.splitlines()
        )
        if _added(rel):
            added_adrs.append(rel)  # 新建文件走 S15⑦ diff 判定，不参与 bump 比较
            continue
        try:
            old_text = subprocess.run(
                ["git", "show", f"{merge_base}:{rel}"],
                cwd=ROOT, capture_output=True, text=True, check=True,
            ).stdout
        except (OSError, subprocess.CalledProcessError):
            continue  # base 无此文件但未判 A（如类型变更）：交既有面
        old_v = _adr_head_version(old_text)
        new_v = _adr_head_version(new_text)
        if old_v and new_v and old_v != new_v:
            version_bumps[os.path.basename(rel)] = (old_v, new_v)
    note = f"merge-base {merge_base[:12]}..HEAD"
    return added_adrs, version_bumps, has_domain, bool(ownership_changed), note


def check_ownership_field_on_added_adrs(
    added_adrs: list[str] | None, adr_texts: dict[str, str]
) -> list[str]:
    """S15⑦（diff 通道）：base-diff 新增的 ADR 必须写 `归属域：`——不读自填日期。

    `added_adrs=None` = base diff 不可得：本通道退场，射程缺口由调用方的
    NOTE 声明（#3093② 判据不得静默消失）。
    """
    if added_adrs is None:
        return []
    issues: list[str] = []
    for rel in sorted(added_adrs):
        text = adr_texts.get(os.path.basename(rel), "")
        has = any(
            _OWNERSHIP_DOMAIN.match(ln.strip()) or _OWNERSHIP_DOMAIN_NA.match(ln.strip())
            for ln in text.splitlines()
        )
        if not has:
            issues.append(
                f"S15 {rel}: base-diff 判定为本次新增的 ADR 缺 "
                f"`归属域：semantic-ownership <key>` 或 `归属域：n/a（理由）`"
            )
    return issues


def check_ownership_table_touched_on_version_bump(
    version_bumps: dict[str, tuple[str | None, str | None]],
    has_domain: dict[str, bool],
    ownership_doc_changed: bool,
) -> list[str]:
    """S15③（#3204）：版本 bump × 带归属域的 ADR → 归属表须在同 PR diff 修改。

    纯函数：git 事实由 `_added_and_bumped_adr_facts` 采集后注入，便于自测。
    不带归属域的 bump 不触发（字段在场归 S15⑦ 管）；base 不可得时调用方传
    空 dict（= 不判定），射程由 NOTE 声明。
    """
    if ownership_doc_changed:
        return []
    issues: list[str] = []
    for fn, (old_v, new_v) in sorted(version_bumps.items()):
        if not has_domain.get(fn):
            continue
        issues.append(
            f"S15 {fn}: 头部版本 {old_v}→{new_v} 且带归属域，"
            f"但 {OWNERSHIP_DOC} 未出现在同 PR diff"
            f"（S15③ 判据：版本 bump 须同 PR 修改归属表）"
        )
    return issues


NOTE_CLASSES = {"feature", "bug-fix", "simplification", "architecture", "process", "testing"}
#: #2883：白名单外允许存在的目录。`archived` 是有意的归档面（历史 Note 不再走 S10 契约）。
#: 其余未知目录一律报错——S10 只遍历 NOTE_CLASSES，错名目录（如 `bugfix`）会让整目录
#: Note 永久免检，而免检是「不存在」而不是「报错」。
NOTE_CLASS_DIRS_ALLOWED_EXTRA = {"archived"}
NOTE_HEADER_CUTOFF = "2026-09-05"
#: 四节契约（AGENTS.md）：cutoff 起新增 Note 必须齐备（#1299）
NOTE_REQUIRED_SECTIONS = ("## Decision", "## Alternatives", "## Verification", "## Revisit")


def check_note_class_dirs(notes_root: str) -> list[str]:
    """S10(#2883)：`docs/notes/` 下的目录必须是已知 class 或显式归档面。

    遍历面是白名单（`NOTE_CLASSES`），所以错名目录不是「报错」而是「不存在」——
    里面的 Note 既不被 S10 校验，也没有任何信号提示它们被漏掉。只对**含 .md 的**
    目录报错（空目录/仅 README 不构成免检面），避免把占位目录误伤成违规。
    """
    issues: list[str] = []
    if not os.path.isdir(notes_root):
        return issues
    for name in sorted(os.listdir(notes_root)):
        path = os.path.join(notes_root, name)
        if not os.path.isdir(path):
            continue
        if name in NOTE_CLASSES or name in NOTE_CLASS_DIRS_ALLOWED_EXTRA:
            continue
        notes = [f for f in os.listdir(path) if f.endswith(".md") and f != "README.md"]
        if not notes:
            continue
        issues.append(
            f"S10 docs/notes/{name}: 未知 Note 目录——其中 {len(notes)} 份 .md "
            "不在 S10 校验面内（#2883）：移到规范目录或登记进 NOTE_CLASSES"
        )
    return issues


def check_agent_note_header(label: str, text: str) -> list[str]:
    """S10: 新格式启用后的 Agent Note 头部必须与 class 目录一致；文件名必须日期命名；
    cutoff 起四节（Decision/Alternatives/Verification/Revisit）必须齐备（#1299）。"""
    filename = os.path.basename(label)
    match = re.match(r"^(\d{4}-\d{2}-\d{2})-.+\.md$", filename)
    if not match:
        # class 目录内非日期命名的 .md 一律拒绝（README.md 已在调用方排除）——
        # 否则改名即可绕过 Status/Class 头校验（#854）
        return [f"S10 {label}: Agent Note 文件名必须形如 yyyy-mm-dd-<主题>.md"]
    if match.group(1) < NOTE_HEADER_CUTOFF:
        return []
    class_name = os.path.basename(os.path.dirname(label))
    issues = []
    lines = text.splitlines()
    if len(lines) < 4 or not lines[0].startswith("# ") or lines[1] != "":
        issues.append(f"S10 {label}: 头两行必须是标题和空行")
        return issues
    if lines[2] not in {"Status: proposed", "Status: implemented", "Status: rejected"}:
        issues.append(f"S10 {label}: 非法或缺失 Status 头")
    if class_name not in NOTE_CLASSES or lines[3] != f"Class: {class_name}":
        issues.append(f"S10 {label}: Class 必须与目录 {class_name!r} 一致")
    # 四节契约（#1299）：只校验各节标题在场；内容质量不属结构检查
    for section in NOTE_REQUIRED_SECTIONS:
        if not any(line.startswith(section) for line in lines):
            issues.append(f"S10 {label}: 缺四节契约中的 {section}")
    return issues


def check_pr_agent_retired(pr_agent_path: str) -> list[str]:
    """S4: PR Agent advisory review 已下线；workflow 文件不得回潮。

    2026-09-16 裁决：观察期无真拦截、唯一 durable security issue 为误报、合入
    路径不等审查。恢复须独立裁决后改本规则，不得静默加回文件。
    """
    if os.path.exists(pr_agent_path):
        return [
            "S4 pr-agent.yml: 文件仍存在——PR Agent advisory review 已下线"
            "（2026-09-16），不得回潮；恢复须独立裁决"
        ]
    return []


def check_required_checks_doc(workflows: dict[str, str], agents_md: str) -> list[str]:
    """S5: ci.yml 的 PR 门禁 job 与 AGENTS.md 记载互检。

    CodeQL 由 GitHub 默认设置提供（仓库无对应 workflow 文件），只查文档侧。
    pr-agent.yml 已下线，不在 required check 表中。
    """
    issues: list[str] = []
    for wf, job_ids in (("ci.yml", ["lint", "pr-typecheck", "pr-compileall", "pr-agent-tests", "pr-migrate-empty-db"]),):
        text = workflows.get(wf, "")
        for jid in job_ids:
            if not re.search(rf"(?m)^\s{{2}}{re.escape(jid)}:\s*$", text):
                issues.append(f"S5 {wf}: 缺少 required job `{jid}`（防绕过清单不完整）")
            elif f"`{jid}`" not in agents_md and jid not in agents_md:
                issues.append(f"S5 AGENTS.md: 未记载 required check `{jid}`（文档漂移）")
    if "CodeQL" not in agents_md:
        issues.append("S5 AGENTS.md: 未记载 required check `CodeQL`（文档漂移）")
    return issues


# ── S5x 的 CI 侧解析（#2445）───────────────────────────────────────────────
#
# 只做「job id → if → steps 的 - name」这一小段结构解析、外加 workflow 级
# `on:` 触发块是否含 `pull_request`（#2801），**不引第三方 YAML**：
# 本工具在 CI 的 lint job 里跑，而那个 job 的 python 侧只 `pip install ruff`
# （见 ci.yml「Install ruff」）。给治理门禁挂上 PyYAML，等于把 required check
# 押在一条安装命令上——那比 30 行扫描器更脆。
#
# 失真方向被刻意选成「只会少读、不会凭空多读」：少读一个 job/step 表现为锚点消失
# （响红灯），不存在把不存在的检查判成存在的假绿路径。
_S5X_JOB_RE = re.compile(r"^  ([A-Za-z0-9_.-]+):\s*(?:#.*)?$")
_S5X_IF_RE = re.compile(r"^    if:\s*(.+?)\s*$")
_S5X_STEPS_RE = re.compile(r"^    steps:\s*$")
_S5X_STEP_NAME_RE = re.compile(r"^      - name:\s*(.+?)\s*$")
_S5X_EVENT_NE_PR = re.compile(r"event_name\s*!=\s*pull_request\b")
_S5X_EVENT_EQ_PR = re.compile(r"event_name\s*==\s*pull_request\b")
# #2801：`on:` 触发块（workflow 级）——无 pull_request 触发时任何 job 都判不可证明可达。
_S5X_ON_KEY_RE = re.compile(r"^(?:on|\"on\"|'on'):(.*)$")
_S5X_ON_EVENT_MAPPING_RE = re.compile(r"^  ([A-Za-z0-9_*]+)\s*:(?:.*)$")

# 合入前套件：只有跑在**合入前**的门禁，才要求 CI 对应物也必须在 PR 事件可达的 job 里
_PRE_MERGE_SUITES = ("check:quick", "check:pr")


def _s5x_scalar(value: str) -> str:
    """取标量值：引号内原样；无引号时按 YAML 语义剥掉「空白 + #」之后的注释。

    不剥注释会留一条假绿路径——`- name: Build  # Ruff` 的原文里含 `Ruff`，
    于是锚点命中一个并不存在的检查（#2445）。
    """
    value = value.strip()
    quote = value[:1]
    if quote in ("'", '"'):
        end = value.find(quote, 1)
        return value[1:end] if end != -1 else value[1:]
    return re.split(r"\s#", value, maxsplit=1)[0].strip()


def _s5x_parse_jobs(text: str) -> dict[str, dict]:
    """`jobs:` 块 → ``{job_id: {"if": str|None, "steps": [name, ...]}}``。"""
    jobs: dict[str, dict] = {}
    in_jobs = False
    current: dict | None = None
    in_steps = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue                            # 空行/注释不改变块归属
        if not line[:1].isspace():              # 顶层键（第 0 列）
            if line.strip() == "jobs:":
                in_jobs, current, in_steps = True, None, False
            else:
                in_jobs = False                         # jobs 块到此结束
            continue
        if not in_jobs:
            continue
        if line.startswith("  ") and not line.startswith("    "):
            m = _S5X_JOB_RE.match(line)
            current = None
            in_steps = False
            if m:
                current = {"if": None, "steps": []}
                jobs[m.group(1)] = current
            continue
        if current is None:
            continue
        m = _S5X_STEP_NAME_RE.match(line)
        if m and in_steps:
            current["steps"].append(_s5x_scalar(m.group(1)))
            continue
        m = _S5X_IF_RE.match(line)
        if m:
            current["if"] = _s5x_scalar(m.group(1))
            continue
        if _S5X_STEPS_RE.match(line):
            in_steps = True
    return jobs


def _s5x_parse_pr_trigger(text: str) -> bool | None:
    """workflow 的 ``on:`` 触发块是否含 ``pull_request``：True / False / None（不可解析）。

    覆盖三种写法：标量（``on: pull_request``）、flow 列表（``on: [push, pull_request]``）、
    映射块（``on:\\n  pull_request:\\n``）。**不可解析返回 None**——调用方按
    「不可证明可达」处理（红），与 ``_s5x_pr_reachable`` 的 fail-safe 同向。

    #2801：此前只看 job 的 ``if``，无 ``if`` 的锚点恒判 PR 可达；一旦 workflow 丢了
    ``pull_request`` 触发（或新登记锚点指向无 PR 触发的 workflow），门禁配对就假绿。
    """
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if not line.strip() or line[:1].isspace():
            continue                            # 只看第 0 列的顶层键
        m = _S5X_ON_KEY_RE.match(line)
        if not m:
            continue
        rest = m.group(1).strip()
        if rest.startswith("#"):
            rest = ""
        if rest:
            # 标量 / flow 列表形态
            tokens = re.split(r"[\[\],\s]+", _s5x_scalar(rest))
            return "pull_request" in tokens
        # 映射块形态：向下扫缩进 2 的事件名，直到下一个顶层键（第 0 列）
        for follow in lines[idx + 1:]:
            if not follow.strip() or follow.lstrip().startswith("#"):
                continue
            if not follow[:1].isspace():
                break
            ev = _S5X_ON_EVENT_MAPPING_RE.match(follow)
            if ev and ev.group(1).strip("\"'") == "pull_request":
                return True
        return False
    return None                                 # 没有 on: 块（或整体不可解析）


def _s5x_pr_reachable(job_if: str | None, *, pr_trigger: bool | None) -> bool | None:
    """该 job 在 ``pull_request`` 事件下是否可达：True / False / None（形态不可证明）。

    先判 **workflow 级** ``on:`` 触发（#2801）：``pr_trigger`` 非 True（含 None=不可解析）
    时任何 job 都不可证明 PR 可达，直接 None。

    再判 job 级 ``if``：只认 ``github.event_name`` 与字面量 ``pull_request`` 的 ==/!= 比较。
    复合表达式（同时出现 == 与 !=）一律返回 None——判据宁可报红，也不猜一个方向变成假绿。
    末尾的 ``\\b`` 用来区分 ``pull_request`` 与 ``pull_request_target`` 等兄弟事件。
    """
    if pr_trigger is not True:
        return None
    if job_if is None:
        return True                        # 无 if：所有已配置事件都跑，含 pull_request
    expr = job_if.replace('"', "").replace("'", "")
    ne = bool(_S5X_EVENT_NE_PR.search(expr))
    eq = bool(_S5X_EVENT_EQ_PR.search(expr))
    if ne and not eq:
        return False
    if eq and not ne:
        return True
    return None


def _s5x_anchor_spec(spec: tuple) -> tuple[str, str | None, str]:
    """锚点登记形态：``(workflow, step)`` 或 ``(workflow, job, step)``。

    带 job 的那条用于「step name 太通用、不 pin 就会同时命中别的 job」的情形
    （#2445 实测：frontend-check 的那一步就叫 ``Build``）。
    """
    if len(spec) == 2:
        wf, anchor = spec
        return wf, None, anchor
    wf, job, anchor = spec
    return wf, job, anchor


# S5x: 本地门禁(GATES key) → CI 锚点 的显式映射。刻意不做自动推断——两侧
# 命名多对多，靠表强制「新增门禁必须回答 CI 对应物在哪」。None = 有意仅本地。
#
# 值形态：``(workflow, step_name)`` 或 ``(workflow, job, step_name)``。锚点匹配的是
# **某 job 里真实的 step name**（子串允许，因为名字带后缀如 `(ADR-0020)`）；合入前
# 门禁还要求所在 job 在 pull_request 事件可达（#2445）。
GATE_TO_CI_ANCHOR = {
    "ruff": ("ci.yml", "Ruff"),
    "eslint": ("ci.yml", "ESLint"),
    "tsc": ("ci.yml", "TypeScript check"),
    "knip": ("ci.yml", "knip 死代码检查"),
    "compileall": ("ci.yml", "Compile check"),
    "pollution": ("ci.yml", "空行注入污染检查"),
    # ADR-0051 Phase 3：脚本版本不可变门禁随版本目录退役（不可变性由 tool-manifest 门禁的
    # append-only + 族树⇄最新登记等价承担）。
    "transitions": ("ci.yml", "过渡登记簿检查(ADR-0051)"),
    # ADR-0075 D5：V2 跨语言 Protobuf 契约漂移守卫（contracts/proto/agent_v2.proto ↔ backend/core/proto_v2）。
    "proto-drift": ("ci.yml", "V2 Protobuf 契约漂移检查(ADR-0075)"),
    # ADR-0074 D2：控制面同步 DB 调用面静态棘轮（严禁新增 SessionLocal / get_db 回流）。
    "sync-db-ratchet": ("ci.yml", "V2 同步 DB 调用面棘轮检查(ADR-0074)"),
    # ADR-0078 D1：OpenAPI 3.1 契约与 openapi-typescript 自动生成零漂移守卫。
    "openapi-drift": ("ci.yml", "V2 OpenAPI 3.1 契约漂移检查(ADR-0078)"),
    # ADR-0033 D0 新族门禁（#745）已随 ADR-0051 D8 退役：归类 = 族级 kind 登记，族树 ⇄ kind=script
    # 由 tool-manifest 门禁内的 check_script_packages 判定（kind=tool 挂树即红）。
    # ADR-0033 D2 Tool Contract 脚手架（#745）：fixture 靶子 + --self-test。
    "tool-contract-fixture": ("ci.yml", "ADR-0033 Tool Contract fixture 自检"),
    # ADR-0033 Phase B（#3075）：tool_manifest 唯一事实源的 lint/append-only 门禁，
    # 同模式接入 lint job（含 --self-test 自证）。
    "tool-manifest": ("ci.yml", "ADR-0033 tool_manifest 检查"),
    # alembic revision 不可变门禁（#2258 / #2046，ADR-0039 邻域）：与
    # immutability 同模式接入 ci.yml lint job（含 --self-test 自证）；锚点即该 step 的 name。
    "alembic-immutability": ("ci.yml", "alembic revision 不可变检查"),
    # 分层门禁（#1519）：services/ 不得反向 import api.routes；与
    # immutability 同模式接入 ci.yml lint job（含 --self-test 自证）。
    "layering": ("ci.yml", "分层检查"),
    # 孤立 ORM 模型挂载门禁（#1890-B）——锚点即 lint job 该 step 的 name
    "orphan-models": ("ci.yml", "孤立 ORM 模型检查"),
    # 上帝文件行数封顶棘轮（#736）——锚点即 lint job 该 step 的 name
    "god-files": ("ci.yml", "上帝文件行数封顶检查"),
    # 函数体局部 import 棘轮（#738）——锚点即 lint job 该 step 的 name
    "inner-imports": ("ci.yml", "局部 import 棘轮检查"),
    # 环境变量清单漂移门禁（#737 文档切片）：run_gates 侧跑
    # `env_inventory.py --self-test && --check`；CI 侧由根测试套件承担——
    # tests/test_env_inventory.py::test_repo_doc_inventory_is_in_sync 直接执行
    # `--check`，随 pr-agent-tests job 的该 step 一起跑。
    "env-inventory": ("ci.yml", "Run repo-level tests"),
    # env **键集**漂移门禁：真身 vs 入库模板（只读键名，不读值）。补的是「生产 env
    # 真身无备份、丢失后无从判断缺什么」这个可观测性缺口。判红边界为「缺键 ∧ 无代码
    # 默认值兜底」——实跑发现的三条缺键均有兜底且行为正确，按「缺键就红」会在第一次
    # 接触现实时误报。与 env-inventory 同形态接入（含 --self-test 自证），同锚点。
    "env-key-drift": ("ci.yml", "Run repo-level tests"),
    "gov-surface": ("ci.yml", "治理面结构检查"),
    "ai-work": ("ci.yml", "Execution Registry 自测"),
    "pr-migrate": ("ci.yml", "Migrate empty PostgreSQL database"),
    # public 仓库内网主机地址扫描（#538 收尾）——锚点即 ci.yml 中该 step 的 name
    "ip-leak": ("ci.yml", "内网主机地址检查"),
    # Prometheus 告警规则契约（#1257/R14-F11）——自 #1569 起并入 pr-agent-tests
    # job 的「Run repo-level tests」离线子集 step（原独立 step 已删除）；
    # 锚点即该 step 的 name（前移理由同 lock 卫生测试：纯离线、随 lock 可跑）
    "prom-alerts": ("ci.yml", "Run repo-level tests"),
    "agent-tests": ("ci.yml", "Run agent tests"),
    # #739：agent 测试纯净环境收集守卫——锚点即 pr-agent-tests job 中该 step 的 name
    "agent-tests-collect": ("ci.yml", "Collect agent tests in clean env"),
    # check:full 级——CI 对应物在 backend-test / frontend-check / docker-build job
    "backend-tests": ("ci.yml", "Run backend tests"),
    "integration": ("ci.yml", "Run backend tests"),
    "repo-tests": ("ci.yml", "Run repo-level tests"),
    "vitest": ("ci.yml", "Run vitest"),
    # pin job + 用真实 step name：那一步的 name 就叫 "Build"，`npm run build` 只出现在
    # run 命令体里——旧的全文子串判据把「命令体算不算锚点」糊了过去（#2445）。
    "frontend-build": ("ci.yml", "frontend-check", "Build"),
    "docker-build": ("ci.yml", "Build backend image"),
    # 有意仅本地的例外——登记理由防止未来审计误判为缺口：
    "gov-skills": None,  # 数据源=本机 ~/.claude 转录，物理不在 runner 上
    "ai-drift": None,    # P3 advisory gate：CI runner 无本机 registry 数据可查；
                         # 夜间全量在本机跑 check:full 时留痕；转 required 须独立裁决
    "invariant-diff": ("ci.yml", "差异面不变量检查"),
    # #855 差异面不变量检查：2026-09-07 升格 BLOCK（全库枚举替代观察期验证
    # 精度），与 immutability 同模式接入 ci.yml lint job。
    "harness-ingest": None,  # #855-b 摄取矩阵（ADR-0034 P2 验收）：每家一次真实
                             # 非交互 LLM 会话（分钟级+外部依赖），CI 不跑；
                             # check:gov 手跑，行为漂移时人工介入。与
                             # invariant-diff（差异面）互补成两腿。
    "schema-at-head": None,  # #1938：比对代码 head 与本机配置库的 alembic_version
                             # （未配 DATABASE_URL 即 WARN 跳过，CI runner 无生产库
                             # 必然跳过）——CI 侧迁移拦截仍由 pr-migrate-empty-db
                             # 空库迁移链承担，两者语义不同不互为锚点。
}


def _s5x_pre_merge_gates(gates_src: str, declared: set[str], issues: list[str]) -> set[str]:
    """从 run_gates.py 文本里取「合入前套件」成员（check:quick / check:pr）。

    这条集合本身也是判据的地基，所以取不到成员时必须**报红而不是返回空集**：
    空集会让下面所有可达性判据静默失效，那正是本单要消灭的形态。名单里的名字
    还必须真的是已声明门禁，否则说明抓取表达式读到了别的东西。
    """
    found: set[str] = set()
    for suite in _PRE_MERGE_SUITES:
        m = re.search(rf'"{suite}": \[(.*?)\]', gates_src, re.S)
        if not m:
            issues.append(
                f"S5x 无法在 run_gates.py 解析 {suite!r} 的成员——合入前可达性判据"
                "已失效，请修判据，不要让它静默变绿（#2445）"
            )
            continue
        names = set(re.findall(r'"([\w-]+)"', m.group(1)))
        if not names:
            issues.append(f"S5x {suite!r} 解析到空的成员名单——可达性判据不可信（#2445）")
        for ghost in sorted(names - declared):
            issues.append(
                f"S5x {suite!r} 里的 {ghost!r} 不是 run_gates 声明的门禁——"
                "合入前名单解析或 GATES 结构已漂移（#2445）"
            )
        found |= names
    return found


def check_gate_ci_mapping(gates_src: str, workflows: dict[str, str]) -> list[str]:
    """S5x: 本地门禁(GATES key) 与 CI **具体 job 的具体 step** 的配对断言（#2445）。

    ① 本地每个 gate 必须在映射表登记（防「只加本地不接 CI」）；
    ② 锚点必须命中某 job 的**真实 step name**（不再是 workflow 全文子串——注释、
       ``run:`` 命令体、别的 workflow 里的同名词都不再算数）；
    ③ **合入前**门禁（check:quick / check:pr 成员）的锚点，所在 job 必须可被
       ``pull_request`` 事件触达。夜间 job 里的同名 step 不再能顶替 PR 路径的那一步。
    """
    issues: list[str] = []
    declared = {m.group(1) for m in re.finditer(r'(?m)^\s{4}"([\w-]+)": \(', gates_src)}
    for gate in sorted(declared):
        if gate not in GATE_TO_CI_ANCHOR:
            issues.append(
                f"S5x run_gates 门禁 {gate!r} 未在 GATE_TO_CI_ANCHOR 登记配对——"
                f"新增门禁必须先声明其 CI 对应物（或显式 None 并附理由）"
            )

    pre_merge = _s5x_pre_merge_gates(gates_src, declared, issues)

    anchored_wfs = {_s5x_anchor_spec(spec)[0]
                    for spec in GATE_TO_CI_ANCHOR.values() if spec is not None}
    parsed: dict[str, dict[str, dict]] = {}
    pr_trigger: dict[str, bool | None] = {}
    for wf, text in workflows.items():
        jobs = _s5x_parse_jobs(text)
        parsed[wf] = jobs
        pr_trigger[wf] = _s5x_parse_pr_trigger(text)      # #2801：workflow 级触发
        if not jobs and wf in anchored_wfs:
            # 解析不出 job 时所有锚点判据都失去地基，必须响——静默跳过就是假绿。
            issues.append(f"S5x {wf} 未解析出任何 job——CI 对应物无从判断（#2445）")

    for gate, spec in GATE_TO_CI_ANCHOR.items():
        if spec is None:
            continue
        wf, job_pin, anchor = _s5x_anchor_spec(spec)
        jobs = parsed.get(wf)
        if jobs is None:
            issues.append(f"S5x {gate!r} 的 workflow {wf!r} 未被读入")
            continue
        scope = jobs.items() if job_pin is None else [
            (jid, job) for jid, job in jobs.items() if jid == job_pin
        ]
        if job_pin is not None and not any(jid == job_pin for jid, _ in jobs.items()):
            issues.append(f"S5x {gate!r} 登记的 CI job {job_pin!r} 在 {wf} 中不存在")
            continue
        hits = [(jid, job["if"]) for jid, job in scope
                if any(anchor in name for name in job["steps"])]
        if not hits:
            where = f"{wf}:{job_pin}" if job_pin else wf
            issues.append(
                f"S5x {gate!r} 的 CI 锚点 {anchor!r} 在 {where} 的 step name 中消失"
                "（step 被删/改名；注释或 run 命令体里的同名词不算锚点——#2445）"
            )
            continue
        if gate in pre_merge and True not in [
            _s5x_pr_reachable(jif, pr_trigger=pr_trigger.get(wf)) for _, jif in hits
        ]:
            trigger_state = ("含 pull_request" if pr_trigger.get(wf) is True
                             else "不含 pull_request 或不可解析")
            issues.append(
                f"S5x {gate!r} 是合入前门禁（check:quick/check:pr 成员），但其 CI 锚点 "
                f"{anchor!r} 只存在于 PR 不可达的 job："
                + "；".join(f"{jid}(if={jif!r})" for jid, jif in hits)
                + f"；{wf} 的 on: 触发块{trigger_state}（#2801）"
                + "。PR 路径的那一步被删掉后，旧的全文子串判据仍会绿——现在不会（#2445）"
            )
    return issues


#: #2864：skill frontmatter `type` 的合法取值。它是 **HOLLOW 判洞窗口的判据源**
#: （`tools/dev/skill_usage_report.py` 的 `HOLLOW_DAYS`：persistent 14d / event 60d），
#: 因此不能由被检方文件单方面改写——取值与登记都在本门禁校验。
_SKILL_TYPES = frozenset({"persistent", "event"})

#: `type: event` 的登记表：slug → (批准依据, 复查期限 `YYYY-MM-DD`)。
#: `event` 把判洞窗口从 14 天放大到 60 天（4.3×）——**必须显式登记**：未登记即红
#: （否则改一行 frontmatter 就自授豁免）；复查期过即红（逼一次重新裁决）；
#: 登记项与实际分型不符（改回 persistent / skill 已删）也红（台账只减不增）。
#: 批准依据：owner 裁决 2026-09-19（`docs/design/2026-08-governance-surface-protection.md`
#: §8 待决点行 + §9 修订记录 2026-09-19 条：全 harness 零作业触发证据成立，
#: 但低频是场景属性）；2026-12-21 复查续期（同文档 §9 与
#: `docs/notes/process/2026-12-21-skill-event-type-review.md`）。复查期限取 +90 天。
_SKILL_EVENT_TYPE_REGISTRY: dict[str, tuple[str, str]] = {
    "agent-host-onboard": (
        "低频事件场景（扩容/替换故障机/批量上线才触发）：2026-12-21 复查续期",
        "2027-03-21",
    ),
    "device-lease-release": (
        "低频事件场景（租约异常/紧急释放才触发）：2026-12-21 复查续期",
        "2027-03-21",
    ),
}


def _skill_frontmatter_fields(text: str) -> dict[str, str]:
    """解析 SKILL.md frontmatter 的扁平键值（含行内注释剥离）。"""
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    fields: dict[str, str] = {}
    for m in re.finditer(r"^([\w-]+):\s*(.*)$", text[4:end], re.M):
        fields[m.group(1)] = m.group(2).split("#", 1)[0].strip().strip("\"'")
    return fields


def check_skill_type_registry(
    seen_types: dict[str, str], *, today: str
) -> list[str]:
    """S7b（#2864）：`type` 取值合法性 + `event` 分型登记 / 复查期 / 失效条目。

    判据源完整性：`type` 决定 HOLLOW 观察窗（14d/60d），若取值与 `event` 的授予
    完全由被检方文件说了算，门禁的判据就握在被检方手里。本函数把它拉回校验面。
    """
    issues: list[str] = []
    for slug, stype in sorted(seen_types.items()):
        if stype not in _SKILL_TYPES:
            issues.append(
                f"S7b {slug}: 未知 type={stype!r}（合法取值：{sorted(_SKILL_TYPES)}）"
                "——未知值会被判洞逻辑静默降级为更严窗口，且新增分型无人把关"
            )
        if stype == "event" and slug not in _SKILL_EVENT_TYPE_REGISTRY:
            issues.append(
                f"S7b {slug}: type=event 未登记——60 天判洞窗口是豁免面，"
                "必须在 _SKILL_EVENT_TYPE_REGISTRY 登记批准依据与复查期"
                "（否则改一行 frontmatter 即自授 4.3× 窗口）"
            )
    for slug, (reason, review_by) in sorted(_SKILL_EVENT_TYPE_REGISTRY.items()):
        actual = seen_types.get(slug)
        if actual != "event":
            issues.append(
                f"S7b {slug}: 登记为 event 但实际为 {actual!r}（已改回/已删除）"
                "——请删除该登记条目（台账只减不增）"
            )
            continue
        if review_by < today:
            issues.append(
                f"S7b {slug}: event 登记复查期已过（{review_by}，今天 {today}）"
                f"——重新裁决后更新复查期（依据：{reason[:48]}…）"
            )
    return issues


def check_skill_frontmatter(dirname: str, text: str) -> list[str]:
    """S7: skill 目录的 SKILL.md frontmatter 必须合法，且 name 与目录名一致。

    name 错配 / description 空 → Claude Code 不把该 skill 呈现给会话，
    属「文件在、能力亡」的静默失效。
    """
    issues: list[str] = []
    if not text.startswith("---"):
        return [f"S7 {dirname}: SKILL.md 缺 frontmatter"]
    end = text.find("\n---", 3)
    if end < 0:
        return [f"S7 {dirname}: frontmatter 未闭合"]

    def _clean(v: str) -> str:
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            return v[1:-1]
        return v

    fields: dict[str, str] = {}
    for m in re.finditer(r"^([\w-]+):\s*(.*)$", text[4:end], re.M):
        fields[m.group(1)] = _clean(m.group(2))
    nm = fields.get("name", "")
    if nm != dirname:
        issues.append(f"S7 {dirname}: frontmatter name={nm!r} 与目录名不一致")
    if not fields.get("description"):
        issues.append(f"S7 {dirname}: description 为空（agent 靠它决定是否加载）")
    return issues


# ── 门禁执行 ──

def run_check(base: str | None = None) -> int:
    issues: list[str] = []

    claude_md_path = os.path.join(ROOT, "CLAUDE.md")
    claude_is_link = os.path.islink(claude_md_path)
    claude_link = os.readlink(claude_md_path) if claude_is_link else ""
    form_issues = check_claude_entry_form("", True, claude_link, claude_md_path) if claude_is_link else []
    claude_md = ""
    if not form_issues:
        try:
            claude_md = open(claude_md_path, encoding="utf-8").read()
        except OSError:
            issues.append("S8 CLAUDE.md: 无法读取入口（断链/循环/缺失）")
    resolve_from_root = lambda rel: os.path.join(ROOT, rel)  # noqa: E731
    issues += check_imports(claude_md, resolve_from_root)
    issues += form_issues or check_claude_entry_form(claude_md, claude_is_link, claude_link, claude_md_path)
    for scoped in ("backend/agent", "backend/agent/aee"):
        entry = os.path.join(ROOT, scoped, "CLAUDE.md")
        is_link = os.path.islink(entry)
        target = os.readlink(entry) if is_link else ""
        # scoped thin shells have no independent text/import policy.
        if not is_link:
            issues.append(f"S8 {scoped}/CLAUDE.md: 必须是 scoped AGENTS.md 的 symlink 薄壳")
        else:
            issues += check_claude_entry_form("", True, target, entry)

    link_files = [
        ("CLAUDE.md", ROOT),
        ("AGENTS.md", ROOT),
        ("docs/DOC-MAP.md", os.path.join(ROOT, "docs")),
        # B1 迁移后三个描述型索引表住进 hub——同样纳入断链防护
        ("docs/README.md", os.path.join(ROOT, "docs")),
        (
            "docs/development/cursor-rules.md",
            os.path.join(ROOT, "docs", "development"),
        ),
        (
            "docs/development/ai/harness-adapters.md",
            os.path.join(ROOT, "docs", "development", "ai"),
        ),
        # P0a/P0b：Execution Contract 唯一权威源（ADR-0034）纳入断链防护
        (
            "docs/development/ai/execution-contract.md",
            os.path.join(ROOT, "docs", "development", "ai"),
        ),
        # v1.12 契约分层（#1238）：规范附录同属权威面，断链防护一并纳入
        (
            "docs/development/ai/execution-contract-annex.md",
            os.path.join(ROOT, "docs", "development", "ai"),
        ),
        (
            "docs/development/dependencies-and-quality.md",
            os.path.join(ROOT, "docs", "development"),
        ),
        (
            "docs/development/repository-workflow.md",
            os.path.join(ROOT, "docs", "development"),
        ),
        (
            "docs/development/script-versioning.md",
            os.path.join(ROOT, "docs", "development"),
        ),
        (
            "docs/design/2026-scan-upload-merge-contract.md",
            os.path.join(ROOT, "docs", "design"),
        ),
        (
            "docs/operations/production-diagnostics.md",
            os.path.join(ROOT, "docs", "operations"),
        ),
        (
            "docs/operations/device-lease-emergency-release.md",
            os.path.join(ROOT, "docs", "operations"),
        ),
        # G2：scoped 真身（symlink 薄壳 CLAUDE.md → AGENTS.md 不单列，同内容）
        ("backend/agent/AGENTS.md", os.path.join(ROOT, "backend", "agent")),
        (
            "backend/agent/aee/AGENTS.md",
            os.path.join(ROOT, "backend", "agent", "aee"),
        ),
    ]
    for rel, basedir in link_files:
        text = claude_md if rel == "CLAUDE.md" else open(os.path.join(ROOT, rel), encoding="utf-8").read()
        issues += check_links(text, basedir, rel)

    # #2042：按需留档面（reviews/notes）全量纳入断链检查——此前无任何门禁覆盖。
    for tree in LINK_TREES:
        tree_dir = os.path.join(ROOT, tree)
        if not os.path.isdir(tree_dir):
            continue
        for dirpath, _dirnames, filenames in os.walk(tree_dir):
            for fn in sorted(filenames):
                if not fn.endswith(".md"):
                    continue
                path = os.path.join(dirpath, fn)
                rel = os.path.relpath(path, ROOT)
                text = open(path, encoding="utf-8").read()
                issues += check_links(text, dirpath, rel)

    rules_dir = os.path.join(ROOT, ".cursor", "rules")
    if os.path.isdir(rules_dir):
        for fn in sorted(os.listdir(rules_dir)):
            if fn.endswith(".mdc"):
                text = open(os.path.join(rules_dir, fn), encoding="utf-8").read()
                issues += check_mdc_frontmatter(fn, text)
    else:
        issues.append("S3 .cursor/rules/ 目录不存在")

    skills_dir = os.path.join(ROOT, ".claude", "skills")
    if os.path.isdir(skills_dir):
        seen_skill_types: dict[str, str] = {}
        for d in sorted(os.listdir(skills_dir)):
            sk_path = os.path.join(skills_dir, d, "SKILL.md")
            if os.path.isfile(sk_path):
                sk_text = open(sk_path, encoding="utf-8").read()
                issues += check_skill_frontmatter(d, sk_text)
                # #2864：缺省即 persistent（与判洞逻辑一致）；未知值原样收进 S7b 判红。
                seen_skill_types[d] = (
                    _skill_frontmatter_fields(sk_text).get("type", "") or "persistent"
                )
            else:
                issues.append(f"S7 .claude/skills/{d}/: 缺 SKILL.md")
        issues += check_skill_type_registry(
            seen_skill_types, today=datetime.date.today().isoformat()
        )

    pr_agent_path = os.path.join(ROOT, ".github", "workflows", "pr-agent.yml")
    issues += check_pr_agent_retired(pr_agent_path)

    ci_path = os.path.join(ROOT, ".github", "workflows", "ci.yml")
    workflows = {}
    if os.path.exists(ci_path):
        workflows["ci.yml"] = open(ci_path, encoding="utf-8").read()
    issues += check_required_checks_doc(
        workflows, open(os.path.join(ROOT, "AGENTS.md"), encoding="utf-8").read()
    )

    gates_src_path = os.path.join(ROOT, "scripts", "run_gates.py")
    if os.path.exists(gates_src_path):
        gates_src = open(gates_src_path, encoding="utf-8").read()
        issues += check_gate_ci_mapping(gates_src, workflows)

    for rel in RESIDENT_BUDGETS:
        # #857 双形态：CLAUDE.md 为 symlink 时内容即 AGENTS.md，行数/字节与
        # 章节由 AGENTS.md 侧的同名检查覆盖，不按 CLAUDE.md 的更紧预算重复计
        if rel == "CLAUDE.md" and claude_is_link:
            continue
        text = open(os.path.join(ROOT, rel), encoding="utf-8").read()
        issues += check_resident_budget(rel, text)
    for rel in INDEX_ROW_BUDGETS:
        text = open(os.path.join(ROOT, rel), encoding="utf-8").read()
        issues += check_index_row_budget(rel, text)
    for rel in ROOT_HEADING_ALLOWLIST:
        if rel == "CLAUDE.md" and claude_is_link:
            continue  # 同上：symlink 形态的章节结构由 AGENTS.md 白名单约束
        text = open(os.path.join(ROOT, rel), encoding="utf-8").read()
        issues += check_root_headings(rel, text)
    agents_text = open(os.path.join(ROOT, "AGENTS.md"), encoding="utf-8").read()
    issues += check_hard_invariant_anchors(agents_text)

    notes_root = os.path.join(ROOT, "docs", "notes")
    issues += check_note_class_dirs(notes_root)
    for class_name in sorted(NOTE_CLASSES):
        class_dir = os.path.join(notes_root, class_name)
        for filename in sorted(os.listdir(class_dir)):
            if filename == "README.md" or not filename.endswith(".md"):
                continue
            path = os.path.join(class_dir, filename)
            label = os.path.relpath(path, ROOT)
            issues += check_agent_note_header(
                label, open(path, encoding="utf-8").read()
            )

    adr_dir = os.path.join(ROOT, "docs", "adr")
    adr_readme_path = os.path.join(adr_dir, "README.md")
    docmap_path = os.path.join(ROOT, "docs", "DOC-MAP.md")
    if os.path.isdir(adr_dir) and os.path.exists(adr_readme_path) and os.path.exists(docmap_path):
        adr_readme = open(adr_readme_path, encoding="utf-8").read()
        docmap_text = open(docmap_path, encoding="utf-8").read()
        adr_versions: dict[str, set[str]] = {}  # S14：ADR 号 → 已发布版本集合（#2249）
        readme_rows: dict[str, tuple[str | None, str | None]] = {}
        readme_raw: dict[str, str] = {}
        for line in adr_readme.splitlines():
            fn, st, ver = parse_adr_readme_row(line)
            if fn:
                readme_rows[fn] = (st, ver)
                readme_raw[fn] = line
        m7_line = next(
            (l for l in adr_readme.splitlines() if l.startswith("| M7")), ""
        )
        m7_entries = {
            em.group(1): (em.group(2), em.group(3))
            for em in _ADR_M7_ENTRY.finditer(m7_line)
        }
        if m7_line and not m7_entries:
            # #3205 失明下限：看板行在场却解析出 0 条目 = 全部 ADR 的看板比对
            # 静默跳过（0 条目假绿，#2639/#2870 同纪律）。
            issues.append(
                "S12 M7 看板行不可解析（0 条目命中）——全部 ADR 的看板状态/版本比对"
                f"已静默跳过；行首片段：{m7_line.strip()[:120]!r}"
            )
        docmap_rows: dict[str, list[str]] = {}
        for line in docmap_text.splitlines():
            fn, tokens = parse_docmap_adr_row(line)
            if fn:
                docmap_rows[fn] = tokens
        for fn in sorted(os.listdir(adr_dir)):
            if not (fn.startswith("ADR-") and fn.endswith(".md")):
                continue
            text = open(os.path.join(adr_dir, fn), encoding="utf-8").read()
            status_line = next(
                (l for l in text.splitlines() if l.strip().startswith("- 状态")),
                None,
            )
            header_status, header_version = (
                parse_adr_status_line(status_line) if status_line else (None, None)
            )
            num = fn[4:8]
            if header_version:
                # #2249：集合 = 版本记录块 token ∪ 头部规范位版本——头部带版本即约束，
                # 但引用历史已发布版本合法；未记版本记录的 ADR 仍以头部为准。
                adr_versions[num] = parse_adr_record_versions(text) | {header_version}
            issues += check_adr_status_line_present(num, status_line)
            if fn in readme_rows:
                issues += check_adr_readme_status_present(
                    fn, readme_rows[fn][0], readme_raw.get(fn, "")
                )
            issues += check_adr_head_version_present(
                num,
                header_version,
                readme_rows.get(fn, (None, None))[1],
                docmap_rows.get(fn),
                m7_entries.get(num, (None, None))[1],
            )
            issues += check_adr_surface_sync(
                num,
                header_status,
                header_version,
                parse_adr_record_tip(text),
                *readme_rows.get(fn, (None, None)),
                docmap_rows.get(fn),
                *m7_entries.get(num, (None, None)),
            )

        # S13: 执行契约版本一致性（#1238 增）——S12 只覆盖 ADR，契约是同类漂移面
        contract_path = os.path.join(ROOT, "docs", "development", "ai",
                                     "execution-contract.md")
        annex_path = os.path.join(ROOT, "docs", "development", "ai",
                                  "execution-contract-annex.md")
        contract_text = open(contract_path, encoding="utf-8").read()
        annex_version = None
        if os.path.exists(annex_path):
            m = _ANNEX_LIVING.search(
                open(annex_path, encoding="utf-8").read())
            annex_version = m.group(1) if m else ""
        _, contract_version = parse_contract_status_line(contract_text)
        issues += check_contract_version_sync(
            contract_version,
            parse_contract_change_head(contract_text),
            annex_version,
            parse_docmap_contract_version(docmap_text),
        )

        # S14: 代码注释里的 ADR 版本引用（#2154 收口）——S12 的注释面对偶
        issues += check_adr_code_refs(collect_adr_code_refs(), adr_versions)

    # S15: 语义归属表（#2546）——文件未合入前跳过，避免叠 PR 假红
    ownership_path = os.path.join(ROOT, OWNERSHIP_DOC)
    if os.path.isfile(ownership_path):
        ownership_text = open(ownership_path, encoding="utf-8").read()
        issues += check_ownership_table(
            ownership_text, lambda rel: os.path.join(ROOT, rel)
        )
        owned_keys = {k for k, _, _ in parse_ownership_table(ownership_text)}
        adr_dir = os.path.join(ROOT, "docs", "adr")
        adr_texts: dict[str, str] = {}
        if os.path.isdir(adr_dir):
            for fn in sorted(os.listdir(adr_dir)):
                if fn.startswith("ADR-") and fn.endswith(".md"):
                    adr_texts[fn] = open(
                        os.path.join(adr_dir, fn), encoding="utf-8"
                    ).read()
        issues += check_ownership_domain_fields(adr_texts, owned_keys)
        issues += check_ownership_field_on_new_adrs(adr_texts)
        # S15⑦/③ diff 通道（#3093② / #3204）：「新建」与「版本 bump 须同 PR 改
        # 归属表」改取 merge-base..HEAD 的事实；--base 未给或 git 不可得时如实
        # 降级并打印射程 NOTE（日期 cutoff 通道仍跑，作无 diff 时的近似）。
        diff_note = ""
        if base:
            added_adrs, version_bumps, bump_domains, table_changed, diff_note = (
                _added_and_bumped_adr_facts(base)
            )
            if added_adrs is not None:
                issues += check_ownership_field_on_added_adrs(added_adrs, adr_texts)
                issues += check_ownership_table_touched_on_version_bump(
                    version_bumps, bump_domains, table_changed
                )
            else:
                print(
                    f"[NOTE] S15⑦/③ base-diff 不可得（{diff_note}）："
                    "本轮仅日期 cutoff 近似——日期可被作者自改，射程有限（#3093②）"
                )
        else:
            print(
                "[NOTE] S15⑦ 未给 --base：新建 ADR 判定退化为头部日期 cutoff"
                "（日期可被作者自改，射程有限，#3093②）；S15③「版本 bump 同 PR"
                " 改归属表」只在 PR 通道（--base / CI）判定（#3204）"
            )

    for issue in issues:
        print(f"[BLOCK] {issue}")
    if issues:
        print(f"\n治理面结构检查失败：{len(issues)} 项", file=sys.stderr)
        return 1
    print("[OK] 治理面结构检查通过（阻塞项全绿：S1–S15、S5x）")
    return 0


# ── 自测：每条规则一坏一好两个样例 ──

def run_self_test() -> int:
    failures: list[str] = []

    def expect(rule: str, detector, should_flag: bool) -> None:
        got = bool(detector())
        if got != should_flag:
            failures.append(f"{rule}: 预期{'红' if should_flag else '绿'}，实际{'红' if got else '绿'}")

    good_doc = "# T\n\n见下。\n\n@AGENTS.md\n"
    bad_inline = "# T\n\n见下：@AGENTS.md 与后文\n"
    bad_missing = "# T\n\n@no/such-file.md\n"
    expect("S1 好样例", lambda: check_imports(good_doc, lambda r: os.path.join(ROOT, r)), False)
    expect("S1 中文行内 import", lambda: check_imports(bad_inline, lambda r: "/nonexistent"), True)
    expect("S1 目标缺失", lambda: check_imports(bad_missing, lambda r: "/nonexistent"), True)
    expect("S8 最小 import", lambda: check_resident_imports("# T\n\n@AGENTS.md\n"), False)
    expect(
        "S8 递归导入文档地图",
        lambda: check_resident_imports("# T\n\n@AGENTS.md\n\n@docs/DOC-MAP.md\n"),
        True,
    )
    expect(
        "S8 symlink 形态合法（#857）",
        lambda: check_claude_entry_form("# 契约内容直读\n", True, "AGENTS.md"),
        False,
    )
    expect(
        "S8 symlink 指错真身",
        lambda: check_claude_entry_form("# x\n", True, "docs/DOC-MAP.md"),
        True,
    )
    expect(
        "S8 双形态互斥（symlink 下不查 import）",
        lambda: check_claude_entry_form("无任何 import 行\n", True, "AGENTS.md"),
        False,
    )
    expect(
        "S8 同名但不同真身",
        lambda: check_claude_entry_form("", True, "backend/agent/AGENTS.md"),
        True,
    )
    expect(
        "S8 scoped 同目录真身",
        lambda: check_claude_entry_form("", True, "AGENTS.md", os.path.join(ROOT, "backend/agent/CLAUDE.md")),
        False,
    )

    expect("S2 好 (目指本文件所在目录)", lambda: check_links("见 [本文件](check_governance_surface.py)", os.path.dirname(os.path.abspath(__file__)), "t"), False)
    expect("S2 断链", lambda: check_links("见 [无](no-such-file.md)", os.path.dirname(os.path.abspath(__file__)), "t"), True)
    expect("S2 行内 code 示例不算断链 (#2042)", lambda: check_links("保留 `- [标题](file.md) — ` 前缀", os.path.dirname(os.path.abspath(__file__)), "t"), False)
    expect("S2 行内 code 之外的断链仍报 (#2042)", lambda: check_links("保留 `- [标题](file.md) — ` 前缀，见 [无](no-such-file.md)", os.path.dirname(os.path.abspath(__file__)), "t"), True)

    good_mdc = "---\ndescription: d\nglobs: a/**\nalwaysApply: false\n---\nbody\n"
    empty_glob_mdc = "---\ndescription: d\nglobs: \"\"\nalwaysApply: false\n---\nb\n"
    no_aa_mdc = "---\ndescription: d\nglobs: a/**\n---\nb\n"
    expect("S3 合法 mdc", lambda: check_mdc_frontmatter("ok.mdc", good_mdc), False)
    expect("S3 globs 空", lambda: check_mdc_frontmatter("e.mdc", empty_glob_mdc), True)
    expect("S3 缺 alwaysApply", lambda: check_mdc_frontmatter("m.mdc", no_aa_mdc), True)

    expect(
        "S6 预算内",
        lambda: check_resident_budget("AGENTS.md", "# T\n"),
        False,
    )
    expect(
        "S6 超行数",
        lambda: check_resident_budget("AGENTS.md", "x\n" * 81),
        True,
    )
    expect(
        "S6 索引行长预算内",
        lambda: check_index_row_budget(
            "docs/adr/README.md",
            "| [ADR-0001](./ADR-0001.md) | 标题 | Accepted | P1 | M7 | v1.0：一句话摘要 |\n",
        ),
        False,
    )
    expect(
        "S6 索引行长超限（编年史塞表）",
        lambda: check_index_row_budget(
            "docs/adr/README.md",
            "| [ADR-0001](./ADR-0001.md) | 标题 | Accepted | P1 | M7 | " + ("长编年史" * 50) + " |\n",
        ),
        True,
    )
    expect(
        "S6 非 ADR 主表行不触发 ADR 行长检查",
        lambda: check_index_row_budget(
            "docs/adr/README.md",
            "| M7 | 进行中 | " + ("0051（v1.9）、" * 40) + " |\n",
        ),
        False,
    )
    expect(
        "S9 根章节白名单",
        lambda: check_root_headings("AGENTS.md", "# T\n\n## 总原则\n"),
        False,
    )
    expect(
        "S9 领域章节",
        lambda: check_root_headings("AGENTS.md", "# T\n\n## 数据库迁移\n"),
        True,
    )
    expect(
        "S9 深层标题逃逸被拦（#854）",
        lambda: check_root_headings(
            "AGENTS.md", "# T\n\n## 总原则\n\n#### 领域细节逃逸\n"
        ),
        True,
    )
    expect(
        "S9 五级标题逃逸被拦",
        lambda: check_root_headings("AGENTS.md", "# T\n\n##### 更深\n"),
        True,
    )
    good_note = (
        "# T\n\nStatus: implemented\nClass: process\n"
        "\n## Decision\n\nD\n\n## Alternatives\n\nA\n"
        "\n## Verification\n\nV\n\n## Revisit\n\nR\n"
    )
    bad_note = "# T\n\nStatus: accepted\nClass: feature\n"
    expect(
        "S10 新 note 头部合法",
        lambda: check_agent_note_header(
            "docs/notes/process/2026-09-05-example.md", good_note
        ),
        False,
    )
    expect(
        "S10 Status/Class 错配",
        lambda: check_agent_note_header(
            "docs/notes/process/2026-09-05-example.md", bad_note
        ),
        True,
    )
    expect(
        "S10 legacy 不追溯",
        lambda: check_agent_note_header(
            "docs/notes/process/2026-09-04-example.md", bad_note
        ),
        False,
    )
    expect(
        "S10 缺四节被拦（#1299）",
        lambda: check_agent_note_header(
            "docs/notes/process/2026-09-05-example.md",
            "# T\n\nStatus: implemented\nClass: process\n\n## Decision\n\nD\n",
        ),
        True,
    )
    expect(
        "S10 legacy 不追溯四节",
        lambda: check_agent_note_header(
            "docs/notes/process/2026-09-04-example.md",
            "# T\n\nStatus: implemented\nClass: process\n",
        ),
        False,
    )
    expect(
        "S10 非日期文件名被拦（#854）",
        lambda: check_agent_note_header(
            "docs/notes/process/no-date-note.md", good_note
        ),
        True,
    )

    with tempfile.TemporaryDirectory() as tmp_notes:
        os.makedirs(os.path.join(tmp_notes, "bug-fix"))
        open(os.path.join(tmp_notes, "bug-fix", "2026-09-19-ok.md"),
             "w", encoding="utf-8").close()
        os.makedirs(os.path.join(tmp_notes, "archived"))
        open(os.path.join(tmp_notes, "archived", "2026-01-01-old.md"),
             "w", encoding="utf-8").close()
        os.makedirs(os.path.join(tmp_notes, "empty-placeholder"))
        expect(
            "S10 规范目录 + 归档面不拦（#2883）",
            lambda: check_note_class_dirs(tmp_notes),
            False,
        )
        os.makedirs(os.path.join(tmp_notes, "bugfix"))  # 错名目录（无连字符）
        open(os.path.join(tmp_notes, "bugfix", "2026-09-19-misfiled.md"),
             "w", encoding="utf-8").close()
        expect(
            "S10 错名 note 目录被拦（#2883）",
            lambda: check_note_class_dirs(tmp_notes),
            True,
        )

    invariants_full = (
        "- ASGI 入口过渡期保持 `socketio.ASGIApp(sio_server, fastapi_app)` 与原生 WS 并存（ADR-0078）\n"
        "- V1 Pipeline 顶层只接受 `lifecycle`（`script:<name>`）；V2 按 ADR-0073 支持原生六阶段与 `builtin:*`/`script:*` 双形态。\n"
        "- Plan 不存 lifecycle；V1 dispatcher 组装 `pipeline_def.lifecycle`，V2 组装六阶段定义。\n"
        "- NATS JetStream（ADR-0074）与过渡 Redis 只承载队列/总线/瞬时态，不作为业务事实存储。\n"
        "- 生产环境必须满足 secure cookie、受限 SameSite 和 CSRF guard。\n"
        "- Pydantic 只使用 v2 API；数据库业务表名使用单数。\n"
        "- 已存在脚本版本的 `default_params` 不可原地修改。\n"
        "- 前端 API 类型新端点强制走 OpenAPI 自动生成（ADR-0078），存量以 `frontend/src/utils/api/types.ts` 过渡收敛。\n"
        "- 已发布的发布单元不可原地修改（ADR-0051）：`tool_manifest.json` 条目与站点 `packages/`\n"
        "  只增不改；`backend/agent/scripts/<name>/` 是可演进的族源码树，改了树必须登记新版本；\n"
        "  删除按 ADR-0051 D5。"
    )
    expect(
        "S11 锚点齐全",
        lambda: check_hard_invariant_anchors(invariants_full),
        False,
    )
    expect(
        "S11 锚点缺失",
        lambda: check_hard_invariant_anchors("## 硬不变量\n\n（本节已清空）\n"),
        True,
    )
    expect(
        "S11 单条改写逃逸被拦",
        lambda: check_hard_invariant_anchors(
            invariants_full.replace("Pydantic 只使用 v2 API；", "用新版 Pydantic；")
        ),
        True,
    )

    # S12 辅助函数（#1058：record_tip 行首锚定 / readme 状态列锚定 / docmap 缺 token）
    record_single = "- 版本记录：v1.0（初版）/ v1.1（#909 例外契约化）\n- 优先级：P0\n"
    expect("S12 record_tip 单行罗列取末项",
           lambda: parse_adr_record_tip(record_single) != "1.1", False)
    record_cont = (
        "- 版本记录：v1.0 #858 / v1.1 #866（指针化）\n"
        "**v1.2 本版：判据修订（全文见契约 §9 v1.1）**\n"
        "**v1.3 本版：并发反转（本版号 v1.1 已被并行 PR 占用，重编 v1.3）**\n"
        "- 优先级：P1\n"
    )
    expect("S12 record_tip 续行行尾引用 token 不干扰",
           lambda: parse_adr_record_tip(record_cont) != "1.3", False)
    record_no_cont = "- 版本记录：v1.0（初版）\n- 优先级：P0\n"
    expect("S12 record_tip 无续行取标题行末项",
           lambda: parse_adr_record_tip(record_no_cont) != "1.0", False)
    expect("S12 record_tip 无版本记录块返回 None",
           lambda: parse_adr_record_tip("# T\n\n正文\n") is not None, False)

    readme_row = ("| [ADR-0001](./ADR-0001-x.md) | 描述（Accepted 曾出现在摘要里） "
                  "| Accepted | P0 | M1 | v1.2：最新摘要 |\n")
    _fn, _st, _ver = parse_adr_readme_row(readme_row)
    expect("S12 readme 行解析",
           lambda: (_fn, _st, _ver) != ("ADR-0001-x.md", "Accepted", "1.2"), False)
    _st2 = parse_adr_readme_row(
        "| [ADR-0001](./ADR-0001-x.md) | Accepted | Deprecated | P0 | v1.2：摘要 |\n")[1]
    expect("S12 readme 状态取链接后首个状态 cell", lambda: _st2 != "Accepted", False)
    expect("S12 readme 非 adr 链接行不解析",
           lambda: parse_adr_readme_row(
               "| M7 | ADR-0001（**Accepted** v1.9） |") != (None, None, None), False)

    # #2035：索引行状态 cell 的粗体形态此前与裸词不等 → 该行静默退出状态比对
    bold_row = ("| [ADR-0038](./ADR-0038-x.md) | 描述 | **Accepted** | P2 | M7 "
                "| v0.2：摘要 |\n")
    expect("S12 readme 粗体状态 cell 归一同判（#2035）",
           lambda: parse_adr_readme_row(bold_row)[1] != "Accepted", False)
    expect("S12 readme 状态 cell 不可解析即报（#2035）",
           lambda: check_adr_readme_status_present("ADR-0038-x.md", None, bold_row),
           True)
    expect("S12 readme 状态 cell 可解析不报（#2035）",
           lambda: check_adr_readme_status_present("ADR-0038-x.md", "Accepted", bold_row),
           False)
    expect("S12 readme 行不在场不在此处报（归 S2）",
           lambda: check_adr_readme_status_present("ADR-0038-x.md", "Accepted"),
           False)

    # #2249：已发布版本集合 = 版本记录块 token（续行行尾的引用 token 不算发布过）
    expect("S14 record_versions 取块内全部版本 token",
           lambda: parse_adr_record_versions(record_cont)
           != {"1.0", "1.1", "1.2", "1.3"}, False)
    record_reused = (
        "- 版本记录：v1.7（初版）\n"
        "**v1.9 本版：重编（本版号 v1.8 已被并行 PR 占用）**\n"
        "- 优先级：P1\n"
    )
    expect("S14 record_versions 不含续行行尾的未发布引用 token",
           lambda: parse_adr_record_versions(record_reused) != {"1.7", "1.9"}, False)
    expect("S14 record_versions 无版本记录块返回空集",
           lambda: parse_adr_record_versions("# T\n\n正文\n") != set(), False)
    # 表格形态（ADR-0026/0027/0029/0030/0031/0032/0033 在用，列布局三种）
    record_table = (
        "# T\n\n## 修订记录\n\n"
        "| 版本 | 日期 | 变更 |\n|------|------|------|\n"
        "| v0.8 | 2026-09-15 | B3 spike 已执行 |\n"
        "| v0.9 | 2026-09-15 | 平台路由收口 |\n\n"
        "## 决策\n\n正文另一处提 v9.9，不属于修订记录\n"
    )
    expect("S14 record_versions 读修订记录表格章节",
           lambda: parse_adr_record_versions(record_table) != {"0.8", "0.9"}, False)
    expect("S14 record_versions 不越出修订记录章节",
           lambda: "9.9" in parse_adr_record_versions(record_table), False)
    # 缩进子项形态（ADR-0038/0042 在用）：子项是块内容，不是块结束；按最新在前书写
    record_nested = (
        "- 状态：**Accepted**\n"
        "- 版本记录：\n"
        "  - v1.1（2026-09-14）：P1 试点完成并回填\n"
        "  - v1.0（2026-09-14）：引入\n"
        "  - v0.1（初版）\n"
        "- 优先级：P1\n"
        "  - 已出块：v9.9\n"
    )
    expect("S14 record_versions 读缩进子项形态（ADR-0038/0042）",
           lambda: parse_adr_record_versions(record_nested)
           != {"0.1", "1.0", "1.1"}, False)
    expect("S12 record_tip 缩进子项形态取版本号最大者（最新在前）",
           lambda: parse_adr_record_tip(record_nested) != "1.1", False)
    expect("S14 record_versions 缩进子项的块仍在同级项处结束",
           lambda: "9.9" in parse_adr_record_versions(record_nested), False)
    # 缩进续行形态（ADR-0035 式：最新在后）——按位置取末项会得到 v1.0（假红），取最大才对
    record_indent_cont = (
        "- **版本记录**：\n"
        "  **v1.0（草案）**；\n"
        "  **v1.1（裁决）**；\n"
        "  **v1.2（补检测来源）**\n"
        "- **优先级**：P1\n"
        "  - 已出块：v9.9\n"
    )
    expect("S12 record_tip 缩进续行形态取最新（ADR-0035 式）",
           lambda: parse_adr_record_tip(record_indent_cont) != "1.2", False)
    expect("S14 record_versions 缩进续行的块不越界",
           lambda: "9.9" in parse_adr_record_versions(record_indent_cont), False)
    # #2304：表格按列位取值——正文列里的跨 ADR 引用不算自己的版本
    record_table_prose = (
        "# T\n\n## 修订记录\n\n"
        "| 日期 | 版本 | 内容 |\n|------|------|------|\n"
        "| 2026-08-19 | v1.1（评审修正） | 对齐 ADR-0029 v2.3.1 教训 |\n"
        "| 2026-09-01 | v1.9（P2 实施记账） | 收口 |\n\n"
        "## 决策\n"
    )
    expect("S12 record_tip 表格锚「版本」列（正文列跨 ADR 引用不参与）",
           lambda: parse_adr_record_tip(record_table_prose) != "1.9", False)
    expect("S14 record_versions 表格锚列位（不含正文列跨 ADR token）",
           lambda: "2.3" in parse_adr_record_versions(record_table_prose), False)
    # 无「版本」列的表格（ADR-0027 式）：退回 cell 行首 token
    record_table_nocol = (
        "# T\n\n## 修订记录\n\n"
        "| 日期 | 变更 |\n|------|------|\n"
        "| 2026-09-08 | v1.1（R01-F10）：leadership fail-closed |\n"
        "| 2026-09-13 | v1.7（P3-4 P4）：replay 落地 |\n\n"
        "## 决策\n"
    )
    expect("S12 record_tip 无版本列的表退回 cell 行首 token",
           lambda: parse_adr_record_tip(record_table_nocol) != "1.7", False)
    # 反向检查：#2304
    expect("S12 索引面带版本而头部无版本即报（#2304）",
           lambda: check_adr_head_version_present("0031", None, "1.5", None, None),
           True)
    expect("S12 头部有版本时不触发反向检查",
           lambda: check_adr_head_version_present("0031", "1.7", "1.7", None, None),
           False)
    expect("S12 两面都无版本不报（不约束纪律不变）",
           lambda: check_adr_head_version_present("0031", None, None, None, None),
           False)
    expect("S12 仅 DOC-MAP 带版本也报",
           lambda: check_adr_head_version_present("0032", None, None, ["0.8", "0.9"], None),
           True)

    expect("S12 docmap 行在缺版本 token 即拦（#1058）",
           lambda: not any("缺版本 token" in i for i in check_adr_surface_sync(
               "01", "Accepted", "1.2", None, "Accepted", "1.2", [], None, None)),
           False)
    expect("S12 docmap 行缺失（None）仍不约束",
           lambda: check_adr_surface_sync(
               "01", "Accepted", "1.2", None, "Accepted", "1.2", None, None, None) != [],
           False)
    expect("S12 docmap 末项一致不报",
           lambda: check_adr_surface_sync(
               "01", "Accepted", "1.2", None, "Accepted", "1.2", ["1.0", "1.2"],
               None, None) != [],
           False)

    with tempfile.TemporaryDirectory() as tmp:
        absent = os.path.join(tmp, "pr-agent.yml")
        present = os.path.join(tmp, "exists.yml")
        open(present, "w", encoding="utf-8").write("name: resurrected\n")
        expect("S4 已下线文件不在", lambda: check_pr_agent_retired(absent), False)
        expect("S4 回潮文件报红", lambda: check_pr_agent_retired(present), True)

    ok_ci = "jobs:\n  lint:\n  pr-typecheck:\n  pr-compileall:\n  pr-agent-tests:\n  pr-migrate-empty-db:\n"
    drop_ci = ok_ci.replace("  pr-typecheck:\n", "")
    wfs_ok = {"ci.yml": ok_ci}
    wfs_bad = {"ci.yml": drop_ci}
    doc_full = "required checks：lint / CodeQL / pr-typecheck / pr-compileall / pr-agent-tests / pr-migrate-empty-db"
    doc_drift = doc_full.replace("pr-typecheck", "pr-typografie")
    expect("S5 一致", lambda: check_required_checks_doc(wfs_ok, doc_full), False)
    expect("S5 CI 删 job", lambda: check_required_checks_doc(wfs_bad, doc_full), True)
    expect("S5 文档漂移", lambda: check_required_checks_doc(wfs_ok, doc_drift), True)

    good_skill = "---\nname: foo\ndescription: 触发词 d\n---\n步骤"
    bad_name = "---\nname: bar\ndescription: d\n---\nb"
    bad_desc = "---\nname: foo\ndescription: \"\"\n---\nb"
    no_fm = "直接正文没有 frontmatter"
    expect("S7 合法 skill", lambda: check_skill_frontmatter("foo", good_skill), False)
    expect("S7 name 错配目录", lambda: check_skill_frontmatter("foo", bad_name), True)
    expect("S7 description 空", lambda: check_skill_frontmatter("foo", bad_desc), True)
    expect("S7 缺 frontmatter", lambda: check_skill_frontmatter("foo", no_fm), True)

    # ── S7b 夹具（#2864：type 取值 + event 分型登记）─────────────────────
    # 夹具按登记表动态生成「全集基线」：登记表增删条目时夹具不漂移。
    _reg_base = {slug: "event" for slug in _SKILL_EVENT_TYPE_REGISTRY}
    # 过期夹具跟登记表走：复查续期后不得再写死某个日历日，否则续期当天自测假绿。
    _review_dates = [review_by for _, review_by in _SKILL_EVENT_TYPE_REGISTRY.values()]
    _expired_today = (
        datetime.date.fromisoformat(max(_review_dates)) + datetime.timedelta(days=1)
    ).isoformat()
    expect(
        "S7b 已登记 event 且在期",
        lambda: check_skill_type_registry(_reg_base, today="2026-09-20"),
        False,
    )
    expect(
        "S7b 未登记 event（自授窗口）",
        lambda: check_skill_type_registry(
            {**_reg_base, "rogue-skill": "event"}, today="2026-09-20"
        ),
        True,
    )
    expect(
        "S7b 未知 type 取值",
        lambda: check_skill_type_registry(
            {**_reg_base, "x": "monthly"}, today="2026-09-20"
        ),
        True,
    )
    expect(
        "S7b 缺省 persistent 合法",
        lambda: check_skill_type_registry(
            {**_reg_base, "x": "persistent"}, today="2026-09-20"
        ),
        False,
    )
    expect(
        "S7b 复查期已过",
        lambda: check_skill_type_registry(_reg_base, today=_expired_today),
        True,
    )
    expect(
        "S7b 登记条目失效（已改回 persistent）",
        lambda: check_skill_type_registry(
            {**{k: "persistent" for k in _reg_base}}, today="2026-09-20"
        ),
        True,
    )
    expect(
        "S7b 登记条目失效（skill 已删除）",
        lambda: check_skill_type_registry({}, today="2026-09-20"),
        True,
    )
    expect(
        "S7b 带行内注释的 type 仍识别为 event（登记在期 → 绿）",
        lambda: check_skill_type_registry(
            {
                **_reg_base,
                "agent-host-onboard": _skill_frontmatter_fields(
                    "---\nname: agent-host-onboard\ntype: event  # 低频注释\n---\n"
                )["type"],
            },
            today="2026-09-20",
        ),
        False,
    )

    # ── S5x 夹具（#2445）──────────────────────────────────────────────────
    # 判据已经改成「真实 job 的真实 step name + PR 事件可达性」，夹具因此必须
    # 是一份工作流结构，而不是把锚点串成一行的字符串。合成器按登记表生成：
    # 合入前门禁的锚点落在 `== 'pull_request'` 的 job，其余落在 `!=` 的夜间 job。
    def s5x_fixture_wf(mutate=None) -> dict:
        by_job: dict = {}
        for gate, spec in GATE_TO_CI_ANCHOR.items():
            if spec is None:
                continue
            wf, job_pin, anchor = _s5x_anchor_spec(spec)
            job = job_pin or ("pr-side" if gate in _s5x_fixture_pre_merge else "nightly-side")
            key = (wf, job)
            need_pr = gate in _s5x_fixture_pre_merge
            entry = by_job.setdefault(key, {"need_pr": need_pr, "steps": []})
            entry["need_pr"] = entry["need_pr"] or need_pr
            if anchor not in entry["steps"]:
                entry["steps"].append(anchor)
        out: dict = {}
        for (wf, job), entry in sorted(by_job.items()):
            event = "== 'pull_request'" if entry["need_pr"] else "!= 'pull_request'"
            # #2801：夹具必须带 workflow 级 on: 块（含 pull_request）——否则新判据把
            # 「无 PR 触发」判红，夹具自己就先红了。
            body = out.setdefault(
                wf, "on:\n  pull_request:\n  push:\n    branches: [main]\njobs:\n",
            )
            body += f"  {job}:\n    if: github.event_name {event}\n    steps:\n"
            for name in entry["steps"]:
                body += f"      - name: {name}\n        run: true\n"
            out[wf] = body
        return mutate(out) if mutate else out

    _s5x_fixture_pre_merge = {"ruff"}

    def s5x_gates_src(extra: str = "") -> str:
        return (
            "GATES = {\n"
            '    "ruff": (\n        "ruff check .",\n    ),\n'
            f"{extra}"
            "}\n"
            "PROFILES = {\n"
            '    "check:quick": ["ruff"],\n'
            '    "check:pr": ["ruff"],\n'
            "}\n"
        )

    src_with_gate = s5x_gates_src()
    src_mystery = s5x_gates_src('    "mystery-gate": (\n        "x",\n    ),\n')
    wf_have = s5x_fixture_wf()
    expect("S5x 配对齐（合成 job+step）", lambda: check_gate_ci_mapping(src_with_gate, wf_have), False)
    expect(
        "S5x CI 锚点 step 被删",
        lambda: check_gate_ci_mapping(
            src_with_gate, {"ci.yml": wf_have["ci.yml"].replace("      - name: Ruff\n", "")}
        ),
        True,
    )
    # 锚点词还在文件里，只是从 step name 掉进注释/run 命令体——旧的全文子串判据
    # 在这种情况下仍然绿，正是 #2445 要消灭的假绿。
    expect(
        "S5x 锚点只在注释/run 命令体",
        lambda: check_gate_ci_mapping(
            src_with_gate,
            {"ci.yml": wf_have["ci.yml"].replace(
                "      - name: Ruff\n        run: true\n",
                "      # - name: Ruff\n      - name: 装 ruff\n        run: ruff check .  # Ruff\n",
            )},
        ),
        True,
    )
    nightly_only = {
        "ci.yml": wf_have["ci.yml"].replace(
            "  pr-side:\n    if: github.event_name == 'pull_request'\n    steps:\n"
            "      - name: Ruff\n",
            "  pr-side:\n    if: github.event_name != 'pull_request'\n    steps:\n"
            "      - name: Ruff\n",
        )
    }
    expect("S5x 合入前锚点只在 PR 不可达 job",
           lambda: check_gate_ci_mapping(src_with_gate, nightly_only), True)
    # #2801：workflow 级 on: 触发块必须含 pull_request——无 if 的锚点不再恒判可达。
    expect(
        "S5x workflow 无 pull_request 触发必红",
        lambda: check_gate_ci_mapping(
            src_with_gate,
            {"ci.yml": wf_have["ci.yml"].replace(
                "on:\n  pull_request:\n  push:\n", "on:\n  push:\n")},
        ),
        True,
    )
    expect(
        "S5x 无 if 锚点 + workflow 无 PR 触发必红（#2801 原形态）",
        lambda: check_gate_ci_mapping(
            src_with_gate,
            {"ci.yml": wf_have["ci.yml"]
             .replace("on:\n  pull_request:\n  push:\n", "on:\n  push:\n")
             .replace("  pr-side:\n    if: github.event_name == 'pull_request'\n",
                      "  pr-side:\n")},
        ),
        True,
    )
    expect(
        "S5x on 块整体缺失必红",
        lambda: check_gate_ci_mapping(
            src_with_gate,
            {"ci.yml": wf_have["ci.yml"].replace(
                "on:\n  pull_request:\n  push:\n    branches: [main]\n", "")},
        ),
        True,
    )
    expect(
        "S5x flow 形态 on: [push, pull_request] 绿",
        lambda: check_gate_ci_mapping(
            src_with_gate,
            {"ci.yml": wf_have["ci.yml"].replace(
                "on:\n  pull_request:\n  push:\n    branches: [main]\n",
                "on: [push, pull_request]\n")},
        ),
        False,
    )
    expect(
        "S5x 同锚点在 PR 可达 job 则绿",
        lambda: check_gate_ci_mapping(
            src_with_gate,
            {"ci.yml": nightly_only["ci.yml"]
             + "  also-pr:\n    if: github.event_name == 'pull_request'\n    steps:\n"
               "      - name: Ruff\n        run: true\n"},
        ),
        False,
    )
    expect(
        "S5x 未登记新门禁",
        lambda: bool([i for i in check_gate_ci_mapping(src_mystery, wf_have) if "mystery" in i]),
        True,
    )
    # 合入前套件名单本身解析不出来时，可达性判据必须报红而不是静默变绿。
    expect(
        "S5x 合入前套件解析失败必红",
        lambda: check_gate_ci_mapping('    "ruff": (\n', wf_have),
        True,
    )
    expect(
        "S5x 合入前名单读到未知门禁必红",
        lambda: check_gate_ci_mapping(
            src_with_gate.replace('["ruff"]', '["ruff", "ghost-gate"]'), wf_have),
        True,
    )
    expect(
        "S5x 锚点工作流解析不出 job 必红",
        lambda: check_gate_ci_mapping(src_with_gate, {"ci.yml": "name: empty\n"}),
        True,
    )
    # 无引号标量里的「空白 + #」是 YAML 注释：锚点不得命中 step name 的行尾注释。
    expect(
        "S5x 锚点藏在 step name 行尾注释里",
        lambda: check_gate_ci_mapping(
            src_with_gate,
            {"ci.yml": wf_have["ci.yml"].replace(
                "      - name: Ruff\n", "      - name: 装依赖  # Ruff\n")},
        ),
        True,
    )
    expect(
        "S5x 被注释掉的 step 不再是锚点",
        lambda: check_gate_ci_mapping(
            src_with_gate,
            {"ci.yml": wf_have["ci.yml"].replace(
                "      - name: Ruff\n", "      # - name: Ruff\n")},
        ),
        True,
    )
    # 未登记锚点的工作流不参与「必须解析出 job」断言，避免无关 workflow 被顺带打红。
    expect(
        "S5x 无锚点的工作流不误伤",
        lambda: check_gate_ci_mapping(
            src_with_gate, {**wf_have, "nightly-ops.yml": "name: x\n"}),
        False,
    )
    # 解析器回归自证：#2445 首版正是栽在「空行被当成第 0 列顶层键」，jobs 块被
    # 空行截断后只剩一个 job。空行、第 0 列注释、job 键尾注释都不许吞掉 job。
    probe = (
        "jobs:\n"
        "\n"
        "  # 第 0 列之外的注释不改变块归属\n"
        "  nightly:\n"
        "    if: github.event_name != 'pull_request'\n"
        "    steps:\n"
        "      - name: Ruff  # 行尾注释不属于名字\n"
        "\n"
        "  pr-side:   # 尾注释也不能吃掉 job\n"
        "    steps:\n"
        "      - name: TypeScript check\n"
        "env:\n"
        "  DATABASE_URL: sqlite://ignored\n"
    )
    parsed_probe = _s5x_parse_jobs(probe)
    expect("S5x 解析器不丢 job（空行/注释）",
           lambda: sorted(parsed_probe) != ["nightly", "pr-side"], False)
    expect("S5x step name 剥掉行尾注释",
           lambda: parsed_probe["nightly"]["steps"] != ["Ruff"], False)
    expect("S5x 尾注释 job 仍带 steps",
           lambda: parsed_probe["pr-side"]["steps"] != ["TypeScript check"], False)
    expect("S5x jobs 块在第 0 列键处关闭",
           lambda: "DATABASE_URL" in parsed_probe, False)
    s5x_shapes = {
        None: True,                                        # 无 if：PR 事件也跑
        "github.event_name == 'pull_request'": True,
        'github.event_name != "pull_request"': False,     # 夜间专用
        "github.event_name == 'pull_request' || github.event_name == 'schedule'": True,
        "github.event_name == 'pull_request_target'": None,  # 兄弟事件不算数
        "github.event_name != 'workflow_dispatch'": None,    # 形态不可证明
    }
    for expr, want in s5x_shapes.items():
        expect(
            f"S5x 可达性判据形态 {expr!r}",
            lambda expr=expr, want=want: _s5x_pr_reachable(
                expr, pr_trigger=True) is not want,
            False,
        )
    # #2801：workflow 级触发是前置门——on: 不含 pull_request（或不可解析）时，
    # 无论 job 是否有 if，都只能判「不可证明可达」。
    for trigger in (False, None):
        expect(
            f"S5x workflow 触发 {trigger!r} 时任何 job 都不可证明可达",
            lambda trigger=trigger: _s5x_pr_reachable(
                None, pr_trigger=trigger) is not None,
            False,
        )

    # S12 夹具：解析器规范位/散文边界 + 五面一致性红绿
    expect(
        "S12 头部括号内版本",
        lambda: parse_adr_status_line("- 状态：**Accepted（v1.6）**")
        != ("Accepted", "1.6"),
        False,
    )
    expect(
        "S12 头部外挂括号版本",
        lambda: parse_adr_status_line("- 状态：**Accepted**（v0.7：P1 编码已合入）")[1]
        != "0.7",
        False,
    )
    expect(
        "S12 注解散文 token 不作头部版本",
        lambda: parse_adr_status_line(
            "- 状态：**Accepted**（2026-08-19 拍板；历经 v1 评审 → v2.1 → v2.5 重设计）"
        )[1]
        is not None,
        False,
    )
    adr_record = (
        "- 版本记录：v0.1 #858 / v1.0 #865 / v1.2 #877\n"
        "**v1.3 实测**\n**v1.6 本版：裁决**\n"
        "- 优先级：P1\n"
    )
    expect(
        "S12 版本记录末项",
        lambda: parse_adr_record_tip(adr_record) != "1.6",
        False,
    )
    row_ok = parse_adr_readme_row(
        "| [ADR-0034](./ADR-0034-x.md) | 标题 | Accepted | P1 | M7 | v1.6：决策 |"
    )
    expect(
        "S12 主表行解析",
        lambda: row_ok != ("ADR-0034-x.md", "Accepted", "1.6"),
        False,
    )
    expect(
        "S12 五面一致",
        lambda: check_adr_surface_sync(
            "0034", "Accepted", "1.6", "1.6", "Accepted", "1.6", ["1.6"],
            "Accepted", "1.6",
        ),
        False,
    )
    expect(
        "S12 README 状态漂移",
        lambda: check_adr_surface_sync(
            "0002", "Superseded", None, None, "Accepted", None, None, None, None
        ),
        True,
    )
    expect(
        "S12 README 版本漂移",
        lambda: check_adr_surface_sync(
            "0034", "Accepted", "1.6", "1.6", "Accepted", "1.0", None, None, None
        ),
        True,
    )
    expect(
        "S12 头部行落后版本记录",
        lambda: check_adr_surface_sync(
            "0034", "Accepted", "1.3", "1.6", "Accepted", "1.6", None, None, None
        ),
        True,
    )
    expect(
        "S12 DOC-MAP 版本漂移",
        lambda: check_adr_surface_sync(
            "0034", "Accepted", "1.6", "1.6", "Accepted", "1.6", ["1.1"], None, None
        ),
        True,
    )
    expect(
        "S12 M7 看板漂移",
        lambda: check_adr_surface_sync(
            "0034", "Accepted", "1.6", "1.6", "Accepted", "1.6", None, "Accepted", "1.0"
        ),
        True,
    )
    expect(
        "S12 头部无版本不约束派生面",
        lambda: check_adr_surface_sync(
            "0030", "Accepted", None, None, "Accepted", "1.9", ["1.9"],
            "Accepted", "1.9",
        ),
        False,
    )
    expect(
        "S12 行缺版本前缀被拦",
        lambda: check_adr_surface_sync(
            "0033", "Accepted", "1.1", None, "Accepted", None, None, None, None
        ),
        True,
    )

    # S12（#1524）：头部状态行须在场且可解析——键位粗体 / 表格形态此前静默退出校验
    assert parse_adr_status_line("- **状态**：Accepted") == (None, None)  # 根因：ADR 正则不认键位粗体
    expect("S12 规范状态行不报",
           lambda: check_adr_status_line_present(
               "0035", "- 状态：Accepted v1.2（2026-09-10 修订）"), False)
    expect("S12 键位粗体状态行取不到行 → 报",
           lambda: check_adr_status_line_present("0035", None), True)
    expect("S12 表格形态（无状态行）→ 报",
           lambda: check_adr_status_line_present("0022", None), True)
    expect("S12 状态行在场但不可解析 → 报",
           lambda: check_adr_status_line_present("0099", "- 状态说明：Accepted"), True)

    # S13（#1238 增）：执行契约版本一致性——状态行 ↔ 版本记录首项 / 附录 / DOC-MAP
    _c_head = "- **状态**：Living v1.2（唯一权威源。v1.2 变更：分层。v1.1 变更：旧）\n"
    _c_stale = "- **状态**：Living v1.1（唯一权威源。v1.2 变更：分层。v1.1 变更：旧）\n"
    assert parse_contract_status_line(_c_head)[1] == "1.2"
    assert parse_contract_change_head(_c_head) == "1.2"
    assert parse_contract_status_line(_c_stale)[1] == "1.1"  # 状态行落后
    expect("S13 好样例（状态行=版本首项=附录=DOC-MAP）",
           lambda: check_contract_version_sync("1.2", "1.2", "1.2", "1.2"), False)
    expect("S13 状态行落后版本记录首项",
           lambda: check_contract_version_sync("1.1", "1.2", "1.1", "1.1"), True)
    expect("S13 附录版本漂移",
           lambda: check_contract_version_sync("1.2", "1.2", "1.1", "1.2"), True)
    expect("S13 DOC-MAP 版本漂移",
           lambda: check_contract_version_sync("1.2", "1.2", "1.2", "1.9"), True)
    expect("S13 DOC-MAP 行缺 token 被拦",
           lambda: check_contract_version_sync("1.2", "1.2", "1.2", None), True)
    expect("S13 状态行缺 Living token 被拦",
           lambda: check_contract_version_sync(None, None, None, None), True)
    # #1238 实测踩坑：ADR-0034 文件名也含 `execution-contract.md` 子串，必须跳过 adr/ 行
    _dm = ("| **架构 ADR** | [adr/ADR-0034-multi-harness-execution-contract.md](x) | 描述 |\n"
           "| **执行契约** | [development/ai/execution-contract.md](x) | **Living v1.2**：语义面 |\n")
    expect("S13 DOC-MAP 行取执行契约行（不误取架构 ADR 行）",
           lambda: parse_docmap_contract_version(_dm) != "1.2", False)

    # S14（#2154 收口，#2249 判据放宽）：注释引用版本 ∈ 该 ADR 已发布版本集合。
    # 收集侧（collect_adr_code_refs）走真实文件系统，不在离线自测范围；
    # 这里只自证判定面与绑定语义。
    expect("S14 注释引用当前规范位版本",
           lambda: check_adr_code_refs(
               [("backend/services/x.py", 163, "0043", "1.1")],
               {"0043": {"1.0", "1.1"}}),
           False)
    expect("S14 注释引用历史已发布版本不报（#2249：ADR-0032 v0.8 现实例）",
           lambda: check_adr_code_refs(
               [("backend/services/dedup_scan.py", 888, "0032", "0.8")],
               {"0032": {"0.1", "0.8", "0.9"}}),
           False)
    expect("S14 注释引用该 ADR 从未发布的版本仍报（#2154 类漏改）",
           lambda: check_adr_code_refs(
               [("backend/services/plan_run_abort.py", 269, "0043", "1.0")],
               {"0043": {"1.1"}}),
           True)
    expect("S14 头部无规范位版本不约束（同 S12 纪律）",
           lambda: check_adr_code_refs(
               [("backend/api/routes/plans.py", 104, "0030", "1.4")], {}),
           False)
    expect("S14 只绑 ADR 号后首个版本 token（沿革叙述不误绑）",
           lambda: _ADR_CODE_REF.search("见 ADR-0043 v1.0 → v1.1 沿革").group(2)
           != "1.0",
           False)
    expect("S14 引用不带版本不产生判定",
           lambda: _ADR_CODE_REF.search("遵守 ADR-0043（Accepted）的约束")
           is not None,
           False)

    # S15（#2546）：表内 key 唯一 + path :: 定位命中恰 1；归属域字段驱动。
    _s15_good = (
        "| key | kind | 一句话 | owner_anchor | 复议触发器 |\n"
        "|---|---|---|---|---|\n"
        "| `alpha` | concept | a | `docs/design/2026-semantic-ownership.md :: ## 0. 权责边界（Ownership Authority only）` | x |\n"
        "| `beta` | concept | b | TBD → `docs/adr/ADR-0001-control-plane-and-agent-architecture.md` | y |\n"
    )
    expect(
        "S15 好样例（唯一 key + 可解析锚 + TBD 跳过）",
        lambda: check_ownership_table(
            _s15_good, lambda rel: os.path.join(ROOT, rel)
        ),
        False,
    )
    _s15_dup = (
        "| key | kind | 一句话 | owner_anchor | 复议触发器 |\n"
        "|---|---|---|---|---|\n"
        "| `alpha` | concept | a | `docs/design/2026-semantic-ownership.md :: ## 0. 权责边界（Ownership Authority only）` | x |\n"
        "| `alpha` | concept | a2 | `docs/design/2026-semantic-ownership.md :: ## 0. 权责边界（Ownership Authority only）` | x |\n"
    )
    expect(
        "S15 重复 key 判红",
        lambda: check_ownership_table(
            _s15_dup, lambda rel: os.path.join(ROOT, rel)
        ),
        True,
    )
    _s15_miss = (
        "| key | kind | 一句话 | owner_anchor | 复议触发器 |\n"
        "|---|---|---|---|---|\n"
        "| `alpha` | concept | a | `docs/design/no-such-file.md :: ### ghost` | x |\n"
    )
    expect(
        "S15 锚文件不存在判红",
        lambda: check_ownership_table(
            _s15_miss, lambda rel: os.path.join(ROOT, rel)
        ),
        True,
    )
    _s15_zero_hit = (
        "| key | kind | 一句话 | owner_anchor | 复议触发器 |\n"
        "|---|---|---|---|---|\n"
        "| `alpha` | concept | a | `docs/design/2026-semantic-ownership.md :: ### 绝不存在的锚点XYZ` | x |\n"
    )
    expect(
        "S15 锚命中 0 判红",
        lambda: check_ownership_table(
            _s15_zero_hit, lambda rel: os.path.join(ROOT, rel)
        ),
        True,
    )
    expect(
        "S15 归属域 key 在表内为绿",
        lambda: check_ownership_domain_fields(
            {"ADR-0033-x.md": "- 归属域：semantic-ownership alpha\n"},
            {"alpha", "beta"},
        ),
        False,
    )
    expect(
        "S15 归属域 key 不在表内判红",
        lambda: check_ownership_domain_fields(
            {"ADR-0033-x.md": "- 归属域：semantic-ownership missing-key\n"},
            {"alpha"},
        ),
        True,
    )

    # S15④/⑤/⑦（#3014 案 1A / 2A）
    _hdr = "| key | kind | 一句话 | owner_anchor | 复议触发器 |\n|---|---|---|---|---|\n"
    _adr_anchor = (
        "`docs/adr/ADR-0001-control-plane-and-agent-architecture.md :: ## 决策`"
    )
    expect(
        "S15⑤ ADR 型锚指向 Accepted 为绿",
        lambda: check_ownership_table(
            _hdr + f"| `alpha` | concept | a | {_adr_anchor} | x |\n",
            lambda rel: os.path.join(ROOT, rel),
        ),
        False,
    )
    expect(
        "S15④ 复议触发器为空判红",
        lambda: check_ownership_table(
            _hdr + f"| `alpha` | concept | a | {_adr_anchor} |  |\n",
            lambda rel: os.path.join(ROOT, rel),
        ),
        True,
    )
    expect(
        "S15⑤ 锚目标非 Accepted（ADR-0039 Proposed）判红",
        lambda: check_ownership_table(
            _hdr
            + "| `alpha` | concept | a | "
              "`docs/adr/ADR-0039-script-version-immutability-narrowing.md :: 本 ADR 裁决通过`"
              " | x |\n",
            lambda rel: os.path.join(ROOT, rel),
        ),
        True,
    )
    expect(
        "S15⑦ 新建 ADR 已写归属域为绿",
        lambda: check_ownership_field_on_new_adrs({
            "ADR-9001-x.md": "- 日期：2099-01-01\n- 归属域：n/a（纯前端文案）\n",
        }),
        False,
    )
    expect(
        "S15⑦ 新建 ADR 缺归属域判红",
        lambda: check_ownership_field_on_new_adrs({
            "ADR-9001-x.md": "- 日期：2099-01-01\n- 状态：Proposed\n",
        }),
        True,
    )
    expect(
        "S15⑦ cutoff 前存量 ADR 不追溯为绿",
        lambda: check_ownership_field_on_new_adrs({
            "ADR-0020-plan-step.md": "- 日期：2026-06-12\n- 状态：Accepted\n",
        }),
        False,
    )
    # S15⑦/③ diff 通道（#3093② / #3204）：纯函数面——git 事实由采集器注入。
    expect(
        "S15⑦ base-diff 新增 ADR 缺归属域判红（不读自填日期）",
        lambda: check_ownership_field_on_added_adrs(
            ["docs/adr/ADR-9002-x.md"],
            {"ADR-9002-x.md": "- 日期：2020-01-01\n- 状态：Proposed\n"},
        ),
        True,
    )
    expect(
        "S15⑦ base-diff 新增 ADR 带归属域为绿",
        lambda: check_ownership_field_on_added_adrs(
            ["docs/adr/ADR-9002-x.md"],
            {"ADR-9002-x.md": "- 状态：Proposed\n- 归属域：n/a（示例）\n"},
        ),
        False,
    )
    expect(
        "S15⑦ base 不可得（None）不判红——射程由 NOTE 承担",
        lambda: check_ownership_field_on_added_adrs(None, {}),
        False,
    )
    expect(
        "S15③ 版本 bump × 带归属域 × 归属表未动判红",
        lambda: check_ownership_table_touched_on_version_bump(
            {"ADR-9003-x.md": ("v1.0", "v1.1")}, {"ADR-9003-x.md": True}, False
        ),
        True,
    )
    expect(
        "S15③ 版本 bump × 同 PR 改归属表为绿",
        lambda: check_ownership_table_touched_on_version_bump(
            {"ADR-9003-x.md": ("v1.0", "v1.1")}, {"ADR-9003-x.md": True}, True
        ),
        False,
    )
    expect(
        "S15③ 不带归属域的 bump 不触发（字段在场归 S15⑦ 管）",
        lambda: check_ownership_table_touched_on_version_bump(
            {"ADR-9004-x.md": ("v1.0", "v1.1")}, {"ADR-9004-x.md": False}, False
        ),
        False,
    )

    if failures:
        for f in failures:
            print(f"[SELFTEST-FAIL] {f}", file=sys.stderr)
        print(f"\n自测失败 {len(failures)} 项——检查器自身不可信，禁止用于拦截", file=sys.stderr)
        return 1
    print("[OK] self-test 通过：规则各含红/绿样例双向验证（含 S15）")
    return 0


def main() -> int:
    if "--self-test" in sys.argv:
        return run_self_test()
    base: str | None = None
    argv = sys.argv[1:]
    for i, arg in enumerate(argv):
        if arg == "--base" and i + 1 < len(argv):
            base = argv[i + 1]
    return run_check(base)


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""仓库文档逻辑分层检索引擎（零外部依赖，纯 stdlib）。

在不强行物理搬迁文档的前提下，为仓库全部 Markdown 文档建立 L1–L4 逻辑权威视图与
增量缓存索引（缓存落于用户独占目录 `$XDG_CACHE_HOME/stp-doc-search` 或
`~/.cache/stp-doc-search`，目录 0700 / 文件 0600，不污染工作树）：

  L1 现行权威  AGENTS.md / Accepted·Proposed ADR / design 现行正本 / development /
               operations 常驻手册 / prd / acceptance / .claude/skills
  L2 变更追溯  docs/notes/{bug-fix,feature,architecture,process,testing,simplification}
               与 docs/operations/incident-* 现场事故复盘
  L3 历史快照  docs/reviews/** 与 docs/design/ 中明示为「设计草案」的未定稿设计
  L4 归档取代  docs/archive/** / docs/notes/archived/** / Superseded·Deprecated ADR /
               已过期运维手册 / 带 Superseded-By 或 Status: rejected 的文档

用法示例:
    python tools/dev/doc_search.py "设备归还 欠账" --mode current
    python tools/dev/doc_search.py "锁序" --mode trace --class architecture
    python tools/dev/doc_search.py --issue 4280
    python tools/dev/doc_search.py --file backend/services/device_return.py
    python tools/dev/doc_search.py "B15" --mode review
    python tools/dev/doc_search.py --audit
    python tools/dev/doc_search.py --self-test
"""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
CACHE_SCHEMA_VERSION = "4"

TIER_ORDER = {"L1": 0, "L2": 1, "L3": 2, "L4": 3}
TIER_LABELS = {
    "L1": "L1 现行权威",
    "L2": "L2 变更与事故追溯（历史背景；引用实现细节前须对照当前代码核验）",
    "L3": "L3 历史代码快照、评审与未定稿设计草案（仅代表当时基线或草案，不得替代现行权威）",
    "L4": "L4 归档与已取代（仅考古参考，不作现行实现依据）",
}

MODE_TIERS = {
    "current": ("L1",),
    "trace": ("L2",),
    "review": ("L3",),
    "all": ("L1", "L2", "L3"),
}

NOTE_CLASSES = {
    "bug-fix",
    "feature",
    "architecture",
    "process",
    "testing",
    "simplification",
}

_DATE_IN_NAME_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})")
_LAST_UPDATED_RE = re.compile(r"最后更新[：:]\s*\*{0,2}(20\d{2}-\d{2}-\d{2})")
_HEADER_DATE_RE = re.compile(r"^-\s*日期[：:]\s*(20\d{2}-\d{2}-\d{2})", re.M)
_ADR_STATUS_RE = re.compile(
    r"^-\s*状态[：:]\s*\*{0,2}(Proposed|Accepted|Superseded|Deprecated)\*{0,2}(.*)$",
    re.M,
)
_VERSION_RE = re.compile(r"v(\d+\.\d+)")
_NOTE_STATUS_RE = re.compile(r"^Status:\s*(.+)$", re.M)
_NOTE_CLASS_RE = re.compile(r"^Class:\s*(\S+)", re.M)
_SUPERSEDED_BY_RE = re.compile(r"^(?:Superseded-By|被取代|取代为)[：:]\s*(.+)$", re.M)
_ADR_SUPERSEDED_INLINE_RE = re.compile(
    r"(?:Superseded\*{0,2}\s+by\s+\[?(ADR-\d{4}(?:-[A-Z])?)\]?"
    r"|(?:由|被)\s*\[?(ADR-\d{4}(?:-[A-Z])?)\]?[^\n]{0,20}?(?:取代|接管|替代))",
    re.I,
)
_DESIGN_STATUS_LINE_RE = re.compile(
    r"^(?:[-*>]\s*)*\*{0,2}(?:状态|Status)\*{0,2}[：:]\s*(.+)$",
    re.M | re.I,
)
_EXPIRED_BLOCKQUOTE_RE = re.compile(r"^>\s*\*{0,2}已过期\b", re.M)
_EXPIRED_REPLACEMENT_RE = re.compile(r"改按\s*`?([^`\n。；，,（(]+)`?")
_STALE_PHRASE_RE = re.compile(
    r"(已过期|已由[^\n]{0,30}取代|已被[^\n]{0,30}取代|历史记录)"
)
_KEYWORDS_RE = re.compile(r"^检索词[：:]\s*(.+)$", re.M)
_ISSUE_RE = re.compile(r"(?<![A-Za-z0-9_])#(\d{2,5})\b")
_ISSUE_URL_RE = re.compile(r"/issues/(\d{2,5})(?=[#/?\s)\]>.,]|$)")
_NOTE_NAME_ISSUE_RE = re.compile(r"-(\d{3,5})\.md$")
_CODE_PATH_RE = re.compile(
    r"`((?:backend|frontend|tools|tests|scripts|deploy|\.github|\.claude)/[A-Za-z0-9_./-]+)`"
)
_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.S)
_FM_FIELD_RE = re.compile(r"^([\w-]+):\s*(.*)$", re.M)
_HEADING_TITLE_RE = re.compile(r"^#\s+(.+)$", re.M)
_COMMIT_SHA_RE = re.compile(r"\b(?:基线|baseline|HEAD)[：:\s`]*([0-9a-f]{7,40})\b", re.I)


@dataclass
class DocRecord:
    path: str
    tier: str
    doc_type: str
    title: str
    date: str
    status: str
    raw_status: str
    version: str
    note_class: str
    superseded_by: str
    issues: list[str]
    keywords: str
    mentioned_paths: list[str]
    summary: str
    baseline_sha: str
    mtime_ns: int
    size: int


def _normalize_note_status(raw: str, date: str) -> str:
    val = raw.strip()
    if not val:
        return "legacy" if (date and date < "2026-09-05") else "missing"
    low = val.lower()
    if low.startswith("implemented") or low.startswith("resolved"):
        return "implemented"
    if low.startswith("proposed"):
        return "proposed"
    if low.startswith("rejected"):
        return "rejected"
    if low.startswith("preview"):
        return "preview"
    if low.startswith("accepted"):
        return "accepted"
    if low.startswith("in progress"):
        return "in-progress"
    return low.split()[0]


def _extract_frontmatter(text: str) -> dict[str, str]:
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}
    fields: dict[str, str] = {}
    for fm in _FM_FIELD_RE.finditer(m.group(1)):
        val = fm.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        fields[fm.group(1)] = val
    return fields


def _extract_section_summary(text: str, section_pattern: str) -> str:
    m = re.search(section_pattern, text, re.M)
    if not m:
        return ""
    body = text[m.end():]
    lines: list[str] = []
    in_fence = False
    for raw in body.splitlines():
        s = raw.strip()
        if s.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if s.startswith("## "):
            break
        if not s or s.startswith(">") or s.startswith("|") or s.startswith("---"):
            if lines:
                break
            continue
        lines.append(s.lstrip("-*# ").strip())
        if sum(len(x) for x in lines) >= 180:
            break
    joined = " ".join(lines)
    return joined[:180].rstrip() + ("…" if len(joined) > 180 else "")


_META_LINE_PREFIXES = (
    "#",
    "---",
    "|",
    "Status:",
    "Class:",
    "Superseded-By:",
    "检索词",
    "- 状态",
    "- 优先级",
    "- 目标里程碑",
    "- 日期",
    "- 决策者",
    "- 标签",
    "- 归属域",
    "- 版本记录",
    "- 关联",
    "- 触发",
    "- 修订",
    "- **状态**",
    "- **日期**",
)


def _extract_first_paragraph(text: str) -> str:
    body = _FRONTMATTER_RE.sub("", text)
    lines: list[str] = []
    in_fence = False
    for raw in body.splitlines():
        s = raw.strip()
        if s.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not s or s.startswith(_META_LINE_PREFIXES):
            if lines:
                break
            continue
        cleaned = s.lstrip("> -*").strip()
        if cleaned:
            lines.append(cleaned)
        if sum(len(x) for x in lines) >= 180:
            break
    joined = " ".join(lines)
    return joined[:180].rstrip() + ("…" if len(joined) > 180 else "")


def _extract_date(rel_path: str, text: str) -> str:
    m = _LAST_UPDATED_RE.search(text[:800])
    if m:
        return m.group(1)
    m = _DATE_IN_NAME_RE.search(os.path.basename(rel_path))
    if m:
        return m.group(1)
    m = _HEADER_DATE_RE.search(text[:1200])
    if m:
        return m.group(1)
    return ""


def _parse_design_status(head: str) -> tuple[str, str, str]:
    """解析 docs/design/ 头部显式状态，返回 (normalized_status, raw_status, tier)。

    优先按状态行主词（括号/破折号说明之前）判断，避免括号内引用
    `ADR-xxxx Accepted` 等备注覆盖文档本身的 `Living` 状态。
    """
    m = _DESIGN_STATUS_LINE_RE.search(head)
    if not m:
        return "", "", "L1"
    raw = m.group(1).strip()
    plain = raw.replace("**", "").strip()
    low = plain.lower()
    lead = re.split(r"[（(—\-：:]", plain, maxsplit=1)[0].strip()
    lead_low = lead.lower()

    if (
        "superseded" in low
        or "已取代" in plain
        or "历史记录" in lead
        or re.search(r"已(?:由|被)[^\n]{0,30}取代", plain)
    ):
        return "superseded", raw, "L4"
    if "deprecated" in lead_low or "已废弃" in lead:
        return "deprecated", raw, "L4"
    if "living draft" in lead_low:
        return "living-draft", raw, "L1"
    if lead_low.startswith("living"):
        return "Living", raw, "L1"

    is_settled = any(
        k in lead or k in lead_low
        for k in ("living", "accepted", "已实施", "实现完成", "已落地", "产品终版", "已裁决")
    )
    if "设计草案" in lead or ((re.search(r"\bdraft\b", lead_low) or "草案" in lead) and not is_settled):
        return "draft", raw, "L3"
    if lead_low.startswith("accepted") or "accepted" in lead_low:
        return "Accepted", raw, "L1"
    if any(k in lead for k in ("已实施", "实现完成", "已落地", "产品终版")):
        return "implemented", raw, "L1"
    if "已裁决" in lead:
        return "decided", raw, "L1"
    if "living" in low:
        return "Living", raw, "L1"
    return "", raw, "L1"


def _doc_preamble(text: str) -> str:
    """返回首个二级标题（## ）之前的文档导语与头部元数据区（封顶 2000 字符）。"""
    m = re.search(r"(?m)^##\s+", text)
    cut = m.start() if m else len(text)
    return text[: min(cut, 2000)]


def _extract_superseded_target(head: str) -> str:
    m_in = _ADR_SUPERSEDED_INLINE_RE.search(head)
    if not m_in:
        return ""
    target = m_in.group(1) or m_in.group(2) or ""
    return target.upper()


def _extract_issues(text: str, rel_path: str = "") -> list[str]:
    nums = set(_ISSUE_RE.findall(text)) | set(_ISSUE_URL_RE.findall(text))
    if rel_path.startswith("docs/notes/"):
        m_name = _NOTE_NAME_ISSUE_RE.search(os.path.basename(rel_path))
        if m_name:
            cand = int(m_name.group(1))
            if not (2020 <= cand <= 2039):
                nums.add(m_name.group(1))
    return sorted(nums, key=int)


def parse_document(rel_path: str, text: str, mtime_ns: int = 0, size: int = 0) -> DocRecord:
    """解析单个 Markdown 文档的逻辑分层与元数据（纯函数，可离线单测）。"""
    rel = rel_path.replace(os.sep, "/")
    name = os.path.basename(rel)
    head = text[:2000]

    fm = _extract_frontmatter(text)
    m_title = _HEADING_TITLE_RE.search(text)
    title = m_title.group(1).strip() if m_title else (fm.get("name") or name)
    date = _extract_date(rel, text)

    status = ""
    raw_status = ""
    version = ""
    note_class = ""
    superseded_by = ""
    doc_type = "doc"
    tier = "L1"

    m_sup = _SUPERSEDED_BY_RE.search(head)
    if m_sup:
        superseded_by = m_sup.group(1).strip()

    if rel.startswith("docs/archive/"):
        doc_type = "archive"
        tier = "L4"
    elif rel.startswith("docs/notes/archived/"):
        doc_type = "note"
        tier = "L4"
        status = "archived"
    elif rel.startswith("docs/notes/"):
        doc_type = "note"
        parts = rel.split("/")
        if len(parts) >= 4 and parts[2] in NOTE_CLASSES:
            note_class = parts[2]
        elif m_cls := _NOTE_CLASS_RE.search(head):
            note_class = m_cls.group(1).strip()
        if name == "README.md":
            tier = "L1"
            doc_type = "governance"
        else:
            m_st = _NOTE_STATUS_RE.search(head)
            raw_status = m_st.group(1).strip() if m_st else ""
            status = _normalize_note_status(raw_status, date)
            tier = "L4" if (status == "rejected" or superseded_by) else "L2"
    elif rel.startswith("docs/reviews/"):
        doc_type = "review"
        tier = "L4" if superseded_by else "L3"
    elif rel.startswith("docs/adr/"):
        doc_type = "adr"
        if name == "README.md":
            doc_type = "governance"
            tier = "L1"
        else:
            m_adr = _ADR_STATUS_RE.search(head)
            if m_adr:
                status = m_adr.group(1)
                raw_status = m_adr.group(1) + m_adr.group(2).strip()
                tail = m_adr.group(2)
                m_ver = re.match(r"^\s*[（(]?\s*v(\d+\.\d+)", tail)
                if m_ver:
                    version = f"v{m_ver.group(1)}"
                if not superseded_by and status in ("Superseded", "Deprecated"):
                    superseded_by = _extract_superseded_target(head)
            tier = "L4" if (status in ("Superseded", "Deprecated") or superseded_by) else "L1"
    elif rel.startswith("docs/operations/"):
        if name.startswith("incident-"):
            doc_type = "incident"
            tier = "L4" if superseded_by else "L2"
        else:
            doc_type = "operation"
            preamble = _doc_preamble(text)
            if _EXPIRED_BLOCKQUOTE_RE.search(preamble):
                status = "expired"
                if not superseded_by:
                    m_rep = _EXPIRED_REPLACEMENT_RE.search(preamble)
                    if m_rep:
                        superseded_by = m_rep.group(1).strip()
                tier = "L4"
            else:
                tier = "L4" if superseded_by else "L1"
    elif rel.startswith("docs/design/"):
        doc_type = "design"
        d_status, d_raw, d_tier = _parse_design_status(head)
        status = d_status
        raw_status = d_raw
        if not superseded_by and d_status in ("superseded", "deprecated"):
            superseded_by = _extract_superseded_target(d_raw) or _extract_superseded_target(head)
        tier = "L4" if superseded_by else d_tier
    elif rel.startswith("docs/development/"):
        doc_type = "development"
        tier = "L4" if superseded_by else "L1"
    elif rel.startswith("docs/prd/"):
        doc_type = "prd"
        tier = "L1"
    elif rel.startswith("docs/acceptance/"):
        doc_type = "acceptance"
        tier = "L1"
    elif rel.startswith(".claude/skills/"):
        doc_type = "skill"
        tier = "L1"
        if fm.get("name"):
            title = f"skill:{fm['name']} — {title}" if title != fm["name"] else f"skill:{fm['name']}"
    elif name == "AGENTS.md" or rel in ("docs/DOC-MAP.md", "docs/README.md", "docs/DOC-RETIREMENT.md"):
        doc_type = "governance"
        tier = "L1"
    else:
        doc_type = "doc"
        tier = "L4" if superseded_by else "L1"

    issues = _extract_issues(rel + "\n" + text, rel_path=rel)
    m_kw = _KEYWORDS_RE.search(head)
    keywords = m_kw.group(1).strip() if m_kw else ""
    mentioned_paths = sorted(set(_CODE_PATH_RE.findall(text)))

    if doc_type == "skill" and fm.get("description"):
        summary = fm["description"][:180]
    elif doc_type == "note":
        summary = _extract_section_summary(text, r"^##\s+Decision\b[^\n]*") or _extract_first_paragraph(text)
    elif doc_type == "adr":
        summary = _extract_section_summary(text, r"^##\s+(?:\d+[.、\s]+)?决策[^\n]*") or _extract_first_paragraph(text)
    else:
        summary = _extract_first_paragraph(text)

    m_sha = _COMMIT_SHA_RE.search(head)
    baseline_sha = m_sha.group(1) if m_sha else ""

    return DocRecord(
        path=rel,
        tier=tier,
        doc_type=doc_type,
        title=title,
        date=date,
        status=status,
        raw_status=raw_status,
        version=version,
        note_class=note_class,
        superseded_by=superseded_by,
        issues=issues,
        keywords=keywords,
        mentioned_paths=mentioned_paths,
        summary=summary,
        baseline_sha=baseline_sha,
        mtime_ns=mtime_ns,
        size=size,
    )


def discover_doc_paths(root: Path = ROOT) -> list[Path]:
    """发现仓库内全部应纳入逻辑索引的 Markdown 文档（跳过 symlink 重复壳与依赖目录）。"""
    paths: list[Path] = []
    # 1. 根与子目录 AGENTS.md（CLAUDE.md 是 symlink 薄壳，避免重复索引）
    for rel in ("AGENTS.md", "backend/agent/AGENTS.md", "backend/agent/aee/AGENTS.md"):
        p = root / rel
        if p.is_file() and not p.is_symlink():
            paths.append(p)
    # 2. .claude/skills/*/SKILL.md
    skills_dir = root / ".claude" / "skills"
    if skills_dir.is_dir():
        for entry in sorted(skills_dir.iterdir()):
            sk = entry / "SKILL.md"
            if sk.is_file() and not sk.is_symlink():
                paths.append(sk)
    # 3. docs/**/*.md
    docs_dir = root / "docs"
    if docs_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(docs_dir):
            dirnames[:] = sorted(
                d for d in dirnames if d not in (".git", "node_modules", "__pycache__")
            )
            for fn in sorted(filenames):
                if not fn.endswith(".md"):
                    continue
                fp = Path(dirpath) / fn
                if not fp.is_symlink():
                    paths.append(fp)
    return sorted(set(paths))


def _private_cache_dir() -> Path | None:
    """返回当前用户独占的缓存目录（0700），防共享 /tmp 泄露未提交文档正文。"""
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    candidates: list[Path] = []
    if xdg:
        candidates.append(Path(xdg) / "stp-doc-search")
    try:
        candidates.append(Path.home() / ".cache" / "stp-doc-search")
    except RuntimeError:
        pass
    uid = os.getuid() if hasattr(os, "getuid") else 0
    candidates.append(Path(tempfile.gettempdir()) / f"stp-doc-search-{uid}")

    for base in candidates:
        try:
            if base.is_symlink():
                continue
            base.mkdir(parents=True, exist_ok=True, mode=0o700)
            st = base.lstat()
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                continue
            os.chmod(base, 0o700)
            return base
        except OSError:
            continue
    return None


def _cache_db_path(root: Path) -> Path | None:
    cache_dir = _private_cache_dir()
    if cache_dir is None:
        return None
    digest = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:12]
    return cache_dir / f"index-{digest}-v{CACHE_SCHEMA_VERSION}.sqlite"


def _ensure_private_file(path: Path) -> bool:
    """以 0600 独占权限预创建并校验缓存文件，拒绝 symlink 或异属主文件。"""
    try:
        if path.is_symlink():
            return False
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(path), flags, 0o600)
        os.close(fd)
        st = path.lstat()
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return False
        os.chmod(path, 0o600)
        return True
    except OSError:
        return False


def _init_cache_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS docs (
            path TEXT PRIMARY KEY,
            mtime_ns INTEGER NOT NULL,
            size INTEGER NOT NULL,
            meta_json TEXT NOT NULL,
            body TEXT NOT NULL
        )
        """
    )


def load_index(
    root: Path = ROOT, use_cache: bool = True
) -> list[tuple[DocRecord, str]]:
    """按 (mtime_ns, size) 增量加载文档元数据与正文；不向仓库内写任何文件。"""
    files = discover_doc_paths(root)
    rel_map: dict[str, tuple[Path, int, int]] = {}
    for fp in files:
        try:
            st = fp.stat()
        except OSError:
            continue
        rel = fp.relative_to(root).as_posix()
        rel_map[rel] = (fp, st.st_mtime_ns, st.st_size)

    if not use_cache:
        results: list[tuple[DocRecord, str]] = []
        for rel, (fp, mtime_ns, size) in sorted(rel_map.items()):
            text = fp.read_text(encoding="utf-8", errors="ignore")
            results.append((parse_document(rel, text, mtime_ns, size), text))
        return results

    db_path = _cache_db_path(root)
    if db_path is None or not _ensure_private_file(db_path):
        return load_index(root=root, use_cache=False)
    results = []
    try:
        with closing(sqlite3.connect(str(db_path), timeout=5.0)) as conn:
            _init_cache_db(conn)
            cached: dict[str, tuple[int, int, str, str]] = {
                row[0]: (row[1], row[2], row[3], row[4])
                for row in conn.execute("SELECT path, mtime_ns, size, meta_json, body FROM docs")
            }
            to_upsert: list[tuple[str, int, int, str, str]] = []
            for rel, (fp, mtime_ns, size) in sorted(rel_map.items()):
                hit = cached.get(rel)
                if hit and hit[0] == mtime_ns and hit[1] == size:
                    rec = DocRecord(**json.loads(hit[2]))
                    results.append((rec, hit[3]))
                else:
                    text = fp.read_text(encoding="utf-8", errors="ignore")
                    rec = parse_document(rel, text, mtime_ns, size)
                    to_upsert.append(
                        (rel, mtime_ns, size, json.dumps(asdict(rec), ensure_ascii=False), text)
                    )
                    results.append((rec, text))
            stale = [p for p in cached if p not in rel_map]
            if to_upsert or stale:
                with conn:
                    if stale:
                        conn.executemany("DELETE FROM docs WHERE path = ?", [(p,) for p in stale])
                    if to_upsert:
                        conn.executemany(
                            "INSERT OR REPLACE INTO docs(path, mtime_ns, size, meta_json, body) "
                            "VALUES (?, ?, ?, ?, ?)",
                            to_upsert,
                        )
        return results
    except (sqlite3.Error, json.JSONDecodeError, TypeError, KeyError, OSError):
        # 缓存损坏或格式异常时透明降级为纯内存扫描，不阻塞检索
        return load_index(root=root, use_cache=False)


def _find_best_snippet(text: str, terms: list[str]) -> str:
    if not terms:
        return ""
    low_terms = [t.lower() for t in terms]
    best_line = ""
    best_hits = 0
    best_lineno = 0
    for lineno, raw in enumerate(text.splitlines(), 1):
        s = raw.strip()
        if not s:
            continue
        low = s.lower()
        hits = sum(1 for t in low_terms if t in low)
        if hits > best_hits:
            best_hits = hits
            best_line = s
            best_lineno = lineno
            if hits == len(low_terms):
                break
    if not best_line:
        return ""
    clipped = best_line[:160] + ("…" if len(best_line) > 160 else "")
    return f"L{best_lineno}: {clipped}"


@dataclass
class SearchHit:
    record: DocRecord
    score: float
    snippet: str


def search_docs(
    index: list[tuple[DocRecord, str]],
    query: str = "",
    *,
    mode: str = "all",
    note_class: str = "",
    issue: str = "",
    file_filter: str = "",
    since: str = "",
    status_filter: str = "",
    include_archived: bool = False,
    limit: int = 12,
) -> list[SearchHit]:
    """按权威层级、元数据过滤与多词加权打分检索文档（纯函数）。"""
    if limit <= 0:
        return []
    allowed_tiers = set(MODE_TIERS[mode])
    if include_archived:
        allowed_tiers.add("L4")

    terms = [t for t in re.split(r"\s+", query.strip()) if t]
    issue_num = issue.lstrip("#").strip() if issue else ""
    file_norm = file_filter.replace("\\", "/").lstrip("./").lower() if file_filter else ""
    status_norm = status_filter.strip().lower() if status_filter else ""

    hits: list[SearchHit] = []
    for rec, body in index:
        if rec.tier not in allowed_tiers:
            continue
        if note_class and rec.note_class != note_class:
            continue
        if since and (not rec.date or rec.date < since):
            continue
        if status_norm and rec.status.lower() != status_norm:
            continue
        if issue_num and issue_num not in rec.issues:
            continue
        if file_norm:
            matched_file = any(file_norm in mp.lower() for mp in rec.mentioned_paths) or (
                file_norm in body.lower()
            )
            if not matched_file:
                continue

        if not terms:
            score = 10.0
            snippet = ""
        else:
            path_l = rec.path.lower()
            title_l = rec.title.lower()
            kw_l = rec.keywords.lower()
            sum_l = rec.summary.lower()
            body_l = body.lower()

            score = 0.0
            all_matched = True
            for t in terms:
                tl = t.lower()
                term_score = 0.0
                if tl in path_l:
                    term_score += 8.0
                if tl in title_l:
                    term_score += 7.0
                if tl in kw_l:
                    term_score += 7.0
                if tl in sum_l:
                    term_score += 3.5
                if tl in body_l:
                    # 封顶正文频次加分，避免超长文档靠字数刷榜
                    term_score += min(body_l.count(tl), 5) * 1.0
                if term_score == 0.0:
                    all_matched = False
                    break
                score += term_score
            if not all_matched:
                continue
            snippet = _find_best_snippet(body, terms)

        # 微弱日期新鲜度倾向，使同分条目以最新在前
        date_bonus = 0.5 if rec.date >= "2026-10-01" else (0.2 if rec.date >= "2026-08-01" else 0.0)
        hits.append(SearchHit(record=rec, score=score + date_bonus, snippet=snippet))

    if mode in ("trace", "review") and not terms:
        hits.sort(
            key=lambda h: (
                TIER_ORDER[h.record.tier],
                -(int(h.record.date.replace("-", "")) if h.record.date else 0),
                h.record.path,
            )
        )
        return hits[:limit]

    hits.sort(
        key=lambda h: (
            TIER_ORDER[h.record.tier],
            -h.score,
            -(int(h.record.date.replace("-", "")) if h.record.date else 0),
            h.record.path,
        )
    )
    if mode != "all" or len(hits) <= limit:
        return hits[:limit]

    # all 模式多层级命中且总数超过 limit 时，按层级做均衡配额：
    # 防止 L1 把限额全部吃光、把 L2 追溯笔记或精确命中的 L4 已取代 ADR 挤出视野。
    by_tier: dict[str, list[SearchHit]] = {}
    for h in hits:
        by_tier.setdefault(h.record.tier, []).append(h)

    selected: list[SearchHit] = []
    cursors = {t: 0 for t in by_tier}
    ordered_tiers = [t for t in ("L1", "L2", "L3", "L4") if t in by_tier]
    # L1 每轮取 2 条，其余层级每轮取 1 条，直至填满 limit
    while len(selected) < limit:
        progressed = False
        for t in ordered_tiers:
            take = 2 if t == "L1" else 1
            for _ in range(take):
                if len(selected) >= limit:
                    break
                idx = cursors[t]
                if idx < len(by_tier[t]):
                    selected.append(by_tier[t][idx])
                    cursors[t] = idx + 1
                    progressed = True
        if not progressed:
            break
    selected.sort(
        key=lambda h: (
            TIER_ORDER[h.record.tier],
            -h.score,
            -(int(h.record.date.replace("-", "")) if h.record.date else 0),
            h.record.path,
        )
    )
    return selected


def format_hits(hits: list[SearchHit], mode: str, query: str) -> str:
    if not hits:
        hint = (
            "提示：当前模式为 current（仅 L1 现行权威），如需追溯历史 bugfix/评审请加 `--mode trace` / `--mode review` / `--mode all`。"
            if mode == "current"
            else "提示：可尝试精简关键词，或加 `--include-archived` 包含 L4 归档与已取代文档。"
        )
        return f"未找到匹配文档（mode={mode}, query={query!r}）。\n{hint}"

    out: list[str] = []
    last_tier = ""
    for hit in hits:
        rec = hit.record
        if rec.tier != last_tier:
            if out:
                out.append("")
            out.append(f"=== {TIER_LABELS[rec.tier]} ===")
            last_tier = rec.tier
        meta_parts = [p for p in (rec.doc_type, rec.note_class, rec.version, rec.status, rec.date) if p]
        if rec.baseline_sha:
            meta_parts.append(f"基线:{rec.baseline_sha[:9]}")
        meta_str = " | ".join(meta_parts)
        out.append(f"- {rec.path}  [{meta_str}]")
        out.append(f"  标题: {rec.title}")
        if rec.superseded_by:
            out.append(f"  ⚠ 已取代 → {rec.superseded_by}")
        if rec.summary:
            out.append(f"  摘要: {rec.summary}")
        if hit.snippet:
            out.append(f"  命中: {hit.snippet}")
    return "\n".join(out)


def build_audit_report(index: list[tuple[DocRecord, str]], root: Path = ROOT) -> str:
    tier_counts = {k: 0 for k in ("L1", "L2", "L3", "L4")}
    note_statuses: dict[str, int] = {}
    proposed_notes: list[str] = []
    preview_notes: list[str] = []
    suspect_l1: list[tuple[str, str]] = []

    for rec, body in index:
        tier_counts[rec.tier] += 1
        if rec.tier == "L1" and rec.doc_type in ("design", "operation", "development", "prd", "acceptance"):
            m_stale = _STALE_PHRASE_RE.search(_doc_preamble(body))
            if m_stale:
                suspect_l1.append((rec.path, m_stale.group(0)))
        if rec.doc_type == "note" and rec.tier != "L4":
            st = rec.status or "missing"
            note_statuses[st] = note_statuses.get(st, 0) + 1
            if st == "proposed":
                proposed_notes.append(rec.path)
            elif st == "preview":
                preview_notes.append(rec.path)

    lines = [
        "=== 文档健康体检报告（doc_search --audit） ===",
        f"总纳入索引 Markdown 数：{len(index)}",
        (
            f"逻辑分层分布：L1(现行权威)={tier_counts['L1']} | "
            f"L2(变更/事故追溯)={tier_counts['L2']} | "
            f"L3(历史快照/评审)={tier_counts['L3']} | "
            f"L4(归档/已取代)={tier_counts['L4']}"
        ),
        "",
        "核心导航索引体积：",
    ]
    for rel, limit_bytes in (
        ("AGENTS.md", 8000),
        ("docs/DOC-MAP.md", 10000),
        ("docs/adr/README.md", 32000),
        ("docs/README.md", 22000),
    ):
        fp = root / rel
        if fp.is_file():
            sz = fp.stat().st_size
            pct = sz * 100.0 / limit_bytes
            lines.append(f"  - {rel:24s}: {sz:6d} / {limit_bytes:6d} bytes ({pct:4.1f}%)")
    lines.append("")
    lines.append(f"docs/notes 状态分布：{dict(sorted(note_statuses.items(), key=lambda kv: -kv[1]))}")
    if proposed_notes:
        lines.append(f"  - Status=proposed 待核销 ({len(proposed_notes)} 份，示例前 5): {', '.join(proposed_notes[:5])}")
    if preview_notes:
        lines.append(f"  - Status=preview  待核销 ({len(preview_notes)} 份，示例前 5): {', '.join(preview_notes[:5])}")
    if suspect_l1:
        lines.append("")
        lines.append(f"L1 导语疑似含过期/取代措辞 ({len(suspect_l1)} 份，人工核查是否应标 L4):")
        for sp, phrase in suspect_l1[:10]:
            lines.append(f"  - {sp}（命中: {phrase!r}）")
    return "\n".join(lines)


def run_self_test() -> int:
    """离线红绿双向自测：验证逻辑分层、状态归一、取代提示、过滤与检索排序。"""
    docs = [
        (
            "docs/adr/ADR-0061-device-return-contract.md",
            "# ADR-0061: 设备归还契约\n- 状态：Accepted（v1.2）\n- 日期：2026-10-14\n\n## 决策\n\n任何结束路径后设备回到受控状态。\n",
        ),
        (
            "docs/adr/ADR-0053-center-storage-event-dedup.md",
            "# ADR-0053: 中心存储事件去重\n- 状态：**Superseded** by [ADR-0062](./ADR-0062.md)（2026-11-02）\n- 日期：2026-09-25\n\n## 决策\n\n旧方案内容寻址去重。\n",
        ),
        (
            "docs/design/2026-08-mtbf-p0-runner-design.md",
            "# MTBF 专项 P0 设计\n- 日期：2026-08-19\n- 状态：**设计草案**（供 P0 实施 PR 引用）\n\nMTBF P0 草案内容。\n",
        ),
        (
            "docs/notes/bug-fix/2026-10-27-b7-u2-gpu-disarm-3811.md",
            "# B7 U2 GPU 解除与收取拆分\n\nStatus: implemented\nClass: bug-fix\n\n检索词：gpu_disarm、#3811\n\n## Decision\n\n修改 `backend/services/device_return.py` 拆分 GPU 解除；关联 [评论](https://github.com/DUElost/stability-test-platform/issues/3800#issuecomment-123)。\n",
        ),
        (
            "docs/operations/incident-2026-11-28-bootanim.md",
            "# 2026-11-28 P535AA 开机动画死锁复盘\n\n影响设备开机动画。\n",
        ),
        (
            "docs/reviews/PLATFORM_AUDIT_2026-09-11.md",
            "# 平台审计报告\n\n基线 `ca0665c4` 审查发现设备归还缺口。\n",
        ),
        (
            "docs/archive/old-spec.md",
            "# 旧规格\n\n设备归还旧设计。\n",
        ),
    ]
    index = [(parse_document(p, t), t) for p, t in docs]
    by_path = {rec.path: rec for rec, _ in index}

    assert by_path["docs/adr/ADR-0061-device-return-contract.md"].tier == "L1"
    assert by_path["docs/adr/ADR-0061-device-return-contract.md"].version == "v1.2"
    assert by_path["docs/adr/ADR-0053-center-storage-event-dedup.md"].tier == "L4"
    assert by_path["docs/adr/ADR-0053-center-storage-event-dedup.md"].superseded_by == "ADR-0062"
    assert by_path["docs/design/2026-08-mtbf-p0-runner-design.md"].tier == "L3"
    assert by_path["docs/design/2026-08-mtbf-p0-runner-design.md"].status == "draft"
    assert by_path["docs/notes/bug-fix/2026-10-27-b7-u2-gpu-disarm-3811.md"].tier == "L2"
    assert "3800" in by_path["docs/notes/bug-fix/2026-10-27-b7-u2-gpu-disarm-3811.md"].issues
    assert by_path["docs/operations/incident-2026-11-28-bootanim.md"].tier == "L2"
    assert by_path["docs/reviews/PLATFORM_AUDIT_2026-09-11.md"].tier == "L3"
    assert by_path["docs/reviews/PLATFORM_AUDIT_2026-09-11.md"].baseline_sha == "ca0665c4"
    assert by_path["docs/archive/old-spec.md"].tier == "L4"

    # current 模式只返回 L1，不混入 L3/L4
    cur = search_docs(index, "设备归还", mode="current")
    assert [h.record.path for h in cur] == ["docs/adr/ADR-0061-device-return-contract.md"]

    # all 模式默认不含 L4，且按 L1 -> L3 排序
    all_hits = search_docs(index, "设备归还", mode="all")
    assert [h.record.tier for h in all_hits] == ["L1", "L3"]

    # --include-archived 开启后包含 L4
    with_arch = search_docs(index, "设备归还", mode="all", include_archived=True)
    assert [h.record.tier for h in with_arch] == ["L1", "L3", "L4"]

    # --issue 与 --file 精准反查
    by_issue = search_docs(index, mode="trace", issue="3811")
    assert len(by_issue) == 1 and by_issue[0].record.note_class == "bug-fix"
    by_file = search_docs(index, mode="trace", file_filter="backend/services/device_return.py")
    assert len(by_file) == 1 and by_file[0].record.path.endswith("3811.md")

    print("[OK] doc_search self-test 通过（L1–L4 分层、取代识别、过滤与排序双向验证）")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="仓库文档逻辑分层检索引擎（L1–L4）")
    parser.add_argument("query", nargs="*", help="检索关键词（空格分隔，多词默认同时命中）")
    parser.add_argument(
        "--mode",
        choices=("current", "trace", "review", "all"),
        default="all",
        help="检索模式：current(仅 L1) / trace(L2 笔记与事故) / review(L3 快照评审) / all(L1–L3 分组)",
    )
    parser.add_argument("--class", dest="note_class", default="", help="限定 docs/notes class 目录（如 bug-fix）")
    parser.add_argument("--issue", default="", help="按关联 GitHub Issue 号反查（如 4280 或 #4280）")
    parser.add_argument("--file", dest="file_filter", default="", help="按文中提及的代码路径反查")
    parser.add_argument("--since", default="", help="限定日期下限（YYYY-MM-DD）")
    parser.add_argument("--status", default="", help="限定归一化状态（如 Accepted / implemented / proposed）")
    parser.add_argument("--include-archived", action="store_true", help="包含 L4 归档与已取代文档")
    parser.add_argument("--limit", type=int, default=12, help="最多返回条数（默认 12）")
    parser.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 输出结果")
    parser.add_argument("--no-cache", action="store_true", help="跳过用户独占目录（~/.cache/stp-doc-search）索引缓存")
    parser.add_argument("--audit", action="store_true", help="输出全仓文档逻辑分层与健康体检报告")
    parser.add_argument("--self-test", action="store_true", help="运行离线红绿自测")

    args = parser.parse_args(argv)
    if args.limit <= 0:
        parser.error("--limit 必须为正整数")
    if args.self_test:
        return run_self_test()

    index = load_index(root=ROOT, use_cache=not args.no_cache)
    if args.audit:
        print(build_audit_report(index, root=ROOT))
        return 0

    query = " ".join(args.query).strip()
    if not any((query, args.note_class, args.issue, args.file_filter, args.since, args.status)):
        parser.print_help()
        return 2

    hits = search_docs(
        index,
        query,
        mode=args.mode,
        note_class=args.note_class,
        issue=args.issue,
        file_filter=args.file_filter,
        since=args.since,
        status_filter=args.status,
        include_archived=args.include_archived,
        limit=args.limit,
    )
    if args.as_json:
        payload = [
            {"record": asdict(h.record), "score": round(h.score, 2), "snippet": h.snippet}
            for h in hits
        ]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(format_hits(hits, mode=args.mode, query=query))
    return 0


if __name__ == "__main__":
    sys.exit(main())

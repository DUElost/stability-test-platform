"""tools/dev/ai_work.py 降噪三件套与显式归档离线测试（Living v1.17）。"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.dev import ai_work  # noqa: E402


def _init_temp_git_repo(repo: Path) -> None:
    def _g(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)

    _g("init", "-q", "-b", "main")
    _g("config", "user.email", "test@example.invalid")
    _g("config", "user.name", "tester")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _g("add", "-A")
    _g("commit", "-qm", "init")
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    _g("update-ref", "refs/remotes/origin/main", head)


def _run_ai_work(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / "tools" / "dev" / "ai_work.py"), *args],
        cwd=repo,
        capture_output=True,
        text=True,
    )


class TestScopeCommaGuard:
    @pytest.mark.parametrize(
        "raw",
        [
            "backend/a.py,backend/b.py",
            "frontend/src/a.ts, frontend/src/b.ts",
            "backend/a.py,",
            ",backend/a.py",
        ],
    )
    def test_normalize_scope_rejects_comma(self, raw: str) -> None:
        with pytest.raises(ValueError, match="逗号"):
            ai_work.normalize_scope(raw)

    def test_cli_declare_and_update_reject_comma_scope(self, tmp_path: Path) -> None:
        _init_temp_git_repo(tmp_path)
        bad = _run_ai_work(
            tmp_path,
            "declare",
            "--requirement",
            "fix-9001-comma",
            "--harness",
            "antigravity",
            "--worktree",
            str(tmp_path),
            "--scope",
            "backend/a.py,backend/b.py",
        )
        assert bad.returncode == 2
        assert "[REFUSED]" in bad.stderr
        assert "多个 --scope" in bad.stderr

        ok = _run_ai_work(
            tmp_path,
            "declare",
            "--requirement",
            "fix-9001-clean",
            "--harness",
            "antigravity",
            "--worktree",
            str(tmp_path),
            "--scope",
            "backend/a.py",
            "--scope",
            "backend/b.py",
        )
        assert ok.returncode == 0, ok.stderr

        bad_update = _run_ai_work(
            tmp_path,
            "update",
            "--id",
            "fix-9001-clean",
            "--scope",
            "backend/a.py,backend/c.py",
        )
        assert bad_update.returncode == 2
        assert "[REFUSED]" in bad_update.stderr

    def test_legacy_comma_scope_remains_readable(self, tmp_path: Path) -> None:
        p = tmp_path / "registry.yaml"
        lk = tmp_path / "registry.lock"
        legacy = {
            "legacy-comma": {
                "requirement": "legacy-comma",
                "harness": "claude",
                "worktree": str(tmp_path),
                "branch": "fix/legacy",
                "scope": ["backend/a.py,backend/b.py"],
                "lifecycle": "FINISHED",
                "integration_cache": "MERGED",
                "updated_at": 100.0,
            }
        }
        ai_work.atomic_write(str(p), str(lk), legacy)
        loaded = ai_work.read_registry(str(p))
        assert loaded["legacy-comma"]["scope"] == ["backend/a.py,backend/b.py"]


class TestDocsNotesDenoise:
    def test_path_and_file_classification(self) -> None:
        assert ai_work.is_agent_note_path("docs/notes")
        assert ai_work.is_agent_note_path("docs/notes/bug-fix")
        assert ai_work.is_agent_note_path("docs/notes/bug-fix/2026-12-28-foo.md")
        assert not ai_work.is_agent_note_path("docs/notes-backup/foo.md")
        assert not ai_work.is_agent_note_path("docs/design/2026-foo.md")

        assert not ai_work.is_agent_note_file("docs/notes")
        assert not ai_work.is_agent_note_file("docs/notes/process")
        assert not ai_work.is_agent_note_file("docs/notes/bug-fix/.hidden")
        assert ai_work.is_agent_note_file("docs/notes/README.md")
        assert ai_work.is_agent_note_file("docs/notes/process/2026-12-28-foo.md")

    def test_overlap_hits_silences_dir_and_distinct_notes_keeps_same_file_and_code(self) -> None:
        assert (
            ai_work.overlap_hits(
                {"docs/notes", "backend/a.py"},
                {"docs/notes/bug-fix", "frontend/b.ts"},
            )
            == []
        )
        assert (
            ai_work.overlap_hits(
                {"docs/notes/bug-fix/2026-12-28-a.md"},
                {"docs/notes/bug-fix/2026-12-28-b.md"},
            )
            == []
        )
        assert (
            ai_work.overlap_hits(
                {"docs/notes"},
                {"docs/notes/bug-fix/2026-12-28-a.md"},
            )
            == []
        )
        assert (
            ai_work.overlap_hits(
                {"docs"},
                {"docs/notes/bug-fix/2026-12-28-a.md"},
            )
            == []
        )
        assert ai_work.overlap_hits(
            {"docs/notes/process/shared.md", "backend/a.py"},
            {"docs/notes/process/shared.md", "frontend/b.ts"},
        ) == ["docs/notes/process/shared.md"]
        assert ai_work.overlap_hits(
            {"docs/development/ai", "docs/notes"},
            {"docs/development/ai/role-cards.md", "docs/notes/process"},
        ) == ["docs/development/ai"]

    def test_declaration_drift_exempts_docs_notes_per_annex_a2(self) -> None:
        assert ai_work.declaration_drift(
            {"backend/a.py"},
            {"backend/a.py", "docs/notes/process/2026-12-28-note.md"},
        ) == ([], [])
        assert ai_work.declaration_drift(
            {"backend/a.py", "docs/notes/bug-fix"},
            {"backend/a.py"},
        ) == ([], [])
        assert ai_work.declaration_drift(
            {"docs/notes"},
            {"backend/other.py"},
        ) == ([], ["backend/other.py"])

    def test_status_cli_suppresses_docs_notes_overlap_hint(self, tmp_path: Path) -> None:
        _init_temp_git_repo(tmp_path)
        for rid, code_scope in (("fix-101-a", "backend/a.py"), ("fix-102-b", "frontend/b.ts")):
            res = _run_ai_work(
                tmp_path,
                "declare",
                "--requirement",
                rid,
                "--harness",
                "antigravity",
                "--worktree",
                str(tmp_path),
                "--scope",
                code_scope,
                "--scope",
                "docs/notes",
            )
            assert res.returncode == 0, res.stderr

        status = _run_ai_work(tmp_path, "status", "--risk")
        assert status.returncode == 0, status.stderr
        assert "[overlap-hint]" not in status.stdout


class TestArchiveCommand:
    @pytest.mark.parametrize("bad", ["", "30", "-5d", "1.5d", "30h", "abc"])
    def test_parse_age_spec_rejects_invalid(self, bad: str) -> None:
        with pytest.raises(ValueError):
            ai_work.parse_age_spec(bad)

    def test_archive_strictly_protects_in_risk_and_preserves_collisions(
        self, tmp_path: Path
    ) -> None:
        now = 20_000_000.0
        old = now - 45 * 86400.0
        recent = now - 10 * 86400.0
        reg_path = tmp_path / "registry.yaml"
        lock_path = tmp_path / "registry.lock"
        archive_path = tmp_path / "registry-archive.yaml"

        # Pre-seed an existing archived entry with the same key but different content
        ai_work.atomic_write(
            str(archive_path),
            str(lock_path),
            {
                "reused-id": {
                    "requirement": "reused-id",
                    "harness": "claude",
                    "worktree": "/old/wt",
                    "scope": ["old.py"],
                    "lifecycle": "FINISHED",
                    "integration_cache": "MERGED",
                    "updated_at": old - 1000.0,
                }
            },
        )

        records = {
            "reused-id": {
                "requirement": "reused-id",
                "harness": "antigravity",
                "worktree": "/new/wt",
                "scope": ["new.py"],
                "lifecycle": "FINISHED",
                "integration_cache": "MERGED",
                "updated_at": old,
            },
            "old-abandoned-closed": {
                "requirement": "old-abandoned-closed",
                "harness": "claude",
                "worktree": "/w",
                "scope": ["x.py"],
                "lifecycle": "ABANDONED",
                "integration_cache": "CLOSED",
                "updated_at": old,
            },
            "old-abandoned-open-pr": {
                "requirement": "old-abandoned-open-pr",
                "harness": "claude",
                "worktree": "/w",
                "scope": ["x.py"],
                "lifecycle": "ABANDONED",
                "integration_cache": "PR_OPEN",
                "updated_at": old,
            },
            "old-missing-ts": {
                "requirement": "old-missing-ts",
                "harness": "claude",
                "worktree": "/w",
                "scope": ["x.py"],
                "lifecycle": "FINISHED",
                "integration_cache": "MERGED",
            },
            "recent-merged": {
                "requirement": "recent-merged",
                "harness": "claude",
                "worktree": "/w",
                "scope": ["x.py"],
                "lifecycle": "FINISHED",
                "integration_cache": "MERGED",
                "updated_at": recent,
            },
        }
        ai_work.atomic_write(str(reg_path), str(lock_path), records)

        moved, rem, arch_total, out_archive = ai_work.archive_records(
            str(reg_path), str(lock_path), now=now, min_age_seconds=30 * 86400.0, dry_run=False
        )
        assert out_archive == str(archive_path)
        assert moved == ["old-abandoned-closed", "reused-id"]
        assert rem == 3
        assert arch_total == 3

        remaining = ai_work.read_registry(str(reg_path))
        assert sorted(remaining) == [
            "old-abandoned-open-pr",
            "old-missing-ts",
            "recent-merged",
        ]

        archived = ai_work.read_registry(str(archive_path))
        assert "reused-id" in archived
        assert archived["reused-id"]["worktree"] == "/old/wt"
        collision_keys = [k for k in archived if k.startswith("reused-id@archived-")]
        assert len(collision_keys) == 1
        assert archived[collision_keys[0]]["worktree"] == "/new/wt"
        assert "old-abandoned-closed" in archived

    def test_archive_cli_dry_run_and_execute(self, tmp_path: Path) -> None:
        _init_temp_git_repo(tmp_path)
        reg_path, lock_path = ai_work.registry_paths(str(tmp_path))
        old_ts = ai_work._now() - 60 * 86400.0
        ai_work.atomic_write(
            reg_path,
            lock_path,
            {
                "cold-merged": {
                    "requirement": "cold-merged",
                    "harness": "claude",
                    "worktree": str(tmp_path),
                    "scope": ["a.py,b.py"],
                    "lifecycle": "FINISHED",
                    "integration_cache": "MERGED",
                    "updated_at": old_ts,
                },
                "active-coding": {
                    "requirement": "active-coding",
                    "harness": "antigravity",
                    "worktree": str(tmp_path),
                    "scope": ["c.py"],
                    "lifecycle": "CODING",
                    "integration_cache": "NO_PR",
                    "updated_at": old_ts,
                },
            },
        )

        dry = _run_ai_work(tmp_path, "archive", "--before", "30d", "--dry-run")
        assert dry.returncode == 0, dry.stderr
        assert "[DRY-RUN]" in dry.stdout
        assert "拟迁移 1 条" in dry.stdout
        assert not os.path.exists(ai_work.registry_archive_path(reg_path))

        run = _run_ai_work(tmp_path, "archive", "--before", "30d")
        assert run.returncode == 0, run.stderr
        assert "已迁移 1 条" in run.stdout
        assert list(ai_work.read_registry(reg_path)) == ["active-coding"]
        assert list(ai_work.read_registry(ai_work.registry_archive_path(reg_path))) == [
            "cold-merged"
        ]

        # Re-running is idempotent no-op
        rerun = _run_ai_work(tmp_path, "archive", "--before", "30d")
        assert rerun.returncode == 0, rerun.stderr
        assert "无符合条件" in rerun.stdout

        # Invalid --before returns exit 2
        bad = _run_ai_work(tmp_path, "archive", "--before", "30")
        assert bad.returncode == 2
        assert "[REFUSED]" in bad.stderr

"""守卫与隔离端到端测试：tools/ops/wizard_lib.sh 与 wizard_control_plane_cutover.sh。"""
from __future__ import annotations

import http.server
import os
import socketserver
import subprocess
import threading
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_WIZARD_LIB = _REPO_ROOT / "tools" / "ops" / "wizard_lib.sh"
_CUTOVER = _REPO_ROOT / "tools" / "ops" / "wizard_control_plane_cutover.sh"


def _setup_fixture(tmp_path: Path, *, rev: str = "rev-new", with_frontend: bool = True):
    releases = tmp_path / "stp-releases"
    repo = tmp_path / "repo"
    fe_dist = tmp_path / "fe-dist"

    releases.mkdir()
    (releases / "env.backend").write_text("STP_ENV=test\n", encoding="utf-8")

    old_dir = releases / "rev-old"
    old_dir.mkdir()
    (old_dir / "release-manifest.json").write_text('{"source":{"revision":"old"}}\n', encoding="utf-8")
    (old_dir / ".env.backend").symlink_to("../env.backend")
    (releases / "current").symlink_to(old_dir)

    new_dir = releases / rev
    new_dir.mkdir()
    (new_dir / "release-manifest.json").write_text('{"source":{"revision":"new"}}\n', encoding="utf-8")
    (new_dir / ".env.backend").symlink_to("../env.backend")

    (repo / "frontend" / "dist-prod").mkdir(parents=True)
    (repo / "frontend" / "dist-prod" / "index.html").write_text(
        '<script src="/assets/index-OLD12345.js"></script>\n', encoding="utf-8"
    )
    (repo / ".env.backend").write_text("STP_ENV=dev\n", encoding="utf-8")

    if with_frontend:
        fe_dist.mkdir()
        (fe_dist / "index.html").write_text(
            '<script src="/assets/index-NEW67890.js"></script>\n', encoding="utf-8"
        )

    return releases, repo, fe_dist, old_dir, new_dir


class _MockServer:
    def __init__(self, *, health_status: int = 200, frontend_html: str = ""):
        self.health_status = health_status
        self.frontend_html = frontend_html
        self._httpd = None
        self._thread = None
        self.port = 0

    def __enter__(self):
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/health":
                    self.send_response(parent.health_status)
                    self.end_headers()
                    self.wfile.write(b'{"status":"ok"}')
                elif self.path == "/":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(parent.frontend_html.encode("utf-8"))
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format, *args):
                return

        self._httpd = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()


@pytest.mark.parametrize("script", [_WIZARD_LIB, _CUTOVER])
def test_bash_syntax_ok(script: Path):
    res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_wizard_lib_cannot_be_executed_directly():
    res = subprocess.run(["bash", str(_WIZARD_LIB)], capture_output=True, text=True)
    assert res.returncode == 2
    assert "仅供其他脚本 source" in res.stderr


def test_cutover_help_and_path_traversal_guard():
    res = subprocess.run(["bash", str(_CUTOVER), "--help"], capture_output=True, text=True)
    assert res.returncode == 0
    assert "--rev" in res.stdout

    bad = subprocess.run(["bash", str(_CUTOVER), "--rev", "../evil"], capture_output=True, text=True)
    assert bad.returncode == 2
    assert "不得包含" in bad.stderr


def test_cutover_dry_run_makes_no_mutations(tmp_path: Path):
    releases, repo, fe_dist, old_dir, _ = _setup_fixture(tmp_path)
    res = subprocess.run(
        [
            "bash",
            str(_CUTOVER),
            "--rev",
            "rev-new",
            "--releases-root",
            str(releases),
            "--repo-root",
            str(repo),
            "--frontend-dist",
            str(fe_dist),
            "--with-frontend",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "[dry-run]" in res.stdout
    assert (releases / "current").resolve() == old_dir.resolve()
    assert "OLD12345" in (repo / "frontend" / "dist-prod" / "index.html").read_text(encoding="utf-8")


def test_cutover_blocks_on_do_not_switch_marker(tmp_path: Path):
    releases, repo, fe_dist, old_dir, new_dir = _setup_fixture(tmp_path)
    (new_dir / "DO-NOT-SWITCH.txt").write_text("B99 未过 D9 激活门禁\n", encoding="utf-8")

    res = subprocess.run(
        [
            "bash",
            str(_CUTOVER),
            "--rev",
            "rev-new",
            "--releases-root",
            str(releases),
            "--repo-root",
            str(repo),
            "--frontend-dist",
            str(fe_dist),
            "--yes",
        ],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 1
    assert "DO-NOT-SWITCH.txt" in res.stderr
    assert "B99 未过 D9" in res.stderr
    assert (releases / "current").resolve() == old_dir.resolve()


def test_cutover_blocks_on_repo_env_symlink_d6_violation(tmp_path: Path):
    releases, repo, fe_dist, old_dir, new_dir = _setup_fixture(tmp_path)
    (new_dir / ".env.backend").unlink()
    (new_dir / ".env.backend").symlink_to(repo / ".env.backend")

    res = subprocess.run(
        [
            "bash",
            str(_CUTOVER),
            "--rev",
            "rev-new",
            "--releases-root",
            str(releases),
            "--repo-root",
            str(repo),
            "--frontend-dist",
            str(fe_dist),
            "--yes",
        ],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 1
    assert "ADR-0051 D6" in res.stderr
    assert (releases / "current").resolve() == old_dir.resolve()


def test_cutover_non_tty_without_yes_fails_closed(tmp_path: Path):
    releases, repo, fe_dist, old_dir, _ = _setup_fixture(tmp_path)
    res = subprocess.run(
        [
            "bash",
            str(_CUTOVER),
            "--rev",
            "rev-new",
            "--releases-root",
            str(releases),
            "--repo-root",
            str(repo),
            "--frontend-dist",
            str(fe_dist),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 1
    assert "未传 --yes" in res.stderr
    assert (releases / "current").resolve() == old_dir.resolve()


def test_cutover_stops_before_frontend_when_health_fails(tmp_path: Path):
    releases, repo, fe_dist, _, _ = _setup_fixture(tmp_path)
    with _MockServer(health_status=503, frontend_html="") as srv:
        res = subprocess.run(
            [
                "bash",
                str(_CUTOVER),
                "--rev",
                "rev-new",
                "--releases-root",
                str(releases),
                "--repo-root",
                str(repo),
                "--frontend-dist",
                str(fe_dist),
                "--with-frontend",
                "--has-migrations",
                "--health-url",
                f"http://127.0.0.1:{srv.port}/health",
                "--frontend-url",
                f"http://127.0.0.1:{srv.port}/",
                "--health-timeout",
                "1",
                "--service-restart-cmd",
                "true",
                "--service-active-cmd",
                "true",
                "--nginx-reload-cmd",
                "true",
                "--yes",
            ],
            capture_output=True,
            text=True,
        )
    assert res.returncode == 1
    assert "硬停" in res.stderr
    assert "回滚命令参考" in res.stdout
    assert "新增 DB 迁移" in res.stdout
    # 后端失败后绝不换前端
    assert "OLD12345" in (repo / "frontend" / "dist-prod" / "index.html").read_text(encoding="utf-8")


def test_cutover_end_to_end_yes_with_frontend_and_bak_retention(tmp_path: Path):
    releases, repo, fe_dist, _, new_dir = _setup_fixture(tmp_path)
    fe_root = repo / "frontend"
    # 预埋 3 个历史 bak，验证切完后仅保留最近 2 个
    for idx, name in enumerate(["dist-prod.bak-20260101-0001", "dist-prod.bak-20260102-0001", "dist-prod.bak-20260103-0001"]):
        p = fe_root / name
        p.mkdir()
        os.utime(p, (1700000000 + idx * 100, 1700000000 + idx * 100))

    with _MockServer(
        health_status=200,
        frontend_html='<script src="/assets/index-NEW67890.js"></script>\n',
    ) as srv:
        res = subprocess.run(
            [
                "bash",
                str(_CUTOVER),
                "--rev",
                "rev-new",
                "--releases-root",
                str(releases),
                "--repo-root",
                str(repo),
                "--frontend-dist",
                str(fe_dist),
                "--with-frontend",
                "--health-url",
                f"http://127.0.0.1:{srv.port}/health",
                "--frontend-url",
                f"http://127.0.0.1:{srv.port}/",
                "--health-timeout",
                "5",
                "--service-restart-cmd",
                "true",
                "--service-active-cmd",
                "true",
                "--nginx-reload-cmd",
                "true",
                "--yes",
            ],
            capture_output=True,
            text=True,
        )

    assert res.returncode == 0, res.stderr
    assert (releases / "current").resolve() == new_dir.resolve()
    assert "NEW67890" in (fe_root / "dist-prod" / "index.html").read_text(encoding="utf-8")
    baks = sorted(p.name for p in fe_root.glob("dist-prod.bak-*"))
    assert len(baks) == 2, f"期望只保留最近 2 个备份，实际：{baks}"
    # 回滚命令必须是双 rename，而非单个 mv 套娃
    assert "dist-prod.rollback-" in res.stdout
    assert "mv -Tf" in res.stdout


def test_cutover_fails_and_prints_frontend_rollback_on_js_mismatch(tmp_path: Path):
    releases, repo, fe_dist, _, _ = _setup_fixture(tmp_path)
    with _MockServer(
        health_status=200,
        frontend_html='<script src="/assets/index-STALE999.js"></script>\n',
    ) as srv:
        res = subprocess.run(
            [
                "bash",
                str(_CUTOVER),
                "--rev",
                "rev-new",
                "--releases-root",
                str(releases),
                "--repo-root",
                str(repo),
                "--frontend-dist",
                str(fe_dist),
                "--with-frontend",
                "--health-url",
                f"http://127.0.0.1:{srv.port}/health",
                "--frontend-url",
                f"http://127.0.0.1:{srv.port}/",
                "--health-timeout",
                "5",
                "--service-restart-cmd",
                "true",
                "--service-active-cmd",
                "true",
                "--nginx-reload-cmd",
                "true",
                "--yes",
            ],
            capture_output=True,
            text=True,
        )
    assert res.returncode == 1
    assert "线上前端入口不匹配" in res.stderr
    assert "dist-prod.rollback-" in res.stdout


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


def test_cutover_blocks_on_plain_file_or_foreign_symlink_env_d6(tmp_path: Path):
    """ADR-0051 D6：普通副本或指向非站点路径的软链都必须被拒。"""
    releases, repo, fe_dist, old_dir, new_dir = _setup_fixture(tmp_path)

    # 1) 普通副本（非符号链接）
    (new_dir / ".env.backend").unlink()
    (new_dir / ".env.backend").write_text("STP_ENV=copied\n", encoding="utf-8")
    res_plain = subprocess.run(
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
    assert res_plain.returncode == 1
    assert "符号链接" in res_plain.stderr
    assert (releases / "current").resolve() == old_dir.resolve()

    # 2) 指向第三方文件的符号链接（既非仓根也非站点 env.backend）
    other_env = tmp_path / "other.env"
    other_env.write_text("STP_ENV=other\n", encoding="utf-8")
    (new_dir / ".env.backend").unlink()
    (new_dir / ".env.backend").symlink_to(other_env)
    res_foreign = subprocess.run(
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
    assert res_foreign.returncode == 1
    assert "未指向站点 env 真身" in res_foreign.stderr
    assert (releases / "current").resolve() == old_dir.resolve()


def test_cutover_health_poll_respects_timeout_when_endpoint_hangs(tmp_path: Path):
    """健康端点建连后挂起时，curl --max-time 必须守住 HEALTH_TIMEOUT 预算上限。"""
    import time

    releases, repo, fe_dist, _, _ = _setup_fixture(tmp_path)
    release_event = threading.Event()

    class _HangingHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            release_event.wait(timeout=10.0)

        def log_message(self, format, *args):
            return

    class _ThreadingTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        daemon_threads = True
        allow_reuse_address = True

    httpd = _ThreadingTCPServer(("127.0.0.1", 0), _HangingHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        started = time.monotonic()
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
                "--health-url",
                f"http://127.0.0.1:{port}/health",
                "--health-timeout",
                "2",
                "--service-restart-cmd",
                "true",
                "--service-active-cmd",
                "true",
                "--yes",
            ],
            capture_output=True,
            text=True,
        )
        elapsed = time.monotonic() - started
    finally:
        release_event.set()
        httpd.shutdown()
        httpd.server_close()

    assert res.returncode == 1
    assert "健康检查超时" in res.stderr
    assert "回滚命令参考" in res.stdout
    assert elapsed < 6.0, f"挂起端点导致轮询超时击穿预算：elapsed={elapsed:.2f}s"


def test_cutover_nginx_reload_failure_prints_full_rollback(tmp_path: Path):
    """nginx reload 失败时不得因 set -e 静默吞掉回滚命令。"""
    releases, repo, fe_dist, _, _ = _setup_fixture(tmp_path)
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
                "false",
                "--yes",
            ],
            capture_output=True,
            text=True,
        )
    assert res.returncode == 1
    assert "nginx reload 失败" in res.stderr
    assert "回滚命令参考" in res.stdout
    assert "mv -Tf" in res.stdout
    assert "dist-prod.rollback-" in res.stdout


def test_cutover_frontend_second_mv_failure_auto_restores_dist_prod(tmp_path: Path):
    """若前端换包第一步已移走 dist-prod 而第二步 mv 失败，必须自动复原旧 dist-prod。"""
    releases, repo, fe_dist, _, _ = _setup_fixture(tmp_path)
    # 构造一个包装 mv 的 PATH 桩：对 dist-prod -> dist-prod.bak-* 放行，对 dist-new-* -> dist-prod 故意失败
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    real_mv = subprocess.check_output(["which", "mv"], text=True).strip()
    mv_stub = fake_bin / "mv"
    mv_stub.write_text(
        f"""#!/usr/bin/env bash
for arg in "$@"; do
  if [[ "$arg" == *dist-new-* ]]; then
    echo "simulated second mv failure" >&2
    exit 1
  fi
done
exec "{real_mv}" "$@"
""",
        encoding="utf-8",
    )
    mv_stub.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}:{env['PATH']}"

    with _MockServer(health_status=200, frontend_html="") as srv:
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
            env=env,
            capture_output=True,
            text=True,
        )

    assert res.returncode == 1
    assert "自动将" in res.stderr and "复原为" in res.stderr
    assert "回滚命令参考" in res.stdout
    # 线上 dist-prod 已自动恢复为旧版，不留缺失空窗，也不留 dist-new-* 残留
    assert "OLD12345" in (repo / "frontend" / "dist-prod" / "index.html").read_text(encoding="utf-8")
    assert list((repo / "frontend").glob("dist-new-*")) == []


def test_cutover_preserves_new_backup_even_when_old_dist_prod_mtime_is_older_4598(tmp_path: Path):
    """#4598 P1 回归：现网 dist-prod 的 mtime 早于已有 ≥2 个历史备份时，
    1) nginx reload 失败时不得裁剪备份，回滚命令引用的刚生成备份必须仍在盘上；
    2) 成功路径下按名称时间戳裁剪，必须保留本次刚生成的备份。
    """
    import re

    # ── 子场景 A：nginx reload 失败，回滚命令引用的备份必须真实存在 ──
    case_a = tmp_path / "case_fail"
    case_a.mkdir()
    releases, repo, fe_dist, _, _ = _setup_fixture(case_a)
    fe_root = repo / "frontend"
    dist_prod = fe_root / "dist-prod"
    # 模拟回滚后再次发版：当前 dist-prod mtime 远早于两个历史备份
    os.utime(dist_prod, (1700000000, 1700000000))
    for name, ts_val in [
        ("dist-prod.bak-20261220-100000", 1700001000),
        ("dist-prod.bak-20261220-110000", 1700001100),
    ]:
        p = fe_root / name
        p.mkdir()
        os.utime(p, (ts_val, ts_val))

    with _MockServer(health_status=200, frontend_html="") as srv:
        res_fail = subprocess.run(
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
                "false",
                "--yes",
            ],
            capture_output=True,
            text=True,
        )
    assert res_fail.returncode == 1
    m = re.search(r"mv -T '(dist-prod\.bak-[^']+)' dist-prod", res_fail.stdout)
    assert m, f"未在输出中找到前端回滚命令：\n{res_fail.stdout}"
    referenced_bak = m.group(1)
    assert (fe_root / referenced_bak).is_dir(), (
        f"回滚命令引用的备份已被误删：{referenced_bak}，盘上现存：{sorted(p.name for p in fe_root.glob('dist-prod.bak-*'))}"
    )

    # ── 子场景 B：成功路径下，按名称时间戳裁剪且强制保留刚生成备份 ──
    case_b = tmp_path / "case_ok"
    case_b.mkdir()
    releases_b, repo_b, fe_dist_b, _, _ = _setup_fixture(case_b)
    fe_root_b = repo_b / "frontend"
    os.utime(fe_root_b / "dist-prod", (1700000000, 1700000000))
    for name, ts_val in [
        ("dist-prod.bak-20261220-100000", 1700001000),
        ("dist-prod.bak-20261220-110000", 1700001100),
    ]:
        p = fe_root_b / name
        p.mkdir()
        os.utime(p, (ts_val, ts_val))

    with _MockServer(
        health_status=200,
        frontend_html='<script src="/assets/index-NEW67890.js"></script>\n',
    ) as srv:
        res_ok = subprocess.run(
            [
                "bash",
                str(_CUTOVER),
                "--rev",
                "rev-new",
                "--releases-root",
                str(releases_b),
                "--repo-root",
                str(repo_b),
                "--frontend-dist",
                str(fe_dist_b),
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
    assert res_ok.returncode == 0, res_ok.stderr
    m_ok = re.search(r"mv -T '(dist-prod\.bak-[^']+)' dist-prod", res_ok.stdout)
    assert m_ok, res_ok.stdout
    new_bak = m_ok.group(1)
    remaining = sorted(p.name for p in fe_root_b.glob("dist-prod.bak-*"))
    assert len(remaining) == 2, f"期望保留 2 个备份，实际：{remaining}"
    assert new_bak in remaining, f"本次刚生成的备份未被保留：{new_bak} not in {remaining}"
    assert "dist-prod.bak-20261220-110000" in remaining


def test_cutover_blocks_same_rev_noop_4598(tmp_path: Path):
    """#4598 P2：目标 --rev 与当前 current 指向相同时，无论 dry-run 还是 --yes 均拒绝。"""
    releases, repo, fe_dist, _, _ = _setup_fixture(tmp_path)
    for flag in ("--dry-run", "--yes"):
        res = subprocess.run(
            [
                "bash",
                str(_CUTOVER),
                "--rev",
                "rev-old",
                "--releases-root",
                str(releases),
                "--repo-root",
                str(repo),
                "--frontend-dist",
                str(fe_dist),
                flag,
            ],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 1
        assert "同 rev" in res.stderr


def test_cutover_mv_current_failure_cleans_tmp_and_omits_backend_rollback_4598(tmp_path: Path):
    """#4598 P2：mv -Tf current.tmp current 失败时，清理 current.tmp 且不得打印后端重启回滚。"""
    releases, repo, fe_dist, old_dir, _ = _setup_fixture(tmp_path)
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    real_mv = subprocess.check_output(["which", "mv"], text=True).strip()
    mv_stub = fake_bin / "mv"
    mv_stub.write_text(
        f"""#!/usr/bin/env bash
for arg in "$@"; do
  if [[ "$arg" == *current.tmp ]]; then
    echo "simulated mv current failure" >&2
    exit 1
  fi
done
exec "{real_mv}" "$@"
""",
        encoding="utf-8",
    )
    mv_stub.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}:{env['PATH']}"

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
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 1
    assert "current 未改动" in res.stderr
    assert "回滚命令参考" not in res.stdout
    assert not (releases / "current.tmp").exists()
    assert not (releases / "current.tmp").is_symlink()
    assert (releases / "current").resolve() == old_dir.resolve()




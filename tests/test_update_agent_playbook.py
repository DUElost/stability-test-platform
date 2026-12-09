import copy
import http.server
import json as _json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
import yaml

from tools.dev.source_anchor import SourceGuard

PLAYBOOK = Path("tools/ansible/playbooks/update_agent.yml")
_PLAYBOOK_REL = "tools/ansible/playbooks/update_agent.yml"

#: 锚点必须是**当前真实存在**的语义位：锚点找不到 = `AnchorDrift`（用例已过期，
#: 改指新真源），禁词复活 = `FormRegression`（防线抓到了东西）。见 #2639。
_SYNC_TASK_ANCHOR = "Sync changed agent code into installed agent directory"
_API_URL_LINE_ANCHOR = 'line: "API_URL={{ agent_upgrade_api_url }}"'


def _tasks():
    plays = yaml.safe_load(PLAYBOOK.read_text(encoding="utf-8"))
    tasks = []
    for play in plays:
        tasks.extend(play.get("pre_tasks", []))
        tasks.extend(play.get("tasks", []))
    return tasks


def test_update_agent_syncs_directly_without_remote_staging_copy():
    """更新链直接 rsync 到安装目录，不得回到「先把整棵树 copy 到远端临时目录」的旧形态。

    旧写法是裸 `assert 词 not in text`：playbook 一旦改名或这段同步逻辑搬走，它会**恒真**
    而继续报绿（#2639）。先以同步任务名证明扫的还是那段实现，再判退役形态。
    """
    guard = SourceGuard.of_repo_path(_PLAYBOOK_REL).anchored(_SYNC_TASK_ANCHOR)

    guard.assert_absent(
        "Copy latest agent source tree to remote temp directory",
        why="远端暂存 copy 任务已随直连 rsync 退役，复活即回到两段式发布",
    )
    guard.assert_absent(
        "agent_remote_tmp_dir",
        why="远端临时目录变量只为旧暂存形态存在，留着就是死配置面",
    )
    guard.assert_absent(
        "ansible.builtin.copy:\n        src: \"{{ agent_source_dir }}/\"",
        why="整棵源码树的 copy 模块会带 .git/__pycache__ 越界，已由 rsync 过滤策略取代",
    )


def test_update_agent_previews_changes_before_syncing_or_restarting():
    text = PLAYBOOK.read_text(encoding="utf-8")
    task_names = {task.get("name") for task in _tasks()}

    assert "Preview agent code changes with rsync dry-run" in task_names
    assert "Preview agentctl changes with rsync dry-run" in task_names
    assert "rsync" in text
    assert "--dry-run" in text
    assert "--itemize-changes" in text
    assert "--delete-excluded" in text
    assert "{{ agent_source_dir }}/" in text
    assert "{{ agent_install_dir }}/agent/" in text


def test_update_agent_only_backs_up_and_restarts_when_changes_exist():
    text = PLAYBOOK.read_text(encoding="utf-8")

    assert "agent_code_change_lines | length > 0" in text
    assert "agentctl_change_lines | length > 0" in text
    assert "agent_env_changed | bool" in text
    assert "agent_update_requires_restart | bool" in text
    assert "reject('match', '^\\\\.[^ ]\\\\s{10}')" in text
    assert "reject('match', '^\\\\.[fd]\\\\.\\\\.t\\\\.\\\\.\\\\.\\\\.\\\\.\\\\.\\\\s')" in text
    assert "__pycache__/" in text
    assert "\\\\.pyc$" in text


def test_update_agent_uses_stable_backup_timestamp():
    text = PLAYBOOK.read_text(encoding="utf-8")

    assert 'agent_update_timestamp: "{{ ansible_date_time.iso8601_basic_short' in text
    assert 'agent_backup_dir: "{{ agent_install_dir }}/agent.bak.{{ agent_update_timestamp }}"' in text
    assert (
        'agent_agentctl_backup_path: "{{ agent_install_dir }}/agentctl.bak.{{ agent_update_timestamp }}"'
        in text
    )
    assert (
        'agent_service_backup_path: "/etc/systemd/system/{{ agent_service_name }}.service.bak.{{ agent_update_timestamp }}"'
        in text
    )


def test_update_agent_previews_and_syncs_service_unit():
    text = PLAYBOOK.read_text(encoding="utf-8")
    task_names = {task.get("name") for task in _tasks()}

    assert "Preview service unit changes with rsync dry-run" in task_names
    assert "Refresh systemd service unit from local source" in text
    assert "Snapshot current service unit before sync" in text
    assert "Roll back service unit from snapshot" in text
    assert "{{ agent_source_dir }}/stability-test-agent.service" in text
    assert "/etc/systemd/system/{{ agent_service_name }}.service" in text
    assert "agent_service_change_lines | length > 0" in text


def test_update_agent_reenables_service_on_restart_and_rollback():
    text = PLAYBOOK.read_text(encoding="utf-8")

    assert "Reload systemd and restart service" in text
    assert "Restart service after rollback" in text
    assert "enabled: true" in text


def test_update_agent_refreshes_pipeline_schema_and_version_marker():
    """运行时工件随升级同步（#1247）：schema 进 install_dir/schemas/，
    版本标识进 agent/VERSION；两者都按变更检测决定是否写。"""
    text = PLAYBOOK.read_text(encoding="utf-8")

    assert "Stat installed pipeline schema before sync" in text
    assert "Ensure schemas directory exists" in text
    assert "Refresh pipeline schema from local source" in text
    assert "Refresh agent VERSION marker" in text
    assert "{{ stp_repo_root }}/backend/schemas/pipeline_schema.json" in text
    assert "{{ agent_install_dir }}/schemas/pipeline_schema.json" in text
    assert "{{ agent_install_dir }}/agent/VERSION" in text
    # 升级后不再有「schema 已更新但进程仍缓存旧 schema」的窗口
    assert "agent_schema_changed | bool" in text


def test_update_agent_requires_control_plane_upgrade_gate():
    """所有升级入口复用 ADR-0021 D7/D8 协议（#1249）：门禁必须 fail-closed，
    有活跃 Job 默认拒绝，abort 需显式开关；正常与回滚路径都释放窗口。"""
    text = PLAYBOOK.read_text(encoding="utf-8")
    task_names = {task.get("name") for task in _tasks()}

    assert "Read deployed agent identity for the upgrade gate" in task_names
    assert "Assert upgrade gate target is resolvable" in task_names
    assert "Request control-plane upgrade gate" in task_names
    assert "Assert upgrade gate acquired" in task_names
    assert "/upgrade-gate" in text
    assert "/upgrade-gate/renew" in text
    assert "/upgrade-gate/release" in text
    assert "Start control-plane upgrade gate keepalive" in text
    assert "X-Agent-Secret" in text
    # 只有 200 才放行（409/504/404/401 都是拒绝）
    assert "agent_upgrade_gate_response.status == 200" in text
    # 显式 abort 开关，默认关闭
    assert "agent_abort_running_jobs | default(false) | bool" in text
    # 正常路径、续期路径与 rollback 路径均传递同一 holder
    assert "Release control-plane upgrade gate" in text
    assert "Release control-plane upgrade gate after rollback" in text
    assert text.count('holder: "{{ agent_upgrade_holder }}"') >= 5

    # ADR-0071 §2.6：任意带 --tags 子集执行与异常中止都不容跳过门禁与释放
    raw_play = yaml.safe_load(PLAYBOOK.read_text(encoding="utf-8"))[0]
    top_tasks = raw_play["tasks"]
    by_name = {t.get("name"): t for t in top_tasks if isinstance(t, dict)}
    assert "always" in by_name["Request control-plane upgrade gate"].get("tags", [])
    assert "always" in by_name["Assert upgrade gate acquired"].get("tags", [])
    gated_block = next(
        t for t in top_tasks
        if isinstance(t, dict) and t.get("name") == "Execute gated upgrade and provisioning inside maintenance window"
    )
    block_by_name = {t.get("name"): t for t in gated_block.get("block", []) if isinstance(t, dict)}
    assert "always" in block_by_name["Prepare control-plane upgrade gate keepalive flag"].get("tags", [])
    assert "always" in block_by_name["Start control-plane upgrade gate keepalive"].get("tags", [])
    always_names = [t.get("name") for t in gated_block.get("always", [])]
    assert "Stop control-plane upgrade gate keepalive flag" in always_names
    assert "Release control-plane upgrade gate" in always_names
    assert "Fail if control-plane upgrade gate keepalive lost window" in always_names
    release_task = next(
        t for t in gated_block["always"] if t.get("name") == "Release control-plane upgrade gate"
    )
    assert "always" in release_task.get("tags", [])
    assert release_task.get("failed_when") is None
    # Acquire 与外层 protected block 之间不得存在可能跳过 always Release 的写/门禁前置准备任务
    early_idx = top_tasks.index(by_name["Request control-plane upgrade gate"])
    outer_idx = top_tasks.index(gated_block)
    between_writes = [
        t.get("name")
        for t in top_tasks[early_idx + 1 : outer_idx]
        if any(
            k in t
            for k in (
                "ansible.builtin.copy",
                "ansible.builtin.include_tasks",
                "ansible.builtin.lineinfile",
                "ansible.builtin.tempfile",
            )
        )
    ]
    assert not between_writes, f"Acquire 后外层 block 前不得有未受 always 保护的任务: {between_writes}"


def test_api_url_refresh_never_writes_empty_override():
    """#1250 迁移暴露的缺陷：API_URL 回写曾直接用未注入的 agent_api_url（默认空），
    无条件覆盖目标机 .env → 心跳 URL 变空、agentctl health rc=1。

    回写必须用 pre_tasks 解析出的 agent_upgrade_api_url（-e agent_api_url= 优先，
    否则取目标机现值），空值场景由解析后的 assert 提前拦截。"""
    text = PLAYBOOK.read_text(encoding="utf-8")

    assert 'line: "API_URL={{ agent_upgrade_api_url }}"' in text
    # 先锚在**替代它的那一行**上：回写目标一旦被搬走，这条判据必须报「用例过期」而不是恒真
    SourceGuard.of_repo_path(_PLAYBOOK_REL).anchored(_API_URL_LINE_ANCHOR).assert_absent(
        'line: "API_URL={{ agent_api_url }}"',
        why="#1250：未注入的 agent_api_url 默认空，无条件回写会把心跳 URL 打成空",
    )
    assert "Resolve upgrade gate target (explicit vars win, else deployed .env)" in text


def test_touched_agent_playbooks_pass_ansible_syntax_check():
    """ansible-playbook --syntax-check（原挂在已撤的 #2166 守卫文件里，ADR-0040 D8 R2 移至此处并
    扩到安装与刷机前置两份 playbook——三份都随资源层退役改过）。"""
    import shutil
    import subprocess

    import pytest

    if shutil.which("ansible-playbook") is None:
        pytest.skip("ansible 不可用")
    repo_root = Path(__file__).resolve().parents[1]
    for name in (
        "update_agent.yml",
        "install_agent.yml",
        "ensure_flash_prereqs.yml",
        "update_priv_wrapper.yml",
    ):
        proc = subprocess.run(
            ["ansible-playbook", "--syntax-check", str(repo_root / "tools/ansible/playbooks" / name)],
            capture_output=True, text=True, cwd=str(repo_root / "tools/ansible"),
        )
        assert proc.returncode == 0, f"{name}:\n{proc.stdout}{proc.stderr}"


def test_update_playbook_tags_keep_gate_and_always_release(tmp_path):
    """#4405 R1/R2：按子标签运行仍走 always 门禁与释放；keepalive 续期失败不得静默吞掉。"""
    if shutil.which("ansible-playbook") is None:
        pytest.skip("ansible 不可用")
    repo_root = Path(__file__).resolve().parents[1]
    for tag in ("usbnet", "priv_wrapper", "logrotate", "journald"):
        proc = subprocess.run(
            [
                "ansible-playbook",
                "-i", "127.0.0.1,",
                str(repo_root / "tools/ansible/playbooks/update_agent.yml"),
                "--list-tasks",
                "--tags", tag,
            ],
            capture_output=True, text=True, cwd=str(repo_root / "tools/ansible"),
        )
        assert proc.returncode == 0, proc.stderr
        assert "Request control-plane upgrade gate" in proc.stdout
        assert "Start control-plane upgrade gate keepalive" in proc.stdout

    # 验证 localhost keepalive 能跨短 TTL 续期，且遇 HTTP 409 立刻写 err 标记并退出非零
    events: list[str] = []
    status_code_box = [200]

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            events.append(self.path)
            code = status_code_box[0]
            self.send_response(code)
            self.end_headers()
            self.wfile.write(_json.dumps({"ok": code == 200}).encode())

        def log_message(self, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        raw_play = yaml.safe_load((repo_root / "tools/ansible/playbooks/update_agent.yml").read_text())[0]
        gated_block = next(
            tk for tk in raw_play["tasks"]
            if isinstance(tk, dict) and tk.get("name") == "Execute gated upgrade and provisioning inside maintenance window"
        )
        keepalive_task = next(
            tk for tk in gated_block["block"]
            if isinstance(tk, dict) and tk.get("name") == "Start control-plane upgrade gate keepalive"
        )
        shell_script = keepalive_task["ansible.builtin.shell"]
        flag = tmp_path / "keepalive-ok.flag"
        flag.write_text("1")

        env = dict(
            os.environ,
            STP_KEEPALIVE_FLAG=str(flag),
            STP_GATE_RENEW_URL=f"http://127.0.0.1:{server.server_port}/api/v1/agent/hosts/h1/upgrade-gate/renew",
            STP_GATE_SECRET="test-secret-0123456789",
            STP_GATE_HOLDER="ansible:h1:test",
            STP_KEEPALIVE_INTERVAL="0.1",
        )
        proc = subprocess.Popen(["/bin/bash", "-c", shell_script], env=env)
        try:
            deadline = time.time() + 3.0
            while len(events) < 2 and time.time() < deadline:
                time.sleep(0.05)
            assert len(events) >= 2, f"keepalive did not renew across interval: {events}"
        finally:
            flag.unlink(missing_ok=True)
            assert proc.wait(timeout=3.0) == 0

        status_code_box[0] = 409
        flag_err_case = tmp_path / "keepalive-409.flag"
        flag_err_case.write_text("1")
        err_env = dict(env, STP_KEEPALIVE_FLAG=str(flag_err_case))
        rc = subprocess.call(["/bin/bash", "-c", shell_script], env=err_env)
        assert rc != 0
        assert Path(f"{flag_err_case}.err").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_update_playbook_localhost_replay_blocks_rollback_restart_on_409_and_release_500(tmp_path):
    """#4392 v1.2 §3 反例 ②：keepalive 遇 409 拦住正常与 rescue 回退重启；flag 失败仍 release 且 release 500 非零退出。"""
    if shutil.which("ansible-playbook") is None:
        pytest.skip("ansible 不可用")
    repo_root = Path(__file__).resolve().parents[1]
    raw_play = yaml.safe_load((repo_root / "tools/ansible/playbooks/update_agent.yml").read_text(encoding="utf-8"))[0]
    top_tasks = raw_play["tasks"]
    by_name = {t.get("name"): t for t in top_tasks if isinstance(t, dict)}
    gated_block = next(
        t for t in top_tasks
        if isinstance(t, dict) and t.get("name") == "Execute gated upgrade and provisioning inside maintenance window"
    )
    inner_block = next(
        t for t in gated_block["block"]
        if isinstance(t, dict) and t.get("name") == "Run upgrade with rollback on health failure"
    )
    prepare_task = next(
        t for t in gated_block["block"]
        if isinstance(t, dict) and t.get("name") == "Prepare control-plane upgrade gate keepalive flag"
    )
    keepalive_task = next(
        t for t in gated_block["block"]
        if isinstance(t, dict) and t.get("name") == "Start control-plane upgrade gate keepalive"
    )
    verify_mid_task = next(
        t for t in inner_block["block"]
        if isinstance(t, dict) and t.get("name") == "Verify control-plane upgrade gate keepalive before service restart"
    )
    renew_restart_task = next(
        t for t in inner_block["block"]
        if isinstance(t, dict) and t.get("name") == "Renew control-plane upgrade gate before service restart"
    )

    state = {
        "renew_status": 409,
        "release_status": 200,
        "events": [],
    }

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            state["events"].append(self.path)
            if self.path.endswith("/upgrade-gate"):
                code = 200
            elif self.path.endswith("/upgrade-gate/renew"):
                code = state["renew_status"]
            elif self.path.endswith("/upgrade-gate/release"):
                code = state["release_status"]
            else:
                code = 200
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(_json.dumps({"ok": code == 200}).encode())

        def log_message(self, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"

    def _build_replay_rescue() -> list[dict]:
        rescue_tasks = []
        for t in copy.deepcopy(inner_block["rescue"]):
            name = t.get("name", "")
            if name == "Restart service after rollback":
                rescue_tasks.append({
                    "name": name,
                    "delegate_to": "localhost",
                    "become": False,
                    "ansible.builtin.uri": {
                        "url": f"{base_url}/restart/rollback",
                        "method": "POST",
                        "status_code": [200],
                    },
                })
            elif name == "Tail error log after rollback":
                rescue_tasks.append({
                    "name": name,
                    "ansible.builtin.set_fact": {"agent_rollback_error_log": {"stdout_lines": []}},
                })
            else:
                t.pop("become", None)
                rescue_tasks.append(t)
        return rescue_tasks

    def _run_play(play_tasks: list[dict], name: str) -> subprocess.CompletedProcess:
        play = [{
            "name": name,
            "hosts": "127.0.0.1",
            "connection": "local",
            "gather_facts": False,
            "vars": {
                "agent_upgrade_api_url": base_url,
                "agent_upgrade_host_id": "h-replay",
                "agent_secret": "replay-secret-0123456789",
                "agent_upgrade_gate_renew_interval": "0.1",
                "agent_update_requires_restart": True,
                "agent_code_change_lines": [],
                "agentctl_change_lines": [],
                "agent_service_change_lines": [],
                "agent_backup_dir": str(tmp_path / "bak"),
            },
            "tasks": play_tasks,
        }]
        yml_path = tmp_path / f"{name}.yml"
        yml_path.write_text(yaml.safe_dump(play, sort_keys=False), encoding="utf-8")
        return subprocess.run(
            ["ansible-playbook", "-i", "127.0.0.1,", str(yml_path)],
            capture_output=True,
            text=True,
            cwd=str(repo_root / "tools/ansible"),
        )

    try:
        # Case A: renew 返回 409 失锁 → 正常重启与 rescue 回退重启均被拦住（0 calls），always 仍 release 且非零退出
        state["renew_status"] = 409
        state["release_status"] = 200
        state["events"].clear()
        tasks_409 = [
            copy.deepcopy(by_name["Generate upgrade gate holder id"]),
            copy.deepcopy(by_name["Request control-plane upgrade gate"]),
            copy.deepcopy(by_name["Assert upgrade gate acquired"]),
            {
                "name": "Execute gated upgrade and provisioning inside maintenance window",
                "block": [
                    copy.deepcopy(prepare_task),
                    copy.deepcopy(keepalive_task),
                    {
                        "name": "Wait for keepalive tick",
                        "ansible.builtin.command": "sleep 0.5",
                    },
                    {
                        "name": "Run upgrade with rollback on health failure",
                        "block": [
                            copy.deepcopy(verify_mid_task),
                            copy.deepcopy(renew_restart_task),
                            {
                                "name": "Reload systemd and restart service",
                                "delegate_to": "localhost",
                                "become": False,
                                "ansible.builtin.uri": {
                                    "url": f"{base_url}/restart/normal",
                                    "method": "POST",
                                    "status_code": [200],
                                },
                            },
                        ],
                        "rescue": _build_replay_rescue(),
                    },
                ],
                "always": copy.deepcopy(gated_block["always"]),
            },
        ]
        res_409 = _run_play(tasks_409, "replay_409_blocks_rollback")
        assert res_409.returncode != 0, res_409.stdout + res_409.stderr
        assert "/restart/normal" not in state["events"], state["events"]
        assert "/restart/rollback" not in state["events"], state["events"]
        assert any(p.endswith("/upgrade-gate/release") for p in state["events"]), state["events"]

        # Case B: 正常续期 200 对照，健康检查失败进入 rescue → 允许回退重启并 release
        state["renew_status"] = 200
        state["release_status"] = 200
        state["events"].clear()
        tasks_200_rollback = copy.deepcopy(tasks_409)
        tasks_200_rollback[-1]["block"][-1]["block"].append({
            "name": "Simulated post-restart health failure",
            "ansible.builtin.fail": {"msg": "simulated health check failed"},
        })
        res_200 = _run_play(tasks_200_rollback, "replay_200_allows_rollback")
        assert res_200.returncode != 0
        assert "/restart/normal" in state["events"], state["events"]
        assert "/restart/rollback" in state["events"], state["events"]
        assert any(p.endswith("/upgrade-gate/release") for p in state["events"]), state["events"]

        # Case C: Prepare keepalive flag 失败仍调用 release，且 release 返回 500 时 play 非零退出
        state["renew_status"] = 200
        state["release_status"] = 500
        state["events"].clear()
        tasks_flag_fail = [
            copy.deepcopy(by_name["Generate upgrade gate holder id"]),
            copy.deepcopy(by_name["Request control-plane upgrade gate"]),
            copy.deepcopy(by_name["Assert upgrade gate acquired"]),
            {
                "name": "Execute gated upgrade and provisioning inside maintenance window",
                "block": [
                    {
                        "name": "Prepare control-plane upgrade gate keepalive flag",
                        "ansible.builtin.fail": {"msg": "simulated tempfile failure"},
                    },
                ],
                "always": copy.deepcopy(gated_block["always"]),
            },
        ]
        res_rel500 = _run_play(tasks_flag_fail, "replay_flag_fail_release_500")
        assert res_rel500.returncode != 0
        assert any(p.endswith("/upgrade-gate/release") for p in state["events"]), state["events"]
    finally:
        server.shutdown()
        server.server_close()

"""Script sync to agent hosts (lightweight SFTP + hot-update fallback)."""

from __future__ import annotations

import logging
import os
import uuid
from pathlib import PurePosixPath
from typing import Optional

from sqlalchemy.orm import Session

from backend.core.ssh_security import (
    SshSecurityConfigError,
    create_ssh_client,
    resolve_host_ssh_credentials,
)
from backend.models.host import Host
from backend.services.host_maintenance import HostMaintenanceConflict
from backend.services.host_upgrade_gate import (
    HostHasActiveJobsError,
    HostHasActiveManualNetworkSessionError,
    HostUpgradeGateError,
    begin_host_upgrade,
    hold_upgrade_gate_lease,
)
from backend.services.agent_version_info import finalize_hot_update_outcome
from backend.services.artifact_digest import plan_convergence
from backend.services.host_updater import (
    _AGENT_SOURCE_DIR,
    _resolve_ssh_creds,
    execute_hot_update,
    get_agent_code_version,
)

from . import _REMOTE_AGENT_PREFIX

logger = logging.getLogger(__name__)


def nfs_path_to_local(nfs_path: str) -> str | None:
    if not nfs_path.startswith(_REMOTE_AGENT_PREFIX):
        return None
    rel = PurePosixPath(nfs_path[len(_REMOTE_AGENT_PREFIX):])
    # nfs_path 管理员可登记：显式拒绝绝对切片与 `..` 组件，resolve 后校验
    # 包含性拦 root 内 symlink 外指（#905）——前缀字符串比对单独不构成边界。
    if rel.is_absolute() or ".." in rel.parts:
        return None
    root = _AGENT_SOURCE_DIR.resolve()
    candidate = (root / rel).resolve()
    if candidate != root and root not in candidate.parents:
        return None
    return str(_AGENT_SOURCE_DIR / rel)


def _get_ssh_client(
    host_ip: str,
    host_ssh_port: int,
    ssh_user: str,
    ssh_password: str,
    ssh_key_path: str,
    known_hosts_path: str = "",
):
    return create_ssh_client(
        hostname=host_ip,
        port=host_ssh_port,
        username=ssh_user,
        password=ssh_password,
        key_path=ssh_key_path,
        known_hosts_path=known_hosts_path,
        timeout=15,
    )


def sync_host_via_hot_update(host_id: str, db: Session) -> tuple[bool, Optional[str]]:
    host = db.get(Host, host_id)
    if host is None:
        return False, "host_not_found"
    # ADR-0038 D5：脚本同步可 SSH 触碰主机——退役主机在执行/配置类动作上拒绝
    # （准入 Phase A 的校验先于分类器终检，本守卫即其过滤点前移）。
    if host.retired_at is not None:
        return False, "host_retired"
    if not host.ip:
        return False, "host_missing_ip"

    try:
        creds, _migrated = resolve_host_ssh_credentials(
            host, inventory_lookup=_resolve_ssh_creds,
        )
    except SshSecurityConfigError as exc:
        return False, f"ssh_security_config_error: {exc}"
    if not creds.password and not creds.key_path:
        return False, "no_ssh_credentials"

    # ADR-0040 D5：precheck 通道按「治愈证据优先」不做 no-op 判定——本函数只在
    # 轻量脚本推送失败后触发（runner.py 唯一调用点），存在内容漂移的正证据；
    # digest 相等也可能恰是 §7-3 带外漂移形态，跳过治愈会让 host 持续阻断派发。
    # 故 code 层恒全量（force），plan 只用来取 desired digest——digest 仍随部署写入
    # 远端，使 UI/API 与 --direct 通道进入 no-op 稳态。ADR-0040 D8 R1 起无 resources 层。
    plan = plan_convergence(host, force=True)

    # #960 + ADR-0071 §2.6/§4.2：与热更新共用 host_upgrade_gate——校验无活跃
    # JobInstance 与未释放 source="manual"/"device" 设备供网会话并持有维护窗口；
    # 本准入修复通道严禁安装系统包或特权 wrapper。
    holder = f"precheck-sync:{uuid.uuid4().hex[:8]}"
    try:
        begin_host_upgrade(
            db,
            host_id,
            holder=holder,
            abort_running_jobs=False,
            triggered_by="precheck_sync",
        )
    except HostMaintenanceConflict:
        return False, "host_in_maintenance"
    except HostHasActiveManualNetworkSessionError:
        return False, "host_has_active_manual_network_sessions"
    except HostHasActiveJobsError:
        return False, "host_has_active_jobs"
    except HostUpgradeGateError as exc:
        return False, f"upgrade_gate_rejected:{exc.code.lower()}"

    try:
        with hold_upgrade_gate_lease(db, host_id, holder) as keeper:
            if keeper.lease_lost or keeper.limit_reached:
                raise HostMaintenanceConflict(
                    f"host {host_id} maintenance window lease lost before hot-update"
                )
            result = execute_hot_update(
                code_version=get_agent_code_version(),
                host_ip=host.ip,
                ssh_port=host.ssh_port or 22,
                ssh_user=creds.user,
                ssh_password=creds.password,
                ssh_key_path=creds.key_path,
                known_hosts_path=creds.known_hosts_path,
                artifact_digest=plan.code_digest,
                code_drift=True,
            )
    except HostMaintenanceConflict as exc:
        finalize_hot_update_outcome(
            db,
            host,
            {"ok": False, "message": f"maintenance_window_lease_lost: {exc}"},
            entry="precheck_sync",
            code_version=get_agent_code_version(),
        )
        return False, f"maintenance_window_lease_lost: {exc}"
    except Exception as exc:
        return False, f"hot_update_exception: {exc}"

    # ADR-0040 D5：结果审计 + deployed_at 语义 + 指标与 UI/API、--direct 统一
    #（此前 precheck 路径「跑了但什么都没记」，§1.2 事实 4 的分叉在此闭合）。
    # #2057：precheck 是**真正修复主机**的通道——必须与 UI/API、--direct 同口径把
    # code_version 带进审计与 deployed_at 记账（空串会让 record_agent_code_deployed
    # 提前返回，主机永远停在上一次部署的 revision 上）。
    finalize_hot_update_outcome(
        db, host, result, entry="precheck_sync",
        code_version=get_agent_code_version(),
    )

    if not result.get("ok"):
        return False, f"hot_update_failed: {result.get('message', 'unknown')}"
    return True, None


def push_mismatched_scripts(
    host_id: str, mismatched: list[dict], db: Session,
) -> tuple[bool, str | None]:
    host = db.get(Host, host_id)
    if host is None:
        return False, "host_not_found"
    # ADR-0038 D5：SFTP 推脚本同属执行/配置类动作，退役主机拒绝。
    if host.retired_at is not None:
        return False, "host_retired"
    if not host.ip:
        return False, "host_missing_ip"

    try:
        creds, _migrated = resolve_host_ssh_credentials(
            host, inventory_lookup=_resolve_ssh_creds,
        )
    except SshSecurityConfigError as exc:
        return False, f"ssh_security_config_error: {exc}"
    if not creds.password and not creds.key_path:
        return False, "no_ssh_credentials"

    pushed = 0
    pushed_remotes: list[str] = []
    failed: list[str] = []
    client = None
    try:
        client = _get_ssh_client(
            host.ip, host.ssh_port or 22, creds.user,
            creds.password, creds.key_path, creds.known_hosts_path,
        )
        sftp = client.open_sftp()

        for script in mismatched:
            nfs_path = script.get("nfs_path", "")
            local_path = nfs_path_to_local(nfs_path)
            if not local_path:
                failed.append(f"{script['name']}: cannot map nfs_path")
                continue

            if not os.path.isfile(local_path):
                failed.append(f"{script['name']}: local file not found: {local_path}")
                continue

            remote_dir = os.path.dirname(nfs_path)
            try:
                sftp.stat(remote_dir)
            except FileNotFoundError:
                parts = remote_dir.lstrip("/").split("/")
                path = ""
                for p in parts:
                    path = f"{path}/{p}"
                    try:
                        sftp.stat(path)
                    except FileNotFoundError:
                        sftp.mkdir(path)

            try:
                sftp.put(local_path, nfs_path)
                pushed += 1
                pushed_remotes.append(nfs_path)
            except Exception as exc:
                failed.append(f"{script['name']}: SFTP failed: {exc}")

            # 支撑文件在 agent 侧 verify 是一等契约（script_verifier 按 manifest
            # 逐个比对，缺失/不符与入口文件同样判 mismatch）：只推入口会让
            # reverify 原样再挂、host 永远 fatal（#404 冒烟 run #222 实证）。
            # 因此按 manifest 逐个治愈，本地缺文件如实计入 failed。
            for fname in sorted((script.get("support_files") or {}).keys()):
                support_local = os.path.join(os.path.dirname(local_path), fname)
                if not os.path.isfile(support_local):
                    failed.append(
                        f"{script['name']}: support file not found: {support_local}"
                    )
                    continue
                support_remote = f"{remote_dir}/{fname}"
                try:
                    sftp.put(support_local, support_remote)
                    pushed += 1
                    pushed_remotes.append(support_remote)
                except Exception as exc:
                    failed.append(
                        f"{script['name']}: support SFTP failed {fname}: {exc}"
                    )

            local_dir = os.path.dirname(local_path)
            adb_helper = os.path.join(local_dir, "_adb.py")
            if os.path.isfile(adb_helper):
                adb_remote = os.path.join(remote_dir, "_adb.py")
                try:
                    sftp.put(adb_helper, adb_remote)
                except Exception:
                    pass

        sftp.close()

        if pushed_remotes:
            cmd_parts = []
            for remote in pushed_remotes:
                cmd_parts.append(f"sed -i 's/\\r$//' '{remote}' 2>/dev/null || true")
                cmd_parts.append(f"chmod 755 '{remote}' 2>/dev/null || true")
            if cmd_parts:
                client.exec_command("; ".join(cmd_parts))

    except Exception as exc:
        return False, f"ssh_exception: {exc}"
    finally:
        if client:
            try:
                client.close()
            except Exception:
                pass

    if failed:
        return False, f"partial_fail: pushed={pushed}, failed={'; '.join(failed)}"

    logger.info(
        "lightweight_sync_done host=%s pushed=%d scripts=%s",
        host_id, pushed, [s["name"] for s in mismatched],
    )
    return True, None


_sync_host_via_hot_update = sync_host_via_hot_update
_push_mismatched_scripts = push_mismatched_scripts

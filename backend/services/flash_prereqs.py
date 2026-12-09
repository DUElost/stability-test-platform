"""刷机前置归位兼容服务 —— 委托统一主机能力引擎（ADR-0071 §5.4 / B17-U2）。

迁移窗口期内保留 ``POST/GET /api/v1/hosts/{id}/flash-prereqs/{ensure,status}``
行为与审计口径，底层执行、活跃 RunConsole 槽位及 ``host_upgrade_gate`` 生命周期
统一委托 ``backend/services/host_capabilities.py``。
"""

from __future__ import annotations

import os
import shlex
import tempfile
from pathlib import Path
from typing import Any

from backend.core import database as _core_database
from backend.core.ssh_security import resolve_host_ssh_credentials
from backend.models.host import Host
from backend.services.host_capabilities import (
    capability_outcome_snapshot,
    clear_active_capability_console,
    get_active_capability_console_id,
    start_capability_runconsole,
)
from backend.services.host_updater import _resolve_ssh_creds


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def get_active_flash_prereqs_console_id(host_id: str) -> str | None:
    return get_active_capability_console_id(host_id)


def _clear_active(host_id: str) -> None:
    clear_active_capability_console(host_id)


def prepare_ensure_flash_prereqs(host_id: str) -> dict[str, Any]:
    """解析 SSH 凭据并构造 ensure_flash_prereqs.yml ansible-playbook argv。"""
    db = _core_database.SessionLocal()
    try:
        host = db.get(Host, host_id)
        if not host:
            return {"ok": False, "message": f"host {host_id} not found"}
        ip = host.ip or ""
        if not ip:
            return {"ok": False, "message": "Host has no IP address configured"}
        port = host.ssh_port or 22
        try:
            creds, _migrated = resolve_host_ssh_credentials(
                host, inventory_lookup=_resolve_ssh_creds
            )
        except Exception as exc:
            return {"ok": False, "message": f"resolve ssh creds failed: {exc}"}
        if not creds.password and not creds.key_path:
            return {"ok": False, "message": "no SSH credentials available"}
    finally:
        db.close()

    ansible_dir = _repo_root() / "tools" / "ansible"
    playbook = ansible_dir / "playbooks" / "ensure_flash_prereqs.yml"
    ansible_cfg = ansible_dir / "ansible.cfg"
    if not playbook.exists():
        return {"ok": False, "message": f"playbook missing: {playbook}"}

    inv_fd, inv_path = tempfile.mkstemp(
        prefix=".stp-flash-prereqs-", suffix=".ini", dir=str(ansible_dir), text=True
    )
    with os.fdopen(inv_fd, "w", encoding="utf-8") as fh:
        fh.write("[linux_hosts]\n")
        parts = [
            ip,
            f"ansible_host={ip}",
            f"ansible_port={port}",
            f"ansible_user={creds.user}",
        ]
        if creds.password:
            parts.append(f"ansible_password={creds.password}")
            parts.append(f"ansible_become_password={creds.password}")
        if creds.key_path:
            parts.append(f"ansible_ssh_private_key_file={creds.key_path}")
        fh.write(" ".join(parts) + "\n")

    env = dict(os.environ)
    if ansible_cfg.exists():
        env["ANSIBLE_CONFIG"] = str(ansible_cfg)
    env["ANSIBLE_NO_LOG"] = "true"

    cmd = [
        "ansible-playbook",
        str(playbook),
        "-i",
        inv_path,
        "--limit",
        ip,
        "-e",
        f"agent_host_id={host_id}",
    ]

    def cleanup() -> None:
        try:
            os.remove(inv_path)
        except OSError:
            pass

    return {
        "ok": True,
        "host_id": host_id,
        "ip": ip,
        "cmd": cmd,
        "env": env,
        "cwd": str(ansible_dir),
        "cleanup": cleanup,
        "cmd_line": " ".join(shlex.quote(c) for c in cmd),
    }


def start_ensure_flash_prereqs_runconsole(
    host_id: str,
    *,
    initiated_by: str | None = None,
    gate_holder: str | None = None,
) -> dict[str, Any]:
    """委托统一能力引擎启动 ``flash`` 前置归位（RunConsole + 维护门禁）。"""
    res = start_capability_runconsole(
        host_id,
        capabilities=["flash"],
        action="converge",
        initiated_by=initiated_by,
        gate_holder=gate_holder,
        prepare_fn=prepare_ensure_flash_prereqs,
        compat_flash_audit=True,
    )
    if res.get("ok"):
        return {
            "ok": True,
            "console_run_id": res["console_run_id"],
            "room": res["room"],
            "message": "ok",
        }
    out: dict[str, Any] = {
        "ok": False,
        "message": res.get("message", "prepare failed"),
    }
    if "console_run_id" in res and res["console_run_id"] is not None:
        out["console_run_id"] = res["console_run_id"]
    return out


def flash_prereqs_outcome_snapshot(console_run_id: str) -> dict[str, Any]:
    return capability_outcome_snapshot(console_run_id)

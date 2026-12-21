from datetime import datetime, timezone
import logging
import os
import shutil
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typing import Any, Callable, List, Optional, Union

from backend.api.response import ApiResponse, ok
from backend.services.audit_writer import record_audit
from backend.core.database import get_db
from backend.core.host_identity import allocate_host_id
from backend.core.job_timeout_config import HOST_HEARTBEAT_TIMEOUT_SECONDS  # noqa: F401
from backend.core.ssh_security import (
    SshSecurityConfigError,
    encrypt_ssh_password,
    resolve_host_ssh_credentials,
    trust_host_key,
)
from backend.models.audit import AuditLog
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.services.plan_run_context import abort_pending_job_ids
from backend.api.schemas import (
    HostActiveJob,
    HostCreate,
    HostDeviceIntentIn,
    HostFacetsOut,
    HostInstallIn,
    HostRetireIn,
    HostSelectionPreviewIn,
    HostSelectionPreviewOut,
    HostUnretireIn,
    HostUpdate,
    HostOut,
    HostWatcherAdminStatePatch,
)
from backend.api.routes.auth import get_current_active_user, require_admin, User
from backend.services.agent_installer import (
    get_active_install_console_id,
    install_outcome_snapshot,
    install_request_problem,
    normalize_install_api_url,
    start_install_agent_runconsole,
)
from backend.services.flash_prereqs import (
    flash_prereqs_outcome_snapshot,
    get_active_flash_prereqs_console_id,
    start_ensure_flash_prereqs_runconsole,
)
from backend.services.host_capabilities import (
    CapabilityServiceError,
    build_host_capability_summary_map,
    capability_outcome_snapshot,
    check_management_credentials,
    evaluate_host_capabilities_plan,
    get_active_capability_console_id,
    get_host_capability_matrix,
    start_capability_runconsole,
    upsert_host_capability_policy,
    validate_wrapper_rollback_safety,
    verify_usbnet_host_idle_readonly,
)
from backend.services.host_maintenance import (
    HostMaintenanceConflict,
    start_maintenance_lease_keeper,
)
from backend.services.host_retirement import (
    clear_device_intent,
    retire_host,
    set_device_intent,
    unretire_host,
)
from backend.api.error_handlers import UPGRADE_GATE_DOMAIN_ERRORS, raise_upgrade_gate_http
from backend.services.host_upgrade_gate import (
    ACTIVE_JOB_STATUSES as _ACTIVE_JOB_STATUSES,
    begin_host_upgrade,
    end_host_upgrade,
    hold_upgrade_gate_lease,
    session_factory_for_db,
)
from backend.services.artifact_digest import (
    ARTIFACT_KIND_CODE,
    compute_desired_artifact_digest,
    plan_convergence,
)
from backend.services.agent_version_info import finalize_hot_update_outcome
from backend.api.schemas.host import (
    HostCapabilitiesConvergeIn,
    HostCapabilitiesMatrixOut,
    HostCapabilityPolicyPutIn,
    HostCapabilityRollbackIn,
    HostCapabilityStatusOut,
    HostHotUpdatePrecheckIn,
    HostHotUpdatePrecheckOut,
    HostPaginatedResponse,
)
from backend.models.host import HostCapabilityPolicy
from backend.services.host_inventory_query import (
    HostQueryError,
    build_host_facets,
    build_host_out_readonly,
    build_host_selection_preview,
    derive_agent_installed,
    load_host_capability_summaries,
    load_host_ledger_summary,
    normalize_host_filters,
    precheck_hosts_for_hot_update,
    query_hosts_page,
    serialize_host_out_for_list,
    validate_host_projection,
    validate_host_sort_params,
)
from backend.services.host_updater import execute_hot_update, _resolve_ssh_creds, get_agent_code_version
from backend.services.run_console import RunConsole

logger = logging.getLogger(__name__)

_AGENT_SECRET_PLACEHOLDER = "change-me-in-production"


def _get_syncable_agent_secret() -> str:
    secret = os.getenv("AGENT_SECRET", "").strip()
    if not secret or secret == _AGENT_SECRET_PLACEHOLDER:
        raise HTTPException(
            status_code=409,
            detail=(
                "Local AGENT_SECRET is not configured or still using a placeholder value."
            ),
        )
    return secret



def _derive_agent_installed(h: Host) -> tuple[bool, str | None]:
    """推断 Agent 是否曾安装成功（与 ONLINE/OFFLINE 正交）。"""
    return derive_agent_installed(h)


#: #2320：desired digest 现算要对输入集全量 `os.stat` + 逐文件读（`artifact_digest`
#: 内部无 try）。控制面自身工作树在部署/checkout/清理期间会变动，stat 与 open 之间存在
#: 竞态窗口，另有权限/IO 错误 —— 那都只是「算不出一个展示用摘要」。
#: 降级通路本来就有：desired 为空 → `resolve_agent_code_sync_status` 返回 `unknown`，
#: 前端已按 `unknown` 渲染。所以这里的失败形态是 200 + unknown，而不是 500 + 整页不可用。
_DESIRED_DIGEST_COOLDOWN_SECONDS = 60.0
#: 冷却截止点（monotonic）。单写单读的 float 竞态无害：最坏多试一次。
_desired_digest_failure_until = 0.0


def _list_desired_artifact_digest() -> str:
    """列表页用的 desired code digest：**读失败即返回空串**（判据随之 unknown）。

    只吃 `OSError`——stat/open 的失败形态就是它；编程错误继续冒泡，不在这里新增一处
    静默吞咽（#739 治理的那类）。失败另记冷却窗口：成功路径的进程缓存在抛异常时不会
    写入，没有冷却的话每个轮询请求都会重跑一遍注定失败的输入集遍历，把日志与耗时
    一起放大（UI 轮询热路径）。
    """
    global _desired_digest_failure_until

    now = time.monotonic()
    if now < _desired_digest_failure_until:
        return ""
    try:
        return compute_desired_artifact_digest(kind=ARTIFACT_KIND_CODE)
    except OSError as exc:
        _desired_digest_failure_until = now + _DESIRED_DIGEST_COOLDOWN_SECONDS
        logger.warning(
            "hosts_desired_digest_failed cooldown=%.0fs err=%s "
            "hint=主机列表照常返回，代码同步判据降级 unknown（控制面工作树正在变动？）",
            _DESIRED_DIGEST_COOLDOWN_SECONDS, exc,
        )
        return ""


def _host_to_out(
    h: Host,
    *,
    db: Session | None = None,
    host_key_trust: str | None = None,
    desired_artifact_digest: str | None = None,
    now: datetime | None = None,
    ledger_device_count: int | None = None,
    ledger_latest_seen_at: datetime | None = None,
    capabilities: dict[str, Any] | None = None,
    projection: str = "full",
) -> HostOut:
    """从 ORM 对象构造 HostOut，从 host.extra 中提取 capacity/health。

    不能仅靠 HostOut.model_validate(h) —— Pydantic 不会自动从 JSON 列
    的嵌套 key 映射到顶层字段。此 helper 在 validate 后补充。

    若提供 ``db``，会一并查询 host 上的活跃 Job 列表（ADR-0021 hot-update gate）
    与在册设备台账摘要（``ledger_device_count`` / ``ledger_latest_seen_at``）。
    """
    resolved_ledger = ledger_device_count
    resolved_latest_seen = ledger_latest_seen_at
    if resolved_ledger is None and db is not None:
        resolved_ledger, resolved_latest_seen = load_host_ledger_summary(
            db, [str(h.id)]
        ).get(str(h.id), (0, None))

    out = build_host_out_readonly(
        h,
        desired_artifact_digest=desired_artifact_digest,
        now=now,
        host_key_trust=host_key_trust,
        ledger_device_count=resolved_ledger,
        ledger_latest_seen_at=resolved_latest_seen,
        capabilities=capabilities,
        projection=projection,
    )

    if db is not None:
        from backend.models.plan_run import PlanRun

        active_jobs = (
            db.query(JobInstance)
            .filter(
                JobInstance.host_id == h.id,
                JobInstance.status.in_(_ACTIVE_JOB_STATUSES),
            )
            .order_by(JobInstance.id)
            .all()
        )
        # v3: preload PlanRun 以检测 abort_requested
        pr_ids = {j.plan_run_id for j in active_jobs}
        pr_map: dict[int, Any] = {}
        if pr_ids:
            pr_rows = (
                db.query(PlanRun)
                .filter(PlanRun.id.in_(pr_ids))
                .all()
            )
            pr_map = {pr.id: pr for pr in pr_rows}

        def _abort_pending(j: JobInstance) -> bool:
            pr = pr_map.get(j.plan_run_id)
            if pr is None:
                return False
            # #2270：主体感知判据（同 jobs.py）
            return j.id in abort_pending_job_ids(pr.run_context, [(j.id, j.host_id)])

        out.active_jobs = [
            HostActiveJob(
                id=j.id,
                plan_run_id=j.plan_run_id,
                plan_id=j.plan_id,
                device_id=j.device_id,
                status=j.status,
                started_at=j.started_at,
                abort_pending=_abort_pending(j),
            )
            for j in active_jobs
        ]
        out.active_job_count = len(active_jobs)
        out.capabilities = build_host_capability_summary_map(db, h)
    return out


router = APIRouter(prefix="/api/v1/hosts", tags=["hosts"])


def _find_host_identity_conflict(
    db: Session,
    *,
    name: str | None,
    ip: str | None,
    exclude_id: str | None = None,
) -> dict | None:
    """#101: 预检 name/ip 是否被其他 host 占用，返回冲突详情（无冲突返回 None）。

    显式预检比解析 IntegrityError 更友好：能指明冲突字段与被占用者。
    IntegrityError 捕获仍保留作并发竞态兜底。
    """
    query = db.query(Host.id).filter(Host.id != exclude_id) if exclude_id else db.query(Host.id)
    if name is not None:
        owner = query.filter(Host.name == name).first()
        if owner is not None:
            return {"field": "name", "value": name, "host_id": owner.id}
    if ip is not None:
        owner = query.filter(Host.ip == ip).first()
        if owner is not None:
            return {"field": "ip", "value": ip, "host_id": owner.id}
    return None


def _identity_conflict_409(conflict: dict, *, action: str) -> HTTPException:
    field_label = "主机名" if conflict["field"] == "name" else "IP"
    return HTTPException(
        status_code=409,
        detail={
            "code": "HOST_IDENTITY_CONFLICT",
            "action": action,
            "field": conflict["field"],
            "value": conflict["value"],
            "conflicting_host_id": conflict["host_id"],
            "message": f"{field_label}已被主机 {conflict['host_id']} 使用：{conflict['value']}",
        },
    )


def _host_key_trust_label(ok: bool, reason: str) -> str:
    """#908：主机密钥信任结果的对外标签。"""
    if ok:
        return "ok"
    if "host key changed" in reason:
        return "changed"
    return f"failed: {reason}"


def _audit_host_key_replace(
    db: Session,
    host,
    ok: bool,
    reason: str,
    *,
    request: Request,
    user_id: int,
    username: str,
) -> None:
    """#908：显式换钥的审计（含新旧 SHA256 指纹，reason 内已附）。

    首次信任（ok/reason=ok）与拒绝替换不写审计——只有「确实执行了替换」才写。
    """
    if not (ok and reason.startswith("replaced ")):
        return
    record_audit(
        db,
        action="host_key_replaced",
        resource_type="host",
        resource_id=host.id,
        details={"ip": host.ip, "port": host.ssh_port or 22, "change": reason},
        user_id=user_id,
        username=username,
        request=request,
    )


@router.post("", response_model=HostOut)
def create_host(payload: HostCreate, db: Session = Depends(get_db), current_user: User = Depends(require_admin), request: Request = None):
    conflict = _find_host_identity_conflict(db, name=payload.name, ip=payload.ip)
    if conflict is not None:
        raise _identity_conflict_409(conflict, action="create")
    host_id = allocate_host_id(
        payload.ip,
        exists=lambda candidate: db.get(Host, candidate) is not None,
    )
    try:
        encrypted_password = encrypt_ssh_password(payload.ssh_password) or None
    except SshSecurityConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    host = Host(
        id=host_id,
        hostname=payload.name,
        name=payload.name,
        ip=payload.ip,
        ip_address=payload.ip,
        ssh_port=payload.ssh_port,
        ssh_user=payload.ssh_user,
        ssh_auth_type=payload.ssh_auth_type,
        ssh_key_path=payload.ssh_key_path,
        ssh_password_enc=encrypted_password,
        ssh_known_hosts_path=payload.ssh_known_hosts_path,
    )
    db.add(host)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=f"主机已存在（名称或 IP 重复）：{payload.name} / {payload.ip}",
        ) from exc
    record_audit(
        db,
        action="create",
        resource_type="host",
        resource_id=host.id,
        details={"name": host.name, "ip": host.ip,
                 "ssh_port": host.ssh_port, "ssh_auth_type": host.ssh_auth_type},
        user_id=current_user.id,
        username=current_user.username,
        request=request,
    )
    db.commit()
    db.refresh(host)

    # Best-effort ssh-keyscan so subsequent hot-update/install won't trip
    # paramiko.RejectPolicy. Failure is non-fatal — surfaced as a warning.
    # #908：既有不同主机密钥默认拒绝静默覆盖；replace_host_key 显式换钥 + 审计。
    key_ok, key_reason = trust_host_key(
        host.ip or "", host.ssh_port or 22, host.ssh_known_hosts_path or "",
        allow_replace=bool(payload.replace_host_key),
    )
    _audit_host_key_replace(
        db, host, key_ok, key_reason, request=request, user_id=current_user.id,
        username=current_user.username,
    )
    host_key_trust = _host_key_trust_label(key_ok, key_reason)
    if not key_ok:
        logger.warning("host_key_trust_failed host=%s ip=%s reason=%s", host.id, host.ip, key_reason)

    return _host_to_out(host, host_key_trust=host_key_trust)


@router.get("", response_model=Union[List[HostOut], HostPaginatedResponse])
def list_hosts(
    request: Request,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    include_retired: bool = Query(
        False, description="ADR-0038 D5：默认隐藏退役主机，显式置 true 才显示",
    ),
    status: Optional[str] = Query(
        None,
        description="连通态筛选：ONLINE | DEGRADED | OFFLINE（有效状态口径）",
    ),
    health_status: Optional[str] = Query(
        None,
        description="健康态筛选：HEALTHY | DEGRADED | UNSCHEDULABLE | unhealthy",
    ),
    sync_status: Optional[str] = Query(
        None,
        description="Agent 同步筛选：upgrade_pending (ONLINE && agent_installed && drift) | drift | matched | pending | unknown",
    ),
    usb_anomaly: Optional[bool] = Query(
        None,
        description="USB/Hub/探针故障筛选（沿用既有 3/2/1/0 优先级与退役/emptied 豁免规则）",
    ),
    mount_anomaly: Optional[bool] = Query(
        None,
        description="挂载异常筛选（空 mount_status 不计为故障）",
    ),
    q: Optional[str] = Query(
        None,
        max_length=256,
        description="空白分词 AND 搜索（覆盖主机 ID、名称、IP、健康原因、Agent 版本）",
    ),
    sort_by: Optional[str] = Query(
        None,
        description="排序字段白名单：default/priority（USB 故障优先）| id | name | devices | cpu | ram | disk | heartbeat",
    ),
    sort_dir: Optional[str] = Query(
        None,
        description="排序方向：asc | desc（所有排序均以 Host.id ASC 为尾键）",
    ),
    projection: Optional[str] = Query(
        None,
        description="响应投影：full（默认兼容完整 mount_status）或 list（裁剪完整挂载明细，仅保留摘要标量）",
    ),
    snapshot_id: Optional[str] = Query(
        None,
        max_length=64,
        description="动态排序翻页快照令牌：复用第 1 页冻结顺序切片，防跨页重复与漏项",
    ),
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    # ADR-0038 D5（不变量 1）：退役主机默认不出现在列表；详情页仍可见
    # （GET /hosts/{id} 不过滤——退役是历史终态，详情要能查退役痕迹）。
    now = datetime.now(timezone.utc)
    try:
        filters = normalize_host_filters(
            include_retired=include_retired,
            status=status,
            health_status=health_status,
            sync_status=sync_status,
            usb_anomaly=usb_anomaly,
            mount_anomaly=mount_anomaly,
            q=q,
        )
        norm_sort_by, norm_sort_dir = validate_host_sort_params(sort_by, sort_dir)
        norm_projection = validate_host_projection(projection)
    except HostQueryError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None

    # desired digest 现算一次复用（列表 N 台不重复 stat 输入集）
    # #2320：它是**展示面**判据，读失败必须降级而不是把整页打成 500。
    desired = _list_desired_artifact_digest()

    has_query_extensions = any(
        (
            filters.status is not None,
            filters.health_status is not None,
            filters.sync_status is not None,
            filters.usb_anomaly is not None,
            filters.mount_anomaly is not None,
            filters.q is not None,
            norm_sort_by is not None,
            norm_sort_dir is not None,
            snapshot_id is not None,
        )
    )
    resolved_snapshot_id: Optional[str] = None
    if not has_query_extensions:
        query = db.query(Host)
        if not include_retired:
            query = query.filter(Host.retired_at.is_(None))
        query = query.order_by(Host.id)
        total = query.count()
        hosts = query.offset(skip).limit(limit).all()
        ledger_summary = load_host_ledger_summary(db, [str(h.id) for h in hosts])
        cap_summaries = load_host_capability_summaries(db, hosts)
        items = [
            _host_to_out(
                h,
                desired_artifact_digest=desired,
                now=now,
                ledger_device_count=ledger_summary.get(str(h.id), (0, None))[0],
                ledger_latest_seen_at=ledger_summary.get(str(h.id), (0, None))[1],
                capabilities=cap_summaries.get(str(h.id), {}),
                projection=norm_projection,
            )
            for h in hosts
        ]
    else:
        items, total, resolved_snapshot_id = query_hosts_page(
            db,
            filters,
            skip=skip,
            limit=limit,
            sort_by=norm_sort_by,
            sort_dir=norm_sort_dir,
            desired_artifact_digest=desired,
            now=now,
            projection=norm_projection,
            snapshot_id=snapshot_id,
        )
    response_items: List[Any] = (
        [serialize_host_out_for_list(item) for item in items]
        if norm_projection == "list"
        else items
    )
    # 兼容旧接口：未显式传分页参数时返回数组
    if "skip" not in request.query_params and "limit" not in request.query_params:
        if norm_projection == "list":
            return JSONResponse(content=response_items)
        return items
    return HostPaginatedResponse(
        items=response_items,
        total=total,
        skip=skip,
        limit=limit,
        snapshot_id=resolved_snapshot_id,
    )


@router.get("/facets", response_model=ApiResponse[HostFacetsOut])
def get_host_facets(
    include_retired: bool = Query(False, description="是否包含已退役主机"),
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    """#496 / #4117 B2-2：独立只读 10 项 Agent host 聚合计数（不受搜索与翻页影响）。"""
    desired = _list_desired_artifact_digest()
    return ok(
        build_host_facets(
            db,
            include_retired=include_retired,
            desired_artifact_digest=desired,
            now=datetime.now(timezone.utc),
        )
    )


@router.post("/selection-preview", response_model=ApiResponse[HostSelectionPreviewOut])
def preview_host_selection(
    payload: HostSelectionPreviewIn,
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    """#496 / #4117 B2-2：跨页主机批量选择预览（只读，冻结匹配 host_id 与操作计数）。"""
    try:
        filters = normalize_host_filters(
            include_retired=payload.include_retired,
            status=payload.status,
            health_status=payload.health_status,
            sync_status=payload.sync_status,
            usb_anomaly=payload.usb_anomaly,
            mount_anomaly=payload.mount_anomaly,
            q=payload.q,
        )
    except HostQueryError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    desired = _list_desired_artifact_digest()
    return ok(
        build_host_selection_preview(
            db,
            filters,
            desired_artifact_digest=desired,
            now=datetime.now(timezone.utc),
        )
    )


@router.post("/hot-update-precheck", response_model=ApiResponse[HostHotUpdatePrecheckOut])
def precheck_host_hot_update_batch(
    payload: HostHotUpdatePrecheckIn,
    db: Session = Depends(get_db),
    _current_user: User = Depends(require_admin),
):
    """安全批量热更新预检（只读）：单请求判定多台主机的可热更新与跳过原因，消除前端 2N 扇出。"""
    result = precheck_hosts_for_hot_update(db, payload.host_ids)
    return ok(HostHotUpdatePrecheckOut.model_validate(result))


@router.get("/{host_id}", response_model=HostOut)
def get_host(host_id: str, db: Session = Depends(get_db), _current_user: User = Depends(get_current_active_user)):
    now = datetime.now(timezone.utc)
    host = db.get(Host, host_id)
    if not host:
        raise HTTPException(status_code=404, detail="host not found")
    return _host_to_out(host, db=db, now=now)


@router.put("/{host_id}", response_model=HostOut)
def update_host(
    host_id: str,
    payload: HostUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
    request: Request = None,
):
    """更新主机信息。

    #950: 只写请求中显式提交的字段（model_fields_set）。编辑表单仅改名称
    时不提交认证字段——复用 HostCreate 的默认值（password/None）会把既有
    密钥认证配置清掉。ssh_password 保持「提交且非空才更新」的密码语义。
    """
    host = db.get(Host, host_id)
    if not host:
        raise HTTPException(status_code=404, detail="host not found")

    fields = payload.model_fields_set
    new_name = payload.name if "name" in fields else host.name
    new_ip = payload.ip if "ip" in fields else host.ip
    conflict = _find_host_identity_conflict(
        db, name=new_name, ip=new_ip, exclude_id=host.id,
    )
    if conflict is not None:
        raise _identity_conflict_409(conflict, action="update")

    old_ip = host.ip
    old_port = host.ssh_port
    if "name" in fields:
        host.name = payload.name
        host.hostname = payload.name
    if "ip" in fields:
        host.ip = payload.ip
        host.ip_address = payload.ip
    if "ssh_port" in fields:
        host.ssh_port = payload.ssh_port
    if "ssh_user" in fields:
        host.ssh_user = payload.ssh_user
    if "ssh_auth_type" in fields:
        host.ssh_auth_type = payload.ssh_auth_type
    if "ssh_key_path" in fields:
        host.ssh_key_path = payload.ssh_key_path
    if "ssh_known_hosts_path" in fields:
        host.ssh_known_hosts_path = payload.ssh_known_hosts_path
    if "ssh_password" in fields and payload.ssh_password is not None:
        try:
            host.ssh_password_enc = encrypt_ssh_password(payload.ssh_password) or None
        except SshSecurityConfigError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    record_audit(
        db,
        action="update",
        resource_type="host",
        resource_id=host.id,
        details={"name": host.name, "ip": host.ip},
        user_id=current_user.id,
        username=current_user.username,
        request=request,
    )
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=f"主机名或 IP 与其他主机冲突：{new_name} / {new_ip}",
        ) from exc
    db.refresh(host)

    # Re-scan host key only when IP or port actually changed.
    # #908：换钥需显式确认（payload.replace_host_key），自动覆盖可审计。
    host_key_trust = None
    if host.ip != old_ip or host.ssh_port != old_port:
        key_ok, key_reason = trust_host_key(
            host.ip or "", host.ssh_port or 22, host.ssh_known_hosts_path or "",
            allow_replace=bool(payload.replace_host_key),
        )
        _audit_host_key_replace(
            db, host, key_ok, key_reason, request=request,
            user_id=current_user.id, username=current_user.username,
        )
        host_key_trust = _host_key_trust_label(key_ok, key_reason)
        if not key_ok:
            logger.warning("host_key_trust_failed host=%s ip=%s reason=%s", host.id, host.ip, key_reason)

    return _host_to_out(host, host_key_trust=host_key_trust)


@router.delete("/{host_id}")
def delete_host(
    host_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
    request: Request = None,
):
    """删除主机记录。仅 admin。

    #796/#937: 有历史依赖即 409 保数据——ONLINE、活跃 Job、历史 Job、
    设备或 PlanRunHost 投影任一存在都拒绝，不做 FK CASCADE 静默清空。
    """
    host = db.get(Host, host_id)
    if not host:
        raise HTTPException(status_code=404, detail="host not found")

    if host.status == "ONLINE":
        raise HTTPException(
            status_code=409,
            detail="主机当前 ONLINE，请先停止 Agent 服务再删除",
        )

    # 检查活跃 Job
    active_jobs = (
        db.query(JobInstance)
        .filter(
            JobInstance.host_id == host_id,
            JobInstance.status.in_(_ACTIVE_JOB_STATUSES),
        )
        .count()
    )
    if active_jobs > 0:
        raise HTTPException(
            status_code=409,
            detail=f"主机有 {active_jobs} 个活跃 Job，请先 abort 再删除",
        )

    # #937: 历史依赖预检——Host 删除会经 FK CASCADE 静默清空 job/device/
    # plan_run_host 历史（#796 同族），或撞 step_trace.job_id（无 ondelete）
    # 变 500。策略：有历史即 409 保数据，运维先显式归档/迁移。
    job_history = (
        db.query(JobInstance).filter(JobInstance.host_id == host_id).count()
    )
    if job_history > 0:
        raise HTTPException(
            status_code=409,
            detail=(
                f"主机有 {job_history} 条历史 Job 记录，删除会清空执行历史；"
                "请先归档/清理后再删除"
            ),
        )
    device_count = (
        db.query(Device).filter(Device.host_id == host_id).count()
    )
    if device_count > 0:
        raise HTTPException(
            status_code=409,
            detail=f"主机下仍有 {device_count} 台设备，请先移除或迁移设备",
        )
    from backend.models.plan_run import PlanRunHost

    prh_count = (
        db.query(PlanRunHost).filter(PlanRunHost.host_id == host_id).count()
    )
    if prh_count > 0:
        raise HTTPException(
            status_code=409,
            detail=f"主机有 {prh_count} 条执行投影记录，请先清理关联 Run 后再删除",
        )

    record_audit(
        db,
        action="delete",
        resource_type="host",
        resource_id=host.id,
        details={"name": host.name, "ip": host.ip},
        user_id=current_user.id,
        username=current_user.username,
        request=request,
    )
    db.delete(host)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="主机仍被其它记录引用，不可硬删除（请先清理关联数据）",
        ) from exc
    return {"ok": True, "host_id": host_id, "message": "host deleted"}


@router.post("/{host_id}/retire", response_model=HostOut)
def retire_host_endpoint(
    host_id: str,
    payload: HostRetireIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """ADR-0038 D2：主机退役（admin + 审计）。

    前置 Cordon：无活跃 Job、无在途 PlanRun 引用（含 QUEUED）；`status` 不进
    前置（离线主机同样可退役）。幂等：重复调用返回当前退役态。退役不改写
    历史行、不删设备/租约（不变量 2），默认列表/派发的过滤在 ③/④ 落地。
    """
    host = retire_host(
        db,
        host_id=host_id,
        reason=payload.retire_reason,
        actor_id=current_user.id,
        actor_username=current_user.username,
        request=request,
    )
    return _host_to_out(host, db=db)


@router.post("/{host_id}/unretire", response_model=HostOut)
def unretire_host_endpoint(
    host_id: str,
    payload: HostUnretireIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """ADR-0038 D2：解除退役（admin + 审计；无前置）。

    写回语义：清 `retired_at`；`retired_by`/`retire_reason` 保留为最近一次
    退役痕迹。幂等：对在用主机调用返回原状态。
    """
    host = unretire_host(
        db,
        host_id=host_id,
        reason=payload.retire_reason,
        actor_id=current_user.id,
        actor_username=current_user.username,
        request=request,
    )
    return _host_to_out(host, db=db)


@router.post("/{host_id}/device-intent", response_model=HostOut)
def set_device_intent_endpoint(
    host_id: str,
    payload: HostDeviceIntentIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """ADR-0038 v0.3 D9.4：置位设备面意图「已由人工处置」（admin + 审计）。

    置位后设备面告警（StabilityHostUsbBlind / StabilityHostAdbOfflineConcentration）
    由规则侧 unless 豁免（D9.3）；原始 reason/设备行照常上报，不隐藏数据。
    互斥（D9.2）：退役机 409；不挡派发/认领（D9.6）。幂等：重复置位原样返回。
    """
    host = set_device_intent(
        db,
        host_id=host_id,
        reason=payload.reason,
        actor_id=current_user.id,
        actor_username=current_user.username,
        request=request,
    )
    return _host_to_out(host, db=db)


@router.delete("/{host_id}/device-intent", response_model=HostOut)
def clear_device_intent_endpoint(
    host_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
    reason: str = Query(default="", max_length=512),
):
    """ADR-0038 v0.3 D9.4：清除设备面意图（admin + 审计；清除即解除豁免）。

    写回语义：清 ``emptied_at``；``emptied_by``/``emptied_reason`` 保留为最近
    一次置位痕迹（与 unretire 同惯例，历史在 audit_logs）。幂等：无意图主机
    调用原样返回。可选 ``?reason=`` 并入清除动作的同一条审计（空操作不写）。
    """
    host = clear_device_intent(
        db,
        host_id=host_id,
        actor_id=current_user.id,
        actor_username=current_user.username,
        request=request,
        reason=reason or None,
    )
    return _host_to_out(host, db=db)


@router.patch("/{host_id}/watcher-admin-state", response_model=HostOut)
def update_host_watcher_admin_state(
    host_id: str,
    payload: HostWatcherAdminStatePatch,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
    request: Request = None,
):
    host = db.get(Host, host_id)
    if not host:
        raise HTTPException(status_code=404, detail="host not found")

    # ADR-0038 D5：watcher 切换属执行/配置类动作，退役主机拒绝（先解除退役）
    if host.retired_at is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "HOST_RETIRED",
                "message": (
                    f"Host {host_id} is retired; unretire it before toggling "
                    "watcher admin state (ADR-0038 D5)."
                ),
            },
        )

    host.watcher_admin_active = payload.watcher_admin_active
    record_audit(
        db,
        action="update_watcher_admin_state",
        resource_type="host",
        resource_id=host.id,
        details={"watcher_admin_active": payload.watcher_admin_active},
        user_id=current_user.id,
        username=current_user.username,
        request=request,
    )
    db.commit()
    db.refresh(host)
    return _host_to_out(host)


def _apply_blocked_creds_outcomes(
    outcomes: dict[str, dict[str, Any]],
    targets: list[str],
    *,
    error_code: str,
    missing_items: list[str],
    message: str,
) -> tuple[str, dict[str, dict[str, Any]]]:
    updated = {k: dict(v) for k, v in outcomes.items()}
    for cid in targets:
        cur = dict(updated.get(cid) or {"capability_id": cid, "target_state": "enabled"})
        cur.update(
            {
                "status": "blocked",
                "error_code": error_code,
                "missing_items": list(missing_items),
                "message": message,
            }
        )
        updated[cid] = cur
    statuses = {str(v.get("status")) for v in updated.values()}
    if "converged" in statuses or "disabled_by_policy" in statuses:
        overall = "partial_failed"
    else:
        overall = "blocked"
    return overall, updated


def _apply_in_progress_outcomes(
    outcomes: dict[str, dict[str, Any]],
    targets: list[str],
) -> tuple[str, dict[str, dict[str, Any]]]:
    updated = {k: dict(v) for k, v in outcomes.items()}
    for cid in targets:
        cur = dict(updated.get(cid) or {"capability_id": cid, "target_state": "enabled"})
        cur.update(
            {
                "status": "in_progress",
                "error_code": None,
                "message": "convergence started in RunConsole",
            }
        )
        updated[cid] = cur
    return "in_progress", updated


def _raise_capability_http(exc: CapabilityServiceError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=exc.to_detail()) from None


@router.post("/{host_id}/hot-update")
def host_hot_update(
    host_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
    abort_running_jobs: bool = Query(
        False,
        description=(
            "ADR-0021: 当 host 上有 RUNNING/PENDING Job 时, 默认拒绝热更新 (409). "
            "传 ?abort_running_jobs=true 串联 abort 流程: "
            "释放租约 → 等 Agent 自然退出 (≤45s) → 执行热更新."
        ),
    ),
    sync_agent_secret: bool = Query(
        False,
        description="可选: 同步本机后端 AGENT_SECRET 到远端 Agent .env。",
    ),
    force: bool = Query(
        False,
        description=(
            "ADR-0040 D3: 跳过 digest no-op 判定强制 agent-code 全量部署（运维逃生阀，"
            "审计留痕 outcome=deployed；D8 起 host-resources 层已退役、不再下发）。"
        ),
    ),
    code_only: bool = Query(
        False,
        description="ADR-0071 §2.1: 显式代码专用模式，跳过主机能力前置检查与收敛。",
    ),
):
    """热更新：同步 Agent 代码到目标主机并重启服务，同时按策略收敛主机能力前置（ADR-0071）。"""
    host = db.get(Host, host_id)
    if not host:
        raise HTTPException(status_code=404, detail="host not found")

    if host.status != "ONLINE":
        raise HTTPException(
            status_code=409,
            detail=f"Host is {host.status}, hot-update requires ONLINE status",
        )

    if not host.ip:
        raise HTTPException(
            status_code=400,
            detail="Host has no IP address configured",
        )

    if host.retired_at is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "HOST_RETIRED",
                "message": (
                    f"Host {host_id} is retired; unretire it before hot-update "
                    "(ADR-0038 D5)."
                ),
            },
        )

    plan = plan_convergence(host, force=force)
    cap_plan = (
        None
        if code_only
        else evaluate_host_capabilities_plan(db, host, explicit_request=False)
    )
    needs_cap_converge = bool(cap_plan is not None and cap_plan.needs_converge)

    # ── 代码已对齐且无需进入 RunConsole 收敛能力（零窗口分支 / 无 ID 阻塞分支）──
    if plan.converged and plan.no_op_result is not None:
        if code_only:
            finalize_hot_update_outcome(
                db,
                host,
                plan.no_op_result,
                entry="ui_api",
                user_id=current_user.id if current_user else None,
                username=current_user.username if current_user else None,
            )
            return {
                "ok": True,
                "host_id": host_id,
                "converged": False,
                "code_status": "matched",
                "capability_status": "skipped",
                "capability_console_run_id": None,
                "capability_room": None,
                "capability_outcomes": {},
                "reason": plan.no_op_result["reason"],
                "message": plan.no_op_result["message"],
                "duration_ms": plan.no_op_result["duration_ms"],
                "artifact_digest": plan.code_digest,
                "code_version": get_agent_code_version(),
                "abort_summary": None,
            }

        assert cap_plan is not None
        if not needs_cap_converge:
            finalize_hot_update_outcome(
                db,
                host,
                plan.no_op_result,
                entry="ui_api",
                user_id=current_user.id if current_user else None,
                username=current_user.username if current_user else None,
            )
            cap_status = cap_plan.capability_status
            active_cid = (
                cap_plan.active_console_run_id if cap_status == "in_progress" else None
            )
            overall_converged = cap_status in ("converged", "disabled_by_policy")
            return {
                "ok": True,
                "host_id": host_id,
                "converged": overall_converged,
                "code_status": "matched",
                "capability_status": cap_status,
                "capability_console_run_id": active_cid,
                "capability_room": f"console:{active_cid}" if active_cid else None,
                "capability_outcomes": cap_plan.capability_outcomes,
                "reason": plan.no_op_result["reason"],
                "message": plan.no_op_result["message"],
                "duration_ms": plan.no_op_result["duration_ms"],
                "artifact_digest": plan.code_digest,
                "code_version": get_agent_code_version(),
                "abort_summary": None,
            }

        # code_status == "matched" 且需要收敛能力：先核管理通道凭据（缺凭据走 HTTP 200 无 ID 阻塞/部分失败）
        creds_ok, missing_items, _http_st, creds_msg = check_management_credentials(host)
        if not creds_ok:
            cap_status, cap_outcomes = _apply_blocked_creds_outcomes(
                cap_plan.capability_outcomes,
                cap_plan.converge_targets,
                error_code="MISSING_MANAGEMENT_CREDS",
                missing_items=missing_items,
                message=creds_msg,
            )
            finalize_hot_update_outcome(
                db,
                host,
                {**plan.no_op_result, "converged": False},
                entry="ui_api",
                user_id=current_user.id if current_user else None,
                username=current_user.username if current_user else None,
            )
            return {
                "ok": True,
                "host_id": host_id,
                "converged": False,
                "code_status": "matched",
                "capability_status": cap_status,
                "capability_console_run_id": None,
                "capability_room": None,
                "capability_outcomes": cap_outcomes,
                "reason": plan.no_op_result["reason"],
                "message": creds_msg,
                "duration_ms": plan.no_op_result["duration_ms"],
                "artifact_digest": plan.code_digest,
                "code_version": get_agent_code_version(),
                "abort_summary": None,
            }

    # ── 需要进入 host_upgrade_gate 维护窗口（code_drift 或 needs_cap_converge）──
    holder = f"ui:{current_user.username if current_user else 'api'}:{uuid.uuid4().hex[:8]}"
    try:
        gate = begin_host_upgrade(
            db,
            host_id,
            holder=holder,
            abort_running_jobs=abort_running_jobs,
            triggered_by=current_user.username if current_user else "api",
            audit_user_id=current_user.id if current_user else None,
            audit_username=current_user.username if current_user else None,
        )
    except UPGRADE_GATE_DOMAIN_ERRORS as exc:
        raise_upgrade_gate_http(host_id, exc)

    aborted_summary = gate["aborted_summary"]
    handoff_to_runconsole = False
    lease_entered = False
    code_version = get_agent_code_version()
    result: dict[str, Any]
    code_status: str

    try:
        if not plan.converged:
            try:
                creds, _migrated = resolve_host_ssh_credentials(
                    host, inventory_lookup=_resolve_ssh_creds,
                )
            except SshSecurityConfigError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            if not creds.password and not creds.key_path:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Host has no SSH credentials configured and is not found "
                        "in Ansible inventory. Set ssh_password or ssh_key_path via "
                        "PUT /api/v1/hosts/{host_id}."
                    ),
                )

            agent_secret = _get_syncable_agent_secret() if sync_agent_secret else ""

            record_audit(
                db,
                action="hot_update",
                resource_type="host",
                resource_id=None,
                details={
                    "host_id": host_id,
                    "ip": host.ip,
                    "abort_running_jobs": abort_running_jobs,
                    "sync_agent_secret": sync_agent_secret,
                    "force": force,
                    "code_only": code_only,
                    "aborted_jobs": (
                        aborted_summary["aborted_jobs"] if aborted_summary else []
                    ),
                    "code_version": code_version,
                },
                user_id=current_user.id if current_user else None,
                username=current_user.username if current_user else None,
            )
            db.commit()

            try:
                if not needs_cap_converge:
                    lease_entered = True
                    with hold_upgrade_gate_lease(db, host_id, holder) as keeper:
                        if keeper.lease_lost or keeper.limit_reached:
                            raise HostMaintenanceConflict(
                                f"host {host_id} maintenance window lease lost before hot-update"
                            )
                        result = execute_hot_update(
                            host_ip=host.ip or "",
                            ssh_port=host.ssh_port or 22,
                            ssh_user=creds.user,
                            ssh_password=creds.password,
                            ssh_key_path=creds.key_path,
                            known_hosts_path=creds.known_hosts_path,
                            sync_agent_secret=sync_agent_secret,
                            agent_secret=agent_secret,
                            code_version=code_version,
                            artifact_digest=plan.code_digest,
                            code_drift=plan.code_drift,
                        )
                else:
                    # 需要无缝移交同一 holder 给后续 RunConsole：同步阶段只启 keeper，不释放窗口。
                    keeper = start_maintenance_lease_keeper(
                        host_id=host_id,
                        holder=holder,
                        session_factory=session_factory_for_db(db),
                    )
                    try:
                        if keeper.lease_lost or keeper.limit_reached:
                            raise HostMaintenanceConflict(
                                f"host {host_id} maintenance window lease lost before hot-update"
                            )
                        result = execute_hot_update(
                            host_ip=host.ip or "",
                            ssh_port=host.ssh_port or 22,
                            ssh_user=creds.user,
                            ssh_password=creds.password,
                            ssh_key_path=creds.key_path,
                            known_hosts_path=creds.known_hosts_path,
                            sync_agent_secret=sync_agent_secret,
                            agent_secret=agent_secret,
                            code_version=code_version,
                            artifact_digest=plan.code_digest,
                            code_drift=plan.code_drift,
                        )
                    finally:
                        keeper.stop()
                        db.expire_all()
                    if keeper.lease_lost or keeper.limit_reached:
                        raise HostMaintenanceConflict(
                            f"host {host_id} maintenance window lease lost during hot-update"
                        )
            except HostMaintenanceConflict as exc:
                lease_err_result = {
                    "ok": False,
                    "message": f"maintenance window lease lost: {exc}",
                }
                finalize_hot_update_outcome(
                    db,
                    host,
                    lease_err_result,
                    entry="ui_api",
                    code_version=code_version,
                    user_id=current_user.id if current_user else None,
                    username=current_user.username if current_user else None,
                )
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "HOST_MAINTENANCE_LEASE_LOST",
                        "message": str(exc),
                    },
                ) from None

            finalize_hot_update_outcome(
                db,
                host,
                result,
                entry="ui_api",
                code_version=code_version,
                user_id=current_user.id if current_user else None,
                username=current_user.username if current_user else None,
            )

            if not result["ok"]:
                raise HTTPException(status_code=502, detail=result["message"])
            code_status = "updated"
        else:
            # code_status == "matched"，但 needs_cap_converge == True
            assert plan.no_op_result is not None
            result = dict(plan.no_op_result)
            code_status = "matched"
            finalize_hot_update_outcome(
                db,
                host,
                {**plan.no_op_result, "converged": False},
                entry="ui_api",
                code_version=code_version,
                user_id=current_user.id if current_user else None,
                username=current_user.username if current_user else None,
            )

        # ── 能力层评估 / 异步 RunConsole 收敛（移交同一 holder）──
        cap_console_run_id: Optional[str] = None
        cap_room: Optional[str] = None
        if code_only:
            cap_status = "skipped"
            cap_outcomes: dict[str, dict[str, Any]] = {}
        elif not needs_cap_converge:
            assert cap_plan is not None
            cap_status = cap_plan.capability_status
            cap_outcomes = cap_plan.capability_outcomes
        else:
            assert cap_plan is not None
            creds_ok, missing_items, _http_st, creds_msg = check_management_credentials(host)
            if not creds_ok:
                cap_status, cap_outcomes = _apply_blocked_creds_outcomes(
                    cap_plan.capability_outcomes,
                    cap_plan.converge_targets,
                    error_code="MISSING_MANAGEMENT_CREDS",
                    missing_items=missing_items,
                    message=creds_msg,
                )
            else:
                started = start_capability_runconsole(
                    host_id,
                    capabilities=cap_plan.converge_targets,
                    action="converge",
                    initiated_by=current_user.username if current_user else None,
                    gate_holder=holder,
                )
                if started.get("ok"):
                    handoff_to_runconsole = True
                    cap_console_run_id = started["console_run_id"]
                    cap_room = started["room"]
                    cap_status, cap_outcomes = _apply_in_progress_outcomes(
                        cap_plan.capability_outcomes,
                        cap_plan.converge_targets,
                    )
                elif started.get("code") in (
                    "MISSING_MANAGEMENT_CREDS",
                    "MISSING_POLICY",
                    "USBNET_GRANT_KEY_NOT_CONFIGURED",
                ):
                    cap_status, cap_outcomes = _apply_blocked_creds_outcomes(
                        cap_plan.capability_outcomes,
                        cap_plan.converge_targets,
                        error_code=str(started["code"]),
                        missing_items=list(started.get("missing_items") or []),
                        message=str(started.get("message") or ""),
                    )
                elif started.get("code") == "CAPABILITY_CONVERGE_BUSY":
                    cap_console_run_id = started.get("console_run_id")
                    cap_room = f"console:{cap_console_run_id}" if cap_console_run_id else None
                    cap_status, cap_outcomes = _apply_in_progress_outcomes(
                        cap_plan.capability_outcomes,
                        cap_plan.converge_targets,
                    )
                else:
                    cap_status, cap_outcomes = _apply_blocked_creds_outcomes(
                        cap_plan.capability_outcomes,
                        cap_plan.converge_targets,
                        error_code=str(started.get("code") or "CAPABILITY_CONVERGE_FAILED"),
                        missing_items=list(started.get("missing_items") or []),
                        message=str(started.get("message") or "capability convergence failed"),
                    )
                    if "converged" not in {v.get("status") for v in cap_outcomes.values()}:
                        cap_status = "partial_failed"
    finally:
        if not lease_entered and not handoff_to_runconsole:
            end_host_upgrade(db, host_id, holder)

    if handoff_to_runconsole and cap_console_run_id and cap_plan is not None:
        record_audit(
            db,
            action="host_capability_converge_request",
            resource_type="host",
            resource_id=host_id,
            details={
                "host_id": host_id,
                "action": "converge",
                "entry": "hot_update",
                "capabilities": cap_plan.converge_targets,
                "console_run_id": cap_console_run_id,
            },
            user_id=current_user.id if current_user else None,
            username=current_user.username if current_user else None,
        )
        db.commit()

    code_converged = (code_status == "matched") or (
        code_status == "updated" and bool(result.get("converged"))
    )
    overall_converged = code_converged and cap_status in ("converged", "disabled_by_policy")

    return {
        "ok": True,
        "host_id": host_id,
        "converged": overall_converged,
        "code_status": code_status,
        "capability_status": cap_status,
        "capability_console_run_id": cap_console_run_id,
        "capability_room": cap_room,
        "capability_outcomes": cap_outcomes,
        "reason": result.get("reason", ""),
        "message": result["message"],
        "duration_ms": result.get("duration_ms"),
        "artifact_digest": result.get("artifact_digest", ""),
        "deps_refreshed": result.get("deps_refreshed", False),
        "env_keys_synced": result.get("env_keys_synced", []),
        "env_paths_missing": result.get("env_paths_missing", {}),
        "env_keys_retired": result.get("env_keys_retired", []),
        "code_version": result.get("code_version", code_version),
        "priv_mode": result.get("priv_mode", "unknown"),
        "abort_summary": aborted_summary,
    }


def _start_gated_runconsole(
    db: Session,
    *,
    host_id: str,
    holder_prefix: str,
    current_user: Optional[User],
    starter: Callable[..., dict],
    already_in_progress_msg: str,
    **starter_kwargs: Any,
) -> dict:
    """Acquire ``host_upgrade_gate`` and launch a RunConsole op, releasing on startup failure."""
    username = current_user.username if current_user else "api"
    holder = f"{holder_prefix}:{username}:{uuid.uuid4().hex[:8]}"
    try:
        begin_host_upgrade(
            db,
            host_id,
            holder=holder,
            abort_running_jobs=False,
            triggered_by=username,
            audit_user_id=current_user.id if current_user else None,
            audit_username=current_user.username if current_user else None,
        )
    except UPGRADE_GATE_DOMAIN_ERRORS as exc:
        raise_upgrade_gate_http(host_id, exc)

    initiated_by = current_user.username if current_user else None
    try:
        started = starter(
            host_id,
            initiated_by=initiated_by,
            gate_holder=holder,
            **starter_kwargs,
        )
    except Exception:
        end_host_upgrade(db, host_id, holder)
        raise
    if not started.get("ok"):
        end_host_upgrade(db, host_id, holder)
        msg = started.get("message", "start failed")
        if msg == already_in_progress_msg:
            cid = started.get("console_run_id")
            raise HTTPException(
                status_code=409,
                detail={
                    "message": msg,
                    "console_run_id": cid,
                    "room": f"console:{cid}" if cid else None,
                },
            )
        raise HTTPException(status_code=400, detail=msg)
    return started


@router.post("/{host_id}/install")
def host_install_agent(
    host_id: str,
    payload: HostInstallIn | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """触发 Agent 首次安装（ansible-playbook install_agent.yml，RunConsole 承载，ADR-0044）。

    自动检测控制平面 ansible-playbook + sshpass 是否可用；缺失则 501。
    安装脚本为非交互模式，回连地址取自控制面 STP_AGENT_INSTALL_API_URL；
    未配置或非法时返回 400（不启动 ansible，避免半个运行）。
    装完 install_agent.sh 自动落 sudoers.d：NOPASSWD 只授提权 wrapper
    /usr/local/sbin/stp-agent-priv + 固定服务 systemctl（ADR-0037/#1250）。
    """
    import shutil

    missing = [
        cmd for cmd in ("ansible-playbook", "sshpass")
        if not shutil.which(cmd)
    ]
    if missing:
        raise HTTPException(
            status_code=501,
            detail=(
                f"Agent 首次安装缺少依赖：{', '.join(missing)}。"
                f"控制平面请执行：apt install ansible-core sshpass。"
                f"或改用 CLI: ansible-playbook tools/ansible/playbooks/install_agent.yml"
            ),
        )

    host = db.get(Host, host_id)
    if not host:
        raise HTTPException(status_code=404, detail="host not found")
    if not host.ip:
        raise HTTPException(status_code=400, detail="Host has no IP address configured")
    # ADR-0038 D5：安装属执行/配置类动作，退役主机拒绝（先解除退役）
    if host.retired_at is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "HOST_RETIRED",
                "message": (
                    f"Host {host_id} is retired; unretire it before agent install "
                    "(ADR-0038 D5)."
                ),
            },
        )

    install_options = (
        payload.install_options.model_dump(exclude_none=True)
        if payload and payload.install_options
        else None
    )
    # 配置/参数类失败在启动前拦下：RunConsole 已开始时才报错会留下半程安装。
    problem = install_request_problem(install_options)
    if problem:
        raise HTTPException(
            status_code=400,
            detail={"code": "AGENT_INSTALL_NOT_CONFIGURED", "message": problem},
        )

    existing_install_cid = get_active_install_console_id(host_id)
    if existing_install_cid:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "install already in progress",
                "console_run_id": existing_install_cid,
                "room": f"console:{existing_install_cid}",
            },
        )

    started = _start_gated_runconsole(
        db,
        host_id=host_id,
        holder_prefix="install",
        current_user=current_user,
        starter=start_install_agent_runconsole,
        already_in_progress_msg="install already in progress",
        install_options=install_options,
    )

    console_run_id = started["console_run_id"]
    room = started["room"]

    # ADR-0044 D3：持久证据是审计（append-only），**不是** host.extra——
    # 心跳会按 allowlist 重建 extra，任何控制面侧裸键都会在 ~20s 内被静默抹掉（238 现场实测）。
    record_audit(
        db,
        action="install_agent_request",
        resource_type="host",
        resource_id=host_id,
        details={
            "host_id": host_id,
            "ip": host.ip,
            # 哪个控制面入口写进 Agent .env（站点归属证据，非秘密）
            "agent_api_url": normalize_install_api_url(),
            "install_options": install_options or {},
            "console_run_id": console_run_id,
        },
        user_id=current_user.id if current_user else None,
        username=current_user.username if current_user else None,
    )
    db.commit()

    # ADR-0044 D2：安装由 RunConsole 自持（执行/串行/日志/取消/终态），不再入队等待它的
    # SAQ 作业——作业窗口（900s）曾把慢而健康的安装判成失败（#2220）。终态由 console 的
    # on_complete 落审计（D3），状态查询见 /install/status（D4）。
    return {
        "ok": True,
        "host_id": host_id,
        "console_run_id": console_run_id,
        "room": room,
        "log_path": str(RunConsole.instance().log_file_path(console_run_id)),
        "status": "running",
        "message": "Agent 安装已启动，实时日志见 RunConsole",
    }


_INSTALL_STATUS_BY_CONSOLE = {
    None: "idle",
    "RUNNING": "running",
    "SUCCESS": "succeeded",
    "FAILED": "failed",
    "CANCELED": "canceled",
}


def _install_status_summary(console_status: str | None, found: bool, has_run: bool) -> str:
    """把 console 终态折成稳定摘要（ADR-0044 D4）。

    三态要分清：`idle`（这台主机没有安装运行记录）、`lost`（有运行记录但没落结果——
    控制面重启或结果未及落库，调用方按取消处理）、以及 console 自己的终态。
    """
    if not has_run:
        return "idle"
    if not found:
        return "lost"
    return _INSTALL_STATUS_BY_CONSOLE.get(console_status, "unknown")


def _latest_console_audits(
    db: Session, host_id: str, request_action: str, outcome_action: str
) -> tuple[Any, Any]:
    """最近一次「请求」/最近一次「结果」审计（ADR-0044 D3：审计是持久证据）。

    「持久」的视界（ADR-0050 丙案）：审计保留期视界内——`install_agent*` 与
    `ensure_flash_prereqs*` 均落 business 默认桶（默认 90d，
    AUDIT_LOG_BUSINESS_RETENTION_DAYS 可调）。视界外的运行不再可回溯，
    本函数读空 → 状态按「无运行」派生。

    按 (timestamp, id) 排序取最新——同一秒内产生的两条也要稳定可比（id 单调）。
    """
    def _latest(action: str) -> Any:
        return (
            db.query(AuditLog)
            .filter(AuditLog.action == action, AuditLog.resource_id == host_id)
            .order_by(AuditLog.timestamp.desc(), AuditLog.id.desc())
            .first()
        )

    return _latest(request_action), _latest(outcome_action)


def _latest_install_audits(db: Session, host_id: str) -> tuple[Any, Any]:
    """最近一次安装请求 / 最近一次安装结果（ADR-0044 D3）。"""
    return _latest_console_audits(db, host_id, "install_agent_request", "install_agent")


def _outcome_console_status(details: dict[str, Any]) -> str:
    """结果审计 → console 口径的终态（旧记录没有 console_status 字段时按 ok/rc 还原）。"""
    recorded = str(details.get("console_status") or "")
    if recorded:
        return recorded
    if details.get("ok"):
        return "SUCCESS"
    return "CANCELED" if details.get("rc") in (-9, -15) else "FAILED"


@router.get("/{host_id}/install/status")
def host_install_status(
    host_id: str,
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    """查询 Agent 首次安装状态（ADR-0044 D4：以 RunConsole 为唯一状态来源）。

    `console_found=false` 表示运行记录已不在（控制面重启或终态保留期到期），
    调用方应按「取消」而不是「失败」处理——那是进程生命周期边界，不是脚本失败。
    """
    active_run_id = get_active_install_console_id(host_id)
    if active_run_id:
        snapshot = install_outcome_snapshot(active_run_id)
        console_status = snapshot.get("status")
        return {
            "host_id": host_id,
            "status": _install_status_summary(console_status, bool(snapshot["found"]), True),
            "console_run_id": active_run_id,
            "console_status": console_status,
            "console_found": bool(snapshot["found"]),
            "exit_code": snapshot.get("exit_code"),
            "room": f"console:{active_run_id}",
            "log_path": snapshot.get("log_path"),
        }

    # 没有活动运行：回放审计里的最近一次安装（ADR-0044 D4 二级/三级）。
    request_row, outcome_row = _latest_install_audits(db, host_id)
    if request_row is None:
        return {
            "host_id": host_id,
            "status": _install_status_summary(None, False, False),
            "console_run_id": None,
            "console_status": None,
            "console_found": False,
            "exit_code": None,
            "room": None,
            "log_path": None,
        }
    request_details = dict(request_row.details or {})
    started_run_id = request_details.get("console_run_id")
    if outcome_row is not None and outcome_row.timestamp >= request_row.timestamp:
        details = dict(outcome_row.details or {})
        console_status = _outcome_console_status(details)
        run_id = details.get("console_run_id") or started_run_id
        return {
            "host_id": host_id,
            "status": _install_status_summary(console_status, True, True),
            "console_run_id": run_id,
            "console_status": console_status,
            "console_found": False,
            "exit_code": details.get("rc"),
            "room": None,
            "log_path": details.get("log_path")
            or (str(RunConsole.instance().log_file_path(run_id)) if run_id else None),
        }
    # 有请求、没有更新的结果 → lost（控制面重启 / 结果未及落库）。
    return {
        "host_id": host_id,
        "status": _install_status_summary(None, False, True),
        "console_run_id": started_run_id,
        "console_status": None,
        "console_found": False,
        "exit_code": None,
        "room": None,
        "log_path": (
            str(RunConsole.instance().log_file_path(started_run_id)) if started_run_id else None
        ),
    }


@router.post("/{host_id}/install/cancel")
def host_install_cancel(
    host_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """取消在跑的 Agent 安装（RunConsole 进程组 kill）；取消 ≠ 失败（#2255 / ADR-0044）。

    现场缺口：目标机侧 sshd 会话楔住时，此前只能 `systemctl restart` 控制面来收尾，
    否则重跑会 409 `install already in progress`。终态仍由 console 的 on_complete 落库
    （`install_agent` 审计 status=CANCELED），S5 侧报 `agent_install_canceled`。
    """
    console_run_id = get_active_install_console_id(host_id)
    if not console_run_id:
        # 取消是可归责动作：没有在跑的安装也要留痕（对齐 dedup 的 cancel 口径）
        record_audit(
            db,
            action="install_agent_cancel",
            resource_type="host",
            resource_id=host_id,
            details={"reason": "no_install_in_progress"},
            request=request,
            user_id=current_user.id,
            username=current_user.username,
        )
        db.commit()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "NO_INSTALL_IN_PROGRESS",
                "message": f"Host {host_id} has no Agent installation in progress.",
            },
        )

    canceled = RunConsole.instance().cancel(console_run_id)
    record_audit(
        db,
        action="install_agent_cancel",
        resource_type="host",
        resource_id=host_id,
        details={
            "console_run_id": console_run_id,
            "canceled": canceled,
            "reason": None if canceled else "cancel_not_initiated",
        },
        request=request,
        user_id=current_user.id,
        username=current_user.username,
    )
    db.commit()
    return {
        "ok": canceled,
        "host_id": host_id,
        "console_run_id": console_run_id,
        "canceled": canceled,
        "status": "canceling" if canceled else "not_canceled",
        "message": (
            "Cancel requested; the terminal state is recorded from the console "
            "(canceled is not a failure)."
            if canceled
            else "The run could not be canceled (already terminal, or its owner instance is unreachable)."
        ),
    }


# ── 主机能力策略、统一前置收敛与受控回退（ADR-0071 / B17-U2）──────────────


@router.get("/{host_id}/capabilities", response_model=HostCapabilitiesMatrixOut)
def get_host_capabilities(
    host_id: str,
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    """查询主机已注册能力策略与收敛详情（缺行等价 unconfigured）。"""
    host = db.get(Host, host_id)
    if not host:
        raise HTTPException(status_code=404, detail="host not found")
    return get_host_capability_matrix(db, host)


@router.put("/{host_id}/capabilities/{cap_id}/policy", response_model=HostCapabilityStatusOut)
def put_host_capability_policy(
    host_id: str,
    cap_id: str,
    payload: HostCapabilityPolicyPutIn,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """创建或更新逐主机能力策略（缺行按 unconfigured upsert；公钥只从服务端读取）。"""
    host = db.get(Host, host_id)
    if not host:
        raise HTTPException(status_code=404, detail="host not found")
    try:
        return upsert_host_capability_policy(
            db,
            host,
            cap_id,
            target_state=payload.target_state,
            allowed_usb_ports=payload.allowed_usb_ports,
            allowed_egresses=payload.allowed_egresses,
            usbnet_max_devices=payload.usbnet_max_devices,
            egress_profiles=payload.egress_profiles,
            updated_by=current_user.username if current_user else None,
            actor_id=current_user.id if current_user else None,
            request=request,
        )
    except CapabilityServiceError as exc:
        _raise_capability_http(exc)


@router.post("/{host_id}/capabilities/converge")
def converge_host_capabilities(
    host_id: str,
    payload: HostCapabilitiesConvergeIn | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """统一能力前置只读检查或 RunConsole 收敛入口（兼容 OFFLINE + SSH 可达主机）。"""
    host = db.get(Host, host_id)
    if not host:
        raise HTTPException(status_code=404, detail="host not found")
    if host.retired_at is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "HOST_RETIRED",
                "message": f"Host {host_id} is retired; unretire it before capability convergence.",
            },
        )
    req = payload or HostCapabilitiesConvergeIn()
    explicit = req.capabilities is not None and len(req.capabilities) > 0
    try:
        cap_plan = evaluate_host_capabilities_plan(
            db,
            host,
            requested_capabilities=req.capabilities if explicit else None,
            explicit_request=explicit,
        )
    except CapabilityServiceError as exc:
        _raise_capability_http(exc)

    if req.dry_run:
        creds_ok, missing_items, _st, creds_msg = check_management_credentials(host)
        outcomes = cap_plan.capability_outcomes
        cap_status = cap_plan.capability_status
        if not creds_ok and cap_plan.needs_converge:
            cap_status, outcomes = _apply_blocked_creds_outcomes(
                outcomes,
                cap_plan.converge_targets,
                error_code="MISSING_MANAGEMENT_CREDS",
                missing_items=missing_items,
                message=creds_msg,
            )
        return {
            "ok": True,
            "host_id": host_id,
            "dry_run": True,
            "needs_converge": cap_plan.needs_converge,
            "capability_status": cap_status,
            "capability_outcomes": outcomes,
        }

    if not cap_plan.needs_converge:
        if cap_plan.capability_status in ("blocked", "partial_failed"):
            first_err = next(
                (v for v in cap_plan.capability_outcomes.values() if v.get("error_code")),
                {},
            )
            raise HTTPException(
                status_code=400,
                detail={
                    "code": first_err.get("error_code") or "CAPABILITY_BLOCKED",
                    "message": first_err.get("message") or "capability convergence blocked",
                    "missing_items": first_err.get("missing_items") or [],
                    "capability_outcomes": cap_plan.capability_outcomes,
                },
            )
        if cap_plan.capability_status == "in_progress" and cap_plan.active_console_run_id:
            cid = cap_plan.active_console_run_id
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "capability convergence already in progress",
                    "console_run_id": cid,
                    "room": f"console:{cid}",
                },
            )
        return {
            "ok": True,
            "host_id": host_id,
            "converged": cap_plan.capability_status in ("converged", "disabled_by_policy"),
            "capability_status": cap_plan.capability_status,
            "console_run_id": None,
            "room": None,
            "status": "idle",
            "capability_outcomes": cap_plan.capability_outcomes,
        }

    if not host.ip:
        raise HTTPException(status_code=400, detail="Host has no IP address configured")

    creds_ok, missing_items, http_status, creds_msg = check_management_credentials(host)
    if not creds_ok:
        raise HTTPException(
            status_code=http_status,
            detail={
                "code": "MISSING_MANAGEMENT_CREDS",
                "missing_items": missing_items,
                "message": creds_msg,
            },
        )

    existing_cid = get_active_capability_console_id(host_id)
    if existing_cid:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "capability convergence already in progress",
                "console_run_id": existing_cid,
                "room": f"console:{existing_cid}",
            },
        )

    username = current_user.username if current_user else "api"
    holder = f"capabilities:{username}:{uuid.uuid4().hex[:8]}"
    try:
        begin_host_upgrade(
            db,
            host_id,
            holder=holder,
            abort_running_jobs=req.abort_running_jobs,
            triggered_by=username,
            audit_user_id=current_user.id if current_user else None,
            audit_username=current_user.username if current_user else None,
        )
    except UPGRADE_GATE_DOMAIN_ERRORS as exc:
        raise_upgrade_gate_http(host_id, exc)

    handoff = False
    try:
        # 对禁用 usb_net 收敛先执行远端只读残余核验三分支，防止有孤立网桥/台账时误写禁用
        usb_policy = (
            db.query(HostCapabilityPolicy)
            .filter(
                HostCapabilityPolicy.host_id == host_id,
                HostCapabilityPolicy.capability_id == "usb_net",
            )
            .first()
        )
        if (
            "usb_net" in cap_plan.converge_targets
            and usb_policy is not None
            and usb_policy.target_state == "disabled"
        ):
            probe = verify_usbnet_host_idle_readonly(host)
            if probe["status"] != "idle":
                usb_policy.convergence_stage = (
                    "conflict" if probe["status"] == "residual_detected" else "pending_verify"
                )
                usb_policy.last_error = f"usb_net_idle_check:{probe['reason']}"
                usb_policy.missing_items = list(probe.get("residuals") or [probe["reason"]])
                db.commit()
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "USBNET_HOST_RESIDUAL_OR_UNVERIFIED",
                        "probe_status": probe["status"],
                        "reason": probe["reason"],
                        "residuals": probe.get("residuals") or [],
                        "message": f"Refusing usb_net disable convergence: {probe['reason']}",
                    },
                )

        started = start_capability_runconsole(
            host_id,
            capabilities=cap_plan.converge_targets,
            action="converge",
            initiated_by=current_user.username if current_user else None,
            gate_holder=holder,
        )
        if not started.get("ok"):
            if started.get("code") == "CAPABILITY_CONVERGE_BUSY":
                cid = started.get("console_run_id")
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": started.get("message", "busy"),
                        "console_run_id": cid,
                        "room": f"console:{cid}" if cid else None,
                    },
                )
            raise HTTPException(
                status_code=int(started.get("http_status") or 400),
                detail={
                    "code": started.get("code") or "CAPABILITY_CONVERGE_FAILED",
                    "missing_items": started.get("missing_items") or [],
                    "message": started.get("message", "start failed"),
                },
            )
        handoff = True
    finally:
        if not handoff:
            end_host_upgrade(db, host_id, holder)

    console_run_id = started["console_run_id"]
    room = started["room"]
    record_audit(
        db,
        action="host_capability_converge_request",
        resource_type="host",
        resource_id=host_id,
        details={
            "host_id": host_id,
            "capabilities": cap_plan.converge_targets,
            "console_run_id": console_run_id,
        },
        user_id=current_user.id if current_user else None,
        username=current_user.username if current_user else None,
    )
    db.commit()
    _, cap_outcomes = _apply_in_progress_outcomes(
        cap_plan.capability_outcomes,
        cap_plan.converge_targets,
    )
    return {
        "ok": True,
        "host_id": host_id,
        "converged": False,
        "capability_status": "in_progress",
        "console_run_id": console_run_id,
        "room": room,
        "status": "running",
        "capability_outcomes": cap_outcomes,
        "message": "capability convergence started",
    }


@router.get("/{host_id}/capabilities/status")
def host_capabilities_status(
    host_id: str,
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    """查询主机能力收敛/回退 RunConsole 运行状态（活动运行优先，其次审计回放）。"""
    active_run_id = get_active_capability_console_id(host_id)
    if active_run_id:
        snapshot = capability_outcome_snapshot(active_run_id)
        console_status = snapshot.get("status")
        return {
            "host_id": host_id,
            "status": _install_status_summary(
                console_status, bool(snapshot["found"]), True
            ),
            "console_run_id": active_run_id,
            "console_status": console_status,
            "console_found": bool(snapshot["found"]),
            "exit_code": snapshot.get("exit_code"),
            "room": f"console:{active_run_id}",
            "log_path": snapshot.get("log_path"),
        }

    request_row, outcome_row = _latest_console_audits(
        db, host_id, "host_capability_converge_request", "host_capability_converge"
    )
    request_details = dict(request_row.details or {}) if request_row is not None else {}
    started_run_id = request_details.get("console_run_id")
    outcome_details = dict(outcome_row.details or {}) if outcome_row is not None else {}
    outcome_run_id = outcome_details.get("console_run_id")

    outcome_matches_latest = False
    if outcome_row is not None:
        if request_row is None:
            # 历史 hot-update 触发或未记 request 审计时，只要有终态审计仍应回放，
            # 避免清位后回 idle 导致前端轮询空转 900s。
            outcome_matches_latest = True
        elif started_run_id and outcome_run_id and outcome_run_id == started_run_id:
            # 同 console_run_id 精确命中：覆盖极快失败在 route 写 request 审计前先落 outcome 的竞态。
            outcome_matches_latest = True
        elif started_run_id and outcome_run_id and outcome_run_id != started_run_id:
            outcome_matches_latest = (
                outcome_row.timestamp,
                outcome_row.id or 0,
            ) > (request_row.timestamp, request_row.id or 0)
        else:
            outcome_matches_latest = outcome_row.timestamp >= request_row.timestamp

    if outcome_row is not None and outcome_matches_latest:
        console_status = _outcome_console_status(outcome_details)
        run_id = outcome_run_id or started_run_id
        return {
            "host_id": host_id,
            "status": _install_status_summary(console_status, True, True),
            "console_run_id": run_id,
            "console_status": console_status,
            "console_found": False,
            "exit_code": outcome_details.get("rc"),
            "room": None,
            "log_path": outcome_details.get("log_path")
            or (str(RunConsole.instance().log_file_path(run_id)) if run_id else None),
        }

    if request_row is None:
        return {
            "host_id": host_id,
            "status": _install_status_summary(None, False, False),
            "console_run_id": None,
            "console_status": None,
            "console_found": False,
            "exit_code": None,
            "room": None,
            "log_path": None,
        }

    return {
        "host_id": host_id,
        "status": _install_status_summary(None, False, True),
        "console_run_id": started_run_id,
        "console_status": None,
        "console_found": False,
        "exit_code": None,
        "room": None,
        "log_path": (
            str(RunConsole.instance().log_file_path(started_run_id))
            if started_run_id
            else None
        ),
    }


@router.post("/{host_id}/capabilities/{cap_id}/rollback")
def rollback_host_capability(
    host_id: str,
    cap_id: str,
    payload: HostCapabilityRollbackIn | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """受控单机能力配置回退：持维护窗口、只读核验空闲、不卸载共享包、阻断低版 wrapper 降级。"""
    host = db.get(Host, host_id)
    if not host:
        raise HTTPException(status_code=404, detail="host not found")
    if host.retired_at is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "HOST_RETIRED",
                "message": f"Host {host_id} is retired; unretire it before capability rollback.",
            },
        )
    if cap_id not in ("usb_net", "flash"):
        raise HTTPException(
            status_code=404,
            detail={"code": "UNKNOWN_CAPABILITY", "message": f"Unknown capability {cap_id!r}"},
        )
    policy = (
        db.query(HostCapabilityPolicy)
        .filter(
            HostCapabilityPolicy.host_id == host_id,
            HostCapabilityPolicy.capability_id == cap_id,
        )
        .first()
    )
    if policy is None or not isinstance(policy.rollback_snapshot, dict) or not policy.rollback_snapshot:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "NO_ROLLBACK_SNAPSHOT",
                "message": f"No rollback snapshot available for {host_id}/{cap_id}",
            },
        )

    req = payload or HostCapabilityRollbackIn()
    snapshot = dict(policy.rollback_snapshot)
    candidate_wrapper_caps = (
        req.target_wrapper_capabilities
        if req.target_wrapper_capabilities is not None
        else snapshot.get("wrapper_capabilities")
    )
    try:
        validate_wrapper_rollback_safety(candidate_wrapper_caps)
    except CapabilityServiceError as exc:
        _raise_capability_http(exc)

    if not host.ip:
        raise HTTPException(status_code=400, detail="Host has no IP address configured")

    creds_ok, missing_items, http_status, creds_msg = check_management_credentials(host)
    if not creds_ok:
        raise HTTPException(
            status_code=http_status,
            detail={
                "code": "MISSING_MANAGEMENT_CREDS",
                "missing_items": missing_items,
                "message": creds_msg,
            },
        )

    existing_cid = get_active_capability_console_id(host_id)
    if existing_cid:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "capability operation already in progress",
                "console_run_id": existing_cid,
                "room": f"console:{existing_cid}",
            },
        )

    username = current_user.username if current_user else "api"
    holder = f"rollback:{username}:{uuid.uuid4().hex[:8]}"
    try:
        begin_host_upgrade(
            db,
            host_id,
            holder=holder,
            abort_running_jobs=False,
            triggered_by=username,
            audit_user_id=current_user.id if current_user else None,
            audit_username=current_user.username if current_user else None,
        )
    except UPGRADE_GATE_DOMAIN_ERRORS as exc:
        raise_upgrade_gate_http(host_id, exc)

    handoff = False
    try:
        if cap_id == "usb_net":
            probe = verify_usbnet_host_idle_readonly(host)
            if probe["status"] != "idle":
                policy.convergence_stage = "manual_required"
                policy.last_error = f"rollback_idle_check:{probe['reason']}"
                policy.missing_items = list(probe.get("residuals") or [probe["reason"]])
                db.commit()
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "USBNET_HOST_RESIDUAL_OR_UNVERIFIED",
                        "probe_status": probe["status"],
                        "reason": probe["reason"],
                        "residuals": probe.get("residuals") or [],
                        "message": f"Refusing usb_net rollback: {probe['reason']}",
                    },
                )

        started = start_capability_runconsole(
            host_id,
            capabilities=[cap_id],
            action="rollback",
            initiated_by=current_user.username if current_user else None,
            gate_holder=holder,
            rollback_snapshot=snapshot,
        )
        if not started.get("ok"):
            raise HTTPException(
                status_code=int(started.get("http_status") or 400),
                detail={
                    "code": started.get("code") or "CAPABILITY_ROLLBACK_FAILED",
                    "missing_items": started.get("missing_items") or [],
                    "message": started.get("message", "rollback start failed"),
                },
            )
        handoff = True
    finally:
        if not handoff:
            end_host_upgrade(db, host_id, holder)

    console_run_id = started["console_run_id"]
    room = started["room"]
    record_audit(
        db,
        action="host_capability_converge_request",
        resource_type="host",
        resource_id=host_id,
        details={
            "host_id": host_id,
            "action": "rollback",
            "capabilities": [cap_id],
            "reason": req.reason,
            "console_run_id": console_run_id,
        },
        user_id=current_user.id if current_user else None,
        username=current_user.username if current_user else None,
    )
    db.commit()
    return {
        "ok": True,
        "host_id": host_id,
        "capability_id": cap_id,
        "status": "running",
        "console_run_id": console_run_id,
        "room": room,
        "message": "capability rollback started",
    }


# ── 刷机前置归位（主机页兼容委托路由；ADR-0037 D5 / ADR-0071 §5.4）──────────


@router.post("/{host_id}/flash-prereqs/ensure")
def host_ensure_flash_prereqs(
    host_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """补齐刷机前置（委托统一能力前置引擎）：dialout + MTK ttyACM udev + Qt/X 运行库。"""
    missing = [
        cmd for cmd in ("ansible-playbook", "sshpass")
        if not shutil.which(cmd)
    ]
    if missing:
        raise HTTPException(
            status_code=501,
            detail={
                "code": "MISSING_MANAGEMENT_CREDS",
                "missing_items": missing,
                "message": (
                    f"刷机前置归位缺少依赖：{', '.join(missing)}。"
                    "控制平面请执行：apt install ansible-core sshpass。"
                ),
            },
        )

    host = db.get(Host, host_id)
    if not host:
        raise HTTPException(status_code=404, detail="host not found")
    if not host.ip:
        raise HTTPException(status_code=400, detail="Host has no IP address configured")
    if host.retired_at is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "HOST_RETIRED",
                "message": (
                    f"Host {host_id} is retired; unretire it before ensuring "
                    "flash prerequisites."
                ),
            },
        )

    existing_flash_cid = get_active_flash_prereqs_console_id(host_id)
    if existing_flash_cid:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "flash prereqs already in progress",
                "console_run_id": existing_flash_cid,
                "room": f"console:{existing_flash_cid}",
            },
        )

    started = _start_gated_runconsole(
        db,
        host_id=host_id,
        holder_prefix="flash-prereqs",
        current_user=current_user,
        starter=start_ensure_flash_prereqs_runconsole,
        already_in_progress_msg="flash prereqs already in progress",
    )

    console_run_id = started["console_run_id"]
    room = started["room"]
    record_audit(
        db,
        action="ensure_flash_prereqs_request",
        resource_type="host",
        resource_id=host_id,
        details={
            "host_id": host_id,
            "ip": host.ip,
            "console_run_id": console_run_id,
        },
        user_id=current_user.id if current_user else None,
        username=current_user.username if current_user else None,
    )
    db.commit()
    return {
        "ok": True,
        "host_id": host_id,
        "console_run_id": console_run_id,
        "room": room,
        "status": "running",
        "message": "flash prerequisites ensure started",
    }


@router.get("/{host_id}/flash-prereqs/status")
def host_flash_prereqs_status(
    host_id: str,
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    """查询刷机前置归位运行状态（ADR-0044 D4 同口径：活动运行优先，其次审计回放）。

    #3180：registry `_ACTIVE_CONSOLE_BY_HOST` 的终态可读窗口只有 `on_complete`
    记完 outcome 到清位的几毫秒，前端 2s 轮询必然错过；清位后若只回 `idle`，
    成功的补齐也会空转到 900s TIMEOUT 并占死批次槽。回放分支让终态在注册位
    清除后依然可观测（数据面 `ensure_flash_prereqs*` 审计一直都有，读路补上）。
    """
    active_run_id = get_active_flash_prereqs_console_id(host_id)
    if active_run_id:
        snapshot = flash_prereqs_outcome_snapshot(active_run_id)
        console_status = snapshot.get("status")
        return {
            "host_id": host_id,
            "status": _install_status_summary(
                console_status, bool(snapshot["found"]), True
            ),
            "console_run_id": active_run_id,
            "console_status": console_status,
            "console_found": bool(snapshot["found"]),
            "exit_code": snapshot.get("exit_code"),
            "room": f"console:{active_run_id}",
            "log_path": snapshot.get("log_path"),
        }

    # 没有活动运行：回放审计里的最近一次刷机前置补齐（同 install/status 的二级/三级）。
    request_row, outcome_row = _latest_console_audits(
        db, host_id, "ensure_flash_prereqs_request", "ensure_flash_prereqs"
    )
    if request_row is None:
        return {
            "host_id": host_id,
            "status": _install_status_summary(None, False, False),
            "console_run_id": None,
            "console_status": None,
            "console_found": False,
            "exit_code": None,
            "room": None,
            "log_path": None,
        }
    request_details = dict(request_row.details or {})
    started_run_id = request_details.get("console_run_id")
    if outcome_row is not None and outcome_row.timestamp >= request_row.timestamp:
        details = dict(outcome_row.details or {})
        console_status = _outcome_console_status(details)
        run_id = details.get("console_run_id") or started_run_id
        return {
            "host_id": host_id,
            "status": _install_status_summary(console_status, True, True),
            "console_run_id": run_id,
            "console_status": console_status,
            "console_found": False,
            "exit_code": details.get("rc"),
            "room": None,
            "log_path": details.get("log_path")
            or (str(RunConsole.instance().log_file_path(run_id)) if run_id else None),
        }
    # 有请求、没有更新的结果 → lost（控制面重启 / 结果未及落库），调用方按取消处理。
    return {
        "host_id": host_id,
        "status": _install_status_summary(None, False, True),
        "console_run_id": started_run_id,
        "console_status": None,
        "console_found": False,
        "exit_code": None,
        "room": None,
        "log_path": (
            str(RunConsole.instance().log_file_path(started_run_id)) if started_run_id else None
        ),
    }


# ── #302: Agent log_signal 死信清单 + 重放（SocketIO RPC）─────────────


def _require_host(db: Session, host_id: str) -> None:
    """主机存在性判别（#2383）：不存在 → 404 `host not found`。

    503 的语义是「服务暂时不可用、可重试」，而「这台主机不存在」是永久错误——
    UI/脚本按 503 做退避重试就是白等，排障方向也会被带去查 Agent 掉线而不是查 ID。
    判别放在**发起 RPC 之前**：不存在的主机上没有任何 Agent 动作可发。
    """
    if db.get(Host, host_id) is None:
        raise HTTPException(status_code=404, detail="host not found")




@router.get("/{host_id}/log-signal-dead-letters")
async def list_log_signal_dead_letters(
    host_id: str,
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    _current_user: User = Depends(require_admin),
):
    """拉取 Agent 本地 log_signal 死信清单（admin 只读）。

    经 call_agent_rpc 同步等待 Agent ack：Agent 离线 → 503；
    RPC 超时/传输失败 → 502。#2383：先判主机存在性——不存在 → 404（与
    `GET /hosts/{host_id}` 同文案），不再把「ID 打错」压成 503「agent not connected」。
    """
    from backend.realtime.socketio_server import (
        AgentNotConnectedError,
        AgentRpcError,
        call_agent_rpc,
    )

    _require_host(db, host_id)

    try:
        ack = await call_agent_rpc(
            host_id,
            "control",
            {
                "command": "list_log_signal_dead_letters",
                "payload": {"limit": limit},
            },
            timeout=10.0,
        )
    except AgentNotConnectedError as exc:
        raise HTTPException(
            status_code=503, detail=f"agent {host_id} not connected",
        ) from exc
    except AgentRpcError as exc:
        raise HTTPException(
            status_code=502, detail=f"agent rpc failed: {exc}",
        ) from exc
    return {
        "host_id": host_id,
        "dead_letters": ack.get("dead_letters") or [],
    }


@router.post("/{host_id}/log-signal-dead-letters/{row_id}/replay")
async def replay_log_signal_dead_letter(
    host_id: str,
    row_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """重置 Agent 本地死信行并重新入队发送（admin）。

    行不存在或当前不是死信状态 → Agent ack ok=false → 404。
    """
    from backend.realtime.socketio_server import (
        AgentNotConnectedError,
        AgentRpcError,
        call_agent_rpc,
    )

    # #2383：主机不存在 → 404，且**不发起 RPC、不落审计**（没有任何 Agent 动作被
    # 尝试；把打错的 ID 记成一次重放尝试会污染 #907 建立的可归责面）。
    _require_host(db, host_id)

    def _audit(details: dict) -> None:
        # R02-F07（#907）：重放动作可归责——成功/失败均落审计
        record_audit(
            db,
            action="dead_letter_replay",
            resource_type="agent_dead_letter",
            resource_id=str(row_id),
            username=current_user.username,
            user_id=current_user.id,
            details={"host_id": host_id, **details},
            request=request,
        )
        db.commit()

    try:
        ack = await call_agent_rpc(
            host_id,
            "control",
            {
                "command": "replay_log_signal_dead_letter",
                "payload": {"row_id": row_id},
            },
            timeout=10.0,
        )
    except AgentNotConnectedError as exc:
        _audit({"reason": "agent_not_connected"})
        raise HTTPException(
            status_code=503, detail=f"agent {host_id} not connected",
        ) from exc
    except AgentRpcError as exc:
        _audit({"reason": "agent_rpc_failed"})
        raise HTTPException(
            status_code=502, detail=f"agent rpc failed: {exc}",
        ) from exc
    if not ack.get("ok"):
        _audit({"reason": ack.get("error") or "replay_failed"})
        raise HTTPException(
            status_code=404, detail=ack.get("error") or "replay failed",
        )
    _audit({"reason": "replayed"})
    return {"host_id": host_id, "row_id": row_id, "replayed": True}

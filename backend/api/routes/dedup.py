"""Dedup → Jira 提单端点（ADR-0025 §10）。

薄封装成熟的厂商 Jira 工具（stability_Jira-Automation：Transsion / Tinno）：
    上传文件 → 参数菜单 → 一键执行 → RunConsole 实时日志(web 控制台)。

定位「问题管理」：与具体 PlanRun 解耦——由运维上传（复核后的）Excel 驱动，
是跨 PlanRun 的问题提单活动，故为独立 /jira 路由。

平台不重造提单逻辑：仅 subprocess 调用厂商工具自带解释器，stdout 行级流经
RunConsole 推前端 xterm。config-gated：未配置厂商工具路径(env)则 503。
认证由厂商工具自理（Tinno 自带 venv38 + P12；Transsion 工具侧配置）——
平台**不传 cookie/凭据**。
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.api.response import ApiResponse, ok
from backend.api.routes.auth import get_current_active_user
from backend.api.schemas.jira_run import JiraRunOut
from backend.api.schemas.dedup import (
    CompatRerunOut,
    CompatRerunSupplyRequestOut,
    CompatRerunTriggerOut,
    DedupAgentConfigReloadOut,
    DedupArtifactOut,
    DedupExtractOut,
    DedupMergeTriggerOut,
    DedupScanTriggerOut,
    DedupStatusOut,
    JiraRunCancelOut,
    JiraRunStartOut,
)
from backend.services.audit_writer import record_audit
from backend.services.compat_rerun import (
    CompatRerunError,
    list_compat_reruns_for_partition,
    trigger_compat_rerun,
)
from backend.services.compat_rerun_supply import (
    CompatRerunSupplyError,
    request_compat_rerun_supply,
)
from backend.core.database import SessionLocal, get_db
from backend.models.host import Host
from backend.models.jira_run import JiraRun
from backend.models.user import User
from backend.services.jira_issue_parser import parse_issue_keys
from backend.services.jira_vendor import (
    build_jira_argv,
    load_vendor_tool_env,
    resolve_vendor_tool,
)
from backend.services import issue_fact_store as facts
from backend.services.artifact_zip import build_directory_zip_response
from backend.services.dedup_scan import (
    resolve_manual_merge_round,
    resolve_scan_tool,
    resolve_unisoc_merge_tool,
    run_manual_merge_sync,
)
from backend.services.delivery_download import (
    DeliveryDownloadError,
    resolve_delivery_export,
    resolve_evidence_directory,
)
from backend.services.device_log_event_download import (
    build_device_log_event_download_response,
)
from backend.services.legacy_report_scope import (
    LegacyReportScopeError,
    resolve_legacy_report_artifact,
)
from backend.services import partition_mode_admission
from backend.services.partition_scope import partition_rows, partition_views
from backend.services.plan_run_artifact_download import (
    build_plan_run_artifact_download_response,
)
from backend.services.run_console import (
    RunConsole,
    RunKeyBusyError,
    RunConsoleError,
    ConsoleRun,
    console_run_miss_hint,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/jira", tags=["dedup-jira"])

_VENDORS = {"transsion", "tinno"}
_STAGES = {"upload_list", "create"}
_SOURCES = {"upload", "plan_run"}


def _work_dir() -> Path:
    root = Path(os.getenv("STP_DEDUP_WORK_DIR", "logs/dedup_uploads"))
    root.mkdir(parents=True, exist_ok=True)
    return root


def resolve_jira_project_key(db: Session, plan_run_id: Optional[int]) -> Optional[str]:
    """G17 委托：解析统一走 services.jira_project_key（快照口径）。"""
    from backend.services.jira_project_key import (
        resolve_jira_project_key as _resolve,
    )

    return _resolve(db, plan_run_id)


def _mark_jira_run_not_started(console_run_id: str, error: str) -> None:
    """#1084：start 失败时回写 FAILED，不留永久 RUNNING 的悬挂行。"""
    try:
        with SessionLocal() as db:
            row = db.query(JiraRun).filter_by(console_run_id=console_run_id).first()
            if row is None:
                return
            row.status = "FAILED"
            row.error = error[:1024]
            row.ended_at = datetime.now(timezone.utc).isoformat()
            db.commit()
    except Exception:
        logger.exception("jira_run_mark_not_started_failed run_id=%s", console_run_id)


def _on_jira_run_complete(run: "ConsoleRun") -> None:
    """RunConsole 终态回调：把结果写回 jira_run 行（run.run_id == console_run_id）。

    在 reader 线程跑（同步），用独立 SessionLocal 操作 DB，解析落盘日志提取
    issue_keys。任何异常只记录日志——不影响 RunConsole 主流程。
    找不到行（持久化失败等）时记 warning 跳过 —— 正常路径已由「先写后启」
    （#1084）消除该竞态。
    """
    console_run_id = run.run_id
    try:
        status_snapshot = run.to_status()
        issue_keys: list[str] = []
        try:
            # #2070：走 iter_log_lines 而不是 read_log —— read_log 的
            # `_replay_max_lines`（默认 2000）是给 HTTP 响应体设界的显示层约束，
            # 复用到落库路径会让超长日志第 2000 行之后的 issue key 静默丢失。
            issue_keys = parse_issue_keys(
                RunConsole.instance().iter_log_lines(console_run_id)
            )
        except Exception:
            logger.exception("jira_run_parse_issue_keys_failed run_id=%s", console_run_id)

        with SessionLocal() as db:
            row = db.query(JiraRun).filter_by(console_run_id=console_run_id).first()
            if row is None:
                logger.warning("jira_run_complete_row_missing run_id=%s", console_run_id)
                return
            row.status = status_snapshot.get("status") or row.status
            row.exit_code = status_snapshot.get("exit_code")
            row.ended_at = status_snapshot.get("ended_at")
            row.error = (status_snapshot.get("error") or "")[:1024] or None
            if issue_keys:
                row.issue_keys = issue_keys
            db.commit()
        logger.info(
            "jira_run_completed run_id=%s status=%s keys=%d",
            console_run_id, status_snapshot.get("status"), len(issue_keys),
        )
    except Exception:
        logger.exception("jira_run_complete_callback_failed run_id=%s", console_run_id)


@router.post("/runs", response_model=ApiResponse[JiraRunStartOut])
async def start_jira_run(
    vendor: str = Form(...),
    stage: str = Form("upload_list"),
    dry_run: bool = Form(True),
    reporter: Optional[str] = Form(None),
    source: str = Form("upload"),
    plan_run_id: Optional[int] = Form(None),
    artifact_id: Optional[int] = Form(None),
    file: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_active_user),
):
    """一键执行：上传文件或选 PlanRun 产物 → RunConsole 起厂商工具 subprocess。

    两阶段均需输入文件，来源二选一：
      - source=upload:  手动上传（upload_list=去重 Result_*.xls；create=JIRA_Upload_List_*.xlsx）
      - source=plan_run: 直接选 PlanRunArtifact（storage_uri 作为厂商工具输入路径，免上传）
    reporter（可选，create 阶段）：指定建单负责人，透传到厂商工具 --reporter。
    返回 console run_id + SocketIO room；前端订阅 room 看实时日志。
    同一厂商同时只允许一个 run（工具目录共享，串行）。
    """
    if vendor not in _VENDORS:
        raise HTTPException(status_code=422, detail=f"vendor must be one of {sorted(_VENDORS)}")
    if stage not in _STAGES:
        raise HTTPException(status_code=422, detail=f"stage must be one of {sorted(_STAGES)}")
    if source not in _SOURCES:
        raise HTTPException(status_code=422, detail=f"source must be one of {sorted(_SOURCES)}")

    tool = resolve_vendor_tool(vendor)
    if tool is None:
        raise HTTPException(
            status_code=503,
            detail=(
                f"dedup jira tool not configured for vendor={vendor}; "
                f"set STP_JIRA_{vendor.upper()}_PYTHON / STP_JIRA_{vendor.upper()}_DIR"
            ),
        )

    # 解析输入文件路径 + 记录来源信息
    input_xls: str
    input_source_label: str
    resolved_plan_run_id: Optional[int] = None
    resolved_artifact_id: Optional[int] = None

    if source == "upload":
        if file is None or not (file.filename or "").strip():
            raise HTTPException(status_code=400, detail="a file is required (.xls/.xlsx) for source=upload")
        raw_name = (file.filename or "").strip()
        safe_name = Path(raw_name).name
        raw_suffix = Path(safe_name).suffix.lower()
        if not safe_name or raw_suffix not in {".xls", ".xlsx"}:
            raise HTTPException(status_code=400, detail="file must be .xls/.xlsx")
        ext = ".xlsx" if raw_suffix == ".xlsx" else ".xls"
        work_root = _work_dir().resolve()
        stored_name = f"{vendor}_{stage}_{uuid.uuid4().hex}{ext}"
        dest = (work_root / stored_name).resolve()
        if not dest.is_relative_to(work_root):
            raise HTTPException(status_code=400, detail="invalid upload filename")
        dest.write_bytes(await file.read())
        input_xls = str(dest)
        input_source_label = safe_name
    else:  # source == "plan_run"
        if artifact_id is None:
            raise HTTPException(status_code=400, detail="artifact_id is required for source=plan_run")
        # D10：既有按 PlanRun 产物取报表的入口只接受可确认归属的 CURRENT 分区；
        # 归属校验必须在准备输入与启动工具之前完成。
        try:
            artifact = resolve_legacy_report_artifact(
                db, artifact_id=artifact_id, plan_run_id=plan_run_id,
            )
        except LegacyReportScopeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        if not artifact.storage_uri:
            raise HTTPException(status_code=409, detail="artifact has empty storage_uri")
        input_xls = artifact.storage_uri
        input_source_label = artifact.storage_uri
        resolved_plan_run_id = artifact.plan_run_id
        resolved_artifact_id = artifact.id

    # G17：plan_run 源时解析登记簿映射键并注入 stage1 argv；缺失不阻断（工具侧
    # 默认映射仍生效），仅记 warning 供运营在登记簿补齐。upload 源无项目上下文。
    jira_project_key: Optional[str] = None
    if resolved_plan_run_id is not None:
        jira_project_key = resolve_jira_project_key(db, resolved_plan_run_id)
        if jira_project_key is None:
            logger.warning(
                "jira_project_key_unresolved source=plan_run plan_run_id=%s — "
                "fill test_project.jira_project_key or the vendor tool falls back "
                "to its own config mapping",
                resolved_plan_run_id,
            )
        else:
            # #710 / ADR-0029 D12：提单前做一次存在性探测（best-effort，不阻断）。
            # 配置了 STP_JIRA_BASE_URL 才探测；404 明确不存在 → WARNING 提示登记簿
            # 填错；探测不可达/无配置 → 静默跳过，保持既有 best-effort 语义。
            from backend.services.jira_project_key import probe_jira_project_key

            exists = probe_jira_project_key(jira_project_key)
            if exists is False:
                logger.warning(
                    "jira_project_key_not_found key=%s plan_run_id=%s — JIRA 报告不存在；"
                    "vendor 将回落到其默认映射，请在项目登记簿更正",
                    jira_project_key, resolved_plan_run_id,
                )

    argv = build_jira_argv(vendor, stage, tool["dir"], tool["python"],
                           input_xls=input_xls, dry_run=dry_run, reporter=reporter,
                           jira_project_key=jira_project_key)

    # #1084：**先落库后启动** —— 子进程秒级结束时，on_complete 回调（reader
    # 线程）可能早于本协程的 INSERT 执行，旧行为是回调找不到行直接跳过，
    # jira_run 永久停在 RUNNING 且缺 issue_keys。预生成 console_run_id 先行
    # INSERT，start() 失败则把行回写 FAILED，不留悬挂的 RUNNING。
    console_run_id = f"con-{uuid.uuid4().hex[:12]}"
    try:
        with SessionLocal() as db2:
            db2.add(JiraRun(
                console_run_id=console_run_id,
                vendor=vendor,
                stage=stage,
                dry_run=dry_run,
                reporter=reporter,
                input_source=input_source_label,
                plan_run_id=resolved_plan_run_id,
                artifact_id=resolved_artifact_id,
                jira_project_key=jira_project_key,
                status="RUNNING",
                created_by_user_id=getattr(_user, "id", None),
            ))
            db2.commit()
    except Exception:
        logger.exception("jira_run_persist_failed run_id=%s", console_run_id)

    try:
        RunConsole.instance().start(
            run_key=f"jira:{vendor}",
            cmd=argv,
            cwd=tool["dir"],
            env=load_vendor_tool_env(tool["dir"]),
            label=f"jira-{vendor}-{stage}",
            on_complete=_on_jira_run_complete,
            run_id=console_run_id,
        )
    except RunKeyBusyError:
        _mark_jira_run_not_started(console_run_id, "a run is already in progress")
        raise HTTPException(status_code=409, detail=f"a {vendor} jira run is already in progress") from None
    except RunConsoleError as exc:
        _mark_jira_run_not_started(console_run_id, f"failed to start: {exc}")
        raise HTTPException(status_code=500, detail=f"failed to start: {exc}") from exc

    logger.info("dedup_jira_run_started vendor=%s stage=%s source=%s run_id=%s", vendor, stage, source, console_run_id)
    return ok(JiraRunStartOut(
        console_run_id=console_run_id,
        room=f"console:{console_run_id}",
        vendor=vendor,
        stage=stage,
        source=source,
        jira_project_key=jira_project_key,
    ))


@router.get("/runs", response_model=ApiResponse[list[JiraRunOut]])
def list_jira_runs(
    vendor: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    plan_run_id: Optional[int] = Query(None, ge=1),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_active_user),
):
    """批量提单历史记录列表（按 created_at 倒序，可选 vendor/status/plan_run_id 过滤）。"""
    q = select(JiraRun).order_by(JiraRun.created_at.desc()).limit(limit)
    if vendor:
        q = q.where(JiraRun.vendor == vendor)
    if status:
        q = q.where(JiraRun.status == status)
    if plan_run_id is not None:
        q = q.where(JiraRun.plan_run_id == plan_run_id)
    rows = db.execute(q).scalars().all()
    return ok([JiraRunOut.model_validate(r) for r in rows])


@router.get("/runs/{console_run_id}/record", response_model=ApiResponse[JiraRunOut])
def get_jira_run_detail(
    console_run_id: str,
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_active_user),
):
    """单条批量提单持久化记录（DB 行：vendor/stage/终态/issue_keys 等）。

    与 GET /runs/{id}（RunConsole 内存态实时 status）解耦：本接口从 DB 读，
    进程重启后仍可查；运行中记录的 status 字段在 on_complete 回调后更新。
    """
    row = db.execute(
        select(JiraRun).where(JiraRun.console_run_id == console_run_id)
    ).scalars().first()
    if row is None:
        raise HTTPException(status_code=404, detail="jira run not found")
    return ok(JiraRunOut.model_validate(row))


@router.get("/runs/{console_run_id}", response_model=ApiResponse[dict])
def get_jira_run_status(console_run_id: str, _user: User = Depends(get_current_active_user)):
    st = RunConsole.instance().status(console_run_id)
    if st is None:
        raise HTTPException(status_code=404, detail=f"run not found{console_run_miss_hint()}")
    return ok(st)


@router.get("/runs/{console_run_id}/log", response_model=ApiResponse[dict])
def get_jira_run_log(
    console_run_id: str,
    from_seq: int = Query(0, ge=0),
    _user: User = Depends(get_current_active_user),
):
    """文件 replay：断线/首次打开拉全量或增量日志（配合 SocketIO 实时增量）。

    run 不在内存（进程重启后的历史 run）时，read_log 从 log_root/{id}.log
    文件 fallback 读，status 回退 UNKNOWN（前端可调 /record 拿 DB 持久化 status）。
    仅当 run 既不在内存、也无落盘日志文件时返回 404。
    """
    console = RunConsole.instance()
    if console.status(console_run_id) is None and not console.log_file_path(console_run_id).exists():
        raise HTTPException(status_code=404, detail=f"run not found{console_run_miss_hint()}")
    return ok(console.read_log(console_run_id, from_seq=from_seq))


@router.post("/runs/{console_run_id}/cancel", response_model=ApiResponse[JiraRunCancelOut])
def cancel_jira_run(
    console_run_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_active_user),
):
    if RunConsole.instance().status(console_run_id) is None:
        # R02-F07（#907）：取消动作可归责——404（探测/误操作）同样落审计
        record_audit(
            db,
            action="jira_run_cancel",
            resource_type="jira_run",
            resource_id=console_run_id,
            username=user.username,
            user_id=user.id,
            details={"reason": "run_not_found"},
            request=request,
        )
        db.commit()
        raise HTTPException(status_code=404, detail=f"run not found{console_run_miss_hint()}")
    canceled = RunConsole.instance().cancel(console_run_id)
    record_audit(
        db,
        action="jira_run_cancel",
        resource_type="jira_run",
        resource_id=console_run_id,
        username=user.username,
        user_id=user.id,
        details={"canceled": canceled},
        request=request,
    )
    db.commit()
    return ok(JiraRunCancelOut(console_run_id=console_run_id, canceled=canceled))


# ── ADR-0025 Sprint 4: 归档-2 scan/merge 端点（绑 PlanRun）──────────────────

scan_router = APIRouter(prefix="/api/v1/plan-runs", tags=["dedup-scan"])


@scan_router.get("/{run_id}/artifacts/{artifact_id}/download")
def download_plan_run_artifact(
    run_id: int,
    artifact_id: int,
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_active_user),
):
    """PlanRunArtifact 下载（ADR-0033 Phase A3 / #3013）：scan/merge/extract_bundle。"""
    return build_plan_run_artifact_download_response(
        db, plan_run_id=run_id, artifact_id=artifact_id,
    )


@scan_router.get("/{run_id}/log-events/{event_id}/download")
def download_plan_run_log_event(
    run_id: int,
    event_id: str,
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_active_user),
):
    """DLE remote_path 下载（#3013）：目录 zip / 单文件直出。"""
    return build_device_log_event_download_response(
        db, plan_run_id=run_id, event_id=event_id,
    )


@scan_router.get("/{run_id}/delivery/{platform}/versions/{version_no}/download")
def download_delivery_export(
    run_id: int,
    platform: str,
    version_no: int,
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_active_user),
):
    """下载交付物统计导出（B8 G7，D9 第 8 条）：_meta/.../_delivery/{platform}/vN.json。"""
    try:
        path = resolve_delivery_export(
            db, plan_run_id=run_id, platform=platform, version_no=version_no,
        )
    except DeliveryDownloadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return FileResponse(
        path=str(path),
        filename=f"delivery-{run_id}-{platform.lower()}-v{version_no}.json",
        media_type="application/json",
    )


@scan_router.get("/{run_id}/delivery/evidence/{publication_id}/download")
def download_delivery_evidence(
    run_id: int,
    publication_id: int,
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_active_user),
):
    """下载已校验代表证据（B8 G7，D9 第 6–7 条）：只按发布记录定位。"""
    try:
        path = resolve_evidence_directory(
            db, plan_run_id=run_id, publication_id=publication_id,
        )
    except DeliveryDownloadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return build_directory_zip_response(path, download_name=f"evidence-{publication_id}")


@scan_router.post("/{run_id}/dedup/scan", response_model=ApiResponse[DedupScanTriggerOut])
async def trigger_scan(
    run_id: int,
    request: Request,
    is_final: bool = Query(False),
    host_ids: Optional[list[str]] = Query(
        default=None,
        description="可选：仅对指定 host_id 子集定向补扫（重复传参如 ?host_ids=h1&host_ids=h2）；省略时扫描该 PlanRun 全部主机。",
    ),
    skip_upload_mark: bool = Query(
        default=False,
        description="可选：仅补齐中心扫描报表，跳过 upload_task 对 DLE 标记 UPLOAD_PENDING（#4495）。",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """手动触发/重跑 scan：enqueue 统一 ``scan_task`` 轮次编排（#1077）。

    不再仅 emit ``scan_now``（那不会登记产物/后继链）。SAQ ``scan_task`` 负责
    下发、轮询登记、upload/merge。本端点仍返回目标 host 预览供 UI。

    ADR-0038 D5：回收类允许触达退役主机，但**仅显式 admin 触发**（admin 会话
    allow_retired=True 并透传入 scan_task）；其余按 `skipped_retired` 如实报告。

    定向补扫：传入 ``host_ids`` 时仅向该子集下发 ``scan_now``，避免单机缺报表或
    0 字节补扫时全池重跑；不在本 PlanRun 主机集内的 ``host_id`` 返回 400。
    """
    from backend.models.job import JobInstance
    from backend.models.plan_run import PlanRun
    from backend.services.dedup_scan import enqueue_dedup_terminal_async
    from backend.services.plan_run_scan_scope import (
        classify_recycle_targets,
        iter_plan_run_scan_hosts,
    )

    pr = db.get(PlanRun, run_id)
    if pr is None:
        raise HTTPException(status_code=404, detail="plan run not found")

    has_jobs = (
        db.query(JobInstance.id)
        .filter(JobInstance.plan_run_id == run_id)
        .first()
    )
    if not has_jobs:
        raise HTTPException(status_code=400, detail="no jobs found for this plan run")

    allow_retired = current_user.role == "admin"
    host_rows = iter_plan_run_scan_hosts(db, run_id)
    if not host_rows:
        raise HTTPException(status_code=400, detail="no jobs found for this plan run")

    requested_host_ids: list[str] | None = None
    effective_host_rows = host_rows
    if host_ids is not None:
        requested_host_ids = list(
            dict.fromkeys(h.strip() for h in host_ids if h and h.strip())
        )
        if not requested_host_ids:
            raise HTTPException(
                status_code=400,
                detail="host_ids must contain at least one non-empty host_id",
            )
        known_host_ids = {hid for hid, _status, _retired in host_rows}
        unknown_host_ids = [
            hid for hid in requested_host_ids if hid not in known_host_ids
        ]
        if unknown_host_ids:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "unknown_scan_host_ids",
                    "message": (
                        f"host_ids not in plan run {run_id}: "
                        + ", ".join(unknown_host_ids)
                    ),
                    "unknown_host_ids": unknown_host_ids,
                },
            )
        requested_set = set(requested_host_ids)
        effective_host_rows = [row for row in host_rows if row[0] in requested_set]

    triggered, skipped_offline, skipped_retired = classify_recycle_targets(
        effective_host_rows, allow_retired=allow_retired,
    )

    if not triggered:
        raise HTTPException(status_code=409, detail="no ONLINE hosts to scan")

    enqueue_kwargs: dict[str, object] = {
        "is_final": is_final,
        "allow_retired": allow_retired,
    }
    if requested_host_ids:
        enqueue_kwargs["target_host_ids"] = requested_host_ids
    if skip_upload_mark:
        enqueue_kwargs["skip_upload_mark"] = True
    enqueued_ok = await enqueue_dedup_terminal_async(run_id, **enqueue_kwargs)
    if not enqueued_ok:
        # #1274: 入队失败必须显式暴露——否则 UI 收到 200 "enqueued" 但没有任何
        # scan 轮次在跑（SAQ 未运行 / Redis 故障）。
        raise HTTPException(
            status_code=503,
            detail="scan enqueue failed (SAQ/Redis unavailable); no scan round scheduled",
        )
    audit_details: dict[str, object] = {
        "is_final": is_final,
        "triggered_hosts": triggered,
        "skipped_offline": skipped_offline,
        "skipped_retired": skipped_retired,
        "allow_retired": allow_retired,
    }
    if requested_host_ids:
        audit_details["requested_host_ids"] = requested_host_ids
    if skip_upload_mark:
        audit_details["skip_upload_mark"] = True
    record_audit(
        db,
        action="plan_run_scan_trigger",
        resource_type="plan_run",
        resource_id=str(run_id),
        details=audit_details,
        user_id=current_user.id,
        username=current_user.username,
        request=request,
    )
    db.commit()
    return ok(DedupScanTriggerOut(
        plan_run_id=run_id,
        enqueued="scan_task",
        is_final=is_final,
        triggered_hosts=triggered,
        skipped_offline=skipped_offline,
        skipped_retired=skipped_retired,
    ))


@scan_router.post("/hosts/{host_id}/reload-config",
               response_model=ApiResponse[DedupAgentConfigReloadOut])
async def reload_agent_config(
    host_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_active_user),
):
    """远程触发 Agent 重新读取 env 并刷新运行时配置。

    用于 Agent 启动后修改 .env 但不重启进程的场景（热更新配置）。
    Agent 收到 reload_config 后重载安装目录 .env，并刷新 ScanRunner、
    UploadManager 和 host-global OperationScheduler。
    """
    from backend.realtime.socketio_server import emit_agent_control

    # ADR-0038 D5：reload-config 属执行/配置类下行，退役主机拒绝；同时补齐
    # 原实现缺失的 host 存在性检查（矩阵行 4「零校验点」）。
    host = db.get(Host, host_id)
    if host is None:
        raise HTTPException(status_code=404, detail="host not found")
    if host.retired_at is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "HOST_RETIRED",
                "message": (
                    f"Host {host_id} is retired; unretire it before reload-config "
                    "(ADR-0038 D5)."
                ),
            },
        )

    try:
        await emit_agent_control(
            host_id, "reload_config",
            payload={},
        )
    except Exception as exc:
        # R02-F07（#907）：失败路径可归责——只记异常类型，不记参数原文
        record_audit(
            db,
            action="agent_config_reload",
            resource_type="host",
            resource_id=host_id,
            username=user.username,
            user_id=user.id,
            details={"reason": f"emit_failed:{type(exc).__name__}"},
            request=request,
        )
        db.commit()
        raise
    record_audit(
        db,
        action="agent_config_reload",
        resource_type="host",
        resource_id=host_id,
        username=user.username,
        user_id=user.id,
        details={"status": "sent"},
        request=request,
    )
    db.commit()
    return ok(DedupAgentConfigReloadOut(
        host_id=host_id,
        command="reload_config",
        status="sent",
    ))


@scan_router.get("/{run_id}/dedup/status", response_model=ApiResponse[DedupStatusOut])
def get_scan_status(
    run_id: int,
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_active_user),
):
    """查询该 PlanRun 的 scan/merge 产物列表 + 本轮完备性 + scan 失败位。

    形状由 ``DedupStatusOut`` **单一声明**（不再是手搓 dict）：前端 ``DedupStatusPayload``
    与它对拍（``tests/test_api_response_shape_contract.py`` 轴线 C），改字段时两侧
    任一处漏改都会红。
    """
    from backend.models.plan_run_artifact import PlanRunArtifact
    from backend.models.plan_run import PlanRun
    from sqlalchemy import select

    run = db.get(PlanRun, run_id)
    archive = None
    scan_failed = False
    if run is not None:
        ctx = run.run_context if isinstance(run.run_context, dict) else {}
        archive = ctx.get("archive")
        rs = run.result_summary if isinstance(run.result_summary, dict) else {}
        scan_failed = bool(rs.get("scan_failed"))

    rows = db.execute(
        select(PlanRunArtifact).where(PlanRunArtifact.plan_run_id == run_id)
        .order_by(PlanRunArtifact.created_at.desc())
    ).scalars().all()
    return ok(DedupStatusOut(
        plan_run_id=run_id,
        artifacts=[
            DedupArtifactOut(
                id=r.id,
                host_id=r.host_id,
                storage_uri=r.storage_uri,
                artifact_type=r.artifact_type,
                size_bytes=r.size_bytes,
                created_at=r.created_at.isoformat() if r.created_at else None,
            )
            for r in rows
        ],
        archive=archive,
        scan_failed=scan_failed,
        partitions=partition_views(db, run_id),
    ))


@scan_router.post("/{run_id}/dedup/merge", response_model=ApiResponse[DedupMergeTriggerOut])
async def trigger_merge(
    run_id: int,
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_active_user),
):
    """手动触发集中合并（按平台；带轮次窗口，#1077）。

    #697 / ADR-0028 D2：FAILED 终态允许手动 merge（自动链仍 skip）。
    #3935：窗口下界取 run 终态时刻，窗口内每台主机取最新一份；最新轮缺报表的
    主机回退到更早轮次并在 merge 日志中显式记为迟到输入。
    """
    from backend.models.plan_run_artifact import PlanRunArtifact

    # G7 / D16：手动 merge 按分区模式分流。现行分区沿用既有扫描产物前置；
    # 纯先去重分区没有 scan 产物，改为对已关闭轮次做幂等影子合并。
    # ADR-0062 D3 第 1 条（#4043）：下面这次 partition_rows 读取本身就是本请求的第一个
    # 分流点（决定要不要「先跑 scan」），所以模式必须在此之前提交；自动 merge_task 的分流点
    # 在 ``dedup_scan._partition_targets``，两处共用同一份准入决定，落库只有一条记录。
    merge_actions = partition_mode_admission.partition_actions_at_entry(
        run_id, entrypoint=partition_mode_admission.ENTRY_MERGE_ROUTE,
    )
    partitions = partition_rows(db, run_id)
    held = sorted(plat for plat, act in merge_actions.items() if act.held)
    current = [row["platform"] for row in partitions
               if row["mode"] == facts.PARTITION_MODE_CURRENT
               and row["platform"] not in held]
    if current or (not partitions and not held):
        scan_rows = db.execute(
            select(PlanRunArtifact).where(
                PlanRunArtifact.plan_run_id == run_id,
                PlanRunArtifact.artifact_type == "scan_result_xls",
            )
        ).scalars().all()
        if not scan_rows:
            raise HTTPException(
                status_code=409, detail="no scan result available, run scan first",
            )

    scan_round_id = None
    round_started_at = None
    if current or (not partitions and not held):
        need_mtk = (not partitions and not held) or ("mtk" in current)
        need_unisoc = "unisoc" in current
        has_mtk = resolve_scan_tool() is not None if need_mtk else False
        has_unisoc = resolve_unisoc_merge_tool() is not None if need_unisoc else False
        if need_mtk and not need_unisoc and not has_mtk:
            raise HTTPException(status_code=503, detail="scan tool not configured")
        if need_unisoc and not need_mtk and not has_unisoc:
            raise HTTPException(
                status_code=503, detail="unisoc merge tool not configured",
            )
        if need_mtk and need_unisoc and not (has_mtk or has_unisoc):
            raise HTTPException(status_code=503, detail="scan tool not configured")
        scan_round_id, round_started_at = resolve_manual_merge_round(run_id)
        if scan_round_id is None and round_started_at is None:
            raise HTTPException(
                status_code=409,
                detail="no merge round available (scan artifacts lack timestamps)",
            )

    import asyncio
    outcome = await asyncio.to_thread(
        run_manual_merge_sync,
        run_id,
        scan_round_id=scan_round_id,
        round_started_at=round_started_at,
    )
    result = outcome.get("result")
    if result == "no_round":
        raise HTTPException(
            status_code=409,
            detail="no closed FINAL/SUPPLEMENT round for a deduplicating partition yet",
        )
    if result == "awaiting_capability_evidence":
        raise HTTPException(
            status_code=409,
            detail=(
                "mtk partition is an admitted candidate awaiting verified agent capability; "
                "no partition was merged (see #4043 admission)"
            ),
        )
    if result != "ok":
        raise HTTPException(status_code=500, detail="merge failed (no _org.xls?)")
    shadow_round_id = outcome.get("scan_round_id")
    shadow_started_at = outcome.get("round_started_at")
    return ok(DedupMergeTriggerOut(
        status="ok",
        plan_run_id=run_id,
        scan_round_id=shadow_round_id or scan_round_id,
        round_started_at=(
            shadow_started_at.isoformat()
            if shadow_started_at is not None
            else (round_started_at.isoformat() if round_started_at is not None else None)
        ),
    ))


@scan_router.post("/{run_id}/dedup/extract", response_model=ApiResponse[DedupExtractOut])
def trigger_extract(
    run_id: int,
    _user: User = Depends(get_current_active_user),
):
    """ADR-0025 Sprint 4 归档-3: 从 15.4 `devices/{run_id}/` 提取事件目录到提单目录。

    按 merge Result.xls 引用的事件目录定位 15.4 上的事件目录 → 复制到
    `nfs_root/jira/{run_id}/` 供厂商 Jira 工具消费。

    #697：FAILED 终态不再 409；无 merge 产物时仍 409（run merge first）。
    """
    from backend.services.dedup_extract import run_extract_sync

    extracted = run_extract_sync(run_id)
    if extracted == -3:
        # ADR-0062 D13 第 4 条：只有「先去重」分区时才拒绝；先去重分区的交付
        # 走 D9 交付物下载，不再走 extract。
        raise HTTPException(
            status_code=409,
            detail=(
                "run has no CURRENT partition; dedup-first partitions use "
                "GET /api/v1/plan-runs/{run_id}/delivery/{platform}/versions/"
                "{version_no}/download"
            ),
        )
    if extracted == -4:
        # #4043 规划裁决第 2 项：候选分区在等能力证据，模式还没定，本轮既不提取也不交付。
        raise HTTPException(
            status_code=409,
            detail=(
                "mtk partition is an admitted candidate awaiting verified agent capability; "
                "extract is held until its run mode is fixed (see #4043 admission)"
            ),
        )
    if extracted == -1:
        raise HTTPException(status_code=409, detail="no merge result available, run merge first")

    from backend.core.storage_root import resolve_shared_storage_root

    nfs_root = resolve_shared_storage_root()
    if extracted == -2 or not nfs_root:
        raise HTTPException(status_code=503, detail="NFS root not configured (STP_AEE_NFS_ROOT)")

    jira_dir = Path(nfs_root) / "jira" / str(run_id)
    return ok(DedupExtractOut(
        plan_run_id=run_id,
        jira_dir=str(jira_dir),
        extracted_count=extracted,
    ))


@scan_router.post(
    "/{run_id}/dedup/compat-rerun",
    response_model=ApiResponse[CompatRerunTriggerOut],
)
def trigger_partition_compat_rerun(
    run_id: int,
    request: Request,
    platform: str = Query("mtk"),
    delivery_version_no: Optional[int] = Query(None, ge=1),
    request_key: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Owner 显式发起单个 ``DEDUP_FIRST`` 分区的受控兼容补跑（ADR-0062 D15）。"""
    try:
        outcome = trigger_compat_rerun(
            db,
            plan_run_id=run_id,
            platform=platform,
            requested_by=current_user.username,
            requester_role=current_user.role,
            request_key=request_key,
            delivery_version_no=delivery_version_no,
        )
    except CompatRerunError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    record_audit(
        db,
        action="compat_rerun_trigger",
        resource_type="plan_run",
        resource_id=str(run_id),
        username=current_user.username,
        user_id=current_user.id,
        details={
            "platform": outcome.rerun.platform,
            "compat_rerun_id": outcome.rerun.id,
            "request_key": outcome.rerun.request_key,
            "replayed": outcome.replayed,
            "is_partial": outcome.rerun.is_partial,
        },
        request=request,
    )
    db.commit()
    return ok(CompatRerunTriggerOut(
        replayed=outcome.replayed,
        rerun=CompatRerunOut.model_validate(outcome.rerun),
    ))


@scan_router.post(
    "/{run_id}/dedup/compat-rerun-supply",
    response_model=ApiResponse[CompatRerunSupplyRequestOut],
)
def request_partition_compat_rerun_supply(
    run_id: int,
    request: Request,
    platform: str = Query("mtk"),
    delivery_version_no: Optional[int] = Query(None, ge=1),
    request_key: str = Query(..., min_length=1),
    compat_rerun_id: Optional[int] = Query(None, ge=1),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Owner 显式登记 Agent 本地原件异步供给（#4080）；不在本请求内阻塞等待。"""
    try:
        result = request_compat_rerun_supply(
            db,
            plan_run_id=run_id,
            platform=platform,
            requested_by=current_user.username,
            requester_role=current_user.role,
            request_key=request_key,
            delivery_version_no=delivery_version_no,
            compat_rerun_id=compat_rerun_id,
        )
    except CompatRerunSupplyError as exc:
        db.rollback()
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.detail},
        ) from exc

    record_audit(
        db,
        action="compat_rerun_supply_request",
        resource_type="plan_run",
        resource_id=str(run_id),
        username=current_user.username,
        user_id=current_user.id,
        details={
            "platform": platform,
            "compat_rerun_id": result["compat_rerun_id"],
            "request_key": result["request_key"],
            "created_count": result["created_count"],
        },
        request=request,
    )
    db.commit()
    return ok(CompatRerunSupplyRequestOut.model_validate(result))


@scan_router.get(
    "/{run_id}/dedup/compat-reruns",
    response_model=ApiResponse[list[CompatRerunOut]],
)
def list_partition_compat_reruns(
    run_id: int,
    platform: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_active_user),
):
    """查询指定 PlanRun 分区的受控兼容补跑台账列表。"""
    rows = list_compat_reruns_for_partition(
        db, plan_run_id=run_id, platform=platform,
    )
    return ok([CompatRerunOut.model_validate(row) for row in rows])

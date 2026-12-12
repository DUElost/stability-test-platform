"""Script Catalog API."""

from __future__ import annotations

import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import bindparam, distinct, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.api.response import ApiResponse, ok
from backend.api.schemas.plan_parameter_projection import ScriptParameterProjection
from backend.api.error_helpers import raise_api_http_error
from backend.api.routes.auth import get_current_active_user, get_current_user, require_admin, User
from backend.core.agent_secret import AgentSecretNotConfiguredError, require_agent_secret
from backend.services.audit_writer import record_audit
from backend.agent.contracts.legacy_aee import LEGACY_AEE_SCRIPT_NAMES
from backend.core.database import get_db
from backend.models.enums import PASSING_PLAN_RUN_STATUSES, PlanRunStatus
from backend.models.plan import PlanStep
from backend.models.plan_run import PlanRun
from backend.models.script import Script
from backend.services.plan_parameter_projection import project_script
from backend.services.script_catalog import (
    default_packages_root,
    list_tool_packages,
    sync_scripts_from_manifest,
)
from backend.services.script_catalog_version import invalidate_script_catalog_version_cache
from backend.services.script_tags import get_script_tags

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/scripts", tags=["scripts"])

_VALID_PARAM_TYPES = {"string", "integer", "boolean", "number", "array"}
_VALID_SCRIPT_TYPES = {"python", "shell"}

# A rebaseline changes what precheck expects mid-flight, so it is refused while
# any PlanRun still has work to do. Listed positively rather than as "not
# terminal" so a newly added status defaults to *allowing* the scan instead of
# silently blocking it forever.
_IN_FLIGHT_PLAN_RUN_STATUSES = (
    PlanRunStatus.RUNNING.value,
    PlanRunStatus.QUEUED.value,
    PlanRunStatus.PRECHECK.value,
)


def _validate_param_schema(schema: Dict[str, Any]) -> Optional[str]:
    """Return an error message if *schema* is malformed, else None.

    Rules:
    - Each value must be a dict with a ``type`` key.
    - ``type`` must be one of ``string | integer | boolean | number``.
    - ``required``, if present, must be a bool.
    - ``enum``, if present, must be a list of strings.
    """
    for key, field in schema.items():
        if not isinstance(field, dict):
            return f"param_schema[{key!r}]: expected dict, got {type(field).__name__}"
        ftype = field.get("type")
        if ftype not in _VALID_PARAM_TYPES:
            return (
                f"param_schema[{key!r}].type: must be one of "
                f"{sorted(_VALID_PARAM_TYPES)}, got {ftype!r}"
            )
        req = field.get("required")
        if req is not None and not isinstance(req, bool):
            return f"param_schema[{key!r}].required: must be bool, got {type(req).__name__}"
        enum_val = field.get("enum")
        if enum_val is not None and not isinstance(enum_val, list):
            return f"param_schema[{key!r}].enum: must be list, got {type(enum_val).__name__}"
    return None


class ScriptCreate(BaseModel):
    name: str
    display_name: Optional[str] = None
    category: Optional[str] = None
    script_type: str
    version: str
    nfs_path: str
    content_sha256: str
    param_schema: Dict[str, Any] = Field(default_factory=dict)
    default_params: Dict[str, Any] = Field(default_factory=dict)
    # #171: 脚本能力元数据（如 ["progress_stamps"]）。生产以 scan 登记的
    # capabilities.json 为真源；此字段供手动登记/展示，scan 后会被覆盖。
    capabilities: List[str] = Field(default_factory=list)
    is_active: bool = True
    description: Optional[str] = None

    @model_validator(mode="after")
    def _check_param_schema(self) -> "ScriptCreate":
        if self.script_type not in _VALID_SCRIPT_TYPES:
            raise ValueError(
                f"script_type must be one of {sorted(_VALID_SCRIPT_TYPES)}, got {self.script_type!r}"
            )
        err = _validate_param_schema(self.param_schema)
        if err:
            raise ValueError(err)
        return self


class ScriptUpdate(BaseModel):
    name: Optional[str] = None
    display_name: Optional[str] = None
    category: Optional[str] = None
    script_type: Optional[str] = None
    version: Optional[str] = None
    nfs_path: Optional[str] = None
    content_sha256: Optional[str] = None
    param_schema: Optional[Dict[str, Any]] = None
    default_params: Optional[Dict[str, Any]] = None
    capabilities: Optional[List[str]] = None
    is_active: Optional[bool] = None
    description: Optional[str] = None

    @model_validator(mode="after")
    def _check_param_schema(self) -> "ScriptUpdate":
        if self.script_type is not None and self.script_type not in _VALID_SCRIPT_TYPES:
            raise ValueError(
                f"script_type must be one of {sorted(_VALID_SCRIPT_TYPES)}, got {self.script_type!r}"
            )
        if self.param_schema is not None:
            err = _validate_param_schema(self.param_schema)
            if err:
                raise ValueError(err)
        return self


class ScriptTagsOut(BaseModel):
    """Lightweight UI filtering metadata for a script family (#4182 Phase 2)."""

    role: str
    specialties: List[str] = Field(default_factory=list)
    platforms: List[str] = Field(default_factory=list)


class ToolPackageVersionOut(BaseModel):
    """ADR-0051 只读外置依赖包单版本条目（来源：``tool_manifest.json`` ``kind=tool``）。"""

    version: str
    artifact: Optional[str] = None
    package_sha256: Optional[str] = None
    script: Optional[str] = None
    python: Optional[str] = None
    retired: bool = False


class ToolPackageFamilyOut(BaseModel):
    """ADR-0051 只读外置依赖包族摘要（B20 W3-U4）。"""

    name: str
    kind: str = "tool"
    latest_version: Optional[str] = None
    active_version_count: int = 0
    versions: List[ToolPackageVersionOut] = Field(default_factory=list)


class ScriptOut(BaseModel):
    id: int
    name: str
    display_name: Optional[str]
    category: Optional[str]
    script_type: str
    version: str
    nfs_path: str
    content_sha256: str
    package_sha256: Optional[str] = None
    capabilities: List[str]
    param_schema: Dict[str, Any]
    default_params: Dict[str, Any]
    is_active: bool
    description: Optional[str]
    created_at: datetime
    updated_at: datetime
    parameter_projection: Optional[ScriptParameterProjection] = None
    tags: Optional[ScriptTagsOut] = None


class ScriptScanRetireBlocked(BaseModel):
    """``retire_blocked_versions`` 条目：retired 但仍被 plan_step 引用（#3349）。"""

    name: str
    version: str
    plan_ids: List[int]


class ScriptScanOut(BaseModel):
    """``POST /scripts/scan`` 的注册结果（#3285 类型面收口）。

    与 ``services/script_catalog.ScriptScanResult.to_dict()`` 的 12 个键一一对应
    （键集合相等由 ``backend/tests/api/test_scripts.py`` 钉住）。条目内层保持
    ``Dict[str, str]``：键集随来源分支不同（conflicts / rebaselined /
    package_conflicts / package_missing / unregistered_active /
    deactivated_versions），本单只对齐类型面，不窄化内层形状。
    ``retire_blocked_versions``（#3349，ADR-0023 D6 源头守卫）形状确定
    （name/version/plan_ids），用具名内层模型。
    """

    created: int
    skipped: int
    deactivated: int
    conflicts: List[Dict[str, str]]
    rebaselined: List[Dict[str, str]]
    package_backfilled: int
    package_conflicts: List[Dict[str, str]]
    package_missing: List[Dict[str, str]]
    unregistered_active: List[Dict[str, str]]
    deactivated_versions: List[Dict[str, str]]
    retire_blocked: int
    retire_blocked_versions: List[ScriptScanRetireBlocked]


def _manifest_path() -> str | None:
    """ADR-0051：Git 唯一事实源。`STP_TOOL_MANIFEST` 可覆盖（测试/站点 bundle 根），缺省仓根。"""
    explicit = (os.getenv("STP_TOOL_MANIFEST") or "").strip()
    return explicit or None


def _script_runtime_root() -> str | None:
    return os.getenv("STP_SCRIPT_RUNTIME_ROOT")


def _script_out(script: Script) -> ScriptOut:
    projection = project_script(
        script_name=script.name,
        script_version=script.version,
        param_schema=script.param_schema or {},
        default_params=script.default_params or {},
    )
    return ScriptOut(
        id=script.id,
        name=script.name,
        display_name=script.display_name,
        category=script.category,
        script_type=script.script_type,
        version=script.version,
        nfs_path=script.nfs_path,
        content_sha256=script.content_sha256,
        package_sha256=script.package_sha256,
        capabilities=list(script.capabilities or []),
        param_schema=script.param_schema or {},
        default_params=script.default_params or {},
        is_active=script.is_active,
        description=script.description,
        created_at=script.created_at,
        updated_at=script.updated_at,
        parameter_projection=projection,
        tags=ScriptTagsOut(**get_script_tags(script.name)),
    )


def _raise_if_legacy_aee_script(name: str, version: str) -> None:
    if name not in LEGACY_AEE_SCRIPT_NAMES:
        return
    raise HTTPException(
        status_code=422,
        detail={
            "code": "LEGACY_AEE_SCRIPTS_DISABLED",
            "scripts": [f"{name}:{version}"],
        },
    )


def _raise_if_hidden_legacy_aee_script_row(script: Script | None) -> None:
    if script is None:
        raise HTTPException(status_code=404, detail="script not found")
    if script.name in LEGACY_AEE_SCRIPT_NAMES:
        raise HTTPException(status_code=404, detail="script not found")


# ---------------------------------------------------------------------------
# Agent auth bypass — 允许 Agent 通过 X-Agent-Secret 读取脚本目录,
# 避免 ScriptRegistry 401 后退化到过期 SQLite 缓存。
# ---------------------------------------------------------------------------

def _try_verify_agent(
    x_agent_secret: Optional[str] = Header(None, alias="X-Agent-Secret"),
) -> bool:
    """若 X-Agent-Secret 头与 AGENT_SECRET 匹配则返回 True;未提供/未配置返回 False;不匹配抛 401。

    调用方: ``_agent_or_user`` 在用户认证前优先尝试本函数,命中则跳过用户认证。
    """
    provided = (x_agent_secret or "").strip()
    if not provided:
        return False
    try:
        expected = require_agent_secret()
    except AgentSecretNotConfiguredError:
        return False
    if not secrets.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="invalid agent secret")
    return True


def _require_auth(
    x_agent_secret: Optional[str] = Header(None, alias="X-Agent-Secret"),
    current_user: Optional[User] = Depends(get_current_user),
) -> None:
    """Agent 或用户任一认证通过即放行;两者都缺则 401。

    - X-Agent-Secret 有效 → 直接放行(Agent 路径)
    - X-Agent-Secret 无效/未提供 → 回退到 User Bearer/Cookie 认证
    - 两者都缺 → 401
    """
    if _try_verify_agent(x_agent_secret):
        return
    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _referencing_plan_ids(db: Session, script: Script) -> list[int]:
    query = (
        db.query(PlanStep.plan_id)
        .filter(
            PlanStep.script_name == script.name,
            PlanStep.script_version == script.version,
        )
        .distinct()
        .order_by(PlanStep.plan_id)
    )
    rows = query.all()
    return [row.plan_id for row in rows]


def _ensure_script_can_be_deactivated(db: Session, script: Script) -> None:
    if not script.is_active:
        return
    plan_ids = _referencing_plan_ids(db, script)
    if not plan_ids:
        return
    raise HTTPException(
        status_code=409,
        detail={
            "code": "SCRIPT_STILL_REFERENCED",
            "message": "script is still referenced by plan steps; update those plans before deactivation",
            "script": f"{script.name}:{script.version}",
            "plan_ids": plan_ids,
        },
    )


@router.get("/categories", response_model=ApiResponse[List[str]])
def list_script_categories(
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    rows = (
        db.query(distinct(Script.category))
        .filter(
            Script.category.isnot(None),
            Script.name.notin_(tuple(LEGACY_AEE_SCRIPT_NAMES)),
        )
        .order_by(Script.category)
        .all()
    )
    return ok([row[0] for row in rows if row[0]])


@router.get("/tool-packages", response_model=ApiResponse[List[ToolPackageFamilyOut]])
def list_script_tool_packages(
    _current_user: User = Depends(get_current_active_user),
):
    """只读透出 ``tool_manifest.json`` 中的 ``kind=tool`` 依赖包清单（ADR-0051 / B20 W3-U4）。"""
    rows = list_tool_packages(_manifest_path())
    return ok([ToolPackageFamilyOut.model_validate(item) for item in rows])


@router.post("/scan", response_model=ApiResponse[ScriptScanOut])
def scan_scripts(
    force_rebaseline: bool = Query(
        False,
        description=(
            "Re-anchor stored content_sha256 / support manifest / capabilities to the "
            "published package for versions reported as conflicts. Packages are immutable, "
            "so a conflict means the DB row drifted; refused while any PlanRun is in flight."
        ),
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
    request: Request = None,
):
    """ADR-0051 Phase 3：注册输入 = `tool_manifest.json`（Git 唯一事实源）+ 站点包源 `packages/`。

    不再扫描任何检出目录（ADR-0046 病根已随版本目录退役）；退役由 manifest `retired:true`
    显式驱动；活跃行不在 manifest 只报告 `unregistered_active`，绝不反激活。
    """
    if force_rebaseline:
        in_flight = (
            db.query(PlanRun.id)
            .filter(PlanRun.status.in_(_IN_FLIGHT_PLAN_RUN_STATUSES))
            .limit(1)
            .first()
        )
        if in_flight is not None:
            raise_api_http_error(
                status_code=409,
                code="PLAN_RUN_IN_FLIGHT",
                message=(
                    "cannot rebaseline script checksums while a PlanRun is in "
                    "flight; wait for it to reach a terminal status"
                ),
            )
    try:
        result = sync_scripts_from_manifest(
            db,
            _manifest_path(),
            default_packages_root(),
            _script_runtime_root(),
            force_rebaseline=force_rebaseline,
        )
    except FileNotFoundError as exc:
        raise_api_http_error(
            status_code=503,
            code="PACKAGES_ROOT_NOT_CONFIGURED",
            message=str(exc),
        )
    record_audit(
        db,
        action="scan_rebaseline" if force_rebaseline else "scan",
        resource_type="script",
        details=result.to_dict(),
        user_id=current_user.id,
        username=current_user.username,
        request=request,
    )
    db.commit()
    return ok(result.to_dict())


@router.get("", response_model=ApiResponse[List[ScriptOut]])
def list_scripts(
    is_active: Optional[bool] = None,
    category: Optional[str] = None,
    db: Session = Depends(get_db),
    _auth: None = Depends(_require_auth),
):
    query = (
        db.query(Script)
        .filter(Script.name.notin_(tuple(LEGACY_AEE_SCRIPT_NAMES)))
        .order_by(Script.name, Script.version)
    )
    if is_active is not None:
        query = query.filter(Script.is_active.is_(is_active))
    if category is not None:
        query = query.filter(Script.category == category)
    return ok([_script_out(script) for script in query.all()])


@router.post("", response_model=ApiResponse[ScriptOut], status_code=201)
def create_script(
    payload: ScriptCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
    request: Request = None,
):
    _raise_if_legacy_aee_script(payload.name, payload.version)
    existing = (
        db.query(Script)
        .filter(Script.name == payload.name, Script.version == payload.version)
        .first()
    )
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail=f"script name/version already exists: {payload.name} {payload.version}",
        )

    now = datetime.now(timezone.utc)
    script = Script(
        name=payload.name,
        display_name=payload.display_name,
        category=payload.category,
        script_type=payload.script_type,
        version=payload.version,
        nfs_path=payload.nfs_path,
        content_sha256=payload.content_sha256,
        capabilities=payload.capabilities,
        param_schema=payload.param_schema,
        default_params=payload.default_params,
        is_active=payload.is_active,
        description=payload.description,
        created_at=now,
        updated_at=now,
    )
    db.add(script)
    try:
        db.flush()
        record_audit(
            db,
            action="create",
            resource_type="script",
            resource_id=script.id,
            details={"name": script.name, "version": script.version, "is_active": script.is_active},
            user_id=current_user.id,
            username=current_user.username,
            request=request,
        )
        db.commit()
        invalidate_script_catalog_version_cache()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=f"script name/version already exists: {payload.name} {payload.version}",
        ) from exc
    db.refresh(script)
    return ok(_script_out(script))


@router.get("/{script_id}", response_model=ApiResponse[ScriptOut])
def get_script(
    script_id: int,
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    script = db.get(Script, script_id)
    _raise_if_hidden_legacy_aee_script_row(script)
    return ok(_script_out(script))


@router.put("/{script_id}", response_model=ApiResponse[ScriptOut])
def update_script(
    script_id: int,
    payload: ScriptUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
    request: Request = None,
):
    script = db.get(Script, script_id)
    _raise_if_hidden_legacy_aee_script_row(script)
    _raise_if_legacy_aee_script(script.name, script.version)

    # ADR-0020 / ADR-0021 D9 + #790：契约字段不可原地修改。
    # 改 name/version 会让 PlanStep 的 (name, version) 引用键失配；改
    # nfs_path/content_sha256 等价于 force_rebaseline 却跳过在途 PlanRun 守卫。
    # 磁盘漂移只走 POST /scripts/scan[?force_rebaseline=true]，标识变更用新
    # 版本表达；display_name/category/description 等展示字段保持可改。
    contract_changed = [
        field
        for field in ("name", "version", "nfs_path", "content_sha256")
        if getattr(payload, field) is not None
        and getattr(payload, field) != getattr(script, field)
    ]
    if contract_changed:
        raise HTTPException(
            status_code=422,
            detail=(
                "contract fields cannot be changed on an existing version "
                f"({', '.join(contract_changed)}); use POST /scripts/scan"
                "[?force_rebaseline=true] for disk drift or create a new "
                "script version instead"
            ),
        )

    # ADR-0020: changing default_params on an existing version is rejected;
    # the caller must create a new version instead.
    if payload.default_params is not None and payload.default_params != (script.default_params or {}):
        raise HTTPException(
            status_code=422,
            detail="default_params cannot be changed on an existing version; create a new script version instead",
        )

    if payload.is_active is False:
        _ensure_script_can_be_deactivated(db, script)

    for field in (
        "name",
        "display_name",
        "category",
        "script_type",
        "version",
        "nfs_path",
        "content_sha256",
        "capabilities",
        "param_schema",
        "default_params",
        "is_active",
        "description",
    ):
        value = getattr(payload, field)
        if value is not None:
            setattr(script, field, value)
    script.updated_at = datetime.now(timezone.utc)
    record_audit(
        db,
        action="update",
        resource_type="script",
        resource_id=script.id,
        details={"name": script.name, "version": script.version, "is_active": script.is_active},
        user_id=current_user.id,
        username=current_user.username,
        request=request,
    )
    db.commit()
    try:
        from backend.services.script_catalog_version import (
            invalidate_script_catalog_version_cache,
        )

        invalidate_script_catalog_version_cache()
    except Exception:
        # #739 面② 分诊：同 script_catalog 扫描路径——缓存带 TTL（默认 30s），
        # 失效失败自愈；脚本写操作本身已 commit，不因缓存层失败改判失败。
        pass
    db.refresh(script)
    return ok(_script_out(script))


class ScriptVersionCreate(BaseModel):
    version: str
    nfs_path: str
    content_sha256: str
    param_schema: Dict[str, Any] = Field(default_factory=dict)
    default_params: Dict[str, Any] = Field(...)
    description: Optional[str] = None

    @model_validator(mode="after")
    def _check_param_schema(self) -> "ScriptVersionCreate":
        err = _validate_param_schema(self.param_schema)
        if err:
            raise ValueError(err)
        return self

    @model_validator(mode="after")
    def _check_version_contract(self) -> "ScriptVersionCreate":
        """#1026：SHA 与路径契约——防「必败版本」入库。

        - content_sha256 必须是 64 位 hex（空 / 短 / 非 hex 直接 422）：空 SHA
          版本创建后必然无法匹配实际文件，precheck script_verify_failed；
        - nfs_path 必须落在 ``v{version}/`` 目录下：静默复用旧版本路径时，
          扫描按路径找文件，版本目录不存在会被判磁盘缺失并停用（R08-F06）。
        """
        if not re.fullmatch(r"[0-9a-fA-F]{64}", self.content_sha256 or ""):
            raise ValueError(
                "content_sha256 must be a 64-character hex sha256 digest"
            )
        path = self.nfs_path.strip().replace("\\", "/")
        if f"/v{self.version.strip()}/" not in f"/{path}/":
            raise ValueError(
                f"nfs_path must live under the version directory "
                f"v{self.version}/ (got: {self.nfs_path})"
            )
        return self


@router.post("/{name}/versions", response_model=ApiResponse[ScriptOut], status_code=201)
def create_script_version(
    name: str,
    payload: ScriptVersionCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
    request: Request = None,
):
    """Create a new version of an existing script.

    ``default_params`` is required — it defines the canonical defaults
    for this version and must not be changed after creation.
    """
    _raise_if_legacy_aee_script(name, payload.version)
    existing = (
        db.query(Script)
        .filter(Script.name == name, Script.version == payload.version)
        .first()
    )
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail=f"script version already exists: {name} {payload.version}",
        )

    # Inherit category/script_type from the latest active version
    latest = (
        db.query(Script)
        .filter(Script.name == name, Script.is_active.is_(True))
        .order_by(Script.created_at.desc())
        .first()
    )
    if latest is None:
        raise HTTPException(status_code=404, detail=f"script '{name}' not found")

    now = datetime.now(timezone.utc)
    script = Script(
        name=name,
        display_name=latest.display_name,
        category=latest.category,
        script_type=latest.script_type,
        version=payload.version,
        nfs_path=payload.nfs_path,
        content_sha256=payload.content_sha256,
        param_schema=payload.param_schema,
        default_params=payload.default_params,
        is_active=True,
        description=payload.description,
        created_at=now,
        updated_at=now,
    )
    db.add(script)
    try:
        db.flush()
        record_audit(
            db,
            action="create_version",
            resource_type="script",
            resource_id=script.id,
            details={"name": script.name, "version": script.version},
            user_id=current_user.id,
            username=current_user.username,
            request=request,
        )
        db.commit()
        invalidate_script_catalog_version_cache()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=f"script version already exists: {name} {payload.version}",
        ) from exc
    db.refresh(script)
    return ok(_script_out(script))


@router.delete("/{script_id}", response_model=ApiResponse[dict])
def deactivate_script(
    script_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
    request: Request = None,
):
    script = db.get(Script, script_id)
    _raise_if_hidden_legacy_aee_script_row(script)
    _ensure_script_can_be_deactivated(db, script)
    script.is_active = False
    script.updated_at = datetime.now(timezone.utc)
    record_audit(
        db,
        action="deactivate",
        resource_type="script",
        resource_id=script.id,
        details={"name": script.name, "version": script.version},
        user_id=current_user.id,
        username=current_user.username,
        request=request,
    )
    db.commit()
    invalidate_script_catalog_version_cache()
    return ok({"deactivated": script_id})


# ADR-0029 P2-10：脚本使用统计——「被哪些项目的 Plan 用过 / 各自成功率」

class ScriptVersionUsedOut(BaseModel):
    script_version: str
    run_count: int = 0
    success_count: int = 0
    success_rate: float = 0.0


class ScriptUsageProjectOut(BaseModel):
    project_key: str
    plan_count: int = 0
    run_count: int = 0
    success_count: int = 0
    success_rate: float = 0.0
    versions_used: List[ScriptVersionUsedOut] = []


class ScriptUsageVersionProjectOut(BaseModel):
    project_key: str
    run_count: int = 0
    success_count: int = 0
    success_rate: float = 0.0


class ScriptUsageVersionOut(BaseModel):
    """#706：版本级执行事实（退役判据的「运行使用」侧）。"""

    script_version: str
    run_count: int = 0
    success_count: int = 0
    success_rate: float = 0.0
    project_count: int = 0
    projects: List[ScriptUsageVersionProjectOut] = []


class ScriptUsageOut(BaseModel):
    script_id: int
    days: int
    projects: List[ScriptUsageProjectOut] = []
    versions: List[ScriptUsageVersionOut] = []


def _merge_script_usage_versions(exec_rows: list) -> List[ScriptUsageVersionOut]:
    """#706：把执行事实按「版本 → 项目」再聚合一遍（与项目视角同源数据）。

    只含窗口内有执行记录的版本——配置引用（plan_step）锚定的是被查询版本自身，
    零执行版本不进本列表，恰好是退役判据需要的「近期无人跑」信号。
    """
    versions_map: dict[str, dict[str, dict]] = {}
    for key, version_used, run_count, success_count in exec_rows:
        if not key or not version_used:
            continue
        projects = versions_map.setdefault(version_used, {})
        stats = projects.setdefault(key, {"run_count": 0, "success_count": 0})
        stats["run_count"] += int(run_count or 0)
        stats["success_count"] += int(success_count or 0)

    versions: List[ScriptUsageVersionOut] = []
    for version_used, projects in sorted(
        versions_map.items(),
        key=lambda item: (
            -sum(p["run_count"] for p in item[1].values()),
            item[0],
        ),
    ):
        run_count = sum(p["run_count"] for p in projects.values())
        success_count = sum(p["success_count"] for p in projects.values())
        versions.append(ScriptUsageVersionOut(
            script_version=version_used,
            run_count=run_count,
            success_count=success_count,
            success_rate=round(success_count / run_count, 2) if run_count else 0.0,
            project_count=len(projects),
            projects=[
                ScriptUsageVersionProjectOut(
                    project_key=key,
                    run_count=stats["run_count"],
                    success_count=stats["success_count"],
                    success_rate=(
                        round(stats["success_count"] / stats["run_count"], 2)
                        if stats["run_count"]
                        else 0.0
                    ),
                )
                for key, stats in sorted(
                    projects.items(),
                    key=lambda item: (-item[1]["run_count"], item[0]),
                )
            ],
        ))
    return versions


def _merge_script_usage_projects(
    *,
    script_version: str,
    config_rows: list,
    exec_rows: list,
) -> List[ScriptUsageProjectOut]:
    """合并配置引用（plan_step）与执行事实（plan_snapshot）。"""
    projects_map: dict[str, dict] = {}

    for key, plan_count in config_rows:
        if not key:
            continue
        entry = projects_map.setdefault(
            key,
            {"plan_count": 0, "versions": {}},
        )
        entry["plan_count"] = int(plan_count or 0)

    for key, version_used, run_count, success_count in exec_rows:
        if not key or not version_used:
            continue
        entry = projects_map.setdefault(
            key,
            {"plan_count": 0, "versions": {}},
        )
        entry["versions"][version_used] = {
            "run_count": int(run_count or 0),
            "success_count": int(success_count or 0),
        }

    projects: List[ScriptUsageProjectOut] = []
    for key, data in sorted(
        projects_map.items(),
        key=lambda item: -sum(v["run_count"] for v in item[1]["versions"].values()),
    ):
        versions_used = [
            ScriptVersionUsedOut(
                script_version=version_used,
                run_count=stats["run_count"],
                success_count=stats["success_count"],
                success_rate=(
                    round(stats["success_count"] / stats["run_count"], 2)
                    if stats["run_count"]
                    else 0.0
                ),
            )
            for version_used, stats in sorted(
                data["versions"].items(),
                key=lambda item: -item[1]["run_count"],
            )
        ]
        my_stats = data["versions"].get(
            script_version,
            {"run_count": 0, "success_count": 0},
        )
        run_count = my_stats["run_count"]
        success_count = my_stats["success_count"]
        projects.append(ScriptUsageProjectOut(
            project_key=key,
            plan_count=data["plan_count"],
            run_count=run_count,
            success_count=success_count,
            success_rate=round(success_count / run_count, 2) if run_count else 0.0,
            versions_used=versions_used,
        ))
    return projects


@router.get("/{script_id}/usage", response_model=ApiResponse[ScriptUsageOut])
def get_script_usage(
    script_id: int,
    days: int = Query(30, ge=1, le=365),
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    """ADR-0029 P2-10：脚本被哪些项目的 Plan 使用过（run 维度成功率）。

  plan_count 来自 plan_step（当前配置引用）；run_count / versions_used
  来自 plan_run.plan_snapshot（历史执行事实）。两者口径刻意分离，供
  退役判据「配置零引用 vs 近期仍有执行」交叉校验。
    """
    script = db.get(Script, script_id)
    _raise_if_hidden_legacy_aee_script_row(script)

    since = datetime.now(timezone.utc) - timedelta(days=days)
    params = {
        "since": since,
        "name": script.name,
        "version": script.version,
    }
    config_rows = db.execute(
        text(
            """
            SELECT tp.project_key, COUNT(DISTINCT p.id) AS plan_count
            FROM plan_step ps
            JOIN plan p ON p.id = ps.plan_id
            LEFT JOIN test_project tp ON tp.id = p.project_id
            WHERE ps.script_name = :name
              AND ps.script_version = :version
            GROUP BY tp.project_key
            """
        ),
        params,
    ).all()
    exec_rows = db.execute(
        text(
            """
            SELECT
                tp.project_key,
                step->>'script_version' AS script_version,
                COUNT(DISTINCT pr.id) AS run_count,
                COUNT(DISTINCT pr.id) FILTER (
                    WHERE pr.status IN :passing
                ) AS success_count
            FROM plan_run pr
            JOIN test_project tp ON tp.id = pr.project_id
            CROSS JOIN LATERAL jsonb_array_elements(
                COALESCE(pr.plan_snapshot->'steps', '[]'::jsonb)
            ) AS step
            WHERE pr.started_at >= :since
              AND step->>'script_name' = :name
            GROUP BY tp.project_key, step->>'script_version'
            """
        ).bindparams(bindparam("passing", expanding=True)),
        # #3101：分子与分母同口径——PARTIAL_SUCCESS 算通过（与链触发/种子验收同判）。
        {**params, "passing": sorted(PASSING_PLAN_RUN_STATUSES)},
    ).all()

    projects = _merge_script_usage_projects(
        script_version=script.version,
        config_rows=config_rows,
        exec_rows=exec_rows,
    )
    versions = _merge_script_usage_versions(exec_rows)
    return ok(ScriptUsageOut(
        script_id=script.id, days=days, projects=projects, versions=versions,
    ))

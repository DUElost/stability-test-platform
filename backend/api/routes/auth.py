"""Authentication API routes."""
import logging
import secrets
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Header, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from backend.core.agent_secret import AgentSecretNotConfiguredError, require_agent_secret
from backend.services.audit_writer import record_audit
from backend.core.database import get_async_db, get_db
from backend.core.login_lockout import (
    UNKNOWN_ACCOUNT_KEY,
    AccountLocked,
    InvalidCredentials,
    guarded_attempt,
)
from backend.api.auth_cookies import clear_auth_cookies, set_auth_cookies
from backend.core.security import (
    ACCESS_COOKIE_NAME,
    REFRESH_COOKIE_NAME,
    PasswordStr,
    create_access_token,
    create_refresh_token,
    decode_token,
    get_password_hash,
    is_public_register_allowed,
    verify_password,
)
from backend.models.user import User
from backend.services.auth_session import (
    authenticate_token,
    authenticate_token_async,
    resolve_payload_user,
)
from backend.services.token_blacklist import is_revoked, revoke

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/token", auto_error=False)

# 时序均衡用的固定 dummy 哈希(#281 CR Major):用户不存在时也执行一次
# bcrypt,消除用户名枚举的响应时间通道。固定值避免每次 import 重新哈希。
_TIMING_DUMMY_HASH = (
    "$2b$12$mKmFBdE729BO8tVc8vrT..6cJv.s3MqNkxX91C/NpXaTyf2xYLCWC"
)


def verify_agent_secret(x_agent_secret: Optional[str] = Header(None)) -> bool:
    """Verify agent secret for callback endpoints.

    secrets.compare_digest 防时序攻击。
    """
    try:
        expected = require_agent_secret()
    except AgentSecretNotConfiguredError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    provided = x_agent_secret or ""
    if not secrets.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid agent secret",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return True


class UserCreate(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    # PasswordStr:8–128 字符且 ≤72 UTF-8 字节(bcrypt 硬限制,#281 CR Major)
    password: PasswordStr
    # role is intentionally excluded to prevent privilege escalation
    # new users are always created with "user" role


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    role: str
    is_active: str
    created_at: datetime


class TokenOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class SessionOut(BaseModel):
    ok: bool = True


class TokenRefresh(BaseModel):
    refresh_token: str


def _authenticate_user(db: Session, username: str, password: str) -> User:
    # 锁定键 = 数据库账户身份(#281 P1):已注册账户用 user.id;未注册用户名
    # 一律归入共享的 UNKNOWN_ACCOUNT_KEY 桶(#281 CR Major:按用户名逐名
    # 跟踪的键空间由攻击者控制,可占满跟踪表让真实账户失去锁定保护)。
    # users.username 为大小写敏感普通 String,因此锁定键不归一大小写——
    # 大小写不同的两个账户既不共享锁定桶,也无法用变体拼写互相触发锁定。
    user = db.query(User).filter(User.username == username).first()
    lock_key = str(user.id) if user else UNKNOWN_ACCOUNT_KEY

    def _verify() -> bool:
        if user is None:
            # 时序均衡(#281 CR Major):用户不存在时也对固定 dummy 哈希做
            # 一次 bcrypt,使「存在/不存在」两条路径计算量一致,消除用户名
            # 枚举的响应时间通道。
            verify_password(password, _TIMING_DUMMY_HASH)
            return False
        return verify_password(password, user.hashed_password)

    try:
        # 账户分片锁内完成「检查锁定→密码验证→失败计数/成功清零」:并发
        # 请求无法同时通过初始锁定检查后在同一批次越阈值试密(#281 CR Major)。
        guarded_attempt(lock_key, _verify)
    except AccountLocked as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed attempts. Retry in {exc.remaining}s.",
            headers={"Retry-After": str(exc.remaining)},
        ) from None
    except InvalidCredentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None

    if user.is_active != "Y":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User account is disabled",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user.last_login = datetime.now(timezone.utc)
    db.commit()
    return user


def _issue_token_pair(user: User) -> tuple[str, str]:
    # R02-D1（#900）：sub=不可变 PK——username 是可复用业务键（删建同名≠同一
    # 身份）；username/role 降为信息性 claim，鉴权决策只信 DB 行。
    # R02-D2（#902）：ver=会话纪元，bump 后携带旧 ver 的 token 立即失效。
    access_token = create_access_token(
        data={
            "sub": str(user.id),
            "username": user.username,
            "role": user.role,
            "ver": user.token_version,
        }
    )
    refresh_token = create_refresh_token(
        data={"sub": str(user.id), "username": user.username, "ver": user.token_version}
    )
    return access_token, refresh_token


def get_current_user(
    request: Request,
    token: Optional[str] = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> Optional[User]:
    """Get current user from JWT token.

    Returns None only when neither bearer header nor auth cookie is present.
    Raises 401 if token is invalid.
    """
    if not token:
        token = request.cookies.get(ACCESS_COOKIE_NAME)

    if not token:
        return None

    # R02-D3（#903）：校验链收敛到 auth_session 单一函数（签名/type/exp →
    # PK 查库 → is_active → ver 纪元），与 metrics/Socket.IO 同强度。
    user = authenticate_token(db, token, expected_type="access")
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return user


def _refresh_unauthorized(detail: str) -> JSONResponse:
    response = JSONResponse(
        status_code=status.HTTP_401_UNAUTHORIZED,
        content={"detail": detail},
        headers={"WWW-Authenticate": "Bearer"},
    )
    clear_auth_cookies(response)
    return response


def get_current_active_user(
    current_user: Optional[User] = Depends(get_current_user),
) -> User:
    """Get current active user, requiring authentication."""
    if not current_user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return current_user


def require_admin(current_user: User = Depends(get_current_active_user)) -> User:
    """Require admin role."""
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required",
        )
    return current_user


async def get_current_user_async(
    request: Request,
    token: Optional[str] = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_async_db),
) -> Optional[User]:
    """Get current user from JWT token via the pure-async DB pool (ADR-0074 D2).

    Returns None only when neither bearer header nor auth cookie is present.
    Raises 401 if token is invalid.

    Cookie/Bearer extraction order and the 401 contract mirror ``get_current_user``:
    Authorization: Bearer wins; the access cookie is only used when no bearer token
    is present.
    """
    if not token:
        token = request.cookies.get(ACCESS_COOKIE_NAME)

    if not token:
        return None

    user = await authenticate_token_async(db, token, expected_type="access")
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return user


async def get_current_active_user_async(
    current_user: Optional[User] = Depends(get_current_user_async),
) -> User:
    """Get current active user, requiring authentication (pure-async)."""
    if not current_user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return current_user


async def require_admin_async(
    current_user: User = Depends(get_current_active_user_async),
) -> User:
    """Require admin role (pure-async)."""
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required",
        )
    return current_user


@router.post("/register", response_model=UserOut)
def register(payload: UserCreate, request: Request, db: Session = Depends(get_db)):
    """Register a new user."""
    if not is_public_register_allowed():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Public registration is disabled",
        )
    existing = db.query(User).filter(User.username == payload.username).first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Username already exists",
        )

    user = User(
        username=payload.username,
        hashed_password=get_password_hash(payload.password),
        role="user",  # Force default role to prevent privilege escalation
    )
    db.add(user)
    db.flush()
    db.refresh(user)
    record_audit(
        db,
        action="register",
        resource_type="user",
        resource_id=user.id,
        username=user.username,
        user_id=user.id,
        request=request,
    )
    # 审计与主变更同事务提交:get_db 不自动 commit,post-commit 的审计会随
    # 会话关闭被回滚(#281 CR 意见)。
    db.commit()
    return user


@router.post("/login", response_model=SessionOut)
def login(
    response: Response,
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    """Login and establish a browser session via HttpOnly cookies."""
    try:
        user = _authenticate_user(db, form_data.username, form_data.password)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_401_UNAUTHORIZED:
            record_audit(
                db,
                action="login_failed",
                resource_type="user",
                resource_id=form_data.username,
                username=form_data.username,
                details={"reason": exc.detail},
                request=request,
            )
            # 失败审计独立落库(#281 P1):get_db 不自动 commit,此处若
            # 不提交,审计行会随异常抛出后的会话关闭整体回滚。
            db.commit()
        elif exc.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
            # 锁定命中是暴力破解的关键信号(#281 CR):此前 429 不进审计。
            record_audit(
                db,
                action="login_locked",
                resource_type="user",
                resource_id=form_data.username,
                username=form_data.username,
                details={"reason": exc.detail},
                request=request,
            )
            db.commit()
        raise
    access_token, refresh_token = _issue_token_pair(user)
    set_auth_cookies(response, access_token, refresh_token)
    record_audit(
        db,
        action="login",
        resource_type="session",
        resource_id=user.id,
        username=user.username,
        user_id=user.id,
        request=request,
    )
    # _authenticate_user 已 commit(last_login),此处需再 commit 落审计
    db.commit()
    return {"ok": True}


@router.post("/token", response_model=TokenOut)
def issue_token(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    """Issue bearer tokens for Swagger, scripts, and manual API clients."""
    try:
        user = _authenticate_user(db, form_data.username, form_data.password)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_401_UNAUTHORIZED:
            record_audit(
                db,
                action="token_failed",
                resource_type="user",
                resource_id=form_data.username,
                username=form_data.username,
                details={"reason": exc.detail},
                request=request,
            )
            # 失败审计独立落库(#281 P1),同 login_failed。
            db.commit()
        elif exc.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
            # 锁定命中审计(#281 CR),同 login_locked。
            record_audit(
                db,
                action="token_locked",
                resource_type="user",
                resource_id=form_data.username,
                username=form_data.username,
                details={"reason": exc.detail},
                request=request,
            )
            db.commit()
        raise
    access_token, refresh_token = _issue_token_pair(user)
    record_audit(
        db,
        action="token_issued",
        resource_type="session",
        resource_id=user.id,
        username=user.username,
        user_id=user.id,
        request=request,
    )
    db.commit()
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
    }


@router.post("/refresh", response_model=SessionOut)
def refresh(
    request: Request,
    response: Response,
    payload: TokenRefresh | None = None,
    db: Session = Depends(get_db),
):
    """Refresh access token using refresh token."""
    refresh_token = payload.refresh_token if payload else None
    if not refresh_token:
        refresh_token = request.cookies.get(REFRESH_COOKIE_NAME)
    if not refresh_token:
        return _refresh_unauthorized("Invalid refresh token")

    payload_data = decode_token(refresh_token, expected_type="refresh")
    if not payload_data:
        return _refresh_unauthorized("Invalid refresh token")

    jti = payload_data.get("jti")
    if jti:
        if is_revoked(db, jti):
            record_audit(
                db,
                action="refresh_rejected",
                resource_type="session",
                resource_id=jti,
                details={"reason": "jti_revoked"},
                request=request,
            )
            # 拒绝路径审计独立落库(#281 P1):返回前提交,否则随会话关闭回滚。
            db.commit()
            return _refresh_unauthorized("Invalid refresh token")
    else:
        # ADR-0024 grace 期已于 2026-06-21 结束:本提交之前签发、无 jti 的
        # refresh token 一律拒绝(黑名单机制对无 jti token 本就无效,
        # 继续放行会让存量旧 token 无限期可重放)。
        record_audit(
            db,
            action="refresh_rejected",
            resource_type="session",
            details={"reason": "missing_jti_after_grace"},
            request=request,
        )
        logger.warning(
            "refresh_token_missing_jti rejected_after_grace sub=%s",
            payload_data.get("username") or payload_data.get("sub"),
        )
        # 拒绝路径审计独立落库(#281 P1)。
        db.commit()
        return _refresh_unauthorized("Invalid refresh token")

    user = resolve_payload_user(db, payload_data)
    if not user:
        return _refresh_unauthorized("Invalid refresh token")

    # R02-D4（#901）/ #1496：签发必须以服务端原子消费成功为前提。
    # is_revoked 只挡住顺序重放；并发交错下两请求均可越过该检查，
    # 此时唯有 revoke() 的首次插入胜出（True）才能继续签发——冲突（False）
    # 表示另一路已消费（rotation/logout），必须 401，不得再发新对。
    # revoke 内部落库提交；审计同事务落库（#281 纪律）。
    expires_at = datetime.fromtimestamp(payload_data["exp"], tz=timezone.utc)
    consumed = revoke(db, jti=jti, expires_at=expires_at, reason="rotation")
    if not consumed:
        record_audit(
            db,
            action="refresh_rejected",
            resource_type="session",
            resource_id=jti,
            username=user.username,
            user_id=user.id,
            details={"reason": "jti_consume_conflict"},
            request=request,
        )
        db.commit()
        return _refresh_unauthorized("Invalid refresh token")
    record_audit(
        db,
        action="refresh",
        resource_type="session",
        resource_id=user.id,
        username=user.username,
        user_id=user.id,
        details={"reason": "rotation", "rotated_jti": jti},
        request=request,
    )
    db.commit()

    access_token, refresh_token = _issue_token_pair(user)
    set_auth_cookies(response, access_token, refresh_token)
    return {"ok": True}


@router.post("/logout")
def logout(
    request: Request,
    response: Response,
    payload: TokenRefresh | None = None,
    db: Session = Depends(get_db),
):
    """Clear auth cookies and blacklist the presented refresh jti.

    幂等:重复 logout / 已黑 jti / 解码失败的 token 都返回 200,不暴露细节给探测。
    """
    refresh_token = payload.refresh_token if payload else None
    if not refresh_token:
        refresh_token = request.cookies.get(REFRESH_COOKIE_NAME)

    if refresh_token:
        decoded = decode_token(refresh_token, expected_type="refresh")
        if decoded:
            jti = decoded.get("jti")
            exp_ts = decoded.get("exp")
            if jti and exp_ts:
                expires_at = datetime.fromtimestamp(exp_ts, tz=timezone.utc)
                revoke(db, jti=jti, expires_at=expires_at, reason="logout")
                record_audit(
                    db,
                    action="logout",
                    resource_type="session",
                    resource_id=jti,
                    username=decoded.get("username") or decoded.get("sub"),
                    details={"reason": "logout"},
                    request=request,
                )
                # 与 revoke 同事务提交审计(#281 CR 意见)
                db.commit()

    clear_auth_cookies(response)
    return {"ok": True}


@router.get("/me", response_model=UserOut)
def get_me(current_user: User = Depends(get_current_active_user)):
    """Get current user info."""
    return current_user

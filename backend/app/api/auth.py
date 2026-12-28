"""Authentication and authorization endpoints for the VanguardCOD SaaS merchant platform."""

from __future__ import annotations

import secrets
import time
from collections import deque

from fastapi import APIRouter, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.deps import DbDep, PrincipalDep, home_tenant, tenant_for_api_key
from app.config import get_settings
from app.db.models import StoreUser, Tenant
from app.schemas import (
    LoginRequest,
    LoginResponse,
    RegisterStoreRequest,
    RegisterStoreResponse,
    TenantOut,
    UserOut,
)
from app.security import hash_api_key, hash_password, sign_token, verify_password
from app.users import find_user

router = APIRouter(prefix="/auth", tags=["auth"])


FAILED_LOGIN_LIMIT = 8
FAILED_LOGIN_WINDOW_SECONDS = 600
_failed_logins: dict[tuple[str, str], deque[float]] = {}


def _recent_failures(key: tuple[str, str]) -> deque[float]:
    cutoff = time.monotonic() - FAILED_LOGIN_WINDOW_SECONDS
    if len(_failed_logins) > 5000:
        for stale in [k for k, times in _failed_logins.items() if not times or times[-1] < cutoff]:
            del _failed_logins[stale]
    times = _failed_logins.setdefault(key, deque(maxlen=FAILED_LOGIN_LIMIT))
    while times and times[0] < cutoff:
        times.popleft()
    return times


def _session_token(username: str, user: dict, tenant_id: str) -> str:
    return sign_token(
        "session",
        {"user": username, "id": user["id"], "tenant": tenant_id},
        seconds=get_settings().session_hours * 3600,
    )


def _user_out(username: str, user: dict, tenant: Tenant) -> UserOut:
    return UserOut(
        id=user["id"],
        username=username,
        name=user["name"],
        role=user["role"],
        role_label=user["role_label"],
        permissions=user["permissions"],
        tenant_id=tenant.id,
        tenant_name=tenant.name,
    )


@router.post("/login", response_model=LoginResponse)
async def login(payload: LoginRequest, db: DbDep, request: Request) -> LoginResponse:
    username = payload.username.strip().lower()
    failures = _recent_failures((request.client.host if request.client else "", username))
    if len(failures) >= FAILED_LOGIN_LIMIT:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed sign-ins. Try again in 10 minutes.",
        )
    user_info = await find_user(db, username)
    if not verify_password(payload.password, user_info["password_hash"] if user_info else None):
        failures.append(time.monotonic())
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password.",
        )

    if user_info.get("tenant_id"):
        tenant = await db.get(Tenant, user_info["tenant_id"])
    else:
        tenant = (
            await tenant_for_api_key(db, payload.tenant_key)
            if payload.tenant_key
            else await home_tenant(db)
        )
        if tenant is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="No store found for this account. Seed the database or check the store key.",
            )

    failures.clear()
    return LoginResponse(
        token=_session_token(username, user_info, tenant.id),
        user=_user_out(username, user_info, tenant),
    )


@router.post("/register", response_model=RegisterStoreResponse)
async def register_store(
    payload: RegisterStoreRequest, db: DbDep, request: Request
) -> RegisterStoreResponse:
    store_name = payload.store_name.strip()
    username = payload.admin_username.strip().lower()

    if await find_user(db, username) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Username '{username}' is already registered.",
        )

    existing_tenant = await db.scalar(
        select(Tenant).where(Tenant.name == store_name)
    )
    if existing_tenant:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Store '{store_name}' is already registered.",
        )

    raw_api_key = f"vcod_{secrets.token_urlsafe(24)}"
    api_key_hash = hash_api_key(raw_api_key)

    tenant = Tenant(
        name=store_name,
        api_key_hash=api_key_hash,
        default_language=payload.default_language,
        voice_persona=payload.voice_persona,
        max_auto_approve_cod=payload.max_auto_approve_cod,
        channel_choice=payload.channel_choice,
        twilio_account_sid=payload.twilio_account_sid,
        twilio_auth_token=payload.twilio_auth_token,
        twilio_from_number=payload.twilio_from_number,
        whatsapp_provider=payload.whatsapp_provider,
        whatsapp_phone_number_id=payload.whatsapp_phone_number_id,
        whatsapp_access_token=payload.whatsapp_access_token,
        whatsapp_waba_id=payload.whatsapp_waba_id,
        omnichannel_strategy=payload.omnichannel_strategy,
    )
    db.add(tenant)
    try:
        await db.flush()
        db.add(
            StoreUser(
                id=f"usr-vcod-{secrets.token_hex(8)}",
                username=username,
                password_hash=hash_password(payload.password),
                tenant_id=tenant.id,
            )
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Username '{username}' is already registered.",
        ) from None
    await db.refresh(tenant)
    user = await find_user(db, username)

    base = str(request.base_url).rstrip("/")
    webhook_url = f"{base}/api/v1/webhooks/orders"
    token = _session_token(username, user, tenant.id)

    return RegisterStoreResponse(
        token=token,
        api_key=raw_api_key,
        tenant=TenantOut.model_validate(tenant),
        user=_user_out(username, user, tenant),
        webhook_url=webhook_url,
    )


@router.get("/me", response_model=UserOut)
async def get_me(principal: PrincipalDep, db: DbDep) -> UserOut:
    username = principal.username
    if username is None:
        return UserOut(
            id=f"api-{principal.tenant.id}",
            username="api",
            name=principal.tenant.name,
            role="API_CLIENT",
            role_label="Store API key",
            permissions=sorted(principal.permissions),
            tenant_id=principal.tenant.id,
            tenant_name=principal.tenant.name,
        )

    return _user_out(username, await find_user(db, username), principal.tenant)

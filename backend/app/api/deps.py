"""Shared FastAPI dependencies and URL helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import PUBLIC_DEMO_API_KEY, get_settings
from app.db.models import Tenant
from app.db.session import get_db
from app.security import hash_api_key, read_token, sign_token
from app.users import find_user

DbDep = Annotated[AsyncSession, Depends(get_db)]


DEFAULT_TENANT_ID = "default"
EVERY_PERMISSION = frozenset({"*"})


@dataclass(frozen=True, slots=True)
class Principal:
    """Who is calling, which store they belong to and what they may do."""

    tenant: Tenant
    permissions: frozenset[str]
    username: str | None = None

    def can(self, permission: str) -> bool:
        return "*" in self.permissions or permission in self.permissions


def _denied(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


async def tenant_for_api_key(db: AsyncSession, api_key: str) -> Tenant | None:
    if api_key.strip() == PUBLIC_DEMO_API_KEY and not get_settings().demo_mode:
        return None
    return await db.scalar(
        select(Tenant).where(Tenant.api_key_hash == hash_api_key(api_key))
    )


async def home_tenant(db: AsyncSession) -> Tenant | None:
    """The store that the built-in accounts belong to, never a registered one."""

    tenant = await db.get(Tenant, DEFAULT_TENANT_ID)
    if tenant is None:
        # Databases seeded by earlier versions gave this store a random id.
        keys = {PUBLIC_DEMO_API_KEY, get_settings().default_tenant_api_key or PUBLIC_DEMO_API_KEY}
        tenant = await db.scalar(
            select(Tenant).where(Tenant.api_key_hash.in_([hash_api_key(key) for key in keys]))
        )
    return tenant


async def get_principal(
    db: DbDep,
    authorization: Annotated[str | None, Header()] = None,
    x_tenant_api_key: Annotated[str | None, Header(alias="X-Tenant-API-Key")] = None,
) -> Principal:
    """Accept a console sign-in or a store API key. Anything else is refused."""

    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() == "bearer":
        claims = read_token("session", token.strip())
        user = await find_user(db, claims["user"]) if claims else None
        # The id check stops an old token from matching a name registered again later.
        if user is None or user["id"] != claims["id"]:
            raise _denied("Your session has ended. Sign in again.")
        tenant = await db.get(Tenant, claims["tenant"])
        if tenant is None:
            raise _denied("Your session has ended. Sign in again.")
        return Principal(tenant, frozenset(user["permissions"]), claims["user"])

    if x_tenant_api_key:
        tenant = await tenant_for_api_key(db, x_tenant_api_key)
        if tenant is None:
            raise _denied("invalid tenant API key")
        return Principal(tenant, EVERY_PERMISSION)

    if get_settings().demo_mode:
        tenant = await home_tenant(db)
        if tenant is not None:
            return Principal(tenant, EVERY_PERMISSION)

    raise _denied("Sign in, or send an X-Tenant-API-Key header.")


PrincipalDep = Annotated[Principal, Depends(get_principal)]


def requires(permission: str) -> Any:
    """Dependency: the caller's store, once they are known to hold a permission."""

    async def check(principal: PrincipalDep) -> Tenant:
        if not principal.can(permission):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your role does not allow this.",
            )
        return principal.tenant

    return Depends(check)


ViewerDep = Annotated[Tenant, requires("orders.view")]
CallerDep = Annotated[Tenant, requires("calls.trigger")]
CallHandlerDep = Annotated[Tenant, requires("calls.verify")]
ApproverDep = Annotated[Tenant, requires("approvals.resolve")]
ConfigDep = Annotated[Tenant, requires("config.manage")]
IngestDep = Annotated[Tenant, requires("webhooks.manage")]


async def get_optional_config_tenant(
    db: DbDep,
    authorization: Annotated[str | None, Header()] = None,
    x_tenant_api_key: Annotated[str | None, Header(alias="X-Tenant-API-Key")] = None,
) -> Tenant | None:
    """Registration tests credentials before a store exists, so signing in is optional.

    A store's saved credentials are only used for someone who may manage them.
    """

    try:
        principal = await get_principal(db, authorization, x_tenant_api_key)
    except HTTPException:
        return None
    return principal.tenant if principal.can("config.manage") else None


OptionalConfigDep = Annotated[Tenant | None, Depends(get_optional_config_tenant)]

CALL_TICKET_SECONDS = 3600


def call_ticket(session_id: str) -> str:
    """Browsers and Twilio cannot send headers on a WebSocket, so the link carries this."""

    return sign_token("call", {"session": session_id}, seconds=CALL_TICKET_SECONDS)


def valid_call_ticket(session_id: str, ticket: str | None) -> bool:
    claims = read_token("call", ticket)
    return claims is not None and claims.get("session") == session_id


def public_base_url(request: Request) -> str:
    """The address outside services used, including behind a proxy or ngrok."""

    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "127.0.0.1:8100"
    scheme = "https" if request.headers.get("x-forwarded-proto") == "https" else request.url.scheme
    return f"{scheme}://{host}"


def build_ws_url(request: Request, session_id: str) -> str:
    base = str(request.base_url).rstrip("/")
    if base.startswith("https://"):
        base = f"wss://{base[len('https://') :]}"
    elif base.startswith("http://"):
        base = f"ws://{base[len('http://') :]}"
    return f"{base}/ws/call/{session_id}?ticket={call_ticket(session_id)}"

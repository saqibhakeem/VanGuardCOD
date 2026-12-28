"""Console users and what each role may do."""

from __future__ import annotations

import os

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import StoreUser, Tenant
from app.security import hash_password


def _demo_password_hash(username: str) -> str | None:
    """Hash the demo password from the environment. The account is off when it is unset."""

    password = os.getenv(f"DEMO_{username.upper()}_PASSWORD", "").strip()
    return hash_password(password) if password else None


USERS: dict[str, dict] = {
    "operator": {
        "id": "usr-vcod-op-101",
        "name": "Farhan Ahmed",
        "password_hash": _demo_password_hash("operator"),
        "role": "VERIFICATION_OFFICER",
        "role_label": "COD Verification Specialist",
        "permissions": [
            "orders.view",
            "calls.trigger",
            "calls.verify",
            "sheets.view",
            "phone.dial",
        ],
    },
    "manager": {
        "id": "usr-vcod-mgr-201",
        "name": "Sarah Mansoor",
        "password_hash": _demo_password_hash("manager"),
        "role": "LOGISTICS_MANAGER",
        "role_label": "Logistics & Risk Manager",
        "permissions": [
            "orders.view",
            "calls.trigger",
            "calls.verify",
            "approvals.resolve",
            "sheets.view",
            "analytics.view",
            "phone.dial",
        ],
    },
    "admin": {
        "id": "usr-vcod-adm-001",
        "name": "Tariq Malik",
        "password_hash": _demo_password_hash("admin"),
        "role": "SYSTEM_ADMIN",
        "role_label": "Store Owner & Administrator",
        "permissions": [
            "orders.view",
            "calls.trigger",
            "calls.verify",
            "approvals.resolve",
            "sheets.view",
            "analytics.view",
            "config.manage",
            "webhooks.manage",
            "phone.dial",
        ],
    },
}


async def find_user(db: AsyncSession, username: str) -> dict | None:
    """Look up a built-in account or the owner of a registered store."""

    if username in USERS:
        return USERS[username]
    row = (
        await db.execute(
            select(StoreUser, Tenant)
            .join(Tenant, Tenant.id == StoreUser.tenant_id)
            .where(StoreUser.username == username)
        )
    ).first()
    if row is None:
        return None
    account, tenant = row
    return {
        "id": account.id,
        "name": f"{tenant.name} Admin",
        "password_hash": account.password_hash,
        "role": "SYSTEM_ADMIN",
        "role_label": f"Store Administrator ({tenant.name})",
        "permissions": USERS["admin"]["permissions"],
        "tenant_id": tenant.id,
        "tenant_name": tenant.name,
    }

"""WhatsApp webhook endpoints for Meta WhatsApp Cloud API and Twilio WhatsApp.

Handles:
- Meta Webhook Challenge Verification (GET /whatsapp/webhook)
- Meta Inbound Customer Messages (POST /whatsapp/webhook)
- Twilio Inbound WhatsApp Messages (POST /whatsapp/twilio-webhook)
"""

from __future__ import annotations

import hmac
import json
import logging
from typing import Any
from fastapi import APIRouter, Form, HTTPException, Query, Request, Response, status
from sqlalchemy import select

from app.api.deps import public_base_url
from app.config import get_settings
from app.db.models import Tenant
from app.db.session import get_session_factory
from app.security import valid_meta_signature, valid_twilio_signature
from app.services.whatsapp_agent import handle_whatsapp_incoming_message

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/whatsapp", tags=["whatsapp"])

async def _known_verify_token(token: str) -> bool:
    settings = get_settings()
    if settings.demo_mode:
        return True
    if not token:
        return False
    expected = settings.whatsapp_verify_token
    if expected and hmac.compare_digest(expected.encode(), token.encode()):
        return True
    async with get_session_factory()() as db:
        match = await db.scalar(select(Tenant.id).where(Tenant.whatsapp_verify_token == token))
    return match is not None


@router.get("/webhook")
async def verify_meta_webhook(
    hub_mode: str = Query(default="", alias="hub.mode"),
    hub_challenge: str = Query(default="", alias="hub.challenge"),
    hub_verify_token: str = Query(default="", alias="hub.verify_token"),
) -> Response:
    """Meta WhatsApp Webhook Verification Handshake."""
    if hub_mode == "subscribe" and hub_challenge and await _known_verify_token(hub_verify_token):
        return Response(content=hub_challenge, media_type="text/plain")
    return Response(content="Forbidden", status_code=status.HTTP_403_FORBIDDEN)


@router.post("/webhook")
async def receive_meta_whatsapp_message(request: Request) -> dict[str, str]:
    """Meta WhatsApp Cloud API Inbound Message Webhook."""
    settings = get_settings()
    raw = await request.body()
    if not settings.demo_mode and not valid_meta_signature(
        settings.meta_app_secret, raw, request.headers.get("x-hub-signature-256")
    ):
        if not settings.meta_app_secret:
            logger.error("Refused a WhatsApp message: set META_APP_SECRET to accept Meta webhooks.")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="invalid Meta signature")

    try:
        body: dict[str, Any] = json.loads(raw)
    except ValueError:
        return {"status": "ignored"}

    entries = body.get("entry", [])
    for entry in entries:
        changes = entry.get("changes", [])
        for change in changes:
            value = change.get("value", {})
            statuses = value.get("statuses", [])
            for st in statuses:
                st_id = st.get("id")
                st_status = st.get("status")
                errors = st.get("errors")
                recipient_id = st.get("recipient_id")
                logger.info("Meta WhatsApp status update: id=%s recipient=%s status=%s", st_id, recipient_id, st_status)
                if errors:
                    for err in errors:
                        logger.error(
                            "Meta WhatsApp delivery failure (code %s): %s (%s)",
                            err.get("code"),
                            err.get("title"),
                            err.get("message") or err.get("error_data", {}).get("details"),
                        )

            messages = value.get("messages", [])
            tenant_id: str | None = None
            if messages and not settings.demo_mode:
                # The receiving number decides which store may see the message.
                number_id = str(value.get("metadata", {}).get("phone_number_id") or "")
                async with get_session_factory()() as db:
                    tenant_id = await db.scalar(
                        select(Tenant.id)
                        .where(Tenant.whatsapp_phone_number_id == number_id)
                        .order_by(Tenant.is_whatsapp_verified.desc(), Tenant.created_at)
                        .limit(1)
                    ) if number_id else None
                if tenant_id is None:
                    logger.warning("Ignored a WhatsApp message: no store uses number id %s", number_id)
                    continue
            for msg in messages:
                from_phone = msg.get("from")
                msg_type = msg.get("type")
                text_content = ""

                if msg_type == "text":
                    text_content = msg.get("text", {}).get("body", "").strip()
                elif msg_type == "button":
                    text_content = msg.get("button", {}).get("text", "").strip()
                elif msg_type == "interactive":
                    interactive = msg.get("interactive", {})
                    if interactive.get("type") == "button_reply":
                        text_content = interactive.get("button_reply", {}).get("title", "").strip()

                if from_phone and text_content:
                    await handle_whatsapp_incoming_message(
                        from_phone=from_phone,
                        message_text=text_content,
                        provider="META",
                        tenant_id=tenant_id,
                    )

    return {"status": "ok"}


@router.post("/twilio-webhook")
async def receive_twilio_whatsapp_message(
    request: Request,
    From: str = Form(default=""),
    Body: str = Form(default=""),
    MessageSid: str = Form(default=""),
    AccountSid: str = Form(default=""),
) -> Response:
    """Twilio WhatsApp Inbound Message Webhook."""
    tenant_id: str | None = None
    if not get_settings().demo_mode:
        form = {key: str(value) for key, value in (await request.form()).items()}
        url = f"{public_base_url(request)}{request.url.path}"
        signature = request.headers.get("x-twilio-signature")
        async with get_session_factory()() as db:
            candidates = (
                await db.scalars(select(Tenant).where(Tenant.twilio_account_sid == AccountSid))
            ).all() if AccountSid else []
        # A signature only speaks for the store that owns the Twilio account.
        tenant_id = next(
            (t.id for t in candidates if valid_twilio_signature(t.twilio_auth_token, url, form, signature)),
            None,
        )
        if tenant_id is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="invalid Twilio signature"
            )

    from_phone = From.replace("whatsapp:", "").strip()
    text_content = Body.strip()

    if from_phone and text_content:
        await handle_whatsapp_incoming_message(
            from_phone=from_phone,
            message_text=text_content,
            provider="TWILIO",
            tenant_id=tenant_id,
        )

    return Response(
        content='<?xml version="1.0" encoding="UTF-8"?>\n<Response></Response>',
        media_type="application/xml",
    )

"""Twilio Voice TwiML webhook handlers and bi-directional Media Stream WebSocket bridge.

Bridges real carrier phone calls directly into VanguardCOD's Groq Whisper + LLaMA 3.3 voice agent:
- Generates TwiML connecting Twilio call to Media Stream
- Runs the same voice session as the browser softphone, through TwilioStreamSocket
- Processes Twilio call status callbacks (busy, no-answer, completed)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any
from fastapi import APIRouter, Form, HTTPException, Request, Response, WebSocket, WebSocketDisconnect, status
from sqlalchemy import select

from app.api.deps import call_ticket, public_base_url, valid_call_ticket
from app.api.ws_call import TERMINAL_STATUSES, run_call
from app.config import get_settings
from app.db.models import CallSession, CallStatus, Order, OrderStatus, Tenant, utcnow
from app.db.session import get_session_factory
from app.security import valid_twilio_signature
from app.voice.twilio_stream import TwilioStreamSocket

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/twilio/voice", tags=["twilio-voice"])


def _twiml_response(xml_content: str) -> Response:
    return Response(
        content=f'<?xml version="1.0" encoding="UTF-8"?>\n<Response>\n{xml_content}\n</Response>',
        media_type="application/xml",
    )


async def _require_twilio(session_id: str, request: Request) -> None:
    """Refuse callbacks that this store's own Twilio account did not sign."""

    if get_settings().demo_mode:
        return
    async with get_session_factory()() as db:
        session = await db.get(CallSession, session_id)
        tenant = await db.get(Tenant, session.tenant_id) if session else None
    query = f"?{request.url.query}" if request.url.query else ""
    if not valid_twilio_signature(
        tenant.twilio_auth_token if tenant else None,
        f"{public_base_url(request)}{request.url.path}{query}",
        {key: str(value) for key, value in (await request.form()).items()},
        request.headers.get("x-twilio-signature"),
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="invalid Twilio signature")


@router.post("/{session_id}/twiml")
async def get_twiml_stream(
    session_id: str,
    request: Request,
) -> Response:
    """Return TwiML instruction to connect the inbound/outbound call to the Media Stream."""
    await _require_twilio(session_id, request)
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "127.0.0.1:8100"
    scheme = "wss" if request.headers.get("x-forwarded-proto") == "https" else "ws"
    stream_url = f"{scheme}://{host}/api/v1/twilio/voice/stream/{session_id}"

    # Connect to bi-directional media stream
    xml = (
        f'  <Connect>\n'
        f'    <Stream url="{stream_url}">\n'
        f'      <Parameter name="sessionId" value="{session_id}" />\n'
        f'      <Parameter name="ticket" value="{call_ticket(session_id)}" />\n'
        f'    </Stream>\n'
        f'  </Connect>'
    )
    return _twiml_response(xml)


@router.post("/{session_id}/status")
async def handle_call_status(
    session_id: str,
    request: Request,
    CallSid: str = Form(default=""),
    CallStatusParam: str = Form(default="", alias="CallStatus"),
    CallDuration: str = Form(default="0"),
) -> Response:
    """Handle Twilio call status callback (ringing, in-progress, completed, busy, no-answer)."""
    await _require_twilio(session_id, request)
    logger.info("Twilio status callback for session %s: SID=%s, Status=%s, Duration=%s", session_id, CallSid, CallStatusParam, CallDuration)

    async with get_session_factory()() as db:
        session = await db.scalar(select(CallSession).where(CallSession.id == session_id))
        if session is not None:
            session.provider_call_sid = CallSid or session.provider_call_sid
            order = await db.scalar(select(Order).where(Order.id == session.order_id))

            if CallStatusParam.lower() in ("no-answer", "busy", "failed", "canceled"):
                session.status = CallStatus.FAILED
                if order is not None:
                    order.status = OrderStatus.PENDING_RETRY
                    order.call_attempts = (order.call_attempts or 0) + 1
                    order.last_call_at = utcnow()
                    # Schedule retry in 2 hours
                    from datetime import timedelta
                    order.next_retry_at = utcnow() + timedelta(hours=2)

                    # Check if tenant has WhatsApp enabled for instant omnichannel fallback
                    tenant = await db.scalar(select(Tenant).where(Tenant.id == session.tenant_id))
                    if tenant and tenant.channel_choice in ("WHATSAPP", "BOTH"):
                        try:
                            from app.services.omnichannel import dispatch_whatsapp_verification
                            asyncio.create_task(dispatch_whatsapp_verification(order.id, tenant.id))
                            logger.info("Dispatched WhatsApp omnichannel fallback for order %s after call %s", order.id, CallStatusParam)
                        except Exception as exc:
                            logger.warning("Failed to dispatch WhatsApp fallback: %s", exc)

            elif CallStatusParam.lower() == "completed":
                if session.status == CallStatus.ACTIVE:
                    session.status = CallStatus.COMPLETED

            await db.commit()

    return Response(content="<Response/>", media_type="application/xml")


@router.websocket("/stream/{session_id}")
async def twilio_media_stream_websocket(
    websocket: WebSocket,
    session_id: str,
) -> None:
    """Bi-directional Twilio Media Stream WebSocket connecting customer telephony to Voice Agent."""
    await websocket.accept()

    # Twilio passes the ticket from our TwiML in its "start" event. Nothing runs before it.
    start: dict[str, Any] | None = None
    try:
        async with asyncio.timeout(10):
            while start is None:
                message = json.loads(await websocket.receive_text())
                if message.get("event") == "start":
                    start = message.get("start") or {}
    except WebSocketDisconnect:
        return
    except (TimeoutError, ValueError, AttributeError):
        await websocket.close(code=4400)
        return
    ticket = (start.get("customParameters") or {}).get("ticket")
    if not get_settings().demo_mode and not valid_call_ticket(session_id, ticket):
        await websocket.close(code=4401)
        return

    async with get_session_factory()() as db:
        call_session = await db.get(CallSession, session_id)
        order = await db.get(Order, call_session.order_id) if call_session else None
        tenant = await db.get(Tenant, call_session.tenant_id) if call_session else None
        if order is None or tenant is None or call_session.status in TERMINAL_STATUSES:
            await websocket.close(code=4404)
            return

        call_session.provider_call_sid = start.get("callSid") or call_session.provider_call_sid
        await db.commit()
        await run_call(
            TwilioStreamSocket(websocket, start.get("streamSid", "")),
            db,
            tenant,
            order,
            call_session,
        )

    # Closing the stream lets Twilio end the phone call.
    with contextlib.suppress(RuntimeError):
        await websocket.close()

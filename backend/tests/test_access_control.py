"""Access rules with demo mode off, which is the default."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from app.api import auth, twilio_voice
from app.config import PUBLIC_DEMO_API_KEY, get_settings
from app.db.models import CallSession, Tenant
from app.main import app
from app.security import sign_token
from tests.conftest import create_call_session
from tests.test_ws_call import end_call

META_SECRET = "meta-test-secret"
TWILIO_TOKEN = "twilio-test-token"


@pytest.fixture(autouse=True)
def strict_mode(monkeypatch):
    monkeypatch.setenv("ALLOW_ANONYMOUS_TENANT", "false")
    monkeypatch.setenv("META_APP_SECRET", META_SECRET)
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "verify-me")
    get_settings.cache_clear()
    auth._failed_logins.clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()
    auth._failed_logins.clear()


async def sign_in(client, username: str) -> dict[str, str]:
    response = await client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": f"test-{username}"},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def twilio_signature(url: str, form: dict[str, str], token: str = TWILIO_TOKEN) -> str:
    text = url + "".join(f"{key}{form[key]}" for key in sorted(form))
    return base64.b64encode(hmac.new(token.encode(), text.encode(), hashlib.sha1).digest()).decode()


OPEN_ROUTES = {
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/register"),
    # Checks credentials typed into the registration form, before a store exists.
    ("POST", "/api/v1/channels/test-twilio"),
    ("POST", "/api/v1/channels/test-whatsapp"),
    ("GET", "/"),
    ("GET", "/health"),
}


async def test_every_route_refuses_a_stranger(client):
    paths = app.openapi()["paths"]
    checked = 0
    for path, methods in paths.items():
        for method in methods:
            if (method.upper(), path) in OPEN_ROUTES:
                continue
            url = path
            for name in ("order_id", "session_id", "approval_id"):
                url = url.replace("{" + name + "}", "anything")
            body = {} if method in ("post", "put") and "twilio" not in path else None
            for headers in ({}, {"X-Tenant-API-Key": PUBLIC_DEMO_API_KEY}):
                response = await client.request(method.upper(), url, json=body, headers=headers)
                assert response.status_code in (401, 403), (method, path, response.status_code)
            checked += 1
    assert checked >= 18


def test_demo_mode_cannot_be_used_in_production(monkeypatch):
    monkeypatch.setenv("ALLOW_ANONYMOUS_TENANT", "true")
    monkeypatch.setenv("ENVIRONMENT", "production")
    get_settings.cache_clear()
    assert get_settings().demo_mode is False


async def test_sessions_are_signed_and_expire(client):
    headers = await sign_in(client, "admin")
    assert (await client.get("/api/v1/orders", headers=headers)).status_code == 200

    token = headers["Authorization"].removeprefix("Bearer ")
    payload, signature = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    forged = base64.urlsafe_b64encode(
        json.dumps({**claims, "exp": claims["exp"] + 9999}).encode()
    ).decode().rstrip("=")
    bad_tokens = [
        f"{forged}.{signature}",
        "vcod_jwt_0123456789abcdef",
        "",
        "é.é",
        sign_token("session", {k: claims[k] for k in ("user", "id", "tenant")}, seconds=-1),
        sign_token("call", {k: claims[k] for k in ("user", "id", "tenant")}, seconds=60),
    ]
    for bad in bad_tokens:
        response = await client.get(
            "/api/v1/orders", headers={"Authorization": f"Bearer {bad}".encode()}
        )
        assert response.status_code == 401, bad


async def test_roles_limit_what_each_account_can_do(client):
    operator = await sign_in(client, "operator")
    manager = await sign_in(client, "manager")
    settings = {"channel_choice": "BOTH", "omnichannel_strategy": "VOICE_FIRST"}
    decision = {"approved": True}

    async def status(method, url, headers, body=None):
        return (await client.request(method, url, json=body, headers=headers)).status_code

    approve = "/api/v1/approvals/none/resolve"
    assert await status("GET", "/api/v1/orders", operator) == 200
    assert await status("POST", approve, operator, decision) == 403
    assert await status("POST", approve, {**operator, "X-User-Role": "admin"}, decision) == 403
    assert await status("POST", approve, manager, decision) == 404
    assert await status("PUT", "/api/v1/channels/config", manager, settings) == 403
    assert await status(
        "PUT", "/api/v1/channels/config", await sign_in(client, "admin"), settings
    ) == 200


async def test_one_store_cannot_reach_another(client, db, tenant, seeded_order):
    registered = await client.post(
        "/api/v1/auth/register",
        json={"store_name": "Other Store", "admin_username": "other", "password": "password123"},
    )
    try:
        session = await create_call_session(db, tenant, seeded_order)
        for headers in (
            {"Authorization": f"Bearer {registered.json()['token']}"},
            {"X-Tenant-API-Key": registered.json()["api_key"]},
        ):
            assert (await client.get("/api/v1/orders", headers=headers)).json() == []
            assert (await client.get("/api/v1/calls/pending-outbound", headers=headers)).json() == []
            for path in (
                f"calls/{session.id}/decline",
                f"calls/{session.id}/timeout",
                f"calls/retry-order/{seeded_order.id}",
                f"calls/trigger-outbound/{seeded_order.id}",
                f"calls/dispatch-verification/{seeded_order.id}",
            ):
                response = await client.post(f"/api/v1/{path}", headers=headers)
                assert response.status_code == 404, path
    finally:
        auth.USERS.pop("other", None)


async def test_repeated_wrong_passwords_are_blocked(client):
    async def attempt(password):
        response = await client.post(
            "/api/v1/auth/login", json={"username": "admin", "password": password}
        )
        return response.status_code

    assert [await attempt("guess") for _ in range(auth.FAILED_LOGIN_LIMIT)] == [401] * 8
    assert await attempt("test-admin") == 429
    await sign_in(client, "operator")


async def test_call_socket_needs_the_ticket_for_that_call(client, db, tenant, seeded_order):
    session = await create_call_session(db, tenant, seeded_order)
    session_id = session.id
    headers = await sign_in(client, "operator")
    pending = (await client.get("/api/v1/calls/pending-outbound", headers=headers)).json()
    url = next(c["ws_url"] for c in pending if c["session_id"] == session_id)
    ticket = url.split("ticket=")[1]
    other = sign_token("call", {"session": "another-call"}, seconds=60)

    await db.rollback()
    sync_client = TestClient(app)
    try:
        for query in ("", "?ticket=wrong", f"?ticket={other}", f"?api_key={PUBLIC_DEMO_API_KEY}"):
            with sync_client.websocket_connect(f"/ws/call/{session_id}{query}") as ws:
                with pytest.raises(WebSocketDisconnect) as closed:
                    ws.receive_json()
                assert closed.value.code == 4401, query
        with sync_client.websocket_connect(f"/ws/call/{session_id}?ticket={ticket}") as ws:
            assert ws.receive_json()["event"] == "session_ready"
            end_call(ws)
    finally:
        sync_client.close()


async def test_twilio_callbacks_must_be_signed(client, db, tenant, seeded_order, monkeypatch):
    tenant.twilio_auth_token = TWILIO_TOKEN
    session = await create_call_session(db, tenant, seeded_order)
    session_id = session.id
    form = {"CallSid": "CA1", "CallStatus": "ringing"}
    for action in ("status", "twiml"):
        path = f"/api/v1/twilio/voice/{session_id}/{action}"
        public = f"https://shop.example{path}"
        proxy = {"X-Forwarded-Host": "shop.example", "X-Forwarded-Proto": "https"}
        forged = {**proxy, "X-Twilio-Signature": twilio_signature(public, form, "guess")}
        assert (await client.post(path, data=form, headers=forged)).status_code == 403
        real = {**proxy, "X-Twilio-Signature": twilio_signature(public, form)}
        response = await client.post(path, data=form, headers=real)
        assert response.status_code == 200, response.text
    assert 'name="ticket"' in response.text

    ticket = response.text.split('name="ticket" value="')[1].split('"')[0]
    await db.rollback()
    sync_client = TestClient(app)
    try:
        stream = f"/api/v1/twilio/voice/stream/{session_id}"
        with sync_client.websocket_connect(stream) as ws:
            ws.send_json({"event": "connected"})
            ws.send_json({"event": "start", "start": {"streamSid": "MZ1"}})
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
            assert closed.value.code == 4401

        # A valid ticket is let through to the voice agent, which is replaced here.
        def reached(*args, **kwargs):
            raise RuntimeError("reached the agent")

        monkeypatch.setattr(twilio_voice, "build_outbound_agent", reached)
        with pytest.raises(RuntimeError, match="reached the agent"):
            with sync_client.websocket_connect(stream) as ws:
                ws.send_json({"event": "connected"})
                ws.send_json(
                    {"event": "start", "start": {"streamSid": "MZ1", "customParameters": {"ticket": ticket}}}
                )
                ws.receive_json()
    finally:
        sync_client.close()


async def test_whatsapp_messages_must_be_signed(client, db, tenant, seeded_order):
    tenant.whatsapp_phone_number_id = "555"
    tenant.twilio_account_sid = "AC1"
    tenant.twilio_auth_token = TWILIO_TOKEN
    await db.commit()

    async def chats() -> int:
        return len((await db.scalars(select(CallSession).where(CallSession.channel == "WHATSAPP"))).all())

    async def send_meta(number_id: str, secret: str, path: str = "/api/v1/whatsapp/webhook") -> int:
        message = {"from": seeded_order.customer_phone, "type": "text", "text": {"body": "yes"}}
        value = {"metadata": {"phone_number_id": number_id}, "messages": [message]}
        body = json.dumps({"entry": [{"changes": [{"value": value}]}]}).encode()
        signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        response = await client.post(
            path, content=body, headers={"X-Hub-Signature-256": f"sha256={signature}"}
        )
        return response.status_code

    assert await send_meta("555", "guess") == 403
    assert await send_meta("555", "guess", "/webhook") == 403
    assert await send_meta("999", META_SECRET) == 200
    assert await chats() == 0
    assert await send_meta("555", META_SECRET) == 200
    assert await chats() == 1

    path = "/api/v1/whatsapp/twilio-webhook"
    form = {"From": f"whatsapp:{seeded_order.customer_phone}", "Body": "yes", "AccountSid": "AC1"}
    for token, expected in (("guess", 403), (TWILIO_TOKEN, 200)):
        signature = twilio_signature(f"http://testserver{path}", form, token)
        response = await client.post(path, data=form, headers={"X-Twilio-Signature": signature})
        assert response.status_code == expected

    for token, expected in (("guess", 403), ("", 403), ("verify-me", 200)):
        query = {"hub.mode": "subscribe", "hub.challenge": "42", "hub.verify_token": token}
        response = await client.get("/api/v1/whatsapp/webhook", params=query)
        assert response.status_code == expected


async def test_configured_key_replaces_the_public_one(client, db, monkeypatch):
    from app.db.session import replace_public_key

    monkeypatch.setenv("DEFAULT_TENANT_API_KEY", "vcod_private")
    get_settings.cache_clear()
    await replace_public_key(db)
    response = await client.get("/api/v1/orders", headers={"X-Tenant-API-Key": "vcod_private"})
    assert response.status_code == 200
    assert (await db.scalars(select(Tenant))).one().id == "default"

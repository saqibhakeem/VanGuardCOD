"""Phone calls through a Twilio Media Stream, from connection to hang-up."""

from __future__ import annotations

import audioop
import base64
import io
import json
import math
import struct
import wave

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.db.models import CallStatus
from app.main import app
from app.voice.twilio_stream import TwilioStreamSocket, wav_to_mulaw
from tests.conftest import create_call_session
from tests.test_ws_call import read_call_state, wait_for_state


def tone(rate: int, seconds: float, channels: int = 1) -> bytes:
    samples = (
        int(8000 * math.sin(2 * math.pi * 440 * n / rate))
        for n in range(int(rate * seconds))
        for _ in range(channels)
    )
    return b"".join(struct.pack("<h", sample) for sample in samples)


def wav(rate: int, seconds: float, channels: int = 1) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as clip:
        clip.setparams((channels, 2, rate, 0, "NONE", ""))
        clip.writeframes(tone(rate, seconds, channels))
    return buffer.getvalue()


LOUD = base64.b64encode(audioop.lin2ulaw(tone(8000, 0.02), 2)).decode()
QUIET = base64.b64encode(b"\xff" * 160).decode()


def media(payload: str) -> dict:
    return {"event": "media", "streamSid": "MZ1", "media": {"payload": payload}}


@pytest.mark.parametrize(("rate", "channels"), [(8000, 1), (16000, 1), (24000, 1), (48000, 2)])
def test_speech_keeps_its_length_and_pitch_on_the_phone(rate, channels):
    audio = wav_to_mulaw(wav(rate, 1.0, channels))
    assert len(audio) == pytest.approx(8000, abs=5)
    pcm = audioop.ulaw2lin(audio, 2)
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    crossings = sum((a < 0) != (b < 0) for a, b in zip(samples, samples[1:]))
    assert crossings / 2 == pytest.approx(440, abs=5)


class FakeTwilio:
    def __init__(self, *messages: dict) -> None:
        self.incoming = [json.dumps(m) for m in messages]
        self.sent: list[dict] = []

    async def receive(self) -> dict:
        if not self.incoming:
            return {"type": "websocket.disconnect"}
        return {"type": "websocket.receive", "text": self.incoming.pop(0)}

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))


async def events(socket: TwilioStreamSocket) -> list[str]:
    found = []
    while (message := await socket.receive())["type"] != "websocket.disconnect":
        found.append(json.loads(message["text"])["event"])
    return found


async def test_caller_can_interrupt_audio_twilio_is_still_playing():
    twilio = FakeTwilio(*[media(LOUD)] * 4)
    socket = TwilioStreamSocket(twilio, "MZ1")
    clip = base64.b64encode(wav(24000, 2.0)).decode()
    await socket.send_json({"event": "tts_audio", "wav_base64": clip})
    assert twilio.sent[0]["event"] == "media"
    assert twilio.sent[0]["streamSid"] == "MZ1"
    assert await events(socket) == ["audio_chunk"] * 2 + ["barge_in"] + ["audio_chunk"] * 2
    await socket.send_json({"event": "clear_audio"})
    assert twilio.sent[1] == {"event": "clear", "streamSid": "MZ1"}


async def test_background_noise_and_silence_do_not_interrupt():
    clip = base64.b64encode(wav(24000, 2.0)).decode()
    twilio = FakeTwilio(media(LOUD), media(LOUD), media(QUIET), media(LOUD), {"event": "mark"}, {"x": 1})
    socket = TwilioStreamSocket(twilio, "MZ1")
    await socket.send_json({"event": "tts_audio", "wav_base64": clip})
    assert await events(socket) == ["audio_chunk"] * 4


async def test_phone_call_runs_from_greeting_to_hang_up(db, tenant, seeded_order):
    session_id = (await create_call_session(db, tenant, seeded_order)).id
    await db.rollback()
    client = TestClient(app)
    url = f"/api/v1/twilio/voice/stream/{session_id}"
    try:
        with client.websocket_connect(url) as ws:
            ws.send_json({"event": "connected", "protocol": "Call"})
            ws.send_json({"event": "start", "start": {"streamSid": "MZ1", "callSid": "CA9"}})
            greeting = ws.receive_json()
            assert greeting["event"] == "media"
            assert greeting["streamSid"] == "MZ1"
            assert len(base64.b64decode(greeting["media"]["payload"])) > 100

            for payload in [LOUD] * 20 + [QUIET] * 40:
                ws.send_json(media(payload))
            await wait_for_state(
                session_id,
                lambda state: [e["role"] for e in state.transcript if e["role"] != "system"]
                == ["assistant", "user", "assistant"],
            )
            ws.send_json({"event": "stop"})
            with pytest.raises(WebSocketDisconnect):
                while True:
                    ws.receive_json()
    finally:
        client.close()
    assert (await read_call_state(session_id)).status == CallStatus.COMPLETED


async def test_finished_calls_cannot_be_reopened(db, tenant, seeded_order):
    session = await create_call_session(db, tenant, seeded_order)
    session.status = CallStatus.COMPLETED
    session_id = session.id
    await db.commit()
    client = TestClient(app)
    try:
        with client.websocket_connect(f"/api/v1/twilio/voice/stream/{session_id}") as ws:
            ws.send_json({"event": "start", "start": {"streamSid": "MZ1"}})
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
            assert closed.value.code == 4404
    finally:
        client.close()

"""Makes a Twilio Media Stream look like the browser softphone socket.

Twilio sends and expects 8 kHz mu-law audio. The voice session works with 16 kHz PCM16 in
and WAV clips out, so this adapter converts between the two and leaves the session unchanged.
"""

from __future__ import annotations

import audioop
import base64
import io
import json
import logging
import time
import wave
from typing import Any

from fastapi import WebSocket

from app.voice.audio import DEFAULT_SAMPLE_RATE
from app.voice.vad import DEFAULT_SPEECH_FRAMES_TO_TRIGGER, DEFAULT_SPEECH_THRESHOLD, rms_energy

logger = logging.getLogger(__name__)

PHONE_RATE = 8000


def wav_to_mulaw(wav_bytes: bytes) -> bytes:
    """Convert a WAV clip of any rate to the 8 kHz mono mu-law that phones use."""

    with wave.open(io.BytesIO(wav_bytes), "rb") as clip:
        width, rate, channels = clip.getsampwidth(), clip.getframerate(), clip.getnchannels()
        audio = clip.readframes(clip.getnframes())
    if channels == 2:
        audio = audioop.tomono(audio, width, 0.5, 0.5)
    if rate != PHONE_RATE:
        audio, _ = audioop.ratecv(audio, width, 1, rate, PHONE_RATE, None)
    return audioop.lin2ulaw(audio, width)


class TwilioStreamSocket:
    def __init__(self, websocket: WebSocket, stream_sid: str) -> None:
        self._websocket = websocket
        self._stream_sid = stream_sid
        self._rate_state: Any = None
        self._playing_until = 0.0
        self._loud_frames = 0
        self._waiting: dict[str, Any] | None = None

    @staticmethod
    def _frame(event: str, **fields: Any) -> dict[str, Any]:
        return {"type": "websocket.receive", "text": json.dumps({"event": event, **fields})}

    async def receive(self) -> dict[str, Any]:
        """Return the next caller event in the browser softphone's format."""

        if self._waiting is not None:
            frame, self._waiting = self._waiting, None
            return frame
        while True:
            message = await self._websocket.receive()
            if message["type"] == "websocket.disconnect":
                return message
            try:
                data = json.loads(message.get("text") or "")
                if data["event"] == "stop":
                    return self._frame("hangup")
                if data["event"] != "media":
                    continue
                pcm = audioop.ulaw2lin(base64.b64decode(data["media"]["payload"]), 2)
            except (ValueError, KeyError, TypeError):
                logger.warning("Ignored a malformed Twilio stream message")
                continue

            pcm, self._rate_state = audioop.ratecv(
                pcm, 2, 1, PHONE_RATE, DEFAULT_SAMPLE_RATE, self._rate_state
            )
            audio = self._frame("audio_chunk", pcm16_base64=base64.b64encode(pcm).decode("ascii"))
            if self._caller_interrupts(pcm):
                self._waiting = audio
                return self._frame("barge_in")
            return audio

    def _caller_interrupts(self, pcm: bytes) -> bool:
        # Twilio buffers whole clips, so the caller still hears the agent after the
        # session has finished sending. Only this clock knows when playback ends.
        if time.monotonic() >= self._playing_until or rms_energy(pcm) < DEFAULT_SPEECH_THRESHOLD:
            self._loud_frames = 0
            return False
        self._loud_frames += 1
        if self._loud_frames < DEFAULT_SPEECH_FRAMES_TO_TRIGGER:
            return False
        self._loud_frames = 0
        self._playing_until = 0.0
        return True

    async def send_json(self, payload: dict[str, Any]) -> None:
        """Play audio and clear it. Transcript and telemetry events have no use on a phone."""

        event = payload.get("event")
        if event == "clear_audio":
            self._playing_until = 0.0
            await self._send({"event": "clear"})
        elif event == "tts_audio":
            try:
                audio = wav_to_mulaw(base64.b64decode(payload["wav_base64"]))
            except (wave.Error, audioop.error, EOFError) as exc:
                logger.error("Could not convert speech for the phone line: %s", exc)
                return
            self._playing_until = max(self._playing_until, time.monotonic()) + len(audio) / PHONE_RATE
            await self._send(
                {"event": "media", "media": {"payload": base64.b64encode(audio).decode("ascii")}}
            )

    async def _send(self, message: dict[str, Any]) -> None:
        await self._websocket.send_text(json.dumps({**message, "streamSid": self._stream_sid}))

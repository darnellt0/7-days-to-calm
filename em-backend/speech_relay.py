"""Opt-in speech relay: provider ASR/agent, explicit English Turbo v2.5 playback.

Single worker required: short-lived, one-use tickets never expose provider URLs.
Native agent audio is discarded, never used as a fallback.
"""
import asyncio
import base64
from collections import deque
import contextlib
from dataclasses import dataclass
import json
import os
import re
import secrets
import time

import httpx
import websockets

VOICE = "DoEstgRs2aKZVhKhJhnx"
MODEL = "eleven_turbo_v2_5"
SETTINGS = {"speed": 0.94, "stability": 0.30, "similarity_boost": 0.85}
THEMES = ("Arrive", "Longer Exhale", "Body Scan", "Label Thoughts",
          "Box Breathing", "Open Awareness", "Integration")


def wants_closing(transcript):
    # Only explicit finish requests. Silence during meditation is intentional.
    text = " ".join(transcript.lower().replace("’", "'").split())
    return bool(re.search(
        r"(?:^|[.!?] )(?:(?:okay|thanks|thank you)[, ]+)?"
        r"(?:(?:i'm|i am) ready to |let's |please |can we |could we |i want to )"
        r"(?:finish|end|close|wrap up)(?: (?:the |this |my |our )?(?:practice|session|meditation|day|it))?"
        r"(?: now)?(?: please)?(?:[.!?,]|$)", text))


def closing_message(day):
    return (f"As we close Day {day} of 7 Days to Calm, {THEMES[day - 1]}, "
            "take a moment to notice how you feel. When you're ready, end the call "
            f"and select Complete Day {day} on the page.")


@dataclass
class Ticket:
    upstream: str
    origin: str
    day: int
    expires: float


class Tickets:
    def __init__(self):
        self.pending = {}
        self.starts = {}

    def issue(self, upstream, origin, day, address):
        now = time.monotonic()
        self.pending = {k: v for k, v in self.pending.items() if v.expires > now}
        self.starts = {k: v for k, v in self.starts.items() if v and v[-1] > now - 60}
        recent = self.starts.setdefault(address, deque())
        while recent and recent[0] <= now - 60:
            recent.popleft()
        if len(recent) >= 6 or len(self.pending) >= 500:
            raise ValueError("Voice start rate exceeded")
        recent.append(now)
        token = secrets.token_urlsafe(32)
        self.pending[token] = Ticket(upstream, origin, day, now + 45)
        return token

    def take(self, token, origin):
        ticket = self.pending.pop(token, None)
        if not ticket or ticket.expires <= time.monotonic() or ticket.origin != origin:
            return None
        return ticket


tickets = Tickets()


def enabled():
    # flash25 is retained as an activation alias for existing deployments.
    # Both relay modes now use the user-selected Turbo model; never Flash fallback.
    return os.getenv("VOICE_PLAYBACK_MODE", "native") in {"turbo25", "flash25"}


async def synthesize(text, previous="", request_ids=None):
    """Only called with upstream agent replies; no public arbitrary-text TTS route."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=10)) as client:
        async with client.stream(
            "POST", f"https://api.elevenlabs.io/v1/text-to-speech/{VOICE}/stream",
            headers={"xi-api-key": os.environ["ELEVENLABS_API_KEY"]},
            params={"output_format": "pcm_16000"},
            json={"model_id": MODEL, "language_code": "en", "text": text,
                  "voice_settings": SETTINGS,
                  "previous_request_ids": list(request_ids or [])[-3:] or None,
                  "previous_text": None if request_ids else previous[-1000:] or None},
        ) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes(6400):
                yield chunk
            # Only fully consumed generations can condition later turns. Interrupted
            # streams never enter this session-local history.
            request_id = response.headers.get("request-id")
            if request_ids is not None and request_id:
                request_ids.append(request_id)
                del request_ids[:-3]


async def relay(browser, upstream_url, day, origin):
    send_lock = asyncio.Lock()
    current_speech = None
    playback_id = 0
    audible_until = 0.0
    previous_text = ""
    request_ids = []
    pending = asyncio.Queue(maxsize=4)

    async def send(event):
        async with send_lock:
            await browser.send_json(event)

    async def cancel_speech():
        nonlocal current_speech, audible_until
        audible_until = 0.0
        while not pending.empty():
            pending.get_nowait()
        task = current_speech
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            if current_speech is task:
                current_speech = None

    async def speak(text, event_id):
        nonlocal previous_text, audible_until
        async for chunk in synthesize(text, previous_text, request_ids):
            await send({"type": "audio", "audio_event": {
                "audio_base_64": base64.b64encode(chunk).decode(), "event_id": event_id}})
            # Mono 16-bit PCM at 16 kHz can arrive far faster than real time.
            audible_until = max(time.monotonic(), audible_until) + len(chunk) / 32000
        previous_text = text

    async def playback():
        nonlocal current_speech
        while True:
            text, event_id = await pending.get()
            current_speech = asyncio.create_task(speak(text, event_id))
            try:
                await current_speech
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
            finally:
                current_speech = None

    async with websockets.connect(upstream_url, origin=origin, max_size=8 * 1024 * 1024) as upstream:
        async def keep_listening():
            # Native speech and Turbo have different durations. Don't start the
            # provider's silence countdown while the listener still hears Turbo.
            while True:
                await asyncio.sleep(4)
                if time.monotonic() < audible_until:
                    await upstream.send('{"type":"user_activity"}')

        async def listen():
            initial = True
            while True:
                raw = await browser.receive_text()
                if len(raw) > 65536:
                    raise ValueError("Client frame too large")
                event = json.loads(raw)
                if initial:
                    if event.get("type") != "conversation_initiation_client_data":
                        raise ValueError("Missing initiation")
                    initial = False
                    variables = event.setdefault("dynamic_variables", {})
                    variables["challenge_day"] = day
                    # No client voice/model/text-only overrides on this fixed English route.
                    event.pop("conversation_config_override", None)
                elif event.get("type") == "conversation_initiation_client_data":
                    raise ValueError("Duplicate initiation")
                await upstream.send(json.dumps(event))

        async def receive():
            nonlocal playback_id
            closing_requested = False
            async for raw in upstream:
                event = json.loads(raw)
                kind = event.get("type")
                if kind == "audio":
                    continue
                if kind == "user_transcript":
                    closing_requested = wants_closing(event["user_transcription_event"]["user_transcript"])
                if kind == "conversation_initiation_metadata":
                    event["conversation_initiation_metadata_event"]["agent_output_audio_format"] = "pcm_16000"
                if kind == "interruption":
                    await cancel_speech()
                    # Our audio can arrive at different times from discarded native audio.
                    # Use our sequence so the SDK drops old audio, never the next reply.
                    event["interruption_event"]["event_id"] = playback_id
                if kind == "agent_response":
                    text = event["agent_response_event"]["agent_response"]
                    if not isinstance(text, str) or len(text) > 12000:
                        raise ValueError("Invalid agent response")
                    if not any(char.isalnum() for char in text):
                        if not closing_requested:
                            continue
                        text = closing_message(day)
                        event["agent_response_event"]["agent_response"] = text
                    closing_requested = False
                await send(event)
                if kind == "agent_response":
                    playback_id += 1
                    pending.put_nowait((text, playback_id))

        tasks = [asyncio.create_task(fn()) for fn in (listen, receive, playback, keep_listening)]
        try:
            done, _ = await asyncio.wait(tasks, timeout=600, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await cancel_speech()

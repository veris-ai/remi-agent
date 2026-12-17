"""Gemini Live Duplex 1 over the Live Interactions WebSocket.

The caller supplies a continuous PCM stream, including silence. Duplex listens
while it speaks and while tools execute. It yields on its own, without an
interruption event or a playback clear. The existing call-start gate still
owns the first word on outbound calls.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import Mapping
from typing import Any, Self

from vamos_voice.audio import CHANNEL_RATE_HZ, Resampler
from vamos_voice.providers.base import CallRuntime, SessionSetup, VoiceProvider
from vamos_voice.providers.gemini_live import GeminiToolFormat
from vamos_voice.providers.hosted import hang_up_after_last_words
from vamos_voice.providers.wire import Connect, connect_websocket, run_until_first_done
from vamos_voice.tools import ToolSpec

from .trace import DuplexTrace

logger = logging.getLogger(__name__)
ENDPOINT = "wss://generativelanguage.googleapis.com/v1beta/interactions/live"


class DuplexToolFormat:
    def convert(self, tools: list[ToolSpec]) -> list[dict[str, Any]]:
        declarations = GeminiToolFormat().convert(tools)[0]["functionDeclarations"]
        return [{"type": "function", **tool} for tool in declarations]


class GeminiDuplexProvider(VoiceProvider):
    name = "gemini_duplex"
    defer_callee_accept = True
    trace_adapter = None  # Emits its own OpenInference messages.
    required_env = ("GEMINI_API_KEY",)
    tool_format = DuplexToolFormat()
    connect: Connect = staticmethod(connect_websocket)

    def __init__(self, api_key: str, model: str, voice: str) -> None:
        self._api_key, self.model, self.voice = api_key, model, voice

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Self:
        return cls(
            env["GEMINI_API_KEY"],
            env.get("VAMOS_GEMINI_MODEL", "gemini-live-duplex-1"),
            env.get("VAMOS_GEMINI_VOICE", "Puck"),
        )

    def setup_message(self, setup: SessionSetup) -> dict[str, Any]:
        instructions = setup.instructions
        if setup.start_policy.agent_opens:
            # There are no discrete text turns on Duplex.
            instructions += "\n\n" + setup.start_policy.opening_note
        return {
            "event_type": "interaction.create",
            "model": self.model,
            "store": False,
            "system_instruction": instructions,
            "tools": self.tool_format.convert(setup.tools),
            "generation_config": {
                "speech_config": [{"voice": self.voice, "language": "en-US"}],
                "audio_config": {"input_stream": "audio/pcm;rate=16000"},
            },
        }

    async def run_call(self, call: CallRuntime) -> None:
        async with self.connect(ENDPOINT, {"x-goog-api-key": self._api_key}) as ws:
            try:
                config = self.setup_message(call.setup)
                await ws.send(json.dumps(config))
                async with asyncio.timeout(5):
                    created = json.loads(await ws.recv())
                if created["event_type"] != "interaction.created":
                    raise RuntimeError(f"Duplex setup failed: {created}")
                logger.info("Gemini Duplex connected model=%s voice=%s", self.model, self.voice)
                await DuplexCall(ws, call, DuplexTrace(config)).run()
            except (Exception, asyncio.CancelledError):
                # Answer a failed handshake before the vendor socket's close handshake.
                if call.line.on_accept is not None:
                    await call.line.close()
                raise


class DuplexCall:
    def __init__(self, ws: Any, call: CallRuntime, trace: DuplexTrace):
        self.ws, self.call, self.trace = ws, call, trace
        self.resampler = Resampler(CHANNEL_RATE_HZ, 16000)
        self.buf = bytearray()
        self.calls: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def send_audio(self, pcm: bytes | bytearray) -> None:
        data = base64.b64encode(pcm).decode()
        await self.ws.send(json.dumps({"event_type": "input.audio.append", "data": data}))

    async def prefill(self) -> None:
        # No caller is connected yet. Start the audio stream, then send one
        # silent 20 ms phone frame per keepalive. Feeding several seconds of
        # artificial call time here can make Gemini start its greeting early.
        await self.send_audio(bytes(12_800))  # 400 ms of 16 kHz PCM16
        while True:
            await asyncio.sleep(0.4)
            await self.send_audio(bytes(640))

    async def wait_for_audio(self) -> None:
        while True:
            event = await self.receive()
            kind = event["event_type"]
            if kind == "output.audio.start":
                return
            if kind != "interaction.status_update" and not kind.startswith("step."):
                raise RuntimeError(f"Expected Duplex audio start, got {kind}")

    async def forward(self, frame: bytes) -> None:
        self.buf.extend(self.resampler.process(frame))
        if len(self.buf) >= 3200:  # 100 ms of 16 kHz PCM16
            await self.send_audio(self.buf)
            self.buf.clear()

    async def run(self) -> None:
        self.call.inbound.bind(self.forward)
        try:
            if not self.call.setup.start_policy.agent_opens:
                # Stop the silent sender before handing the stream to live caller audio.
                await run_until_first_done(prefill=self.prefill(), ready=self.wait_for_audio())
                await self.call.line.accept()
            await run_until_first_done(
                caller=self.call.inbound.run(), vendor=self.events(), tools=self.tools()
            )
            await self.ws.send(json.dumps({"event_type": "interaction.complete"}))
            async with asyncio.timeout(5):
                while True:
                    event = await self.receive()
                    if event["event_type"] == "interaction.completed":
                        break
        finally:
            self.trace.close()
            logger.info("Duplex usage %s", json.dumps(self.trace.usage))

    async def receive(self) -> dict[str, Any]:
        event = json.loads(await self.ws.recv())
        if event["event_type"] == "error":
            raise RuntimeError(f"Duplex error: {event['error']}")
        if "usage" in event:
            self.trace.usage = event["usage"]
        return event

    async def events(self) -> None:
        while True:
            event = await self.receive()
            kind = event["event_type"]
            if kind == "output.audio.append":
                await self.call.outbound.send(base64.b64decode(event["data"]), event["stream_id"])
            elif kind.startswith("output.transcript."):
                if kind == "output.transcript.start" and event["source"] == "user":
                    self.call.start.mark_callee_spoke()
                self.trace.transcript(event)
            elif kind == "function_call":
                self.trace.flush()
                self.calls.put_nowait(event)

    async def tools(self) -> None:
        while True:
            event = await self.calls.get()
            name, call_id = event["name"], event["call_id"]
            args = event.get("arguments", {})
            tool = self.call.session.registry.get(name)
            safe = {k: "[redacted]" if tool and k in tool.redact else v for k, v in args.items()}
            self.trace.message("assistant", call={**event, "arguments": safe})
            result = await self.call.session.dispatch(name, args)
            self.trace.flush()
            self.trace.message("tool", json.dumps(result), result_id=call_id)
            await self.ws.send(
                json.dumps(
                    {
                        "event_type": "function_result",
                        "call_id": call_id,
                        "name": name,
                        "result": result,
                        "is_error": "error" in result,
                    }
                )
            )
            if self.call.session.ended:
                # Duplex can still be streaming the last sentence when a terminal tool runs.
                await hang_up_after_last_words(self.call)
                return


PROVIDER = GeminiDuplexProvider

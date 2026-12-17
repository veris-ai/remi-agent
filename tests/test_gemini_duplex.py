"""Full duplex keeps audio moving during a tool call and accounts for one interaction."""

from __future__ import annotations

import asyncio
import base64
import json
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse

from vamos_voice.audio import Resampler
from vamos_voice.call_start import callee_first
from vamos_voice.context import CallClock
from vamos_voice.providers.gemini_duplex import DuplexCall
from vamos_voice.providers.gemini_duplex.trace import DuplexTrace
from vamos_voice.server import create_app

from .fakes import FAKE_INBOUND, HELLO, REMI, FakeLine, FakeVendorSocket, ScriptedSession, runtime
from .test_framing import recording_agent
from .test_parity import DuplexScript, duplex_call


async def test_live_audio_during_tool_execution_and_redacted_trace():
    sock, line = FakeVendorSocket(), FakeLine()
    script = DuplexScript(sock)
    started, release = asyncio.Event(), asyncio.Event()

    class Payment(ScriptedSession):
        async def dispatch(self, name, args):
            result = await super().dispatch(name, args)
            if name == "add_payment_method":
                started.set()
                await release.wait()
                return {"error": "refused"}
            return result

    session = Payment()
    session.registry = REMI.agent().tools
    provider = duplex_call(sock)["provider"]
    with patch.object(DuplexTrace, "message") as messages:
        task = asyncio.create_task(provider.run_call(runtime(REMI, line, session)))
        config = await sock.wait_for(script.is_setup)
        assert config["model"] == "gemini-live-duplex-1"
        assert config["store"] is False
        assert config["generation_config"] == {
            "speech_config": [{"voice": "Puck", "language": "en-US"}],
            "audio_config": {"input_stream": "audio/pcm;rate=16000"},
        }
        script.ready()
        script.callee_spoke()
        args = {"method": "card", "card_number": "4242424242424242", "cvc": "987"}
        sock.push(
            {"event_type": "function_call", "name": "add_payment_method", "call_id": "pay", "arguments": args}
        )
        await asyncio.wait_for(started.wait(), 3)
        script.audio()
        line.incoming.put_nowait(HELLO)
        frame = await sock.wait_for(script.is_caller_audio)
        assert base64.b64decode(frame["data"]) == Resampler(24000, 16000).process(HELLO)
        assert line.sent
        assert not any(f["event_type"] == "function_result" for f in sock.sent)
        release.set()
        result = await sock.wait_for(lambda f: f["event_type"] == "function_result")
        assert result == {
            "event_type": "function_result",
            "call_id": "pay",
            "name": "add_payment_method",
            "is_error": True,
            "result": {"error": "refused"},
        }
        script.tool_calls("end_call")
        await sock.wait_for(lambda f: f["event_type"] == "function_result" and f["name"] == "end_call")
        before = len(line.sent)
        script.audio()
        await asyncio.wait_for(task, 3)
        assert len(line.sent) > before

    assert session.calls == [("add_payment_method", args), ("end_call", {})]
    assert line.closed
    assert sock.sent[-1] == {"event_type": "interaction.complete"}
    pay = next(
        c.kwargs["call"] for c in messages.call_args_list if c.kwargs.get("call", {}).get("call_id") == "pay"
    )
    assert pay["arguments"] == {"method": "card", "card_number": "[redacted]", "cvc": "[redacted]"}
    messages.assert_any_call("tool", json.dumps(result["result"]), result_id="pay")


def test_final_captions_and_cumulative_usage():
    tracer = Mock()
    with patch("vamos_voice.providers.gemini_duplex.trace.trace.get_tracer", return_value=tracer):
        trace = DuplexTrace({"model": "gemini-live-duplex-1", "system_instruction": "test", "tools": []})
    trace.message = Mock()
    trace.transcript({"event_type": "output.transcript.start", "source": "model", "transcript_id": "m"})
    trace.transcript({"event_type": "output.transcript.start", "source": "user", "transcript_id": "u"})
    for tid, kind, text in [
        ("m", "interim", "old"),
        ("m", "final", "Good "),
        ("u", "final", "Hello"),
        ("m", "final", "day"),
    ]:
        trace.transcript(
            {
                "event_type": "output.transcript.delta",
                "transcript_id": tid,
                "transcription_type": kind,
                "text": text,
            }
        )
    trace.transcript({"event_type": "output.transcript.stop", "transcript_id": "u"})
    # A hang-up can end an unfinished caption. Emit the final parts once.
    trace.usage = {
        "total_input_tokens": 50,
        "total_cached_tokens": 20,
        "total_output_tokens": 8,
        "total_thought_tokens": 13,
    }
    trace.close()
    assert [c.args for c in trace.message.call_args_list] == [("user", "Hello"), ("assistant", "Good day")]
    span = tracer.start_span.return_value
    span.end.assert_called_once()
    attrs = dict(c.args for c in span.set_attribute.call_args_list)
    assert attrs["llm.token_count.prompt"] == 50
    assert attrs["llm.token_count.prompt_details.cache_read"] == 20
    assert attrs["llm.token_count.completion"] == 21
    assert attrs["llm.token_count.completion_details.reasoning"] == 13


@pytest.mark.parametrize("connected", [False, True])
async def test_api_errors_propagate(connected):
    sock = FakeVendorSocket()
    provider = duplex_call(sock)["provider"]
    if connected:
        DuplexScript(sock).ready()
    sock.push({"event_type": "error", "error": {"code": "quota_exceeded"}})
    with pytest.raises(RuntimeError, match="quota_exceeded"):
        await asyncio.wait_for(provider.run_call(runtime(REMI)), 3)


async def test_hangup_timeout_keeps_the_last_usage_and_propagates():
    sock, line, tracer = FakeVendorSocket(), FakeLine(), Mock()
    with patch("vamos_voice.providers.gemini_duplex.trace.trace.get_tracer", return_value=tracer):
        trace = DuplexTrace({"model": "gemini-live-duplex-1", "system_instruction": "test", "tools": []})
    call = DuplexCall(sock, runtime(FAKE_INBOUND, line), trace)
    sock.push({"event_type": "interaction.status_update", "usage": {"total_input_tokens": 242}})
    await call.receive()

    # The caller hangs up, but the vendor never acknowledges interaction.complete.
    line.incoming.put_nowait(None)
    with patch("asyncio.timeout", return_value=asyncio.timeout(0)), pytest.raises(TimeoutError):
        await call.run()

    assert sock.sent == [{"event_type": "interaction.complete"}]
    span = tracer.start_span.return_value
    span.end.assert_called_once()
    span.set_attribute.assert_any_call("llm.token_count.prompt", 242)


async def test_prefill_runs_until_audio_ready_and_preserves_hello():
    events = []
    sock, line = FakeVendorSocket(), FakeLine(events)
    provider = duplex_call(sock)["provider"]
    script = DuplexScript(sock)
    task = asyncio.create_task(provider.run_call(runtime(REMI, line)))
    await sock.wait_for(script.is_setup)
    sock.push({"event_type": "interaction.created"})
    await sock.wait_for(lambda f: len(sock.sent) >= 3)
    assert base64.b64decode(sock.sent[1]["data"]) == bytes(12_800)
    assert base64.b64decode(sock.sent[2]["data"]) == bytes(640)
    assert events == []
    sock.push({"event_type": "interaction.status_update", "usage": {"total_input_tokens": 40}})
    sock.push({"event_type": "output.audio.start", "stream_id": "out_0"})
    await line.incoming.put(HELLO)
    frame = await sock.wait_for(script.is_caller_audio)
    assert events == ["accept"]
    assert base64.b64decode(frame["data"]) == Resampler(24000, 16000).process(HELLO)
    await asyncio.sleep(0.45)
    assert sock.sent[-1] == frame, "the silent sender must stop before forwarding the caller"
    await line.incoming.put(None)
    await asyncio.wait_for(task, 3)


def test_failed_prefill_rejects_the_call_before_the_callee_connects():
    agent = recording_agent()
    agent.call_start = callee_first()
    sock = FakeVendorSocket()
    provider = duplex_call(sock)["provider"]
    sock.push({"event_type": "interaction.created"})
    sock.push({"event_type": "error", "error": {"code": "quota_exceeded"}})
    with TestClient(create_app(agent, provider)) as client:
        with pytest.raises(WebSocketDenialResponse) as denial, client.websocket_connect("/voice"):
            pytest.fail("the caller connected before Duplex was ready")
        assert denial.value.status_code == 503
    assert agent.calls[0].finalized


def test_step_echo_and_status_before_audio_start_do_not_advance_the_call_clock():
    agent = recording_agent()
    agent.call_start = callee_first()
    sock = FakeVendorSocket()
    provider = duplex_call(sock)["provider"]
    clock = CallClock(agent.call_time(), monotonic=Mock(return_value=4.0))
    sock.push({"event_type": "interaction.created"})
    sock.push({"event_type": "step.delta"})
    sock.push({"event_type": "interaction.status_update"})
    sock.push({"event_type": "output.audio.start", "stream_id": "out_0"})
    recv = sock.recv

    async def receive():
        frame = await recv()
        if json.loads(frame)["event_type"] == "output.audio.start":
            clock.monotonic.return_value = 8.0
        return frame

    sock.recv = receive
    DuplexScript(sock).tool_calls("end_call")
    with (
        patch("vamos_voice.server.CallClock", return_value=clock),
        TestClient(create_app(agent, provider)) as client,
        client.websocket_connect("/voice") as ws,
    ):
        clock.monotonic.return_value = 9.0
        assert ws.receive()["type"] == "websocket.close"
        assert agent.calls[0].clock.elapsed.total_seconds() == 1


@pytest.mark.parametrize("stage", ["screen_pop", "audio_start"])
def test_handshake_deadline_rejects_stalled_setup_and_keeps_clock_frozen(stage):
    agent = recording_agent()
    agent.call_start = callee_first()
    sock = FakeVendorSocket()
    provider = duplex_call(sock)["provider"]
    sock.push({"event_type": "interaction.created"})
    if stage == "screen_pop":

        async def stall(call):
            await asyncio.Event().wait()

        agent.screen_pop = stall
    with (
        patch("vamos_voice.server.ANSWER_TIMEOUT_S", 0.05),
        TestClient(create_app(agent, provider)) as client,
    ):
        with pytest.raises(WebSocketDenialResponse) as denial, client.websocket_connect("/voice"):
            pytest.fail("the caller connected before Duplex was ready")
        assert denial.value.status_code == 503
    assert bool(sock.sent) == (stage == "audio_start")
    assert agent.calls[0].clock.elapsed.total_seconds() == 0
    assert agent.calls[0].finalized

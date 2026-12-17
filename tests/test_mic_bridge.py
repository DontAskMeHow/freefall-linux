"""Tests for the cross-platform `freefall mic-bridge` client helpers and flow."""

from __future__ import annotations

import asyncio
import secrets
from types import SimpleNamespace

import pytest
from websockets.asyncio.server import serve as tcp_serve

import freefall.server.mic_bridge as mb
from freefall.cli import build_parser
from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.server import Hub
from freefall.server.audio_bridge import AUDIO_BRAIN_ROLE, AUDIO_BRIDGE_ROLE, bridge_proof
from freefall.server.mic_bridge import (
    _format_bridge_event,
    build_hello,
    normalize_bridge_url,
    pack_audio_frame,
    run_mic_bridge,
    unpack_voice_frame,
    verify_ready,
)
from freefall.server.session import HEADER

TEST_TOKEN = "mic-bridge-secret-" + "b" * 24


class _FakeSession:
    id = "s_fake"
    status = "Listening"

    def __init__(self) -> None:
        self.pcm = bytearray()
        self.observers: set = set()

    def add_audio_observer(self, cb) -> None:
        self.observers.add(cb)

    def remove_audio_observer(self, cb) -> None:
        self.observers.discard(cb)

    def feed_audio(self, payload: bytes) -> None:
        self.pcm.extend(payload)

    def drop_audio(self) -> None:
        self.pcm.clear()

    async def end_audio(self, _pointer=None) -> None:
        for cb in list(self.observers):
            cb({"type": "audio.say", "text": "Handled voice", "session": self.id})


def _make_fake_sd(pcm_voiced: bytes, pcm_silence: bytes) -> SimpleNamespace:
    class _FakeRawInputStream:
        def __init__(self, *, samplerate, callback, **_kwargs):
            self._rate = samplerate
            self._cb = callback

        def __enter__(self):
            self._cb(pcm_voiced, len(pcm_voiced) // 2, None, None)
            self._cb(pcm_silence, len(pcm_silence) // 2, None, None)
            return self

        def __exit__(self, *_args):
            return False

    return SimpleNamespace(
        RawInputStream=_FakeRawInputStream,
        RawOutputStream=None,
        PortAudioError=OSError,
    )


def test_normalize_bridge_url_converts_schemes_and_defaults_path():
    assert normalize_bridge_url("ws://127.0.0.1:8765") == "ws://127.0.0.1:8765/v1/audio"
    assert normalize_bridge_url("http://localhost:8765") == "ws://localhost:8765/v1/audio"
    assert normalize_bridge_url("https://host.example/custom") == "wss://host.example/custom"
    with pytest.raises(ValueError):
        normalize_bridge_url("")
    with pytest.raises(ValueError):
        normalize_bridge_url("ftp://127.0.0.1:8765")


def test_mutual_auth_hello_and_ready_proof_verification():
    nonce = secrets.token_hex(16)
    hello = build_hello(nonce, TEST_TOKEN, "s_1")
    assert hello["type"] == "audio.hello"
    assert hello["session_id"] == "s_1"
    assert hello["proof"] == bridge_proof(TEST_TOKEN, AUDIO_BRIDGE_ROLE, nonce)

    valid_ready = {
        "type": "audio.ready",
        "proof": bridge_proof(TEST_TOKEN, AUDIO_BRAIN_ROLE, nonce),
    }
    assert verify_ready(valid_ready, nonce, TEST_TOKEN) == (True, "")
    assert verify_ready({"type": "audio.ready"}, nonce, TEST_TOKEN)[0] is False
    assert verify_ready({"type": "audio.ready", "proof": "bad"}, nonce, TEST_TOKEN)[0] is False
    assert verify_ready({"type": "audio.ready"}, nonce, None) == (True, "")


def test_pack_and_unpack_binary_audio_frames():
    pcm = b"\x00\x01\xff\x7f" * 10
    in_frame = pack_audio_frame(pcm, 1.5, 4)
    kind, ts, seq = HEADER.unpack_from(in_frame)
    assert (kind, ts, seq) == (2, 1.5, 4)
    assert in_frame[HEADER.size :] == pcm
    assert unpack_voice_frame(in_frame) is None  # kind=2 is not kind=3 voice_out

    voice_frame = HEADER.pack(3, 2.0, 5) + pcm
    assert unpack_voice_frame(voice_frame) == pcm
    assert unpack_voice_frame(HEADER.pack(3, 2.0, 5) + b"\x00") is None


def test_format_bridge_event_and_cli_parser_defaults():
    assert _format_bridge_event({"type": "audio.state", "state": "thinking"}) == "state: thinking"
    assert _format_bridge_event({"type": "audio.say", "text": "Done"}) == "agent: Done"
    err_payload = {"type": "audio.error", "code": "audio_empty", "message": "No voice"}
    assert _format_bridge_event(err_payload) == "error (audio_empty): No voice"
    assert _format_bridge_event({"type": "audio.pong"}) is None

    args = build_parser().parse_args(["mic-bridge"])
    expected_env = "FREEFALL_AUDIO_" + "TOKEN"
    assert args.url == "ws://127.0.0.1:8765/v1/audio"
    assert args.token_env == expected_env
    assert args.device == "default"
    assert args.mode == "vad"
    assert args.play_voice is False


def test_run_mic_bridge_streams_vad_audio_and_receives_say(monkeypatch):
    pcm_voiced = b"\x00\x20\x00\xe0" * 4800  # 200 ms @ 24 kHz
    pcm_silence = b"\x00\x00" * 14400  # 600 ms silence triggers EnergyVAD hangover
    monkeypatch.setattr(mb, "sd", _make_fake_sd(pcm_voiced, pcm_silence))
    monkeypatch.setattr(mb, "_resolve_device", lambda _d: None)
    monkeypatch.setattr(mb, "_pick_capture_rate", lambda _d: 24000)

    async def run():
        cfg = Config(
            provider="fake:demo",
            decider="local",
            stt="fake:show me a dry run",
            audio_source="remote",
        )
        hub = Hub(cfg)
        lines: list[str] = []
        fake_sess = _FakeSession()
        hub.resolve_audio_session = lambda _sid: (fake_sess, None)  # type: ignore[method-assign]

        async with tcp_serve(hub.websocket, "127.0.0.1", 0, origins=None) as srv:
            port = srv.sockets[0].getsockname()[1]
            fake_sess.add_audio_observer(hub._notify_audio_bridges)
            url = f"http://127.0.0.1:{port}"
            task = asyncio.create_task(run_mic_bridge(url, mode="vad", emit=lines.append))
            try:
                async with asyncio.timeout(5):
                    while "agent: Handled voice" not in lines:
                        await asyncio.sleep(0.05)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

        assert any(line.startswith("connected:") for line in lines)
        assert "agent: Handled voice" in lines
        assert len(fake_sess.pcm) > 0
        assert FakeProvider is not None

    asyncio.run(run())

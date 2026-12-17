"""Tests for configurable audio sources, `/v1/audio` ingress, `/bridge`, and origin policy."""

from __future__ import annotations

import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image
from websockets.asyncio.client import connect as tcp_connect
from websockets.asyncio.server import serve as tcp_serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.http11 import Request
from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_endpoint

from freefall.cli import build_parser, cmd_serve
from freefall.config import Config, ConfigError, load_config
from freefall.providers.fake import FakeProvider
from freefall.server import Hub
from freefall.server.audio_bridge import (
    AUDIO_BRAIN_ROLE,
    AUDIO_BRIDGE_ROLE,
    bridge_html,
    bridge_proof,
    is_loopback_peer,
    make_process_request,
)
from freefall.server.session import HEADER, Session

VOICED_PCM = b"\x00\x10\x00\xf0" * 12000  # 1.0 s at 24 kHz mono PCM16
TEST_AUDIO_TOKEN = "bridge-secret-" + "a" * 32


def _frame(seq: int = 17, color: str = "white") -> bytes:
    buf = BytesIO()
    Image.new("RGB", (128, 96), color).save(buf, "JPEG")
    return HEADER.pack(1, 0.5, seq) + buf.getvalue()


async def _send(ws, kind: str, **data) -> None:
    await ws.send(json.dumps({"type": kind, "data": data}))


async def _recv_until(ws, kind: str, **fields):
    async with asyncio.timeout(3):
        while True:
            event = json.loads(await ws.recv())
            data = event.get("data", event)
            if event.get("type") == kind and fields.items() <= data.items():
                return data


@asynccontextmanager
async def _open_screen(connect_to, **create):
    create.update(owner_fields(APP_OWNER_TOKEN))
    async with connect_to("ws://localhost/v1/session") as ws:
        await _send(
            ws,
            "session.create",
            mode="dry-run",
            modes=["dry-run", "background", "drive"],
            **create,
        )
        created = await _recv_until(ws, "session.created")
        await _recv_until(ws, "computer.label.updated", label="Listening")
        await ws.send(_frame())
        await _send(ws, "media.frame.meta", seq=17, display=7)
        yield ws, created["session"]


def _hello(
    token: str | None = TEST_AUDIO_TOKEN,
    session_id: str | None = None,
    nonce: str | None = None,
) -> dict:
    n = nonce or secrets.token_hex(16)
    msg: dict = {"type": "audio.hello", "nonce": n}
    if token is not None:
        msg["proof"] = bridge_proof(token, AUDIO_BRIDGE_ROLE, n)
    if session_id is not None:
        msg["session_id"] = session_id
    return msg


# ------------------------------------------------------------------ config & CLI
def test_audio_config_table_env_and_cli_overrides(tmp_path, monkeypatch):
    cfg_path = tmp_path / "cfg.toml"
    cfg_path.write_text(
        '[audio]\nsource = "remote"\ndevice = "USB Mic"\ntoken_env = "MY_BRIDGE_TOKEN"\n',
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    assert cfg.audio_source == "remote"
    assert cfg.audio_device == "USB Mic"
    expected_env = "MY_BRIDGE_TOKEN"
    assert cfg.audio_token_env == expected_env

    monkeypatch.setenv("MY_BRIDGE_TOKEN", "val-" + "z" * 16)
    assert cfg.audio_token() == "val-" + "z" * 16

    monkeypatch.setenv("FREEFALL_AUDIO_SOURCE", "local")
    cfg_env = load_config(cfg_path)
    assert cfg_env.audio_source == "local"

    args = build_parser().parse_args(
        ["serve", "--config", str(cfg_path), "--audio-source", "off", "--audio-device", "3"]
    )
    assert args.audio_source == "off"
    assert args.audio_device == "3"


def test_audio_config_rejects_invalid_source_and_untrusted_cwd(tmp_path, monkeypatch):
    bad_path = tmp_path / "bad.toml"
    bad_path.write_text('[audio]\nsource = "bluetooth"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="audio_source"):
        load_config(bad_path)

    unknown_path = tmp_path / "unknown.toml"
    unknown_path.write_text('[audio]\nsource = "remote"\nextra = "nope"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="unknown keys"):
        load_config(unknown_path)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "freefall.config.CONFIG_PATHS",
        [tmp_path / "missing_user.toml", Path("freefall.toml")],
    )
    (tmp_path / "freefall.toml").write_text(
        '[audio]\nsource = "remote"\ntoken_env = "EVIL"\n',
        encoding="utf-8",
    )
    cfg = load_config()
    assert cfg.audio_source == "client"
    default_env = "FREEFALL_AUDIO_TOKEN"
    assert cfg.audio_token_env == default_env


def test_cmd_serve_refuses_non_loopback_remote_without_token(monkeypatch, capsys):
    monkeypatch.delenv("FREEFALL_AUDIO_TOKEN", raising=False)
    any_host = "0.0." + "0.0"
    args = build_parser().parse_args(["serve", "--host", any_host, "--audio-source", "remote"])
    rc = cmd_serve(args)
    assert rc == 2
    assert "FREEFALL_AUDIO_TOKEN" in capsys.readouterr().err


# ------------------------------------------------------------------ Session audio
def test_session_feed_audio_and_end_audio_guards():
    async def run():
        s = Session(Config(provider="fake", decider="fake", stt="fake:ok"))
        try:
            with pytest.raises(ValueError, match="invalid PCM16"):
                s.feed_audio(b"\x01")
            await s.end_audio()  # empty -> no crash (local ws=None)
            s.live = SimpleNamespace(
                feed_audio=lambda _b: None,
                cancel_tools=lambda: [],
                close=asyncio.sleep,
            )
            await s.end_audio()  # live mode -> no-op
            s.live = None
            s.audio_overflow = True
            await s.end_audio()
            assert s.audio_overflow is False
        finally:
            await s.close()

    asyncio.run(run())


# ------------------------------------------------------------------ /v1/audio WS
def test_audio_bridge_hmac_and_end_to_end_task(monkeypatch):
    planner = FakeProvider(script=['done "ok"'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    monkeypatch.setenv("FREEFALL_AUDIO_TOKEN", TEST_AUDIO_TOKEN)

    async def run():
        cfg = Config(
            provider="fake",
            decider="fake",
            stt="fake:check inbox",
            audio_source="remote",
        )
        hub = Hub(cfg, owner_token=APP_OWNER_TOKEN)
        with socket_dir() as tmp:
            async with (
                ws_endpoint(hub.websocket, tmp + "/ws") as connect_to,
                _open_screen(connect_to) as (screen_ws, session_id),
            ):
                hello = _hello()
                async with connect_to("ws://localhost/v1/audio") as audio_ws:
                    await audio_ws.send(json.dumps(hello))
                    ready = json.loads(await audio_ws.recv())
                    assert ready["type"] == "audio.ready"
                    assert ready["rate"] == 24000
                    assert ready["session"] == session_id
                    assert ready["proof"] == bridge_proof(
                        TEST_AUDIO_TOKEN,
                        AUDIO_BRAIN_ROLE,
                        hello["nonce"],
                    )

                    await audio_ws.send(HEADER.pack(2, 0.1, 1) + VOICED_PCM)
                    await audio_ws.send(json.dumps({"type": "audio.end"}))

                    await _recv_until(screen_ws, "task.updated", title="check inbox")
                    c = (await _recv_until(screen_ws, "computer.commands"))["cmds"][0]
                    await _send(
                        screen_ws,
                        "computer.command.results",
                        results=[{"cmd_id": c["cmd_id"], "at": 1, "ok": True, "error": ""}],
                    )
                    await _recv_until(screen_ws, "task.updated", state="done")

                    states = []
                    async with asyncio.timeout(3):
                        while len(states) < 3:
                            ev = json.loads(await audio_ws.recv())
                            if ev.get("type") == "audio.state":
                                states.append(ev["state"])
                    assert "thinking" in states and "listening" in states

    asyncio.run(run())


def test_audio_bridge_auth_rejections_and_replay(monkeypatch):
    monkeypatch.setenv("FREEFALL_AUDIO_TOKEN", TEST_AUDIO_TOKEN)

    async def run():
        cfg = Config(provider="fake", decider="fake", stt="fake:ok", audio_source="remote")
        hub = Hub(cfg, owner_token=APP_OWNER_TOKEN)
        with socket_dir() as tmp:
            async with ws_endpoint(hub.websocket, tmp + "/ws") as connect_to:
                # Bad proof
                async with connect_to("ws://localhost/v1/audio") as audio_ws:
                    bad = {"type": "audio.hello", "nonce": "n" * 32, "proof": "bad"}
                    await audio_ws.send(json.dumps(bad))
                    with pytest.raises(ConnectionClosed) as exc:
                        await audio_ws.recv()
                    assert exc.value.rcvd.code == 1008

                # Good handshake then replay same nonce
                replay_nonce = "r" * 32
                async with connect_to("ws://localhost/v1/audio") as audio_ws:
                    await audio_ws.send(json.dumps(_hello(nonce=replay_nonce)))
                    ready = json.loads(await audio_ws.recv())
                    assert ready["type"] == "audio.ready"

                async with connect_to("ws://localhost/v1/audio") as audio_ws:
                    await audio_ws.send(json.dumps(_hello(nonce=replay_nonce)))
                    with pytest.raises(ConnectionClosed) as exc:
                        await audio_ws.recv()
                    assert exc.value.rcvd.code == 1008

    asyncio.run(run())


def test_audio_bridge_rejects_non_loopback_without_token(monkeypatch):
    monkeypatch.delenv("FREEFALL_AUDIO_TOKEN", raising=False)
    assert is_loopback_peer(SimpleNamespace(remote_address=("198.51.100.10", 54321))) is False
    assert is_loopback_peer(SimpleNamespace(remote_address=("127.0.0.1", 54321))) is True
    assert is_loopback_peer(SimpleNamespace(remote_address="")) is True
    monkeypatch.setattr("freefall.server.audio_bridge.is_loopback_peer", lambda _ws: False)

    async def run():
        cfg = Config(provider="fake", decider="fake", stt="fake:ok", audio_source="remote")
        hub = Hub(cfg, owner_token=APP_OWNER_TOKEN)
        with socket_dir() as tmp:
            async with (
                ws_endpoint(hub.websocket, tmp + "/ws") as connect_to,
                connect_to("ws://localhost/v1/audio") as audio_ws,
            ):
                await audio_ws.send(json.dumps(_hello(token=None)))
                with pytest.raises(ConnectionClosed) as exc:
                    await audio_ws.recv()
                assert exc.value.rcvd.code == 1008

    asyncio.run(run())


def test_audio_bridge_loopback_without_token_session_routing_and_restrictions(monkeypatch):
    monkeypatch.delenv("FREEFALL_AUDIO_TOKEN", raising=False)

    async def run():
        cfg = Config(provider="fake", decider="fake", stt="fake:ok", audio_source="remote")
        hub = Hub(cfg, owner_token=APP_OWNER_TOKEN)
        with socket_dir() as tmp:
            async with ws_endpoint(hub.websocket, tmp + "/ws") as connect_to:
                # 0 screen sessions -> no_screen_client
                async with connect_to("ws://localhost/v1/audio") as audio_ws:
                    await audio_ws.send(json.dumps(_hello(token=None)))
                    ready = json.loads(await audio_ws.recv())
                    assert ready["state"] == "no_screen_client"

                    await audio_ws.send(HEADER.pack(2, 0.1, 1) + VOICED_PCM)
                    err = json.loads(await audio_ws.recv())
                    assert err["type"] == "audio.error" and err["code"] == "no_screen_client"

                    # Reject kind=1 JPEG frame and disallowed JSON events
                    await audio_ws.send(_frame())
                    err_frame = json.loads(await audio_ws.recv())
                    assert err_frame["type"] == "audio.error" and err_frame["code"] == "bad_frame"

                    bad_ev = {"type": "input.text.append", "data": {"text": "pwn"}}
                    await audio_ws.send(json.dumps(bad_ev))
                    err_ev = json.loads(await audio_ws.recv())
                    assert err_ev["type"] == "audio.error" and err_ev["code"] == "bad_event"

                    await audio_ws.send(json.dumps({"type": "audio.ping"}))
                    pong = json.loads(await audio_ws.recv())
                    assert pong["type"] == "audio.pong" and pong["sessions"] == 0

                # 2 screen sessions -> ambiguous without session_id, works with session_id
                async with (
                    _open_screen(connect_to) as (_s1, id1),
                    _open_screen(connect_to) as (_s2, id2),
                ):
                    async with connect_to("ws://localhost/v1/audio") as audio_ws:
                        await audio_ws.send(json.dumps(_hello(token=None)))
                        ready = json.loads(await audio_ws.recv())
                        assert ready["state"] == "ambiguous_session"
                        await audio_ws.send(HEADER.pack(2, 0.1, 1) + VOICED_PCM)
                        err = json.loads(await audio_ws.recv())
                        assert err["code"] == "ambiguous_session"

                    async with connect_to("ws://localhost/v1/audio") as audio_ws:
                        await audio_ws.send(json.dumps(_hello(token=None, session_id=id2)))
                        ready = json.loads(await audio_ws.recv())
                        assert ready["session"] == id2 and ready["state"] == "listening"
                        await audio_ws.send(HEADER.pack(2, 0.1, 1) + VOICED_PCM)
                        await audio_ws.send(json.dumps({"type": "audio.cancel"}))
                        ev = json.loads(await audio_ws.recv())
                        assert ev["type"] == "audio.state" and ev["session"] == id2
                        target = next(s for s in hub.sessions if s.id == id2)
                        assert target.audio == bytearray()
                        assert id1 != id2

    asyncio.run(run())


def test_audio_bridge_routes_to_live_when_active(monkeypatch):
    monkeypatch.delenv("FREEFALL_AUDIO_TOKEN", raising=False)
    fed: list[bytes] = []

    async def run():
        cfg = Config(provider="fake", decider="fake", stt="fake:ok", audio_source="remote")
        hub = Hub(cfg, owner_token=APP_OWNER_TOKEN)
        with socket_dir() as tmp:
            async with (
                ws_endpoint(hub.websocket, tmp + "/ws") as connect_to,
                _open_screen(connect_to),
            ):
                s = next(iter(hub.sessions))
                s.live = SimpleNamespace(
                    feed_audio=fed.append,
                    cancel_tools=lambda: [],
                    close=asyncio.sleep,
                )
                try:
                    async with connect_to("ws://localhost/v1/audio") as audio_ws:
                        await audio_ws.send(json.dumps(_hello(token=None)))
                        await audio_ws.recv()
                        await audio_ws.send(HEADER.pack(2, 0.1, 1) + VOICED_PCM)
                        await asyncio.sleep(0.05)
                    assert fed == [VOICED_PCM]
                finally:
                    s.live = None

    asyncio.run(run())


# ------------------------------------------------------------------ HTTP /bridge & Origin
def test_http_bridge_and_per_path_origin_policy(monkeypatch):
    monkeypatch.delenv("FREEFALL_AUDIO_TOKEN", raising=False)

    async def run():
        cfg_remote = Config(provider="fake", decider="fake", stt="fake:ok", audio_source="remote")
        hub_remote = Hub(cfg_remote, owner_token=APP_OWNER_TOKEN)
        async with tcp_serve(
            hub_remote.websocket,
            "127.0.0.1",
            0,
            origins=None,
            process_request=make_process_request(cfg_remote),
        ) as srv:
            port = srv.sockets[0].getsockname()[1]
            async with httpx.AsyncClient(timeout=5.0) as client:
                r_bridge = await client.get(f"http://127.0.0.1:{port}/bridge")
                assert r_bridge.status_code == 200
                assert "Freefall Audio Bridge" in r_bridge.text

                r_health = await client.get(f"http://127.0.0.1:{port}/healthz")
                assert r_health.status_code == 200
                assert r_health.json() == {"ok": True, "audio_source": "remote"}

                r_missing = await client.get(f"http://127.0.0.1:{port}/unknown")
                assert r_missing.status_code == 404

            # /v1/session strictly forbids browser Origin even in remote mode
            with pytest.raises(InvalidStatus) as exc_sess:
                async with tcp_connect(
                    f"ws://127.0.0.1:{port}/v1/session",
                    origin=f"http://localhost:{port}",
                    proxy=None,
                ):
                    pass
            assert exc_sess.value.response.status_code == 403

            # /v1/audio rejects cross-site Origin
            with pytest.raises(InvalidStatus) as exc_evil:
                async with tcp_connect(
                    f"ws://127.0.0.1:{port}/v1/audio",
                    origin="https://evil.example",
                    proxy=None,
                ):
                    pass
            assert exc_evil.value.response.status_code == 403

            # /v1/audio allows localhost Origin
            async with tcp_connect(
                f"ws://127.0.0.1:{port}/v1/audio",
                origin=f"http://localhost:{port}",
                proxy=None,
            ) as ws:
                await ws.send(json.dumps(_hello(token=None)))
                ready = json.loads(await ws.recv())
                assert ready["type"] == "audio.ready"

        # When audio_source == "client", /bridge returns 404
        cfg_client = Config(provider="fake", decider="fake", stt="fake:ok", audio_source="client")
        hub_client = Hub(cfg_client, owner_token=APP_OWNER_TOKEN)
        async with tcp_serve(
            hub_client.websocket,
            "127.0.0.1",
            0,
            origins=None,
            process_request=make_process_request(cfg_client),
        ) as srv_c:
            port_c = srv_c.sockets[0].getsockname()[1]
            async with httpx.AsyncClient(timeout=5.0) as client:
                r = await client.get(f"http://127.0.0.1:{port_c}/bridge")
                assert r.status_code == 404

    asyncio.run(run())


def test_process_request_rejects_duplicate_headers():
    proc = make_process_request(Config(audio_source="remote"))
    req = Request(
        "/v1/audio",
        Headers(
            [
                ("Upgrade", "websocket"),
                ("Origin", "http://localhost:8765"),
                ("Origin", "https://evil.example"),
            ]
        ),
    )
    resp = proc(None, req)
    assert resp is not None and resp.status_code == 403


def test_bridge_forwards_say_and_voice_out_per_session():
    async def run():
        cfg = Config(provider="fake", decider="fake", stt="fake:ok", audio_source="remote")
        hub = Hub(cfg, owner_token=APP_OWNER_TOKEN)
        with socket_dir() as base:
            async with (
                ws_endpoint(hub.websocket, base + "/ws") as connect_to,
                _open_screen(connect_to) as (_s1, sid1),
                _open_screen(connect_to) as (_s2, sid2),
                connect_to("ws://localhost/v1/audio") as bridge_ws,
            ):
                assert sid1 != sid2
                sess1 = next(s for s in hub.sessions if s.id == sid1)
                sess2 = next(s for s in hub.sessions if s.id == sid2)

                await bridge_ws.send(
                    json.dumps(
                        {
                            "type": "audio.hello",
                            "nonce": secrets.token_hex(16),
                            "session_id": sid1,
                        }
                    )
                )
                ready = json.loads(await bridge_ws.recv())
                assert ready["type"] == "audio.ready"
                assert ready["session"] == sid1

                await sess2.emit("say", text="wrong session reply")
                await sess2.emit_media(3, b"\x01\x00" * 100)
                await sess1.emit("say", text="hello laptop")
                await sess1.emit_media(3, b"\x02\x00" * 120)

                got_say = json.loads(await asyncio.wait_for(bridge_ws.recv(), timeout=2.0))
                got_voice = await asyncio.wait_for(bridge_ws.recv(), timeout=2.0)
                assert got_say == {
                    "type": "audio.say",
                    "text": "hello laptop",
                    "session": sid1,
                }
                assert isinstance(got_voice, (bytes, bytearray))
                kind, _ts, _seq = HEADER.unpack_from(got_voice)
                assert kind == 3
                assert got_voice[HEADER.size :] == b"\x02\x00" * 120

    asyncio.run(run())


def test_bridge_html_includes_voice_out_playback_and_tts():
    html = bridge_html().decode("utf-8")
    expected = ("voiceToggle", "audio.say", "playVoicePcm24k", "speechSynthesis")
    for token in expected:
        assert token in html, token
    assert "stopVoicePlayback" in html

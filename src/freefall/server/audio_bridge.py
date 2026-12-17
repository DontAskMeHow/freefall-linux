"""Authenticated `/v1/audio` WebSocket bridge and built-in `/bridge` web page."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import struct
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

from ..config import Config, _is_loopback
from .session import HEADER, _bridge_state, _point

if TYPE_CHECKING:
    from . import Hub

AUDIO_BRIDGE_ROLE = b"freefall audio bridge\n"
AUDIO_BRAIN_ROLE = b"freefall audio brain\n"
AUDIO_RATE = 24000
HANDSHAKE_TIMEOUT_S = 10.0
MAX_BRIDGE_QUEUE = 128
_BRIDGE_HTML_PATH = Path(__file__).with_name("bridge.html")


def bridge_proof(token: str, role: bytes, nonce: str) -> str:
    """Compute HMAC-SHA256 hex proof for `/v1/audio` mutual authentication."""
    return hmac.new(
        token.encode("utf-8"),
        role + nonce.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def valid_nonce(nonce: object) -> bool:
    """Return True for a fresh 32..128-char ASCII alphanumeric nonce."""
    if not isinstance(nonce, str):
        return False
    return 32 <= len(nonce) <= 128 and nonce.isascii() and nonce.isalnum()


def bridge_html() -> bytes:
    """Load self-contained browser bridge HTML page."""
    return _BRIDGE_HTML_PATH.read_bytes()


def is_loopback_peer(ws: Any) -> bool:
    """Return True when `ws` came over Unix socket or loopback TCP."""
    addr = getattr(ws, "remote_address", None)
    if addr in (None, ""):
        return True
    if isinstance(addr, tuple) and addr:
        return _is_loopback(str(addr[0]))
    return False


def _extract_host(header: str | None) -> str | None:
    if not header:
        return None
    try:
        hostname = urlsplit(f"http://{header}").hostname
    except ValueError:
        return None
    return hostname.strip("[]").lower().rstrip(".") if hostname else None


def _bridge_origin_allowed(origin: str | None, host_header: str | None) -> bool:
    """Allow non-browser (`Origin` absent), loopback origins, or exact same-host origin."""
    if origin is None:
        return True
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    origin_host = (
        parsed.hostname.strip("[]").lower().rstrip(".")
        if parsed.scheme in ("http", "https") and parsed.hostname
        else ""
    )
    if not origin_host:
        return False
    if _is_loopback(origin_host):
        return True
    req_host = _extract_host(host_header)
    return bool(req_host and origin_host == req_host)


def _http_response(status: int, reason: str, content_type: str, body: bytes) -> Response:
    headers = Headers(
        [
            ("Content-Type", content_type),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
        ]
    )
    return Response(status, reason, headers, body)


def _handle_plain_http(path: str, cfg: Config) -> Response:
    if path in ("/bridge", "/bridge/") and cfg.audio_source == "remote":
        return _http_response(200, "OK", "text/html; charset=utf-8", bridge_html())
    if path == "/healthz":
        payload = json.dumps({"ok": True, "audio_source": cfg.audio_source}).encode("utf-8")
        return _http_response(200, "OK", "application/json", payload)
    return _http_response(404, "Not Found", "text/plain; charset=utf-8", b"Not Found\n")


def _forbidden(msg: bytes) -> Response:
    return _http_response(403, "Forbidden", "text/plain; charset=utf-8", msg)


def _single_header(headers: Headers, name: str) -> tuple[str | None, bool]:
    """Return `(value, ok)` where duplicate headers fail closed (`ok=False`)."""
    values = headers.get_all(name)
    if len(values) > 1:
        return None, False
    return (values[0] if values else None), True


def make_process_request(cfg: Config) -> Callable[[Any, Request], Response | None]:
    """Build HTTP/WebSocket pre-upgrade handler enforcing per-path Origin and `/bridge`."""

    def process_request(_conn: Any, request: Request) -> Response | None:
        path = request.path.split("?", 1)[0]
        upgrade_val, upgrade_ok = _single_header(request.headers, "Upgrade")
        if not upgrade_ok:
            return _forbidden(b"Duplicate Upgrade header\n")
        upgrade = (upgrade_val or "").strip().lower()
        if upgrade != "websocket":
            return _handle_plain_http(path, cfg)

        origin, origin_ok = _single_header(request.headers, "Origin")
        host_val, host_ok = _single_header(request.headers, "Host")
        if not origin_ok or not host_ok:
            return _forbidden(b"Duplicate header\n")
        if path == "/v1/session":
            return _forbidden(b"Origin not allowed\n") if origin is not None else None
        if path == "/v1/audio":
            allowed = _bridge_origin_allowed(origin, host_val)
            return None if allowed else _forbidden(b"Origin not allowed\n")
        return _http_response(404, "Not Found", "text/plain; charset=utf-8", b"Not Found\n")

    return process_request


def _hello_payload(raw: Any) -> tuple[str | None, str | None, str | None]:
    if not isinstance(raw, str):
        raise TypeError("expected text audio.hello")
    msg = json.loads(raw)
    if not isinstance(msg, dict) or msg.get("type") != "audio.hello":
        raise ValueError("expected audio.hello")
    raw_data = msg.get("data")
    body = raw_data if isinstance(raw_data, dict) else msg
    nonce = body.get("nonce")
    proof = body.get("proof")
    session_id = body.get("session_id")
    if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
        raise ValueError("invalid session_id")
    return (
        nonce if isinstance(nonce, str) else None,
        proof if isinstance(proof, str) else None,
        session_id.strip() if isinstance(session_id, str) else None,
    )


def _authenticate_hello(
    hub: Hub,
    ws: Any,
    nonce: str | None,
    proof: str | None,
) -> tuple[bool, str | None, str]:
    token = hub.cfg.audio_token()
    if token is None:
        if is_loopback_peer(ws):
            return True, None, ""
        return False, None, "audio token required"
    if not valid_nonce(nonce) or nonce is None:
        return False, None, "unauthorized audio bridge"
    if hub.audio_nonce_seen(nonce) or not isinstance(proof, str):
        return False, None, "unauthorized audio bridge"
    expected = bridge_proof(token, AUDIO_BRIDGE_ROLE, nonce)
    if not hmac.compare_digest(proof.encode("utf-8"), expected.encode("utf-8")):
        return False, None, "unauthorized audio bridge"
    hub.record_audio_nonce(nonce)
    return True, bridge_proof(token, AUDIO_BRAIN_ROLE, nonce), ""


def _session_error_message(code: str) -> str:
    if code == "ambiguous_session":
        return "Multiple screen sessions connected; specify session_id"
    if code == "unknown_session":
        return "Requested screen session is not connected"
    return "No screen client connected"


async def _send_loop(ws: Any, queue: asyncio.Queue[dict[str, Any]]) -> None:
    while True:
        event = await queue.get()
        if event.get("type") == "_binary_voice":
            frame = event.get("frame")
            if isinstance(frame, (bytes, bytearray)):
                await ws.send(bytes(frame))
            continue
        await ws.send(json.dumps(event, allow_nan=False))


def _make_enqueue(
    hub: Hub,
    queue: asyncio.Queue[dict[str, Any]],
    session_id: str | None,
) -> Callable[[dict[str, Any]], None]:
    def enqueue(event: dict[str, Any]) -> None:
        ev_session = event.get("session")
        if session_id is not None and ev_session is not None and ev_session != session_id:
            return
        if session_id is None and ev_session is not None and len(hub.sessions) > 1:
            return
        if queue.full():
            with suppress(asyncio.QueueEmpty):
                queue.get_nowait()
        with suppress(asyncio.QueueFull):
            queue.put_nowait(event)

    return enqueue


async def _handle_binary_audio(
    hub: Hub,
    session_id: str | None,
    raw: bytes,
    enqueue: Callable[[dict[str, Any]], None],
) -> None:
    if len(raw) < HEADER.size:
        enqueue(
            {
                "type": "audio.error",
                "code": "bad_frame",
                "message": "Malformed audio frame header",
            }
        )
        return
    try:
        kind, ts, _seq = HEADER.unpack_from(raw)
    except struct.error:
        enqueue(
            {
                "type": "audio.error",
                "code": "bad_frame",
                "message": "Malformed audio frame header",
            }
        )
        return
    if kind != 2 or not math.isfinite(ts) or ts < 0:
        enqueue(
            {
                "type": "audio.error",
                "code": "bad_frame",
                "message": "Only audio kind=2 frames are accepted",
            }
        )
        return
    target, err = hub.resolve_audio_session(session_id)
    if target is None:
        code = err or "no_screen_client"
        enqueue({"type": "audio.error", "code": code, "message": _session_error_message(code)})
        return
    try:
        target.feed_audio(raw[HEADER.size :])
    except ValueError as exc:
        enqueue({"type": "audio.error", "code": "bad_pcm", "message": str(exc)})


async def _handle_text_audio(
    hub: Hub,
    session_id: str | None,
    raw: str,
    enqueue: Callable[[dict[str, Any]], None],
) -> None:
    try:
        event = json.loads(raw)
    except ValueError:
        enqueue({"type": "audio.error", "code": "bad_event", "message": "Invalid JSON"})
        return
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        enqueue({"type": "audio.error", "code": "bad_event", "message": "Invalid audio event"})
        return
    kind = event["type"]
    raw_data = event.get("data")
    data = raw_data if isinstance(raw_data, dict) else {}
    if kind == "audio.ping":
        enqueue({"type": "audio.pong", "sessions": len(hub.sessions)})
        return
    if kind not in ("audio.end", "audio.cancel"):
        enqueue(
            {
                "type": "audio.error",
                "code": "bad_event",
                "message": "Unsupported audio bridge event",
            }
        )
        return
    target, err = hub.resolve_audio_session(session_id)
    if target is None:
        code = err or "no_screen_client"
        enqueue({"type": "audio.error", "code": code, "message": _session_error_message(code)})
        return
    if kind == "audio.cancel":
        target.drop_audio()
        enqueue(
            {
                "type": "audio.state",
                "state": _bridge_state(target.status),
                "label": target.status,
                "session": target.id,
            }
        )
        return
    try:
        await target.end_audio(_point(data.get("pointer")))
    except ConnectionClosed:
        enqueue(
            {
                "type": "audio.error",
                "code": "no_screen_client",
                "message": "Screen client disconnected",
            }
        )


async def handle_audio_ws(hub: Hub, ws: Any) -> None:
    """Serve one `/v1/audio` remote microphone bridge connection."""
    if hub.cfg.audio_source != "remote":
        await ws.close(1008, "remote audio source disabled")
        return
    try:
        async with asyncio.timeout(HANDSHAKE_TIMEOUT_S):
            raw = await ws.recv()
        nonce, proof, session_id = _hello_payload(raw)
    except (ValueError, TypeError, TimeoutError):
        await ws.close(1008, "invalid audio.hello")
        return
    except ConnectionClosed:
        return

    ok, server_proof, close_reason = _authenticate_hello(hub, ws, nonce, proof)
    if not ok:
        await ws.close(1008, close_reason)
        return

    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=MAX_BRIDGE_QUEUE)
    enqueue = _make_enqueue(hub, queue, session_id)
    sender = asyncio.create_task(_send_loop(ws, queue))
    hub.add_audio_bridge(enqueue)
    try:
        target, err = hub.resolve_audio_session(session_id)
        state = err or "no_screen_client" if target is None else _bridge_state(target.status)
        ready: dict[str, Any] = {
            "type": "audio.ready",
            "rate": AUDIO_RATE,
            "session": target.id if target is not None else None,
            "state": state,
        }
        if server_proof is not None:
            ready["proof"] = server_proof
        enqueue(ready)

        async for msg in ws:
            if isinstance(msg, bytes):
                await _handle_binary_audio(hub, session_id, msg, enqueue)
            elif isinstance(msg, str):
                await _handle_text_audio(hub, session_id, msg, enqueue)
    except ConnectionClosed:
        pass
    finally:
        hub.remove_audio_bridge(enqueue)
        sender.cancel()
        with suppress(asyncio.CancelledError, ConnectionClosed):
            await sender

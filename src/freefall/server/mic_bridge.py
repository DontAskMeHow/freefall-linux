"""Cross-platform CLI microphone bridge for Freefall (`/v1/audio`)."""

from __future__ import annotations

import asyncio
import hmac
import json
import secrets
import struct
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from ..audio.sources import CHUNK_MS, resample
from ..audio.utterance import heard_speech
from ..audio.vad import EnergyVAD
from .audio_bridge import (
    AUDIO_BRAIN_ROLE,
    AUDIO_BRIDGE_ROLE,
    AUDIO_RATE,
    HANDSHAKE_TIMEOUT_S,
    bridge_proof,
)
from .audio_local import _pick_capture_rate, _resolve_device
from .session import HEADER

try:
    import sounddevice as sd
except (ImportError, OSError):
    sd = None

FRAME_CHUNK_BYTES = AUDIO_RATE * 2 // 10  # 100 ms of 24 kHz mono PCM16


def normalize_bridge_url(url: str) -> str:
    """Normalize a ws/http URL to a `/v1/audio` WebSocket URL."""
    raw = url.strip()
    if not raw:
        raise ValueError("bridge url is required")
    parsed = urlsplit(raw)
    scheme_map = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}
    target_scheme = scheme_map.get(parsed.scheme.lower())
    if target_scheme is None or not parsed.netloc:
        raise ValueError(f"unsupported bridge url: {url!r}")
    path = parsed.path or "/v1/audio"
    return urlunsplit((target_scheme, parsed.netloc, path, parsed.query, ""))


def build_hello(
    nonce: str,
    token: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Build the `/v1/audio` `audio.hello` handshake payload."""
    hello: dict[str, Any] = {"type": "audio.hello", "nonce": nonce}
    if token:
        hello["proof"] = bridge_proof(token, AUDIO_BRIDGE_ROLE, nonce)
    if session_id:
        hello["session_id"] = session_id
    return hello


def verify_ready(msg: dict[str, Any], nonce: str, token: str | None) -> tuple[bool, str]:
    """Verify `audio.ready` response and optional server HMAC proof."""
    if msg.get("type") != "audio.ready":
        return False, "unexpected handshake response"
    if not token:
        return True, ""
    proof = msg.get("proof")
    if not isinstance(proof, str):
        return False, "missing server proof"
    expected = bridge_proof(token, AUDIO_BRAIN_ROLE, nonce)
    if not hmac.compare_digest(proof.encode("utf-8"), expected.encode("utf-8")):
        return False, "server proof mismatch"
    return True, ""


def pack_audio_frame(pcm: bytes, ts: float, seq: int) -> bytes:
    """Pack a kind=2 `audio_in` binary frame."""
    return HEADER.pack(2, ts, seq) + pcm


def unpack_voice_frame(raw: bytes) -> bytes | None:
    """Extract 24 kHz PCM16 payload from a kind=3 `voice_out` binary frame."""
    if len(raw) <= HEADER.size:
        return None
    try:
        kind, _ts, _seq = HEADER.unpack_from(raw)
    except struct.error:
        return None
    payload = raw[HEADER.size :]
    if kind != 3 or len(payload) % 2 != 0:
        return None
    return payload


class VoicePlayer:
    """Best-effort local PCM16 24 kHz output for incoming `kind=3` replies."""

    def __init__(self) -> None:
        self._stream: Any = None
        self._failed = False

    def play(self, pcm: bytes) -> None:
        """Play one 24 kHz mono PCM16 chunk, disabling quietly on audio errors."""
        if self._failed or not pcm or sd is None:
            return
        try:
            if self._stream is None:
                self._stream = sd.RawOutputStream(
                    samplerate=AUDIO_RATE,
                    channels=1,
                    dtype="int16",
                )
                self._stream.start()
            self._stream.write(pcm)
        except Exception as exc:  # noqa: BLE001 - optional playback must not abort bridge
            self._failed = True
            print(
                f"note: local voice playback disabled ({type(exc).__name__}): {exc}",
                file=sys.stderr,
                flush=True,
            )
            self.close()

    def close(self) -> None:
        """Close the output stream if opened."""
        if self._stream is not None:
            with suppress(Exception):
                self._stream.stop()
                self._stream.close()
            self._stream = None


def _format_bridge_event(msg: dict[str, Any]) -> str | None:
    kind = msg.get("type")
    if kind == "audio.state":
        state = msg.get("state") or msg.get("label") or "unknown"
        return f"state: {state}"
    if kind == "audio.say":
        text = str(msg.get("text", "")).strip()
        return f"agent: {text}" if text else None
    if kind == "audio.error":
        code = msg.get("code", "error")
        message = msg.get("message", "")
        return f"error ({code}): {message}"
    return None


async def _recv_bridge_events(
    ws: Any,
    player: VoicePlayer | None,
    emit: Callable[[str], None],
) -> None:
    async for raw in ws:
        if isinstance(raw, (bytes, bytearray)):
            pcm = unpack_voice_frame(bytes(raw))
            if pcm and player is not None:
                await asyncio.to_thread(player.play, pcm)
            continue
        if not isinstance(raw, str):
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        if isinstance(msg, dict) and (line := _format_bridge_event(msg)):
            emit(line)


async def _send_utterance(ws: Any, pcm: bytes, seq_box: list[int], started_at: float) -> None:
    for offset in range(0, len(pcm), FRAME_CHUNK_BYTES):
        seq_box[0] += 1
        chunk = pcm[offset : offset + FRAME_CHUNK_BYTES]
        ts = max(0.0, time.monotonic() - started_at)
        await ws.send(pack_audio_frame(chunk, ts, seq_box[0]))
    await ws.send(json.dumps({"type": "audio.end"}))


async def _capture_loop(
    ws: Any,
    device_spec: str,
    mode: str,
    ptt_active: asyncio.Event,
    stop_event: asyncio.Event,
) -> None:
    device = _resolve_device(device_spec)
    capture_rate = _pick_capture_rate(device)
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=256)

    def enqueue(raw: bytes) -> None:
        with suppress(asyncio.QueueFull):
            queue.put_nowait(raw)

    def callback(indata: Any, _frames: int, _time_info: Any, _status: Any) -> None:
        if not loop.is_closed():
            loop.call_soon_threadsafe(enqueue, bytes(indata))

    blocksize = max(1, capture_rate * CHUNK_MS // 1000)
    vad = EnergyVAD(rate=AUDIO_RATE)
    seq_box = [0]
    started_at = time.monotonic()

    with sd.RawInputStream(
        device=device,
        samplerate=capture_rate,
        channels=1,
        dtype="int16",
        blocksize=blocksize,
        callback=callback,
    ):
        while not stop_event.is_set():
            try:
                raw_chunk = await asyncio.wait_for(queue.get(), timeout=0.2)
            except TimeoutError:
                continue
            if capture_rate != AUDIO_RATE:
                pcm = resample(raw_chunk, capture_rate, AUDIO_RATE)
            else:
                pcm = raw_chunk
            if mode == "ptt":
                if ptt_active.is_set() and pcm:
                    seq_box[0] += 1
                    ts = max(0.0, time.monotonic() - started_at)
                    await ws.send(pack_audio_frame(pcm, ts, seq_box[0]))
                continue
            for ev in vad.feed(pcm, emit_speech=False):
                if ev.kind == "end" and ev.pcm and heard_speech(ev.pcm, AUDIO_RATE):
                    await _send_utterance(ws, ev.pcm, seq_box, started_at)


async def _ptt_input_loop(
    ws: Any,
    ptt_active: asyncio.Event,
    stop_event: asyncio.Event,
    emit: Callable[[str], None],
) -> None:
    emit("ptt ready: press Enter to talk, Enter again to send, c+Enter to cancel, q+Enter to quit")
    while not stop_event.is_set():
        line = await asyncio.to_thread(sys.stdin.readline)
        if not line:
            stop_event.set()
            return
        cmd = line.strip().lower()
        if cmd in ("q", "quit", "exit"):
            stop_event.set()
            return
        if cmd in ("c", "cancel"):
            ptt_active.clear()
            await ws.send(json.dumps({"type": "audio.cancel"}))
            emit("cancelled buffered speech")
            continue
        if ptt_active.is_set():
            ptt_active.clear()
            await ws.send(json.dumps({"type": "audio.end"}))
            emit("sent audio.end")
        else:
            ptt_active.set()
            emit("recording... press Enter to send")


async def run_mic_bridge(
    url: str,
    *,
    token: str | None = None,
    device: str = "default",
    mode: str = "vad",
    session_id: str | None = None,
    play_voice: bool = False,
    emit: Callable[[str], None] = print,
) -> int:
    """Connect local microphone input to a remote brain `/v1/audio` endpoint."""
    if sd is None:
        raise RuntimeError("mic-bridge requires the voice extra: pip install '.[voice]'")
    ws_url = normalize_bridge_url(url)
    nonce = secrets.token_hex(24)
    player = VoicePlayer() if play_voice else None
    ptt_active = asyncio.Event()
    stop_event = asyncio.Event()

    try:
        async with connect(ws_url) as ws:
            await ws.send(json.dumps(build_hello(nonce, token, session_id)))
            async with asyncio.timeout(HANDSHAKE_TIMEOUT_S):
                raw_ready = await ws.recv()
            if not isinstance(raw_ready, str):
                raise TypeError("expected JSON audio.ready response")
            ready = json.loads(raw_ready)
            if not isinstance(ready, dict):
                raise TypeError("malformed audio.ready response")
            ok, reason = verify_ready(ready, nonce, token)
            if not ok:
                raise RuntimeError(f"audio bridge handshake failed: {reason}")
            emit(
                f"connected: {ws_url} (rate={ready.get('rate')} Hz, "
                f"session={ready.get('session') or 'none'}, mode={mode})"
            )

            tasks: list[asyncio.Task[None]] = [
                asyncio.create_task(_recv_bridge_events(ws, player, emit)),
                asyncio.create_task(_capture_loop(ws, device, mode, ptt_active, stop_event)),
            ]
            if mode == "ptt":
                ptt_task = asyncio.create_task(_ptt_input_loop(ws, ptt_active, stop_event, emit))
                tasks.append(ptt_task)
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            stop_event.set()
            for pending_task in pending:
                pending_task.cancel()
            for finished in done:
                exc = finished.exception()
                if exc is not None and not isinstance(exc, ConnectionClosed):
                    raise exc
    finally:
        if player is not None:
            player.close()
    return 0

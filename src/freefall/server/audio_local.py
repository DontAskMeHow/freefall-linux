"""Local microphone audio source (`[audio] source = "local"`)."""

from __future__ import annotations

import asyncio
import sys
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from ..audio.sources import CHUNK_MS, resample
from ..audio.utterance import heard_speech
from ..audio.vad import EnergyVAD

try:
    import sounddevice as sd
except (ImportError, OSError):
    sd = None

if TYPE_CHECKING:
    from . import Hub

TARGET_RATE = 24000


def _resolve_device(device: str) -> int | str | None:
    text = (device or "default").strip()
    if not text or text == "default":
        return None
    if text.isdigit():
        return int(text)
    return text


def list_input_devices() -> list[dict[str, Any]]:
    """Return available audio input devices via sounddevice."""
    if sd is None:
        raise RuntimeError("audio devices require the voice extra: pip install '.[voice]'")

    try:
        devices = sd.query_devices()
        default_dev = sd.default.device
    except (sd.PortAudioError, OSError) as exc:
        raise RuntimeError(f"audio device query failed: {exc}") from exc
    out: list[dict[str, Any]] = []
    default_in = default_dev[0] if isinstance(default_dev, (list, tuple)) else default_dev
    for idx, info in enumerate(devices):
        max_in = int(info.get("max_input_channels", 0))
        if max_in <= 0:
            continue
        out.append(
            {
                "index": idx,
                "name": str(info.get("name", "")),
                "channels": max_in,
                "default_samplerate": round(float(info.get("default_samplerate", 0))),
                "default": idx == default_in,
            }
        )
    return out


def _pick_capture_rate(device: int | str | None) -> int:
    try:
        sd.check_input_settings(
            device=device,
            samplerate=TARGET_RATE,
            channels=1,
            dtype="int16",
        )
    except (sd.PortAudioError, ValueError):
        info = sd.query_devices(device, "input")
        return round(float(info.get("default_samplerate", 16000))) or 16000
    return TARGET_RATE


async def _handle_vad_chunk(
    hub: Hub,
    vad: EnergyVAD,
    chunk: bytes,
    capture_rate: int,
) -> None:
    pcm = resample(chunk, capture_rate, TARGET_RATE) if capture_rate != TARGET_RATE else chunk
    for ev in vad.feed(pcm, emit_speech=False):
        if ev.kind != "end" or not ev.pcm or not heard_speech(ev.pcm, TARGET_RATE):
            continue
        session, _ = hub.resolve_audio_session(None)
        if session is None:
            continue
        session.feed_audio(ev.pcm)
        await session.end_audio()


async def run_local_mic(hub: Hub) -> None:
    """Stream local microphone speech segmented by EnergyVAD into the active session."""
    if sd is None:
        print(
            "note: local audio source unavailable (install voice extra: sounddevice)",
            file=sys.stderr,
            flush=True,
        )
        return

    device = _resolve_device(hub.cfg.audio_device)
    try:
        capture_rate = _pick_capture_rate(device)
    except (sd.PortAudioError, OSError, ValueError) as exc:
        print(
            f"note: local microphone unavailable ({type(exc).__name__}): {exc}",
            file=sys.stderr,
            flush=True,
        )
        return

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=256)

    def enqueue(raw: bytes) -> None:
        with suppress(asyncio.QueueFull):
            queue.put_nowait(raw)

    def callback(indata: Any, _frames: int, _time_info: Any, _status: Any) -> None:
        if not loop.is_closed():
            loop.call_soon_threadsafe(enqueue, bytes(indata))

    blocksize = max(1, capture_rate * CHUNK_MS // 1000)
    vad = EnergyVAD(rate=TARGET_RATE)
    try:
        with sd.RawInputStream(
            device=device,
            samplerate=capture_rate,
            channels=1,
            dtype="int16",
            blocksize=blocksize,
            callback=callback,
        ):
            while True:
                chunk = await queue.get()
                await _handle_vad_chunk(hub, vad, chunk, capture_rate)
    except asyncio.CancelledError:
        raise
    except (sd.PortAudioError, OSError, RuntimeError) as exc:
        print(
            f"note: local microphone stream stopped ({type(exc).__name__}): {exc}",
            file=sys.stderr,
            flush=True,
        )

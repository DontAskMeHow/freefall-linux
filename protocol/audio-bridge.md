# Freefall Audio Bridge Protocol (`/v1/audio` & `/bridge`)

Status: additive extension for `freefall-linux` (`[audio] source = "remote"`).
The core screen/control protocol in `protocol/freefall-protocol.v1.json` (`/v1/session`) is unchanged.

## 1. Purpose

Separates microphone capture (for example, a Windows/macOS laptop) from the Freefall brain and Linux screen client running on another machine.

- Screen frames and input actions stay on `/v1/session`.
- Voice input connects to `/v1/audio` (or opens `GET /bridge` in a browser).
- An audio bridge **cannot** send screen frames, execute commands, reply to confirmations, or alter session settings.

## 2. Security & Origin Policy

1. **Loopback by default**: `freefall serve --audio-source remote` binds `127.0.0.1:8765` unless `--host` is explicitly set.
2. **Non-loopback requires a token**: `freefall serve` refuses to start with `--audio-source remote` on a non-loopback `--host` unless the env var configured in `[audio] token_env` (default `FREEFALL_AUDIO_TOKEN`) is non-empty.
3. **Per-path WebSocket Origin check**:
   - `/v1/session`: strictly rejects any request with an `Origin` header (`403 Forbidden`), preserving upstream non-browser isolation.
   - `/v1/audio`: allows `Origin` absent, loopback origins (`localhost`, `127.0.0.1`, `[::1]`), or exact same-host origin matching the `Host` header. Cross-site origins receive `403 Forbidden`.
4. **Recommended transport**: forward port `8765` over SSH (`ssh -L 8765:127.0.0.1:8765 <host> -N`) and open `http://localhost:8765/bridge` (loopback is a secure browser context for `getUserMedia` without TLS certificates).

## 3. Mutual Authentication Handshake

Within 10 seconds of connecting to `/v1/audio`, the bridge sends one text JSON frame:

```json
{
  "type": "audio.hello",
  "nonce": "<32..128 ASCII alphanumeric chars>",
  "proof": "<hex HMAC-SHA256>",
  "session_id": "s_..."
}
```

- `session_id` is optional; omit it when only one screen client is connected.
- When `FREEFALL_AUDIO_TOKEN` is set on the brain:
  - `proof = HMAC_SHA256(token, "freefall audio bridge\n" + nonce)` (hex).
  - Nonces are single-use (replay closes with `1008`).
  - Brain replies with `audio.ready` containing `proof = HMAC_SHA256(token, "freefall audio brain\n" + nonce)`.
- When `FREEFALL_AUDIO_TOKEN` is unset:
  - Only loopback peers (`127.0.0.1`, `::1`, Unix socket) are accepted; remote peers are closed with `1008`.

Brain response:

```json
{
  "type": "audio.ready",
  "rate": 24000,
  "session": "s_...",
  "state": "listening",
  "proof": "<hex HMAC-SHA256 when token is configured>"
}
```

## 4. Binary Audio Frames (Client <-> Brain)

Same 13-byte big-endian header (`>BdI`) as `/v1/session` media frames:

- **Client -> Brain** (`kind = 2`, `audio_in`): raw mono PCM16LE microphone audio at `24000` Hz (even byte length). Any other client-sent kind (e.g. `1`) is rejected with `audio.error` (`code = "bad_frame"`).
- **Brain -> Client** (`kind = 3`, `voice_out`): agent spoken reply audio as raw mono PCM16LE at `24000` Hz (forwarded in Live/audio-output mode to matching bridge clients).
- Bytes `1..8`: `float64` timestamp in seconds (`>= 0`, finite).
- Bytes `9..12`: `uint32` sequence number.

Note: raw PCM bytes are never logged.

## 5. JSON Control & Status Events

Client -> Brain:
- `{"type": "audio.end"}` (optional `{"data": {"pointer": {"x": 0, "y": 0}}}`): finalize utterance, run STT, start task planning.
- `{"type": "audio.cancel"}`: discard buffered audio for the current utterance.
- `{"type": "audio.ping"}`: health probe; brain replies `{"type": "audio.pong", "sessions": N}`.

Brain -> Client:
- `{"type": "audio.state", "state": "listening" | "thinking" | "paused" | "busy" | "no_screen_client", "label": "...", "session": "s_..." | null}`
- `{"type": "audio.say", "text": "...", "session": "s_..."}`: spoken/text reply emitted by `say` (rendered in `/bridge` log + browser `speechSynthesis` when enabled, or printed by `freefall mic-bridge`).
- `{"type": "audio.error", "code": "...", "message": "..."}` — common codes: `no_screen_client`, `ambiguous_session`, `unknown_session`, `audio`, `audio_busy`, `audio_empty`, `missing_key`, `bad_frame`, `bad_pcm`, `bad_event`.

## 6. HTTP Endpoints (when `[audio] source = "remote"`)

- `GET /bridge`: serves the built-in browser microphone UI (`text/html; charset=utf-8`, `Cache-Control: no-store`).
- `GET /healthz`: returns `{"ok": true, "audio_source": "remote"}`.

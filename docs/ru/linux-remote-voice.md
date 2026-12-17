# Голос с ноутбука → рабочий стол Linux (`/bridge` + `local-stt`)

## Архитектура

```text
[Ноутбук: браузер] http://localhost:8765/bridge
        │  SSH-туннель (-L 8765:127.0.0.1:8765)
        ▼  WS /v1/audio (PCM16 24 кГц моно, HMAC-SHA256)
[Linux-хост] freefall serve --audio-source remote
        │  локальный STT: whisper:small (ONNX CPU, аудио не покидает хост)
        │  planner + safety gate
        ▼  WS /v1/session
[Linux-хост] freefall-linux (dry-run / guide / background)
```

## 1. Установка зависимостей на Linux

Требуются Python `3.12` (для готовых колёс `onnxruntime` / `onnx-asr`), `uv` и Rust `1.98.1`:

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e '.[dev,local-stt]'
cargo build --locked --manifest-path clients/Cargo.toml -p freefall-linux
```

Проверка окружения:

```bash
.venv/bin/freefall doctor
```

## 2. Конфигурация `~/.config/freefall/config.toml`

Скопируйте [docs/examples/config-linux-remote.toml](../examples/config-linux-remote.toml):

```toml
provider = "chatgpt:default"
decider = "local"
stt = "whisper:small"  # или "whisper:turbo" для более высокой точности
stt_language = "ru"
dry_run = true

[audio]
source = "remote"
device = "default"
token_env = "FREEFALL_AUDIO_TOKEN"
```

Секретный токен моста хранится только в переменной окружения (например, в `~/.config/freefall/brain.env` с правами `0600`), а не в `config.toml`:

```bash
FREEFALL_AUDIO_TOKEN=<случайный-hex-токен>
```

## 3. Проброс с ноутбука и использование `/bridge`

На ноутбуке (Windows / macOS / Linux):

```bash
ssh -L 8765:127.0.0.1:8765 <linux-host> -N
```

Откройте `http://localhost:8765/bridge`. Адрес `localhost` считается в браузере доверенным контекстом (`Secure Context`), поэтому доступ к микрофону (`getUserMedia`) работает без HTTPS-сертификата.

Режимы работы на странице:
- **Hold to Talk**: удерживайте кнопку или `Space` во время речи; отпускание отправляет `audio.end`.
- **Hands-free (VAD)**: автоматическая нарезка фраз по уровню сигнала и паузе `600 мс`.
- **`Esc`**: сброс текущего аудиобуфера (`audio.cancel`).

## 4. Автозапуск через `systemd --user`

Шаблон юнита: [packaging/linux/freefall-brain.service](../../packaging/linux/freefall-brain.service).
Поправьте путь `ExecStart` под ваш каталог с `.venv/bin/freefall` и скопируйте в `~/.config/systemd/user/freefall-brain.service`:

```bash
systemctl --user daemon-reload
systemctl --user enable --now freefall-brain
```

## 5. Диагностика

- Страница `/bridge` отвечает `404`: сервер запущен без `--audio-source remote` (или в `config.toml` не указано `[audio] source = "remote"`).
- Ошибка `no_screen_client`: к brain не подключён ни один экранный клиент (`freefall-linux`).
- Ошибка `1008 unauthorized audio bridge`: не совпадает `FREEFALL_AUDIO_TOKEN` в окне `/bridge` и в окружении `freefall serve`.
- Проверить живые точки на сервере: `curl -s http://127.0.0.1:8765/healthz`.

# Freefall Linux

Форк [walidboulanouar/freefall](https://github.com/walidboulanouar/freefall) (MIT) с фокусом на **Linux (Wayland/X11)**, локальным распознаванием речи (`whisper:small` / `whisper:turbo` / `parakeet:v3`), постоянным клиентом `freefall-linux --listen` и встроенным **веб-мостом микрофона (`/bridge`)** для управления рабочим столом Linux с микрофона ноутбука.

## Что добавлено в форке

- **Выбор источника звука (`[audio]` / `--audio-source`)**: `client` (как в апстриме), `local` (локальный микрофон + `EnergyVAD`), `remote` (WS `/v1/audio` + страница `/bridge`), `off`.
- **Постоянный Linux-клиент и режим `Drive`**: `freefall-linux --listen` держит подключение для голосовых/MCP задач, сохраняет Wayland `restore_token` в `~/.freefall/portal-restore-tokens.json`, отслеживает/отпускает зажатые клавиши (`XTest` и portal `RemoteDesktop`) и поддерживает управление с подтверждением `--mode drive --allow-drive`.
- **Веб-мост микрофона `/bridge` и озвучка ответов**: без установки софта на ноутбук — открывается через SSH-туннель `http://localhost:8765/bridge`, поддерживает Push-to-Talk (`Space`/кнопка), Hands-free VAD, выбор микрофона, воспроизведение ответов (`audio.say` + `kind=3 voice_out`) и взаимную HMAC-SHA256 аутентификацию.
- **CLI-мост и сборка `.deb`**: кросс-платформенная команда `freefall mic-bridge` (VAD/PTT + `--play-voice`) и скрипт сборки Debian-пакета [`packaging/linux/build-deb.sh`](packaging/linux/build-deb.sh).
- **Локальный STT + Codex CLI (`chatgpt:default`)**: распознавание речи на устройстве без отправки аудио в облако и работа через авторизованный `codex login` (исправлен UPG-чек прав `umask 0002` на Ubuntu/Debian).
- **Pre-build шаблоны**: [пример конфига](docs/examples/config-linux-remote.toml) и [systemd user unit](packaging/linux/freefall-brain.service).

## Быстрый старт на Linux + голос с ноутбука

Подробная инструкция — в [docs/ru/linux-remote-voice.md](docs/ru/linux-remote-voice.md).

```bash
git clone https://github.com/DontAskMeHow/freefall-linux && cd freefall-linux
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e '.[dev,local-stt]'
cargo build --locked --manifest-path clients/Cargo.toml -p freefall-linux

# Скачать локальную модель распознавания речи (~250 МБ, без API-ключа; для большей точности — whisper:turbo)
.venv/bin/freefall speech-model install whisper:small

# Запуск brain на Linux-хосте
export FREEFALL_AUDIO_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
.venv/bin/freefall serve --host 127.0.0.1 --port 8765 --audio-source remote
```

Во втором терминале на Linux-хосте запустите постоянный клиент `--listen` (для безопасного теста — с `--fake --mode dry-run`, для реального ввода — `--mode drive --allow-drive`):

```bash
./clients/target/debug/freefall-linux --fake --listen --mode dry-run
# реальный ввод (требует также drive_allowed = true в config.toml или owner-токен):
# ./clients/target/debug/freefall-linux --listen --mode drive --allow-drive
```

На ноутбуке пробросьте порт и откройте браузер:

```bash
ssh -L 8765:127.0.0.1:8765 <linux-host> -N
```

Откройте `http://localhost:8765/bridge`, введите токен, зажмите **Hold to Talk** (или включите **Hands-free VAD**) и произнесите команду — текстовые и голосовые ответы (`audio.say` / `voice_out`) прозвучат при включённой галочке **Speak replies**. Либо запустите CLI-мост на ноутбуке (`pip install '.[voice]'`): `freefall mic-bridge --url ws://localhost:8765/v1/audio --play-voice`. Сборка `.deb`: `./packaging/linux/build-deb.sh`.

## Безопасность

- По умолчанию brain слушает только `127.0.0.1` и работает в режиме `dry-run` (ничего не нажимает).
- Привязка к не-loopback адресу (`--host 0.0.0.0`) с `--audio-source remote` без `FREEFALL_AUDIO_TOKEN` запрещена.
- `/v1/session` по-прежнему блокирует любые браузерные `Origin`-заголовки; браузеру разрешён только `/v1/audio` с loopback / того же хоста.
- Аудио-мост не может отправлять кадры экрана, команды или менять настройки безопасности.

## Лицензия и атрибуция

MIT ([LICENSE](LICENSE), [NOTICE](NOTICE)). Базовый код — `walidboulanouar/freefall` (`v0.3.0`).

# AGENTS.md

Мини-проект из двух Python-скриптов, добавляющих OpenAI-совместимый `/v1/images/edits` поверх Strata (без зависимостей/манифеста: нужны `fastapi`, `httpx`, `uvicorn`).

## Назначение

Скрипты позволяют редактировать изображения по HTTP-эндпоинту: запрос приходит на `edits_proxy.py`, который запускает утилиту `sd-cli` через `sd-cli-wrapper.py` с приложенным исходным изображением и возвращает результат в формате OpenAI Images API.

Пример вызова:

```bash
curl --request POST \
  -H 'Authorization: Bearer <STRATA_API_KEY>' \
  -H 'Content-Type: application/json' \
  --data-raw '{
    "model": "qwen-image-2.1-turbo",
    "image": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg==",
    "prompt": "придай картинке объем",
    "n": 1,
    "size": "256x256",
    "response_format": "b64_json"
  }' \
  'http://shzai:8095/v1/images/edits'
```

Поддерживаются и JSON, и multipart/form-data; `image` — base64-строка (с `data:`-префиксом или без) или файл в форме. Несколько изображений: в JSON — список в поле `image`, в multipart — повторные поля `image` (`-F image=@first.png -F image=@second.png`); wrapper передаст их в `sd-cli` как `-r first.png -r second.png`.

## Как это работает (неочевидно)

- Связка работает только через обмен файлом `/tmp/strata_edit_meta.json` на **одной машине**: `edits_proxy.py` пишет туда пути к входным изображениям (`image_paths`, плюс `image_path` первого для совместимости) и флаг, `sd-cli-wrapper.py` читает и удаляет его, добавляя аргументы к реальному `sd-cli`.
- `edits_proxy.py` (порт 8095) — reverse-proxy к upstream `http://127.0.0.1:8080` (Strata API). Перехватывает только `POST /v1/images/edits`, конвертируя его в `POST /v1/images/generations`; всё остальное прозрачно проксируется.
- `sd-cli-wrapper.py` вызывает жёстко зашитый `REAL_SD_CLI = /home/shtirliz/Strata/terminal/engine-image/sd-cli` и подставляет `LD_LIBRARY_PATH=/usr/lib64:/usr/lib`.
- Флаг изображения задаётся `DEFAULT_IMG_FLAG = "-r"` в `edits_proxy.py` (для других моделей sd.cpp может понадобиться `-i`/`--init-img`; `strength` пробрасывается только с `-i`/`--init-img`).
- Правки изображений сериализованы через `edit_lock` — одновременно выполняется только один edit (это осознанно, не «баг»).
- Входные изображения лежат в постоянном staging-каталоге `/tmp/strata_edits_staging/<uuid>/` и **не** удаляются после ответа upstream: Strata может обрабатывать задачи асинхронно (job-очередь), и wrapper запускается уже после ответа прокси. Meta-файл и потреблённые изображения удаляет `sd-cli-wrapper.py` (мета — при чтении, картинки и их каталог — после завершения `sd-cli`); протухшие staging-каталоги (старше часа) чистятся при старте прокси (`STAGING_TTL_SECONDS`).
- Proxy пробрасывает в generations-payload поле `seed` (если передано) и принимает JSON даже без заголовка `Content-Type: application/json` (по сигнатуре тела).

## Запуск

```bash
uvicorn edits_proxy:app --host 0.0.0.0 --port 8095   # или python3 edits_proxy.py
```

Тест: `curl -F image=@in.png -F prompt="..." http://127.0.0.1:8095/v1/images/edits` (для нескольких изображений повторите `-F image=@...`).

Тестов, CI, линтеров и сборочных конфигов нет.

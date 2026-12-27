# AGENTS.md

Мини-проект: `edits_proxy.py` (OpenAI-совместимый прокси `/v1/images/edits` поверх Strata + локальный сервис «изображение → видео») и `sd-cli-wrapper.py`. Без зависимостей/манифеста: прокси нужны `fastapi`, `httpx`, `uvicorn` (для multipart-запросов также `python-multipart`); видео-сервису дополнительно нужны `torch`, `diffusers`, `Pillow` — они импортируются по требованию (см. ниже).

## Назначение

Скрипты позволяют редактировать изображения по HTTP-эндпоинту: запрос приходит на `edits_proxy.py`, который запускает утилиту `sd-cli` через `sd-cli-wrapper.py` с приложенным исходным изображением и возвращает результат в формате OpenAI Images API.

`edits_proxy.py` также hostит сервис преобразования изображения в видео (бывший отдельный `video_server.py`): `POST /animate` анимирует картинку моделью Wan 2.2 и возвращает mp4, а `POST /enhance` улучшает качество уже готового видео тем же конвейером, что и `?enhance=true` у `/animate`.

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
- `edits_proxy.py` (порт 8095) — reverse-proxy к upstream `http://127.0.0.1:8080` (Strata API). Перехватывает `POST /v1/images/edits`, конвертируя его в `POST /v1/images/generations`, а также маршруты видео-сервиса; всё остальное прозрачно проксируется.
- Видео-маршруты (`POST /animate`, `POST /enhance`, `POST /unload`, `GET /health`) зарегистрированы в приложении **до** catch-all прокси `/{path:path}`, поэтому FastAPI обрабатывает их локально (в частности `GET /health` теперь отдаёт статус видео-модели, а не проксируется в Strata).
- `/animate` сохраняет пропорции входного изображения: без `width`/`height` размер подбирается по пропорциям картинки в бюджете пикселей 832×480 (стороны кратны 16 — требование VAE Wan); если стороны заданы явно, картинка центрально обрезается под эти пропорции, а не растягивается. `animate.sh` width/height не передаёт, но поддерживает `--negative-prompt`/`-np` для переопределения дефолтного negative prompt (иначе сервер использует свой дефолт).
- `torch`/`diffusers`/`PIL` импортируются внутри обработчиков (по требованию): прокси edits работает без видео-зависимостей, а `/animate` без них возвращает 503 с подсказкой. `PYTORCH_ALLOC_CONF=expandable_segments:True` выставляется при загрузке модуля — до первого импорта torch.
- Модель Wan (`Wan-AI/Wan2.2-TI2V-5B-Diffusers`) грузится по требованию с послойным CPU-оффлоадом; генерации видео сериализованы `gpu_lock` (параллельный запрос получает 429). `/animate` — синхронный endpoint, поэтому FastAPI выполняет его в thread pool и не блокирует асинхронный прокси.
- Результаты сохраняются в `./outputs/` (TTL 24 часа, очистка на каждом `/animate`); `?enhance=true` дополнительно прогоняет `enhance.sh` (RealESRGAN + RIFE через Vulkan) и возвращает `*_hd32fps.mp4`. `POST /enhance` (файл `video` или путь `video_path`) прогоняет тот же `enhance.sh` по готовому видео без генерации и без torch; сериализован тем же `gpu_lock` (параллельный запрос получает 429). `/unload` выгружает модель из VRAM.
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

Тест видео: `./animate.sh in.png "промпт"` или с кастомным negative prompt: `./animate.sh --negative-prompt "text, watermark" in.png "промпт"`. Также `curl -F image=@in.png -F prompt="..." 'http://127.0.0.1:8095/animate?enhance=true'` (negative prompt — `-F negative_prompt="..."`). Улучшение готового видео: `curl -F video=@out.mp4 'http://127.0.0.1:8095/enhance'` (или `-F video_path=/path/to.mp4`). Видео-сервису нужны `torch`/`diffusers` в том окружении, из которого запускается прокси — установка в `video_server_install.txt` (для `/enhance` они не нужны — только ffmpeg и Vulkan-инструменты из `enhance.sh`).

Тестов, CI, линтеров и сборочных конфигов нет.

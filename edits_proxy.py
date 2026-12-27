#!/usr/bin/env python3
"""Прокси для endpoint /v1/images/edits + локальный сервис image-to-video.

Скрипт совмещает две роли на одном порту (8095):

1. Прокси endpoint /v1/images/edits в Strata upstream: сохраняет
   метаданные изображений (пути к файлам, флаг, strength) в
   /tmp/strata_edit_meta.json, которые потом используются вторым
   скриптом (sd-cli-wrapper.py) при запуске sd-cli.
   Поддерживает несколько изображений: в JSON — список в поле `image`,
   в multipart — повторные поля `image` (-F image=@a.png -F image=@b.png).

   Входные изображения кладутся в постоянный staging-каталог
   (/tmp/strata_edits_staging/<uuid>/) и НЕ удаляются после ответа:
   Strata может обрабатывать задачи асинхронно, и sd-cli-wrapper
   запускается уже после ответа прокси. Метафайл и потреблённые
   изображения удаляет sd-cli-wrapper; протухшие staging-каталоги
   чистятся по TTL при старте прокси.

2. Сервис преобразования изображения в видео (бывший video_server.py):
   POST /animate (Wan-AI/Wan2.2-TI2V-5B), POST /enhance (улучшение
   готового видео через enhance.sh), POST /unload, GET /health.
   torch/diffusers импортируются по требованию, поэтому прокси edits
   работает без установленных видео-зависимостей (см.
   video_server_install.txt). Эндпоинты /animate, /enhance, /unload,
   /health должны быть зарегистрированы до catch-all reverse-proxy
   внизу, иначе их перехватит прокси к Strata.
"""
import asyncio
import base64
import gc
import io
import json
import math
import os
import shutil
import subprocess
import threading
import time
import uuid
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
import httpx
import uvicorn

# Настраиваем аллокатор PyTorch до импорта torch (torch импортируется
# по требованию, при первом запросе /animate), чтобы избежать фрагментации.
os.environ["PYTORCH_ALLOC_CONF"] = "expandable_segments:True"

STRATA_UPSTREAM = "http://127.0.0.1:8080"
EDIT_META_PATH = "/tmp/strata_edit_meta.json"
STAGING_DIR = "/tmp/strata_edits_staging"
STAGING_TTL_SECONDS = 3600
PROXY_HOST = "0.0.0.0"
PROXY_PORT = 8095

# Если для Qwen-Image-2.1-Turbo в вашем sd-cli использовался "-i" или "--init-img" вместо "-r", поменяйте здесь:
DEFAULT_IMG_FLAG = "-r"

# Видео-сервис: преобразование изображения в видео
VIDEO_MODEL_ID = "Wan-AI/Wan2.2-TI2V-5B-Diffusers"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(BASE_DIR, "outputs")
ENHANCE_SCRIPT = os.path.join(BASE_DIR, "enhance.sh")
VIDEO_FILE_TTL_SECONDS = 24 * 3600  # Хранить файлы в outputs/ не дольше 24 часов

app = FastAPI(title="Strata edits proxy + Wan I2V")
edit_lock = asyncio.Lock()
video_pipe = None  # WanImageToVideoPipeline, загружается по требованию
gpu_lock = threading.Lock()


def decode_base64_image(data_str: str) -> bytes:
    if "," in data_str:
        data_str = data_str.split(",", 1)[1]
    return base64.b64decode(data_str)


def cleanup_stale_staging() -> None:
    """Удаляет staging-каталоги старше STAGING_TTL (мета не была потреблена)."""
    now = time.time()
    try:
        entries = os.listdir(STAGING_DIR)
    except OSError:
        return
    for name in entries:
        path = os.path.join(STAGING_DIR, name)
        try:
            if now - os.path.getmtime(path) > STAGING_TTL_SECONDS:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


def parse_json_params(body: dict) -> dict:
    prompt = body.get("prompt", "")
    model = body.get("model", "qwen-image-2.1-turbo")
    n = body.get("n", 1)
    size = body.get("size", "512x512")
    response_format = body.get("response_format", "b64_json")
    strength = body.get("strength")
    seed = body.get("seed")
    image_field = body.get("image")

    if isinstance(image_field, list):
        if not image_field:
            raise HTTPException(status_code=400, detail="Empty 'image' list")
        image_bytes_list = [decode_base64_image(item) for item in image_field]
    elif isinstance(image_field, str) and image_field:
        image_bytes_list = [decode_base64_image(image_field)]
    else:
        raise HTTPException(status_code=400, detail="Missing 'image' field")

    return {
        "prompt": prompt,
        "model": model,
        "n": n,
        "size": size,
        "response_format": response_format,
        "strength": strength,
        "seed": seed,
        "image_bytes_list": image_bytes_list,
    }


async def parse_form_params(form) -> dict:
    prompt = form.get("prompt", "")
    model = form.get("model", "qwen-image-2.1-turbo")
    n = int(form.get("n", 1))
    size = form.get("size", "512x512")
    response_format = form.get("response_format", "b64_json")
    strength = form.get("strength")
    seed = form.get("seed")
    if seed is not None:
        try:
            seed = int(seed)
        except (TypeError, ValueError):
            pass
    uploads = form.getlist("image")
    if not uploads:
        raise HTTPException(status_code=400, detail="Missing 'image' file in form")
    image_bytes_list = [await upload.read() for upload in uploads]

    return {
        "prompt": prompt,
        "model": model,
        "n": n,
        "size": size,
        "response_format": response_format,
        "strength": strength,
        "seed": seed,
        "image_bytes_list": image_bytes_list,
    }


cleanup_stale_staging()


@app.post("/v1/images/edits")
async def image_edits(request: Request):
    content_type = request.headers.get("content-type", "")

    if "application/json" in content_type:
        params = parse_json_params(await request.json())
    else:
        # Fallback: клиент мог прислать JSON без заголовка Content-Type.
        raw_body = await request.body()
        params = None
        if raw_body.lstrip()[:1] == b"{":
            try:
                params = parse_json_params(json.loads(raw_body))
            except (json.JSONDecodeError, UnicodeDecodeError):
                params = None
        if params is None:
            form = await request.form()
            params = await parse_form_params(form)

    prompt = params["prompt"]
    model = params["model"]
    n = params["n"]
    size = params["size"]
    response_format = params["response_format"]
    strength = params["strength"]
    seed = params["seed"]
    image_bytes_list = params["image_bytes_list"]

    headers = {"Content-Type": "application/json"}
    auth = request.headers.get("authorization")
    if auth:
        headers["Authorization"] = auth

    gen_payload = {
        "model": model,
        "prompt": prompt,
        "n": n,
        "size": size,
        "response_format": response_format,
    }
    if seed is not None:
        gen_payload["seed"] = seed

    async with edit_lock:
        # Постоянный staging-каталог: НЕ удаляем сразу после ответа,
        # т.к. Strata может запустить sd-cli-wrapper уже после ответа upstream.
        staging_dir = os.path.join(STAGING_DIR, uuid.uuid4().hex)
        os.makedirs(staging_dir, exist_ok=True)
        img_paths = []
        for i, image_bytes in enumerate(image_bytes_list):
            img_path = os.path.join(staging_dir, f"input_{i}.png")
            with open(img_path, "wb") as f:
                f.write(image_bytes)
            img_paths.append(img_path)

        meta = {
            "image_paths": img_paths,
            "image_path": img_paths[0],  # для обратной совместимости
            "img_flag": DEFAULT_IMG_FLAG,
            "strength": strength,
        }
        with open(EDIT_META_PATH, "w", encoding="utf-8") as f:
            json.dump(meta, f)

        # Метафайл и изображения удаляет sd-cli-wrapper после потребления;
        # недобравшиеся staging-каталоги чистятся по TTL при следующем старте.
        async with httpx.AsyncClient(timeout=900.0) as client:
            resp = await client.post(
                f"{STRATA_UPSTREAM}/v1/images/generations",
                json=gen_payload,
                headers=headers,
            )
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
        )


# ---------------------------------------------------------------------------
# Видео-сервис: преобразование изображения в видео (Wan 2.2 I2V) и
# улучшение качества готового видео (RealESRGAN + RIFE через enhance.sh).
# Эндпоинты зарегистрированы до catch-all reverse-proxy ниже, поэтому
# их перехватывает локальный обработчик, а не прокси к Strata.
# ---------------------------------------------------------------------------

def cleanup_old_outputs() -> None:
    now = time.time()
    try:
        entries = os.listdir(OUTPUT_DIR)
    except OSError:
        return
    for name in entries:
        path = os.path.join(OUTPUT_DIR, name)
        try:
            if os.path.isfile(path) and (now - os.path.getmtime(path)) > VIDEO_FILE_TTL_SECONDS:
                os.remove(path)
        except OSError:
            pass


def get_video_pipeline():
    """Загружает Wan-пайплайн по требованию; torch/diffusers импортируются при первом вызове."""
    global video_pipe
    if video_pipe is None:
        import torch
        from diffusers import WanImageToVideoPipeline

        loaded = WanImageToVideoPipeline.from_pretrained(
            VIDEO_MODEL_ID,
            torch_dtype=torch.bfloat16,
        )
        # Послойный оффлоад держит пиковое потребление VRAM в пределах 3-4 ГБ
        loaded.enable_sequential_cpu_offload()
        loaded.vae.enable_tiling()
        loaded.vae.enable_slicing()
        video_pipe = loaded
    return video_pipe


def round_to_16(val: int) -> int:
    return max(16, (val // 16) * 16)


# Бюджет пикселей при автоматическом выборе размера для /animate
# (равен площади дефолтных 832x480, чтобы не превысить VRAM).
VIDEO_PIXEL_BUDGET = 832 * 480


def compute_animate_size(
    src_w: int, src_h: int, width: Optional[int], height: Optional[int]
) -> tuple[int, int]:
    """Размер видео для /animate с сохранением пропорций исходного изображения.

    - Ни width, ни height не переданы: размер подбирается по пропорциям
      картинки в пределах бюджета пикселей (VIDEO_PIXEL_BUDGET); стороны
      кратны 16 (требование VAE Wan).
    - Передана хотя бы одна сторона: она используется как есть (округляется
      до кратного 16), вторая выводится из пропорций картинки.
    """
    if width is None and height is None:
        scale = math.sqrt(VIDEO_PIXEL_BUDGET / (src_w * src_h))
        return (
            max(16, round(src_w * scale / 16) * 16),
            max(16, round(src_h * scale / 16) * 16),
        )
    if width is None:
        width = round(height * src_w / src_h)
    if height is None:
        height = round(width * src_h / src_w)
    return round_to_16(width), round_to_16(height)


def center_crop_to_aspect(img, target_w: int, target_h: int):
    """Центральная обрезка изображения под целевые пропорции, чтобы ресайз
    не растягивал содержимое."""
    src_w, src_h = img.size
    src_ratio = src_w / src_h
    target_ratio = target_w / target_h
    if abs(src_ratio - target_ratio) < 1e-3:
        return img
    if src_ratio > target_ratio:
        new_w = round(src_h * target_ratio)
        left = (src_w - new_w) // 2
        return img.crop((left, 0, left + new_w, src_h))
    new_h = round(src_w / target_ratio)
    top = (src_h - new_h) // 2
    return img.crop((0, top, src_w, top + new_h))


@app.post("/animate")
def animate_image(
    enhance: bool = False,
    image: Optional[UploadFile] = File(None),
    image_path: Optional[str] = Form(None),
    prompt: str = Form("Smooth natural motion, cinematic lighting, high detail"),
    negative_prompt: str = Form("blurry, distorted, morphing, low quality, artifacts, static"),
    width: Optional[int] = Form(None),
    height: Optional[int] = Form(None),
    num_frames: int = Form(49),
    steps: int = Form(25),
    guidance_scale: float = Form(5.0),
    fps: int = Form(16),
    seed: int = Form(-1),
):
    # Синхронный endpoint: FastAPI выполняет его в thread pool, поэтому
    # долгий GPU-инференс не блокирует event loop (Proxy к Strata работает).
    if image is None and not image_path:
        raise HTTPException(status_code=400, detail="Передайте файл image или путь image_path")

    if enhance and not os.path.isfile(ENHANCE_SCRIPT):
        raise HTTPException(status_code=500, detail=f"Скрипт постобработки не найден: {ENHANCE_SCRIPT}")

    try:
        import torch
        from diffusers.utils import export_to_video, load_image
        from PIL import Image
    except ImportError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Зависимости видео-сервиса не установлены ({exc}). См. video_server_install.txt",
        )

    os.makedirs(OUTPUT_DIR, exist_ok=True)

    if image is not None:
        raw_bytes = image.file.read()
        pil_img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    else:
        if not os.path.exists(image_path):
            raise HTTPException(status_code=404, detail=f"Файл не найден: {image_path}")
        pil_img = load_image(image_path).convert("RGB")

    # Сохраняем пропорции картинки: размер выбирается по пропорциям
    # изображения (если width/height не заданы) либо картинка центрально
    # обрезается под заданные пропорции — содержимое не растягивается.
    w, h = compute_animate_size(pil_img.width, pil_img.height, width, height)
    pil_img = center_crop_to_aspect(pil_img, w, h)
    pil_img = pil_img.resize((w, h), Image.Resampling.LANCZOS)

    if not gpu_lock.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="GPU занят текущей генерацией видео")

    try:
        cleanup_old_outputs()
        torch.cuda.empty_cache()
        model = get_video_pipeline()
        generator = None
        if seed >= 0:
            generator = torch.Generator(device="cpu").manual_seed(seed)

        with torch.inference_mode():
            frames = model(
                image=pil_img,
                prompt=prompt,
                negative_prompt=negative_prompt,
                height=h,
                width=w,
                num_frames=num_frames,
                num_inference_steps=steps,
                guidance_scale=guidance_scale,
                generator=generator,
            ).frames[0]

        file_id = uuid.uuid4().hex
        raw_name = f"{file_id}.mp4"
        raw_path = os.path.join(OUTPUT_DIR, raw_name)
        export_to_video(frames, raw_path, fps=fps)

        # Освобождаем кэш CUDA перед запуском Vulkan (RealESRGAN + RIFE)
        gc.collect()
        torch.cuda.empty_cache()

        if enhance:
            final_name = f"{file_id}_hd32fps.mp4"
            final_path = os.path.join(OUTPUT_DIR, final_name)
            try:
                subprocess.run(
                    ["bash", ENHANCE_SCRIPT, raw_path, final_path],
                    check=True,
                    capture_output=True,
                    text=True,
                )
            except subprocess.CalledProcessError as e:
                raise HTTPException(
                    status_code=500,
                    detail=f"Ошибка enhance.sh: {e.stderr or e.stdout}",
                )
            finally:
                # Удаляем исходный неулучшенный дубликат
                if os.path.exists(raw_path):
                    os.remove(raw_path)

            return FileResponse(final_path, media_type="video/mp4", filename=final_name)

        return FileResponse(raw_path, media_type="video/mp4", filename=raw_name)

    except HTTPException:
        raise
    except Exception as exc:
        gc.collect()
        torch.cuda.empty_cache()
        raise HTTPException(status_code=500, detail=str(exc))
    finally:
        gpu_lock.release()


@app.post("/enhance")
def enhance_video(
    video: Optional[UploadFile] = File(None),
    video_path: Optional[str] = Form(None),
):
    """Улучшение качества готового видео (RealESRGAN 4x + RIFE v4.6 → 32 fps).

    Тот же конвейер постобработки, что и /animate?enhance=true, но без
    генерации: принимает уже готовое видео (файлом или путём). torch не
    нужен — работают только ffmpeg и ncnn-vulkan из enhance.sh.
    """
    if video is None and not video_path:
        raise HTTPException(status_code=400, detail="Передайте файл video или путь video_path")

    if not os.path.isfile(ENHANCE_SCRIPT):
        raise HTTPException(status_code=500, detail=f"Скрипт постобработки не найден: {ENHANCE_SCRIPT}")

    os.makedirs(OUTPUT_DIR, exist_ok=True)

    if video is not None:
        file_id = uuid.uuid4().hex
        raw_path = os.path.join(OUTPUT_DIR, f"{file_id}.mp4")
        with open(raw_path, "wb") as f:
            f.write(video.file.read())
    else:
        if not os.path.exists(video_path):
            raise HTTPException(status_code=404, detail=f"Файл не найден: {video_path}")
        file_id = uuid.uuid4().hex
        raw_path = video_path

    #gpu_lock сериализует обработку: enhance.sh грузит Vulkan-GPU, поэтому
    #одновременно с генерацией Wan-видео её не запускаем.
    if not gpu_lock.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="GPU занят другой обработкой видео")

    try:
        cleanup_old_outputs()
        final_name = f"{file_id}_hd32fps.mp4"
        final_path = os.path.join(OUTPUT_DIR, final_name)
        try:
            subprocess.run(
                ["bash", ENHANCE_SCRIPT, raw_path, final_path],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as e:
            raise HTTPException(
                status_code=500,
                detail=f"Ошибка enhance.sh: {e.stderr or e.stdout}",
            )
        finally:
            # Удаляем загруженный исходник (как в /animate?enhance=true);
            # файлы по video_path не трогаем — это вход пользователя.
            if video is not None and os.path.exists(raw_path):
                os.remove(raw_path)

        return FileResponse(final_path, media_type="video/mp4", filename=final_name)
    finally:
        gpu_lock.release()


@app.post("/unload")
def unload_video_model():
    global video_pipe
    with gpu_lock:
        if video_pipe is not None:
            import torch

            del video_pipe
            video_pipe = None
            gc.collect()
            torch.cuda.empty_cache()
    return JSONResponse({"status": "unloaded"})


@app.get("/health")
def health():
    return {
        "status": "ok",
        "model_loaded": video_pipe is not None,
        "busy": gpu_lock.locked(),
        "enhance_available": os.path.isfile(ENHANCE_SCRIPT),
    }


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"])
async def reverse_proxy(path: str, request: Request):
    url = f"{STRATA_UPSTREAM}/{path}"
    headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in ("host", "content-length")
    }
    body = await request.body()

    client = httpx.AsyncClient(timeout=900.0)
    req = client.build_request(
        method=request.method,
        url=url,
        params=request.query_params,
        content=body,
        headers=headers,
    )
    resp = await client.send(req, stream=True)

    resp_headers = {
        k: v for k, v in resp.headers.items()
        if k.lower() not in ("transfer-encoding", "content-encoding", "content-length")
    }

    async def stream_generator():
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(
        stream_generator(),
        status_code=resp.status_code,
        headers=resp_headers,
    )


if __name__ == "__main__":
    uvicorn.run(app, host=PROXY_HOST, port=PROXY_PORT)

import os

# Настраиваем аллокатор PyTorch до импорта torch, чтобы избежать фрагментации
os.environ["PYTORCH_ALLOC_CONF"] = "expandable_segments:True"

import gc
import io
import subprocess
import threading
import time
import uuid
from typing import Optional

import torch
import uvicorn
from diffusers import WanImageToVideoPipeline
from diffusers.utils import export_to_video, load_image
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image

MODEL_ID = "Wan-AI/Wan2.2-TI2V-5B-Diffusers"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(BASE_DIR, "outputs")
ENHANCE_SCRIPT = os.path.join(BASE_DIR, "enhance.sh")
FILE_TTL_SECONDS = 24 * 3600  # Хранить файлы в outputs/ не дольше 24 часов
os.makedirs(OUTPUT_DIR, exist_ok=True)

app = FastAPI(title="Local Wan 2.2 I2V Server")

pipe: Optional[WanImageToVideoPipeline] = None
gpu_lock = threading.Lock()


def cleanup_old_outputs() -> None:
    now = time.time()
    for name in os.listdir(OUTPUT_DIR):
        path = os.path.join(OUTPUT_DIR, name)
        try:
            if os.path.isfile(path) and (now - os.path.getmtime(path)) > FILE_TTL_SECONDS:
                os.remove(path)
        except OSError:
            pass


def get_pipeline() -> WanImageToVideoPipeline:
    global pipe
    if pipe is None:
        loaded = WanImageToVideoPipeline.from_pretrained(
            MODEL_ID,
            torch_dtype=torch.bfloat16,
        )
        # Послойный оффлоад держит пиковое потребление VRAM в пределах 3-4 ГБ
        loaded.enable_sequential_cpu_offload()
        loaded.vae.enable_tiling()
        loaded.vae.enable_slicing()
        pipe = loaded
    return pipe


def round_to_16(val: int) -> int:
    return max(16, (val // 16) * 16)


@app.post("/animate")
def animate_image(
    enhance: bool = False,
    image: Optional[UploadFile] = File(None),
    image_path: Optional[str] = Form(None),
    prompt: str = Form("Smooth natural motion, cinematic lighting, high detail"),
    negative_prompt: str = Form("blurry, distorted, morphing, low quality, artifacts, static"),
    width: int = Form(832),
    height: int = Form(480),
    num_frames: int = Form(49),
    steps: int = Form(25),
    guidance_scale: float = Form(5.0),
    fps: int = Form(16),
    seed: int = Form(-1),
):
    if image is None and not image_path:
        raise HTTPException(status_code=400, detail="Передайте файл image или путь image_path")

    if enhance and not os.path.isfile(ENHANCE_SCRIPT):
        raise HTTPException(status_code=500, detail=f"Скрипт постобработки не найден: {ENHANCE_SCRIPT}")

    if image is not None:
        raw_bytes = image.file.read()
        pil_img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    else:
        if not os.path.exists(image_path):
            raise HTTPException(status_code=404, detail=f"Файл не найден: {image_path}")
        pil_img = load_image(image_path).convert("RGB")

    w = round_to_16(width)
    h = round_to_16(height)
    pil_img = pil_img.resize((w, h), Image.Resampling.LANCZOS)

    if not gpu_lock.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="GPU занят текущей генерацией видео")

    try:
        cleanup_old_outputs()
        torch.cuda.empty_cache()
        model = get_pipeline()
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


@app.post("/unload")
def unload_model():
    global pipe
    with gpu_lock:
        if pipe is not None:
            del pipe
            pipe = None
            gc.collect()
            torch.cuda.empty_cache()
    return JSONResponse({"status": "unloaded"})


@app.get("/health")
def health():
    return {
        "status": "ok",
        "model_loaded": pipe is not None,
        "busy": gpu_lock.locked(),
        "enhance_available": os.path.isfile(ENHANCE_SCRIPT),
    }


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8096)

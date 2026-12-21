#!/usr/bin/env python3
"""Прокси для endpoint /v1/images/edits с сохранением метаданных на диск.

Скрипт служит для проксирования endpoint /v1/images/edits в Strata
upstream: сохраняет метаданные изображений (пути к файлам, флаг,
strength) в /tmp/strata_edit_meta.json, которые потом используются
вторым скриптом (sd-cli-wrapper.py) при запуске sd-cli.
Поддерживает несколько изображений: в JSON — список в поле `image`,
в multipart — повторные поля `image` (-F image=@a.png -F image=@b.png).
"""
import asyncio
import base64
import json
import os
import tempfile
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import Response, StreamingResponse
import httpx
import uvicorn

STRATA_UPSTREAM = "http://127.0.0.1:8080"
EDIT_META_PATH = "/tmp/strata_edit_meta.json"
PROXY_HOST = "0.0.0.0"
PROXY_PORT = 8095

# Если для Qwen-Image-2.1-Turbo в вашем sd-cli использовался "-i" или "--init-img" вместо "-r", поменяйте здесь:
DEFAULT_IMG_FLAG = "-r"

app = FastAPI()
edit_lock = asyncio.Lock()


def decode_base64_image(data_str: str) -> bytes:
    if "," in data_str:
        data_str = data_str.split(",", 1)[1]
    return base64.b64decode(data_str)


@app.post("/v1/images/edits")
async def image_edits(request: Request):
    content_type = request.headers.get("content-type", "")

    if "application/json" in content_type:
        body = await request.json()
        prompt = body.get("prompt", "")
        model = body.get("model", "qwen-image-2.1-turbo")
        n = body.get("n", 1)
        size = body.get("size", "512x512")
        response_format = body.get("response_format", "b64_json")
        strength = body.get("strength")
        image_field = body.get("image")

        if isinstance(image_field, list):
            if not image_field:
                raise HTTPException(status_code=400, detail="Empty 'image' list")
            image_bytes_list = [decode_base64_image(item) for item in image_field]
        elif isinstance(image_field, str) and image_field:
            image_bytes_list = [decode_base64_image(image_field)]
        else:
            raise HTTPException(status_code=400, detail="Missing 'image' field")
    else:
        form = await request.form()
        prompt = form.get("prompt", "")
        model = form.get("model", "qwen-image-2.1-turbo")
        n = int(form.get("n", 1))
        size = form.get("size", "512x512")
        response_format = form.get("response_format", "b64_json")
        strength = form.get("strength")
        uploads = form.getlist("image")
        if not uploads:
            raise HTTPException(status_code=400, detail="Missing 'image' file in form")
        image_bytes_list = [await upload.read() for upload in uploads]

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

    async with edit_lock:
        with tempfile.TemporaryDirectory(prefix="strata_edit_") as tmpdir:
            img_paths = []
            for i, image_bytes in enumerate(image_bytes_list):
                img_path = os.path.join(tmpdir, f"input_{i}.png")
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

            try:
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
            finally:
                if os.path.exists(EDIT_META_PATH):
                    try:
                        os.remove(EDIT_META_PATH)
                    except OSError:
                        pass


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

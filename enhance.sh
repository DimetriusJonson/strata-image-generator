#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 ]]; then
    echo "Использование: $0 <входное_видео.mp4> [выходное_видео.mp4]"
    exit 1
fi

INPUT_VIDEO="$1"
DEFAULT_OUT="${INPUT_VIDEO%.*}_hd32fps.mp4"
OUTPUT_VIDEO="${2:-$DEFAULT_OUT}"

TOOLS_DIR="$HOME/wan-i2v/tools"
REALESRGAN_BIN="$TOOLS_DIR/realesrgan/realsr-ncnn-vulkan"
RIFE_BIN="$TOOLS_DIR/rife/rife-ncnn-vulkan"

if [[ ! -f "$INPUT_VIDEO" ]]; then
    echo "Ошибка: файл '$INPUT_VIDEO' не найден."
    exit 1
fi

# Создаём временную рабочую директорию и удаляем её при выходе
TMP_DIR=$(mktemp -d /tmp/wan_enhance_XXXXXX)
trap 'rm -rf "$TMP_DIR"' EXIT

mkdir -p "$TMP_DIR/01_raw" "$TMP_DIR/02_upscaled" "$TMP_DIR/03_interpolated"

echo "[1/4] Извлечение кадров из $INPUT_VIDEO..."
ffmpeg -loglevel error -i "$INPUT_VIDEO" "$TMP_DIR/01_raw/frame_%06d.png"

echo "[2/4] Апскейл x2 (RealESRGAN)..."
# Модели: realesr-animevideov3 (быстрая, хорошо чистит шум) или realesrgan-x4plus (максимум деталей)
"$REALESRGAN_BIN" \
    -i "$TMP_DIR/01_raw" \
    -o "$TMP_DIR/02_upscaled" \
    -n realesr-animevideov3 \
    -s 2 \
    -f png

echo "[3/4] Интерполяция кадров x2 (RIFE v4.6)..."
"$RIFE_BIN" \
    -i "$TMP_DIR/02_upscaled" \
    -o "$TMP_DIR/03_interpolated" \
    -m rife-v4.6

echo "[4/4] Сборка финального видео (32 fps)..."
ffmpeg -loglevel error -y \
    -framerate 32 \
    -i "$TMP_DIR/03_interpolated/%08d.png" \
    -c:v libx264 -pix_fmt yuv420p -crf 17 -preset slow \
    "$OUTPUT_VIDEO"

echo "Готово! Результат сохранён в: $OUTPUT_VIDEO"

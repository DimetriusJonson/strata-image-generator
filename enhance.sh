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
REALSR_DIR="$TOOLS_DIR/realesrgan"
REALSR_BIN="$REALSR_DIR/realsr-ncnn-vulkan"
RIFE_DIR="$TOOLS_DIR/rife"
RIFE_BIN="$RIFE_DIR/rife-ncnn-vulkan"

if [[ ! -f "$INPUT_VIDEO" ]]; then
    echo "Ошибка: файл '$INPUT_VIDEO' не найден."
    exit 1
fi

TMP_DIR=$(mktemp -d /tmp/wan_enhance_XXXXXX)
trap 'rm -rf "$TMP_DIR"' EXIT

mkdir -p "$TMP_DIR/01_raw" "$TMP_DIR/02_upscaled" "$TMP_DIR/03_interpolated"

echo "[1/4] Извлечение кадров из $INPUT_VIDEO..."
ffmpeg -loglevel error -i "$INPUT_VIDEO" "$TMP_DIR/01_raw/frame_%06d.png"

echo "[2/4] Апскейл (realsr-ncnn-vulkan)..."
# realsr-ncnn-vulkan использует -m с путём к папке модели и масштабирует в 4x
"$REALSR_BIN" \
    -i "$TMP_DIR/01_raw" \
    -o "$TMP_DIR/02_upscaled" \
    -m "$REALSR_DIR/models-DF2K_JPEG" \
    -s 4 \
    -f png

echo "[3/4] Интерполяция кадров x2 (RIFE v4.6)..."
"$RIFE_BIN" \
    -i "$TMP_DIR/02_upscaled" \
    -o "$TMP_DIR/03_interpolated" \
    -m "$RIFE_DIR/rife-v4.6"

echo "[4/4] Сборка финального видео (1664x960, 32 fps)..."
# Сжимаем 4x (3328x1920) в аккуратные 2x (1664x960) через lanczos для максимальной чёткости
ffmpeg -loglevel error -y \
    -framerate 32 \
    -i "$TMP_DIR/03_interpolated/%08d.png" \
    -vf "scale=iw/2:ih/2:flags=lanczos" \
    -c:v libx264 -pix_fmt yuv420p -crf 17 -preset slow \
    "$OUTPUT_VIDEO"

echo "Готово! Результат сохранён в: $OUTPUT_VIDEO"

#!/usr/bin/env bash
set -euo pipefail

SERVER_URL="http://shzai:8096"

# Проверка аргументов
if [[ $# -lt 1 ]]; then
    echo "Использование: $0 <путь_к_картинке> [промпт] [выходной_файл.mp4]"
    echo "Пример:        $0 input.png \"Gentle wind, cinematic camera\" output.mp4"
    exit 1
fi

IMAGE_PATH="$1"
PROMPT="${2:-Smooth natural motion, cinematic lighting, high detail}"
# Если имя выходного файла не передано — берём имя картинки с расширением .mp4
DEFAULT_OUT="$(basename "${IMAGE_PATH%.*}").mp4"
OUTPUT_PATH="${3:-$DEFAULT_OUT}"

if [[ ! -f "$IMAGE_PATH" ]]; then
    echo "Ошибка: файл '$IMAGE_PATH' не найден."
    exit 1
fi

echo "Отправка '$IMAGE_PATH' на $SERVER_URL/animate ..."

HTTP_CODE=$(curl -s -S -w "%{http_code}" -X POST "$SERVER_URL/animate" \
    -F "image=@${IMAGE_PATH}" \
    -F "prompt=${PROMPT}" \
    -F "width=832" \
    -F "height=480" \
    -F "num_frames=49" \
    -F "steps=25" \
    -F "fps=16" \
    -o "$OUTPUT_PATH")

if [[ "$HTTP_CODE" -ne 200 ]]; then
    echo "Ошибка сервера (HTTP $HTTP_CODE):"
    cat "$OUTPUT_PATH" 2>/dev/null || true
    echo ""
    rm -f "$OUTPUT_PATH"
    exit 1
fi

echo "Готово! Видео сохранено в: $OUTPUT_PATH"

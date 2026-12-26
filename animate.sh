#!/usr/bin/env bash
set -euo pipefail

SERVER_URL="http://shzai:8096"
ENHANCE="false"
POSITIONAL=()

# Разбор флагов и позиционных аргументов
while [[ $# -gt 0 ]]; do
    case "$1" in
        --enhance|-e)
            ENHANCE="true"
            shift
            ;;
        -h|--help)
            echo "Использование: $0 [--enhance] <путь_к_картинке> [промпт] [выходной_файл.mp4]"
            echo "Пример:        $0 --enhance input.png \"Gentle wind, cinematic camera\" output.mp4"
            exit 0
            ;;
        *)
            POSITIONAL+=("$1")
            shift
            ;;
    esac
done

if [[ ${#POSITIONAL[@]} -lt 1 ]]; then
    echo "Ошибка: не указан путь к картинке."
    echo "Запустите '$0 --help' для справки."
    exit 1
fi

IMAGE_PATH="${POSITIONAL[0]}"
PROMPT="${POSITIONAL[1]:-Smooth natural motion, cinematic lighting, high detail}"

# Формируем имя выходного файла по умолчанию в зависимости от режима
BASE_NAME="$(basename "${IMAGE_PATH%.*}")"
if [[ "$ENHANCE" == "true" ]]; then
    DEFAULT_OUT="${BASE_NAME}_hd32fps.mp4"
else
    DEFAULT_OUT="${BASE_NAME}.mp4"
fi
OUTPUT_PATH="${POSITIONAL[2]:-$DEFAULT_OUT}"

if [[ ! -f "$IMAGE_PATH" ]]; then
    echo "Ошибка: файл '$IMAGE_PATH' не найден."
    exit 1
fi

echo "Отправка '$IMAGE_PATH' на $SERVER_URL/animate?enhance=$ENHANCE ..."

HTTP_CODE=$(curl -s -S -w "%{http_code}" -X POST "$SERVER_URL/animate?enhance=$ENHANCE" \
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

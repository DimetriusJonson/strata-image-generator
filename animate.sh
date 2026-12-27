#!/usr/bin/env bash

# ПРИМЕР вызова с промтом для 
# 1) Застенчивая или легкая ухмылка:
# animate.sh /mnt/d/photo.jpg --negative-prompt "distorted face, deformed teeth, creepy smile, morphing, unnatural expression, blurry, static, frozen face, low quality" "A subtle, shy smile slowly spreads across the person's face, lips curving upward softly, natural blinking."
# 2) Широкая, радостная улыбка:
# animate.sh /mnt/d/photo.jpg --negative-prompt "distorted face, deformed teeth, creepy smile, morphing, unnatural expression, blurry, static, frozen face, low quality" "The character's expression transitions from neutral to a broad, joyful smile, showing teeth, looking at the camera, realistic skin texture."
# 3) Мягкая, естественная улыбка:
# animate.sh /mnt/d/photo.jpg --negative-prompt "distorted face, deformed teeth, creepy smile, morphing, unnatural expression, blurry, static, frozen face, low quality" "The person slowly breaks into a warm, gentle smile, eyes crinkling slightly, natural facial movement, subtle head motion."

set -euo pipefail

SERVER_URL="http://shzai:8095"
ENHANCE="false"
NEGATIVE_PROMPT=""
POSITIONAL=()

# Разбор флагов и позиционных аргументов
while [[ $# -gt 0 ]]; do
    case "$1" in
        --enhance|-e)
            ENHANCE="true"
            shift
            ;;
        --negative-prompt|-np)
            if [[ $# -lt 2 || -z "${2:-}" ]]; then
                echo "Ошибка: после --negative-prompt укажите текст."
                exit 1
            fi
            NEGATIVE_PROMPT="$2"
            shift 2
            ;;
        -h|--help)
            echo "Использование: $0 [--enhance] [--negative-prompt TEXT] <путь_к_картинке> [промпт] [выходной_файл.mp4]"
            echo "Пример:        $0 --enhance --negative-prompt 'text, watermark' input.png \"Gentle wind\" output.mp4"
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

CURL_ARGS=(
    -s -S -w "%{http_code}" -X POST "$SERVER_URL/animate?enhance=$ENHANCE"
    -F "image=@${IMAGE_PATH}"
    -F "prompt=${PROMPT}"
    -F "num_frames=49"
    -F "steps=25"
    -F "fps=16"
    -o "$OUTPUT_PATH"
)
if [[ -n "$NEGATIVE_PROMPT" ]]; then
    CURL_ARGS+=(-F "negative_prompt=${NEGATIVE_PROMPT}")
fi

HTTP_CODE=$(curl "${CURL_ARGS[@]}")

if [[ "$HTTP_CODE" -ne 200 ]]; then
    echo "Ошибка сервера (HTTP $HTTP_CODE):"
    cat "$OUTPUT_PATH" 2>/dev/null || true
    echo ""
    rm -f "$OUTPUT_PATH"
    exit 1
fi

echo "Готово! Видео сохранено в: $OUTPUT_PATH"

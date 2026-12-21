#!/usr/bin/env python3
"""Обертка над утилитой sd-cli для передачи входных изображений.

Скрипт используется как обертка: когда приходит задача генерации
изображения, Strata-движок вызывает этот скрипт вместо настоящего
sd-cli. Обертка подхватывает метаданные изображений из
/tmp/strata_edit_meta.json (пути к файлам, флаг, strength), добавляет
их к аргументам (-r first.png -r second.png) и запускает реальный
sd-cli. Метафайл удаляет при чтении, а потреблённые изображения и их
staging-каталог — после завершения sd-cli.
"""
import os
import sys
import json
import logging
import subprocess

REAL_SD_CLI = "/home/shtirliz/Strata/terminal/engine-image/sd-cli"
EDIT_META_PATH = "/tmp/strata_edit_meta.json"
LOG_PATH = "/tmp/sd-cli-wrapper.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(sys.stderr),
    ],
)
log = logging.getLogger("sd-cli-wrapper")


def main():
    args = sys.argv[1:]
    consumed_paths = []

    if os.path.exists(EDIT_META_PATH):
        log.info("Найден метафайл: %s", EDIT_META_PATH)
        try:
            with open(EDIT_META_PATH, "r", encoding="utf-8") as f:
                meta = json.load(f)
        finally:
            try:
                os.remove(EDIT_META_PATH)
            except OSError:
                pass

        # Новый формат: image_paths — список изображений.
        # Старый формат: image_path — одно изображение (fallback).
        img_paths = meta.get("image_paths")
        if not img_paths:
            img_path = meta.get("image_path")
            img_paths = [img_path] if img_path else []
        # Для Qwen-Image-2.1 / sd.cpp укажите флаг, который вы использовали в server.py
        # Обычно это "-r" (reference image для Qwen-Image-Edit) или "-i" / "--init-img"
        img_flag = meta.get("img_flag", "-r")

        missing_paths = [p for p in img_paths if p and not os.path.exists(p)]
        if missing_paths:
            log.warning("Пути к изображениям не существуют (удалены до вызова?): %s",
                        missing_paths)

        existing_paths = [p for p in img_paths if p and os.path.exists(p)]
        if existing_paths:
            consumed_paths = list(existing_paths)
            log.info("Изображения: flag=%s paths=%s strength=%s",
                     img_flag, existing_paths, meta.get("strength"))
            for img_path in existing_paths:
                args.extend([img_flag, img_path])

            strength = meta.get("strength")
            if strength is not None and img_flag in ("-i", "--init-img"):
                args.extend(["--strength", str(strength)])

    env = os.environ.copy()
    ld_path = env.get("LD_LIBRARY_PATH", "")
    extra_libs = "/usr/lib64:/usr/lib"
    env["LD_LIBRARY_PATH"] = f"{extra_libs}:{ld_path}" if ld_path else extra_libs

    cmd = [REAL_SD_CLI, *args]
    log.info("Запуск: %s", " ".join(cmd))
    log.debug("LD_LIBRARY_PATH=%s", env["LD_LIBRARY_PATH"])

    proc = subprocess.run(cmd, env=env)
    log.info("Завершение: код возврата %d", proc.returncode)

    # Удаляем потреблённые изображения и их staging-каталог.
    for img_path in consumed_paths:
        try:
            os.remove(img_path)
        except OSError:
            pass
    if consumed_paths:
        try:
            os.rmdir(os.path.dirname(consumed_paths[0]))
        except OSError:
            pass

    sys.exit(proc.returncode)


if __name__ == "__main__":
    main()

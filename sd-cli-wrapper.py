#!/usr/bin/env python3
"""Обертка над утилитой sd-cli для передачи входных изображений.

Скрипт используется как обертка: когда приходит задача генерации
изображения, Strata-движок вызывает этот скрипт вместо настоящего
sd-cli. Обертка подхватывает метаданные изображения из
/tmp/strata_edit_meta.json (путь к файлу, флаг, strength), добавляет
их к аргументам и запускает реальный sd-cli.
"""
import os
import sys
import json
import subprocess

REAL_SD_CLI = "/home/shtirliz/Strata/terminal/engine-image/sd-cli"
EDIT_META_PATH = "/tmp/strata_edit_meta.json"


def main():
    args = sys.argv[1:]

    if os.path.exists(EDIT_META_PATH):
        try:
            with open(EDIT_META_PATH, "r", encoding="utf-8") as f:
                meta = json.load(f)
        finally:
            try:
                os.remove(EDIT_META_PATH)
            except OSError:
                pass

        img_path = meta.get("image_path")
        # Для Qwen-Image-2.1 / sd.cpp укажите флаг, который вы использовали в server.py
        # Обычно это "-r" (reference image для Qwen-Image-Edit) или "-i" / "--init-img"
        img_flag = meta.get("img_flag", "-r")

        if img_path and os.path.exists(img_path):
            args.extend([img_flag, img_path])

            strength = meta.get("strength")
            if strength is not None and img_flag in ("-i", "--init-img"):
                args.extend(["--strength", str(strength)])

    env = os.environ.copy()
    ld_path = env.get("LD_LIBRARY_PATH", "")
    extra_libs = "/usr/lib64:/usr/lib"
    env["LD_LIBRARY_PATH"] = f"{extra_libs}:{ld_path}" if ld_path else extra_libs

    proc = subprocess.run([REAL_SD_CLI, *args], env=env)
    sys.exit(proc.returncode)


if __name__ == "__main__":
    main()

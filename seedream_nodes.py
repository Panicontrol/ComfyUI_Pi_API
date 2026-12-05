"""
Ноды Seedream 5 (ByteDance) через PiAPI — генерация и редактирование картинок.

model: "seedream"
task_type:
    seedream-5-lite                     2K / 3K, батч до 15 картинок
    seedream-5-lite-less-restriction    то же, мягкая модерация, +25 %
    seedream-5-pro                      1K / 2K, батч не поддерживает
    seedream-5-pro-less-restriction     то же, мягкая модерация, +25 %

input:
    prompt                      обязателен
    size                        lite: 2K | 3K (дефолт 2K); pro: 1K | 2K (дефолт 1K)
    aspect_ratio                1:1, 16:9, 9:16, 4:3, 3:4, 3:2, 2:3, 4:5, 5:4, 21:9
    output_format               jpeg | png | webp (дефолт jpeg)
    image_urls                  до 10 референсов, только публичные ссылки
    sequential_image_generation disabled | auto   (только lite)
    max_images                  1-15, работает с sequential_image_generation=auto

Результат приходит в output.image_url (одна картинка) или списком при батче.
"""

import os

from . import piapi_client as api
from .nodes import CATEGORY_ROOT, SERVICE_MODES


CATEGORY = CATEGORY_ROOT + "/Seedream"
MODEL = "seedream"

TIERS = ["lite", "pro"]
TIER_TASK = {"lite": "seedream-5-lite", "pro": "seedream-5-pro"}

# Комбо общее для обоих тиров; недопустимое значение нода поправит сама.
SIZES = ["2K", "3K", "1K"]
SIZES_ALLOWED = {"seedream-5-lite": ("2K", "3K"),
                 "seedream-5-pro": ("1K", "2K")}
SIZE_DEFAULT = {"seedream-5-lite": "2K", "seedream-5-pro": "1K"}

ASPECTS = ["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "4:5", "5:4", "21:9"]
FORMATS = ["png", "jpeg", "webp"]

MAX_REFERENCE_IMAGES = 10

# $ за картинку
PRICE = {
    "seedream-5-lite": {"2K": 0.052, "3K": 0.052},
    "seedream-5-lite-less-restriction": {"2K": 0.065, "3K": 0.065},
    "seedream-5-pro": {"1K": 0.068, "2K": 0.136},
    "seedream-5-pro-less-restriction": {"1K": 0.085, "2K": 0.17},
}
# У pro первый референс бесплатный, каждый следующий — доплата. У lite доплаты нет.
PRO_EXTRA_REFERENCE = 0.003


def task_type_for(tier, less_restriction):
    tt = TIER_TASK.get(tier, "seedream-5-lite")
    return tt + "-less-restriction" if less_restriction else tt


def clamp_size(task_type, size):
    base = task_type.replace("-less-restriction", "")
    allowed = SIZES_ALLOWED.get(base, SIZES_ALLOWED["seedream-5-lite"])
    if size in allowed:
        return size
    fixed = SIZE_DEFAULT[base]
    print(f"[PiAPI] размер {size} недоступен для {task_type} "
          f"(есть {' / '.join(allowed)}) — ставлю {fixed}")
    return fixed


def price_per_image(task_type, size):
    table = PRICE.get(task_type) or PRICE["seedream-5-lite"]
    return table.get(size) or list(table.values())[0]


def cost_text(task_type, size, n_images=1, n_references=0):
    per = price_per_image(task_type, size)
    total = per * max(1, n_images)
    if task_type.startswith("seedream-5-pro") and n_references > 1:
        extra = PRO_EXTRA_REFERENCE * (n_references - 1)
        total += extra
        return (f"~${total:.3f} ({n_images} шт @ {size}, ${per:.3f} + "
                f"${extra:.3f} за {n_references - 1} доп. референс(ов))")
    return f"~${total:.3f} ({n_images} шт @ {size}, ${per:.3f} за картинку)"


class PiAPISeedream5:
    """Seedream 5 — картинки из текста и редактирование по референсам.

    Подключённые IMAGE-входы и строки image_urls уходят как референсы
    (до 10 штук): это и есть режим редактирования. Батч из нескольких
    картинок за один запрос умеет только тир lite."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "tier": (TIERS, {
                    "default": "lite",
                    "tooltip": "lite — 2K/3K, дешевле, умеет батч; "
                               "pro — 1K/2K, дороже, батч не поддерживает"}),
                "size": (SIZES, {
                    "default": "2K",
                    "tooltip": "lite: 2K или 3K; pro: 1K или 2K. "
                               "Недопустимое значение нода поправит сама"}),
                "aspect_ratio": (ASPECTS, {"default": "1:1"}),
                "output_format": (FORMATS, {"default": "png"}),
                "less_restriction": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "Вариант -less-restriction: мягче модерация, "
                               "+25 % к цене"}),
            },
            "optional": {
                "image_1": ("IMAGE",),
                "image_2": ("IMAGE",),
                "image_3": ("IMAGE",),
                "image_4": ("IMAGE",),
                "image_urls": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "По ссылке или локальному пути на строку. "
                               "Всего референсов (входы + строки) не больше 10"}),
                "batch_images": ("INT", {
                    "default": 1, "min": 1, "max": 15,
                    "tooltip": "Больше 1 — включает sequential_image_generation "
                               "= auto. Работает только на тире lite"}),
                "service_mode": (SERVICE_MODES, {"default": "default"}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING", "STRING", "STRING")
    RETURN_NAMES = ("images", "image_urls", "local_paths", "task_id")
    FUNCTION = "generate"
    CATEGORY = CATEGORY

    def generate(self, prompt, tier, size, aspect_ratio, output_format,
                 less_restriction, image_1=None, image_2=None, image_3=None,
                 image_4=None, image_urls="", batch_images=1,
                 service_mode="default"):
        api.require_deps()
        if not (prompt or "").strip():
            raise RuntimeError("Seedream нужен непустой промпт.")

        task_type = task_type_for(tier, less_restriction)
        size = clamp_size(task_type, size)

        refs = []
        for img in (image_1, image_2, image_3, image_4):
            if img is not None and len(refs) < MAX_REFERENCE_IMAGES:
                refs += api.upload_image_tensor(
                    img, MAX_REFERENCE_IMAGES - len(refs), f"seedream_ref{len(refs)}")
        refs += api.resolve_media_list(image_urls,
                                       MAX_REFERENCE_IMAGES - len(refs))

        payload = {
            "prompt": prompt,
            "size": size,
            "aspect_ratio": aspect_ratio,
            "output_format": output_format,
        }
        if refs:
            payload["image_urls"] = refs

        n_images = max(1, int(batch_images))
        if n_images > 1:
            if task_type.startswith("seedream-5-pro"):
                print("[PiAPI] батч поддерживает только тир lite — pro сделает "
                      "одну картинку")
                n_images = 1
            else:
                payload["sequential_image_generation"] = "auto"
                payload["max_images"] = n_images

        print(f"[PiAPI {task_type}] {len(refs)} референс(ов), "
              f"ориентировочная стоимость: "
              f"{cost_text(task_type, size, n_images, len(refs))}")

        task_id = api.create_task(MODEL, task_type, payload, service_mode)
        print(f"[PiAPI {task_type}] задача создана: {task_id}")
        data = api.wait_for_task(task_id, est_seconds=25 + 12 * n_images,
                                 poll=2.0, label=task_type)

        urls = api.output_image_urls(data)
        paths = [api.download_image(u, "piapi_seedream5") for u in urls]
        usage = ((data.get("meta") or {}).get("usage") or {}).get("consume")
        if usage is not None:
            print(f"[PiAPI {task_type}] списано кредитов: {usage}")
        tensor = api.images_to_tensor(paths)
        return (tensor, "\n".join(urls), "\n".join(paths), task_id)


NODE_CLASS_MAPPINGS = {
    "PiAPISeedream5": PiAPISeedream5,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "PiAPISeedream5": "Seedream 5 (PiAPI)",
}

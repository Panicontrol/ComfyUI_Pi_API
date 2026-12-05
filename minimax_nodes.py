"""
Ноды MiniMax / Hailuo через PiAPI.

Две разные линейки на одном unified-эндпоинте:

1. MiniMax H3 (Hailuo 3)
     model: "Qubico/minimax-h3" | "Qubico/minimax-h3-nsfw"
     task_type: "txt2video" | "img2video"
     input: prompt (<=2000), image (URL/base64, обязателен для img2video),
            resolution, duration 5-15, aspect_ratio, seed
     тариф посекундный

2. Hailuo 2.3
     model: "hailuo"
     task_type: "video_generation"
     input: prompt (<=2000), model "v2.3" | "v2.3-fast", duration 6 | 10,
            resolution 768 | 1080 (целые числа!), image_url, expand_prompt
     тариф за ролик, 1080p + 10 с не поддерживается
"""

from . import piapi_client as api
from .nodes import (CATEGORY_ROOT, RETURN_TYPES, RETURN_NAMES, SEED_INPUT,
                    SERVICE_MODES, VideoFromFile)


CATEGORY = CATEGORY_ROOT + "/MiniMax"


# ---------------------------------------------------------------------------
# MiniMax H3
# ---------------------------------------------------------------------------

H3_MODEL = "Qubico/minimax-h3"
H3_MODEL_NSFW = "Qubico/minimax-h3-nsfw"

# Доки PiAPI противоречивы: таблица параметров называет 480P/768P/1080P,
# а рабочий пример и гайд по H3 — 512p/768p. Даём оба написания.
H3_RESOLUTIONS = ["768p", "512p", "1080p", "480p"]
H3_ASPECTS = ["16:9", "9:16", "1:1"]
H3_DURATIONS = [str(i) for i in range(5, 16)]

# $ за секунду
H3_PRICE = {"480p": 0.03, "512p": 0.03, "768p": 0.05, "1080p": 0.07}
H3_PRICE_NSFW = {"480p": 0.04, "512p": 0.04, "768p": 0.06, "1080p": 0.08}


def h3_cost_text(resolution, duration, nsfw=False):
    per = (H3_PRICE_NSFW if nsfw else H3_PRICE).get(resolution, 0.05)
    try:
        dur = int(duration)
    except (TypeError, ValueError):
        dur = 5
    return f"~${per * dur:.2f} ({dur} с @ {resolution}, ${per:.2f}/с)"


class PiAPIMiniMaxH3:
    """MiniMax H3 (Hailuo 3). Режим выбирается автоматически: подключён
    image — img2video (картинка идёт первым кадром), иначе txt2video.
    Через PiAPI доступны только эти два режима: video-to-video,
    reference-to-video и last-frame здесь не поддерживаются."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": "",
                                      "tooltip": "До 2000 символов"}),
                "resolution": (H3_RESOLUTIONS, {"default": "768p"}),
                "duration": (H3_DURATIONS, {"default": "5"}),
                "aspect_ratio": (H3_ASPECTS, {"default": "16:9"}),
                "nsfw_model": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "Qubico/minimax-h3-nsfw: менее строгая "
                               "модерация, +$0.01 за секунду"}),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "Первый кадр. Подключён — "
                                               "нода уходит в img2video"}),
                "image_url": ("STRING", {"default": "", "multiline": False,
                                         "tooltip": "Альтернатива входу image"}),
                "seed": SEED_INPUT,
                "service_mode": (SERVICE_MODES, {"default": "default"}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = CATEGORY

    def generate(self, prompt, resolution, duration, aspect_ratio, nsfw_model,
                 image=None, image_url="", seed=-1, service_mode="default"):
        api.require_deps()
        if len(prompt or "") > 2000:
            raise RuntimeError(
                f"Промпт длиной {len(prompt)} символов — лимит MiniMax H3 2000."
            )

        img = ""
        if image is not None:
            img = api.upload_image_tensor(image, 1, "h3_first")[0]
        elif image_url.strip():
            img = image_url.strip()

        task_type = "img2video" if img else "txt2video"
        if task_type == "txt2video" and not (prompt or "").strip():
            raise RuntimeError("Для txt2video нужен непустой промпт.")

        payload = {
            "prompt": prompt or "",
            "resolution": resolution,
            "duration": int(duration),
            "aspect_ratio": aspect_ratio,
        }
        if img:
            payload["image"] = img
        if seed is not None and seed >= 0:
            payload["seed"] = int(seed)

        model = H3_MODEL_NSFW if nsfw_model else H3_MODEL
        print(f"[PiAPI {model}] {task_type}, ориентировочная стоимость: "
              f"{h3_cost_text(resolution, duration, nsfw_model)}")

        task_id = api.create_task(model, task_type, payload, service_mode)
        print(f"[PiAPI {model}] задача создана: {task_id}")
        data = api.wait_for_task(task_id, est_seconds=40 + int(duration) * 22,
                                 label="minimax-h3")
        url = api.output_video_url(data)
        path = api.download(url, "piapi_minimax_h3")
        video_obj = VideoFromFile(path) if VideoFromFile else None
        return (video_obj, url, path, task_id)


# ---------------------------------------------------------------------------
# Hailuo 2.3
# ---------------------------------------------------------------------------

HAILUO_VERSIONS = ["v2.3", "v2.3-fast"]
HAILUO_DURATIONS = ["6", "10"]
HAILUO_RESOLUTIONS = ["768", "1080"]

# $ за ролик: (версия, длительность, разрешение)
HAILUO_PRICE = {
    ("v2.3", 6, 768): 0.23,
    ("v2.3", 10, 768): 0.45,
    ("v2.3", 6, 1080): 0.40,
    ("v2.3-fast", 6, 768): 0.16,
    ("v2.3-fast", 10, 768): 0.26,
    ("v2.3-fast", 6, 1080): 0.26,
}


def hailuo_cost_text(version, duration, resolution):
    price = HAILUO_PRICE.get((version, int(duration), int(resolution)))
    if price is None:
        return "цена не указана в доках для этой комбинации"
    return f"~${price:.2f} ({duration} с @ {resolution}p, {version})"


class PiAPIHailuo23:
    """Hailuo 2.3 (предыдущее поколение MiniMax). Тариф за ролик, а не за
    секунду. Длительность только 6 или 10 с, разрешение 768 или 1080;
    комбинация 1080 + 10 с не поддерживается."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": "",
                                      "tooltip": "До 2000 символов"}),
                "version": (HAILUO_VERSIONS, {"default": "v2.3"}),
                "duration": (HAILUO_DURATIONS, {"default": "6"}),
                "resolution": (HAILUO_RESOLUTIONS, {"default": "768"}),
                "expand_prompt": ("BOOLEAN", {
                    "default": True,
                    "tooltip": "Автоматическое расширение промпта на стороне "
                               "MiniMax"}),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "Первый кадр (image-to-video)"}),
                "image_url": ("STRING", {"default": "", "multiline": False}),
                "service_mode": (SERVICE_MODES, {"default": "default"}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = CATEGORY

    def generate(self, prompt, version, duration, resolution, expand_prompt,
                 image=None, image_url="", service_mode="default"):
        api.require_deps()
        if len(prompt or "") > 2000:
            raise RuntimeError(
                f"Промпт длиной {len(prompt)} символов — лимит Hailuo 2000."
            )
        if int(resolution) == 1080 and int(duration) == 10:
            raise RuntimeError(
                "Hailuo 2.3 не умеет 1080p на 10 секундах. Возьмите 6 с "
                "или разрешение 768."
            )

        payload = {
            "prompt": prompt or "",
            "model": version,
            "duration": int(duration),
            "resolution": int(resolution),
            "expand_prompt": bool(expand_prompt),
        }
        if image is not None:
            payload["image_url"] = api.upload_image_tensor(
                image, 1, "hailuo_first")[0]
        elif image_url.strip():
            payload["image_url"] = image_url.strip()

        print(f"[PiAPI hailuo] {version}, ориентировочная стоимость: "
              f"{hailuo_cost_text(version, duration, resolution)}")
        task_id = api.create_task("hailuo", "video_generation", payload,
                                  service_mode)
        print(f"[PiAPI hailuo] задача создана: {task_id}")
        data = api.wait_for_task(task_id, est_seconds=60 + int(duration) * 20,
                                 label="hailuo")
        url = api.output_video_url(data)
        path = api.download(url, "piapi_hailuo23")
        video_obj = VideoFromFile(path) if VideoFromFile else None
        return (video_obj, url, path, task_id)


NODE_CLASS_MAPPINGS = {
    "PiAPIMiniMaxH3": PiAPIMiniMaxH3,
    "PiAPIHailuo23": PiAPIHailuo23,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "PiAPIMiniMaxH3": "MiniMax H3 / Hailuo 3 (PiAPI)",
    "PiAPIHailuo23": "Hailuo 2.3 (PiAPI)",
}

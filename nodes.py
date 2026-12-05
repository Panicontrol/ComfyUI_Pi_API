"""
ComfyUI-PiAPI-Seedance
Ноды для генерации видео Seedance (ByteDance / Dreamina) через PiAPI.

Покрытие моделей PiAPI (model = "seedance"):
  task_type:
    seedance-2                          Pro    480p / 720p / 1080p
    seedance-2-fast                     Fast   480p / 720p
    seedance-2-mini                     Mini   480p / 720p
    seedance-2-less-restriction         Pro,  NSFW-разрешение, +10 % к цене
    seedance-2-fast-less-restriction    Fast, NSFW-разрешение, +10 %
    seedance-2-mini-less-restriction    Mini, NSFW-разрешение, +10 %
    seedance-2.5                        480p / 720p / 1080p, 4-30 c
    seedance-2.5-less-restriction       то же, NSFW-разрешение, +10 %
    remove-watermark                    удаление вотермарки с видео

Режимы (поле input.mode, выводится автоматически):
    text_to_video       только промпт, без референсов
    first_last_frames   1-2 картинки (первый и последний кадр)
    omni_reference      смешанные референсы: картинки, видео, аудио
                        (Seedance 2: 9/3/3, Seedance 2.5: 30/10/10)

Ноды MiniMax / Hailuo лежат в minimax_nodes.py.

Ключ: config.ini рядом с нодами ([API] PIAPI_KEY = ...) или env PIAPI_KEY.
"""

import os

from . import piapi_client as api


MODEL = "seedance"

CATEGORY_ROOT = "PiAPI"
CATEGORY = CATEGORY_ROOT + "/Seedance"
RETURN_TYPES = ("VIDEO", "STRING", "STRING", "STRING")
RETURN_NAMES = ("video", "video_url", "local_path", "task_id")

try:
    from comfy_api.input_impl import VideoFromFile
except ImportError:
    try:
        from comfy_api.input_impl.video_types import VideoFromFile
    except ImportError:
        VideoFromFile = None


# ---------------------------------------------------------------------------
# справочники
# ---------------------------------------------------------------------------

TIERS = ["pro", "fast", "mini"]
TIER_TASK = {"pro": "seedance-2", "fast": "seedance-2-fast",
             "mini": "seedance-2-mini"}

DURATIONS = [str(i) for i in range(4, 16)]           # Seedance 2:   4..15 c
DURATIONS_25 = [str(i) for i in range(4, 31)]        # Seedance 2.5: 4..30 c
ASPECTS = ["16:9", "21:9", "4:3", "1:1", "3:4", "9:16"]
ASPECTS_FLF = ["auto"] + ASPECTS      # auto — только Seedance 2, first_last_frames
# У Seedance 2.5 вместо auto используется adaptive (и оно обязательно
# в режимах edit / extend).
ASPECTS_25 = ["16:9", "9:16", "4:3", "3:4", "21:9", "1:1", "adaptive"]
RESOLUTIONS = ["480p", "720p", "1080p"]
RESOLUTIONS_25 = ["720p", "480p", "1080p"]
SERVICE_MODES = ["default", "public", "private"]

# $ за секунду результата. Актуально на 14.10.2026; на fast/mini тирах
# Seedance 2 действует промо-скидка, цены могут вернуться к базовым.
PRICE = {
    "seedance-2":      {"480p": 0.10,  "720p": 0.20,  "1080p": 0.50},
    "seedance-2-fast": {"480p": 0.048, "720p": 0.096},
    "seedance-2-mini": {"480p": 0.042, "720p": 0.084},
    "seedance-2.5":    {"480p": 0.15,  "720p": 0.35,  "1080p": 0.80},
    "seedance-2.5-flash": {"480p": 0.14, "720p": 0.30},
}
# Явные тарифы -less-restriction из доков (не всегда ровно +10 % из-за промо).
PRICE_LR = {
    "seedance-2":      {"480p": 0.11,  "720p": 0.22,  "1080p": 0.55},
    "seedance-2-fast": {"480p": 0.053, "720p": 0.106},
    "seedance-2-mini": {"480p": 0.046, "720p": 0.092},
    "seedance-2.5":    {"480p": 0.165, "720p": 0.385, "1080p": 0.88},
    "seedance-2.5-flash": {"480p": 0.15, "720p": 0.33},
}
LESS_RESTRICTION_MARKUP = 1.10


def task_type_for(tier, less_restriction):
    tt = TIER_TASK.get(tier, "seedance-2")
    return tt + "-less-restriction" if less_restriction else tt


def price_per_second(task_type, resolution):
    if task_type == "seedance-2.5-flash-nsfw":
        return PRICE_LR["seedance-2.5-flash"][resolution]
    base = task_type.replace("-less-restriction", "")
    lr = task_type.endswith("-less-restriction")
    table = (PRICE_LR if lr else PRICE).get(base) or PRICE["seedance-2"]
    per = table.get(resolution)
    if per is None:
        per = table.get("720p") or 0.2
        if lr:
            per *= 1.0  # тариф уже с наценкой
    return per


def clamp_resolution(task_type, resolution):
    """1080p есть у seedance-2 Pro и у seedance-2.5; у fast/mini — максимум 720p."""
    base = task_type.replace("-less-restriction", "")
    allowed = PRICE.get(base, PRICE["seedance-2"])
    if resolution in allowed:
        return resolution
    print(f"[PiAPI] {resolution} недоступно для {task_type} — понижаю до 720p "
          f"(1080p есть только у seedance-2 Pro и seedance-2.5)")
    return "720p"


def est_seconds(duration, task_type):
    try:
        dur = int(duration)
    except (TypeError, ValueError):
        dur = 5
    if dur < 0:
        dur = 10
    est = 60 + dur * 20
    if "fast" in task_type:
        est *= 0.6
    elif "mini" in task_type:
        est *= 0.5
    return int(est)


def cost_text(task_type, resolution, duration, input_video_seconds=0.0):
    per = price_per_second(task_type, resolution)
    try:
        dur = int(duration)
    except (TypeError, ValueError):
        dur = 5
    if dur < 0:  # режим монтажа: длину выбирает модель
        if not input_video_seconds:
            return ("стоимость неизвестна: длительность исходного видео "
                    "не определена; PiAPI рассчитает резерв")
        base = per * input_video_seconds
        return (f"~${base:.2f} зарезервировано по длине исходника "
                f"({input_video_seconds:.1f} с @ {resolution}, ${per:.3f}/с), "
                f"пересчитается по факту")
    total = per * dur
    if input_video_seconds:
        total += per / 2.0 * input_video_seconds
    return f"~${total:.2f} ({dur} с @ {resolution}, ${per:.3f}/с)"


# ---------------------------------------------------------------------------
# общий запуск
# ---------------------------------------------------------------------------

def run_task(task_type, payload, prefix, service_mode="default",
             input_video_seconds=0.0, quiet_cost=False):
    resolution = payload.get("resolution", "720p")
    duration = payload.get("duration", 5)
    if not quiet_cost:
        print(f"[PiAPI {task_type}] режим {payload.get('mode', 'auto')}, "
              f"ориентировочная стоимость: "
              f"{cost_text(task_type, resolution, duration, input_video_seconds)}")

    task_id = api.create_task(MODEL, task_type, payload, service_mode)
    print(f"[PiAPI {task_type}] задача создана: {task_id}")
    data = api.wait_for_task(task_id,
                             est_seconds=est_seconds(duration, task_type),
                             label=task_type)
    url = api.output_video_url(data)
    path = api.download(url, prefix)
    usage = ((data.get("meta") or {}).get("usage") or {}).get("consume")
    if usage is not None:
        print(f"[PiAPI {task_type}] списано кредитов: {usage}")
    video_obj = VideoFromFile(path) if VideoFromFile else None
    return (video_obj, url, path, task_id)


# PiAPI режет промпт длиннее 4000 символов на валидации, отвечая
# "Invalid input." — проверяем до загрузки референсов, чтобы не тратить
# время и трафик впустую.
MAX_PROMPT_CHARS = 4000


def check_prompt_length(prompt, task_type):
    length = len(prompt or "")
    if length > MAX_PROMPT_CHARS:
        raise RuntimeError(
            f"Промпт {length} символов — лимит {task_type} {MAX_PROMPT_CHARS}. "
            f"Лишние {length - MAX_PROMPT_CHARS}: уберите повторы и служебные "
            f"пояснения, оставьте описание кадра, движение камеры и роли "
            f"референсов."
        )


_UNSUPPORTED_WARNED = set()


def _warn_unsupported(field, hint):
    """Поля, которых нет в схеме Seedance у PiAPI. Отправлять их нельзя —
    валидатор отвечает лаконичным «Invalid input.». Виджеты оставлены,
    чтобы не сдвигать widgets_values в сохранённых воркфлоу."""
    if field in _UNSUPPORTED_WARNED:
        return
    _UNSUPPORTED_WARNED.add(field)
    print(f"[PiAPI] поле {field} не поддерживается API Seedance и не "
          f"отправляется. {hint}")


def build_payload(prompt, mode, duration, aspect_ratio, resolution,
                  image_urls=None, video_urls=None, audio_urls=None,
                  negative_prompt="", seed=-1):
    payload = {
        "prompt": prompt or "",
        "duration": int(duration),
        "aspect_ratio": aspect_ratio,
        "resolution": resolution,
    }
    if mode:
        payload["mode"] = mode
    if image_urls:
        payload["image_urls"] = image_urls
    if video_urls:
        payload["video_urls"] = video_urls
    if audio_urls:
        payload["audio_urls"] = audio_urls
    if negative_prompt:
        _warn_unsupported(
            "negative_prompt",
            "Опишите нежелательное прямо в промпте — Seedance понимает "
            "формулировки вида «без текста в кадре, без бликов».")
    if seed is not None and seed >= 0:
        _warn_unsupported(
            "seed",
            "Повторяемость у Seedance через API не управляется.")
    return payload


SEED_INPUT = ("INT", {"default": -1, "min": -1, "max": 2147483647,
                      "tooltip": "У Seedance API seed не принимает — виджет "
                                 "оставлен только ради совместимости старых "
                                 "воркфлоу. У MiniMax H3 работает"})

DURATION_OVERRIDE = ("FLOAT", {
    "default": 0.0, "min": 0.0, "max": 60.0, "step": 0.1,
    "tooltip": "Если > 0 — перекрывает виджет duration. Секунды, "
               "округляются и зажимаются в 4–15.",
})


def duration_value(duration, override, lo=4, hi=15):
    if override is not None and override > 0:
        return str(max(lo, min(hi, int(round(override)))))
    return duration


LESS_RESTRICTION_INPUT = ("BOOLEAN", {
    "default": False,
    "tooltip": "Вариант -less-restriction: разрешает NSFW/откровенный "
               "контент, +10 % к цене. Лица реальных людей блокируются "
               "в любом случае; отказ модерации окончательный (без "
               "повторной проверки), кредиты возвращаются.",
})


# ---------------------------------------------------------------------------
# Seedance 2 — text to video
# ---------------------------------------------------------------------------

class PiAPISeedance2TextToVideo:
    """Только текст. Референсы в этом режиме запрещены API."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "tier": (TIERS, {"default": "pro",
                                 "tooltip": "pro = seedance-2, fast = "
                                            "seedance-2-fast, mini = "
                                            "seedance-2-mini"}),
                "resolution": (RESOLUTIONS, {"default": "720p"}),
                "duration": (DURATIONS, {"default": "5"}),
                "aspect_ratio": (ASPECTS, {"default": "16:9"}),
                "less_restriction": LESS_RESTRICTION_INPUT,
            },
            "optional": {
                "negative_prompt": ("STRING", {
                    "multiline": True, "default": "",
                    "tooltip": "API Seedance такого поля не имеет — не "
                               "отправляется. Пишите запреты прямо в промпт"}),
                "seed": SEED_INPUT,
                "duration_override": DURATION_OVERRIDE,
                "service_mode": (SERVICE_MODES, {"default": "default"}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = CATEGORY

    def generate(self, prompt, tier, resolution, duration, aspect_ratio,
                 less_restriction, negative_prompt="", seed=-1,
                 duration_override=0.0, service_mode="default"):
        api.require_deps()
        task_type = task_type_for(tier, less_restriction)
        check_prompt_length(prompt, task_type)
        resolution = clamp_resolution(task_type, resolution)
        payload = build_payload(
            prompt, "text_to_video",
            duration_value(duration, duration_override),
            aspect_ratio, resolution,
            negative_prompt=negative_prompt, seed=seed,
        )
        return run_task(task_type, payload, "piapi_seedance2_t2v", service_mode)


# ---------------------------------------------------------------------------
# Seedance 2 — first / last frame
# ---------------------------------------------------------------------------

class PiAPISeedance2FirstLastFrame:
    """1-2 картинки: первый кадр (обязательно) и последний (опционально).
    Видео и аудио в этом режиме API не принимает."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "prompt": ("STRING", {"multiline": True, "default": ""}),
                "tier": (TIERS, {"default": "pro"}),
                "resolution": (RESOLUTIONS, {"default": "720p"}),
                "duration": (DURATIONS, {"default": "5"}),
                "aspect_ratio": (ASPECTS_FLF, {"default": "auto"}),
                "less_restriction": LESS_RESTRICTION_INPUT,
            },
            "optional": {
                "end_image": ("IMAGE",),
                "image_url": ("STRING", {"default": "", "multiline": False,
                                         "tooltip": "Альтернатива входу image: "
                                                    "готовая ссылка"}),
                "end_image_url": ("STRING", {"default": "", "multiline": False}),
                "negative_prompt": ("STRING", {
                "multiline": True, "default": "",
                "tooltip": "API Seedance такого поля не имеет — не "
                           "отправляется. Пишите запреты прямо в промпт"}),
                "seed": SEED_INPUT,
                "duration_override": DURATION_OVERRIDE,
                "service_mode": (SERVICE_MODES, {"default": "default"}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = CATEGORY

    def generate(self, image, prompt, tier, resolution, duration, aspect_ratio,
                 less_restriction, end_image=None, image_url="",
                 end_image_url="", negative_prompt="", seed=-1,
                 duration_override=0.0, service_mode="default"):
        api.require_deps()
        task_type = task_type_for(tier, less_restriction)
        check_prompt_length(prompt, task_type)
        resolution = clamp_resolution(task_type, resolution)

        urls = []
        if image is not None:
            urls += api.upload_image_tensor(image, 1, "first")
        elif image_url.strip():
            urls.append(image_url.strip())
        else:
            raise RuntimeError("Нужен первый кадр: вход image или поле image_url")

        if end_image is not None:
            urls += api.upload_image_tensor(end_image, 1, "last")
        elif end_image_url.strip():
            urls.append(end_image_url.strip())

        payload = build_payload(
            prompt, "first_last_frames",
            duration_value(duration, duration_override),
            aspect_ratio, resolution, image_urls=urls,
            negative_prompt=negative_prompt, seed=seed,
        )
        return run_task(task_type, payload, "piapi_seedance2_flf", service_mode)


# ---------------------------------------------------------------------------
# Seedance 2 — omni reference
# ---------------------------------------------------------------------------

def collect_references(images, videos, audios, image_urls, video_refs,
                       audio_refs, max_images=9, max_videos=3, max_audios=3,
                       max_audio_seconds=15.0, max_video_seconds=15.4,
                       audio_needs_visual=True):
    def lines(value):
        return sum(bool(line.strip()) for line in (value or "").splitlines())

    counts = (
        sum(int(img.shape[0]) if hasattr(img, "shape") and len(img.shape) == 4 else 1
            for img in images if img is not None) + lines(image_urls),
        sum(v is not None for v in videos) + lines(video_refs),
        sum(a is not None for a in audios) + lines(audio_refs),
    )
    for label, count, limit in zip(("изображений", "видео", "аудио"), counts,
                                   (max_images, max_videos, max_audios)):
        if count > limit:
            raise RuntimeError(f"Слишком много референсов {label}: {count}, лимит {limit}.")
    img_urls = []
    for img in images:
        if img is not None and len(img_urls) < max_images:
            img_urls += api.upload_image_tensor(
                img, max_images - len(img_urls), f"ref{len(img_urls)}")
    img_urls += api.resolve_media_list(image_urls, max_images - len(img_urls))

    vid_urls, vid_seconds, vid_durations = [], 0.0, []
    for i, vid in enumerate(videos, 1):
        if vid is not None and len(vid_urls) < max_videos:
            url, dur = api.upload_video_input(vid, label=f"video_{i}")
            if dur:
                vid_seconds += dur
            vid_durations.append(dur)
            vid_urls.append(url)
    vid_urls += api.resolve_media_list(video_refs, max_videos - len(vid_urls))

    aud_urls, aud_seconds = [], 0.0
    for aud in audios:
        if aud is not None and len(aud_urls) < max_audios:
            url, dur = api.upload_audio_input(aud)
            if dur:
                aud_seconds += dur
            aud_urls.append(url)
    aud_urls += api.resolve_media_list(audio_refs, max_audios - len(aud_urls))

    if aud_seconds > max_audio_seconds:
        raise RuntimeError(
            f"Суммарная длительность аудио-референсов {aud_seconds:.1f} с — "
            f"лимит PiAPI {max_audio_seconds:.0f} с."
        )
    if max_video_seconds and vid_seconds > max_video_seconds:
        raise RuntimeError(
            f"Суммарная длительность референс-видео {vid_seconds:.1f} с — "
            f"лимит PiAPI {max_video_seconds:.1f} с."
        )
    if audio_needs_visual and aud_urls and not (img_urls or vid_urls):
        raise RuntimeError(
            "Аудио-референс требует хотя бы одну картинку или видео "
            "(ограничение Seedance 2; у 2.5 это разрешено)."
        )
    total = len(img_urls) + len(vid_urls) + len(aud_urls)
    cap = max_images + max_videos + max_audios
    if total > cap:
        raise RuntimeError(f"Слишком много референсов: {total} при лимите {cap}")
    return (img_urls, vid_urls, aud_urls, vid_seconds, aud_seconds,
            vid_durations)


REF_OPTIONAL_INPUTS = {
    "image_1": ("IMAGE",), "image_2": ("IMAGE",), "image_3": ("IMAGE",),
    "image_4": ("IMAGE",),
    "video_1": ("VIDEO",), "video_2": ("VIDEO",), "video_3": ("VIDEO",),
    "audio_1": ("AUDIO",), "audio_2": ("AUDIO",), "audio_3": ("AUDIO",),
    "image_urls": ("STRING", {"multiline": True, "default": "",
                              "tooltip": "По ссылке/пути/asset:// на строку. "
                                         "Идут после входов image_1..image_4 "
                                         "в нумерации @image1, @image2..."}),
    "video_refs": ("STRING", {"multiline": True, "default": ""}),
    "audio_refs": ("STRING", {"multiline": True, "default": ""}),
}


class PiAPISeedance2OmniReference:
    """Смешанные референсы: до 9 картинок, до 3 видео, до 3 аудио (аудио ≤15 с
    суммарно). В промпте ссылайтесь на них как @image1, @video1, @audio1."""

    @classmethod
    def INPUT_TYPES(cls):
        optional = dict(REF_OPTIONAL_INPUTS)
        optional.update({
            "negative_prompt": ("STRING", {
                "multiline": True, "default": "",
                "tooltip": "API Seedance такого поля не имеет — не "
                           "отправляется. Пишите запреты прямо в промпт"}),
            "seed": SEED_INPUT,
            "duration_override": DURATION_OVERRIDE,
            "service_mode": (SERVICE_MODES, {"default": "default"}),
            "auto_upload_assets": ("BOOLEAN", {
                "default": False,
                "tooltip": "Только для -less-restriction: PiAPI сам сложит "
                           "референсы в приватную библиотеку, чтобы "
                           "переиспользовать их в следующих задачах."}),
            "asset_retention_hours": ("INT", {
                "default": 3, "min": 3, "max": 8,
                "tooltip": "Сколько часов хранить авто-загруженные ассеты "
                           "(3–8)."}),
        })
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": "",
                                      "tooltip": "Ссылки на референсы: "
                                                 "@image1, @image2, @video1, "
                                                 "@audio1"}),
                "tier": (TIERS, {"default": "pro"}),
                "resolution": (RESOLUTIONS, {"default": "720p"}),
                "duration": (DURATIONS, {"default": "5"}),
                "aspect_ratio": (ASPECTS, {"default": "16:9"}),
                "less_restriction": LESS_RESTRICTION_INPUT,
            },
            "optional": optional,
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = CATEGORY

    def generate(self, prompt, tier, resolution, duration, aspect_ratio,
                 less_restriction,
                 image_1=None, image_2=None, image_3=None, image_4=None,
                 video_1=None, video_2=None, video_3=None,
                 audio_1=None, audio_2=None, audio_3=None,
                 image_urls="", video_refs="", audio_refs="",
                 negative_prompt="", seed=-1, duration_override=0.0,
                 service_mode="default", auto_upload_assets=False,
                 asset_retention_hours=3):
        api.require_deps()
        task_type = task_type_for(tier, less_restriction)
        check_prompt_length(prompt, task_type)
        resolution = clamp_resolution(task_type, resolution)

        img_urls, vid_urls, aud_urls, vid_seconds, _, _ = collect_references(
            (image_1, image_2, image_3, image_4),
            (video_1, video_2, video_3),
            (audio_1, audio_2, audio_3),
            image_urls, video_refs, audio_refs,
        )
        if not (img_urls or vid_urls or aud_urls):
            raise RuntimeError(
                "Omni Reference без референсов. Подключите картинку/видео/аудио "
                "или используйте ноду Text-to-Video."
            )

        payload = build_payload(
            prompt, "omni_reference",
            duration_value(duration, duration_override),
            aspect_ratio, resolution,
            image_urls=img_urls, video_urls=vid_urls, audio_urls=aud_urls,
            negative_prompt=negative_prompt, seed=seed,
        )
        if auto_upload_assets:
            if not less_restriction:
                print("[PiAPI] auto_upload_assets работает только с "
                      "-less-restriction — параметр проигнорирован")
            else:
                payload["auto_upload_assets"] = True
                payload["asset_retention_hours"] = int(asset_retention_hours)

        has_asset_ref = any(str(u).startswith("asset://")
                            for u in img_urls + vid_urls + aud_urls)
        if has_asset_ref and not less_restriction:
            raise RuntimeError(
                "Ссылки asset:// принимают только варианты -less-restriction. "
                "Включите less_restriction или передайте обычные URL."
            )
        if has_asset_ref and tier == "mini":
            raise RuntimeError(
                "Приватная библиотека (asset://) документирована только для "
                "seedance-2-less-restriction и seedance-2-fast-less-restriction. "
                "Переключите tier на pro или fast."
            )

        return run_task(task_type, payload, "piapi_seedance2_omni",
                        service_mode, vid_seconds)


# ---------------------------------------------------------------------------
# Seedance 2.5
# ---------------------------------------------------------------------------

class PiAPISeedance25:
    """Seedance 2.5 (доки от 29.09.2026): 480p / 720p / 1080p, 4-30 с,
    до 30 картинок + 10 видео + 10 аудио (видео <=30 с и аудио <=30 с
    считаются раздельно; аудио без картинки/видео разрешено).

    omni_task_type: auto (дефолт) | reference | edit | extend.
    draft: черновик в 480p, потом финал в 1080p нодой
    «Seedance 2.5 Draft → 1080p» по его task_id."""

    @classmethod
    def INPUT_TYPES(cls):
        optional = dict(REF_OPTIONAL_INPUTS)
        optional.update({
            "negative_prompt": ("STRING", {
                "multiline": True, "default": "",
                "tooltip": "API Seedance такого поля не имеет — не "
                           "отправляется. Пишите запреты прямо в промпт"}),
            "seed": SEED_INPUT,
            "duration_override": DURATION_OVERRIDE,
            "service_mode": (SERVICE_MODES, {"default": "default"}),
            # новые виджеты добавлены в конец, чтобы не сдвигать
            # widgets_values в уже сохранённых воркфлоу
            "less_restriction": ("BOOLEAN", {
                "default": False,
                "tooltip": "seedance-2.5-less-restriction: +10 % к цене, "
                           "разрешает NSFW. Лица реальных людей блокируются "
                           "в любом случае."}),
            "omni_task_type": (["auto", "reference", "edit", "extend"], {
                "default": "auto",
                "tooltip": "auto — модель решает по промпту. reference — "
                           "обычная генерация по референсам. edit — монтаж "
                           "поверх референс-видео (duration = -1, длину "
                           "выбирает модель). extend — продолжение видео на "
                           "заданную длину. edit и extend требуют референс-"
                           "видео и aspect_ratio = adaptive (нода подставит)."}),
            "draft": ("BOOLEAN", {
                "default": False,
                "tooltip": "Черновик: принудительно 480p, результат можно "
                           "потом добить до 1080p нодой «Seedance 2.5 Draft "
                           "→ 1080p» по task_id. 4 с выходят ~$0.60 вместо "
                           "~$3.20 и платите за финал только за удачный"}),
            "variant": (["standard", "flash"], {
                "default": "standard",
                "tooltip": "Flash: 480p/720p, до 10 изображений, 5 видео и 5 аудио; черновики не поддерживаются."}),
        })
        return {
            "required": {
                "prompt": ("STRING", {"multiline": True, "default": "",
                                      "tooltip": "Референсы: "
                                                 "@image1..@image30, "
                                                 "@video1..@video10, "
                                                 "@audio1..@audio10"}),
                "resolution": (RESOLUTIONS_25, {"default": "720p"}),
                "duration": (DURATIONS_25, {"default": "5"}),
                "aspect_ratio": (ASPECTS_25, {"default": "16:9"}),
            },
            "optional": optional,
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = CATEGORY

    def generate(self, prompt, resolution, duration, aspect_ratio,
                 image_1=None, image_2=None, image_3=None, image_4=None,
                 video_1=None, video_2=None, video_3=None,
                 audio_1=None, audio_2=None, audio_3=None,
                 image_urls="", video_refs="", audio_refs="",
                 negative_prompt="", seed=-1, duration_override=0.0,
                 service_mode="default", less_restriction=False,
                 omni_task_type="auto", draft=False, variant="standard"):
        api.require_deps()
        if variant not in ("standard", "flash"):
            raise RuntimeError(f"Неизвестный вариант Seedance 2.5: {variant}")
        if variant == "flash":
            task_type = "seedance-2.5-flash-nsfw" if less_restriction else "seedance-2.5-flash"
            if resolution not in ("480p", "720p"):
                raise RuntimeError("Seedance 2.5 Flash поддерживает только 480p и 720p.")
            if draft:
                raise RuntimeError("Seedance 2.5 Flash не поддерживает draft.")
        else:
            task_type = ("seedance-2.5-less-restriction" if less_restriction
                         else "seedance-2.5")
        # Лимит 4000 символов подтверждён ответом PiAPI 10.09.2026:
        # "invalid request: prompt exceeds maximum length of 4000 characters".
        check_prompt_length(prompt, task_type)

        (img_urls, vid_urls, aud_urls, vid_seconds, aud_seconds,
         vid_durations) = collect_references(
                (image_1, image_2, image_3, image_4),
                (video_1, video_2, video_3),
                (audio_1, audio_2, audio_3),
                image_urls, video_refs, audio_refs,
                max_images=10 if variant == "flash" else 30,
                max_videos=5 if variant == "flash" else 10,
                max_audios=5 if variant == "flash" else 10,
                max_audio_seconds=30.0, max_video_seconds=30.0,
                audio_needs_visual=False,
            )
        if video_refs.strip():
            print("[PiAPI] Длительность видео из video_refs может быть неизвестна: "
                  "итоговая стоимость входного видео может быть выше оценки.")
        if any(str(u).startswith("asset://")
               for u in img_urls + vid_urls + aud_urls):
            raise RuntimeError(
                "Приватная библиотека asset:// для seedance-2.5 не "
                "документирована — передайте обычные ссылки."
            )
        for i, dur in enumerate(vid_durations, 1):
            if dur is not None and dur < 2.0:
                raise RuntimeError(
                    f"Референс-видео #{i} длиной {dur:.2f} с — seedance-2.5 "
                    f"принимает ролики от 2 до 30 секунд. Похоже, в видеовход "
                    f"попал одиночный кадр вместо ролика."
                )
            if dur is not None and dur > 30.0:
                raise RuntimeError(
                    f"Референс-видео #{i} длиной {dur:.1f} с — максимум 30 с."
                )

        if draft and resolution != "480p":
            print("[PiAPI] режим draft работает только в 480p — понижаю "
                  "разрешение")
            resolution = "480p"

        if not (img_urls or vid_urls or aud_urls):
            mode = "text_to_video"
        elif img_urls and not vid_urls and not aud_urls and len(img_urls) <= 2:
            mode = "first_last_frames"
        else:
            mode = "omni_reference"

        # edit и extend работают только с adaptive; в остальных режимах
        # adaptive допустим, но без референса смысла не имеет.
        if omni_task_type in ("edit", "extend") and aspect_ratio != "adaptive":
            print(f"[PiAPI] режим {omni_task_type} требует "
                  f"aspect_ratio = adaptive — подставляю его вместо "
                  f"{aspect_ratio}")
            aspect_ratio = "adaptive"

        payload = build_payload(
            prompt, mode, duration_value(duration, duration_override, 4, 30),
            aspect_ratio, resolution,
            image_urls=img_urls, video_urls=vid_urls, audio_urls=aud_urls,
            negative_prompt=negative_prompt, seed=seed,
        )

        if omni_task_type in ("edit", "extend") and not vid_urls:
            raise RuntimeError(
                f"Режим {omni_task_type} работает поверх референс-видео — "
                f"подключите хотя бы одно (video_1 или строка в video_refs)."
            )
        if omni_task_type == "edit" and vid_durations and vid_durations[0] is not None and vid_durations[0] < 4.0:
            raise RuntimeError("Для edit исходное видео должно быть не короче 4 секунд.")
        if omni_task_type != "auto":
            payload["omni_reference_task_type"] = omni_task_type
        if omni_task_type == "edit":
            payload["duration"] = -1
            if task_type == "seedance-2.5-less-restriction":
                payload["auto_upload_assets"] = False
            print("[PiAPI] режим монтажа: длину выбирает модель, "
                  "кредиты резервируются по длине исходника и пересчитаются "
                  "по факту")
        if draft:
            payload["draft"] = True
            print("[PiAPI] черновик 480p: по его task_id можно собрать финал "
                  "в 1080p нодой «Seedance 2.5 Draft → 1080p» (черновик "
                  "живёт 7 дней)")

        return run_task(task_type, payload, "piapi_seedance25",
                        service_mode, vid_seconds)


class PiAPISeedance25Draft1080p:
    """Второй шаг draft-пайплайна Seedance 2.5: берёт task_id удачного
    черновика в 480p и просит тот же дубль в 1080p.

    PiAPI требует, чтобы в этом запросе были ТОЛЬКО draft_task_id и
    resolution = 1080p: промпт, референсы, длительность, соотношение сторон
    и seed переиспользуются из черновика, а их повторная отправка — 400.
    Черновик живёт 7 дней, должен принадлежать тому же аккаунту и
    завершиться успешно. task_type должен совпадать с черновиком."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "draft_task_id": ("STRING", {
                    "default": "", "multiline": False,
                    "tooltip": "task_id черновика из выхода task_id ноды "
                               "Seedance 2.5 с включённым draft"}),
                "less_restriction": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "Должно совпадать с черновиком: PiAPI требует "
                               "тот же task_type"}),
            },
            "optional": {
                "service_mode": (SERVICE_MODES, {"default": "default"}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "generate"
    CATEGORY = CATEGORY

    def generate(self, draft_task_id, less_restriction, service_mode="default"):
        api.require_deps()
        draft_task_id = (draft_task_id or "").strip()
        if not draft_task_id:
            raise RuntimeError(
                "Нужен task_id черновика — возьмите его с выхода task_id "
                "ноды Seedance 2.5, запущенной с галкой draft."
            )
        task_type = ("seedance-2.5-less-restriction" if less_restriction
                     else "seedance-2.5")
        payload = {"draft_task_id": draft_task_id, "resolution": "1080p"}
        per = price_per_second(task_type, "1080p")
        print(f"[PiAPI {task_type}] финал 1080p по черновику "
              f"{draft_task_id}: ${per:.3f} за секунду, длительность "
              f"наследуется от черновика")
        return run_task(task_type, payload, "piapi_seedance25_1080p",
                        service_mode, quiet_cost=True)


# ---------------------------------------------------------------------------
# сервисные ноды
# ---------------------------------------------------------------------------

class PiAPIGetTask:
    """Забирает результат уже созданной задачи по task_id — например, после
    отмены очереди или перезапуска ComfyUI. Ждёт завершения, если задача ещё
    в работе."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "task_id": ("STRING", {"default": "", "multiline": False}),
            },
            "optional": {
                "wait": ("BOOLEAN", {"default": True,
                                     "tooltip": "Ждать завершения или упасть, "
                                                "если задача ещё не готова"}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "fetch"
    CATEGORY = CATEGORY

    def fetch(self, task_id, wait=True):
        api.require_deps()
        task_id = task_id.strip()
        if not task_id:
            raise RuntimeError("Пустой task_id")
        if wait:
            data = api.wait_for_task(task_id, est_seconds=180, label="get-task")
        else:
            data = api.get_task(task_id)
            status = str(data.get("status", "")).lower()
            if status not in ("completed", "success", "succeeded"):
                raise RuntimeError(f"Задача ещё не готова: статус {status}")
        url = api.output_video_url(data)
        path = api.download(url, "piapi_task")
        video_obj = VideoFromFile(path) if VideoFromFile else None
        return (video_obj, url, path, task_id)


class PiAPIUploadMedia:
    """Кладёт картинку / видео / аудио / локальный файл в эфемерное хранилище
    PiAPI (живёт 24 ч) и отдаёт публичный URL — его можно вставить в поля
    image_urls / video_refs / audio_refs или в приватную библиотеку."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {},
            "optional": {
                "image": ("IMAGE",),
                "video": ("VIDEO",),
                "audio": ("AUDIO",),
                "file_path": ("STRING", {"default": "", "multiline": False}),
            },
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("url",)
    FUNCTION = "upload"
    CATEGORY = CATEGORY

    def upload(self, image=None, video=None, audio=None, file_path=""):
        api.require_deps()
        if image is not None:
            return (api.upload_image_tensor(image, 1, "upload")[0],)
        if video is not None:
            return (api.upload_video_input(video, "upload")[0],)
        if audio is not None:
            return (api.upload_audio_input(audio)[0],)
        file_path = (file_path or "").strip()
        if file_path.lower().startswith(("http://", "https://")):
            return (file_path,)
        if file_path and os.path.isfile(file_path):
            return (api.upload_file(file_path),)
        raise RuntimeError("Нечего загружать: подключите image/video/audio "
                           "или укажите существующий file_path")


class PiAPIAssetUpload:
    """Приватная библиотека ассетов PiAPI: постоянные референсы персонажей.
    Отдаёт строку asset://<id> — её можно вставить в image_urls / video_refs
    ноды Omni Reference (только с less_restriction = true)."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "asset_type": (["auto", "Image", "Video", "Audio"],
                               {"default": "auto"}),
            },
            "optional": {
                "image": ("IMAGE",),
                "video": ("VIDEO",),
                "audio": ("AUDIO",),
                "source_url": ("STRING", {"default": "", "multiline": False,
                                          "tooltip": "Готовая публичная ссылка "
                                                     "(должна жить ≥24 ч)"}),
                "name": ("STRING", {"default": "", "multiline": False}),
            },
        }

    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("asset_ref", "asset_id")
    FUNCTION = "upload"
    CATEGORY = CATEGORY

    def upload(self, asset_type="auto", image=None, video=None, audio=None,
               source_url="", name=""):
        api.require_deps()
        kind = None
        if image is not None:
            url = api.upload_image_tensor(image, 1, "asset")[0]
            kind = "Image"
        elif video is not None:
            url = api.upload_video_input(video, "asset")[0]
            kind = "Video"
        elif audio is not None:
            url = api.upload_audio_input(audio)[0]
            kind = "Audio"
        elif source_url.strip():
            url = source_url.strip()
            if not url.lower().startswith(("http://", "https://")):
                if os.path.isfile(url):
                    url = api.upload_file(url)
                else:
                    raise RuntimeError(f"Не URL и не существующий файл: {url}")
        else:
            raise RuntimeError("Нечего загружать в библиотеку ассетов")

        if asset_type != "auto":
            kind = asset_type
        asset_id, status = api.asset_upload(url, kind, name or None)
        print(f"[PiAPI] ассет {asset_id} — статус {status}")
        return (f"asset://{asset_id}", asset_id)


class PiAPIRemoveWatermark:
    """Удаление вотермарки с видео (task_type remove-watermark).
    $0.008 за секунду, минимум 5 с, файл до 100 МБ."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {},
            "optional": {
                "video": ("VIDEO",),
                "video_url": ("STRING", {"default": "", "multiline": False}),
                "service_mode": (SERVICE_MODES, {"default": "default"}),
            },
        }

    RETURN_TYPES = RETURN_TYPES
    RETURN_NAMES = RETURN_NAMES
    FUNCTION = "run"
    CATEGORY = CATEGORY

    def run(self, video=None, video_url="", service_mode="default"):
        api.require_deps()
        url = (video_url or "").strip()
        if video is not None:
            url, _ = api.upload_video_input(video, "watermark")
        if not url:
            raise RuntimeError("Нужен вход video или ссылка video_url")

        task_id = api.create_task(MODEL, "remove-watermark",
                                  {"video_url": url}, service_mode)
        print(f"[PiAPI remove-watermark] задача создана: {task_id}")
        data = api.wait_for_task(task_id, est_seconds=150,
                                 label="remove-watermark")
        out_url = api.output_video_url(data)
        path = api.download(out_url, "piapi_nowatermark")
        video_obj = VideoFromFile(path) if VideoFromFile else None
        return (video_obj, out_url, path, task_id)


# ---------------------------------------------------------------------------

NODE_CLASS_MAPPINGS = {
    "PiAPISeedance2TextToVideo": PiAPISeedance2TextToVideo,
    "PiAPISeedance2FirstLastFrame": PiAPISeedance2FirstLastFrame,
    "PiAPISeedance2OmniReference": PiAPISeedance2OmniReference,
    "PiAPISeedance25": PiAPISeedance25,
    "PiAPISeedance25Draft1080p": PiAPISeedance25Draft1080p,
    "PiAPIGetTask": PiAPIGetTask,
    "PiAPIUploadMedia": PiAPIUploadMedia,
    "PiAPIAssetUpload": PiAPIAssetUpload,
    "PiAPIRemoveWatermark": PiAPIRemoveWatermark,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "PiAPISeedance2TextToVideo": "Seedance 2 Text-to-Video (PiAPI)",
    "PiAPISeedance2FirstLastFrame": "Seedance 2 First/Last Frame (PiAPI)",
    "PiAPISeedance2OmniReference": "Seedance 2 Omni Reference (PiAPI)",
    "PiAPISeedance25": "Seedance 2.5 (PiAPI)",
    "PiAPISeedance25Draft1080p": "Seedance 2.5 Draft → 1080p (PiAPI)",
    "PiAPIGetTask": "PiAPI Get Task (по task_id)",
    "PiAPIUploadMedia": "PiAPI Upload Media → URL",
    "PiAPIAssetUpload": "PiAPI Private Asset → asset://",
    "PiAPIRemoveWatermark": "Video Watermark Remover (PiAPI)",
}

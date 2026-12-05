"""
Транспортный слой для PiAPI (https://piapi.ai).

Всё общение с PiAPI идёт через два эндпоинта unified-схемы:
    POST https://api.piapi.ai/api/v1/task        - создать задачу
    GET  https://api.piapi.ai/api/v1/task/{id}   - забрать статус/результат

Плюс вспомогательные:
    POST https://upload.theapi.app/api/ephemeral_resource  - временный хостинг файла (24 ч)
    POST https://api.piapi.ai/api/v1/asset/upload          - приватная библиотека ассетов

Ключ берётся из переменной окружения PIAPI_KEY / PIAPI_API_KEY
или из config.ini рядом с этим файлом:
    [API]
    PIAPI_KEY = ваш-ключ

Хранилище для локальных медиа выбирается секцией [UPLOAD] BACKEND:
    auto  (по умолчанию) - пробуем эфемерное хранилище PiAPI, а если тариф
                           его не даёт (403 "your plan not allowed to upload"),
                           автоматически уходим в хранилище fal
    piapi - только PiAPI
    fal   - только fal (нужен FAL_KEY; берётся в том числе из config.ini
            соседнего пака ComfyUI-fal-Seedance)
"""

import base64
import configparser
import io
import mimetypes
import os
import subprocess
import tempfile
import time
import wave

import numpy as np
import requests

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None

try:
    import folder_paths
except ImportError:  # pragma: no cover
    folder_paths = None


API_BASE = "https://api.piapi.ai/api/v1"
UPLOAD_URL = "https://upload.theapi.app/api/ephemeral_resource"

# Лимит эфемерного хранилища PiAPI — 10 МБ на файл. Держим запас.
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
SAFE_UPLOAD_BYTES = int(9.3 * 1024 * 1024)
# Хранилище fal своих жёстких лимитов не ставит; ограничиваемся лимитами
# самих моделей Seedance (видео до 100-200 МБ).
FAL_SAFE_BYTES = 190 * 1024 * 1024

_CFG_NAME = "config.ini"

# Взводится, когда PiAPI ответил "your plan not allowed to upload":
# дальше в режиме auto все загрузки идут через fal без лишних 403.
_PIAPI_UPLOAD_FORBIDDEN = False


# ---------------------------------------------------------------------------
# ключ
# ---------------------------------------------------------------------------

_CFG_CACHE = {}   # path -> (сигнатура файла, ConfigParser)


def _read_cfg(path):
    """config.ini с любой из ходовых кодировок. На Windows configparser по
    умолчанию читает в cp1252 и падает на кириллице в комментариях.

    Кеш инвалидируется по mtime и размеру файла: правки config.ini
    подхватываются на лету, перезапуск ComfyUI не нужен."""
    try:
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        _CFG_CACHE.pop(path, None)
        return None

    cached = _CFG_CACHE.get(path)
    if cached and cached[0] == sig:
        return cached[1]

    for enc in ("utf-8-sig", "utf-8", "cp1251", None):
        cfg = configparser.ConfigParser()
        try:
            cfg.read(path, encoding=enc)
            _CFG_CACHE[path] = (sig, cfg)
            return cfg
        except (UnicodeDecodeError, configparser.Error):
            continue
    return None


def _cfg_value(path, section, *keys):
    cfg = _read_cfg(path)
    if cfg is None:
        return ""
    for key in keys:
        val = cfg.get(section, key, fallback="").strip()
        if val and "ваш" not in val and "<" not in val and "your" not in val.lower():
            return val
    return ""


def _here(*parts):
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), *parts)


def mask_key(key):
    key = (key or "").strip()
    if len(key) <= 10:
        return "*" * len(key)
    return f"{key[:4]}...{key[-4:]}"


_ANNOUNCED = {}


def _announce(kind, key, source):
    """Пишет в консоль, откуда взят ключ — но только когда он изменился,
    чтобы не спамить на каждой генерации."""
    global _PIAPI_UPLOAD_FORBIDDEN
    fingerprint = (mask_key(key), source)
    previous = _ANNOUNCED.get(kind)
    if previous == fingerprint:
        return
    _ANNOUNCED[kind] = fingerprint
    print(f"[PiAPI] ключ {kind} {mask_key(key)} — источник: {source}")
    if kind == "PiAPI" and previous is not None:
        # Сменили аккаунт — прошлый вердикт по тарифу больше не актуален.
        _PIAPI_UPLOAD_FORBIDDEN = False


def get_api_key():
    """config.ini имеет приоритет над переменной окружения: правишь файл —
    новый ключ подхватывается сразу, без перезапуска ComfyUI."""
    cfg_path = _here(_CFG_NAME)
    key = _cfg_value(cfg_path, "API", "PIAPI_KEY", "PIAPI_API_KEY", "API_KEY")
    if key:
        _announce("PiAPI", key, "config.ini")
        return key

    for var in ("PIAPI_KEY", "PIAPI_API_KEY", "X_API_KEY"):
        val = os.environ.get(var, "").strip()
        if val:
            _announce("PiAPI", val, f"переменная окружения {var}")
            return val

    raise RuntimeError(
        "Ключ PiAPI не найден. Создайте config.ini рядом с нодами:\n"
        "    [API]\n"
        "    PIAPI_KEY = ваш-ключ\n"
        "либо задайте переменную окружения PIAPI_KEY. "
        "Ключ берётся на https://piapi.ai/workspace (раздел API Key)."
    )


def _headers():
    return {"x-api-key": get_api_key(), "Content-Type": "application/json"}


def require_deps():
    if Image is None:
        raise RuntimeError("Pillow не установлен: pip install pillow")
    get_api_key()


# ---------------------------------------------------------------------------
# HTTP с повторами на временных сбоях
# ---------------------------------------------------------------------------

_TRANSIENT = ("502", "503", "504", "gateway", "timeout", "timed out",
              "temporarily", "connection")


def _is_transient(exc_or_text):
    s = str(exc_or_text).lower()
    return any(t in s for t in _TRANSIENT)


def _request(method, url, *, json_body=None, attempts=5, timeout=(15, 120)):
    last = None
    for i in range(attempts):
        try:
            resp = requests.request(method, url, headers=_headers(),
                                    json=json_body, timeout=timeout)
        except (requests.exceptions.Timeout,
                requests.exceptions.ConnectionError) as e:
            last = e
            wait = min(20, 3 * (i + 1))
            print(f"[PiAPI] сеть недоступна ({type(e).__name__}), "
                  f"повтор {i + 1}/{attempts} через {wait} с")
            time.sleep(wait)
            continue

        if resp.status_code in (429, 500, 502, 503, 504) and i < attempts - 1:
            wait = min(30, 3 * (i + 1))
            print(f"[PiAPI] HTTP {resp.status_code}, повтор "
                  f"{i + 1}/{attempts} через {wait} с")
            time.sleep(wait)
            continue

        try:
            data = resp.json()
        except ValueError:
            raise RuntimeError(
                f"PiAPI вернул не-JSON (HTTP {resp.status_code}): "
                f"{resp.text[:400]}"
            )

        if resp.status_code >= 400:
            raise RuntimeError(_error_text(data, resp.status_code))
        return data

    raise RuntimeError(f"PiAPI недоступен: {last}")


def _error_text(data, status=None):
    msg = ""
    if isinstance(data, dict):
        msg = data.get("message") or ""
        err = data.get("error") or (data.get("data") or {}).get("error") or {}
        if isinstance(err, dict):
            detail = err.get("message") or err.get("raw_message") or ""
            if detail and detail not in msg:
                msg = f"{msg} {detail}".strip()
    text = msg or str(data)[:400]

    # PiAPI кладёт настоящую причину в data.logs — короткое message вроде
    # "Invalid input." само по себе ничего не объясняет.
    logs = []
    if isinstance(data, dict):
        raw_logs = (data.get("data") or {}).get("logs") or data.get("logs") or []
        if isinstance(raw_logs, list):
            for item in raw_logs:
                if isinstance(item, str) and item.strip():
                    logs.append(item.strip())
                elif isinstance(item, dict):
                    line = item.get("message") or item.get("msg") or ""
                    if line:
                        logs.append(str(line).strip())
    for line in logs:
        if line not in text:
            text += f"\n  >> {line}"

    if not logs and (len(text.strip()) < 40 or text.strip().lower() in (
            "invalid input.", "invalid input", "bad request", "failed")):
        raw = str(data)
        if raw and raw not in text:
            text += f"\n  >> Сырой ответ PiAPI: {raw[:900]}"
    low = text.lower()
    if "insufficient" in low or "balance" in low or "credit" in low:
        text += ("\n  >> Не хватает баланса PiAPI. Пополните счёт в "
                 "https://piapi.ai/workspace (раздел Billing).")
    if any(t in low for t in ("sensitive", "moderation", "policy", "risk",
                              "community guidelines", "violat", "not eligible",
                              "real person", "visual restriction")):
        text += (
            "\n  >> Это блокировка модерации ByteDance, а не сбой ноды. "
            "Чаще всего срабатывает на РЕФЕРЕНСАХ, а не на промпте:"
            "\n     - узнаваемое лицо реального человека (или фотореалистичное "
            "виртуальное) в картинке/видео — блокируется во ВСЕХ вариантах, "
            "включая -less-restriction;"
            "\n     - узнаваемые персонажи/бренды (IP) в кадре;"
            "\n     - откровенный контент — тут поможет вариант "
            "-less-restriction (галка less_restriction)."
            "\n     Что попробовать: закрыть/замазать лицо в референс-видео "
            "(движение камеры и композиция сохранятся), отдать вместо видео "
            "1-2 картинки, взять стилизованного/нефотореалистичного персонажа. "
            "Повтор того же запроса не поможет — отказ детерминированный.")
    if any(t in low for t in ("prompt is too long", "prompt too long",
                              "text too long", "exceeds maximum length",
                              "exceeds the maximum length", "prompt length")):
        text += ("\n  >> Лимит промпта у Seedance на PiAPI — 4000 символов. "
                 "Уберите повторы и служебные пояснения, оставьте описание "
                 "кадра, движение камеры и роли референсов.")
    if any(t in low for t in ("could not be downloaded from the url",
                              "failed to download media",
                              "context deadline exceeded",
                              "asset library")):
        text += (
            "\n  >> Загрузчик ByteDance не смог вовремя скачать референс по "
            "ссылке. Варианты `-less-restriction` всегда прогоняют медиа через "
            "библиотеку ассетов, поэтому они чувствительны к скорости "
            "источника. Что помогает:"
            "\n     - заливать референсы в JPEG вместо PNG (секция [UPLOAD], "
            "IMAGE_FORMAT = jpeg — это значение по умолчанию): 1.5 МБ против "
            "250 КБ качаются совсем по-разному;"
            "\n     - уменьшить сторону картинки ([UPLOAD] IMAGE_MAX_SIDE = "
            "2048);"
            "\n     - тариф Creator и выше: тогда файлы лягут в хранилище "
            "самого PiAPI (img.theapi.app), откуда их забирают быстро;"
            "\n     - просто повторить запуск — таймаут бывает разовым.")
    if "internal error" in low or "code': 10000" in low or '"code": 10000' in low:
        text += (
            "\n  >> Это сбой на стороне PiAPI/ByteDance без подробностей: "
            "задача создалась, но упала при обработке. Кредиты за провал "
            "возвращаются. Что проверить по порядку:"
            "\n     - просто повторить: такие падения бывают разовыми;"
            "\n     - референс-видео: экзотический кодек (H.265, ProRes), "
            "10 бит, 4:4:4, высокий битрейт или нестандартные стороны роняют "
            "генерацию. Нода теперь сама перекодирует такие ролики — если "
            "выключили это через [UPLOAD] VIDEO_NORMALIZE = never, верните "
            "auto;"
            "\n     - убрать референсы по одному и найти проблемный;"
            "\n     - сменить тир или разрешение — иногда падает конкретная "
            "комбинация.")
    if status == 403 or "not allowed to upload" in low:
        text += ("\n  >> Эфемерная загрузка файлов в PiAPI доступна с тарифа "
                 "Creator. Варианты: поднять тариф, передавать медиа готовыми "
                 "ссылками в полях *_urls, либо включить загрузку через "
                 "хранилище fal — в config.ini рядом с нодами:\n"
                 "       [API]\n       FAL_KEY = ключ-fal\n"
                 "       [UPLOAD]\n       BACKEND = fal\n"
                 "     (при BACKEND = auto нода сама переключится на fal, если "
                 "ключ fal найден — в том числе в соседнем паке "
                 "ComfyUI-fal-Seedance).")
    return f"PiAPI{f' HTTP {status}' if status is not None else ''}: {text}"


# ---------------------------------------------------------------------------
# загрузка медиа во временное хранилище PiAPI
# ---------------------------------------------------------------------------

def safe_bytes():
    """Максимальный комфортный размер файла для текущего хранилища."""
    return FAL_SAFE_BYTES if active_backend() == "fal" else SAFE_UPLOAD_BYTES


def _fal_key():
    """Ключ fal: наш config.ini -> config.ini соседнего пака
    ComfyUI-fal-Seedance -> переменная окружения FAL_KEY.

    Как и ключ PiAPI, читается из файла заново при каждом обращении —
    правка config.ini действует сразу."""
    for path, label in ((_here(_CFG_NAME), "config.ini"),
                        (_here("..", "ComfyUI-fal-Seedance", _CFG_NAME),
                         "config.ini пака ComfyUI-fal-Seedance")):
        val = _cfg_value(path, "API", "FAL_KEY")
        if val:
            _announce("fal", val, label)
            return val
    val = os.environ.get("FAL_KEY", "").strip()
    if val:
        _announce("fal", val, "переменная окружения FAL_KEY")
    return val


def _fal_available():
    try:
        import fal_client  # noqa: F401
    except ImportError:
        return False
    return bool(_fal_key())


def configured_backend():
    """auto | piapi | fal — из env PIAPI_UPLOAD_BACKEND или config.ini
    [UPLOAD] BACKEND."""
    val = (os.environ.get("PIAPI_UPLOAD_BACKEND", "").strip()
           or _cfg_value(_here(_CFG_NAME), "UPLOAD", "BACKEND", "backend")
           or "auto").lower()
    return val if val in ("auto", "piapi", "fal") else "auto"


def image_format():
    """jpeg (по умолчанию) | png — в каком виде заливать референс-картинки.

    PNG на 1.5-2 МБ качает ByteDance долго, и их загрузчик отваливается по
    таймауту ("tos: read body err: context deadline exceeded"). JPEG q92 весит
    в 5-7 раз меньше и для референса визуально неотличим."""
    val = (os.environ.get("PIAPI_IMAGE_FORMAT", "").strip()
           or _cfg_value(_here(_CFG_NAME), "UPLOAD", "IMAGE_FORMAT", "image_format")
           or "jpeg").lower()
    return "png" if val in ("png",) else "jpeg"


def image_max_side():
    """0 — не уменьшать. Иначе большая сторона режется до этого значения:
    ещё один способ ускорить скачивание на стороне PiAPI."""
    raw = (os.environ.get("PIAPI_IMAGE_MAX_SIDE", "").strip()
           or _cfg_value(_here(_CFG_NAME), "UPLOAD", "IMAGE_MAX_SIDE",
                         "image_max_side") or "0")
    try:
        value = int(raw)
    except ValueError:
        return 0
    # Seedance требует 300-6000 px по стороне — меньше 300 ставить нельзя.
    return 0 if value <= 0 else max(300, min(6000, value))


def active_backend():
    """Какое хранилище будет использовано прямо сейчас."""
    mode = configured_backend()
    if mode == "fal":
        return "fal"
    if mode == "piapi":
        return "piapi"
    if _PIAPI_UPLOAD_FORBIDDEN and _fal_available():
        return "fal"
    return "piapi"


def _upload_fal(path: str) -> str:
    import fal_client
    key = _fal_key()
    if key:
        # fal_client читает ключ из окружения — кладём туда актуальное
        # значение из config.ini, затирая возможное устаревшее.
        os.environ["FAL_KEY"] = key
    if not key:
        raise RuntimeError(
            "Запрошена загрузка через fal, но FAL_KEY не найден. Укажите его "
            "в config.ini рядом с нодами:\n    [API]\n    FAL_KEY = ключ\n"
            "либо в переменной окружения FAL_KEY."
        )
    url = fal_client.upload_file(path)
    print(f"[PiAPI] {os.path.basename(path)} загружен в хранилище fal "
          f"({os.path.getsize(path) / 1048576:.1f} МБ)")
    return url


def _upload_piapi_bytes(data: bytes, file_name: str) -> str:
    global _PIAPI_UPLOAD_FORBIDDEN
    if len(data) > MAX_UPLOAD_BYTES:
        raise RuntimeError(
            f"Файл {file_name} весит {len(data) / 1048576:.1f} МБ — "
            f"лимит загрузки PiAPI 10 МБ. Уменьшите разрешение/длительность, "
            f"передайте готовую ссылку в поле *_urls или включите загрузку "
            f"через fal (см. README, секция [UPLOAD])."
        )
    body = {
        "file_name": file_name[:128],
        "file_data": base64.b64encode(data).decode("ascii"),
    }
    try:
        resp = _request("POST", UPLOAD_URL, json_body=body, timeout=(15, 300))
    except RuntimeError as e:
        if _is_upload_forbidden(e):
            _PIAPI_UPLOAD_FORBIDDEN = True
        raise
    url = ((resp or {}).get("data") or {}).get("url")
    if not url:
        raise RuntimeError(f"PiAPI не вернул ссылку на загруженный файл: {resp}")
    return url


def _is_upload_forbidden(exc):
    s = str(exc).lower()
    return ("not allowed to upload" in s or "please upgrade" in s
            or "403" in s and "upload" in s)


def upload_file(path: str) -> str:
    """Кладёт локальный файл в публично доступное хранилище и возвращает URL.

    Основное хранилище — эфемерное у PiAPI (24 ч, 10 МБ, нужен тариф
    Creator+). Если тариф его не даёт, при backend=auto нода автоматически
    переключается на хранилище fal (нужен FAL_KEY)."""
    global _PIAPI_UPLOAD_FORBIDDEN
    backend = active_backend()
    if backend == "fal":
        return _upload_fal(path)

    with open(path, "rb") as f:
        data = f.read()
    try:
        return _upload_piapi_bytes(data, os.path.basename(path))
    except RuntimeError as e:
        if (configured_backend() == "auto" and _is_upload_forbidden(e)
                and _fal_available()):
            _PIAPI_UPLOAD_FORBIDDEN = True
            print("[PiAPI] эфемерная загрузка недоступна на текущем тарифе — "
                  "перехожу на хранилище fal")
            return _upload_fal(path)
        raise


def upload_bytes(data: bytes, file_name: str) -> str:
    """То же самое, но из памяти."""
    if active_backend() == "fal":
        ext = os.path.splitext(file_name)[1] or ".bin"
        fd, tmp = tempfile.mkstemp(suffix=ext)
        os.close(fd)
        try:
            with open(tmp, "wb") as f:
                f.write(data)
            return _upload_fal(tmp)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    try:
        return _upload_piapi_bytes(data, file_name)
    except RuntimeError as e:
        if (configured_backend() == "auto" and _is_upload_forbidden(e)
                and _fal_available()):
            print("[PiAPI] эфемерная загрузка недоступна на текущем тарифе — "
                  "перехожу на хранилище fal")
            return upload_bytes(data, file_name)
        raise


# ---- изображения -----------------------------------------------------------

def tensor_batch_to_pil(image_tensor):
    """IMAGE-тензор ComfyUI (B,H,W,C float 0..1) -> список PIL.Image."""
    if Image is None:
        raise RuntimeError("Pillow не установлен: pip install pillow")
    arr = image_tensor.cpu().numpy() if hasattr(image_tensor, "cpu") \
        else np.asarray(image_tensor)
    if arr.ndim == 3:
        arr = arr[None, ...]
    out = []
    for frame in arr:
        frame = np.clip(frame * 255.0, 0, 255).astype(np.uint8)
        out.append(Image.fromarray(frame))
    return out


def _encode_pil(img):
    """Кодирует картинку под заливку: по умолчанию JPEG (быстро качается на
    стороне PiAPI), PNG — если явно попрошен в [UPLOAD] IMAGE_FORMAT."""
    limit = safe_bytes()

    max_side = image_max_side()
    if max_side and max(img.size) > max_side:
        ratio = max_side / float(max(img.size))
        new_size = (max(1, int(img.size[0] * ratio)),
                    max(1, int(img.size[1] * ratio)))
        print(f"[PiAPI] картинка уменьшена {img.size} -> {new_size} "
              f"(IMAGE_MAX_SIDE={max_side})")
        img = img.resize(new_size, Image.LANCZOS)

    if image_format() == "png":
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        if buf.tell() <= limit:
            return buf.getvalue(), "png"
        print("[PiAPI] PNG не влез в лимит — перекодирую в JPEG")

    rgb = img.convert("RGB")
    for quality in (92, 88, 82, 74):
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=quality, optimize=True)
        if buf.tell() <= limit:
            return buf.getvalue(), "jpg"

    scaled = rgb
    for _ in range(4):
        w, h = scaled.size
        scaled = scaled.resize((max(64, w // 2), max(64, h // 2)), Image.LANCZOS)
        buf = io.BytesIO()
        scaled.save(buf, format="JPEG", quality=90, optimize=True)
        if buf.tell() <= limit:
            print(f"[PiAPI] картинка уменьшена до {scaled.size} — "
                  f"иначе не влезала в лимит {limit / 1048576:.0f} МБ")
            return buf.getvalue(), "jpg"
    raise RuntimeError(
        f"Не удалось ужать картинку под лимит {limit / 1048576:.0f} МБ")


def upload_image_tensor(image_tensor, limit=1, prefix="image"):
    """Первые `limit` кадров IMAGE-входа -> список URL."""
    urls = []
    for i, img in enumerate(tensor_batch_to_pil(image_tensor)[:limit]):
        data, ext = _encode_pil(img)
        urls.append(upload_bytes(data, f"{prefix}_{i}.{ext}"))
    return urls


# ---- видео -----------------------------------------------------------------

def _ffmpeg_exe():
    import shutil
    p = shutil.which("ffmpeg")
    if p:
        return p
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def probe_video(path):
    """(длительность_с, ширина, высота) по метаданным контейнера."""
    info = probe_video_full(path)
    return info["duration"], info["width"], info["height"]


def probe_video_full(path):
    """Всё, что нужно знать о референс-ролике перед отправкой."""
    info = {"duration": None, "width": None, "height": None,
            "codec": None, "pix_fmt": None}
    try:
        import av
        with av.open(path) as c:
            if c.duration:
                info["duration"] = c.duration / 1_000_000.0
            v = c.streams.video[0]
            if info["duration"] is None and v.duration and v.time_base:
                info["duration"] = float(v.duration * v.time_base)
            cc = v.codec_context
            info["width"], info["height"] = cc.width, cc.height
            info["codec"] = getattr(cc, "name", None)
            try:
                info["pix_fmt"] = cc.pix_fmt
            except Exception:
                pass
    except Exception:
        pass
    return info


def video_normalize_mode():
    """auto (по умолчанию) | always | never — приводить ли референс-видео
    к «скучному» H.264 перед отправкой."""
    val = (os.environ.get("PIAPI_VIDEO_NORMALIZE", "").strip()
           or _cfg_value(_here(_CFG_NAME), "UPLOAD", "VIDEO_NORMALIZE",
                         "video_normalize") or "auto").lower()
    return val if val in ("auto", "always", "never") else "auto"


# Свыше этого битрейта ролик считаем «тяжёлым» и перекодируем.
NORMALIZE_BITRATE_LIMIT = 12_000_000
NORMALIZE_MAX_SIDE = 1920


def _needs_normalize(info, size_bytes):
    """Почему ролик стоит перекодировать. Пустой список — можно слать как есть."""
    reasons = []
    codec = (info.get("codec") or "").lower()
    pix_fmt = (info.get("pix_fmt") or "").lower()
    w, h = info.get("width"), info.get("height")
    dur = info.get("duration")

    if codec and codec not in ("h264", "libx264", "avc1"):
        reasons.append(f"кодек {codec}")
    if pix_fmt and pix_fmt not in ("yuv420p", "yuvj420p"):
        reasons.append(f"формат пикселей {pix_fmt}")
    if w and h and (w % 2 or h % 2):
        reasons.append(f"нечётные стороны {w}x{h}")
    if w and h and max(w, h) > NORMALIZE_MAX_SIDE:
        reasons.append(f"сторона {max(w, h)} px > {NORMALIZE_MAX_SIDE}")
    if dur and dur > 0 and size_bytes * 8 / dur > NORMALIZE_BITRATE_LIMIT:
        reasons.append(f"битрейт ~{size_bytes * 8 / dur / 1e6:.0f} Мбит/с")
    return reasons


def _normalize_video(src, duration):
    """H.264 High, yuv420p, стороны кратны 2, длинная сторона <= 1920.
    Именно такие ролики Seedance переваривает без сюрпризов."""
    exe = _ffmpeg_exe()
    if not exe:
        print("[PiAPI] ffmpeg не найден — отправляю референс-видео как есть "
              "(pip install imageio-ffmpeg, если PiAPI будет его отвергать)")
        return None
    fd, tmp = tempfile.mkstemp(suffix=".mp4")
    os.close(fd)
    vf = (f"scale='if(gt(max(iw,ih),{NORMALIZE_MAX_SIDE}),"
          f"if(gte(iw,ih),{NORMALIZE_MAX_SIDE},-2),iw)':"
          f"'if(gt(max(iw,ih),{NORMALIZE_MAX_SIDE}),"
          f"if(gte(iw,ih),-2,{NORMALIZE_MAX_SIDE}),ih)',"
          f"pad=ceil(iw/2)*2:ceil(ih/2)*2")
    cmd = [exe, "-y", "-i", src, "-map", "0:v:0", "-map", "0:a?",
           "-c:v", "libx264", "-profile:v", "high", "-pix_fmt", "yuv420p",
           "-crf", "20", "-preset", "veryfast", "-vf", vf,
           "-movflags", "+faststart", "-c:a", "aac", "-b:a", "128k", tmp]
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0 or not os.path.getsize(tmp):
        try:
            os.unlink(tmp)
        except OSError:
            pass
        print("[PiAPI] не удалось перекодировать референс-видео: "
              f"{proc.stderr.decode('utf-8', 'ignore')[-200:]}")
        return None
    return tmp


def _shrink_video(src, duration):
    """Пережимает mp4 так, чтобы влезть в 10 МБ. Возвращает путь к tmp-файлу."""
    exe = _ffmpeg_exe()
    if not exe:
        raise RuntimeError(
            f"Видео тяжелее {safe_bytes() / 1048576:.0f} МБ, а ffmpeg не "
            f"найден — нечем пережать. Установите imageio-ffmpeg "
            f"(pip install imageio-ffmpeg) либо подрежьте ролик вручную."
        )
    dur = duration or 15.0
    # целимся чуть ниже лимита активного хранилища
    budget_mb = max(1.0, safe_bytes() / 1048576.0 * 0.92)
    target_kbps = max(320, int(budget_mb * 8 * 1024 / max(dur, 1.0)))
    fd, tmp = tempfile.mkstemp(suffix=".mp4")
    os.close(fd)
    cmd = [exe, "-y", "-i", src,
           "-c:v", "libx264", "-b:v", f"{target_kbps}k",
           "-maxrate", f"{int(target_kbps * 1.3)}k", "-bufsize", f"{target_kbps * 2}k",
           "-vf", "scale='min(1280,iw)':-2", "-pix_fmt", "yuv420p",
           "-preset", "veryfast", "-movflags", "+faststart",
           "-c:a", "aac", "-b:a", "96k", tmp]
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0 or not os.path.getsize(tmp):
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise RuntimeError(
            "ffmpeg не смог пережать видео под лимит хранилища: "
            f"{proc.stderr.decode('utf-8', 'ignore')[-300:]}"
        )
    print(f"[PiAPI] референс-видео пережато до "
          f"{os.path.getsize(tmp) / 1048576:.1f} МБ ({target_kbps} кбит/с)")
    return tmp


def upload_video_input(video, label="video"):
    """VIDEO-вход ComfyUI / путь / URL -> (url, длительность_с)."""
    if isinstance(video, str) and video.lower().startswith(("http://", "https://")):
        return video, None

    src, tmp_src = None, None
    if isinstance(video, str):
        if not os.path.isfile(video):
            raise RuntimeError(f"Видео не найдено: {video}")
        src = video
    else:
        if hasattr(video, "get_stream_source"):
            try:
                s = video.get_stream_source()
                if isinstance(s, str) and os.path.isfile(s):
                    src = s
            except Exception:
                pass
        if src is None:
            fd, tmp_src = tempfile.mkstemp(suffix=".mp4")
            os.close(fd)
            video.save_to(tmp_src)
            src = tmp_src

    tmp_norm = tmp_small = None
    try:
        info = probe_video_full(src)
        dur, w, h = info["duration"], info["width"], info["height"]
        size = os.path.getsize(src)
        specs = ", ".join(x for x in (
            f"{dur:.2f} с" if dur else "",
            f"{w}x{h}" if w and h else "",
            info.get("codec") or "",
            info.get("pix_fmt") or "") if x)
        print(f"[PiAPI] {label}: {size / 1048576:.1f} МБ"
              + (f", {specs}" if specs else ""))

        mode = video_normalize_mode()
        reasons = _needs_normalize(info, size)
        if mode == "always" or (mode == "auto" and reasons):
            why = ", ".join(reasons) if reasons else "режим always"
            print(f"[PiAPI] {label}: перекодирую в H.264 yuv420p ({why}) — "
                  f"экзотические кодеки и профили Seedance часто роняют "
                  f"генерацию в Internal error")
            tmp_norm = _normalize_video(src, dur)
            if tmp_norm:
                src = tmp_norm
                after = probe_video_full(src)
                print(f"[PiAPI] {label}: после перекодирования "
                      f"{os.path.getsize(src) / 1048576:.1f} МБ, "
                      f"{after['width']}x{after['height']}, "
                      f"{after.get('codec')}, {after.get('pix_fmt')}")

        if os.path.getsize(src) > safe_bytes():
            tmp_small = _shrink_video(src, dur)
            src = tmp_small
        return upload_file(src), dur
    finally:
        for p in (tmp_src, tmp_norm, tmp_small):
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass


# ---- аудио -----------------------------------------------------------------

def upload_audio_input(audio, label="audio"):
    """AUDIO-вход ComfyUI ({'waveform': (B,C,T), 'sample_rate': int}) -> (url, длительность)."""
    if isinstance(audio, str):
        if audio.lower().startswith(("http://", "https://")):
            return audio, None
        if not os.path.isfile(audio):
            raise RuntimeError(f"Аудио не найдено: {audio}")
        return upload_file(audio), None

    wf = audio["waveform"]
    sr = int(audio["sample_rate"])
    arr = wf[0].cpu().numpy() if hasattr(wf, "cpu") else np.asarray(wf)[0]  # (C, T)
    arr = np.clip(arr, -1.0, 1.0)
    dur = arr.shape[1] / float(sr) if arr.ndim == 2 and sr else None

    pcm = (arr * 32767.0).astype("<i2")
    fd, tmp = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    try:
        with wave.open(tmp, "wb") as w:
            w.setnchannels(pcm.shape[0])
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(pcm.T.tobytes())
        if os.path.getsize(tmp) > safe_bytes():
            exe = _ffmpeg_exe()
            if not exe:
                raise RuntimeError(
                    "WAV тяжелее 10 МБ, ffmpeg не найден. Подключите более "
                    "короткое аудио или передайте ссылку на mp3."
                )
            fd2, mp3 = tempfile.mkstemp(suffix=".mp3")
            os.close(fd2)
            subprocess.run([exe, "-y", "-i", tmp, "-b:a", "128k", mp3],
                           capture_output=True)
            try:
                os.unlink(tmp)
            finally:
                tmp = mp3
        return upload_file(tmp), dur
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def resolve_media_list(text, limit):
    """Многострочное поле: каждая строка — URL, asset://<id> или локальный путь.
    Локальные файлы заливаются в эфемерное хранилище PiAPI."""
    urls = []
    if limit is not None and limit <= 0:
        return urls
    for line in (str(text) if text is not None else "").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.lower().startswith(("http://", "https://", "asset://", "data:")):
            urls.append(line)
        elif os.path.isfile(line):
            urls.append(upload_file(line))
        elif any(ch in line for ch in "/\\."):
            raise RuntimeError(f"Файл не найден и это не URL: {line}")
        else:
            print(f"[PiAPI] строка «{line}» не похожа на путь или URL — пропускаю")
        if len(urls) >= limit:
            break
    return urls


# ---------------------------------------------------------------------------
# приватная библиотека ассетов
# ---------------------------------------------------------------------------

def asset_upload(url, asset_type=None, name=None, wait=True, timeout=180):
    body = {"url": url}
    if asset_type:
        body["asset_type"] = asset_type
    if name:
        body["name"] = name
    resp = _request("POST", f"{API_BASE}/asset/upload", json_body=body)
    data = resp.get("data", resp) if isinstance(resp, dict) else {}
    asset_id = data.get("asset_id")
    if not asset_id:
        raise RuntimeError(f"PiAPI не вернул asset_id: {resp}")
    if not wait:
        return asset_id, data.get("status", "Processing")

    start = time.time()
    status = data.get("status", "Processing")
    while str(status).lower() == "processing" and time.time() - start < timeout:
        time.sleep(3)
        got = _request("GET", f"{API_BASE}/asset/{asset_id}")
        d = got.get("data", got) if isinstance(got, dict) else {}
        status = d.get("status", "Processing")
        if str(status).lower() == "failed":
            raise RuntimeError(f"PiAPI не смог обработать ассет: {d.get('error')}")
    return asset_id, status


# ---------------------------------------------------------------------------
# задачи
# ---------------------------------------------------------------------------

def summarize_payload(payload, limit=90):
    """Компактный дамп input'а для сообщений об ошибке: длинные строки и
    ссылки режем, структуру сохраняем."""
    def shrink(value):
        if isinstance(value, str):
            return value if len(value) <= limit else value[:limit] + "…"
        if isinstance(value, list):
            return [shrink(v) for v in value]
        if isinstance(value, dict):
            return {k: shrink(v) for k, v in value.items()}
        return value

    import json as _json
    try:
        return _json.dumps(shrink(payload), ensure_ascii=False)
    except Exception:
        return str(payload)[:600]


def create_task(model, task_type, input_payload, service_mode=""):
    body = {"model": model, "task_type": task_type, "input": input_payload}
    if service_mode and service_mode != "default":
        body["config"] = {"service_mode": service_mode}
    try:
        resp = _request("POST", f"{API_BASE}/task", json_body=body)
    except RuntimeError as e:
        raise RuntimeError(
            f"{e}\n  >> Запрос: model={model}, task_type={task_type}"
            f"\n  >> input: {summarize_payload(input_payload)}"
        ) from e
    data = (resp or {}).get("data") or {}
    task_id = data.get("task_id")
    if not task_id:
        raise RuntimeError(_error_text(resp))
    return task_id


def get_task(task_id):
    resp = _request("GET", f"{API_BASE}/task/{task_id}")
    return (resp or {}).get("data") or {}


def cancel_task(task_id):
    try:
        _request("POST", f"{API_BASE}/task/{task_id}/cancel", attempts=1)
        return True
    except Exception:
        return False


def wait_for_task(task_id, est_seconds=180, poll=3.0, label=""):
    """Ждёт завершения задачи, рисуя прогресс в ComfyUI. Возвращает data-объект."""
    try:
        from comfy.utils import ProgressBar
        pbar = ProgressBar(100)
    except Exception:
        pbar = None
    try:
        import comfy.model_management as mm
    except ImportError:
        mm = None

    def set_progress(v):
        if pbar is not None:
            pbar.update_absolute(int(min(99, max(0, v))), 100)

    start = time.time()
    last_status = None
    while True:
        if mm is not None:
            try:
                mm.throw_exception_if_processing_interrupted()
            except Exception:
                cancel_task(task_id)
                print(f"[PiAPI] отменено. task_id={task_id} — задачу можно "
                      f"дозабрать нодой «PiAPI Get Task».")
                raise

        data = get_task(task_id)
        status = str(data.get("status", "")).lower()
        if status != last_status:
            last_status = status
            print(f"[PiAPI {label}] статус: {status or '?'} (task_id={task_id})")

        if status in ("completed", "success", "succeeded"):
            if pbar is not None:
                pbar.update_absolute(100, 100)
            return data
        if status in ("failed", "error", "cancelled", "canceled"):
            raise RuntimeError(_error_text({"message": "задача провалена",
                                            "error": data.get("error") or {},
                                            "logs": data.get("logs") or []}))

        elapsed = time.time() - start
        if status in ("pending", "staged", "queued", ""):
            set_progress(min(8, 2 + elapsed / 30))
        else:
            set_progress(min(97, 8 + (elapsed / max(est_seconds, 1)) * 89))
        time.sleep(poll)


def output_video_url(data):
    out = data.get("output") or {}
    if isinstance(out, str):
        return out
    for key in ("video", "video_url", "url", "result_url"):
        val = out.get(key)
        if isinstance(val, str) and val.startswith("http"):
            return val
        if isinstance(val, dict):
            inner = val.get("url") or val.get("video_url")
            if inner:
                return inner
    works = out.get("works") or out.get("video_urls")
    if isinstance(works, list) and works:
        first = works[0]
        if isinstance(first, str):
            return first
        if isinstance(first, dict):
            v = first.get("video") or {}
            return v.get("resource") or v.get("url") or first.get("url")
    raise RuntimeError(f"PiAPI не вернул ссылку на видео. output={out}")


# ---------------------------------------------------------------------------
# скачивание результата
# ---------------------------------------------------------------------------

VIDEO_EXTS = (".mp4", ".webm", ".mov", ".mkv", ".gif")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp")


def download(url, prefix, ext=None, allowed=VIDEO_EXTS, fallback=".mp4"):
    out_dir = folder_paths.get_output_directory() if folder_paths \
        else tempfile.gettempdir()
    os.makedirs(out_dir, exist_ok=True)
    if not ext:
        ext = os.path.splitext(url.split("?")[0].split("#")[0])[1].lower()
        if ext not in allowed:
            ext = fallback
    idx = 0
    while True:
        path = os.path.join(out_dir, f"{prefix}_{idx:05d}{ext}")
        if not os.path.exists(path):
            break
        idx += 1

    last = None
    for i in range(5):
        try:
            resp = requests.get(url, stream=True, timeout=(15, 300))
            resp.raise_for_status()
            with open(path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1 << 20):
                    f.write(chunk)
            return path
        except (requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
                requests.exceptions.ChunkedEncodingError,
                requests.exceptions.HTTPError) as e:
            last = e
            wait = min(20, 3 * (i + 1))
            print(f"[PiAPI] сбой скачивания ({type(e).__name__}), "
                  f"повтор {i + 1}/5 через {wait} с")
            time.sleep(wait)
    raise RuntimeError(
        f"Результат сгенерирован, но не скачался ({type(last).__name__}). "
        f"Ссылка есть на строковом выходе ноды: {url}"
    )


def output_image_urls(data):
    """Все ссылки на картинки из ответа PiAPI (одиночная генерация и батч)."""
    out = data.get("output") or {}
    if isinstance(out, str):
        return [out] if out.startswith("http") else []

    urls = []

    def add(value):
        if isinstance(value, str) and value.startswith("http"):
            urls.append(value)
        elif isinstance(value, dict):
            for key in ("url", "image_url", "resource"):
                inner = value.get(key)
                if isinstance(inner, str) and inner.startswith("http"):
                    urls.append(inner)
                    return
            image = value.get("image")
            if isinstance(image, (str, dict)):
                add(image)

    for key in ("image_url", "url", "image"):
        add(out.get(key))
    for key in ("image_urls", "images", "urls", "works"):
        value = out.get(key)
        if isinstance(value, list):
            for item in value:
                add(item)

    seen, unique = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            unique.append(u)
    if not unique:
        raise RuntimeError(f"PiAPI не вернул ссылку на картинку. output={out}")
    return unique


def download_image(url, prefix):
    return download(url, prefix, allowed=IMAGE_EXTS, fallback=".png")


def images_to_tensor(paths):
    """Список файлов -> IMAGE-батч ComfyUI (B,H,W,C float 0..1).

    Если картинки разного размера, батч собрать нельзя — приводим к размеру
    первой и предупреждаем."""
    import torch
    if Image is None:
        raise RuntimeError("Pillow не установлен: pip install pillow")

    frames, target = [], None
    for path in paths:
        img = Image.open(path).convert("RGB")
        if target is None:
            target = img.size
        elif img.size != target:
            print(f"[PiAPI] {os.path.basename(path)} имеет размер {img.size} "
                  f"вместо {target} — привожу к размеру первой картинки, "
                  f"иначе ComfyUI не соберёт батч")
            img = img.resize(target, Image.LANCZOS)
        frames.append(np.asarray(img, dtype=np.float32) / 255.0)
    return torch.from_numpy(np.stack(frames))


def guess_ext(name, default=".mp4"):
    ext = os.path.splitext(name)[1].lower()
    if ext:
        return ext
    guessed = mimetypes.guess_extension(name) or default
    return guessed

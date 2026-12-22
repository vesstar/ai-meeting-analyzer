import json
import math
import os
import subprocess
import wave
from pathlib import Path

import numpy as np

MAX_BYTES = 100_000_000
MAX_SECONDS = 300
SAMPLE_RATE = 16_000
SUFFIXES = {".mp4", ".webm"}


class VideoError(Exception):
    pass


def run_media(env_name, args):
    program = os.getenv(env_name, env_name.lower())
    try:
        return subprocess.run(
            [program, *args], capture_output=True, check=True, timeout=120
        ).stdout
    except FileNotFoundError as exc:
        raise VideoError(f"Установите {env_name} или укажите путь к нему в .env.local.") from exc
    except subprocess.TimeoutExpired as exc:
        raise VideoError(f"{env_name} не успел прочитать запись. Попробуйте перекодировать её.") from exc
    except subprocess.CalledProcessError as exc:
        raise VideoError(f"{env_name} не смог прочитать запись. Проверьте, что видео открывается.") from exc


def probe_video(path: Path):
    if not path.is_file() or path.stat().st_size == 0:
        raise VideoError("Видеофайл отсутствует или пуст.")
    if path.stat().st_size > MAX_BYTES:
        raise VideoError("Размер записи превышает 100 МБ.")

    data = json.loads(run_media("FFPROBE", [
        "-v", "error", "-protocol_whitelist", "file",
        "-show_format", "-show_streams", "-of", "json", str(path.resolve()),
    ]))
    metadata = data.get("format", {})
    formats = metadata.get("format_name", "").split(",")
    container = None
    if "webm" in formats:
        with path.open("rb") as file:
            header = file.read(4096)
        if header.startswith(b"\x1aE\xdf\xa3") and b"B\x82\x84webm" in header:
            container = ".webm"
    elif "mp4" in formats:
        brand = metadata.get("tags", {}).get("major_brand", "").strip().lower()
        if brand and not brand.startswith(("qt", "3g")):
            container = ".mp4"
    suffix = path.suffix.lower()
    if container is None or (suffix in SUFFIXES and suffix != container):
        raise VideoError("Контейнер записи должен соответствовать расширению MP4 или WebM.")

    streams = data.get("streams", [])
    if not any(s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic") for s in streams):
        raise VideoError("В файле нет видеодорожки.")
    if not any(s.get("codec_type") == "audio" for s in streams):
        raise VideoError("В файле нет аудиодорожки. Выберите запись со звуком.")
    try:
        duration = float(metadata["duration"])
    except (KeyError, ValueError, TypeError) as exc:
        raise VideoError("Длительность записи неизвестна. Пересохраните видео в MP4 или WebM.") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise VideoError("Не удалось определить длительность записи.")
    if duration > MAX_SECONDS:
        raise VideoError("Длительность записи превышает 5 минут.")


def extract_audio(path: Path, wav: Path):
    run_media("FFMPEG", [
        "-nostdin", "-v", "error", "-protocol_whitelist", "file",
        "-copyts", "-start_at_zero", "-i", str(path.resolve()),
        "-map", "0:a:0", "-vn", "-t", str(MAX_SECONDS + 1),
        "-af", "aresample=async=1:first_pts=0",
        "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(wav),
    ])
    with wave.open(str(wav), "rb") as reader:
        count = reader.getnframes()
        if count > (MAX_SECONDS + 0.1) * SAMPLE_RATE:
            raise VideoError("Длительность записи превышает 5 минут.")
        if not count:
            raise VideoError("Аудиодорожка пуста. Проверьте звук в записи.")
        return np.frombuffer(reader.readframes(count), dtype="<i2").astype(np.float32) / 32768

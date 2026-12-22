import os
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from openai import APIError, AuthenticationError, NotFoundError, OpenAI, RateLimitError

from .media import VideoError, extract_audio, probe_video

MODEL = "gpt-4o-transcribe-diarize"


def transcription_cost(usage):
    if getattr(usage, "type", None) != "tokens":
        return None
    details = usage.input_token_details
    if details is None or details.audio_tokens is None or details.text_tokens is None:
        return None
    usd = (
        details.audio_tokens * 6 + details.text_tokens * Decimal("2.50")
        + usage.output_tokens * 10
    ) / 1_000_000
    return {"usd": str(usd), "rub": str(usd * 105)}


def transcribe_cloud(path: Path, *, scratch_dir=None):
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key:
        raise VideoError("Добавьте OPENAI_API_KEY для облачной расшифровки.")
    probe_video(path)

    with TemporaryDirectory(prefix="audio-", dir=scratch_dir) as directory:
        wav = Path(directory) / "audio.wav"
        extract_audio(path, wav)
        try:
            with wav.open("rb") as audio, OpenAI(api_key=key, timeout=90, max_retries=0) as client:
                response = client.audio.transcriptions.create(
                    model=MODEL, file=audio, response_format="diarized_json",
                    chunking_strategy="auto", language="ru",
                )
        except AuthenticationError:
            raise VideoError("Проверьте OPENAI_API_KEY для облачной расшифровки.") from None
        except NotFoundError:
            raise VideoError("Модель gpt-4o-transcribe-diarize недоступна с этим ключом.") from None
        except RateLimitError:
            raise VideoError("Проверьте квоту OpenAI и повторите облачную расшифровку.") from None
        except (APIError, ImportError):
            raise VideoError("Не удалось получить облачную расшифровку. Проверьте подключение к OpenAI.") from None

    rows = []
    speakers = {}
    for part in response.segments:
        text = part.text.strip()
        if not text:
            continue
        speaker = part.speaker
        number = speakers.setdefault(speaker, len(speakers) + 1) if speaker else None
        rows.append({
            "id": f"u{len(rows) + 1:04d}",
            "start": part.start,
            "end": part.end,
            "speaker": f"Спикер {number}" if number is not None else None,
            "text": text,
        })
    if not rows:
        raise VideoError("OpenAI не вернул речевых фрагментов. Проверьте звук в видео.")
    return rows, transcription_cost(getattr(response, "usage", None))

import os
from functools import lru_cache
from pathlib import Path

import numpy as np
import sherpa_onnx as sherpa

from .media import MAX_SECONDS, SAMPLE_RATE, VideoError


def models_dir():
    return Path(os.getenv("GIGAAM_MODELS_DIR", "C:/GigaAM"))


def model_file(folder, name):
    path = folder / name
    if not path.is_file():
        raise VideoError(f"Файл модели {name} отсутствует. Проверьте путь к моделям в .env.local.")
    return str(path)


@lru_cache(maxsize=1)
def recognizer():
    base = Path(os.getenv("GIGAAM_ASR_DIR") or models_dir())
    return sherpa.OfflineRecognizer.from_transducer(
        encoder=model_file(base, "encoder.int8.onnx"),
        decoder=model_file(base, "decoder.onnx"),
        joiner=model_file(base, "joiner.onnx"),
        tokens=model_file(base, "tokens.txt"),
        model_type="nemo_transducer",
        num_threads=2,
    )


def speech_ranges(audio):
    config = sherpa.VadModelConfig()
    config.silero_vad.model = model_file(models_dir(), "silero_vad.onnx")
    config.silero_vad.min_silence_duration = 0.35
    config.silero_vad.max_speech_duration = MAX_SECONDS + 1
    config.sample_rate = SAMPLE_RATE
    vad = sherpa.VoiceActivityDetector(config, buffer_size_in_seconds=MAX_SECONDS + 2)
    window = config.silero_vad.window_size
    for offset in range(0, len(audio), window):
        samples = audio[offset:offset + window]
        vad.accept_waveform(np.pad(samples, (0, window - len(samples))))
    vad.flush()

    previous_end = 0
    chunk_length = 15 * SAMPLE_RATE
    while not vad.empty():
        segment = vad.front
        start = max(previous_end, segment.start)
        end = min(len(audio), segment.start + len(segment.samples))
        vad.pop()
        for offset in range(start, end, chunk_length):
            yield offset, min(end, offset + chunk_length)
        previous_end = max(previous_end, end)


def recognize(audio):
    engine = recognizer()
    for start, end in speech_ranges(audio):
        stream = engine.create_stream()
        stream.accept_waveform(SAMPLE_RATE, audio[start:end])
        engine.decode_stream(stream)
        result = stream.result
        text = result.text.strip()
        if not text:
            continue
        elapsed = (end - start) / SAMPLE_RATE
        timestamps = [t for t in result.timestamps if 0 <= t < elapsed]
        begin = min(timestamps) if timestamps else 0
        finish = min(elapsed, max(timestamps) + 0.25) if timestamps else elapsed
        yield round(start / SAMPLE_RATE + begin, 3), round(start / SAMPLE_RATE + finish, 3), text

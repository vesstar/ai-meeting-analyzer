import os
from collections import defaultdict
from functools import lru_cache

import sherpa_onnx as sherpa

from .media import SAMPLE_RATE, VideoError
from .speech import model_file, models_dir


@lru_cache(maxsize=1)
def diarizer():
    base = models_dir()
    try:
        threshold = float(os.getenv("DIARIZATION_THRESHOLD", "0.65"))
        if not 0 < threshold <= 2:
            raise ValueError
    except ValueError as exc:
        raise VideoError("Укажите DIARIZATION_THRESHOLD больше 0 и не выше 2.") from exc
    config = sherpa.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=model_file(base, "sherpa-onnx-pyannote-segmentation-3-0/model.onnx"),
            ),
        ),
        embedding=sherpa.SpeakerEmbeddingExtractorConfig(
            model=model_file(base, "3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx"),
        ),
        clustering=sherpa.FastClusteringConfig(num_clusters=-1, threshold=threshold),
        min_duration_on=0.3,
        min_duration_off=0.5,
    )
    if not config.validate():
        raise VideoError("Проверьте совместимость файлов моделей диаризации.")
    return sherpa.OfflineSpeakerDiarization(config)


def speaker_turns(audio):
    engine = diarizer()
    if engine.sample_rate != SAMPLE_RATE:
        raise VideoError("Модель диаризации должна принимать аудио 16 кГц.")
    speakers = {}
    for turn in engine.process(audio).sort_by_start_time():
        number = speakers.setdefault(turn.speaker, len(speakers) + 1)
        yield turn.start, turn.end, number


def choose_speaker(start, end, turns):
    coverage = defaultdict(float)
    last_end = {}
    for turn_start, turn_end, speaker in turns:
        left = max(start, turn_start, last_end.get(speaker, start))
        right = min(end, turn_end)
        if right > left:
            coverage[speaker] += right - left
            last_end[speaker] = right
    if not coverage:
        return None
    ranked = sorted(coverage.items(), key=lambda entry: entry[1], reverse=True)
    speaker, overlap = ranked[0]
    if overlap < (end - start) * 0.5 or (len(ranked) > 1 and ranked[1][1] >= overlap * 0.5):
        return None
    return f"Спикер {speaker}"

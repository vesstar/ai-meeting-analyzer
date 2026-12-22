from pathlib import Path
from tempfile import TemporaryDirectory

from .diarization import choose_speaker, speaker_turns
from .media import VideoError, extract_audio, probe_video
from .speech import recognize


def process_video(path: Path | str, *, scratch_dir: Path | None = None) -> list[dict]:
    """Return timestamped utterances for a local file owned by the caller."""
    path = Path(path)
    probe_video(path)
    with TemporaryDirectory(prefix="audio-", dir=scratch_dir) as directory:
        audio = extract_audio(path, Path(directory) / "audio.wav")
    utterances = list(recognize(audio))
    if not utterances:
        raise VideoError("Речь не распознана. Попробуйте запись с более отчётливой речью.")
    turns = list(speaker_turns(audio))
    return [
        {
            "id": f"u{index:04d}",
            "start": start,
            "end": end,
            "text": text,
            "speaker": choose_speaker(start, end, turns),
        }
        for index, (start, end, text) in enumerate(utterances, start=1)
    ]

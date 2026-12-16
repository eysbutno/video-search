"""Transcribe a video or audio file locally with OpenAI Whisper.

Requires ffmpeg and ffprobe on PATH: Whisper decodes the audio with ffmpeg, and ffprobe
(installed with it) detects files that have no audio.

Usage: python vsearch/transcribe.py path/to/video.mp4
"""

import argparse
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import TypedDict

import whisper
import yaml

ROOT = Path(__file__).resolve().parent.parent


class Segment(TypedDict):
    start: float  # seconds from the start of the file
    end: float
    text: str


def _load_config() -> str:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)["models"]["transcribe_model"]


def _has_audio(path: str | Path) -> bool:
    command = ["ffprobe", "-v", "error", "-select_streams", "a",
               "-show_entries", "stream=index", "-of", "csv=p=0", str(path)]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    return bool(result.stdout.strip())


@lru_cache(maxsize=1)
def _load_model(name: str) -> whisper.Whisper:
    """Load a model once and reuse it across calls (on the GPU if available)."""
    return whisper.load_model(name)


def transcribe(path: str | Path) -> list[Segment]:
    """Return the transcription of one video or audio file as timestamped segments.

    Returns an empty list if the file has no audio track.
    """
    if not Path(path).is_file():
        raise FileNotFoundError(f"No such file: {path}")
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"{tool} not found on PATH; it is needed to read audio")
    if not _has_audio(path):
        return []

    model = _load_model(_load_config())
    result = model.transcribe(str(path), fp16=model.device.type == "cuda")
    return [
        {"start": s["start"], "end": s["end"], "text": s["text"].strip()}
        for s in result["segments"]
    ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Transcribe a video or audio file.")
    parser.add_argument("path", help="path to the video or audio file")
    for segment in transcribe(parser.parse_args().path):
        print(f"[{segment['start']:.2f} - {segment['end']:.2f}] {segment['text']}")

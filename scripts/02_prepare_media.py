"""Step 02: turn a raw video into small, low-fps clips split at scene changes.

Clips are written to <proxy_dir>/<sha256 of the raw file>/<clip num>.mp4, without
audio. Two more files go in the same folder, with all times in seconds in the original
video:
  clips.json       the start and end time of each clip
  transcript.json  the Whisper transcript, as a list of {start, end, text} segments

Usage: python scripts/02_prepare_media.py clip.mp4
"""

import argparse
import hashlib
import json
import math
import sys
import tempfile
from pathlib import Path
from typing import Any

import cv2
import yaml
from scenedetect import ContentDetector, detect

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # so vsearch imports when run as a script

from vsearch.transcribe import transcribe  # noqa: E402


def _load_config() -> dict[str, Any]:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)["script"]


def _hash_file(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _open_writer(path: Path, codec: str, fps: float, size: tuple[int, int]) -> cv2.VideoWriter:
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter.fourcc(*codec), fps, size)
    if not writer.isOpened():
        raise RuntimeError(f"Could not open {path} for writing")
    return writer


def _proxy_size(width: int, height: int, max_res: int) -> tuple[int, int]:
    """Scale the shorter side down to max_res (never up), keeping dimensions even."""
    scale = min(1.0, max_res / min(width, height))
    return max(2, round(width * scale / 2) * 2), max(2, round(height * scale / 2) * 2)


def _write_proxy(source: Path, proxy: Path, fps: float, max_res: int) -> int:
    """Write a lossless reduced copy of source and return its frame count."""
    capture = cv2.VideoCapture(str(source))
    writer: cv2.VideoWriter | None = None
    size = (0, 0)
    count = 0
    try:
        while capture.grab():
            # Sample by timestamp rather than frame number, so variable-fps video works.
            seconds = capture.get(cv2.CAP_PROP_POS_MSEC) / 1000
            if seconds + 1e-3 < count / fps:
                continue
            ok, frame = capture.retrieve()
            if not ok:
                continue
            if writer is None:
                size = _proxy_size(frame.shape[1], frame.shape[0], max_res)
                writer = _open_writer(proxy, "FFV1", fps, size)
            frame = cv2.resize(frame, size, interpolation=cv2.INTER_AREA)
            # Repeat the frame across timestamp gaps to keep the proxy in sync.
            while count / fps <= seconds + 1e-3:
                writer.write(frame)
                count += 1
        if count == 1:  # the embedding model needs at least two frames
            writer.write(frame)
            count += 1
    finally:
        capture.release()
        if writer is not None:
            writer.release()
    if count == 0:
        raise RuntimeError(f"Could not read any video frames from {source}")
    return count


def _clip_lengths(scene_lengths: list[int], min_len: int, max_len: int) -> list[int]:
    """Merge a too-short final scene into the previous one and split long scenes evenly.

    Other short scenes are already merged by the detector's min_scene_len.
    """
    scenes = list(scene_lengths)
    if len(scenes) > 1 and scenes[-1] < min_len:
        last = scenes.pop()
        scenes[-1] += last

    clips: list[int] = []
    for length in scenes:
        parts = math.ceil(length / max_len)
        base, extra = divmod(length, parts)
        clips += [base + 1] * extra + [base] * (parts - extra)
    return clips


def _write_clips(proxy: Path, out_dir: Path, lengths: list[int], fps: float) -> None:
    capture = cv2.VideoCapture(str(proxy))
    try:
        for num, length in enumerate(lengths):
            writer: cv2.VideoWriter | None = None
            try:
                for _ in range(length):
                    ok, frame = capture.read()
                    if not ok:
                        raise RuntimeError(f"Proxy ended early while writing clip {num}")
                    if writer is None:
                        size = (frame.shape[1], frame.shape[0])
                        writer = _open_writer(out_dir / f"{num:04d}.mp4", "mp4v", fps, size)
                    writer.write(frame)
            finally:
                if writer is not None:
                    writer.release()
    finally:
        capture.release()


def _write_manifest(out_dir: Path, source: Path, lengths: list[int], fps: float) -> None:
    """Write clips.json, mapping each clip to its time range in the source video."""
    clips = []
    start = 0
    for num, length in enumerate(lengths):
        end = start + length
        clips.append({"file": f"{num:04d}.mp4", "start": start / fps, "end": end / fps})
        start = end
    manifest = {"source": source.name, "clips": clips}
    with open(out_dir / "clips.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)


def _write_transcript(out_dir: Path, source: Path) -> None:
    """Write transcript.json, the timestamped speech segments of the source video."""
    segments = transcribe(source)
    with open(out_dir / "transcript.json", "w", encoding="utf-8") as f:
        json.dump(segments, f, indent=2, ensure_ascii=False)


def prepare(path: str | Path) -> Path:
    """Split one raw video into proxy clips, transcribe it, and return their directory.

    path is relative to the raw directory, or absolute. Skips videos whose clip
    directory already exists.
    """
    config = _load_config()
    settings = config["proxy"]
    fps = settings["fps"]
    source = ROOT / config["download"]["raw_dir"] / path
    proxy_dir = ROOT / settings["proxy_dir"]
    if not source.is_file():
        raise FileNotFoundError(f"No such video: {source}")

    target = proxy_dir / _hash_file(source)
    if target.is_dir():
        return target

    proxy_dir.mkdir(parents=True, exist_ok=True)
    # Build in a temp dir and rename, so an interrupted run never looks complete.
    with tempfile.TemporaryDirectory(dir=proxy_dir, prefix=".partial-") as tmp:
        proxy = Path(tmp) / "proxy.mkv"
        frame_count = _write_proxy(source, proxy, fps, settings["max_res"])

        # At least two frames, because the embedding model rejects one-frame clips.
        min_len = max(2, round(settings["min_clip_len"] * fps))
        max_len = max(1, round(settings["max_clip_len"] * fps))
        detector = ContentDetector(
            threshold=settings["scene_threshold"], min_scene_len=min_len
        )
        scenes = detect(str(proxy), detector, start_in_scene=True)
        starts = [start.frame_num for start, _ in scenes] or [0]
        ends = starts[1:] + [frame_count]
        scene_lengths = [end - start for start, end in zip(starts, ends)]

        clips = Path(tmp) / "clips"
        clips.mkdir()
        lengths = _clip_lengths(scene_lengths, min_len, max_len)
        _write_clips(proxy, clips, lengths, fps)
        _write_manifest(clips, source, lengths, fps)
        _write_transcript(clips, source)
        clips.rename(target)

    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Split a raw video into proxy clips.")
    parser.add_argument("path", help="video path, relative to the raw directory")
    print(prepare(parser.parse_args().path))

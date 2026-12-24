"""Step 02: turn a raw video into small, low-fps clips split at scene changes.

Clips are written to <proxy_dir>/<sha256 of the raw file>/<clip num>.mp4, without
audio. Two more files go in the same folder, with all times in seconds in the original
video:
  clips.json       the start and end time of each clip
  transcript.json  the Whisper transcript, as a list of {start, end, text} segments

A photo gets the same files: one reduced copy, 0000.jpg, listed as a clip from 0 to 0 with
"is_image": true in clips.json, and an empty transcript.

Usage: python scripts/02_prepare_media.py clip.mp4
"""

import argparse
import hashlib
import json
import math
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import cv2
import yaml
from scenedetect import ContentDetector, detect

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # so vsearch imports when run as a script

from vsearch.config import resolve  # noqa: E402
from vsearch.images import is_image, load_image  # noqa: E402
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


def _count_frames(video: Path) -> int:
    command = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
               "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(video)]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    return int(result.stdout.strip() or 0)


def _run_ffmpeg(source: Path, proxy: Path, filters: str, hwaccel: str | None) -> None:
    command = ["ffmpeg", "-y", "-v", "error", "-nostdin"]
    if hwaccel:
        # Decode on the GPU; ffmpeg falls back to the CPU for codecs it can't decode.
        command += ["-hwaccel", hwaccel]
    command += ["-i", str(source), "-map", "0:v:0", "-an", "-sn", "-dn",
                "-vf", filters, "-c:v", "ffv1", str(proxy)]
    subprocess.run(command, capture_output=True, text=True, check=True)


def _write_proxy(
    source: Path, proxy: Path, fps: float, max_res: int, hwaccel: str | None
) -> int:
    """Write a lossless reduced copy of source and return its frame count.

    Decoding every source frame is the slow part, so it runs on the GPU (hwaccel).
    Frames are dropped to fps before scaling, so the CPU only scales the kept frames.
    """
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        raise RuntimeError("ffmpeg and ffprobe must be on PATH")
    # Scale the shorter side down to max_res (never up), keeping dimensions even.
    s = f"min(1,{max_res}/min(iw,ih))"
    scale = f"scale=w='max(2,round(iw*{s}/2)*2)':h='max(2,round(ih*{s}/2)*2)':flags=area"
    # fps samples by timestamp, so variable-fps video stays in sync.
    filters = f"fps={fps},{scale}"

    def run(extra: str = "") -> int:
        try:
            _run_ffmpeg(source, proxy, filters + extra, hwaccel)
        except subprocess.CalledProcessError as e:
            if not hwaccel:
                raise RuntimeError(f"ffmpeg failed on {source}: {e.stderr.strip()}") from e
            # Some GPU decode failures are fatal rather than falling back; retry on CPU.
            try:
                _run_ffmpeg(source, proxy, filters + extra, None)
            except subprocess.CalledProcessError as e2:
                raise RuntimeError(f"ffmpeg failed on {source}: {e2.stderr.strip()}") from e2
        return _count_frames(proxy)

    count = run()
    if count == 1:  # the embedding model needs at least two frames
        count = run(",tpad=stop=1:stop_mode=clone")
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


def _prepare_image(source: Path, out_dir: Path) -> None:
    """Write a reduced copy of a photo with the same two JSON files a video gets."""
    load_image(source).save(out_dir / "0000.jpg", quality=95)
    manifest = {
        "source": source.name,
        "is_image": True,
        "clips": [{"file": "0000.jpg", "start": 0.0, "end": 0.0}],
    }
    with open(out_dir / "clips.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    (out_dir / "transcript.json").write_text("[]", encoding="utf-8")


def prepare(path: str | Path) -> Path:
    """Split one raw video into proxy clips, transcribe it, and return their directory.

    A photo is only shrunk.

    path is relative to the raw directory, or absolute. Skips files whose clip
    directory already exists.
    """
    config = _load_config()
    settings = config["proxy"]
    fps = settings["fps"]
    source = resolve(config["download"]["raw_dir"]) / path
    proxy_dir = ROOT / settings["proxy_dir"]
    if not source.is_file():
        raise FileNotFoundError(f"No such file: {source}")

    target = proxy_dir / _hash_file(source)
    if target.is_dir():
        return target

    proxy_dir.mkdir(parents=True, exist_ok=True)
    # Build in a temp dir and rename, so an interrupted run never looks complete.
    with tempfile.TemporaryDirectory(dir=proxy_dir, prefix=".partial-") as tmp:
        clips = Path(tmp) / "clips"
        clips.mkdir()
        if is_image(source):
            _prepare_image(source, clips)
            clips.rename(target)
            return target

        proxy = Path(tmp) / "proxy.mkv"
        frame_count = _write_proxy(
            source, proxy, fps, settings["max_res"], settings.get("hwaccel")
        )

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

"""Step 03: embed each clip of a prepared video, and the video as a whole.

Writes embeddings.npz next to the clips. All vectors are L2-normalized:
  clips       one row per clip, in clips.json order (video plus overlapping speech)
  transcript  the full transcript (left out if the video has no speech)
  video       a "fuzzy" whole-video vector: the mean of the clips blended with the
              transcript, weighted by script.embed.transcript_weight in config.yaml

A photo has one row in clips, and video is the same vector.

Usage: python scripts/03_embed_clips.py <video hash>
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # so vsearch imports when run as a script

from vsearch.embed import (  # noqa: E402
    embed_image,
    embed_text,
    embed_video,
    embed_video_with_sub,
)


def _load_config() -> dict[str, Any]:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)["script"]


def _load_json(path: Path) -> Any:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _normalize(vector: np.ndarray) -> np.ndarray:
    return vector / np.linalg.norm(vector)


def _join_text(segments: list[dict[str, Any]]) -> str:
    return " ".join(s["text"] for s in segments).strip()


def _embed_parts(clip_dir: Path) -> dict[str, np.ndarray]:
    """Embed every clip with the speech overlapping it, then the full transcript."""
    manifest = _load_json(clip_dir / "clips.json")
    if manifest.get("is_image"):
        return {"clips": np.stack([embed_image(clip_dir / manifest["clips"][0]["file"])])}

    segments = _load_json(clip_dir / "transcript.json")
    rows = []
    for clip in manifest["clips"]:
        speech = _join_text(
            [s for s in segments if s["start"] < clip["end"] and s["end"] > clip["start"]]
        )
        path = clip_dir / clip["file"]
        rows.append(embed_video_with_sub(path, speech) if speech else embed_video(path))

    parts = {"clips": np.stack(rows)}
    if transcript := _join_text(segments):
        parts["transcript"] = embed_text(transcript)
    return parts


def _combine(parts: dict[str, np.ndarray], transcript_weight: float) -> np.ndarray:
    """Blend the mean clip vector with the transcript vector into one unit vector."""
    # Normalize the mean first, or its shorter length would skew the weighting.
    clips = _normalize(parts["clips"].mean(axis=0))
    if "transcript" not in parts:
        return clips
    return _normalize((1 - transcript_weight) * clips + transcript_weight * parts["transcript"])


def embed_clips(clip_dir: str | Path) -> Path:
    """Embed one prepared video and return the path of its embeddings.npz.

    clip_dir is the directory returned by step 02, or its name (the video hash). If the
    video is already embedded, only the whole-video vector is recomputed, so changing
    transcript_weight does not need the model.
    """
    config = _load_config()
    clip_dir = ROOT / config["proxy"]["proxy_dir"] / clip_dir
    target = clip_dir / "embeddings.npz"

    if target.is_file():
        with np.load(target) as saved:
            parts = {name: saved[name] for name in saved.files if name != "video"}
    else:
        parts = _embed_parts(clip_dir)

    video = _combine(parts, config["embed"]["transcript_weight"])
    # Write then rename, so an interrupted run never leaves a broken file.
    partial = clip_dir / "embeddings.partial.npz"
    np.savez(partial, **parts, video=video)
    partial.replace(target)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Embed the clips of a prepared video.")
    parser.add_argument("clip_dir", help="video hash, or path to its clip directory")
    print(embed_clips(parser.parse_args().clip_dir))

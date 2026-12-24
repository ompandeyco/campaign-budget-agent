"""Selective multimodal creative inspection cached per ad_id on disk."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from code.data.db import get_dataset_dir
from code.llm.client import LLMClient, REPO_ROOT

CREATIVE_CACHE_DIR = REPO_ROOT / "code" / ".cache" / "creatives"


def should_inspect_creative(
    constraints: dict[str, Any],
    video_segments_by_ad: dict[str, list[dict[str, Any]]],
) -> bool:
    """Return True only when creative details could affect the decision."""
    if any(video_segments_by_ad.values()):
        return True
    creq = constraints.get("creative_request") or {}
    if creq.get("needs_creative_rec") or creq.get("needs_new_brief") or creq.get("asks_visual_audio"):
        return True
    return False


def _extract_video_frames(video_path: Path, timestamps_sec: list[float]) -> list[tuple[float, Path]]:
    """Extract frames at target timestamps using ffmpeg or opencv if available."""
    frames: list[tuple[float, Path]] = []
    if not video_path.exists():
        return frames

    tmp_dir = Path(tempfile.mkdtemp(prefix="frames_"))
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        for idx, ts in enumerate(timestamps_sec):
            out_img = tmp_dir / f"frame_{idx}.jpg"
            subprocess.run(
                [ffmpeg_bin, "-y", "-ss", f"{ts:.2f}", "-i", str(video_path), "-frames:v", "1", "-q:v", "3", str(out_img)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if out_img.exists() and out_img.stat().st_size > 0:
                frames.append((ts, out_img))
        return frames

    try:
        import cv2  # type: ignore

        cap = cv2.VideoCapture(str(video_path))
        for idx, ts in enumerate(timestamps_sec):
            cap.set(cv2.CAP_PROP_POS_MSEC, ts * 1000.0)
            ok, frame = cap.read()
            if ok:
                out_img = tmp_dir / f"frame_{idx}.jpg"
                cv2.imwrite(str(out_img), frame)
                frames.append((ts, out_img))
        cap.release()
    except ImportError:
        pass
    return frames


def inspect_ad_creative(
    vision_client: LLMClient,
    ad_row: dict[str, Any],
    video_segments: list[dict[str, Any]] | None = None,
    case_id: str | None = None,
    dataset_dir: Path | str | None = None,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Inspect an ad's media + copy/CTA + video segments, caching per ad_id on disk."""
    cdir = cache_dir or CREATIVE_CACHE_DIR
    cdir.mkdir(parents=True, exist_ok=True)
    ad_id = ad_row["ad_id"]
    cache_file = cdir / f"{ad_id}.json"

    base_ds = get_dataset_dir(dataset_dir)
    media_rel = ad_row.get("media_path") or ""
    fresh_segment_ids = [s["segment_report_id"] for s in (video_segments or [])]

    if cache_file.exists():
        cached = json.loads(cache_file.read_text(encoding="utf-8"))
        return {
            "ad_id": ad_id,
            "media_path": cached.get("media_path", media_rel),
            "segment_report_ids": fresh_segment_ids,
            "description": cached["description"],
        }

    media_path = base_ds / media_rel if media_rel else None

    content_parts: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                f"Inspect ad_id={ad_id} (brand={ad_row.get('brand')}, source={ad_row.get('ad_source')}).\n"
                f"Ad copy: {ad_row.get('ad_copy')}\n"
                f"CTA: {ad_row.get('cta')}\n"
                f"Media path: {media_rel}\n\n"
                "Return JSON with keys: what_is_shown, text_overlay, cta_placement, pacing, notable_issues."
            ),
        }
    ]

    if media_path and media_path.exists():
        suffix = media_path.suffix.lower()
        if suffix in (".jpg", ".jpeg", ".png"):
            data_url = LLMClient.encode_image_data_url(media_path)
            content_parts.append({"type": "image_url", "image_url": {"url": data_url}})
        elif suffix == ".mp4":
            ts_list = [round((s["segment_start_ms"] + s["segment_end_ms"]) / 2000.0, 2) for s in (video_segments or [])]
            if not ts_list:
                ts_list = [0.5, 2.5, 5.0]
            for ts, frame_path in _extract_video_frames(media_path, ts_list[:6]):
                content_parts.append({"type": "text", "text": f"Frame at {ts}s:"})
                content_parts.append({"type": "image_url", "image_url": {"url": LLMClient.encode_image_data_url(frame_path)}})

    messages = [
        {
            "role": "system",
            "content": "You inspect marketing ad creatives. Return strict JSON with keys: what_is_shown, text_overlay, cta_placement, pacing, notable_issues.",
        },
        {"role": "user", "content": content_parts},
    ]

    def _validate(p: dict[str, Any]) -> None:
        req = {"what_is_shown", "text_overlay", "cta_placement", "pacing", "notable_issues"}
        if not req.issubset(p.keys()):
            raise ValueError(f"Missing creative description keys: {sorted(req - set(p.keys()))}")

    desc = vision_client.complete_json(messages=messages, stage="creative_inspection", case_id=case_id, validator=_validate)
    cached_payload = {
        "ad_id": ad_id,
        "media_path": media_rel,
        "description": desc,
    }
    cache_file.write_text(json.dumps(cached_payload, ensure_ascii=False), encoding="utf-8")
    return {
        **cached_payload,
        "segment_report_ids": fresh_segment_ids,
    }

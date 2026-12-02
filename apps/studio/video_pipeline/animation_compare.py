"""Render reproducible, synchronized before/after animation reviews for any book page.

python -m video_pipeline.animation_compare --book PATH --page 1 --before-plan PATH
    --after-plan PATH --out PATH [--seconds 12] [--fps 24] [--width 1280]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from dataclasses import asdict
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from video_pipeline.animate import ANIMATION_VERSION, PageRenderer, load_page_animation
from video_pipeline.library import PROJECT_ROOT
from video_pipeline.motion_plan import cut_fields_hash, load_limits, load_plan
from video_pipeline.timeline import AnimationSettings


def encoder(path: Path, width: int, height: int, fps: int):
    return subprocess.Popen(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{width}x{height}",
            "-r",
            str(fps),
            "-i",
            "-",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(path),
        ],
        stdin=subprocess.PIPE,
    )


def finish(process):
    process.stdin.close()
    if process.wait() != 0:
        raise RuntimeError("FFmpeg could not encode the review")


def render_comparison(
    book: Path, page: int, before: Path, after: Path, out: Path, seconds=12, fps=24, width=1280
):
    """Lock camera, source picture, seed, intensity, size and timing across both versions."""
    if seconds <= 0 or fps <= 0 or width < 64 or width % 2:
        raise ValueError("positive duration/fps and an even width >=64 are required")
    if out.exists() and any(out.iterdir()):
        raise ValueError(f"Review folder is not empty: {out}; choose a new version")
    limits = load_limits(PROJECT_ROOT / "config")
    plans = [load_plan(before, limits), load_plan(after, limits)]
    if any(p.page_number != page for p in plans):
        raise ValueError("Both plans must match --page")
    if cut_fields_hash(plans[0]) != cut_fields_hash(plans[1]):
        raise ValueError(
            "This comparison reuses cutouts; both plans must have the same cut geometry"
        )
    picture = book / "illustrations" / plans[0].picture.file
    digest = hashlib.sha256(picture.read_bytes()).hexdigest()
    if any(p.picture.sha256 != digest for p in plans):
        raise ValueError("Both plans must describe the same current illustration")
    manifest = json.loads(
        (book / "build/layers" / f"page_{page:02d}" / "layers.json").read_text(encoding="utf-8")
    )
    if manifest.get("picture_sha256") != digest:
        raise ValueError("Cutouts are stale; re-cut this illustration before comparing")
    with Image.open(picture) as image:
        image_size = image.size
    if any((p.picture.width, p.picture.height) != image_size for p in plans):
        raise ValueError("Plan dimensions must match the illustration")
    height = round(width * image_size[1] / image_size[0] / 2) * 2
    count = round(seconds * fps)
    if count < 1:
        raise ValueError("Duration must cover at least one frame")
    out.mkdir(parents=True, exist_ok=True)
    settings = AnimationSettings(intensity=1, ease_in_s=0)
    metadata = dict(
        page=page,
        book=str(book),
        picture_sha256=digest,
        animation_version=ANIMATION_VERSION,
        seconds=count / fps,
        fps=fps,
        width=width,
        height=height,
        camera="locked for a fair motion comparison",
        settings=asdict(settings),
    )
    cv2.setNumThreads(2)
    for name, plan in zip(("before", "after"), plans, strict=True):
        (out / f"{name}-plan.json").write_text(plan.model_dump_json(indent=2), encoding="utf-8")
        anim = load_page_animation(
            plan,
            book / "build/layers" / f"page_{page:02d}",
            picture,
            settings,
            1,
            book.name,
            page,
            fps,
            count,
        )
        renderer = PageRenderer(anim)
        process = encoder(out / f"{name}.mp4", width, height, fps)
        try:
            for n in range(count):
                frame = cv2.resize(renderer.frame(n), (width, height), interpolation=cv2.INTER_AREA)
                process.stdin.write(frame.tobytes())
                if n == count // 4:
                    Image.fromarray(frame).save(out / f"{name}.jpg", quality=95)
        finally:
            finish(process)
        print(f"Rendered {name}", flush=True)
    # Labels live outside the artwork. One combined video guarantees synchronization.
    side_width = min(width, 960)
    side_height = round(height * side_width / width / 2) * 2
    label = Image.new("RGB", (side_width * 2, 52), "#111923")
    draw = ImageDraw.Draw(label)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 24)
    except OSError:
        font = ImageFont.load_default(size=24)
    draw.text((20, 12), "BEFORE", font=font, fill="#d0d8e5")
    draw.text((side_width + 20, 12), "AFTER", font=font, fill="#ffe0a2")
    captures = [cv2.VideoCapture(str(out / f"{name}.mp4")) for name in ("before", "after")]
    process = encoder(out / "comparison.mp4", side_width * 2, side_height + 52, fps)
    try:
        for n in range(count):
            frames = []
            for capture in captures:
                ok, frame = capture.read()
                if not ok:
                    raise RuntimeError(f"Review clip ended before frame {n}")
                frames.append(
                    cv2.resize(
                        cv2.cvtColor(frame, cv2.COLOR_BGR2RGB),
                        (side_width, side_height),
                        interpolation=cv2.INTER_AREA,
                    )
                )
            result = np.concatenate([np.asarray(label), np.concatenate(frames, axis=1)], axis=0)
            process.stdin.write(result.tobytes())
            if n == count // 4:
                Image.fromarray(result).save(out / "comparison.jpg", quality=95)
    finally:
        for capture in captures:
            capture.release()
        finish(process)
    for name in ("before", "after", "comparison"):
        subprocess.run(
            ["ffmpeg", "-v", "error", "-xerror", "-i", str(out / f"{name}.mp4"), "-f", "null", "-"],
            check=True,
        )
    metadata["decode_verification"] = "passed for all three clips"
    (out / "comparison.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    (out / "review.html").write_text(REVIEW_HTML, encoding="utf-8")
    print(f"Verified review: {out / 'review.html'}", flush=True)


REVIEW_HTML = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Animation before / after</title>
<style>body{font:17px system-ui;background:#111923;color:#e8edf4;max-width:1500px;margin:24px auto;padding:0 20px}video{width:100%;background:#080d14}button,select{font:inherit;padding:10px 16px;background:#263648;color:inherit;border:1px solid #6a7e97;border-radius:6px}.bar{display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin:18px 0}a{color:#ffe0a2}p{color:#b7c6d8}button[aria-pressed=true]{background:#59482b}</style>
<h1>Animation before / after</h1><p>Same illustration, duration, intensity and locked camera. Labels sit outside the picture. Select either version at full size to inspect the fine movement.</p>
<video id="video" src="comparison.mp4" poster="comparison.jpg" controls playsinline loop preload="metadata"></video>
<div class="bar"><button data-src="comparison" aria-pressed="true">Side by side</button><button data-src="before" aria-pressed="false">Before · full size</button><button data-src="after" aria-pressed="false">After · full size</button>
<label>Speed <select id="speed"><option value="0.5">0.5×</option><option value="1" selected>1×</option><option value="1.5">1.5×</option></select></label><button id="restart">Restart</button></div>
<p id="status" aria-live="polite">Side by side</p><p><a href="before.mp4" download>Download before</a> · <a href="after.mp4" download>Download after</a> · <a href="comparison.mp4" download>Download comparison</a></p>
<script>const video=document.getElementById('video'),speed=document.getElementById('speed');let position=0,playing=false;
document.querySelectorAll('[data-src]').forEach(b=>b.onclick=()=>{position=video.currentTime;playing=!video.paused;video.src=b.dataset.src+'.mp4';video.poster=b.dataset.src+'.jpg';document.getElementById('status').textContent=b.textContent;document.querySelectorAll('[data-src]').forEach(x=>x.setAttribute('aria-pressed',String(x===b)))});
video.addEventListener('loadedmetadata',()=>{video.currentTime=Math.min(position,Math.max(0,video.duration-.05));video.playbackRate=Number(speed.value);if(playing)video.play().catch(()=>{})});speed.onchange=()=>video.playbackRate=Number(speed.value);document.getElementById('restart').onclick=()=>{video.currentTime=0;video.play().catch(()=>{})};</script></html>"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--book", type=Path, required=True)
    parser.add_argument("--page", type=int, required=True)
    parser.add_argument("--before-plan", type=Path, required=True)
    parser.add_argument("--after-plan", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seconds", type=float, default=12)
    parser.add_argument("--fps", type=int, default=24)
    parser.add_argument("--width", type=int, default=1280)
    args = parser.parse_args(argv)
    render_comparison(
        args.book,
        args.page,
        args.before_plan,
        args.after_plan,
        args.out,
        args.seconds,
        args.fps,
        args.width,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

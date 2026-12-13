"""Automatic trailer search, download, letterbox crop, and iconic keyframe selection.

    uv run python -m video_pipeline.trailer_capture --book <slug> [--query "..."] [--url "..."] [--file MP4] [--force]

When a book's `metadata.trailer` specifies a `query` (or `url` / `local_file`), this stage:
1. Searches YouTube via `yt-dlp` to pick the best matching official/teaser trailer (skipping
   Shorts, reactions, and long breakdowns, with automatic candidate fallback on 403s).
2. Downloads a clean video stream to `books/<slug>/build/trailer/source.mp4`.
3. Extracts ~20 candidate keyframes across 10%–90% of the trailer and auto-crops black cinema
   letterbox bars so every frame is crisp full-bleed 16:9.
4. Composites a numbered contact sheet and asks Codex Vision to pick the `max_frames` most iconic
   action/hero/set-piece shots (avoiding plain talking-head close-ups and text cards) with a
   1-sentence visual description for each (falls back to visual-energy scoring if offline).
5. Saves the chosen frames to `books/<slug>/references/trailer/frame_NN.png`, writes
   `manifest.json`, and links `scene_reference` + `trailer_shot_description` onto the target pages.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from video_pipeline.agents import AgentUnavailable, codex_status
from video_pipeline.covers import image_codex_flags
from video_pipeline.episode_tools import write_atomic
from video_pipeline.library import PROJECT_ROOT, BookFolder, book_folder

MANIFEST_NAME = "manifest.json"
TRAILER_REF_SUBDIR = Path("references") / "trailer"
DEFAULT_MAX_FRAMES = 5
CANDIDATE_POOL_SIZE = 20
FRAME_SIZE = (1280, 720)
MIN_TRAILER_SECONDS = 35.0
MAX_TRAILER_SECONDS = 270.0
PICKER_TIMEOUT_S = 180
_PENALTY_TERMS = (
    "reaction",
    "breakdown",
    "explained",
    "review",
    "easter eggs",
    "ending explained",
    "parody",
    "spoof",
    "gameplay",
    "full movie",
    "#shorts",
)
_BONUS_TERMS = ("official trailer", "teaser trailer", "official teaser", "trailer")

PICKER_SCHEMA = {
    "type": "object",
    "properties": {
        "picks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "description": {"type": "string"},
                },
                "required": ["index", "description"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["picks"],
    "additionalProperties": False,
}


class TrailerError(Exception):
    """User-facing failure during trailer discovery, download, or frame capture."""


@dataclass(frozen=True)
class TrailerCandidate:
    video_id: str
    title: str
    url: str
    duration: float
    view_count: int
    channel: str


@dataclass(frozen=True)
class PickedFrame:
    index: int  # 1-based index into candidate pool
    path: Path
    timestamp_s: float
    description: str


def manifest_path(folder: BookFolder) -> Path:
    return folder.folder / TRAILER_REF_SUBDIR / MANIFEST_NAME


def trailer_config(book: dict[str, Any]) -> dict[str, Any] | None:
    meta = book.get("metadata") if isinstance(book, dict) else None
    raw = meta.get("trailer") if isinstance(meta, dict) else None
    return raw if isinstance(raw, dict) else None


def needs_trailer_capture(folder: BookFolder, book: dict[str, Any]) -> bool:
    """True when `book.json` configures a trailer and its frames are not yet captured."""
    cfg = trailer_config(book)
    if not cfg:
        return False
    if not (cfg.get("query") or cfg.get("url") or cfg.get("local_file")):
        return False
    mpath = manifest_path(folder)
    if not mpath.is_file():
        return True
    try:
        data = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return True
    frames = data.get("frames")
    if not isinstance(frames, list) or not frames:
        return True
    return any(not (folder.folder / str(f.get("file", ""))).is_file() for f in frames)


def score_candidate(cand: TrailerCandidate, query: str = "") -> float:
    """Rank YouTube search results so official trailers matching `query` beat reactions and Shorts."""
    low = cand.title.lower()
    if cand.duration < MIN_TRAILER_SECONDS or cand.duration > MAX_TRAILER_SECONDS:
        return -1e9
    score = 0.0
    if query:
        stop = {"official", "trailer", "teaser", "movie", "hd", "4k", "the", "and", "of"}
        q_words = [
            w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) >= 2 and w not in stop
        ]
        if q_words:
            matched = sum(1 for w in q_words if w in low)
            score += (matched / len(q_words)) * 75.0
    for term in _BONUS_TERMS:
        if term in low:
            score += 30.0
            break
    if "official" in low:
        score += 18.0
    if any(
        w in cand.channel.lower()
        for w in (
            "sony",
            "marvel",
            "dc",
            "warner",
            "universal",
            "disney",
            "pixar",
            "pictures",
            "studios",
            "entertainment",
            "trailers",
        )
    ):
        score += 20.0
    for bad in _PENALTY_TERMS:
        if bad in low:
            score -= 80.0
    views = max(0, cand.view_count)
    if views > 0:
        score += min(25.0, math.log10(views + 1) * 3.5)
    return score


def search_trailers(query: str, *, limit: int = 8) -> list[TrailerCandidate]:
    """Search YouTube for `query` using `yt-dlp` and return candidates ranked best-first."""
    try:
        import yt_dlp
    except ImportError as exc:
        raise TrailerError(
            "yt-dlp is not installed (run: uv --directory apps/studio add yt-dlp)"
        ) from exc

    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "noplaylist": True,
    }
    search_spec = f"ytsearch{limit}:{query}"
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(search_spec, download=False)
    except Exception as exc:  # noqa: BLE001
        raise TrailerError(f"trailer search failed for {query!r}: {exc}") from None

    entries = (info or {}).get("entries") or []
    candidates: list[TrailerCandidate] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        vid = str(item.get("id") or "").strip()
        title = str(item.get("title") or "").strip()
        url = str(
            item.get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else "")
        ).strip()
        if not url.startswith("http"):
            url = f"https://www.youtube.com/watch?v={vid}" if vid else ""
        dur = float(item.get("duration") or 0.0)
        views = int(item.get("view_count") or 0)
        channel = str(item.get("channel") or item.get("uploader") or "").strip()
        if vid and title and url:
            candidates.append(TrailerCandidate(vid, title, url, dur, views, channel))

    if not candidates:
        raise TrailerError(f"no YouTube trailer results found for {query!r}")

    return sorted(candidates, key=lambda c: score_candidate(c, query), reverse=True)


def search_best_trailer(query: str, *, limit: int = 8) -> TrailerCandidate:
    """Return the highest-scoring YouTube trailer candidate for `query`."""
    ranked = search_trailers(query, limit=limit)
    best = ranked[0]
    if score_candidate(best, query) <= -1e8:
        best = max(ranked, key=lambda c: c.view_count)
    return best


def download_trailer(url: str, dest_mp4: Path) -> Path:
    """Download a clean <=1080p MP4 video stream for frame extraction."""
    try:
        import yt_dlp
    except ImportError as exc:
        raise TrailerError("yt-dlp is not installed") from exc

    dest_mp4.parent.mkdir(parents=True, exist_ok=True)
    tmp_stem = dest_mp4.with_suffix("")
    format_attempts = (
        {
            "format": "bestvideo[height<=1080][ext=mp4]/best[height<=1080][ext=mp4]/best[height<=1080]/best"
        },
        {"format": "18/best[height<=720]/best"},
    )
    downloaded: Path | None = None
    last_err: Exception | None = None
    for extra in format_attempts:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "outtmpl": f"{tmp_stem}.%(ext)s",
            "overwrites": True,
            **extra,
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                downloaded = Path(ydl.prepare_filename(info))
            break
        except Exception as exc:  # noqa: BLE001
            last_err = exc
    if downloaded is None:
        raise TrailerError(f"trailer download failed ({url}): {last_err}") from None

    if not downloaded.is_file():
        matches = list(dest_mp4.parent.glob(f"{dest_mp4.stem}.*"))
        if not matches:
            raise TrailerError(f"downloaded trailer file not found in {dest_mp4.parent}")
        downloaded = matches[0]
    if downloaded != dest_mp4:
        if dest_mp4.exists():
            dest_mp4.unlink()
        downloaded.replace(dest_mp4)
    return dest_mp4


def probe_duration(video_path: Path) -> float:
    """Return video duration in seconds via `ffprobe`."""
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise TrailerError(f"ffprobe failed on {video_path}: {proc.stderr.strip()}")
    try:
        dur = float(proc.stdout.strip())
    except ValueError:
        raise TrailerError(f"unreadable duration from ffprobe: {proc.stdout!r}") from None
    if dur <= 0:
        raise TrailerError(f"trailer has zero duration: {video_path}")
    return dur


def strip_letterbox(image: Image.Image, *, target_size: tuple[int, int] = FRAME_SIZE) -> Image.Image:
    """Auto-crop black cinema letterbox/pillarbox bars and center-fill to crisp 16:9."""
    rgb = image.convert("RGB")
    arr = np.asarray(rgb, dtype=np.uint8)
    h, w, _ = arr.shape
    row_means = arr.mean(axis=(1, 2))
    col_means = arr.mean(axis=(0, 2))

    top = 0
    while top < h // 3 and row_means[top] < 12.0:
        top += 1
    bottom = h - 1
    while bottom > h - h // 3 and row_means[bottom] < 12.0:
        bottom -= 1
    left = 0
    while left < w // 4 and col_means[left] < 12.0:
        left += 1
    right = w - 1
    while right > w - w // 4 and col_means[right] < 12.0:
        right -= 1

    if bottom - top >= h // 3 and right - left >= w // 3:
        rgb = rgb.crop((left, top, right + 1, bottom + 1))

    # Center-crop to 16:9 and resize cleanly
    tw, th = target_size
    want = tw / th
    cw, ch = rgb.size
    cur = cw / ch
    if cur > want + 0.005:
        new_w = round(ch * want)
        x0 = (cw - new_w) // 2
        rgb = rgb.crop((x0, 0, x0 + new_w, ch))
    elif cur < want - 0.005:
        new_h = round(cw / want)
        y0 = (ch - new_h) // 2
        rgb = rgb.crop((0, y0, cw, y0 + new_h))
    return rgb.resize((tw, th), Image.Resampling.LANCZOS)


def extract_candidate_pool(
    video_path: Path,
    pool_dir: Path,
    *,
    pool_size: int = CANDIDATE_POOL_SIZE,
    start_pct: float = 0.10,
    end_pct: float = 0.90,
) -> list[tuple[Path, float]]:
    """Extract `pool_size` letterbox-stripped 16:9 candidate frames across the trailer."""
    duration = probe_duration(video_path)
    pool_dir.mkdir(parents=True, exist_ok=True)
    pool_size = max(1, int(pool_size))
    start_s = duration * max(0.0, min(0.45, start_pct))
    end_s = duration * max(start_pct + 0.1, min(0.95, end_pct))
    span = max(1.0, end_s - start_s)

    results: list[tuple[Path, float]] = []
    for i in range(pool_size):
        frac = (i + 0.5) / pool_size if pool_size > 1 else 0.5
        ts = round(start_s + span * frac, 2)
        target = pool_dir / f"cand_{i + 1:02d}.png"
        proc = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-ss",
                f"{ts:.2f}",
                "-i",
                str(video_path),
                "-vf",
                "thumbnail=12",
                "-frames:v",
                "1",
                str(target),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not target.is_file():
            raise TrailerError(f"ffmpeg frame extraction failed at {ts}s: {proc.stderr[-200:]}")
        with Image.open(target) as im:
            cleaned = strip_letterbox(im)
        cleaned.save(target, format="PNG")
        results.append((target, ts))
    return results


def build_contact_sheet(
    candidates: list[tuple[Path, float]],
    out_path: Path,
    *,
    cols: int = 4,
    tile_size: tuple[int, int] = (320, 180),
) -> Path:
    """Compose a numbered contact sheet (`#01`..`#NN`) so Vision can pick iconic shots at once."""
    tw, th = tile_size
    rows = max(1, math.ceil(len(candidates) / cols))
    sheet = Image.new("RGB", (cols * tw, rows * th), (16, 16, 20))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()
    for idx, (path, ts) in enumerate(candidates):
        r, c = divmod(idx, cols)
        x, y = c * tw, r * th
        with Image.open(path) as im:
            tile = im.convert("RGB").resize((tw, th), Image.Resampling.LANCZOS)
        sheet.paste(tile, (x, y))
        label = f"#{idx + 1:02d} ({ts:.0f}s)"
        draw.rectangle([x + 6, y + 6, x + 108, y + 28], fill=(0, 0, 0))
        draw.text((x + 12, y + 11), label, fill=(255, 224, 64), font=font)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG")
    return out_path


def _visual_energy_score(path: Path) -> float:
    """Offline fallback score favoring colorful, high-detail, well-lit action frames."""
    with Image.open(path) as im:
        arr = np.asarray(im.convert("RGB").resize((160, 90)), dtype=np.float32)
    lum = arr.mean(axis=2)
    mean_lum = float(lum.mean())
    if mean_lum < 22.0 or mean_lum > 235.0:
        return -100.0
    dx = np.abs(np.diff(lum, axis=1)).mean()
    dy = np.abs(np.diff(lum, axis=0)).mean()
    color_sat = float(np.std(arr, axis=2).mean())
    return float(dx + dy) * 2.0 + color_sat * 1.5


def pick_iconic_frames(
    candidates: list[tuple[Path, float]],
    sheet_path: Path,
    count: int,
    query: str,
    *,
    use_codex: bool = True,
    log: Any = print,
) -> list[PickedFrame]:
    """Use Codex Vision on the numbered contact sheet to pick the `count` most iconic action shots."""
    count = min(max(1, count), len(candidates))
    if use_codex:
        try:
            binary = codex_status()
            picked = _pick_with_codex(binary, candidates, sheet_path, count, query)
            if picked:
                return picked
        except (AgentUnavailable, OSError, subprocess.SubprocessError, ValueError) as exc:
            log(f"  trailer: vision picker unavailable ({exc}); using visual-energy fallback")

    # Deterministic fallback: pick highest visual energy frames in chronological order
    scored = sorted(
        enumerate(candidates, start=1),
        key=lambda item: _visual_energy_score(item[1][0]),
        reverse=True,
    )[:count]
    scored.sort(key=lambda item: item[0])
    return [
        PickedFrame(
            index=idx,
            path=path,
            timestamp_s=ts,
            description=f"Dynamic trailer action frame at {ts:.1f}s",
        )
        for idx, (path, ts) in scored
    ]


def _pick_with_codex(
    binary: Path,
    candidates: list[tuple[Path, float]],
    sheet_path: Path,
    count: int,
    query: str,
) -> list[PickedFrame] | None:
    task = (
        f"You are selecting the {count} most ICONIC, visually exciting movie-trailer frames from "
        f"this numbered contact sheet for '{query}' to redraw in a graphic-novel adventure.\n"
        "Selection rules:\n"
        f"- Pick EXACTLY {count} distinct frame numbers (1 to {len(candidates)}), ordered from "
        "earliest to latest.\n"
        "- STRONGLY PREFER recognizable hero/costume action shots, wide cityscapes, dramatic "
        "stunts, villains, gadgets, or iconic set-pieces.\n"
        "- AVOID plain talking-head close-ups, hands-only shots, blurry transitions, dark blank "
        "frames, and text-only title cards.\n"
        "- For each pick, write a concise, vivid 1-sentence visual description of what is actually "
        "shown in that exact frame (camera angle, hero/subject pose, setting, lighting).\n"
        "Reply with JSON matching the schema only."
    )
    with tempfile.TemporaryDirectory(prefix="kiddo-trailer-pick-") as tmp:
        work = Path(tmp)
        schema_path = work / "schema.json"
        reply_path = work / "reply.json"
        schema_path.write_text(json.dumps(PICKER_SCHEMA), encoding="utf-8")
        cmd = [
            str(binary),
            *image_codex_flags(),
            "--output-schema",
            str(schema_path),
            "-o",
            str(reply_path),
            "-i",
            str(sheet_path),
            "--",
            task,
        ]
        proc = subprocess.run(
            cmd,
            cwd=work,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PICKER_TIMEOUT_S,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        if proc.returncode != 0 or not reply_path.is_file():
            return None
        data = json.loads(reply_path.read_text(encoding="utf-8"))
        raw_picks = data.get("picks") if isinstance(data, dict) else None
        if not isinstance(raw_picks, list):
            return None
        seen: set[int] = set()
        out: list[PickedFrame] = []
        for item in raw_picks:
            if not isinstance(item, dict):
                continue
            idx = int(item.get("index", 0))
            desc = str(item.get("description", "")).strip()
            if 1 <= idx <= len(candidates) and idx not in seen:
                seen.add(idx)
                path, ts = candidates[idx - 1]
                out.append(PickedFrame(idx, path, ts, desc or f"Trailer shot at {ts:.1f}s"))
            if len(out) >= count:
                break
        return out if len(out) == count else None


def capture_for_book(
    folder: BookFolder,
    *,
    query: str | None = None,
    url: str | None = None,
    local_file: Path | None = None,
    force: bool = False,
    use_codex: bool = True,
    log: Any = print,
) -> dict[str, Any] | None:
    """Search, download, pick iconic letterbox-cropped keyframes, and link them onto pages."""
    book = json.loads(folder.book_json.read_text(encoding="utf-8"))
    cfg = trailer_config(book) or {}
    eff_query = (query or cfg.get("query") or "").strip()
    eff_url = (url or cfg.get("url") or "").strip()
    eff_local = local_file or (Path(cfg["local_file"]) if cfg.get("local_file") else None)

    if not (eff_query or eff_url or eff_local):
        log(f"  trailer: none configured for {folder.slug}; skipping")
        return None

    mpath = manifest_path(folder)
    if not force and not needs_trailer_capture(folder, book):
        log(f"  trailer: already captured ({mpath.name}); skipping")
        return json.loads(mpath.read_text(encoding="utf-8"))

    pages_cfg = cfg.get("pages")
    target_pages: list[int] = (
        [int(p) for p in pages_cfg if isinstance(p, int | str) and str(p).isdigit()]
        if isinstance(pages_cfg, list)
        else []
    )
    max_frames = int(
        cfg.get("max_frames") or (len(target_pages) if target_pages else DEFAULT_MAX_FRAMES)
    )

    source_title = ""
    source_url = eff_url
    source_channel = ""
    if eff_local is not None:
        if not eff_local.is_file():
            raise TrailerError(f"local trailer file not found: {eff_local}")
        video_path = eff_local
        source_title = eff_local.stem
    else:
        video_path = folder.build_dir / "trailer" / "source.mp4"
        if eff_url:
            log(f"  trailer: downloading {source_url}...")
            download_trailer(source_url, video_path)
        else:
            log(f"  trailer: searching YouTube for {eff_query!r}...")
            ranked = search_trailers(eff_query)
            last_exc: Exception | None = None
            for cand in ranked[:4]:
                log(f"  trailer: trying '{cand.title}' ({cand.channel}, {cand.duration:.0f}s)")
                try:
                    download_trailer(cand.url, video_path)
                    source_url = cand.url
                    source_title = cand.title
                    source_channel = cand.channel
                    last_exc = None
                    break
                except TrailerError as exc:
                    last_exc = exc
                    log(f"  trailer: candidate failed ({exc}); trying next...")
            if last_exc is not None:
                raise last_exc

    pool_dir = folder.build_dir / "trailer" / "pool"
    pool_size = max(CANDIDATE_POOL_SIZE, max_frames * 4)
    log(f"  trailer: sampling {pool_size} letterbox-cropped candidates...")
    pool = extract_candidate_pool(video_path, pool_dir, pool_size=pool_size)
    sheet_path = build_contact_sheet(pool, folder.build_dir / "trailer" / "contact_sheet.png")
    log(f"  trailer: selecting {max_frames} most iconic shots...")
    picked = pick_iconic_frames(
        pool,
        sheet_path,
        max_frames,
        eff_query or source_title or folder.slug,
        use_codex=use_codex,
        log=log,
    )

    ref_dir = folder.folder / TRAILER_REF_SUBDIR
    ref_dir.mkdir(parents=True, exist_ok=True)
    frames_meta: list[dict[str, Any]] = []
    page_by_num = {int(p["page_number"]): p for p in book.get("pages", []) if isinstance(p, dict)}
    book_changed = False
    for idx, pick in enumerate(picked, start=1):
        dest = ref_dir / f"frame_{idx:02d}.png"
        shutil.copyfile(pick.path, dest)
        rel = dest.relative_to(folder.folder).as_posix()
        mapped_page: int | None = target_pages[idx - 1] if (idx - 1) < len(target_pages) else None
        if mapped_page is not None and mapped_page in page_by_num:
            page = page_by_num[mapped_page]
            if force or not page.get("scene_reference"):
                page["scene_reference"] = rel
                page["trailer_shot_description"] = pick.description
                book_changed = True
        frames_meta.append(
            {
                "file": rel,
                "timestamp_s": pick.timestamp_s,
                "page_number": mapped_page,
                "description": pick.description,
            }
        )

    if book_changed:
        write_atomic(folder.book_json, book)

    manifest = {
        "query": eff_query,
        "url": source_url,
        "title": source_title,
        "channel": source_channel,
        "captured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "frames": frames_meta,
    }
    write_atomic(mpath, manifest)
    log(f"  trailer: saved {len(frames_meta)} iconic frames to {ref_dir}")
    return manifest


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m video_pipeline.trailer_capture")
    parser.add_argument("--book", required=True, help="Book slug in the books library")
    parser.add_argument("--query", default=None, help="Override YouTube trailer search query")
    parser.add_argument("--url", default=None, help="Override explicit YouTube trailer URL")
    parser.add_argument(
        "--file", type=Path, default=None, dest="local_file", help="Use a local MP4"
    )
    parser.add_argument("--force", action="store_true", help="Re-capture frames even if present")
    parser.add_argument("--no-vision", action="store_true", help="Skip Codex Vision picker")
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--books-dir", type=Path, default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        folder = book_folder(args.book, args.root, args.books_dir)
        capture_for_book(
            folder,
            query=args.query,
            url=args.url,
            local_file=args.local_file,
            force=args.force,
            use_codex=not args.no_vision,
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

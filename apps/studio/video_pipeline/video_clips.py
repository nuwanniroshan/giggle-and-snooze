"""Optional AI cover title video clip stage via the local NeonVerse MCP server.

Generates a single short, style-locked opening title video clip per dramatized episode from the
already-painted `cover_front.png` video cover illustration, so the episode's `cover-open` title card
plays as an animated clip while strictly preserving the book's illustrated art style and painted
title lettering.

The clip is cached at `<book>/clips/cover_front.mp4` alongside `<book>/clips/cover_front.json`.
In-between story pages are never sent to NeonVerse (they use the local animation pipeline). Classic
`read_aloud` books are untouched (0 clips). No automatic retries are performed after a timeout or
provider error to avoid duplicate paid generations.

The low-level NeonVerse MCP client (`call_neonverse_mcp`, `_encode_reference_image`, etc.) is kept
generic so it can be reused later for standalone short videos (Shorts/Reels).

Run: uv run python -m video_pipeline.video_clips --book SLUG [--force] [--dry-run]
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PIL import Image

from video_pipeline.episode import BookError, load_book
from video_pipeline.episode_tools import write_atomic
from video_pipeline.library import PROJECT_ROOT, BookFolder, LibraryError, book_folder
from video_pipeline.synthesize_voices import sha256_file

DEFAULT_MCP_SERVER = Path("C:/Disk/Projects/NeonVerseStudioUI/mcp/server.mjs")
DEFAULT_COVER_DURATION_SECONDS = 6
DEFAULT_ASPECT_RATIO = "16:9"
MCP_TOOL_TIMEOUT_SECONDS = 660
MAX_REFERENCE_IMAGES = 6
MAX_REF_IMAGE_DIM = 1280

COVER_STYLE_LOCK_DIRECTIVE = (
    "Create a lively, cinematic 2D animated TV/movie opening title sequence directly from the "
    "reference book cover illustration while STRICTLY preserving its exact illustrated art style, "
    "coloured-pencil and fine-liner ink linework, paper texture, colour palette, lighting, and "
    "character designs. Do NOT shift to photorealism, 3D CGI, glossy animation, or a different art "
    "style. Make full use of expressive 2D animation rather than a static loop: "
    "(1) Dynamic camera choreography — open with a sweeping cinematic camera reveal with layered "
    "parallax depth, gliding smoothly across the characters and environment before settling into a "
    "heroic final framing; "
    "(2) Living, expressive characters and world — animate the characters with natural hand-drawn "
    "life (blinking, smiling, gesturing, turning heads, hair and clothing swaying, pets reacting, "
    "and story props, diagrams, steam, leaves, or lights actively moving); "
    "(3) Kinetic title animation — bring the exact painted title lettering from the cover to life "
    "with energetic graphic-novel motion (elastic comic-book pop/bounce, subtle depth settle, and "
    "a warm light shimmer sweep) while keeping every word spelled identically, sharp, legible, and "
    "undistorted; do NOT misspell, garble, replace, or add any new text, captions, speech bubbles, "
    "or watermarks; "
    "(4) Synchronized instrumental title soundtrack — compose a rich, upbeat, cinematic "
    "instrumental opening title theme music cue synced to the camera entrance and title pop, with "
    "subtle foley/ambient touches and a clean musical resolve; strictly instrumental music and "
    "sound effects only (NO spoken dialogue, NO narration, NO singing or vocal lyrics). "
    "Keep it one continuous, cohesive opening title sequence with no jarring unrelated scene cuts."
)


_INPUT_BLOCKED_MARKERS = (
    "input blocked",
    "request blocked",
    "prohibited content",
    "content guidelines",
    "real people's names or likenesses",
    "real people",
    "likenesses",
    "safety filter",
    "blocked by safety",
    "content policy",
    "violates our policies",
)


class VideoClipError(RuntimeError):
    """Raised when NeonVerse clip generation or configuration fails."""


def _is_input_blocked_error(exc: Exception) -> bool:
    """True when the provider rejected the input synchronously due to a safety/policy filter."""
    msg = str(exc).lower()
    if "input blocked" in msg or "request blocked" in msg or "prohibited content" in msg:
        return True
    return "(400)" in msg and any(marker in msg for marker in _INPUT_BLOCKED_MARKERS)


def _book_character_names(book: dict) -> list[str]:
    names: set[str] = set()
    for char in (book.get("style_bible") or {}).get("characters") or []:
        if isinstance(char, dict) and char.get("name"):
            names.add(str(char["name"]).strip())
    return sorted((n for n in names if n), key=len, reverse=True)


def sanitize_cover_clip_prompt(prompt: str, book: dict) -> str:
    """Strip fictional character proper names so video safety filters don't mistake them for real
    people's names or likenesses."""
    sanitized = prompt
    for name in _book_character_names(book):
        sanitized = re.sub(
            rf"\b{re.escape(name)}(?:'s|’s)?\b",
            "the illustrated character",
            sanitized,
            flags=re.IGNORECASE,
        )
    sanitized = re.sub(
        r"the illustrated character(?:\s*,\s*the illustrated character)*(?:\s*,?\s*and\s+the illustrated character)+",
        "the illustrated characters",
        sanitized,
        flags=re.IGNORECASE,
    )
    disclaimer = "All figures are fictional 2D graphic-novel illustrations, not real people."
    if disclaimer.lower() not in sanitized.lower():
        sanitized = f"{sanitized.rstrip()} {disclaimer}"
    return sanitized


def mcp_server_path() -> Path:
    env_val = os.environ.get("NEONVERSE_MCP_SERVER", "").strip()
    if env_val:
        return Path(env_val)
    return DEFAULT_MCP_SERVER


def clips_dir(folder: BookFolder) -> Path:
    return folder.folder / "clips"


def cover_clip_path(folder: BookFolder) -> Path:
    return clips_dir(folder) / "cover_front.mp4"


def cover_clip_meta_path(folder: BookFolder) -> Path:
    return clips_dir(folder) / "cover_front.json"


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")


def _cover_clip_spec(book: dict) -> dict[str, Any]:
    raw = (book.get("metadata") or {}).get("cover_video_clip")
    if isinstance(raw, dict):
        return raw
    return {}


def cover_clip_enabled(book: dict) -> bool:
    """True when this book should generate a NeonVerse opening title clip from `cover_front.png`."""
    meta = book.get("metadata") or {}
    if meta.get("book_style") != "dramatized":
        return False
    if meta.get("cover_video_clip") is False:
        return False
    raw_intro = meta.get("intro_seconds")
    return not (
        isinstance(raw_intro, (int, float))
        and not isinstance(raw_intro, bool)
        and raw_intro <= 0
    )


def cover_clip_duration_seconds(book: dict) -> int:
    """Target duration in seconds for the cover clip, clamped to NeonVerse's 3-15s range."""
    spec = _cover_clip_spec(book)
    raw = spec.get("duration_seconds")
    if raw is None:
        raw = (book.get("metadata") or {}).get("intro_seconds")
    try:
        val = int(round(float(raw))) if raw is not None else DEFAULT_COVER_DURATION_SECONDS
    except (TypeError, ValueError):
        val = DEFAULT_COVER_DURATION_SECONDS
    return max(3, min(15, val))


def _cover_image_path(folder: BookFolder) -> Path:
    return folder.illustrations / "cover_front.png"


def _is_skipped_for_current_cover(folder: BookFolder) -> bool:
    """True when `cover_front.json` records a safety-blocked skip for the current cover art."""
    meta_file = cover_clip_meta_path(folder)
    if not meta_file.is_file():
        return False
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(meta, dict) or meta.get("status") != "skipped_blocked":
        return False
    cover_img = _cover_image_path(folder)
    if not cover_img.is_file():
        return False
    return meta.get("source_picture_sha256") == sha256_file(cover_img)


def needs_video_clips(folder: BookFolder, book: dict) -> bool:
    """True when the dramatized cover clip is enabled and has neither a cached MP4 nor a current
    safety-blocked skip record."""
    if not cover_clip_enabled(book):
        return False
    mp4 = cover_clip_path(folder)
    if mp4.is_file() and mp4.stat().st_size > 0:
        return False
    return not _is_skipped_for_current_cover(folder)


def _load_blueprint_optional(folder: BookFolder) -> dict[str, Any] | None:
    bp_path = getattr(folder, "blueprint_path", None)
    if bp_path is None or not Path(bp_path).is_file():
        return None
    try:
        data = json.loads(Path(bp_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def build_cover_clip_prompt(book: dict, blueprint: dict[str, Any] | None = None) -> str:
    """Build a rich, style-locked animated opening title prompt (camera, character life, kinetic
    title animation, and synced instrumental title music) anchored to the book's cover art."""
    spec = _cover_clip_spec(book)
    meta = book.get("metadata") or {}
    style_prefix = str((book.get("style_bible") or {}).get("style_prompt_prefix") or "").strip()
    motion_prompt = str(spec.get("prompt") or "").strip()
    music_prompt = str(spec.get("music_prompt") or "").strip()
    cover_prompt = str((book.get("covers") or {}).get("front") or "").strip()
    title = str(meta.get("title") or "").strip()
    subtitle = str(meta.get("subtitle") or "").strip()
    blurb = str(meta.get("blurb") or "").strip()

    bp = blueprint if isinstance(blueprint, dict) else {}
    bp_mood = str((bp.get("mood") or {}).get("summary") or "").strip()
    bp_lighting = str((bp.get("art") or {}).get("lighting") or "").strip()
    bp_music = str((bp.get("sound") or {}).get("music_direction") or "").strip()

    parts = [COVER_STYLE_LOCK_DIRECTIVE]
    if style_prefix:
        parts.append(f"Book art style to match exactly: {style_prefix}")
    if bp_lighting:
        parts.append(f"Lighting and atmosphere: {bp_lighting}")
    if title:
        title_line = f"Exact painted title on the cover to animate cleanly: '{title}'"
        if subtitle:
            title_line += f" (theme: {subtitle})"
        parts.append(f"{title_line}.")

    if motion_prompt:
        parts.append(f"Scene animation and camera choreography: {motion_prompt}")
    elif cover_prompt:
        parts.append(
            "Scene animation and camera choreography: Dynamic sweeping camera entrance with "
            "layered depth parallax, living animated characters, animated props, and kinetic "
            f"title reveal for this cover scene: {cover_prompt}"
        )
    else:
        context = bp_mood or blurb
        if context:
            parts.append(
                "Scene animation and camera choreography: Dynamic sweeping camera entrance with "
                "layered depth parallax, expressive animated characters interacting with their "
                "props, lively environmental details, and a bold comic-book kinetic title reveal "
                f"capturing this story's energy: {context}"
            )
        elif title:
            parts.append(
                "Scene animation and camera choreography: Dynamic sweeping camera entrance with "
                "layered depth parallax, expressive animated characters, lively props, and a bold "
                f"kinetic title reveal for '{title}'."
            )

    if music_prompt:
        parts.append(
            f"Title soundtrack direction: {music_prompt} "
            "Strictly instrumental music and subtle foley SFX only — no dialogue or vocals."
        )
    elif bp_music:
        parts.append(
            f"Title soundtrack direction: {bp_music} "
            "Shape it as a punchy opening title theme with an exciting entrance flourish synced "
            "to the title pop and a clean resolving chord. Strictly instrumental music and subtle "
            "foley SFX only — no dialogue or vocals."
        )
    else:
        parts.append(
            "Title soundtrack direction: Upbeat, warm, cinematic instrumental opening title theme "
            "with a bright musical entrance flourish synced to the title animation, subtle foley "
            "details, and a clean resolving cadence. Strictly instrumental — no dialogue or vocals."
        )

    return " ".join(parts)


def _encode_reference_image(path: Path) -> dict[str, str]:
    """Read an image, downscale if very large, and return `{mimeType, imageBytes}`."""
    with Image.open(path) as im:
        im = im.convert("RGB")
        if max(im.size) > MAX_REF_IMAGE_DIM:
            im.thumbnail((MAX_REF_IMAGE_DIM, MAX_REF_IMAGE_DIM), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=92)
    return {
        "mimeType": "image/jpeg",
        "imageBytes": base64.b64encode(buf.getvalue()).decode("ascii"),
    }


def collect_cover_reference_images(folder: BookFolder, book: dict) -> list[dict[str, str]]:
    """Collect the painted `cover_front.png` video cover (plus optional character refs if opted in)."""
    spec = _cover_clip_spec(book)
    cover_img = _cover_image_path(folder)
    if not cover_img.is_file():
        raise VideoClipError(
            f"Video cover illustration not found at {cover_img}; run the paint stage first."
        )

    refs: list[dict[str, str]] = [_encode_reference_image(cover_img)]

    if spec.get("include_character_refs", False):
        char_dir = folder.folder / "references" / "characters"
        if char_dir.is_dir():
            for name in _book_character_names(book):
                if len(refs) >= MAX_REFERENCE_IMAGES:
                    break
                slug = _slugify(name)
                for ext in (".png", ".jpg", ".jpeg", ".webp"):
                    cand = char_dir / f"{slug}{ext}"
                    if cand.is_file():
                        refs.append(_encode_reference_image(cand))
                        break
    return refs


def _send_jsonrpc(proc: subprocess.Popen, payload: dict) -> None:
    assert proc.stdin is not None
    line = json.dumps(payload, separators=(",", ":")) + "\n"
    proc.stdin.write(line.encode("utf-8"))
    proc.stdin.flush()


def _read_jsonrpc_response(proc: subprocess.Popen, expected_id: int) -> dict:
    assert proc.stdout is not None
    while True:
        raw = proc.stdout.readline()
        if not raw:
            stderr_text = ""
            if proc.stderr is not None:
                stderr_text = proc.stderr.read().decode("utf-8", errors="replace").strip()
            raise VideoClipError(
                f"NeonVerse MCP server closed stdout before replying (id={expected_id}). "
                f"{stderr_text}"
            )
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("id") == expected_id:
            return msg


def call_neonverse_mcp(
    *,
    prompt: str,
    duration_seconds: int,
    aspect_ratio: str,
    reference_images: list[dict[str, str]],
    output_dir: Path,
    server_path: Path | None = None,
    timeout_seconds: int = MCP_TOOL_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Invoke `generate_video_clip` on the local NeonVerse stdio MCP server.

    Reusable low-level helper (used for cover title clips today and future short videos).
    Per NeonVerse documentation, this performs a single paid call with no automatic retry.
    """
    server = server_path or mcp_server_path()
    if not server.is_file():
        raise VideoClipError(
            f"NeonVerse MCP server not found at {server}. "
            "Set NEONVERSE_MCP_SERVER to the path of NeonVerseStudioUI/mcp/server.mjs."
        )
    output_dir.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "NEONVERSE_OUTPUT_DIR": str(output_dir.resolve())}

    proc = subprocess.Popen(  # noqa: S603 - fixed node + local server path
        ["node", str(server)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        _send_jsonrpc(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "giggle-and-snooze-studio", "version": "1.0.0"},
                },
            },
        )
        init_resp = _read_jsonrpc_response(proc, 1)
        if "error" in init_resp:
            raise VideoClipError(f"NeonVerse MCP initialize failed: {init_resp['error']}")

        _send_jsonrpc(
            proc,
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        )

        arguments: dict[str, Any] = {
            "prompt": prompt,
            "aspectRatio": aspect_ratio,
            "durationSeconds": max(3, min(15, int(duration_seconds))),
        }
        if reference_images:
            arguments["referenceImages"] = reference_images[:MAX_REFERENCE_IMAGES]

        _send_jsonrpc(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "generate_video_clip", "arguments": arguments},
            },
        )

        holder: dict[str, Any] = {}

        def _reader() -> None:
            try:
                holder["resp"] = _read_jsonrpc_response(proc, 2)
            except BaseException as exc:  # noqa: BLE001
                holder["exc"] = exc

        thread = threading.Thread(target=_reader, daemon=True)
        thread.start()
        thread.join(timeout=timeout_seconds)
        if thread.is_alive():
            proc.kill()
            raise VideoClipError(
                f"NeonVerse generate_video_clip timed out after {timeout_seconds}s "
                "(not retrying automatically to avoid duplicate charges)."
            )
        if "exc" in holder:
            raise holder["exc"]
        resp = holder["resp"]
        if "error" in resp:
            raise VideoClipError(f"NeonVerse MCP tool error: {resp['error']}")
        result = resp.get("result") or {}
        if result.get("isError"):
            text = " ".join(
                c.get("text", "") for c in result.get("content", []) if isinstance(c, dict)
            ).strip()
            raise VideoClipError(f"NeonVerse generate_video_clip failed: {text or result}")

        structured = result.get("structuredContent")
        if isinstance(structured, dict) and structured.get("path"):
            return structured
        for item in result.get("content", []):
            if isinstance(item, dict) and item.get("type") == "text":
                try:
                    parsed = json.loads(item["text"])
                    if isinstance(parsed, dict) and parsed.get("path"):
                        return parsed
                except json.JSONDecodeError:
                    continue
        raise VideoClipError(f"Unexpected NeonVerse MCP response: {result}")
    finally:
        if proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.close()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def _record_skipped_cover(
    meta_file: Path,
    *,
    pic_sha: str,
    reason: str,
    prompt: str,
) -> None:
    meta_file.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(
        meta_file,
        {
            "target": "cover_front",
            "status": "skipped_blocked",
            "source_picture": "cover_front.png",
            "source_picture_sha256": pic_sha,
            "reason": reason,
            "prompt": prompt,
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        },
    )


def generate_cover_clip_for_book(
    folder: BookFolder,
    *,
    force: bool = False,
    dry_run: bool = False,
    server_path: Path | None = None,
    caller=call_neonverse_mcp,
) -> Path | None:
    """Generate (or reuse cached) NeonVerse opening title clip from `cover_front.png`."""
    book = load_book(folder.book_json)
    if not cover_clip_enabled(book):
        print("video_clips: cover title clip disabled for this book; nothing to do.", flush=True)
        return None

    out_dir = clips_dir(folder)
    staging_dir = out_dir / ".staging"
    target = cover_clip_path(folder)
    meta_file = cover_clip_meta_path(folder)

    if not force and target.is_file() and target.stat().st_size > 0:
        print(f"video_clips: cover title clip already cached at {target.name}", flush=True)
        return target
    if not force and _is_skipped_for_current_cover(folder):
        print(
            "video_clips: cover title clip previously skipped (provider safety block); "
            "using depth-parallax cover animation",
            flush=True,
        )
        return None

    spec = _cover_clip_spec(book)
    duration = cover_clip_duration_seconds(book)
    aspect = str(spec.get("aspect_ratio") or DEFAULT_ASPECT_RATIO)
    blueprint = _load_blueprint_optional(folder)
    prompt = build_cover_clip_prompt(book, blueprint=blueprint)
    refs = collect_cover_reference_images(folder, book)
    pic_sha = sha256_file(_cover_image_path(folder))

    if dry_run:
        print(
            f"video_clips: [dry-run] cover_front ({duration}s {aspect}, "
            f"{len(refs)} ref image(s)): {prompt[:140]}...",
            flush=True,
        )
        return None

    print(
        f"video_clips: generating cover_front title clip via NeonVerse MCP "
        f"({duration}s {aspect}, {len(refs)} ref image(s))...",
        flush=True,
    )
    used_prompt = prompt
    try:
        result = caller(
            prompt=used_prompt,
            duration_seconds=duration,
            aspect_ratio=aspect,
            reference_images=refs,
            output_dir=staging_dir,
            server_path=server_path,
        )
    except VideoClipError as first_exc:
        if not _is_input_blocked_error(first_exc):
            raise
        sanitized = sanitize_cover_clip_prompt(prompt, book)
        if sanitized != prompt:
            print(
                "video_clips: cover_front input blocked by safety filter; "
                "retrying once with anonymized character names...",
                flush=True,
            )
            used_prompt = sanitized
            try:
                result = caller(
                    prompt=used_prompt,
                    duration_seconds=duration,
                    aspect_ratio=aspect,
                    reference_images=refs,
                    output_dir=staging_dir,
                    server_path=server_path,
                )
            except VideoClipError as second_exc:
                if not _is_input_blocked_error(second_exc):
                    raise
                _record_skipped_cover(
                    meta_file,
                    pic_sha=pic_sha,
                    reason=str(second_exc),
                    prompt=used_prompt,
                )
                print(
                    "video_clips: cover_front still blocked by provider safety filter; "
                    f"falling back to depth-parallax cover animation: {second_exc}",
                    flush=True,
                )
                return None
        else:
            _record_skipped_cover(
                meta_file,
                pic_sha=pic_sha,
                reason=str(first_exc),
                prompt=used_prompt,
            )
            print(
                "video_clips: cover_front blocked by provider safety filter; "
                f"falling back to depth-parallax cover animation: {first_exc}",
                flush=True,
            )
            return None

    generated_path = Path(str(result["path"]))
    if not generated_path.is_file() or generated_path.stat().st_size == 0:
        raise VideoClipError(f"NeonVerse returned missing or empty clip: {generated_path}")

    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp.mp4")
    shutil.copy2(generated_path, tmp)
    tmp.replace(target)
    try:
        if generated_path.resolve().is_relative_to(staging_dir.resolve()):
            generated_path.unlink(missing_ok=True)
    except OSError:
        pass

    write_atomic(
        meta_file,
        {
            "target": "cover_front",
            "source_picture": "cover_front.png",
            "source_picture_sha256": pic_sha,
            "duration_seconds": duration,
            "aspect_ratio": aspect,
            "reference_count": len(refs),
            "prompt": used_prompt,
            "bytes": target.stat().st_size,
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        },
    )
    print(
        f"video_clips: saved {target.name} ({target.stat().st_size // 1024} KB)",
        flush=True,
    )
    return target


def generate_clips_for_book(
    folder: BookFolder,
    *,
    force: bool = False,
    dry_run: bool = False,
    server_path: Path | None = None,
    caller=call_neonverse_mcp,
) -> list[Path]:
    """Generate (or reuse cached) NeonVerse cover title clip for the book."""
    created = generate_cover_clip_for_book(
        folder,
        force=force,
        dry_run=dry_run,
        server_path=server_path,
        caller=caller,
    )
    return [created] if created is not None else []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate a style-locked opening title video clip from cover_front.png via NeonVerse MCP."
    )
    parser.add_argument("--book", required=True, help="Book slug")
    parser.add_argument("--root", default=str(PROJECT_ROOT), help="Project root")
    parser.add_argument("--books-dir", default=None, help="External books directory")
    parser.add_argument("--force", action="store_true", help="Regenerate existing cached cover clip")
    parser.add_argument("--dry-run", action="store_true", help="Print prompt without calling MCP")
    args = parser.parse_args(argv)

    try:
        folder = book_folder(
            args.book,
            root=Path(args.root),
            books_dir=Path(args.books_dir) if args.books_dir else None,
        )
        generate_clips_for_book(
            folder,
            force=args.force,
            dry_run=args.dry_run,
        )
    except (BookError, LibraryError, VideoClipError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

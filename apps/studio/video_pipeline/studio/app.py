"""The studio web app (spec 004, Phase 3): pages, stage controls, live logs and media.

Server-rendered Jinja pages (autoescaped) plus a small script that polls the job endpoints for
live progress; everything except live updating works without JavaScript. The app only binds the
loopback address and answers only requests addressed to it by a loopback name (Host header), so a
DNS-rebinding page cannot read it. POSTs carrying an Origin or Referer from another site are
refused, so a page on the web cannot drive the studio through the browser.

Handlers that touch files or wait on a job are plain functions, which Starlette runs in its
thread pool; the few that must await the request body hand the rest to the pool too, so a slow
stop or a page full of file hashing never holds up the polling endpoints.

Because handlers run concurrently in that pool, every check-then-act (busy or gate check, then
start a stage; no job running, then write the book, the script, the reviewed mark or the audio
approval) happens under one `Studio.write_lock`, so a stage cannot start between a handler's check
and its write, and no write can land between a stage's gate check and its start (review fixes,
round 2). Only the check and that one write sit inside the lock; stopping a job and page views do
not take it.

All state comes from `books` (pipeline files) and the `JobRunner`; the gates are the pipeline's
own: voices need the reviewed script, render needs approved audio (FR-4), a page preview needs
that page's voice track (spec 010 FR-15).
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import hashlib
import io
import json
import os
import re
import secrets
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import uvicorn
from PIL import Image
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from video_pipeline import cleanup
from video_pipeline import facebook as fb
from video_pipeline import facebook_api as fapi
from video_pipeline import synthesize_voices as sv
from video_pipeline import youtube as yt
from video_pipeline import youtube_api as yapi
from video_pipeline.blueprint import BlueprintError, rebuild_style_bible
from video_pipeline.contract import ConfigError
from video_pipeline.drafts import DraftError, DraftStore
from video_pipeline.episode import BookError, load_book
from video_pipeline.library import (
    PROJECT_ROOT,
    default_books_dir,
    normalize_books_dir,
    read_settings,
    resolve_books_location,
    save_settings,
    settings_file,
)
from video_pipeline.motion_plan import page_picture
from video_pipeline.render_episode import VideoPaths, voices_command
from video_pipeline.studio import books as sb
from video_pipeline.studio.jobs import Busy, JobRunner, StudioLocked, UnknownJob, stage_command
from video_pipeline.timeline import page_section_name

STUDIO_DIR = Path(__file__).resolve().parent
HOST = "127.0.0.1"
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
DEFAULT_PORT = 7001
LOG_TAIL_CHARS = 20_000
STATE_WORDS = {
    "not_started": "NOT STARTED",
    "running": "RUNNING",
    "done": "DONE",
    "needs_review": "NEEDS REVIEW",
    "approved": "APPROVED",
    "failed": "FAILED",
    "interrupted": "INTERRUPTED",
    "out_of_date": "OUT OF DATE",
    "stopped": "STOPPED",
    "finished": "FINISHED",
    "pending review": "PENDING REVIEW",
}
STAGE_BUTTONS = {
    "script": "Generate script",
    "voices": "Synthesize voices",
    "render": "Render video",
    "plan": "Plan pictures",
    "cut": "Cut layers",
    "ground": "Ground camera",
    sb.PAINT_STAGE: "Paint pictures",
    sb.BUILD_STAGE: "Build book",
    sb.YOUTUBE_TEXT_STAGE: "Write YouTube text",
    sb.YOUTUBE_UPLOAD_STAGE: "Upload to YouTube",
    sb.FACEBOOK_TEXT_STAGE: "Write Facebook text",
    sb.FACEBOOK_PUBLISH_STAGE: "Publish to Facebook",
}
# Spec 024 / 031: the settings pages show only these fixed notices (never text from the query).
YOUTUBE_NOTICES = {
    "connected": "Connected.",
    "disconnected": "Disconnected. Not connected.",
}
FACEBOOK_NOTICES = {
    "connected": "Connected.",
    "choose_page": "Choose which Facebook Page to connect.",
    "disconnected": "Disconnected. Not connected.",
}
SETTINGS_NOTICES = {
    "saved": "Library path saved.",
    "reset": "Library path reset to default.",
}
SOURCE_LABELS = {
    "cli": "Command-line flag",
    "root": "Explicit root",
    "env": "Environment variable",
    "dotenv": ".env file",
    "settings": "Saved studio setting",
    "default": "Default sibling folder",
}
_OAUTH_ERROR = re.compile(r"^[a-z_]{1,64}$")
MASK_CACHE_SIZE = 32
THUMB_WIDTH = 640  # spec 014 FR-1: covers and page pictures in lists
THUMB_CACHE_SIZE = 96
_LAYER_NAME = re.compile(r"^page_(\d+)_(.+)$")
_MASK_NAME = re.compile(r"^page_(\d+)\.png$")
_FB_CARD_NAME = re.compile(r"^(?:cover|page_(\d{2,}))\.jpg$")
_PREVIEW_NAME = re.compile(r"^page_(\d{2,})\.mp4$")
_PROBLEM_LINE = re.compile(r"^(intro|outro) line (\d+)\b")
_PROBLEM_PAGE_LINE = re.compile(r"^page (\d+) (narration|Q&A) line (\d+)\b")
_PROBLEM_PAGE = re.compile(r"^page (\d+)\b")

CommandFor = Callable[..., list[str]]


def static_url(name: str) -> str:
    """A /static URL tagged with the file's modification time, so browsers drop stale copies."""
    path = STUDIO_DIR / "static" / name
    version = int(path.stat().st_mtime) if path.is_file() else 0
    return f"/static/{name}?v={version}"


def format_duration(seconds: float) -> str:
    """`m:ss`, or `h:mm:ss` from an hour."""
    total = round(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _elapsed(job: dict) -> float:
    try:
        start = datetime.fromisoformat(job["started_at"])
        end = datetime.fromisoformat(job["ended_at"]) if job.get("ended_at") else datetime.now(UTC)
    except (KeyError, TypeError, ValueError):
        return 0.0
    return max((end - start).total_seconds(), 0.0)


def human_size(size: int) -> str:
    """`size` bytes for people: "512 B", "2.0 KB", "3.4 MB"."""
    value = float(size)
    for unit in ("B", "KB", "MB"):
        if value < 1024 or unit == "MB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"  # pragma: no cover - the loop returns at MB


def _state_word(state: str | None) -> str:
    return STATE_WORDS.get(state or "", (state or "").upper())


# --- pipeline facts the pages and gates need ---------------------------------------------------


def _audio_paths(paths: sb.StudioPaths, book: sb.Book) -> sv.AudioPaths:
    return sv.AudioPaths(sb.folder_of(paths, book).build_dir / "audio")


def _video_paths(paths: sb.StudioPaths, book: sb.Book) -> VideoPaths:
    return VideoPaths(sb.folder_of(paths, book).build_dir / "video")


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _approval_problems(paths: sb.StudioPaths, book: sb.Book) -> list[str]:
    """The render gate, exactly as render applies it (spec 003)."""
    try:
        cfg = sv.load_voice_config(paths.config_dir / "voices.json")
        book_data = load_book(book.book_path)
    except (ConfigError, BookError) as exc:
        return [str(exc)]
    script = sb.script_path(paths, book)
    settings_sha = sv.current_settings_sha(cfg, book_data, book.book_path, script)
    return sv.approval_problems(_audio_paths(paths, book), script, settings_sha, book.book_path)


def _script_reviewed(paths: sb.StudioPaths, book: sb.Book) -> bool:
    """Reviewed mark matches the script, or the audio was synthesized from exactly this script
    (which the command line only does with `--reviewed`), as `books.stage_status` decides."""
    script = sb.script_path(paths, book)
    if not script.exists():
        return False
    if sb.reviewed_ok(paths, book):
        return True
    record = _read_json(_audio_paths(paths, book).status)
    return record is not None and record.get("script_sha256") == sv.script_sha256(script)


def _track_names(audio: sv.AudioPaths) -> list[str]:
    """Tracks named by timing files, in episode order (intro, pages, outro)."""
    if not audio.tracks.is_dir():
        return []
    names = sorted(p.stem for p in audio.tracks.glob("*.json") if not p.name.endswith(".tmp"))
    order = {"intro": 0, "outro": 2}
    return sorted(names, key=lambda n: (order.get(n, 1), n))


def _problem_target(problem: str, page_lines: dict[int, list[dict]]) -> str | None:
    """The line id (or `page-PP` for page-level problems) a validation problem is about."""
    if m := _PROBLEM_LINE.match(problem):
        return f"{m.group(1)}-{int(m.group(2)):02d}"
    if m := _PROBLEM_PAGE_LINE.match(problem):
        number, kind, index = int(m.group(1)), m.group(2), int(m.group(3))
        if kind == "Q&A":
            lines = page_lines.get(number, [])
            split = 0
            while split < len(lines) and lines[split].get("role") == "narration":
                split += 1
            index += split
        return f"page-{number:02d}-{index:02d}"
    if m := _PROBLEM_PAGE.match(problem):
        return f"page-{int(m.group(1)):02d}"
    return None


# --- the app -----------------------------------------------------------------------------------


class Studio:
    """Request handlers bound to one studio root, job runner and stage command builder."""

    def __init__(
        self,
        paths: sb.StudioPaths,
        runner: JobRunner,
        command_for: CommandFor,
        port: int,
        scheme: str = "http",
    ) -> None:
        self.paths = paths
        self.runner = runner
        self.command_for = command_for
        self.write_lock = threading.Lock()  # serialises every check-then-act (module docstring)
        self.masks: dict[tuple[str, int, str], bytes] = {}  # (slug, page, cut_hash) → PNG
        self.masks_lock = threading.Lock()
        self._preview_voice_lock = threading.Lock()
        self._preview_voice: object | None = None
        self.preview_voice_factory: Callable[..., object] | None = None
        self.thumbs: dict[tuple[str, int], bytes] = {}  # (path, mtime_ns) → JPEG (spec 014)
        self.drafts = DraftStore(paths.root, paths.custom_books_dir)
        self.port = port
        self.scheme = scheme
        self.allowed_origins = {f"{scheme}://{HOST}:{port}", f"{scheme}://localhost:{port}"}
        # Spec 024: one consent in flight at a time; the factories are swapped in tests (None:
        # the real Google flow, client and revoke).
        self.youtube_pending: yapi.Pending | None = None
        self.youtube_flow_factory: Callable[..., object] | None = None
        self.youtube_client_factory: Callable[[object], object] | None = None
        self.youtube_revoke: Callable[[str], None] | None = None
        self.youtube_load_credentials: Callable[..., object] | None = None
        # Spec 031: Facebook OAuth + Page picker state and injectable fakes for tests.
        self.facebook_pending: fapi.Pending | None = None
        self.facebook_pending_pages: fapi.PendingPages | None = None
        self.facebook_oauth: object | None = None
        self.facebook_client_factory: Callable[..., object] | None = None
        self.facebook_revoke: Callable[[str], None] | None = None
        self.facebook_verify_connection: Callable[..., object] | None = None
        self.facebook_cards: dict[tuple[str, str, str], bytes] = {}
        self.templates = Jinja2Templates(directory=STUDIO_DIR / "templates")
        self.templates.env.autoescape = True
        self.templates.env.globals.update(
            state_word=_state_word,
            stage_labels=sb.STAGE_LABELS,
            format_duration=format_duration,
            static_url=static_url,
            draft_has_blueprint=lambda draft_id: self.drafts.blueprint_path(draft_id).is_file(),
            draft_autopilot=self.draft_autopilot,
            draft_existing_book=self.drafts.existing_book_slug,
            flow_steps=self.flow_steps,
            cover_url=self.cover_url,
            human_size=human_size,
        )

    # --- helpers --------------------------------------------------------------------------------

    def running(self) -> dict | None:
        job = self.runner.current()
        if job is None:
            return None
        if job["stage"] in ("ideas", "candidate"):
            title = "story ideas"
        elif job["stage"] in ("book", "blueprint") or (
            job["stage"] in ("redesign", sb.AUTOPILOT_STAGE) and self.drafts.get(job["book"])
        ):
            draft = self.drafts.get(job["book"])
            title = draft["idea"]["title"] if draft else "a draft book"
        else:
            book = sb.get_book(self.paths, job["book"])
            if book is None and job["stage"] == sb.AUTOPILOT_STAGE and job["book"].isalnum():
                run = sb.autopilot_run_for_draft(self.paths, job["book"], job)  # spec 021
                book = sb.get_book(self.paths, run["book"]) if run and run.get("book") else None
            title = book.title if book else job["book"]
        return {
            **job,
            "title": title,
            "label": sb.STAGE_LABELS.get(job["stage"], job["stage"]),
            "elapsed": _elapsed(job),
        }

    def render(self, request: Request, name: str, context: dict, status: int = 200) -> Response:
        page_context = {"running": self.running(), **context}
        book = page_context.get("book")
        if book is not None:
            page_job_keys = ("animation_job", "preview_job", "repaint_job", "cleanup_job")
            if any(key in context for key in page_job_keys):
                page_jobs = [context[key] for key in page_job_keys if context.get(key)]
                activity_job = (
                    max(page_jobs, key=lambda job: job.get("started_at") or "")
                    if page_jobs
                    else self.last_job(book)
                )
                page_context.setdefault(
                    "activity_job", activity_job
                )
            else:
                page_context.setdefault("activity_job", context.get("job") or self.last_job(book))
            page_context.setdefault("library_books", sb.list_books(self.paths))
        return self.templates.TemplateResponse(
            request, name, page_context, status_code=status
        )

    def message(self, request: Request, title: str, lines: list[str], status: int, back=None):
        return self.render(
            request, "message.html", {"title": title, "lines": lines, "back": back}, status
        )

    def not_found(self, request: Request) -> Response:
        return self.message(request, "Not found", ["There is nothing here."], 404, "/")

    def book_or_none(self, request: Request) -> sb.Book | None:
        return sb.get_book(self.paths, request.path_params["slug"])

    def flow_steps(
        self,
        book: sb.Book,
        *,
        status: dict | None = None,
        rows: list[dict] | None = None,
    ) -> list[dict]:
        """The book's pipeline as the studio's top strip: one step per page, in pipeline order.

        `tone` groups the stage state for styling; the first unfinished stage is `current`."""
        if status is None:
            status = self.status_of(book)
        tones = {
            "done": "done",
            "approved": "done",
            "running": "running",
            "failed": "failed",
            "interrupted": "failed",
            "needs_review": "attention",
            "out_of_date": "attention",
        }
        base = f"/books/{book.slug}"
        if rows is None:
            try:
                rows = sb.page_animation(self.paths, book)
            except Exception:  # a book with broken data: the strip still renders
                rows = []
        cut = sum(r["cut_state"] == "cut" for r in rows)
        animated = bool(rows) and cut == len(rows)
        animation = {
            "state": "done" if animated else "not_started",
            "note": f"{cut} of {len(rows)} pages cut" if rows and not animated else None,
        }
        pictures = status["pictures"]
        painted = not pictures["missing"] and pictures["state"] != "running"
        stages = [
            ("script", "Script", f"{base}/script", status["script"]["state"], None),
            ("audio", "Voices", f"{base}/audio", status["voices"]["state"], None),
            ("pictures", "Pictures", f"{base}#stage-paint", pictures["state"], None),
            ("animation", "Animation", f"{base}/animation", animation["state"], animation["note"]),
            ("video", "Video", f"{base}/video", status["video"]["state"], None),
        ]
        required = [(k, st) for k, _l, _h, st, _n in stages if k not in ("animation", "pictures")]
        current = next((k for k, st in required if st not in ("done", "approved")), None)
        if current == "video" and not painted:
            current = "pictures"
        elif current == "video" and not animated:
            current = "animation"  # the pass that comes just before the render
        steps = [
            {
                "key": "book",
                "label": "Book",
                "href": base,
                "state": None,
                "note": None,
                "tone": "idle",
                "current": False,
            }
        ]
        for key, label, href, state, note in stages:
            steps.append(
                {
                    "key": key,
                    "label": label,
                    "href": href,
                    "state": state,
                    "note": note,
                    "tone": tones.get(state, "idle"),
                    "current": key == current,
                }
            )
        return steps

    def cover_url(self, book: sb.Book) -> str | None:
        """The front cover's thumbnail URL, or None when the book has no cover file yet."""
        path = self.media_path(book, "illustration", "cover_front.png")
        if path is None or not path.is_file():
            return None
        return f"/media/{book.slug}/thumb/cover_front.png?v={path.stat().st_mtime_ns}"

    def thumb_jpeg(self, path: Path) -> bytes:
        """A JPEG of `path` at most THUMB_WIDTH wide, cached in memory and on disk by stat."""
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns)
        with self.masks_lock:
            if (data := self.thumbs.get(key)) is not None:
                return data
        slot = hashlib.sha256(f"{os.fspath(path.resolve())}:{THUMB_WIDTH}".encode()).hexdigest()[
            :24
        ]
        thumbs_dir = self.paths.studio_dir / "thumbs"
        disk_path = thumbs_dir / f"{slot}-{stat.st_mtime_ns}-{stat.st_size}.jpg"
        try:
            data = disk_path.read_bytes()
        except OSError:
            with Image.open(path) as im:
                im = im.convert("RGB")
                if im.width > THUMB_WIDTH:
                    height = round(im.height * THUMB_WIDTH / im.width)
                    im = im.resize((THUMB_WIDTH, height), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=82, optimize=True)
            data = buf.getvalue()
            with contextlib.suppress(OSError):
                thumbs_dir.mkdir(parents=True, exist_ok=True)
                for old in thumbs_dir.glob(f"{slot}-*.jpg"):
                    if old != disk_path:
                        old.unlink(missing_ok=True)
                tmp = thumbs_dir / f".{disk_path.name}.{secrets.token_hex(4)}.tmp"
                try:
                    tmp.write_bytes(data)
                    tmp.replace(disk_path)
                finally:
                    tmp.unlink(missing_ok=True)
        with self.masks_lock:
            if len(self.thumbs) >= THUMB_CACHE_SIZE:
                self.thumbs.pop(next(iter(self.thumbs)))
            self.thumbs[key] = data
        return data

    def status_of(self, book: sb.Book, *, video_result: tuple[str, str] | None = None) -> dict:
        return sb.stage_status(
            self.paths,
            book,
            self.runner.latest,
            self.autopilot_of(book),
            video_result=video_result,
        )

    def autopilot_of(self, book: sb.Book) -> dict | None:
        """The book's last autopilot run as shown (a dead `running` one is `interrupted`)."""
        return sb.autopilot_run(self.paths, book.slug, self.runner.current())

    def autopilot_reason(self, book: sb.Book) -> str | None:
        """Why the book's script and audio cannot be changed now: autopilot runs for it (FR-3)."""
        job = self.runner.current()
        if job is None or job["stage"] != sb.AUTOPILOT_STAGE:
            return None
        run = self.autopilot_of(book)
        if job["book"] == book.slug or (run is not None and run.get("state") == "running"):
            return "autopilot is running for this book; wait for it or stop it"
        return None

    def busy_reason(self) -> str | None:
        job = self.running()
        if job is None:
            return None
        return f"{job['label']} is running for {job['title']}"

    def gate(self, book: sb.Book, stage: str, page: int | None = None) -> str | None:
        """Why `stage` cannot start for `book` now (None when it can), busy aside. A page
        preview needs that page's voice track, not the audio approval (spec 010 FR-15)."""
        if book.error:
            return f"the book data has a problem: {book.error}"
        if stage == sb.PREVIEW_STAGE:
            audio = _audio_paths(self.paths, book)
            name = page_section_name(int(page or 0))
            if not (audio.track(name).is_file() and audio.track_timing(name).is_file()):
                return (
                    f"no voice track for page {page}: synthesize the voices first – "
                    f"run {voices_command(book.slug)}"
                )
        if stage == "plan" and page is not None and not self.page_picture_file(book, page).is_file():
            return "paint the picture first"
        if stage == "cut" and page is not None:
            rows = sb.page_animation(self.paths, book)
            row = next((r for r in rows if r["page_number"] == page), None)
            if row is None or row["plan_state"] != "ok":
                state = row["plan_state"] if row else "missing"
                return (
                    f"plan page {page} first"
                    if state == "none"
                    else f"replan page {page} first ({state} plan)"
                )
        if stage == "ground":
            rows = sb.page_animation(self.paths, book)
            if page is not None:
                row = next((r for r in rows if r["page_number"] == page), None)
                if row is None or row["cut_state"] != "cut":
                    return f"cut page {page} first"
            elif not any(r["cut_state"] == "cut" for r in rows):
                return f"cut layers first – run {sb.STAGE_LABELS['cut']} (Cut layers)"
        if stage == sb.CLEANUP_STAGE and not self.page_picture_file(book, page).is_file():
            return "paint the picture first"
        if stage == "voices":
            if not sb.script_path(self.paths, book).exists():
                return "generate the script first"
            if not _script_reviewed(self.paths, book):
                return "review the script and mark it as reviewed first"
        if stage == "render":
            problems = _approval_problems(self.paths, book)
            if problems:
                return problems[0]
        if stage == sb.BUILD_STAGE:
            missing = sb.paint_state(self.paths, book)["missing"]
            if missing:
                return f"paint the missing pictures first: {', '.join(missing)}"
        if stage == sb.YOUTUBE_TEXT_STAGE:
            return sb.youtube_panel(self.paths, book)["write_disabled"]
        if stage == sb.YOUTUBE_UPLOAD_STAGE:
            return sb.youtube_panel(self.paths, book)["upload_disabled"]
        if stage == sb.FACEBOOK_TEXT_STAGE:
            return sb.facebook_panel(self.paths, book)["write_disabled"]
        if stage == sb.FACEBOOK_PUBLISH_STAGE:
            return sb.facebook_panel(self.paths, book)["publish_disabled"]
        return None

    def last_job(
        self, book: sb.Book, stages: tuple[str, ...] | None = None, page: int | None = None
    ) -> dict | None:
        stages = stages or (
            *sb.STAGES,
            *sb.ANIMATION_STAGES,
            sb.PAINT_STAGE,
            sb.REPAINT_STAGE,
            sb.CLEANUP_STAGE,
            sb.BUILD_STAGE,
            sb.AUTOPILOT_STAGE,
            "redesign",
            *sb.YOUTUBE_STAGES,
            *sb.FACEBOOK_STAGES,
        )
        jobs = [j for s in stages if (j := self.runner.latest(book.slug, s, page))]
        if not jobs:
            return None
        job = max(jobs, key=lambda j: (str(j.get("started_at") or ""), j["id"]))
        return self.job_view(job)

    def job_view(self, job: dict) -> dict:
        """A job record with its label, elapsed time and log tail, for the `job_log` panel."""
        try:
            text, offset = self.runner.log(job["id"], 0)
        except UnknownJob:
            text, offset = "", 0
        live = self.runner.current()
        return {
            **job,
            "label": sb.STAGE_LABELS.get(job["stage"], job["stage"]),
            "elapsed": _elapsed(job),
            "log": text[-LOG_TAIL_CHARS:],
            "offset": offset,
            "live": live is not None and live["id"] == job["id"],
        }

    def same_site(self, request: Request) -> bool:
        origin = request.headers.get("origin")
        if origin is not None:
            return origin in self.allowed_origins
        referer = request.headers.get("referer")
        if referer is not None:
            return any(referer == o or referer.startswith(o + "/") for o in self.allowed_origins)
        return True

    # --- pages ----------------------------------------------------------------------------------

    def home(self, request: Request) -> Response:
        return self.render(request, "home.html", {"books": sb.list_books(self.paths)})

    def book_page(self, request: Request) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        busy = self.busy_reason()
        video_result = None if book.error else sb.video_check(self.paths, book)
        status = self.status_of(book, video_result=video_result)
        rows = sb.page_animation(self.paths, book)
        steps = self.flow_steps(book, status=status, rows=rows)
        stages = []
        for stage in sb.STAGES:
            stages.append(
                {
                    "stage": stage,
                    "button": STAGE_BUTTONS[stage],
                    "blocked": busy or self.gate(book, stage),
                }
            )
        missing = status["pictures"]["missing"]
        build_gate = (
            f"the book data has a problem: {book.error}"
            if book.error
            else (f"paint the missing pictures first: {', '.join(missing)}" if missing else None)
        )
        context = {
            "book": book,
            "steps": steps,
            "status": status,
            "stages": stages,
            "rows": rows,
            "has_script": sb.script_path(self.paths, book).exists(),
            "job": self.last_job(book),
            "blueprint": sb.blueprint_status(self.paths, book),
            "characters": sb.character_sheet(self.paths, book),
            "voice_studio": sb.character_voices_view(self.paths, book),
            "voice_saved": request.query_params.get("voices") == "saved",
            "voice_busy": busy,
            "paint": status["pictures"],
            "paint_button": STAGE_BUTTONS[sb.PAINT_STAGE],
            "paint_blocked": busy or self.gate(book, sb.PAINT_STAGE),
            "cover_sides": sb.book_cover_sides(book),
            "editions": status["editions"],
            "build_button": STAGE_BUTTONS[sb.BUILD_STAGE],
            "build_blocked": busy or build_gate,
            "autopilot": self.autopilot_panel(book, status, busy),
            "youtube": self.youtube_panel(book, busy, video_result=video_result),
            "facebook": self.facebook_panel(book, busy),
        }
        last, own = context["job"], context["autopilot"]["job"]
        if last and own and last["id"] == own["id"]:
            context["autopilot"]["job"] = None  # shown once, as the last run (one #log)
        context["animation"] = sb.animation_summary(rows)
        context["animation_attention"] = sb.animation_attention(rows)
        return self.render(request, "book.html", context)

    def voices_page(self, request: Request) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        busy = self.busy_reason()
        video_result = None if book.error else sb.video_check(self.paths, book)
        status = self.status_of(book, video_result=video_result)
        steps = self.flow_steps(book, status=status)
        context = {
            "book": book,
            "steps": steps,
            "status": status,
            "voice_studio": sb.character_voices_view(self.paths, book),
            "voice_saved": request.query_params.get("voices") == "saved",
            "voice_busy": busy,
            "editions": status["editions"],
            "job": self.last_job(book),
        }
        return self.render(request, "voices.html", context)

    async def save_character_voices(self, request: Request) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        form = await request.form()

        def _commit() -> tuple[int, list[str]]:
            with self.write_lock:
                busy = self.busy_reason()
                if busy:
                    return 409, [busy]
                count_raw = str(form.get("voice_count", "0")).strip()
                try:
                    count = max(0, min(50, int(count_raw)))
                except ValueError:
                    return 400, ["invalid character count"]
                updates: dict[str, dict] = {}
                for idx in range(count):
                    name = str(form.get(f"char_name_{idx}", "")).strip()
                    if not name:
                        continue
                    updates[name] = {
                        "actor_key": str(form.get(f"actor_key_{idx}", "")).strip(),
                        "voice": str(form.get(f"voice_{idx}", "")).strip(),
                        "speed": form.get(f"speed_{idx}", "0.94"),
                        "pitch_semitones": form.get(f"pitch_{idx}", "0.0"),
                        "sentence_pause": form.get(f"sentence_pause_{idx}", "0.35"),
                        "clause_pause": form.get(f"clause_pause_{idx}", "0.15"),
                        "effects": [str(v) for v in form.getlist(f"effects_{idx}")],
                    }
                if not updates:
                    return 400, ["no character voice settings submitted"]
                errs = sb.save_character_voices(self.paths, book, updates)
                if errs:
                    return 400, errs
                return 200, []

        code, errors = await run_in_threadpool(_commit)
        if code != 200:
            return self.message(
                request, "Could not save voice settings", errors, code, f"/books/{book.slug}/voices"
            )
        return RedirectResponse(f"/books/{book.slug}/voices?voices=saved", status_code=303)

    async def preview_character_voice(self, request: Request) -> Response:
        """Synthesize a quick WAV audition clip for a character's voice settings."""
        book = self.book_or_none(request)
        if book is None:
            return JSONResponse({"error": "Book not found."}, status_code=404)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "Request body must be JSON."}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "Request body must be a JSON object."}, status_code=400)

        def _synth() -> tuple[int, bytes | str]:
            import soundfile as sf

            from video_pipeline.tts import (
                KokoroVoice,
                PitchShiftError,
                VoiceUnavailable,
                pitch_shift,
            )
            from video_pipeline.voice_fx import apply_voice_effects, normalize_effects

            try:
                vcfg = sv.load_voice_config(Path(self.paths.root) / "config" / "voices.json")
            except ConfigError as exc:
                return 500, str(exc)

            voice = str(body.get("voice") or "").strip()
            if voice not in vcfg.supported_voices:
                return 400, f"Unsupported voice: {voice!r}"
            try:
                fx_chain = normalize_effects(body.get("effects"))
            except ValueError as exc:
                return 400, str(exc)
            text = " ".join(str(body.get("text") or "").split()).strip()
            if not text:
                text = "Hello! This is how my character voice will sound in the story."
            text = text[:260]
            try:
                speed = max(0.70, min(1.35, float(body.get("speed", 0.94))))
                pitch = max(-3.0, min(3.0, float(body.get("pitch_semitones", 0.0))))
                sent_p = max(0.10, min(0.80, float(body.get("sentence_pause", 0.35))))
                clause_p = max(0.05, min(0.45, float(body.get("clause_pause", 0.15))))
            except (TypeError, ValueError):
                return 400, "Speed, pitch, and pauses must be numbers."

            with self._preview_voice_lock:
                if self._preview_voice is None:
                    factory = self.preview_voice_factory or (
                        lambda: KokoroVoice(vcfg.model, vcfg.raw.get("voice_blends", {}))
                    )
                    try:
                        self._preview_voice = factory()
                    except VoiceUnavailable as exc:
                        return 503, str(exc)
                engine = self._preview_voice
                try:
                    audio = engine.synthesize(
                        text,
                        voice,
                        vcfg.seed,
                        speed=speed,
                        sentence_pause=sent_p,
                        clause_pause=clause_p,
                    )
                    if pitch != 0.0:
                        audio = pitch_shift(audio, engine.sample_rate, pitch)
                    if fx_chain:
                        audio = apply_voice_effects(audio, engine.sample_rate, fx_chain)
                except (VoiceUnavailable, PitchShiftError, RuntimeError) as exc:
                    return 500, str(exc)

            buf = io.BytesIO()
            sf.write(buf, audio, engine.sample_rate, format="WAV", subtype="PCM_16")
            return 200, buf.getvalue()

        status_code, payload = await run_in_threadpool(_synth)
        if status_code != 200:
            return JSONResponse({"error": str(payload)}, status_code=status_code)
        return Response(
            content=payload,
            media_type="audio/wav",
            headers={"Cache-Control": "no-store"},
        )

    def book_youtube_page(self, request: Request) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        video_result = None if book.error else sb.video_check(self.paths, book)
        status = self.status_of(book, video_result=video_result)
        steps = self.flow_steps(book, status=status)
        busy = self.busy_reason()
        context = {
            "book": book,
            "steps": steps,
            "status": status,
            "video_done": status["video"]["state"] == "done",
            "youtube": self.youtube_panel(book, busy, video_result=video_result),
            "editions": status["editions"],
            "job": self.last_job(book),
        }
        return self.render(request, "book_youtube.html", context)

    def book_facebook_page(self, request: Request) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        video_result = None if book.error else sb.video_check(self.paths, book)
        status = self.status_of(book, video_result=video_result)
        steps = self.flow_steps(book, status=status)
        busy = self.busy_reason()
        context = {
            "book": book,
            "steps": steps,
            "status": status,
            "video_done": status["video"]["state"] == "done",
            "facebook": self.facebook_panel(book, busy),
            "editions": status["editions"],
            "job": self.last_job(book),
        }
        return self.render(request, "book_facebook.html", context)

    def book_editions_page(self, request: Request) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        video_result = None if book.error else sb.video_check(self.paths, book)
        status = self.status_of(book, video_result=video_result)
        steps = self.flow_steps(book, status=status)
        busy = self.busy_reason()
        missing = status["pictures"]["missing"]
        build_gate = (
            f"the book data has a problem: {book.error}"
            if book.error
            else (f"paint the missing pictures first: {', '.join(missing)}" if missing else None)
        )
        context = {
            "book": book,
            "steps": steps,
            "status": status,
            "video_done": status["video"]["state"] == "done",
            "editions": status["editions"],
            "build_button": STAGE_BUTTONS[sb.BUILD_STAGE],
            "build_blocked": busy or build_gate,
            "job": self.last_job(book),
        }
        return self.render(request, "book_editions.html", context)

    def autopilot_panel(self, book: sb.Book, status: dict, busy: str | None) -> dict:
        """The book page's Autopilot panel (spec 021): the last run, its job's log (looked up by
        job id: a run started from a draft is recorded under the draft id) and the button."""
        run = self.autopilot_of(book)
        record = self.runner.record(run.get("job_id")) if run and run.get("job_id") else None
        stage = (run or {}).get("stage")
        label = sb.STAGE_LABELS.get(stage, stage) if stage else None
        if stage in ("review", "approve", "story", "create"):
            label = {"review": "automatic review mark", "approve": "automatic audio approval",
                     "story": "blueprint design and story writing",
                     "create": "book creation"}[stage]  # fmt: skip
        return {
            "run": run,
            "stage_label": label,
            "job": self.job_view(record) if record else None,
            "blocked": busy or self.gate(book, sb.AUTOPILOT_STAGE),
            "resume": bool(run) and run.get("state") in ("failed", "stopped", "interrupted"),
            "video": status["video"]["state"] == "done",
        }

    async def run_stage(self, request: Request) -> Response:
        form = await request.form()
        return await run_in_threadpool(self._run_stage, request, form)

    def _run_stage(self, request: Request, form) -> Response:
        book = self.book_or_none(request)
        stage = request.path_params["stage"]
        runnable = (
            *sb.STAGES, *sb.ANIMATION_STAGES, sb.PAINT_STAGE, sb.BUILD_STAGE, sb.AUTOPILOT_STAGE,
            *sb.YOUTUBE_STAGES, *sb.FACEBOOK_STAGES,
        )  # fmt: skip
        if book is None or stage not in runnable:
            return self.not_found(request)
        back = f"/books/{book.slug}"
        if stage in sb.ANIMATION_STAGES:
            back += "/animation"
        if stage == sb.BUILD_STAGE:
            back += "/editions"
        if stage in sb.YOUTUBE_STAGES:
            back += "/youtube"
        if stage in sb.FACEBOOK_STAGES:
            back += "/facebook"
        with self.write_lock:
            refused = self._start_stage(book, stage, form)
        if refused is not None:
            title, lines = refused
            return self.message(request, title, lines, 409, back)
        return RedirectResponse(back, status_code=303)

    def _start_stage(
        self, book: sb.Book, stage: str, form, page: int | None = None, cover: str | None = None
    ) -> tuple[str, list[str]] | None:
        """Check and start `stage` (for story `page`, a preview or a repaint; for a `cover`, a
        repaint) (call under `write_lock`); the refusal's title and lines, or None when it
        started."""
        if busy := self.busy_reason():
            return "Busy", [f"Refused: {busy}."]
        if reason := self.gate(book, stage, page):
            return f"Cannot start {sb.STAGE_LABELS[stage]}", [reason]
        if stage == sb.REPAINT_STAGE and form.get("confirm") != "1":
            what = f"the {cover} cover" if cover else f"page {page}"
            lines = [f"Repainting replaces {what} (one picture of ChatGPT image quota); confirm."]
            return "Confirm repainting this picture", lines
        force = form.get("force") == "1"
        if stage == sb.CLEANUP_STAGE:  # spec 026 AC-2.2: an existing .bak would be overwritten
            force = cleanup.bak_path(self.page_picture_file(book, page)).exists()
            if force and form.get("confirm") != "1":
                lines = [
                    f"Page {page} already has a backup picture (a repaint or an earlier cleanup).",
                    "The existing .bak would be overwritten; confirm to clean.",
                ]
                return "Confirm cleaning this picture", lines
        if stage == sb.PAINT_STAGE and force and form.get("confirm") != "1":
            lines = ["Repainting replaces every picture (ChatGPT image quota); confirm to repaint."]
            return "Confirm repainting every picture", lines
        if stage == "script" and sb.script_path(self.paths, book).exists():
            if form.get("confirm") != "1":
                lines = [
                    "An episode script already exists and may have been edited by hand.",
                    "Regenerating overwrites it; confirm to regenerate.",
                ]
                return "Confirm regenerating the script", lines
            force = True
        if stage == sb.YOUTUBE_TEXT_STAGE:
            force = yt.YouTubePaths(sb.folder_of(self.paths, book)).text.is_file()
            if force and form.get("confirm") != "1":
                lines = [
                    "This book already has YouTube text, perhaps edited by hand.",
                    "Writing it again keeps the old file as a backup; confirm to rewrite.",
                ]
                return "Confirm rewriting the YouTube text", lines
        if stage == sb.YOUTUBE_UPLOAD_STAGE:
            if form.get("confirm") != "1":
                lines = [
                    "Uploading sends this book's video to the connected channel as a new "
                    "Private video, made for kids; confirm to upload."
                ]
                return "Confirm the upload", lines
            force = False
        if stage == sb.FACEBOOK_TEXT_STAGE:
            force = fb.FacebookPaths(sb.folder_of(self.paths, book)).text.is_file()
            if force and form.get("confirm") != "1":
                lines = [
                    "This book already has Facebook text, perhaps edited by hand.",
                    "Writing it again keeps the old file as a backup; confirm to rewrite.",
                ]
                return "Confirm rewriting the Facebook text", lines
        if stage == sb.FACEBOOK_PUBLISH_STAGE:
            if form.get("confirm") != "1":
                lines = [
                    "Publishing posts the selected pictures and YouTube link live on the "
                    "connected Facebook Page; confirm to publish."
                ]
                return "Confirm publishing to Facebook", lines
            force = False
        extra = {"cover": cover} if cover is not None else {}
        cmd = self.command_for(stage, book, self.paths, force=force, page=page, **extra)
        try:
            self.runner.start(book.slug, stage, cmd, page=page)
        except Busy:
            return "Busy", [f"Refused: {self.busy_reason()}."]
        return None

    def stop_job(self, request: Request) -> Response:
        job = self.runner.current()
        self.runner.stop()
        target = "/"
        if job and job["stage"] == sb.AUTOPILOT_STAGE:  # spec 021 AC-1.3
            return RedirectResponse(self._stopped_autopilot(job), status_code=303)
        if job:
            is_draft = job["stage"] in ("book", "blueprint") or (
                job["stage"] == "redesign" and self.drafts.get(job["book"])
            )
            if job["stage"] in ("book", "blueprint"):
                with self.write_lock:  # a stopped run must not stay "designing" or "writing"
                    draft = self.drafts.get(job["book"])
                    if draft and draft["state"] in ("designing", "writing"):
                        self.drafts.update(draft["id"], state="interrupted")
            if is_draft:
                target = f"/drafts/{job['book']}"
            elif job.get("page") is not None:
                target = f"/books/{job['book']}/animation/{job['page']}"
            else:
                target = f"/books/{job['book']}"
        return RedirectResponse(target, status_code=303)

    def _stopped_autopilot(self, job: dict) -> str:
        """Record a stopped autopilot job's run as `stopped` (if the CLI could not) and its draft,
        if it was still being written, as `interrupted`; the page to go back to."""
        with self.write_lock:
            run = sb.stop_autopilot_run(self.paths, job["id"])
            draft = self.drafts.get(job["book"])
            if draft and draft["state"] in ("designing", "writing"):
                self.drafts.update(draft["id"], state="interrupted")
        slug = (run or {}).get("book")
        if slug and sb.get_book(self.paths, slug):
            return f"/books/{slug}"
        if draft:
            return f"/drafts/{draft['id']}"
        return f"/books/{job['book']}" if sb.get_book(self.paths, job["book"]) else "/"

    # --- YouTube (spec 024) ---------------------------------------------------------------------

    def youtube_panel(
        self,
        book: sb.Book,
        busy: str | None,
        *,
        video_result: tuple[str, str] | None = None,
    ) -> dict:
        """`books.youtube_panel` with the latest upload job's log (for the percentage), whether
        a YouTube job runs for this book, and the busy reason folded into both buttons."""
        job = self.runner.latest(book.slug, sb.YOUTUBE_UPLOAD_STAGE)
        log = None
        if job is not None:
            with contextlib.suppress(UnknownJob):
                log = self.runner.log(job["id"], 0)[0]
        panel = sb.youtube_panel(self.paths, book, upload_log=log, video_result=video_result)
        panel["uploading"] = job is not None and job.get("state") == "running"
        panel["job_running"] = self.youtube_job_running(book)
        panel["write_blocked"] = busy or panel["write_disabled"]
        panel["upload_blocked"] = busy or panel["upload_disabled"]
        return panel

    def youtube_job_running(self, book: sb.Book) -> bool:
        job = self.runner.current()
        return bool(job) and job["book"] == book.slug and job["stage"] in sb.YOUTUBE_STAGES

    def youtube_settings(self) -> yt.YouTubeSettings:
        return yt.load_settings(self.paths.config_dir)

    async def youtube_page(self, request: Request) -> Response:
        connection = sb.youtube_connection()
        if connection["state"] == "connected":
            connection.update(await run_in_threadpool(self.youtube_credentials_state))
        notice = YOUTUBE_NOTICES.get(request.query_params.get("msg", ""))
        context = {"nav": "youtube", "connection": connection, "notice": notice}
        return self.render(request, "youtube.html", context)

    def library_settings_context(self, attempted: str | None = None) -> dict:
        res = resolve_books_location(self.paths.root, self.paths.custom_books_dir)
        cfg_file = settings_file()
        saved_raw = str(read_settings(cfg_file).get("books_dir") or "").strip()
        override_note = None
        if res.source in ("cli", "env", "dotenv"):
            override_note = (
                f"Active library is currently overridden by {res.detail}. "
                "Saving updates settings.json for future sessions without that override."
            )
        books = sb.list_books(self.paths)
        return {
            "books_dir": self.paths.books_dir,
            "drafts_dir": self.drafts.drafts_dir,
            "studio_dir": self.paths.studio_dir,
            "exists": self.paths.books_dir.is_dir(),
            "book_count": sum(1 for b in books if b.error is None),
            "source": res.source,
            "source_label": SOURCE_LABELS.get(res.source, res.source),
            "detail": res.detail,
            "settings_file": cfg_file,
            "saved_books_dir": attempted if attempted is not None else saved_raw,
            "default_books_dir": default_books_dir(),
            "override_note": override_note,
        }

    def _facebook_pending_choices(self) -> list[dict]:
        with self.write_lock:
            pending_pages = self.facebook_pending_pages
            if pending_pages is None:
                return []
            try:
                timeout_s = self.facebook_settings().consent_timeout_s
            except ConfigError:
                timeout_s = 300
            if time.time() - pending_pages.started <= timeout_s:
                return [{"id": c.id, "name": c.name} for c in pending_pages.choices]
            self.facebook_pending_pages = None
            return []

    def _settings_context(
        self,
        *,
        attempted: str | None = None,
        notice: str | None = None,
        error: str | None = None,
        yt_conn: dict | None = None,
        fb_conn: dict | None = None,
        active_tab: str = "library",
        is_modal: bool = False,
    ) -> dict:
        return {
            "nav": "settings",
            "library": self.library_settings_context(attempted=attempted),
            "youtube": yt_conn if yt_conn is not None else sb.youtube_connection(),
            "facebook": fb_conn if fb_conn is not None else sb.facebook_connection(),
            "facebook_choices": self._facebook_pending_choices(),
            "notice": notice,
            "error": error,
            "busy": self.busy_reason(),
            "active_tab": active_tab if active_tab in ("library", "channels") else "library",
            "is_modal": is_modal,
        }

    async def settings_page(self, request: Request) -> Response:
        yt_conn = sb.youtube_connection()
        if yt_conn["state"] == "connected":
            yt_conn.update(await run_in_threadpool(self.youtube_credentials_state))
        fb_conn = sb.facebook_connection()
        if fb_conn["state"] == "connected":
            fb_conn.update(await run_in_threadpool(self.facebook_credentials_state))
        msg = request.query_params.get("msg", "")
        notice = (
            SETTINGS_NOTICES.get(msg)
            or YOUTUBE_NOTICES.get(msg)
            or FACEBOOK_NOTICES.get(msg)
        )
        tab = request.query_params.get("tab", "library")
        is_modal = request.query_params.get("modal") == "1"
        context = self._settings_context(
            notice=notice,
            yt_conn=yt_conn,
            fb_conn=fb_conn,
            active_tab=tab,
            is_modal=is_modal,
        )
        template = "_settings_content.html" if is_modal else "settings.html"
        return self.render(request, template, context)

    async def save_books_dir(self, request: Request) -> Response:
        form = await request.form()
        raw = form.get("books_dir")
        return await run_in_threadpool(
            self._save_books_dir, request, raw.strip() if isinstance(raw, str) else ""
        )

    def _settings_error(
        self, request: Request, error: str, attempted: str, status: int
    ) -> Response:
        context = self._settings_context(attempted=attempted, error=error)
        return self.render(request, "settings.html", context, status)

    def _save_books_dir(self, request: Request, raw: str) -> Response:
        error: tuple[str, int] | None = None
        msg = "saved"
        with self.write_lock:
            if busy := self.busy_reason():
                error = (f"Refused: {busy}.", 409)
            elif raw:
                candidate = Path(raw).expanduser()
                if not candidate.is_absolute():
                    error = ("Enter an absolute folder path (or ~ for your home folder).", 422)
                elif candidate.exists() and not candidate.is_dir():
                    error = (f"{candidate} is a file, not a folder.", 422)
                else:
                    resolved = normalize_books_dir(candidate)
                    try:
                        resolved.mkdir(parents=True, exist_ok=True)
                        save_settings({"books_dir": str(resolved)})
                    except OSError as exc:
                        error = (f"Could not save or create {resolved}: {exc}", 422)
            else:
                msg = "reset"
                try:
                    save_settings({"books_dir": None})
                except OSError as exc:
                    error = (f"Could not update settings: {exc}", 422)

            if error is None and self.paths.custom_books_dir is None:
                new_paths = sb.StudioPaths(self.paths.root, None)
                if new_paths.studio_dir != self.paths.studio_dir:
                    try:
                        new_runner = JobRunner(new_paths.studio_dir, cwd=PROJECT_ROOT)
                    except StudioLocked:
                        error = (
                            "Saved to settings.json, but another studio is already running on that library.",
                            409,
                        )
                    else:
                        old_runner = self.runner
                        self.runner = new_runner
                        old_runner.close()
                if error is None:
                    self.paths = new_paths
                    self.drafts = DraftStore(new_paths.root, None)
                    with self.masks_lock:
                        self.masks.clear()
                    self.thumbs.clear()
        if error is not None:
            return self._settings_error(request, error[0], raw, error[1])
        return RedirectResponse(f"/settings?msg={msg}", status_code=303)

    def youtube_credentials_state(self) -> dict:
        """Ask the stored connection whether Google still accepts it (AC-1.6). Contacts Google
        only when the access token has expired and must be refreshed. Only our own messages
        reach the page, never token text."""
        load = self.youtube_load_credentials or yapi.load_credentials
        try:
            load(yapi.secrets_dir(), self.youtube_settings())
        except yapi.ReconnectNeeded as exc:
            return {"state": "reconnect_needed", "reconnect_reason": str(exc)}
        except yapi.YouTubeError as exc:
            return {"check_note": str(exc)}
        return {}

    def youtube_connect(self, request: Request) -> Response:
        folder = yapi.secrets_dir()
        host = "localhost" if request.url.hostname == "localhost" else HOST
        redirect = f"{self.scheme}://{host}:{self.port}/youtube/callback"
        try:
            scopes = self.youtube_settings().scopes
            pending = yapi.begin_consent(folder, redirect, scopes, time.time())
        except (yt.YouTubeError, ConfigError) as exc:
            return self.message(request, "Cannot connect", [str(exc)], 409, "/youtube")
        with self.write_lock:
            self.youtube_pending = pending  # a newer consent replaces an older one
        return RedirectResponse(pending.auth_url, status_code=303)

    def youtube_callback(self, request: Request) -> Response:
        with self.write_lock:
            pending, self.youtube_pending = self.youtube_pending, None
        if pending is None:
            lines = ["No connection was started from this studio; press Connect channel."]
            return self.message(request, "Not connected", lines, 400, "/youtube")
        query = {k: request.query_params[k] for k in ("state", "code", "error")
                 if k in request.query_params}  # fmt: skip
        if "error" in query and not _OAUTH_ERROR.match(query["error"]):
            query["error"] = "an unknown error"  # Google's codes only; never echo other text
        try:
            yapi.finish_consent(
                yapi.secrets_dir(),
                pending,
                query,
                time.time(),
                self.youtube_settings(),
                flow_factory=self.youtube_flow_factory,
                client_factory=self.youtube_client_factory,
            )
        except (yt.YouTubeError, ConfigError) as exc:
            return self.message(request, "Not connected", [str(exc)], 400, "/youtube")
        return RedirectResponse("/youtube?msg=connected", status_code=303)

    async def youtube_disconnect(self, request: Request) -> Response:
        form = await request.form()
        if form.get("confirm") != "1":
            lines = ["Disconnecting forgets the channel's stored access; confirm to disconnect."]
            return self.message(request, "Confirm disconnecting", lines, 409, "/youtube")
        await run_in_threadpool(yapi.disconnect, yapi.secrets_dir(), self.youtube_revoke)
        return RedirectResponse("/youtube?msg=disconnected", status_code=303)

    async def save_youtube_text(self, request: Request) -> Response:
        form = await request.form()
        return await run_in_threadpool(self._save_youtube_text, request, form)

    def _save_youtube_text(self, request: Request, form) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        back = f"/books/{book.slug}/youtube"
        with self.write_lock:
            if self.youtube_job_running(book):
                lines = ["A YouTube job is running for this book; wait for it or stop it."]
                return self.message(request, "YouTube text not saved", lines, 409, back)
            try:
                problems = sb.save_youtube_text(
                    self.paths,
                    book,
                    str(form.get("title", "")),
                    str(form.get("description", "")),
                    str(form.get("tags", "")),
                    datetime.now(UTC),
                )
            except (yt.YouTubeError, ConfigError, BookError) as exc:
                problems = [str(exc)]
        if problems:
            return self.message(request, "YouTube text not saved", problems, 409, back)
        return RedirectResponse(back, status_code=303)

    def youtube_check(self, request: Request) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        back = f"/books/{book.slug}/youtube"
        folder = yapi.secrets_dir()
        try:
            if yapi.connected_channel(folder) is None:
                raise yapi.ReconnectNeeded("Connect a channel on the YouTube page first")
            credentials = yapi.load_credentials(folder, self.youtube_settings())
            factory = self.youtube_client_factory or yapi.GoogleYouTube
            yt.check_book(sb.folder_of(self.paths, book), factory(credentials))
        except yapi.ReconnectNeeded as exc:
            return self.message(request, "Reconnect needed", [str(exc)], 409, "/youtube")
        except (yt.YouTubeError, ConfigError) as exc:
            return self.message(request, "Cannot check on YouTube", [str(exc)], 409, back)
        except Exception as exc:  # a network or Google error: its type only, never its text
            lines = [f"YouTube could not be asked ({type(exc).__name__}); try again later."]
            return self.message(request, "Cannot check on YouTube", lines, 502, back)
        return RedirectResponse(back, status_code=303)

    # --- Facebook (spec 031) --------------------------------------------------------------------

    def facebook_panel(self, book: sb.Book, busy: str | None) -> dict:
        job = self.runner.latest(book.slug, sb.FACEBOOK_PUBLISH_STAGE)
        log = None
        if job is not None:
            with contextlib.suppress(UnknownJob):
                log = self.runner.log(job["id"], 0)[0]
        panel = sb.facebook_panel(self.paths, book, publish_log=log)
        panel["publishing"] = job is not None and job.get("state") == "running"
        panel["job_running"] = self.facebook_job_running(book)
        panel["write_blocked"] = busy or panel["write_disabled"]
        panel["publish_blocked"] = busy or panel["publish_disabled"]
        return panel

    def facebook_job_running(self, book: sb.Book) -> bool:
        job = self.runner.current()
        return bool(job) and job["book"] == book.slug and job["stage"] in sb.FACEBOOK_STAGES

    def facebook_settings(self) -> fb.FacebookSettings:
        return fb.load_settings(self.paths.config_dir)

    def facebook_credentials_state(self) -> dict:
        """Ask the stored Facebook Page connection whether Meta still accepts it."""
        verify = self.facebook_verify_connection or fapi.verify_connection
        try:
            verify(fapi.secrets_dir(), self.facebook_settings(), self.facebook_client_factory)
        except fapi.ReconnectNeeded as exc:
            return {"state": "reconnect_needed", "reconnect_reason": str(exc)}
        except fb.FacebookError as exc:
            return {"check_note": str(exc)}
        return {}

    async def facebook_page(self, request: Request) -> Response:
        connection = sb.facebook_connection()
        if connection["state"] == "connected":
            connection.update(await run_in_threadpool(self.facebook_credentials_state))
        choices = []
        with self.write_lock:
            pending_pages = self.facebook_pending_pages
            if pending_pages is not None:
                try:
                    timeout_s = self.facebook_settings().consent_timeout_s
                except ConfigError:
                    timeout_s = 300
                if time.time() - pending_pages.started <= timeout_s:
                    choices = [{"id": c.id, "name": c.name} for c in pending_pages.choices]
                else:
                    self.facebook_pending_pages = None
        notice = FACEBOOK_NOTICES.get(request.query_params.get("msg", ""))
        context = {
            "nav": "facebook",
            "connection": connection,
            "choices": choices,
            "notice": notice,
        }
        return self.render(request, "facebook.html", context)

    def facebook_connect(self, request: Request) -> Response:
        folder = fapi.secrets_dir()
        host = "localhost" if request.url.hostname == "localhost" else HOST
        redirect = f"{self.scheme}://{host}:{self.port}/facebook/callback"
        try:
            settings = self.facebook_settings()
            pending = fapi.begin_consent(folder, redirect, settings.scopes, settings, time.time())
        except (fb.FacebookError, ConfigError) as exc:
            return self.message(request, "Cannot connect", [str(exc)], 409, "/facebook")
        with self.write_lock:
            self.facebook_pending = pending
            self.facebook_pending_pages = None
        return RedirectResponse(pending.auth_url, status_code=303)

    def facebook_callback(self, request: Request) -> Response:
        with self.write_lock:
            pending, self.facebook_pending = self.facebook_pending, None
        if pending is None:
            lines = ["No connection was started from this studio; press Connect page."]
            return self.message(request, "Not connected", lines, 400, "/facebook")
        query = {
            k: request.query_params[k]
            for k in ("state", "code", "error")
            if k in request.query_params
        }
        if "error" in query and not _OAUTH_ERROR.match(query["error"]):
            query["error"] = "access_denied"
        try:
            outcome = fapi.finish_consent(
                fapi.secrets_dir(),
                pending,
                query,
                time.time(),
                self.facebook_settings(),
                oauth=self.facebook_oauth,
            )
        except (fb.FacebookError, ConfigError) as exc:
            return self.message(request, "Not connected", [str(exc)], 400, "/facebook")
        if isinstance(outcome, fapi.PendingPages):
            with self.write_lock:
                self.facebook_pending_pages = outcome
            return RedirectResponse("/facebook?msg=choose_page", status_code=303)
        with self.write_lock:
            self.facebook_pending_pages = None
        return RedirectResponse("/facebook?msg=connected", status_code=303)

    async def facebook_select_page(self, request: Request) -> Response:
        form = await request.form()
        page_id = str(form.get("page_id") or "").strip()
        return await run_in_threadpool(self._facebook_select_page, request, page_id)

    def _facebook_select_page(self, request: Request, page_id: str) -> Response:
        with self.write_lock:
            pending_pages = self.facebook_pending_pages
            if pending_pages is None:
                lines = ["No pending Facebook Page list; press Connect page first."]
                return self.message(request, "Not connected", lines, 400, "/facebook")
            try:
                fapi.choose_pending_page(
                    fapi.secrets_dir(),
                    pending_pages,
                    page_id,
                    time.time(),
                    self.facebook_settings(),
                )
            except (fb.FacebookError, ConfigError) as exc:
                return self.message(request, "Not connected", [str(exc)], 400, "/facebook")
            self.facebook_pending_pages = None
        return RedirectResponse("/facebook?msg=connected", status_code=303)

    async def facebook_disconnect(self, request: Request) -> Response:
        form = await request.form()
        if form.get("confirm") != "1":
            lines = ["Disconnecting forgets the Page's stored access; confirm to disconnect."]
            return self.message(request, "Confirm disconnecting", lines, 409, "/facebook")
        with self.write_lock:
            self.facebook_pending_pages = None
        try:
            graph_version = self.facebook_settings().graph_version
        except ConfigError:
            graph_version = "v21.0"
        await run_in_threadpool(
            fapi.disconnect,
            fapi.secrets_dir(),
            self.facebook_revoke,
            graph_version=graph_version,
        )
        return RedirectResponse("/facebook?msg=disconnected", status_code=303)

    async def save_facebook_text(self, request: Request) -> Response:
        form = await request.form()
        return await run_in_threadpool(self._save_facebook_text, request, form)

    def _save_facebook_text(self, request: Request, form) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        back = f"/books/{book.slug}/facebook"
        raw_pages = form.getlist("pages")
        pages: list[int] = []
        bad_page = False
        for item in raw_pages:
            for part in str(item).split(","):
                part = part.strip()
                if not part:
                    continue
                try:
                    pages.append(int(part))
                except ValueError:
                    bad_page = True
        with self.write_lock:
            if self.facebook_job_running(book):
                lines = ["A Facebook job is running for this book; wait for it or stop it."]
                return self.message(request, "Facebook text not saved", lines, 409, back)
            if bad_page:
                return self.message(
                    request,
                    "Facebook text not saved",
                    ["pages: must be valid story page numbers"],
                    409,
                    back,
                )
            try:
                problems = sb.save_facebook_text(
                    self.paths,
                    book,
                    str(form.get("message", "")),
                    str(form.get("hashtags", "")),
                    pages,
                    datetime.now(UTC),
                )
            except (fb.FacebookError, yt.YouTubeError, ConfigError, BookError) as exc:
                problems = [str(exc)]
        if problems:
            return self.message(request, "Facebook text not saved", problems, 409, back)
        return RedirectResponse(back, status_code=303)

    def facebook_check(self, request: Request) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        back = f"/books/{book.slug}/facebook"
        folder = fapi.secrets_dir()
        try:
            if fapi.connected_page(folder) is None:
                raise fapi.ReconnectNeeded("Connect a Page on the Facebook page first")
            settings = self.facebook_settings()
            credentials = fapi.load_credentials(folder)
            factory = self.facebook_client_factory or (
                lambda creds, cfg: fapi.GraphFacebook(creds, cfg.graph_version)
            )
            fb.check_book(sb.folder_of(self.paths, book), factory(credentials, settings))
        except fapi.ReconnectNeeded as exc:
            return self.message(request, "Reconnect needed", [str(exc)], 409, "/facebook")
        except (fb.FacebookError, ConfigError) as exc:
            return self.message(request, "Cannot check on Facebook", [str(exc)], 409, back)
        except Exception as exc:
            lines = [f"Facebook could not be asked ({type(exc).__name__}); try again later."]
            return self.message(request, "Cannot check on Facebook", lines, 502, back)
        return RedirectResponse(back, status_code=303)

    def facebook_card_jpeg(self, book: sb.Book, name: str) -> bytes | None:
        """Render a 640 px square preview JPEG of the Facebook cover or story page card."""
        m = _FB_CARD_NAME.match(name)
        if not m or book.error:
            return None
        folder = sb.folder_of(self.paths, book)
        try:
            book_data = load_book(book.book_path)
            pages = [int(m.group(1))] if m.group(1) else []
            sha = fb.pictures_sha256(folder, book_data, pages)
        except (BookError, OSError):
            return None
        key = (book.slug, name, sha)
        with self.masks_lock:
            if (cached := self.facebook_cards.get(key)) is not None:
                return cached
        try:
            if m.group(1) is None:
                img = fb.render_cover_image(folder, book_data, THUMB_WIDTH, self.paths.root)
            else:
                img = fb.render_story_page_image(
                    folder, book_data, int(m.group(1)), THUMB_WIDTH, self.paths.root
                )
        except (fb.FacebookError, Exception):
            return None
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85, optimize=True)
        data = buf.getvalue()
        with self.masks_lock:
            if len(self.facebook_cards) >= MASK_CACHE_SIZE:
                self.facebook_cards.pop(next(iter(self.facebook_cards)))
            self.facebook_cards[key] = data
        return data

    # --- uploads --------------------------------------------------------------------------------

    # --- add a book from an idea (spec 006) ----------------------------------------------------

    def add_book_context(self, problems=None, text: str = "", **extra) -> dict:
        settings = self.drafts.settings()
        candidate = self.drafts.latest_run("candidate")
        if not text and candidate:
            text = candidate.get("request") or ""  # keep the typed idea for "Improve again"
        return {
            "ideas": self.drafts.latest_run("ideas"),
            "candidate": candidate,
            "drafts": self.drafts.list(),
            "problems": problems or [],
            "text": text,
            "settings": settings,
            "author": self.drafts.default_author(),
            **extra,
        }

    def new_book(self, request: Request) -> Response:
        return self.render(request, "add_book.html", self.add_book_context())

    def refuse_upload(self, request: Request) -> Response:
        """The JSON upload is gone (spec 006 AC-4.2): nothing is saved."""
        return self.message(
            request,
            "Upload no longer used",
            ["Books are added from an idea now: use Suggest ideas or Improve idea on this page."],
            410,
            "/books/new",
        )

    def _start_story(self, stage: str, subject: str, job_book: str):
        """Start a story run under the write lock; the refusal's reason or None when started."""
        if reason := self.busy_reason():
            return reason
        try:
            self.runner.start(job_book, stage, self.command_for(stage, subject, self.paths))
        except Busy:
            return self.busy_reason() or "another job is running"
        return None

    async def start_ideas(self, request: Request) -> Response:
        with self.write_lock:
            run = self.drafts.new_run("ideas")
            reason = self._start_story("ideas", run, "_ideas")
            if reason:
                self.drafts.update_run(run, state="failed", problems=[f"Refused: {reason}."])
        if reason:
            return self.render(
                request, "add_book.html", self.add_book_context([f"Refused: {reason}."])
            )
        return RedirectResponse("/books/new", status_code=303)

    async def start_improve(self, request: Request) -> Response:
        form = await request.form()
        text = str(form.get("idea") or "").strip()
        limits = self.drafts.settings()["idea_length"]
        if not limits[0] <= len(text) <= limits[1]:
            problem = (
                f"Describe the idea in {limits[0]} to {limits[1]} characters (it has {len(text)})."
            )
            return self.render(
                request, "add_book.html", self.add_book_context([problem], text), 422
            )
        with self.write_lock:
            run = self.drafts.new_run("candidate")
            self.drafts.update_run(run, request=text)
            reason = self._start_story("candidate", run, "_ideas")
            if reason:
                self.drafts.update_run(run, state="failed", problems=[f"Refused: {reason}."])
        if reason:
            return self.render(
                request, "add_book.html", self.add_book_context([f"Refused: {reason}."], text), 409
            )
        return RedirectResponse("/books/new", status_code=303)

    def _chosen_idea(self, run_id: str, index: str | None) -> tuple[dict | None, str | None]:
        run = self.drafts.read_run(run_id) if run_id else None
        if not run or run.get("state") != "ready" or not run.get("payload"):
            return None, "Choose an idea that has finished writing."
        payload = run["payload"]
        if run["kind"] == "candidate":
            return payload, None
        try:
            return payload["ideas"][int(index)], None
        except (TypeError, ValueError, IndexError, KeyError):
            return None, "Choose one of the ideas listed."

    async def write_book(self, request: Request) -> Response:
        form = await request.form()
        settings = self.drafts.settings()
        low, high = settings["page_range"]
        author = str(form.get("author") or "").strip() or self.drafts.default_author()
        problems = []
        try:
            pages = int(form.get("pages") or settings["default_pages"])
        except ValueError:
            pages = 0
        if not low <= pages <= high:
            problems.append(f"The maximum page count must be {low} to {high}.")
        if not author:
            problems.append("Enter the author name.")
        book_style = str(form.get("book_style") or "read_aloud").strip()
        if book_style not in ("read_aloud", "dramatized"):
            problems.append("Choose a valid book style.")
        idea, problem = self._chosen_idea(str(form.get("run") or ""), form.get("index"))
        if problem:
            problems.append(problem)
        if problems:
            return self.render(request, "add_book.html", self.add_book_context(problems), 422)
        # Spec 021 AC-1.1: with Autopilot on, one autopilot job writes the draft, creates the book
        # (no draft review stop, and no separate paint job) and runs every stage after it.
        stage = sb.AUTOPILOT_STAGE if form.get("autopilot") == "1" else "blueprint"
        with self.write_lock:
            draft = self.drafts.new_draft(idea, pages, author, book_style=book_style)
            reason = self._start_story(stage, draft["id"], draft["id"])
            if reason:
                self.drafts.discard(draft["id"])
        if reason:
            return self.render(
                request, "add_book.html", self.add_book_context([f"Refused: {reason}."]), 409
            )
        return RedirectResponse(f"/drafts/{draft['id']}", status_code=303)

    def draft_or_none(self, request: Request) -> dict | None:
        return self.drafts.get(request.path_params["draft_id"])

    def draft_page(self, request: Request) -> Response:
        draft = self.draft_or_none(request)
        if draft is None:
            # Spec 021: autopilot turned the draft into a book; its run file names both.
            draft_id = request.path_params["draft_id"]
            run = None
            if draft_id.isalnum():
                run = sb.autopilot_run_for_draft(self.paths, draft_id, None)
            slug = (run or {}).get("book")
            if slug and sb.get_book(self.paths, slug):
                return RedirectResponse(f"/books/{slug}", status_code=303)
            return self.not_found(request)
        return self.render(request, "draft.html", {"draft": draft, "problems": []})

    def draft_autopilot(self, draft: dict) -> bool:
        """Whether an autopilot job is running for this draft (it creates the book itself)."""
        job = self.runner.current()
        return bool(job and job["stage"] == sb.AUTOPILOT_STAGE and job["book"] == draft["id"])

    async def save_page(self, request: Request) -> Response:
        draft = self.draft_or_none(request)
        if draft is None:
            return self.not_found(request)
        form = await request.form()
        number = int(request.path_params["number"])
        with self.write_lock:
            problems = self.drafts.update_page_text(
                draft["id"], number, str(form.get("text") or "")
            )
        if problems:
            fresh = self.drafts.get(draft["id"])
            return self.render(request, "draft.html", {"draft": fresh, "problems": problems}, 422)
        return RedirectResponse(f"/drafts/{draft['id']}", status_code=303)

    async def create_book_from_draft(self, request: Request) -> Response:
        draft = self.draft_or_none(request)
        if draft is None:
            return self.not_found(request)
        form = await request.form()
        overwrite = form.get("overwrite") == "yes"
        run_autopilot = form.get("autopilot") == "1"
        with self.write_lock:
            if self.busy_reason():
                problems = [f"Refused: {self.busy_reason()}."]
                return self.render(
                    request, "draft.html", {"draft": draft, "problems": problems}, 409
                )
            try:
                slug = self.drafts.create_book(draft["id"], overwrite=overwrite)
            except DraftError as exc:
                return self.render(
                    request, "draft.html", {"draft": draft, "problems": [str(exc)]}, 409
                )
            if run_autopilot:
                self._start_new_book(slug, sb.AUTOPILOT_STAGE)
            else:
                self._paint_new_book(slug)
        return RedirectResponse(f"/books/{slug}", status_code=303)

    def _start_new_book(self, slug: str, stage: str) -> None:
        """Start `stage` (paint or autopilot) for a just-created book under `write_lock`.
        A start that fails never undoes the book (AC-1.2)."""
        book = sb.get_book(self.paths, slug)
        if book is None or book.error or self.busy_reason() is not None:
            return
        try:
            cmd = self.command_for(stage, book, self.paths)
            self.runner.start(slug, stage, cmd)
        except (Busy, ValueError):
            pass

    def _paint_new_book(self, slug: str) -> None:
        """Start painting a just-created book's pictures (spec 016 FR-2; call under `write_lock`).
        Nothing else starts by itself (FR-5), and a start that fails never undoes the book: its
        page shows the missing pictures and offers Paint (AC-1.2)."""
        self._start_new_book(slug, sb.PAINT_STAGE)

    async def discard_draft(self, request: Request) -> Response:
        draft = self.draft_or_none(request)
        if draft is None:
            return self.not_found(request)
        form = await request.form()
        if form.get("confirm") != "yes":
            problems = ["Confirm the discard to delete this draft and its generation log."]
            return self.render(request, "draft.html", {"draft": draft, "problems": problems}, 422)
        with self.write_lock:
            job = self.runner.current()
            if job and job["book"] == draft["id"]:
                self.runner.stop()  # a designing or writing draft's job ends with it (AC-1.7)
            self.drafts.discard(draft["id"])
        return RedirectResponse("/books/new", status_code=303)

    async def write_again(self, request: Request) -> Response:
        draft = self.draft_or_none(request)
        if draft is None:
            return self.not_found(request)
        with self.write_lock:
            if draft["state"] not in ("failed", "interrupted"):
                problems = ["Only a failed or interrupted draft can be written again."]
                return self.render(
                    request, "draft.html", {"draft": draft, "problems": problems}, 409
                )
            if reason := self.busy_reason():
                return self.render(
                    request,
                    "draft.html",
                    {"draft": draft, "problems": [f"Refused: {reason}."]},
                    409,
                )
            if draft.get("phase") == "design":
                self.drafts.update(draft["id"], state="designing", attempts=0, problems=[])
                stage, failed = "blueprint", "design_failed"
            else:
                self.drafts.update(draft["id"], state="writing", attempts=0, problems=[], book=None)
                stage, failed = "book", "failed"
            reason = self._start_story(stage, draft["id"], draft["id"])
            if reason:
                self.drafts.update(draft["id"], state=failed, problems=[f"Refused: {reason}."])
        return RedirectResponse(f"/drafts/{draft['id']}", status_code=303)

    # --- the blueprint (spec 011 FR-9) ---------------------------------------------------------

    def _draft_refusal(self, request: Request, draft: dict, lines: list[str], status: int):
        return self.render(request, "draft.html", {"draft": draft, "problems": lines}, status)

    async def design_again(self, request: Request) -> Response:
        draft = self.draft_or_none(request)
        if draft is None:
            return self.not_found(request)
        with self.write_lock:
            if draft["state"] != "design_failed":
                lines = ["Only a draft whose design failed can be designed again."]
            elif reason := self.busy_reason():
                lines = [f"Refused: {reason}."]
            else:
                self.drafts.update(
                    draft["id"], state="designing", phase="design", attempts=0, problems=[]
                )
                if reason := self._start_story("blueprint", draft["id"], draft["id"]):
                    self.drafts.update(
                        draft["id"], state="design_failed", problems=[f"Refused: {reason}."]
                    )
                    lines = [f"Refused: {reason}."]
                else:
                    lines = []
        if lines:
            return self._draft_refusal(request, self.drafts.get(draft["id"]), lines, 409)
        return RedirectResponse(f"/drafts/{draft['id']}", status_code=303)

    async def write_without_blueprint(self, request: Request) -> Response:
        draft = self.draft_or_none(request)
        if draft is None:
            return self.not_found(request)
        with self.write_lock:
            if draft["state"] != "design_failed":
                lines = ["Only a draft whose design failed can be written without a blueprint."]
            elif reason := self.busy_reason():
                lines = [f"Refused: {reason}."]
            else:
                self.drafts.blueprint_path(draft["id"]).unlink(missing_ok=True)  # AC-1.5
                self.drafts.update(
                    draft["id"], state="writing", phase="story", attempts=0, problems=[], book=None
                )
                if reason := self._start_story("book", draft["id"], draft["id"]):
                    self.drafts.update(
                        draft["id"], state="design_failed", problems=[f"Refused: {reason}."]
                    )
                    lines = [f"Refused: {reason}."]
                else:
                    lines = []
        if lines:
            return self._draft_refusal(request, self.drafts.get(draft["id"]), lines, 409)
        return RedirectResponse(f"/drafts/{draft['id']}", status_code=303)

    async def regenerate_draft_blueprint(self, request: Request) -> Response:
        draft = self.draft_or_none(request)
        if draft is None:
            return self.not_found(request)
        form = await request.form()
        if form.get("confirm") != "yes":
            lines = ["Confirm to replace this draft's blueprint with a new design."]
            return self._draft_refusal(request, draft, lines, 422)
        with self.write_lock:
            if not self.drafts.blueprint_path(draft["id"]).is_file():
                lines = ["This draft has no blueprint to regenerate."]
            elif draft["state"] != "ready":
                lines = ["Only a finished draft's blueprint can be regenerated."]
            elif reason := self._start_story("redesign", f"draft:{draft['id']}", draft["id"]):
                lines = [f"Refused: {reason}."]
            else:
                lines = []
        if lines:
            return self._draft_refusal(request, draft, lines, 409)
        return RedirectResponse(f"/drafts/{draft['id']}", status_code=303)

    async def regenerate_book_blueprint(self, request: Request) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        form = await request.form()
        back = f"/books/{book.slug}"
        if form.get("confirm") != "yes":
            lines = ["Confirm to replace this book's blueprint with a new design."]
            return self.message(request, "Confirm regenerating the blueprint", lines, 422, back)
        with self.write_lock:
            if book.error:
                lines = [f"The book data has a problem: {book.error}"]
            elif not sb.folder_of(self.paths, book).blueprint_path.exists():
                lines = ["This book has no blueprint to regenerate."]
            elif reason := self._start_story("redesign", f"book:{book.slug}", book.slug):
                lines = [f"Refused: {reason}."]
            else:
                lines = []
        if lines:
            return self.message(request, "Cannot regenerate the blueprint", lines, 409, back)
        return RedirectResponse(back, status_code=303)

    async def rebuild_style_bible(self, request: Request) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        back = f"/books/{book.slug}"
        with self.write_lock:
            folder = sb.folder_of(self.paths, book)
            if not folder.blueprint_path.exists():
                lines = ["This book has no blueprint."]
            elif reason := self.busy_reason():
                lines = [f"Refused: {reason}."]
            else:
                try:
                    rebuild_style_bible(folder)
                    lines = []
                except (BlueprintError, ConfigError, OSError, ValueError) as exc:
                    lines = [str(exc)]
        if lines:
            return self.message(request, "Cannot rebuild the style bible", lines, 409, back)
        return RedirectResponse(back, status_code=303)

    # --- the script -----------------------------------------------------------------------------

    def script_context(self, book: sb.Book, attempted=None, problems=None) -> dict | None:
        try:
            script = sb.load_script(self.paths, book)
        except sb.StudioError as exc:
            return {"error": str(exc)}
        if script is None:
            return None
        attempted = attempted or {}
        problems = problems or []
        try:
            pages_by_number = {p["page_number"]: p for p in load_book(book.book_path)["pages"]}
        except BookError:
            pages_by_number = {}
        page_lines = {p["page_number"]: p.get("lines", []) for p in script.get("pages", [])}
        by_target: dict[str, list[str]] = {}
        for problem in problems:
            target = _problem_target(problem, page_lines)
            if target:
                by_target.setdefault(target, []).append(problem)
        ids = iter(sb.script_lines(script))
        names = sb.feeling_names(self.paths)

        def feeling_of(line_id: str, line: dict) -> dict | None:
            """The line's feeling and the choices (spec 017 AC-4.1); None for narration."""
            if line.get("role") == "narration":
                return None
            current = attempted.get(sb.EMOTION_FIELD + line_id, line.get("emotion")) or "neutral"
            choices = list(names) if current in names else [*names, current]
            return {"current": current, "choices": choices}

        def entries(lines):
            out = []
            for _line in lines:
                line_id, line = next(ids)
                out.append(
                    {
                        "id": line_id,
                        "speaker": line.get("speaker"),
                        "role": line.get("role"),
                        "text": attempted.get(line_id, line.get("text", "")),
                        "feeling": feeling_of(line_id, line),
                        "problems": by_target.get(line_id, []),
                    }
                )
            return out

        intro = entries(script["intro"]["lines"])
        pages = []
        for page in script["pages"]:
            number = page["page_number"]
            book_page = pages_by_number.get(number, {})
            pages.append(
                {
                    "number": number,
                    "anchor": f"page-{number:02d}",
                    "title": book_page.get("title"),
                    "text": book_page.get("text", ""),
                    "picture": book_page.get("illustration_file") or f"page_{number:02d}.png",
                    "lines": entries(page["lines"]),
                    "problems": by_target.get(f"page-{number:02d}", []),
                }
            )
        outro = entries(script["outro"]["lines"])
        listed = [{"text": p, "target": _problem_target(p, page_lines)} for p in problems]
        return {
            "error": None,
            "intro": intro,
            "pages": pages,
            "outro": outro,
            "problems": listed,
            "reviewed": sb.reviewed_mark(self.paths, book),
        }

    def script_page(self, request: Request) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        context = {"book": book, "script": self.script_context(book)}
        return self.render(request, "script.html", context)

    def script_job_running(self, book: sb.Book) -> str | None:
        job = self.runner.current()
        if job and job["book"] == book.slug and job["stage"] in ("script", "voices"):
            return f"{sb.STAGE_LABELS[job['stage']]} is running for this book; wait for it"
        return self.autopilot_reason(book)

    async def save_script(self, request: Request) -> Response:
        form = await request.form()
        edits = {k: v for k, v in form.items() if isinstance(v, str)}
        return await run_in_threadpool(self._save_script, request, edits)

    def _save_script(self, request: Request, edits: dict[str, str]) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        back = f"/books/{book.slug}/script"
        with self.write_lock:
            if reason := self.script_job_running(book):
                problems = None
            else:
                problems = sb.save_line_edits(self.paths, book, edits)
        if problems is None:
            return self.message(request, "Busy", [reason], 409, back)
        if problems:
            context = {"book": book, "script": self.script_context(book, edits, problems)}
            return self.render(request, "script.html", context, 422)
        return RedirectResponse(back, status_code=303)

    def mark_reviewed(self, request: Request) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        back = f"/books/{book.slug}/script"
        with self.write_lock:
            if reason := self.script_job_running(book):
                refused = ("Busy", reason)
            else:
                try:
                    sb.mark_reviewed(self.paths, book)
                    refused = None
                except sb.StudioError as exc:
                    refused = ("Cannot mark as reviewed", str(exc))
        if refused is not None:
            return self.message(request, refused[0], [refused[1]], 409, back)
        return RedirectResponse(back, status_code=303)

    # --- audio ----------------------------------------------------------------------------------

    def audio_page(self, request: Request, error: str | None = None, status=200):
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        audio = _audio_paths(self.paths, book)
        tracks = []
        for name in _track_names(audio):
            timing = _read_json(audio.track_timing(name)) or {}
            lines = [line for line in timing.get("lines", []) if isinstance(line, dict)]
            tracks.append(
                {
                    "name": name,
                    "has_wav": audio.track(name).is_file(),
                    "duration": timing.get("duration"),
                    "lines": lines,
                }
            )
        status_info = self.status_of(book)
        context = {
            "book": book,
            "steps": self.flow_steps(book, status=status_info),
            "record": _read_json(audio.status),
            "has_preview": audio.preview.is_file(),
            "tracks": tracks,
            "voices": status_info["voices"],
            "error": error,
        }
        return self.render(request, "audio.html", context, status)

    def approve_audio(self, request: Request) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        with self.write_lock:
            job = self.runner.current()
            if job and job["book"] == book.slug and job["stage"] == "voices":
                error = "voice synthesis is still running"
            elif reason := self.autopilot_reason(book):
                error = reason
            else:
                try:
                    cfg = sv.load_voice_config(self.paths.config_dir / "voices.json")
                    book_data = load_book(book.book_path)
                    script = sb.script_path(self.paths, book)
                    settings_sha = sv.current_settings_sha(cfg, book_data, book.book_path, script)
                    sv.approve(_audio_paths(self.paths, book), script, settings_sha)
                    error = None
                except (sv.ApproveError, ConfigError, BookError) as exc:
                    error = str(exc)
        if error is not None:
            return self.audio_page(request, error, 409)
        return RedirectResponse(f"/books/{book.slug}/audio", status_code=303)

    # --- video ----------------------------------------------------------------------------------

    def video_page(self, request: Request) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        video = _video_paths(self.paths, book)
        final = video.final(book.slug)
        record = _read_json(video.record(book.slug)) if final.is_file() else None
        video_result = None if book.error else sb.video_check(self.paths, book)
        check, reason = video_result if final.is_file() and video_result else (None, "")
        status = self.status_of(book, video_result=video_result)
        context = {
            "book": book,
            "steps": self.flow_steps(book, status=status),
            "final": final if final.is_file() else None,
            "record": record,
            "check": check,
            "reason": reason,
        }
        return self.render(request, "video.html", context)

    # --- animation (spec 009 FR-12) ------------------------------------------------------------

    def animation_controls(self, book: sb.Book, *, rows: list[dict] | None = None) -> list[dict]:
        busy = self.busy_reason()
        out = []
        for st in sb.ANIMATION_STAGES:
            if st == "ground" and rows is not None and not book.error:
                blocked = (
                    None
                    if any(r["cut_state"] == "cut" for r in rows)
                    else f"cut layers first – run {sb.STAGE_LABELS['cut']} (Cut layers)"
                )
            else:
                blocked = self.gate(book, st)
            out.append({"stage": st, "button": STAGE_BUTTONS[st], "blocked": busy or blocked})
        return out

    def animation_page(self, request: Request) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return self.not_found(request)
        rows = sb.page_animation(self.paths, book)
        context = {
            "book": book,
            "steps": self.flow_steps(book, rows=rows),
            "rows": rows,
            "summary": sb.animation_summary(rows),
            "controls": self.animation_controls(book, rows=rows),
            "job": self.last_job(book, (*sb.ANIMATION_STAGES, sb.PREVIEW_STAGE)),
        }
        return self.render(request, "animation.html", context)

    def animation_page_detail(self, request: Request) -> Response:
        return self._page_view(request)

    def page_animation_controls(
        self, book: sb.Book, row: dict, *, busy: str | None = None
    ) -> list[dict]:
        """Per-page Plan / Cut / Ground buttons for `/books/{slug}/animation/{number}`."""
        busy = self.busy_reason() if busy is None else busy
        number = row["page_number"]
        book_err = f"the book data has a problem: {book.error}" if book.error else None
        has_pic = self.page_picture_file(book, number).is_file()
        plan_state = row["plan_state"]
        cut_state = row["cut_state"]
        cam_state = row["camera"]["state"]
        plan_blocked = busy or book_err or (None if has_pic else "paint the picture first")
        cut_gate = (
            None
            if plan_state == "ok"
            else (
                f"plan page {number} first"
                if plan_state == "none"
                else f"replan page {number} first ({plan_state} plan)"
            )
        )
        ground_gate = None if cut_state == "cut" else f"cut page {number} first"
        return [
            {
                "stage": "plan",
                "button": f"Plan page {number}" if plan_state == "none" else f"Replan page {number}",
                "force": plan_state == "ok",
                "blocked": plan_blocked,
            },
            {
                "stage": "cut",
                "button": f"Recut page {number}" if cut_state == "cut" else f"Cut page {number}",
                "force": cut_state == "cut",
                "blocked": busy or book_err or cut_gate,
            },
            {
                "stage": "ground",
                "button": "Reground camera" if cam_state == "current" else "Ground camera",
                "force": cam_state == "current",
                "blocked": busy or book_err or ground_gate,
            },
        ]

    def _page_view(
        self,
        request: Request,
        prompt: str | None = None,
        problems: list[str] | None = None,
        status: int = 200,
    ) -> Response:
        """The page view; `prompt` and `problems` show a refused prompt edit (spec 019)."""
        book = self.book_or_none(request)
        number = request.path_params["number"]
        rows = sb.page_animation(self.paths, book) if book else []
        row = next((r for r in rows if r["page_number"] == number), None)
        if book is None or row is None:
            return self.not_found(request)
        busy = self.busy_reason()
        numbers = [r["page_number"] for r in rows]
        at = numbers.index(number)
        cut = row["cut_state"] == "cut"
        camera = row["camera"]
        plan = row["plan"]
        palette = [f"rgb{c}" for c in sb.MASK_PALETTE]
        layer_colours = (
            {layer.name: palette[i % len(palette)] for i, layer in enumerate(plan.layers)}
            if plan is not None
            else {}
        )
        context = {
            "book": book,
            "steps": self.flow_steps(book, rows=rows),
            "rows": rows,
            "row": row,
            "plan": plan,
            "camera": camera,
            "palette": palette,
            "layer_colours": layer_colours,
            "cut_layers": sb.cut_layer_items(self.paths, book, number) if cut else [],
            "picture_url": f"/media/{book.slug}/illustration/{row['picture']}",
            "mask_url": f"/media/{book.slug}/mask/page_{number:02d}.png" if cut else None,
            "background_url": (
                f"/media/{book.slug}/layer/page_{number:02d}_background.png" if cut else None
            ),
            "prev": numbers[at - 1] if at > 0 else None,
            "next": numbers[at + 1] if at + 1 < len(numbers) else None,
            "page_controls": self.page_animation_controls(book, row, busy=busy),
            "controls": self.animation_controls(book, rows=rows),
            "animation_job": self.last_job(book, sb.ANIMATION_STAGES, number),
            "preview_blocked": busy or self.gate(book, sb.PREVIEW_STAGE, number),
            "preview_job": self.last_job(book, (sb.PREVIEW_STAGE,), number),
            "preview_url": self.preview_url(book, number),
            "prompt": prompt if prompt is not None else sb.page_prompt(self.paths, book, number),
            "prompt_problems": problems or [],
            "prompt_blocked": self.painting_reason(book),
            "repaint_blocked": busy or self.gate(book, sb.REPAINT_STAGE, number),
            "repaint_job": self.last_job(book, (sb.REPAINT_STAGE,), number),
            "cleanup": row["cleanup"],
            "cleanup_blocked": busy or self.gate(book, sb.CLEANUP_STAGE, number),
            "cleanup_job": self.last_job(book, (sb.CLEANUP_STAGE,), number),
            "bak_url": f"/media/{book.slug}/illustration_bak/{row['picture']}",
        }
        return self.render(request, "animation_page.html", context, status)

    async def run_page_animation(self, request: Request) -> Response:
        form = await request.form()
        return await run_in_threadpool(self._run_page_animation, request, form)

    def _run_page_animation(self, request: Request, form) -> Response:
        """Start `plan`, `cut`, or `ground` for one story page, redirecting back to its page view."""
        book = self.book_or_none(request)
        number = request.path_params["number"]
        stage = request.path_params["stage"]
        rows = sb.page_animation(self.paths, book) if book else []
        if (
            book is None
            or stage not in sb.ANIMATION_STAGES
            or not any(r["page_number"] == number for r in rows)
        ):
            return self.not_found(request)
        back = f"/books/{book.slug}/animation/{number}"
        with self.write_lock:
            refused = self._start_stage(book, stage, form, page=number)
        if refused is not None:
            title, lines = refused
            return self.message(request, title, lines, 409, back)
        return RedirectResponse(back, status_code=303)

    # --- repaint one picture and edit its prompt (spec 019) -------------------------------------

    def painting_reason(self, book: sb.Book) -> str | None:
        """Why the book's picture prompts cannot be saved now: a paint or repaint job runs."""
        job = self.runner.current()
        if job and job["book"] == book.slug and job["stage"] in (sb.PAINT_STAGE, sb.REPAINT_STAGE):
            return f"{sb.STAGE_LABELS[job['stage']]} is running for this book; wait for it"
        return None

    async def repaint_page(self, request: Request) -> Response:
        form = await request.form()
        return await run_in_threadpool(self._repaint_page, request, form)

    def _repaint_page(self, request: Request, form) -> Response:
        """Repaint, replan and recut one story page as one job (AC-1.1), back to its page view."""
        book = self.book_or_none(request)
        number = request.path_params["number"]
        rows = sb.page_animation(self.paths, book) if book else []
        if book is None or not any(r["page_number"] == number for r in rows):
            return self.not_found(request)
        back = f"/books/{book.slug}/animation/{number}"
        with self.write_lock:
            refused = self._start_stage(book, sb.REPAINT_STAGE, form, page=number)
        if refused is not None:
            title, lines = refused
            return self.message(request, title, lines, 409, back)
        return RedirectResponse(back, status_code=303)

    def page_picture_file(self, book: sb.Book, page: int | None) -> Path:
        """The picture file of story `page` (it may not exist yet)."""
        folder = sb.folder_of(self.paths, book)
        for p in load_book(book.book_path)["pages"]:
            if int(p["page_number"]) == page:
                return page_picture(folder, p)
        return folder.illustrations / f"page_{int(page or 0):02d}.png"

    async def cleanup_page(self, request: Request) -> Response:
        form = await request.form()
        return await run_in_threadpool(self._cleanup_page, request, form)

    def _cleanup_page(self, request: Request, form) -> Response:
        """Start artifact cleanup of one story page as a stage job (spec 026 AC-4.2)."""
        book = self.book_or_none(request)
        number = request.path_params["number"]
        rows = sb.page_animation(self.paths, book) if book else []
        if book is None or not any(r["page_number"] == number for r in rows):
            return self.not_found(request)
        back = f"/books/{book.slug}/animation/{number}"
        with self.write_lock:
            refused = self._start_stage(book, sb.CLEANUP_STAGE, form, page=number)
        if refused is not None:
            title, lines = refused
            return self.message(request, title, lines, 409, back)
        return RedirectResponse(back, status_code=303)

    def cleanup_review(self, request: Request) -> Response:
        """Accept or revert a cleaned page (spec 026 AC-2.4, AC-2.5), back to its page view."""
        book = self.book_or_none(request)
        number = request.path_params["number"]
        rows = sb.page_animation(self.paths, book) if book else []
        if book is None or not any(r["page_number"] == number for r in rows):
            return self.not_found(request)
        back = f"/books/{book.slug}/animation/{number}"
        with self.write_lock:
            if busy := self.busy_reason():
                return self.message(request, "Busy", [f"Refused: {busy}."], 409, back)
            picture = self.page_picture_file(book, number)
            act = (
                cleanup.accept_page if request.url.path.endswith("/accept") else cleanup.revert_page
            )
            try:
                act(picture)
            except cleanup.CleanupError as exc:
                return self.message(request, "Cannot do that", [str(exc)], 409, back)
        return RedirectResponse(back, status_code=303)

    async def repaint_cover(self, request: Request) -> Response:
        form = await request.form()
        return await run_in_threadpool(self._repaint_cover, request, form)

    def _repaint_cover(self, request: Request, form) -> Response:
        """Repaint one cover, without a plan or a cut (AC-1.4), back to the book page."""
        book = self.book_or_none(request)
        cover = str(form.get("cover") or "")
        if book is None or cover not in sb.COVER_SIDES:
            return self.not_found(request)
        back = f"/books/{book.slug}"
        sides = sb.book_cover_sides(book)
        if cover not in sides:  # spec 022: only a titled book has a print cover
            names = ", ".join(sides)
            lines = [f"This book has no {cover} cover; its covers are {names}."]
            return self.message(request, "Unknown cover", lines, 422, back)
        with self.write_lock:
            refused = self._start_stage(book, sb.REPAINT_STAGE, form, cover=cover)
        if refused is not None:
            title, lines = refused
            return self.message(request, title, lines, 409, back)
        return RedirectResponse(back, status_code=303)

    async def save_prompt(self, request: Request) -> Response:
        form = await request.form()
        text = form.get("prompt")
        return await run_in_threadpool(
            self._save_prompt, request, text if isinstance(text, str) else ""
        )

    def _save_prompt(self, request: Request, text: str) -> Response:
        """Save a story page's picture prompt in book.json (AC-1.2); no repaint starts."""
        book = self.book_or_none(request)
        number = request.path_params["number"]
        if book is None or sb.page_prompt(self.paths, book, number) is None:
            return self.not_found(request)
        back = f"/books/{book.slug}/animation/{number}"
        with self.write_lock:
            if reason := self.painting_reason(book):
                problems = None
            else:
                problems = sb.save_page_prompt(self.paths, book, number, text)
        if problems is None:
            return self.message(request, "Busy", [reason], 409, back)
        if problems:
            return self._page_view(request, text, problems, 422)
        return RedirectResponse(back, status_code=303)

    def preview_url(self, book: sb.Book, number: int) -> str | None:
        """The page preview's media URL (tagged with its modification time), or None."""
        path = _video_paths(self.paths, book).preview(number)
        if not path.is_file():
            return None
        return f"/media/{book.slug}/preview_video/{path.name}?v={path.stat().st_mtime_ns}"

    async def preview_page(self, request: Request) -> Response:
        form = await request.form()
        return await run_in_threadpool(self._preview_page, request, form)

    def _preview_page(self, request: Request, form) -> Response:
        """Start the page preview job (spec 010 FR-16), back to the page view."""
        book = self.book_or_none(request)
        number = request.path_params["number"]
        rows = sb.page_animation(self.paths, book) if book else []
        if book is None or not any(r["page_number"] == number for r in rows):
            return self.not_found(request)
        back = f"/books/{book.slug}/animation/{number}"
        with self.write_lock:
            refused = self._start_stage(book, sb.PREVIEW_STAGE, form, page=number)
        if refused is not None:
            title, lines = refused
            return self.message(request, title, lines, 409, back)
        return RedirectResponse(back, status_code=303)

    def mask_png(self, book: sb.Book, number: int) -> bytes | None:
        """The masks overlay for a cut page, made once per cut (kept in memory by cut hash)."""
        manifest = _read_json(sb.layers_dir(sb.folder_of(self.paths, book), number) / sb.MANIFEST)
        if manifest is None:
            return None
        key = (book.slug, number, str(manifest.get("cut_hash")))
        with self.masks_lock:
            if key in self.masks:
                return self.masks[key]
        data = sb.mask_overlay(self.paths, book, number)
        if data is not None:
            with self.masks_lock:
                if len(self.masks) >= MASK_CACHE_SIZE:
                    self.masks.pop(next(iter(self.masks)))
                self.masks[key] = data
        return data

    # --- media (FR-7) ---------------------------------------------------------------------------

    def media_path(self, book: sb.Book, kind: str, name: str) -> Path | None:
        """The file behind a media URL, only for names the book itself defines."""
        if kind == "illustration":
            folder = sb.folder_of(self.paths, book)
            if name in sb.NOOK_FILES:
                for nook_dir in (folder.nooks, self.paths.shared_nooks):
                    if (nook_dir / name).is_file():
                        return nook_dir / name
                return None
            try:
                required, _problems = sb.expected_files(load_book(book.book_path))
            except BookError:
                return None
            return folder.illustrations / name if name in required else None
        if kind == "illustration_bak":  # spec 026: the picture before a cleanup, story pages only
            try:
                pages = load_book(book.book_path)["pages"]
            except BookError:
                return None
            folder = sb.folder_of(self.paths, book)
            for p in pages:
                picture = page_picture(folder, p)
                if picture.name == name:
                    return cleanup.bak_path(picture)
            return None
        audio = _audio_paths(self.paths, book)
        if kind == "preview":
            return audio.preview if name == "preview.wav" else None
        if kind == "track":
            track = name.removesuffix(".wav")
            return (
                audio.track(track)
                if name.endswith(".wav") and track in _track_names(audio)
                else None
            )
        if kind == "video":
            return (
                _video_paths(self.paths, book).final(book.slug)
                if name == f"{book.slug}.mp4"
                else None
            )
        if kind == "preview_video" and (m := _PREVIEW_NAME.match(name)):
            path = _video_paths(self.paths, book).preview(int(m.group(1)))
            return path if path.name == name else None
        if kind == "layer" and (m := _LAYER_NAME.match(name)):
            return sb.layer_files(self.paths, book, int(m.group(1))).get(m.group(2))
        return None

    def media(self, request: Request) -> Response:
        book = self.book_or_none(request)
        if book is None:
            return Response("not found", status_code=404)
        kind, name = request.path_params["kind"], request.path_params["name"]
        if kind == "mask":
            m = _MASK_NAME.match(name)
            data = self.mask_png(book, int(m.group(1))) if m else None
            if data is None:
                return Response("not found", status_code=404)
            return Response(data, media_type="image/png", headers={"Cache-Control": "no-store"})
        if kind == "facebook_card":
            data = self.facebook_card_jpeg(book, name)
            if data is None:
                return Response("not found", status_code=404)
            return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
        if kind == "thumb":
            path = self.media_path(book, "illustration", name)
            if path is None or not path.is_file():
                return Response("not found", status_code=404)
            return Response(
                self.thumb_jpeg(path),
                media_type="image/jpeg",
                headers={"Cache-Control": "private, max-age=3600"},
            )
        path = self.media_path(book, kind, name)
        if path is None or not path.is_file():
            return Response("not found", status_code=404)
        return FileResponse(path)

    # --- editions and the web reader (spec 019 FR-4, AC-2.4; spec 023 FR-5) -------------------

    def edition(self, request: Request) -> Response:
        """One file the book builder wrote, only when `edition_files` lists it (FR-4)."""
        book = self.book_or_none(request)
        path = sb.edition_path(self.paths, book, request.path_params["name"]) if book else None
        if path is None:
            return Response("not found", status_code=404)
        return FileResponse(path, headers={"Cache-Control": "no-store"})

    def reader_file(self, request: Request) -> Response:
        """The web reader's styles, script, logo and fonts, which `index.html` loads from
        `reader/` (spec 023 FR-5); only the names `reader_file` allows."""
        book = self.book_or_none(request)
        name = request.path_params["name"]
        font = request.url.path.rsplit("/", 2)[-2] == "fonts"
        path = sb.reader_file(self.paths, book, name, font=font) if book else None
        if path is None:
            return Response("not found", status_code=404)
        return FileResponse(path, headers={"Cache-Control": "no-store"})

    def reader_track(self, request: Request) -> Response:
        """A voice track for the reader's "Read to me", `audio/tracks/<name>.wav` from
        `index.html`; only the episode's own tracks (`media_path`)."""
        book = self.book_or_none(request)
        path = self.media_path(book, "track", request.path_params["name"]) if book else None
        if path is None or not path.is_file():
            return Response("not found", status_code=404)
        return FileResponse(path)

    def book_illustration(self, request: Request) -> Response:
        """A book picture for the web reader, which loads `../illustrations/<name>` from
        `/books/{slug}/editions/index.html`; only the names the book defines (`media_path`)."""
        book = self.book_or_none(request)
        name = request.path_params["name"]
        path = self.media_path(book, "illustration", name) if book else None
        if path is None or name in sb.NOOK_FILES or not path.is_file():
            return Response("not found", status_code=404)
        return FileResponse(path)

    # --- JSON for live progress -----------------------------------------------------------------

    def api_current(self, request: Request) -> Response:
        job = self.running()
        if job is None:
            return JSONResponse({"job": None, "elapsed_seconds": None})
        record = {
            k: job[k] for k in ("id", "book", "stage", "started_at", "state", "title", "label")
        }
        return JSONResponse({"job": record, "elapsed_seconds": round(job["elapsed"], 1)})

    def api_log(self, request: Request) -> Response:
        job_id = request.path_params["job_id"]
        try:
            offset = max(int(request.query_params.get("offset", "0")), 0)
        except ValueError:
            offset = 0
        try:
            text, new_offset = self.runner.log(job_id, offset)
        except UnknownJob:
            return JSONResponse({"error": "unknown job"}, status_code=404)
        current = self.runner.current()
        running = current is not None and current["id"] == job_id
        return JSONResponse({"text": text, "offset": new_offset, "running": running})


class SameSiteGuard:
    """Refuses state-changing requests whose Origin or Referer names another site."""

    def __init__(self, app, studio: Studio) -> None:
        self.app = app
        self.studio = studio

    async def __call__(self, scope, receive, send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] not in ("GET", "HEAD", "OPTIONS")
            and not self.studio.same_site(Request(scope))
        ):
            response = Response("cross-site request refused", status_code=403)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def create_app(
    paths: sb.StudioPaths,
    runner: JobRunner | None = None,
    command_for: CommandFor = stage_command,
    port: int = DEFAULT_PORT,
    scheme: str = "http",
) -> Starlette:
    """The studio app for `paths`; `runner` and `command_for` are injectable for tests. Without a
    `runner` one is created, which takes the studio lock (raises `StudioLocked` if it is held).
    Shutdown stops the running stage and releases the lock."""
    runner = runner or JobRunner(paths.studio_dir, cwd=PROJECT_ROOT)
    studio = Studio(paths, runner, command_for, port, scheme=scheme)
    studio.drafts.mark_interrupted_all()  # a draft still writing belonged to a stopped studio
    sb.mark_autopilot_interrupted(paths)  # so did a running autopilot run (spec 021 AC-4.3)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            studio.runner.stop()  # a stage must not outlive the studio that shows it
            studio.runner.close()

    routes = [
        Route("/", studio.home),
        Route("/books/new", studio.new_book),
        Route("/books", studio.refuse_upload, methods=["POST"]),
        Route("/ideas", studio.start_ideas, methods=["POST"]),
        Route("/ideas/improve", studio.start_improve, methods=["POST"]),
        Route("/drafts", studio.write_book, methods=["POST"]),
        Route("/drafts/{draft_id}", studio.draft_page),
        Route("/drafts/{draft_id}/pages/{number:int}", studio.save_page, methods=["POST"]),
        Route("/drafts/{draft_id}/create", studio.create_book_from_draft, methods=["POST"]),
        Route("/drafts/{draft_id}/discard", studio.discard_draft, methods=["POST"]),
        Route("/drafts/{draft_id}/write-again", studio.write_again, methods=["POST"]),
        Route("/drafts/{draft_id}/design-again", studio.design_again, methods=["POST"]),
        Route(
            "/drafts/{draft_id}/write-without-blueprint",
            studio.write_without_blueprint,
            methods=["POST"],
        ),
        Route(
            "/drafts/{draft_id}/blueprint/regenerate",
            studio.regenerate_draft_blueprint,
            methods=["POST"],
        ),
        Route(
            "/books/{slug}/blueprint/regenerate",
            studio.regenerate_book_blueprint,
            methods=["POST"],
        ),
        Route("/books/{slug}/blueprint/style-bible", studio.rebuild_style_bible, methods=["POST"]),
        Route("/books/{slug}/voices", studio.voices_page),
        Route("/books/{slug}/characters/voices", studio.save_character_voices, methods=["POST"]),
        Route(
            "/books/{slug}/characters/preview-voice",
            studio.preview_character_voice,
            methods=["POST"],
        ),
        Route("/books/{slug}", studio.book_page),
        Route("/books/{slug}/run/{stage}", studio.run_stage, methods=["POST"]),
        Route("/books/{slug}/youtube", studio.book_youtube_page),
        Route("/books/{slug}/facebook", studio.book_facebook_page),
        Route("/books/{slug}/editions", studio.book_editions_page),
        Route("/books/{slug}/youtube/text", studio.save_youtube_text, methods=["POST"]),
        Route("/books/{slug}/youtube/check", studio.youtube_check, methods=["POST"]),
        Route("/books/{slug}/facebook/text", studio.save_facebook_text, methods=["POST"]),
        Route("/books/{slug}/facebook/check", studio.facebook_check, methods=["POST"]),
        Route("/youtube", studio.youtube_page),
        Route("/youtube/connect", studio.youtube_connect, methods=["POST"]),
        Route("/youtube/callback", studio.youtube_callback),
        Route("/youtube/disconnect", studio.youtube_disconnect, methods=["POST"]),
        Route("/facebook", studio.facebook_page),
        Route("/facebook/connect", studio.facebook_connect, methods=["POST"]),
        Route("/facebook/callback", studio.facebook_callback),
        Route("/facebook/select", studio.facebook_select_page, methods=["POST"]),
        Route("/facebook/disconnect", studio.facebook_disconnect, methods=["POST"]),
        Route("/settings", studio.settings_page),
        Route("/settings/books-dir", studio.save_books_dir, methods=["POST"]),
        Route("/books/{slug}/script", studio.script_page),
        Route("/books/{slug}/script", studio.save_script, methods=["POST"]),
        Route("/books/{slug}/script/reviewed", studio.mark_reviewed, methods=["POST"]),
        Route("/books/{slug}/audio", studio.audio_page),
        Route("/books/{slug}/audio/approve", studio.approve_audio, methods=["POST"]),
        Route("/books/{slug}/video", studio.video_page),
        Route("/books/{slug}/animation", studio.animation_page),
        Route("/books/{slug}/animation/{number:int}", studio.animation_page_detail),
        Route(
            "/books/{slug}/animation/{number:int}/run/{stage}",
            studio.run_page_animation,
            methods=["POST"],
        ),
        Route(
            "/books/{slug}/animation/{number:int}/preview", studio.preview_page, methods=["POST"]
        ),
        Route(
            "/books/{slug}/animation/{number:int}/repaint", studio.repaint_page, methods=["POST"]
        ),
        Route(
            "/books/{slug}/animation/{number:int}/cleanup", studio.cleanup_page, methods=["POST"]
        ),
        Route(
            "/books/{slug}/animation/{number:int}/cleanup/accept",
            studio.cleanup_review,
            methods=["POST"],
        ),
        Route(
            "/books/{slug}/animation/{number:int}/cleanup/revert",
            studio.cleanup_review,
            methods=["POST"],
        ),
        Route("/books/{slug}/animation/{number:int}/prompt", studio.save_prompt, methods=["POST"]),
        Route("/books/{slug}/repaint-cover", studio.repaint_cover, methods=["POST"]),
        Route("/books/{slug}/editions/{name}", studio.edition),
        Route("/books/{slug}/editions/reader/{name}", studio.reader_file),
        Route("/books/{slug}/editions/reader/fonts/{name}", studio.reader_file),
        Route("/books/{slug}/editions/audio/tracks/{name}", studio.reader_track),
        Route("/books/{slug}/illustrations/{name}", studio.book_illustration),
        Route("/jobs/stop", studio.stop_job, methods=["POST"]),
        Route("/api/jobs/current", studio.api_current),
        Route("/api/jobs/{job_id}/log", studio.api_log),
        Route("/media/{slug}/{kind}/{name}", studio.media),
        Mount("/static", StaticFiles(directory=STUDIO_DIR / "static"), name="static"),
    ]
    middleware = [
        Middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS),
        Middleware(SameSiteGuard, studio=studio),
    ]
    app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
    app.state.studio = studio
    return app


# --- start-up (AC-1.1) -------------------------------------------------------------------------


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m video_pipeline.studio",
        description="Start the episode studio on 127.0.0.1.",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="port (default 7001)")
    parser.add_argument("--books-dir", type=Path, default=None, help="books library folder")
    parser.add_argument(
        "--https",
        action="store_true",
        help="serve over local HTTPS with an auto-generated self-signed certificate (needed for Facebook OAuth)",
    )
    return parser.parse_args(argv)


def _tls_dir() -> Path:
    env = os.environ.get("KIDDO_TLS_DIR")
    return Path(env) if env else Path.home() / ".config" / "kiddo" / "studio" / "tls"


def ensure_local_tls_cert(folder: Path | None = None) -> tuple[Path, Path]:
    """Return `(cert_pem, key_pem)` for localhost/127.0.0.1, generating a self-signed pair once."""
    target = Path(folder) if folder is not None else _tls_dir()
    cert_path = target / "cert.pem"
    key_path = target / "key.pem"
    if cert_path.is_file() and key_path.is_file():
        return cert_path, key_path

    import ipaddress
    from datetime import timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    target.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=825))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    key_bytes = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_bytes = cert.public_bytes(serialization.Encoding.PEM)
    key_path.write_bytes(key_bytes)
    cert_path.write_bytes(cert_bytes)
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    return cert_path, key_path


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # as uvicorn binds
        try:
            sock.bind((HOST, port))
        except OSError:
            return False
    return True


def main(argv: list[str] | None = None, paths: sb.StudioPaths | None = None) -> int:
    args = parse_args(argv)
    if not _port_free(args.port):
        print(f"error: port {args.port} is already in use", file=sys.stderr)
        return 1
    active_paths = paths or sb.StudioPaths(custom_books_dir=args.books_dir)
    scheme = "https" if args.https else "http"
    uvicorn_kwargs: dict[str, object] = {
        "host": HOST,
        "port": args.port,
        "log_level": "warning",
        "timeout_graceful_shutdown": 2,
        "timeout_keep_alive": 5,
    }
    if args.https:
        cert_path, key_path = ensure_local_tls_cert()
        uvicorn_kwargs["ssl_certfile"] = str(cert_path)
        uvicorn_kwargs["ssl_keyfile"] = str(key_path)
    try:
        app = create_app(active_paths, port=args.port, scheme=scheme)
    except StudioLocked:
        print("error: another studio is already running on this project", file=sys.stderr)
        return 1
    runner = app.state.studio.runner

    def _cleanup() -> None:
        with contextlib.suppress(Exception):
            runner.stop()
        with contextlib.suppress(Exception):
            runner.close()

    atexit.register(_cleanup)
    prev_sigbreak = None
    if hasattr(signal, "SIGBREAK"):
        prev_sigbreak = signal.getsignal(signal.SIGBREAK)

        def _on_sigbreak(_signum, _frame) -> None:
            _cleanup()
            raise KeyboardInterrupt

        with contextlib.suppress(ValueError, OSError):
            signal.signal(signal.SIGBREAK, _on_sigbreak)

    try:
        print(f"Studio running at {scheme}://{HOST}:{args.port}", flush=True)
        uvicorn.run(app, **uvicorn_kwargs)
    except KeyboardInterrupt:
        pass
    finally:
        if prev_sigbreak is not None and hasattr(signal, "SIGBREAK"):
            with contextlib.suppress(ValueError, OSError):
                signal.signal(signal.SIGBREAK, prev_sigbreak)
        atexit.unregister(_cleanup)
        _cleanup()
    return 0

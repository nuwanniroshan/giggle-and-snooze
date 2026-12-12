"""Facebook Page publishing helpers (spec 031).

Settings, teaser text and hashtag rules, square publication card rendering (cover + selected
story pages with words on scrim), post records per book, Codex writing the text, publishing
a multi-photo post that redirects to YouTube, and the CLI:

    uv run python -m video_pipeline.facebook connect [--page-id ID] | disconnect [--yes] | status
    uv run python -m video_pipeline.facebook text --book <slug> [--root R] [--force]
    uv run python -m video_pipeline.facebook publish --book <slug> [--root R] [--yes]
    uv run python -m video_pipeline.facebook check --book <slug> [--root R]
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import signal
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TypedDict

from PIL import Image, ImageOps

from video_pipeline import publication as pub
from video_pipeline import youtube as yt
from video_pipeline.agents import (
    AgentResult,
    AgentUnavailable,
    build_codex_command,
    codex_status,
    run_codex,
)
from video_pipeline.contract import ConfigError, find_disallowed, load_disallowed_terms
from video_pipeline.covers import titled_covers
from video_pipeline.episode_tools import write_atomic
from video_pipeline.file_hash import sha256_file
from video_pipeline.library import PROJECT_ROOT, BookFolder, LibraryError, book_folder
from video_pipeline.motion_plan import plan_path
from video_pipeline.publication_render import measure, register_fonts, render_png

CONFIG_FILE = "facebook.json"
PLACEHOLDER_YOUTUBE_URL = "https://www.youtube.com/watch?v=XXXXXXXXXXX"
BRAND_LOGO = Path("assets") / "brand" / "giggle_and_snooze_logo.png"
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
_LINK = re.compile(
    r"https?://|\bwww\.|\b[\w-]+\.(?:com|net|org|io|co|tv|app|ly|me|be)\b",
    re.IGNORECASE,
)
_HASHTAG = re.compile(r"^[A-Za-z0-9_]+$")
_CARD_QUALITIES = range(92, 29, -10)


class FacebookError(Exception):
    """A user-facing refusal. The message says what to fix."""


@dataclass(frozen=True)
class FacebookSettings:
    series: str
    youtube_line_prefix: str
    site_link: str
    site_line: str
    graph_version: str
    scopes: tuple[str, ...]
    default_story_pages: int
    min_pictures: int
    max_pictures: int
    picture_px: int
    picture_max_bytes: int
    message_max_chars: int
    hashtags_max: int
    consent_timeout_s: int
    max_retries: int
    codex_attempts: int
    codex_time_limit_s: int
    cta_terms: tuple[str, ...]


# --- settings -------------------------------------------------------------------------------


def _bad(path: Path, field_name: str, why: str) -> ConfigError:
    return ConfigError(f"{path}: field {field_name!r} {why}")


def _get(data: dict, key: str, path: Path, kind: type | tuple[type, ...], what: str, where=""):
    name = f"{where}{key}"
    if key not in data:
        raise _bad(path, name, "is missing")
    value = data[key]
    if isinstance(value, bool) or not isinstance(value, kind):
        raise _bad(path, name, f"must be {what}")
    return value


def _str_list(data: dict, key: str, path: Path) -> tuple[str, ...]:
    value = _get(data, key, path, list, "a list of strings")
    if not all(isinstance(item, str) for item in value):
        raise _bad(path, key, "must be a list of strings")
    return tuple(value)


def load_settings(config_dir: Path) -> FacebookSettings:
    path = Path(config_dir) / CONFIG_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"Facebook configuration not found: {path}") from None
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Facebook configuration is not valid JSON: {path} ({exc})") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: must be a JSON object")

    codex = _get(data, "codex", path, dict, "an object")
    min_pictures = _get(data, "min_pictures", path, int, "an integer")
    max_pictures = _get(data, "max_pictures", path, int, "an integer")
    if min_pictures < 2:
        raise _bad(path, "min_pictures", "must be at least 2 (cover + 1 story page)")
    if max_pictures < min_pictures:
        raise _bad(path, "max_pictures", "must be >= min_pictures")
    default_story_pages = _get(data, "default_story_pages", path, int, "an integer")
    if default_story_pages < 1:
        raise _bad(path, "default_story_pages", "must be at least 1")

    return FacebookSettings(
        series=_get(data, "series", path, str, "a string"),
        youtube_line_prefix=_get(data, "youtube_line_prefix", path, str, "a string"),
        site_link=_get(data, "site_link", path, str, "a string"),
        site_line=_get(data, "site_line", path, str, "a string"),
        graph_version=_get(data, "graph_version", path, str, "a string"),
        scopes=_str_list(data, "scopes", path),
        default_story_pages=default_story_pages,
        min_pictures=min_pictures,
        max_pictures=max_pictures,
        picture_px=_get(data, "picture_px", path, int, "an integer"),
        picture_max_bytes=_get(data, "picture_max_bytes", path, int, "an integer"),
        message_max_chars=_get(data, "message_max_chars", path, int, "an integer"),
        hashtags_max=_get(data, "hashtags_max", path, int, "an integer"),
        consent_timeout_s=_get(data, "consent_timeout_s", path, int, "an integer"),
        max_retries=_get(data, "max_retries", path, int, "an integer"),
        codex_attempts=_get(codex, "attempts", path, int, "an integer", "codex."),
        codex_time_limit_s=_get(codex, "time_limit_s", path, int, "an integer", "codex."),
        cta_terms=_str_list(data, "cta_terms", path),
    )


# --- message, hashtags, and page selection --------------------------------------------------


def normalize_hashtag(raw: str) -> str:
    return raw.strip().lstrip("#").strip()


def format_hashtags(hashtags: list[str]) -> str:
    cleaned = [normalize_hashtag(t) for t in hashtags]
    return " ".join(f"#{t}" for t in cleaned if t)


def compose_message(
    body: str,
    hashtags: list[str],
    youtube_url: str,
    settings: FacebookSettings,
) -> str:
    lines = [
        body.strip(),
        "",
        f"{settings.youtube_line_prefix}{youtube_url}",
        settings.site_line,
    ]
    tags_line = format_hashtags(hashtags)
    if tags_line:
        lines += ["", tags_line]
    return "\n".join(lines)


def valid_page_numbers(book: dict) -> list[int]:
    numbers = [
        int(p["page_number"])
        for p in book.get("pages", [])
        if isinstance(p, dict)
        and isinstance(p.get("page_number"), int)
        and not isinstance(p.get("page_number"), bool)
    ]
    return sorted(set(numbers))


def default_pages_for(book: dict, settings: FacebookSettings) -> list[int]:
    numbers = valid_page_numbers(book)
    limit = min(settings.default_story_pages, settings.max_pictures - 1)
    return numbers[: max(1, limit)]


def _field_problems(
    name: str, value: str, settings: FacebookSettings, terms: list[str]
) -> list[str]:
    found: list[str] = []
    if "<" in value or ">" in value:
        found.append(f"{name}: must not contain '<' or '>'")
    for term in find_disallowed(value, terms):
        found.append(f"{name}: contains the disallowed term {term!r}")
    if _EMAIL.search(value):
        found.append(f"{name}: must not contain an email address")
    if _LINK.search(value):
        found.append(
            f"{name}: must not contain a link (the pipeline adds the YouTube and site links)"
        )
    for term in find_disallowed(value, list(settings.cta_terms)):
        found.append(f"{name}: contains the call to action {term!r}")
    return found


def text_problems(
    text: dict,
    book: dict,
    settings: FacebookSettings,
    terms: list[str],
    youtube_url: str = PLACEHOLDER_YOUTUBE_URL,
) -> list[str]:
    found: list[str] = []

    body = text.get("message")
    hashtags = text.get("hashtags")
    tag_list = [t for t in hashtags if isinstance(t, str)] if isinstance(hashtags, list) else []

    if not isinstance(body, str) or not body.strip():
        found.append("message: must be a non-empty string")
    else:
        book_title = str(book.get("metadata", {}).get("title", ""))
        if book_title and book_title.lower() not in body.lower():
            found.append(f"message: must contain the book title {book_title!r}")
        composed = compose_message(body, tag_list, youtube_url, settings)
        if len(composed) > settings.message_max_chars:
            found.append(
                f"message: {len(composed)} characters with links and hashtags is over the "
                f"{settings.message_max_chars} limit"
            )
        found += _field_problems("message", body, settings, terms)

    if not isinstance(hashtags, list) or not all(isinstance(t, str) for t in hashtags):
        found.append("hashtags: must be a list of strings")
    else:
        if not hashtags:
            found.append("hashtags: must have at least one hashtag")
        if len(hashtags) > settings.hashtags_max:
            found.append(
                f"hashtags: {len(hashtags)} hashtags is over the {settings.hashtags_max} limit"
            )
        for raw in hashtags:
            cleaned = normalize_hashtag(raw)
            if not cleaned:
                found.append("hashtags: a hashtag must not be empty")
            elif not _HASHTAG.match(cleaned):
                found.append(f"hashtags: {raw!r} must use only letters, digits, and underscores")
            else:
                found += _field_problems("hashtags", cleaned, settings, terms)

    pages = text.get("pages")
    known = set(valid_page_numbers(book))
    min_story = max(1, settings.min_pictures - 1)
    max_story = max(1, settings.max_pictures - 1)
    if not isinstance(pages, list) or not all(
        isinstance(n, int) and not isinstance(n, bool) for n in pages
    ):
        found.append("pages: must be a list of story page numbers")
    else:
        if len(pages) < min_story:
            found.append(
                f"pages: select at least {min_story} story page(s) "
                f"(at least {settings.min_pictures} pictures with the front cover)"
            )
        if len(pages) > max_story:
            found.append(
                f"pages: select at most {max_story} story pages "
                f"(at most {settings.max_pictures} pictures with the front cover)"
            )
        if len(set(pages)) != len(pages):
            found.append("pages: story page numbers must not repeat")
        unknown = [n for n in pages if n not in known]
        if unknown:
            found.append(f"pages: unknown page number(s): {', '.join(str(n) for n in unknown)}")

    return found


# --- square publication card rendering (spec 023 layout) -----------------------------------


def _cover_filename(book: dict) -> str:
    return "cover_front_print.png" if titled_covers(book) else "cover_front.png"


def _story_by_number(book: dict) -> dict[int, dict]:
    out: dict[int, dict] = {}
    for page in book.get("pages", []):
        if isinstance(page, dict) and isinstance(page.get("page_number"), int):
            out[int(page["page_number"])] = page
    return out


def _story_picture_name(story: dict, number: int) -> str:
    raw = story.get("illustration_file")
    return str(raw) if isinstance(raw, str) and raw.strip() else f"page_{number:02d}.png"


def missing_post_pictures(folder: BookFolder, book: dict, pages: list[int]) -> list[str]:
    missing: list[str] = []
    cover_name = _cover_filename(book)
    if not (folder.illustrations / cover_name).is_file():
        missing.append(cover_name)
    by_num = _story_by_number(book)
    for number in pages:
        story = by_num.get(number)
        if story is None:
            continue
        pic_name = _story_picture_name(story, number)
        if not (folder.illustrations / pic_name).is_file() and pic_name not in missing:
            missing.append(pic_name)
    return missing


def pictures_sha256(folder: BookFolder, book: dict, pages: list[int]) -> str:
    """Digest of the cover, selected page numbers, their source PNGs, and their story words."""
    digest = hashlib.sha256()
    meta = book.get("metadata", {})
    digest.update(
        json.dumps(
            {
                "title": meta.get("title", ""),
                "subtitle": meta.get("subtitle", ""),
                "cover_style": meta.get("cover_style", ""),
                "pages": list(pages),
            },
            sort_keys=True,
        ).encode("utf-8")
    )
    cover_path = folder.illustrations / _cover_filename(book)
    if cover_path.is_file():
        digest.update(sha256_file(cover_path).encode("ascii"))
    by_num = _story_by_number(book)
    for number in pages:
        story = by_num.get(number) or {}
        pic_path = folder.illustrations / _story_picture_name(story, number)
        if pic_path.is_file():
            digest.update(sha256_file(pic_path).encode("ascii"))
        digest.update(str(story.get("title", "")).encode("utf-8"))
        digest.update(str(story.get("text", "")).encode("utf-8"))
    return digest.hexdigest()


def _design_for(root: Path) -> dict:
    cfg_root = root if (Path(root) / pub.CONFIG_PATH).is_file() else PROJECT_ROOT
    design = pub.load_design(cfg_root)
    register_fonts(design, PROJECT_ROOT)
    return design


def _brand_logo(root: Path) -> pub.Logo | None:
    for base in (Path(root), PROJECT_ROOT):
        path = base / BRAND_LOGO
        if path.is_file():
            with Image.open(path) as im:
                return pub.Logo(path, im.height / im.width)
    return None


def _cover_focus(meta: dict) -> float:
    value = meta.get("cover_focus_x", 0.5)
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1
    return float(value) if ok else 0.5


def render_cover_image(
    folder: BookFolder, book: dict, px: int, root: Path = PROJECT_ROOT
) -> Image.Image:
    cover_path = folder.illustrations / _cover_filename(book)
    if not cover_path.is_file():
        raise FacebookError(f"cover picture not found: {cover_path.name}")
    if titled_covers(book):
        with Image.open(cover_path) as im:
            return ImageOps.fit(im.convert("RGB"), (px, px), Image.Resampling.LANCZOS)
    design = _design_for(root)
    meta = book.get("metadata", {})
    layout = pub.layout_front_cover(
        design,
        pub.Frame.digital(),
        title=str(meta.get("title", "")),
        subtitle=str(meta.get("subtitle", "")),
        picture=cover_path,
        focus_x=_cover_focus(meta),
        logo=_brand_logo(root),
        publisher=str(meta.get("publisher", "")),
        measure=measure,
    )
    return render_png(layout, px, design)


def render_story_page_image(
    folder: BookFolder, book: dict, page_number: int, px: int, root: Path = PROJECT_ROOT
) -> Image.Image:
    stories = sorted(book.get("pages", []), key=lambda p: int(p["page_number"]))
    numbers = [int(p["page_number"]) for p in stories]
    if page_number not in numbers:
        raise FacebookError(f"page {page_number} is not in this book")
    idx = numbers.index(page_number)
    story = stories[idx]
    picture = folder.illustrations / _story_picture_name(story, page_number)
    if not picture.is_file():
        raise FacebookError(f"page {page_number} picture not found: {picture.name}")
    try:
        plan = json.loads(plan_path(folder, page_number).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        plan = None
    sha = sha256_file(picture) if plan is not None else None
    focus_x, side = pub.choose_focus_side(story, plan, sha)
    design = _design_for(root)
    layout = pub.layout_story(
        design,
        pub.Frame.digital(),
        story,
        n=idx + 1,
        total=len(stories),
        focus_x=focus_x,
        side=side,
        picture=picture,
        measure=measure,
    )
    return render_png(layout, px, design)


def save_card_jpeg(img: Image.Image, out_jpg: Path, max_bytes: int) -> Path:
    out_jpg = Path(out_jpg)
    for quality in _CARD_QUALITIES:
        buffer = io.BytesIO()
        img.save(buffer, "JPEG", quality=quality, optimize=True)
        if buffer.tell() <= max_bytes:
            out_jpg.parent.mkdir(parents=True, exist_ok=True)
            tmp = out_jpg.with_name(out_jpg.name + ".tmp")
            try:
                tmp.write_bytes(buffer.getvalue())
                tmp.replace(out_jpg)
            finally:
                tmp.unlink(missing_ok=True)
            return out_jpg
    raise FacebookError(
        f"{out_jpg.name}: rendered card stays over {max_bytes} bytes "
        f"even at JPEG quality {_CARD_QUALITIES[-1]}"
    )


def render_post_pictures(
    folder: BookFolder,
    book: dict,
    pages: list[int],
    settings: FacebookSettings,
    root: Path = PROJECT_ROOT,
) -> list[Path]:
    missing = missing_post_pictures(folder, book, pages)
    if missing:
        raise FacebookError(f"paint the missing pictures first: {', '.join(missing)}")
    fpaths = FacebookPaths(folder)
    out: list[Path] = []
    cover_img = render_cover_image(folder, book, settings.picture_px, root)
    out.append(save_card_jpeg(cover_img, fpaths.cover_card, settings.picture_max_bytes))
    for number in pages:
        page_img = render_story_page_image(folder, book, number, settings.picture_px, root)
        out.append(save_card_jpeg(page_img, fpaths.page_card(number), settings.picture_max_bytes))
    return out


# --- records --------------------------------------------------------------------------------


@dataclass(frozen=True)
class FacebookPaths:
    folder: BookFolder

    @property
    def dir(self) -> Path:
        return self.folder.folder / "facebook"

    @property
    def text(self) -> Path:
        return self.dir / "text.json"

    @property
    def backup(self) -> Path:
        return self.dir / "text.json.bak"

    @property
    def posts(self) -> Path:
        return self.dir / "posts.json"

    @property
    def cards_dir(self) -> Path:
        return self.folder.build_dir / "facebook"

    @property
    def cover_card(self) -> Path:
        return self.cards_dir / "00_cover.jpg"

    def page_card(self, page_number: int) -> Path:
        return self.cards_dir / f"page_{page_number:02d}.jpg"


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except json.JSONDecodeError as exc:
        raise FacebookError(f"{path} is not valid JSON ({exc})") from None
    if not isinstance(data, dict):
        raise FacebookError(f"{path} must hold a JSON object")
    return data


def read_text(path: Path) -> dict | None:
    return _read_json(path)


def write_text(paths: FacebookPaths, text: dict, keep_backup: bool) -> None:
    if keep_backup and paths.text.is_file():
        paths.backup.parent.mkdir(parents=True, exist_ok=True)
        paths.backup.write_bytes(paths.text.read_bytes())
    write_atomic(paths.text, text)


def text_sha256(path: Path) -> str:
    return sha256_file(path)


def read_posts(paths: FacebookPaths) -> list[dict]:
    data = _read_json(paths.posts)
    return list(data.get("posts", [])) if data else []


def append_post(paths: FacebookPaths, entry: dict) -> None:
    write_atomic(paths.posts, {"posts": [*read_posts(paths), entry]})


def last_post(paths: FacebookPaths) -> dict | None:
    posts = read_posts(paths)
    return posts[-1] if posts else None


def mark_not_found(paths: FacebookPaths, post_id: str, checked_at: str) -> None:
    posts = read_posts(paths)
    hits = [p for p in posts if p.get("post_id") == post_id]
    if not hits:
        raise FacebookError(f"no post record for {post_id!r}")
    for entry in hits:
        entry["state"] = "not_found"
        entry["checked_at"] = checked_at
    write_atomic(paths.posts, {"posts": posts})


def mark_checked(paths: FacebookPaths, post_id: str, checked_at: str) -> None:
    posts = read_posts(paths)
    hits = [p for p in posts if p.get("post_id") == post_id]
    if not hits:
        raise FacebookError(f"no post record for {post_id!r}")
    for entry in hits:
        entry["checked_at"] = checked_at
    write_atomic(paths.posts, {"posts": posts})


def recorded_youtube_upload(folder: BookFolder) -> dict | None:
    """The book's latest YouTube upload when present and not marked deleted (`not_found`)."""
    last = yt.last_upload(yt.YouTubePaths(folder))
    if last is None or last.get("state") == "not_found":
        return None
    return last


def post_url(page_id: str, post_id: str) -> str:
    if "_" in post_id:
        owner, _, short = post_id.partition("_")
        if owner and short:
            return f"https://www.facebook.com/{owner}/posts/{short}"
    return f"https://www.facebook.com/{page_id}/posts/{post_id}"


def post_state(paths: FacebookPaths, folder: BookFolder, book: dict | None) -> str:
    last = last_post(paths)
    if last is None:
        return "none"
    if last.get("state") == "not_found":
        return "not_found"
    yt_upload = recorded_youtube_upload(folder)
    if yt_upload is None or yt_upload.get("video_id") != last.get("youtube_video_id"):
        return "older_cut"
    pages = last.get("pages")
    if (
        book is not None
        and isinstance(pages, list)
        and all(isinstance(n, int) for n in pages)
        and not missing_post_pictures(folder, book, pages)
        and pictures_sha256(folder, book, pages) != last.get("pictures_sha256")
    ):
        return "older_cut"
    return "current"


# --- Codex writes the text (FR-2, FR-3) -----------------------------------------------------

TEXT_PROMPT = """You write the Facebook Page teaser post for one children's picture book in \
the {series} series. We post the book's front cover plus a few story pages as pictures and \
invite families to watch the full read-aloud video on YouTube.

Book title: {title}
Subtitle: {subtitle}
Blurb: {blurb}
Age range: {age_range}
{mood}
The story, page by page:
{pages}

Write, in your own words, for THIS book only:
- message: 2-3 short, warm paragraphs written for parents, teasing the story and inviting them \
to peek at the first pages here and watch the full read-aloud on YouTube; must contain the \
exact book title {title!r}.
- hashtags: 4-{hashtags_max} short hashtags (letters, numbers, underscores only, no spaces).
- pages: choose {default_pages} story page numbers (between {min_story} and {max_story} pages \
from this book, usually starting with page 1) that give a delightful sneak peek without \
spoiling the ending.
No links, no email addresses, no '<' or '>', and no commercial calls to buy or comment. \
Do not paste a YouTube link or website URL in message: the pipeline appends the YouTube watch \
link and website automatically.
Save with save_facebook_text(message, hashtags, pages); fix every error it returns and save \
again (at most 3 saves). Finish with one short line."""


@dataclass(frozen=True)
class TextOutcome:
    status: Literal["written", "failed"]
    problems: list[str] = field(default_factory=list)
    attempts: int = 0


def _mood_text(mood: dict | None) -> str:
    if not isinstance(mood, dict):
        return ""
    parts = [str(mood[k]).strip() for k in ("label", "summary") if mood.get(k)]
    return f"Mood: {'. '.join(p.rstrip('.') for p in parts)}.\n" if parts else ""


def _read_mood(folder: BookFolder) -> dict | None:
    try:
        data = json.loads(folder.blueprint_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    return data.get("mood") if isinstance(data, dict) else None


def build_prompt(book: dict, blueprint_mood: dict | None, settings: FacebookSettings) -> str:
    meta = book.get("metadata", {})
    pages = []
    for page in book.get("pages", []):
        heading = f"Page {page.get('page_number')}"
        if page.get("title"):
            heading += f" - {page['title']}"
        pages.append(f"{heading}: {page.get('text', '')}")
    total_pages = len(valid_page_numbers(book))
    default_count = min(
        settings.default_story_pages, max(1, total_pages), settings.max_pictures - 1
    )
    return TEXT_PROMPT.format(
        series=settings.series,
        title=meta.get("title", ""),
        subtitle=meta.get("subtitle") or "(none)",
        blurb=meta.get("blurb") or "(none)",
        age_range=meta.get("age_range") or "(not given)",
        mood=_mood_text(blueprint_mood),
        pages="\n".join(pages),
        hashtags_max=settings.hashtags_max,
        default_pages=default_count,
        min_story=max(1, settings.min_pictures - 1),
        max_story=min(max(1, total_pages), settings.max_pictures - 1),
    )


def _refusals(result: AgentResult) -> list[str]:
    errors = [
        event.data["errors"]
        for event in result.events
        if event.kind == "tool-result" and isinstance(event.data, dict) and event.data.get("errors")
    ]
    return [str(e) for e in errors[-1]] if errors else [result.reason or "the agent saved nothing"]


def write_facebook_text(
    folder: BookFolder,
    root: Path,
    *,
    force: bool,
    provider: Callable[..., AgentResult] | None = None,
    binary: Path | None = None,
    now: Callable[[], datetime] = datetime.now,
) -> TextOutcome:
    """Have Codex write the book's Facebook post text and page list, refusing drafts with every
    FR-3 problem and feeding them back, up to `settings.codex_attempts` attempts."""
    root = Path(root)
    paths = FacebookPaths(folder)
    if paths.text.exists() and not force:
        raise FacebookError(
            "Facebook text exists; use --force to rewrite it (the old one is kept as text.json.bak)"
        )
    settings = load_settings(root / "config")
    terms = load_disallowed_terms(root / "config" / "disallowed_terms.txt")
    try:
        book = json.loads(folder.book_json.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise FacebookError(f"book data not found: {folder.book_json}") from None

    yt_upload = recorded_youtube_upload(folder)
    yt_url = (
        str(yt_upload.get("url") or yt.video_url(str(yt_upload.get("video_id", ""))))
        if yt_upload
        else PLACEHOLDER_YOUTUBE_URL
    )
    binary = binary or codex_status()
    base = build_prompt(book, _read_mood(folder), settings)
    problems: list[str] = []
    with tempfile.TemporaryDirectory(
        prefix="kiddo-facebook-", dir=folder.temp_dir, ignore_cleanup_errors=True
    ) as tmp:
        out = Path(tmp) / "text.json"
        for attempt in range(1, settings.codex_attempts + 1):
            out.unlink(missing_ok=True)
            prompt = base
            if problems:
                prompt += "\nThe last attempt was refused. Fix these problems and submit again:\n"
                prompt += "\n".join(f"- {problem}" for problem in problems[:20])
            command = build_codex_command(
                binary,
                sys.executable,
                [
                    "-m",
                    "video_pipeline.facebook_mcp",
                    "--book-json",
                    str(folder.book_json),
                    "--youtube-url",
                    yt_url,
                    "--out",
                    str(out),
                    "--root",
                    str(root),
                ],
                {"PYTHONPATH": str(PROJECT_ROOT)},
                prompt=prompt,
            )
            stamp = now().strftime("%Y%m%d-%H%M%S")
            log = folder.build_dir / "agent" / f"{stamp}-facebook-{attempt}.jsonl"
            result = (provider or run_codex)(command, log, timeout_s=settings.codex_time_limit_s)
            if not out.exists():
                problems = _refusals(result)
                continue
            try:
                text = read_text(out)
            except FacebookError as exc:
                problems = [str(exc)]
                continue
            problems = text_problems(text or {}, book, settings, terms, yt_url)
            if not problems:
                write_text(paths, text, keep_backup=True)
                return TextOutcome("written", [], attempt)
    return TextOutcome("failed", problems, settings.codex_attempts)


# --- publish and check (FR-4) ---------------------------------------------------------------


class PostEntry(TypedDict):
    """One Facebook publish record, appended to `books/<slug>/facebook/posts.json`."""

    post_id: str
    photo_ids: list[str]
    url: str
    page_id: str
    page_name: str
    published_at: str
    youtube_video_id: str
    youtube_url: str
    pages: list[int]
    pictures_sha256: str
    text_sha256: str
    published: bool
    warnings: list[str]
    state: str
    checked_at: str | None


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def publish_book(
    folder: BookFolder,
    root: Path,
    client_factory: Callable[[Any, FacebookSettings], Any],
    *,
    confirm: Callable[[str], bool],
    out: Callable[[str], None] = print,
    now: Callable[[], datetime] = _utc_now,
    secrets: Path | None = None,
) -> PostEntry:
    """Check every gate, render the square cover + story page cards, ask `confirm`, upload the
    unpublished photos and publish one live multi-photo post on the Facebook Page with the
    YouTube redirect link, then append the record."""
    from video_pipeline import facebook_api as api

    root = Path(root)
    secrets = Path(secrets) if secrets is not None else api.secrets_dir()
    settings = load_settings(root / "config")

    # 1. the connection
    page = api.connected_page(secrets)
    if page is None:
        raise api.ReconnectNeeded(
            "Connect a Facebook Page first (python -m video_pipeline.facebook connect)"
        )
    credentials = api.load_credentials(secrets)

    # 2. the book & YouTube upload
    try:
        book = json.loads(folder.book_json.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise FacebookError(f"book data not found: {folder.book_json}") from None

    yt_upload = recorded_youtube_upload(folder)
    if yt_upload is None:
        raise FacebookError(
            f"Upload the episode to YouTube first (python -m video_pipeline.youtube upload --book {folder.slug})"
        )
    yt_video_id = str(yt_upload.get("video_id", ""))
    yt_url = str(yt_upload.get("url") or yt.video_url(yt_video_id))

    # 3. the text and selected pictures
    paths = FacebookPaths(folder)
    text = read_text(paths.text)
    if text is None:
        raise FacebookError(
            f"Write Facebook text first (python -m video_pipeline.facebook text --book {folder.slug})"
        )
    terms = load_disallowed_terms(root / "config" / "disallowed_terms.txt")
    problems = text_problems(text, book, settings, terms, yt_url)
    if problems:
        raise FacebookError(
            "the Facebook text has problems:\n" + "\n".join(f"- {p}" for p in problems)
        )
    selected_pages = [int(n) for n in text["pages"]]
    missing = missing_post_pictures(folder, book, selected_pages)
    if missing:
        raise FacebookError(f"paint the missing pictures first: {', '.join(missing)}")

    # 4. confirmation summary
    page_list_str = ", ".join(str(n) for n in selected_pages)
    total_pics = 1 + len(selected_pages)
    summary = [
        f"Page: {page.name}",
        f"Pictures: Front cover + story pages {page_list_str} ({total_pics} pictures)",
        f"YouTube redirect: {yt_url}",
        "Visibility: Public (live on Page)",
    ]
    previous = last_post(paths)
    if previous is not None:
        first = previous.get("url") or post_url(page.id, str(previous.get("post_id", "")))
        summary.append(f"This creates a second post; the first is {first}")
    if not confirm("\n".join(summary)):
        raise FacebookError("publish cancelled")

    cards = render_post_pictures(folder, book, selected_pages, settings, root)
    pics_sha = pictures_sha256(folder, book, selected_pages)
    txt_sha = text_sha256(paths.text)
    full_message = compose_message(text["message"], text["hashtags"], yt_url, settings)

    client = client_factory(credentials, settings)
    post_id, photo_ids = api.publish_photos_post(
        client,
        cards,
        full_message,
        settings,
        on_progress=lambda p: out(f"uploaded {p}%"),
    )

    entry = PostEntry(
        post_id=post_id,
        photo_ids=photo_ids,
        url=post_url(page.id, post_id),
        page_id=page.id,
        page_name=page.name,
        published_at=_stamp(now()),
        youtube_video_id=yt_video_id,
        youtube_url=yt_url,
        pages=selected_pages,
        pictures_sha256=pics_sha,
        text_sha256=txt_sha,
        published=True,
        warnings=[],
        state="published",
        checked_at=None,
    )
    append_post(paths, dict(entry))
    out(f"On Facebook: {entry['url']}")
    return entry


def check_book(
    folder: BookFolder, client: Any, now: Callable[[], datetime] = _utc_now
) -> Literal["published", "not_found"]:
    """Ask Facebook whether the last published post still exists; the record is always kept."""
    paths = FacebookPaths(folder)
    last = last_post(paths)
    if last is None:
        raise FacebookError("nothing published to Facebook yet")
    post_id = str(last["post_id"])
    checked_at = _stamp(now())
    if not client.post_exists(post_id):
        mark_not_found(paths, post_id, checked_at)
        return "not_found"
    mark_checked(paths, post_id, checked_at)
    return "published"


# --- CLI ------------------------------------------------------------------------------------

# Tests swap this; `None` means the real Meta Graph API client.
_client_factory: Callable[[Any, FacebookSettings], Any] | None = None


def _make_client(credentials: Any, settings: FacebookSettings) -> Any:
    if _client_factory is not None:
        return _client_factory(credentials, settings)
    from video_pipeline.facebook_api import GraphFacebook

    return GraphFacebook(credentials, settings.graph_version)


def _ask(question: str) -> bool:
    try:
        return input(question).strip().lower() in {"y", "yes"}
    except EOFError:
        return False


def _cmd_text(args: argparse.Namespace) -> int:
    folder = book_folder(args.book, args.root, args.books_dir)
    outcome = write_facebook_text(folder, Path(args.root), force=args.force)
    if outcome.status != "written":
        print(
            f"error: Codex did not write usable Facebook text in {outcome.attempts} attempts:",
            file=sys.stderr,
        )
        for problem in outcome.problems:
            print(f"- {problem}", file=sys.stderr)
        return 1
    text = read_text(FacebookPaths(folder).text) or {}
    pages = ", ".join(str(n) for n in text.get("pages", []))
    print(f"Wrote books/{folder.slug}/facebook/text.json")
    print(f"Pages: cover + [{pages}]")
    return 0


def _cmd_connect(args: argparse.Namespace) -> int:
    from video_pipeline import facebook_api as api

    folder = api.secrets_dir()
    ok, why = api.client_status(folder)
    if not ok:
        print(f"error: {why}", file=sys.stderr)
        return 1
    settings = load_settings(Path(args.root) / "config")
    page = api.connect_cli(folder, settings, page_id=args.page_id)
    print(f"Connected: {page.name} ({page.id})")
    return 0


def _cmd_disconnect(args: argparse.Namespace) -> int:
    from video_pipeline import facebook_api as api

    folder = api.secrets_dir()
    page = api.connected_page(folder)
    name = page.name if page else "the Facebook Page"
    if not args.yes and not _ask(f"Disconnect {name}? [y/N] "):
        print("Not disconnected", file=sys.stderr)
        return 1
    settings = load_settings(Path(args.root) / "config")
    api.disconnect(folder, graph_version=settings.graph_version)
    print("Disconnected")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    from video_pipeline import facebook_api as api

    folder = api.secrets_dir()
    ok, why = api.client_status(folder)
    print(f"Meta App client: {'ready' if ok else why}")
    page = api.connected_page(folder)
    if page is None:
        print("Not connected")
    else:
        print(f"Connected: {page.name} ({page.id}) since {page.connected_at}")
    return 0


def _on_sigterm(signum: int, frame: Any) -> None:
    raise SystemExit(143)


def _cmd_publish(args: argparse.Namespace) -> int:
    folder = book_folder(args.book, args.root, args.books_dir)
    previous = signal.signal(signal.SIGTERM, _on_sigterm)
    try:

        def confirm(summary: str) -> bool:
            if args.yes:
                print(summary)
                return True
            return _ask(f"{summary}\nPublish to Facebook? [y/N] ")

        publish_book(
            folder,
            Path(args.root),
            _make_client,
            confirm=confirm,
            out=lambda line: print(line, flush=True),
        )
    finally:
        signal.signal(signal.SIGTERM, previous)
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    from video_pipeline import facebook_api as api

    folder = book_folder(args.book, args.root, args.books_dir)
    secrets = api.secrets_dir()
    if api.connected_page(secrets) is None:
        raise api.ReconnectNeeded(
            "Connect a Facebook Page first (python -m video_pipeline.facebook connect)"
        )
    settings = load_settings(Path(args.root) / "config")
    client = _make_client(api.load_credentials(secrets), settings)
    if check_book(folder, client) == "not_found":
        print("not found on Facebook (record kept)")
    else:
        print(f"On Facebook: {last_post(FacebookPaths(folder))['url']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m video_pipeline.facebook",
        description="Publish a book's teaser cards on a Facebook Page (spec 031).",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    connect = commands.add_parser("connect", help="connect the project's Facebook Page")
    connect.add_argument("--root", type=Path, default=PROJECT_ROOT)
    connect.add_argument("--page-id", default=None, help="Facebook Page ID when managing multiple")
    connect.set_defaults(run=_cmd_connect)

    disconnect = commands.add_parser("disconnect", help="revoke and forget the connection")
    disconnect.add_argument("--root", type=Path, default=PROJECT_ROOT)
    disconnect.add_argument("--yes", action="store_true", help="do not ask first")
    disconnect.set_defaults(run=_cmd_disconnect)

    status = commands.add_parser("status", help="show the Meta App client and connected Page")
    status.set_defaults(run=_cmd_status)

    text = commands.add_parser("text", help="have Codex write the caption, hashtags and pages")
    text.add_argument("--book", required=True)
    text.add_argument("--root", type=Path, default=PROJECT_ROOT)
    text.add_argument("--books-dir", type=Path, default=None)
    text.add_argument("--force", action="store_true", help="rewrite (the old one kept as .bak)")
    text.set_defaults(run=_cmd_text)

    publish = commands.add_parser("publish", help="publish the book's teaser post to Facebook")
    publish.add_argument("--book", required=True)
    publish.add_argument("--root", type=Path, default=PROJECT_ROOT)
    publish.add_argument("--books-dir", type=Path, default=None)
    publish.add_argument("--yes", action="store_true", help="do not ask before publishing")
    publish.set_defaults(run=_cmd_publish)

    check = commands.add_parser("check", help="check the published post is still on Facebook")
    check.add_argument("--book", required=True)
    check.add_argument("--root", type=Path, default=PROJECT_ROOT)
    check.add_argument("--books-dir", type=Path, default=None)
    check.set_defaults(run=_cmd_check)

    from video_pipeline import facebook_api as api

    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except KeyboardInterrupt:
        print("interrupted; nothing recorded", file=sys.stderr)
        return 130
    except (
        FacebookError,
        api.FacebookError,
        pub.PublicationError,
        AgentUnavailable,
        LibraryError,
        ConfigError,
        OSError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

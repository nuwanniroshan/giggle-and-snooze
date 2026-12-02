"""Spec 031: Facebook text rules, square publication card rendering, records, MCP tool, and Codex."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image

from tests.helpers import ROOT, load_json, make_root
from video_pipeline import facebook, facebook_mcp, youtube
from video_pipeline.agents import AgentEvent, AgentResult
from video_pipeline.contract import ConfigError, load_disallowed_terms
from video_pipeline.facebook import (
    FacebookError,
    FacebookPaths,
    append_post,
    compose_message,
    default_pages_for,
    format_hashtags,
    last_post,
    load_settings,
    mark_checked,
    mark_not_found,
    missing_post_pictures,
    pictures_sha256,
    post_state,
    post_url,
    read_posts,
    read_text,
    render_post_pictures,
    text_problems,
    write_text,
)
from video_pipeline.youtube import YouTubePaths

BOOK_TITLE = "The Lantern Bug Parade"


@pytest.fixture
def settings(tmp_path):
    folder = make_root(tmp_path)
    return load_settings(folder.root / "config")


@pytest.fixture
def terms():
    return load_disallowed_terms(ROOT / "config" / "disallowed_terms.txt")


def make_book(**metadata) -> dict:
    return {
        "metadata": {
            "title": BOOK_TITLE,
            "subtitle": "A Glow Story",
            "publisher": "Giggle & Snooze",
            **metadata,
        },
        "pages": [
            {
                "page_number": 1,
                "title": "Lanterns Wake",
                "text": "Little bugs woke up softly.",
                "illustration_file": "page_01.png",
            },
            {
                "page_number": 2,
                "title": "The Parade Starts",
                "text": "They marched under moonbeams.",
                "illustration_file": "page_02.png",
            },
            {
                "page_number": 3,
                "title": "Quiet Moss",
                "text": "Everyone yawned together.",
                "illustration_file": "page_03.png",
            },
            {
                "page_number": 4,
                "title": "Home Again",
                "text": "Goodnight, glowing friends.",
                "illustration_file": "page_04.png",
            },
        ],
    }


def good_text(title: str = BOOK_TITLE) -> dict:
    return {
        "message": f"Peek inside {title}, a cozy bedtime story about glowing friends getting ready for sleep.",
        "hashtags": ["bedtimestories", "kidsbooks", "readaloud"],
        "pages": [1, 2, 3],
    }


def problems(
    settings, terms, text=None, book=None, yt_url="https://www.youtube.com/watch?v=VID123"
):
    return text_problems(
        text if text is not None else good_text(),
        book or make_book(),
        settings,
        terms,
        yt_url,
    )


def paint_book_files(folder, book: dict) -> None:
    folder.illustrations.mkdir(parents=True, exist_ok=True)
    cover_name = (
        "cover_front_print.png"
        if book.get("metadata", {}).get("cover_style") == "titled"
        else "cover_front.png"
    )
    Image.new("RGB", (600, 600), (40, 80, 140)).save(folder.illustrations / cover_name)
    for page in book["pages"]:
        num = page["page_number"]
        name = page.get("illustration_file") or f"page_{num:02d}.png"
        Image.new("RGB", (800, 600), (20 * num, 90, 130)).save(folder.illustrations / name)


# --- settings & message composition ---------------------------------------------------------


def test_load_settings_reads_real_config(settings):
    assert settings.series == "Giggle & Snooze"
    assert settings.min_pictures == 2
    assert settings.max_pictures == 6
    assert "pages_manage_posts" in settings.scopes


def test_load_settings_missing_field_names_it(tmp_path):
    folder = make_root(tmp_path)
    path = folder.root / "config" / "facebook.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["youtube_line_prefix"]
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_settings(folder.root / "config")
    assert "facebook.json" in str(exc.value)
    assert "youtube_line_prefix" in str(exc.value)


def test_compose_message_appends_youtube_link_site_and_hashtags(settings):
    yt_url = "https://www.youtube.com/watch?v=ABC999"
    full = compose_message(
        "Tonight we read The Lantern Bug Parade.", ["#Bedtime", "kids_books"], yt_url, settings
    )
    assert f"Watch the full read-aloud on YouTube: {yt_url}" in full
    assert settings.site_line in full
    assert full.endswith("#Bedtime #kids_books")
    assert format_hashtags(["#one", "two"]) == "#one #two"


# --- validation rules -----------------------------------------------------------------------


def test_good_text_has_no_problems(settings, terms):
    assert problems(settings, terms) == []


def test_message_must_contain_book_title_and_stay_under_limit(settings, terms):
    missing_title = good_text() | {"message": "A lovely bedtime read-aloud for tonight."}
    assert any(
        p.startswith("message:") and BOOK_TITLE in p
        for p in problems(settings, terms, missing_title)
    )

    too_long = good_text() | {"message": BOOK_TITLE + " " + ("cozy " * 500)}
    assert any(
        p.startswith("message:") and str(settings.message_max_chars) in p
        for p in problems(settings, terms, too_long)
    )


def test_links_emails_brackets_cta_and_disallowed_terms_refused_at_once(settings, terms):
    bad = {
        "message": f"{BOOK_TITLE} <script> email me@example.com visit https://example.com and shop now! {terms[0]}",
        "hashtags": ["bad tag!", ""],
        "pages": [1, 1, 99],
    }
    found = problems(settings, terms, bad)
    assert any("'<' or '>'" in p for p in found)
    assert any("email" in p for p in found)
    assert any("link" in p for p in found)
    assert any("shop now" in p for p in found)
    assert any(terms[0] in p for p in found)
    assert any("hashtags:" in p for p in found)
    assert any("must not repeat" in p for p in found)
    assert any("99" in p for p in found)


def test_pages_limits_enforced(settings, terms):
    empty_pages = good_text() | {"pages": []}
    assert any("at least 1" in p for p in problems(settings, terms, empty_pages))

    many_book = make_book()
    many_book["pages"] = [
        {"page_number": i, "title": f"P{i}", "text": "x", "illustration_file": f"page_{i:02d}.png"}
        for i in range(1, 9)
    ]
    too_many = good_text() | {"pages": [1, 2, 3, 4, 5, 6]}
    assert any("at most 5" in p for p in problems(settings, terms, too_many, book=many_book))
    assert default_pages_for(many_book, settings) == [1, 2, 3]


# --- square publication card rendering ------------------------------------------------------


def test_render_post_pictures_creates_square_cover_and_story_jpegs(tmp_path, settings):
    folder = make_root(tmp_path)
    book = make_book()
    folder.book_json.write_text(json.dumps(book), encoding="utf-8")
    paint_book_files(folder, book)

    cards = render_post_pictures(folder, book, [1, 3], settings, folder.root)
    assert [c.name for c in cards] == ["00_cover.jpg", "page_01.jpg", "page_03.jpg"]
    for card in cards:
        assert card.is_file()
        with Image.open(card) as im:
            assert im.size == (settings.picture_px, settings.picture_px)
            assert im.format == "JPEG"


def test_render_post_pictures_supports_titled_print_cover_and_flags_missing(tmp_path, settings):
    folder = make_root(tmp_path)
    book = make_book(cover_style="titled")
    folder.book_json.write_text(json.dumps(book), encoding="utf-8")

    assert "cover_front_print.png" in missing_post_pictures(folder, book, [1])
    with pytest.raises(FacebookError, match="cover_front_print.png"):
        render_post_pictures(folder, book, [1], settings, folder.root)

    paint_book_files(folder, book)
    cards = render_post_pictures(folder, book, [1], settings, folder.root)
    assert len(cards) == 2


# --- records & post_state -------------------------------------------------------------------


def test_records_backup_and_post_state_tracks_youtube_and_picture_changes(tmp_path):
    folder = make_root(tmp_path)
    book = make_book()
    folder.book_json.write_text(json.dumps(book), encoding="utf-8")
    paint_book_files(folder, book)
    fpaths = FacebookPaths(folder)

    assert post_state(fpaths, folder, book) == "none"

    write_text(fpaths, good_text(), keep_backup=True)
    write_text(fpaths, good_text() | {"hashtags": ["updated"]}, keep_backup=True)
    assert fpaths.backup.is_file()
    assert read_text(fpaths.text)["hashtags"] == ["updated"]

    youtube.append_upload(
        YouTubePaths(folder),
        {"video_id": "VID1", "url": "https://www.youtube.com/watch?v=VID1", "state": "uploaded"},
    )
    pic_sha = pictures_sha256(folder, book, [1, 2])
    append_post(
        fpaths,
        {
            "post_id": "999_111",
            "url": post_url("999", "999_111"),
            "youtube_video_id": "VID1",
            "pages": [1, 2],
            "pictures_sha256": pic_sha,
            "state": "published",
        },
    )
    assert post_url("999", "999_111") == "https://www.facebook.com/999/posts/111"
    assert post_state(fpaths, folder, book) == "current"

    # Re-painting page 1 marks post older_cut
    Image.new("RGB", (800, 600), (250, 10, 10)).save(folder.illustrations / "page_01.png")
    assert post_state(fpaths, folder, book) == "older_cut"

    # Restore sha, then upload a new YouTube cut -> older_cut
    entries = read_posts(fpaths)
    entries[-1]["pictures_sha256"] = pictures_sha256(folder, book, [1, 2])
    write_text(fpaths, good_text(), keep_backup=False)
    fpaths.posts.write_text(json.dumps({"posts": entries}), encoding="utf-8")
    assert post_state(fpaths, folder, book) == "current"

    youtube.append_upload(
        YouTubePaths(folder),
        {"video_id": "VID2", "url": "https://www.youtube.com/watch?v=VID2", "state": "uploaded"},
    )
    assert post_state(fpaths, folder, book) == "older_cut"

    mark_checked(fpaths, "999_111", "2026-11-28T07:00:00+00:00")
    assert last_post(fpaths)["checked_at"] == "2026-11-28T07:00:00+00:00"
    mark_not_found(fpaths, "999_111", "2026-11-28T08:00:00+00:00")
    assert post_state(fpaths, folder, book) == "not_found"


# --- MCP server & Codex retry loop ----------------------------------------------------------


def _server_args(command: list[str]) -> list[str]:
    prefix = "mcp_servers.kiddo.args="
    setting = next(c for c in command if c.startswith(prefix))
    return json.loads(setting[len(prefix) :])


class FakeCodex:
    def __init__(self, payloads: list[dict | None]):
        self.payloads = list(payloads)
        self.commands: list[list[str]] = []

    def __call__(self, command, log_path, timeout_s=300, on_event=None, max_refused_saves=5):
        self.commands.append(command)
        args = facebook_mcp.parse_args(_server_args(command)[2:])
        tools = facebook_mcp.build_tools(args)
        payload = self.payloads.pop(0) if self.payloads else None
        events = []
        if payload is not None:
            result = tools.save_facebook_text(**payload)
            events.append(AgentEvent("tool-result", tool="save_facebook_text", data=result))
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("{}\n", encoding="utf-8")
        reason = "" if payload is not None else "agent exited with status 1"
        return AgentResult(ok=not reason, events=events, log_path=log_path, reason=reason)


def test_mcp_server_exposes_only_save_facebook_text_and_limits_saves(tmp_path):
    folder = make_root(tmp_path)
    out = tmp_path / "out.json"
    args = facebook_mcp.parse_args(
        ["--book-json", str(folder.book_json), "--out", str(out), "--root", str(folder.root)]
    )
    tools = facebook_mcp.build_tools(args)
    server = facebook_mcp.create_server(tools)
    assert [t.name for t in server._tool_manager.list_tools()] == ["save_facebook_text"]

    title = load_json(folder.book_json)["metadata"]["title"]
    for _ in range(3):
        assert not tools.save_facebook_text("wrong", [], [])["saved"]
    limit_reply = tools.save_facebook_text(f"Read {title} tonight.", ["#bedtime"], [1, 2])
    assert not limit_reply["saved"]
    assert "save limit" in limit_reply["errors"][0]


def test_write_facebook_text_feeds_errors_and_writes_on_retry(tmp_path):
    folder = make_root(tmp_path)
    title = load_json(folder.book_json)["metadata"]["title"]
    bad = {"message": "Buy now at https://bad.com", "hashtags": ["kids"], "pages": [1]}
    good = {
        "message": f"Snuggle up with {title} and peek at the opening pages.",
        "hashtags": ["#BedtimeStories", "readaloud"],
        "pages": [1, 2],
    }
    fake = FakeCodex([bad, good])
    outcome = facebook.write_facebook_text(
        folder, folder.root, force=False, provider=fake, binary=Path("/fake/codex")
    )
    assert outcome.status == "written"
    assert outcome.attempts == 2
    assert "The last attempt was refused" in fake.commands[1][-1]
    saved = read_text(FacebookPaths(folder).text)
    assert saved["hashtags"] == ["BedtimeStories", "readaloud"]
    assert saved["written_by"] == "codex"

    with pytest.raises(FacebookError, match="--force"):
        facebook.write_facebook_text(
            folder, folder.root, force=False, provider=FakeCodex([good]), binary=Path("/fake/codex")
        )

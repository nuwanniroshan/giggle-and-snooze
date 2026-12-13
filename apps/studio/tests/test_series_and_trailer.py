"""Tests for Series Bible cast pinning, trailer capture ranking, and drama YouTube audience."""

from __future__ import annotations

from PIL import Image

from tests.helpers import ROOT
from video_pipeline.contract import load_voice_actors
from video_pipeline.credits import COVER_OPEN_SECONDS
from video_pipeline.dramatize import cast_book_characters
from video_pipeline.series import apply_series_defaults, load_series, series_voice_overrides
from video_pipeline.trailer_capture import (
    TrailerCandidate,
    build_contact_sheet,
    score_candidate,
    strip_letterbox,
)
from video_pipeline.youtube import made_for_kids_for
from video_pipeline.youtube_api import video_body


def test_detective_williams_series_pins_core_cast_and_allows_guests():
    series = load_series("detective-williams", ROOT)
    assert series is not None
    assert series["made_for_kids"] is False
    assert series["include_credits"] is False

    book = {
        "metadata": {"title": "Test Case", "series": "detective-williams"},
        "style_bible": {
            "characters": [
                {"name": "Mr. Chen", "look": "Friendly comic shop owner with wire glasses."}
            ]
        },
        "pages": [{"page_number": 1, "text": '"Look!" said Williams.', "prompt": "Scene."}],
    }
    enriched = apply_series_defaults(book, "detective-williams", ROOT)
    names = [c["name"] for c in enriched["style_bible"]["characters"]]
    assert "Williams" in names
    assert "Linda" in names
    assert "Jack" in names
    assert "Mr. Chen" in names

    overrides = series_voice_overrides(enriched, ROOT)
    assert overrides["Williams"]["actor_key"] == "char_hero_boy"
    assert overrides["Linda"]["actor_key"] == "char_hero_girl"
    assert overrides["Jack"]["actor_key"] == "char_playful"

    actors = load_voice_actors(ROOT / "config" / "voice_actors.json")
    cast, char_to_speaker = cast_book_characters(enriched, actors)
    assert cast[char_to_speaker["Williams"]]["actor_key"] == "char_hero_boy"
    assert cast[char_to_speaker["Linda"]]["actor_key"] == "char_hero_girl"
    assert cast[char_to_speaker["Jack"]]["actor_key"] == "char_playful"
    assert "Mr. Chen" in char_to_speaker


def test_trailer_candidate_scoring_prefers_matching_official_trailer():
    query = "Spider-Man Brand New Day official trailer"
    exact = TrailerCandidate(
        "a", "SPIDER-MAN: BRAND NEW DAY - Official Trailer", "https://y/a", 150.0, 500_000, "Sony Pictures"
    )
    other_movie = TrailerCandidate(
        "b", "Spider-Man: Beyond the Spider-Verse - Official Trailer", "https://y/b", 180.0, 20_000_000, "Sony Pictures"
    )
    reaction = TrailerCandidate(
        "c", "Spider-Man Brand New Day Official Trailer REACTION & Breakdown", "https://y/c", 160.0, 2_000_000, "FanChannel"
    )
    short = TrailerCandidate(
        "d", "Spider-Man Brand New Day Trailer #shorts", "https://y/d", 20.0, 9_000_000, "Clips"
    )
    assert score_candidate(exact, query) > score_candidate(other_movie, query)
    assert score_candidate(exact, query) > score_candidate(reaction, query)
    assert score_candidate(exact, query) > score_candidate(short, query)


def test_made_for_kids_configurable_and_minimal_drama_intro():
    assert COVER_OPEN_SECONDS == 4.0
    assert made_for_kids_for({"metadata": {"title": "Legacy"}}) is True
    assert made_for_kids_for({"metadata": {"title": "Drama", "made_for_kids": False}}) is False

    body_drama = video_body({"title": "T", "tags": []}, "Desc", "24", "en", made_for_kids=False)
    assert body_drama["status"]["selfDeclaredMadeForKids"] is False
    body_kids = video_body({"title": "T", "tags": []}, "Desc", "27", "en")
    assert body_kids["status"]["selfDeclaredMadeForKids"] is True


def test_strip_letterbox_and_contact_sheet(tmp_path):
    # Create a 1280x720 image with 100px black bars top and bottom, bright middle
    im = Image.new("RGB", (1280, 720), (0, 0, 0))
    middle = Image.new("RGB", (1280, 520), (220, 120, 60))
    im.paste(middle, (0, 100))

    cleaned = strip_letterbox(im)
    assert cleaned.size == (1280, 720)
    # Top row should no longer be black after stripping letterbox
    assert cleaned.getpixel((640, 10))[0] > 150

    f1 = tmp_path / "c1.png"
    cleaned.save(f1)
    sheet = build_contact_sheet([(f1, 12.5)], tmp_path / "sheet.png", cols=2, tile_size=(160, 90))
    assert sheet.is_file()
    with Image.open(sheet) as sh:
        assert sh.size == (320, 90)

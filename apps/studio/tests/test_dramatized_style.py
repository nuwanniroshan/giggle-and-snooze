"""Spec 034: tests for book styles (`read_aloud` vs `dramatized`), predefined voice actors,
multi-character script generation, dramatized timeline, and movie-style scrolling credits."""

from __future__ import annotations

import json

import pytest

from tests.helpers import ROOT
from video_pipeline.contract import DRAMATIZED_STYLE, load_voice_actors, validate_script
from video_pipeline.credits import (
    build_credit_blocks,
    credits_card_timings,
    credits_duration_seconds,
    render_cover_card,
    render_credit_block_card,
    render_credits_roll_image,
    render_logo_card,
    render_title_credit_card,
    resolve_logo_path,
)
from video_pipeline.drafts import DraftError, DraftStore
from video_pipeline.dramatize import OFFICIAL_BOOKS_URL, build_dramatized_script
from video_pipeline.sound_library import DEFAULT_ROOT, build_cues, load_library
from video_pipeline.synthesize_voices import load_voice_config, plan_jobs
from video_pipeline.timeline import build_sections, load_render_config, section_times


def _sample_story_book() -> dict:
    return {
        "metadata": {
            "title": "The Whispering Lantern",
            "subtitle": "A Forest Adventure",
            "author": "Giggle & Snooze",
            "book_style": DRAMATIZED_STYLE,
            "illustrator": "Giggle & Snooze Art",
        },
        "characters": [
            {"name": "Pip", "look": "A tiny curious mouse with a red scarf", "description": "A tiny curious mouse with a red scarf"},
            {"name": "Grandpa Owl", "look": "A wise old owl with spectacles", "description": "A wise old owl with spectacles"},
            {"name": "Barnaby", "look": "A gentle rumbling bear", "description": "A gentle rumbling bear"},
        ],
        "pages": [
            {
                "page_number": 1,
                "title": "The Glow",
                "text": 'Pip spotted a golden lantern. "Look at that light!" said Pip.',
                "prompt": "Tiny mouse spotting a lantern in a twilight forest.",
            },
            {
                "page_number": 2,
                "title": "Wise Advice",
                "text": '"Follow it softly," whispered Grandpa Owl from the oak branch.',
                "prompt": "Wise owl on an oak branch.",
            },
            {
                "page_number": 3,
                "title": "A Friendly Bear",
                "text": '"May I come too?" asked Barnaby with a warm smile.',
                "prompt": "Friendly bear waving beside a path.",
            },
            {
                "page_number": 4,
                "title": "Lantern Meadow",
                "text": 'They danced among fireflies. "This is wonderful!" cheered Pip.',
                "prompt": "Fireflies glowing over a meadow.",
            },
            {
                "page_number": 5,
                "title": "Sleepy Stars",
                "text": "Under the silver moon, every friend yawned and drifted off to sleep.",
                "prompt": "Friends sleeping under starry sky.",
            },
        ],
    }


def test_voice_actors_config_matches_supported_voices():
    actors = load_voice_actors(ROOT / "config" / "voice_actors.json")
    vcfg = load_voice_config(ROOT / "config" / "voices.json")
    assert "storyteller" in actors
    assert len(actors) >= 6
    for role, member in actors.items():
        assert member["voice"] in vcfg.supported_voices, f"{role}: unsupported voice {member['voice']}"
        assert member["actor"].strip()


def test_draft_store_persists_book_style_into_created_book(tmp_path):
    store = DraftStore(root=ROOT, books_dir=tmp_path / "books")
    idea = {"title": "Moonlight Train", "premise": "A cozy train.", "age_range": "3-6", "lesson": "Kindness"}
    with pytest.raises(DraftError):
        store.new_draft(idea, 5, "Giggle & Snooze", book_style="invalid_style")

    draft = store.new_draft(idea, 5, "Giggle & Snooze", state="ready", book_style=DRAMATIZED_STYLE)
    assert draft["book_style"] == DRAMATIZED_STYLE

    book = _sample_story_book()
    book["metadata"]["title"] = "Moonlight Train"
    store.update(draft["id"], state="ready", book=book)
    slug = store.create_book(draft["id"])
    created = json.loads((tmp_path / "books" / slug / "book.json").read_text(encoding="utf-8"))
    assert created["metadata"]["book_style"] == DRAMATIZED_STYLE


def test_build_dramatized_script_casts_characters_and_validates():
    book = _sample_story_book()
    actors = load_voice_actors(ROOT / "config" / "voice_actors.json")
    script = build_dramatized_script(book, actors)

    assert script["style"] == DRAMATIZED_STYLE
    assert script["intro"]["lines"] == []
    assert script["outro"]["lines"] == []
    assert script["credits"]["website_url"] == OFFICIAL_BOOKS_URL
    assert "storyteller" in script["cast"]
    # Distinct voice actors cast for Pip, Grandpa Owl, and Barnaby
    assert len(script["cast"]) >= 4

    # Page 1 should have narrator line + Pip dialogue line
    p1_roles = [(line["speaker"], line["role"]) for line in script["pages"][0]["lines"]]
    assert any(role == "narration" and spk == "storyteller" for spk, role in p1_roles)
    assert any(role == "dialogue" and spk != "storyteller" for spk, role in p1_roles)

    errors = validate_script(script, book, terms=["scary"])
    assert errors == []


def test_plan_jobs_supports_dramatized_cast_and_skips_empty_bookends():
    book = _sample_story_book()
    actors = load_voice_actors(ROOT / "config" / "voice_actors.json")
    script = build_dramatized_script(book, actors)
    vcfg = load_voice_config(ROOT / "config" / "voices.json")

    jobs = plan_jobs(script, vcfg, prons={})
    tracks = {j.track for j in jobs}
    assert "intro" not in tracks
    assert "outro" not in tracks
    assert tracks == {f"page-{i:02d}" for i in range(1, 6)}
    speakers = {j.speaker for j in jobs}
    assert "storyteller" in speakers
    assert len(speakers) >= 4


def test_dramatized_timeline_opens_with_logo_and_ends_with_credits_and_continuous_music():
    book = _sample_story_book()
    actors = load_voice_actors(ROOT / "config" / "voice_actors.json")
    script = build_dramatized_script(book, actors)
    script["intro"]["music"] = "piano_calm"
    for p in script["pages"]:
        p["music"] = "piano_calm"
    script["outro"]["music"] = "piano_calm"

    cfg = load_render_config(ROOT / "config" / "render.json")
    timings = {
        f"page-{i:02d}": {
            "duration": 3.0,
            "lines": [{"speaker": "storyteller", "text": "Hello.", "start": 0.0, "end": 2.5}],
        }
        for i in range(1, 6)
    }
    sections = build_sections(script, timings, cfg, cover_open_frames=90, credits_frames=420)
    assert sections[0].name == "cover-open"
    assert sections[0].kind == "cover_open"
    assert sections[0].picture == "cover_front"
    assert sections[-1].name == "credits"
    assert sections[-1].kind == "credits"
    assert [s.name for s in sections[1:-1]] == [f"page-{i:02d}" for i in range(1, 6)]

    # Music should run as one seamless cue from cover-open through credits
    lib = load_library(DEFAULT_ROOT)
    times = section_times(sections, cfg)
    cues = build_cues(script, sections, times, lib)
    assert len(cues) == 1
    assert cues[0].sound.name == "piano_calm"
    assert cues[0].start == 0.0
    assert cues[0].end == times[-1][1]


def test_movie_credits_blocks_roll_image_and_logo_cards():
    book = _sample_story_book()
    actors = load_voice_actors(ROOT / "config" / "voice_actors.json")
    script = build_dramatized_script(book, actors)

    blocks = build_credit_blocks(book, script)
    headings = [b.heading for b in blocks]
    assert "STORY & WRITING" in headings
    assert "CREATIVE DIRECTION" in headings
    assert "ILLUSTRATION & ANIMATION" in headings
    assert "VOICE CAST" in headings
    assert "MUSIC & SOUND DESIGN" in headings

    cast_block = next(b for b in blocks if b.heading == "VOICE CAST")
    assert any(role == "Narrator" and actor == "Clara Vance" for role, actor in cast_block.rows)
    assert len(cast_block.rows) >= 4

    logo_path = resolve_logo_path(ROOT)
    cfg = load_render_config(ROOT / "config" / "render.json")
    cover_fallback = render_cover_card(None, cfg, fallback_title="The Whispering Lantern", root=ROOT)
    assert cover_fallback.size == (cfg.width, cfg.height)
    assert cover_fallback.mode == "RGB"

    title_bg, title_overlay = render_title_credit_card(book, script, size=(640, 360), root=ROOT)
    assert title_bg.size == (640, 360)
    assert title_overlay.size == (640, 360)

    card_bg, card_overlay, _art = render_credit_block_card(cast_block, None, size=(640, 360), root=ROOT)
    assert card_bg.size == (640, 360)
    assert card_overlay.size == (640, 360)

    timings = credits_card_timings(book, script, width=640, height=360, root=ROOT)
    assert timings[0][0] == "title"
    assert timings[-1][0] == "logo"
    assert [t[0] for t in timings] == ["title", "cast", "crew", "logo"]

    open_card = render_logo_card(logo_path, size=(640, 360), website_url=None, root=ROOT)
    assert open_card.size == (640, 360)
    assert open_card.mode == "RGB"

    close_card = render_logo_card(logo_path, size=(640, 360), website_url=OFFICIAL_BOOKS_URL, root=ROOT)
    assert close_card.size == (640, 360)

    roll = render_credits_roll_image(book, script, width=640, root=ROOT)
    assert roll.width == 640
    assert roll.height > 300
    assert credits_duration_seconds(book, script, width=640, height=360, root=ROOT) >= 12.5


def test_studio_character_voices_save_sync_and_preview(tmp_path):
    import json

    import numpy as np
    from starlette.testclient import TestClient

    from video_pipeline.dramatize import cast_book_characters
    from video_pipeline.studio import books as sb
    from video_pipeline.studio.app import create_app
    from video_pipeline.studio.jobs import JobRunner

    books_dir = tmp_path / "books"
    slug = "lantern-in-the-oak"
    book_dir = books_dir / slug
    book_dir.mkdir(parents=True)
    book = _sample_story_book()
    (book_dir / "book.json").write_text(json.dumps(book, indent=2), encoding="utf-8")

    # Pre-create an episode_script.json so we also verify cast syncing
    actors = load_voice_actors(ROOT / "config" / "voice_actors.json")
    script = build_dramatized_script(book, actors)
    (book_dir / "episode").mkdir(parents=True)
    (book_dir / "episode" / "episode_script.json").write_text(
        json.dumps(script, indent=2), encoding="utf-8"
    )

    paths = sb.StudioPaths(root=ROOT, custom_books_dir=books_dir)
    runner = JobRunner(tmp_path / "jobs")
    app = create_app(paths, runner=runner, port=7001)
    studio = app.state.studio

    class FakeVoice:
        sample_rate = 24000

        def synthesize(self, text, voice, seed, speed=1.0, sentence_pause=0.25, clause_pause=0.1):
            return np.zeros(2400, dtype=np.float32)

    studio.preview_voice_factory = FakeVoice
    origin = {"Origin": "http://127.0.0.1:7001"}

    with TestClient(app, base_url="http://127.0.0.1:7001") as client:
        # 1. Story page links to the dedicated Voices page
        story = client.get(f"/books/{slug}")
        assert story.status_code == 200
        assert f"/books/{slug}/voices" in story.text

        # 2. Dedicated Voice settings page renders characters + stackable audio effects
        page = client.get(f"/books/{slug}/voices")
        assert page.status_code == 200
        assert "Character Voice Studio" in page.text
        assert "Narrator" in page.text
        assert "Barnaby" in page.text
        assert "Pip" in page.text
        assert "Robotic" in page.text
        assert "Echo" in page.text

        # 3. Save custom voice settings + multiple stacked effects for Pip
        resp = client.post(
            f"/books/{slug}/characters/voices",
            headers=origin,
            follow_redirects=False,
            data={
                "voice_count": "2",
                "char_name_0": "Narrator",
                "actor_key_0": "storyteller",
                "voice_0": "af_sarah",
                "speed_0": "0.90",
                "pitch_0": "0.0",
                "sentence_pause_0": "0.42",
                "clause_pause_0": "0.18",
                "effects_0": ["warm"],
                "char_name_1": "Pip",
                "actor_key_1": "char_playful",
                "voice_1": "kid_leo",
                "speed_1": "1.08",
                "pitch_1": "0.0",
                "sentence_pause_1": "0.26",
                "clause_pause_1": "0.12",
                "effects_1": ["robotic", "echo"],
            },
        )
        assert resp.status_code == 303
        assert resp.headers["location"].endswith("/voices?voices=saved")

        # Verify persisted in book.json and honored by cast_book_characters()
        saved_book = json.loads((book_dir / "book.json").read_text(encoding="utf-8"))
        cv = saved_book["metadata"]["character_voices"]
        assert cv["Narrator"]["voice"] == "af_sarah"
        assert cv["Narrator"]["effects"] == ["warm"]
        assert cv["Pip"]["voice"] == "kid_leo"
        assert cv["Pip"]["speed"] == 1.08
        assert cv["Pip"]["effects"] == ["robotic", "echo"]

        cast, c2s = cast_book_characters(saved_book, actors)
        assert cast["storyteller"]["voice"] == "af_sarah"
        assert cast["storyteller"]["effects"] == ["warm"]
        assert cast[c2s["Pip"]]["voice"] == "kid_leo"
        assert cast[c2s["Pip"]]["speed"] == 1.08
        assert cast[c2s["Pip"]]["effects"] == ["robotic", "echo"]

        # Verify synced into existing episode_script.json
        synced_script = json.loads(
            (book_dir / "episode" / "episode_script.json").read_text(encoding="utf-8")
        )
        assert synced_script["cast"]["storyteller"]["voice"] == "af_sarah"
        assert synced_script["cast"]["storyteller"]["effects"] == ["warm"]
        pip_member = next(
            m for m in synced_script["cast"].values() if m.get("name") == "Pip"
        )
        assert pip_member["voice"] == "kid_leo"
        assert pip_member["speed"] == 1.08
        assert pip_member["effects"] == ["robotic", "echo"]

        # 4. Live voice preview applies stacked effects and returns a valid WAV clip
        prev = client.post(
            f"/books/{slug}/characters/preview-voice",
            headers=origin,
            json={
                "voice": "kid_leo",
                "speed": 1.08,
                "pitch_semitones": 0.0,
                "sentence_pause": 0.26,
                "clause_pause": 0.12,
                "effects": ["robotic", "echo"],
                "text": "Look at that lantern!",
            },
        )
        assert prev.status_code == 200
        assert prev.headers["content-type"] == "audio/wav"
        assert prev.content[:4] == b"RIFF"


def test_voice_fx_chain_applies_all_effects_and_changes_synthesis_clip_key():
    import numpy as np
    import pytest

    from video_pipeline.synthesize_voices import load_voice_config, plan_jobs
    from video_pipeline.voice_fx import VALID_EFFECT_IDS, apply_voice_effects, normalize_effects

    sr = 24000
    t = np.arange(sr // 2, dtype=np.float32) / sr
    tone = (0.35 * np.sin(2 * np.pi * 240.0 * t)).astype(np.float32)

    for eid in VALID_EFFECT_IDS:
        out = apply_voice_effects(tone, sr, [eid])
        assert out.dtype == np.float32
        assert len(out) >= len(tone)
        assert float(np.max(np.abs(out))) <= 1.0

    stacked = apply_voice_effects(tone, sr, ["robotic", "echo", "reverb"])
    assert len(stacked) > len(tone)
    assert float(np.max(np.abs(stacked))) <= 1.0

    with pytest.raises(ValueError, match="unknown voice effect"):
        normalize_effects(["not_a_real_effect"])

    # Clip key changes when effects are added to a cast member
    book = _sample_story_book()
    actors = load_voice_actors(ROOT / "config" / "voice_actors.json")
    vcfg = load_voice_config(ROOT / "config" / "voices.json")
    s_plain = build_dramatized_script(book, actors)
    s_fx = build_dramatized_script(book, actors)
    s_fx["cast"]["storyteller"]["effects"] = ["warm", "reverb"]

    j_plain = {j.line_id: j for j in plan_jobs(s_plain, vcfg, {})}
    j_fx = {j.line_id: j for j in plan_jobs(s_fx, vcfg, {})}
    narration_id = next(lid for lid, j in j_plain.items() if j.speaker == "storyteller")
    assert j_plain[narration_id].key != j_fx[narration_id].key
    assert j_fx[narration_id].effects == ("warm", "reverb")


def test_dramatized_closing_scene_extends_40_percent_without_credits():
    from video_pipeline.timeline import CLOSING_SCENE_SCALE

    book = _sample_story_book()
    actors = load_voice_actors(ROOT / "config" / "voice_actors.json")
    script = build_dramatized_script(book, actors)
    cfg = load_render_config(ROOT / "config" / "render.json")
    timings = {
        f"page-{i:02d}": {
            "duration": 4.0,
            "lines": [{"speaker": "storyteller", "text": "Hello.", "start": 0.0, "end": 3.5}],
        }
        for i in range(1, 6)
    }
    sections = build_sections(script, timings, cfg, cover_open_frames=90, credits_frames=0)
    assert sections[-1].name == "page-05"
    regular_frames = sections[-2].frames
    closing_frames = sections[-1].frames
    assert closing_frames == round(regular_frames * CLOSING_SCENE_SCALE)
    assert sections[-1].camera.frames == closing_frames


def test_dramatized_closing_scene_adds_ending_music_when_missing():
    from video_pipeline import render_episode as re_ep

    book = _sample_story_book()
    actors = load_voice_actors(ROOT / "config" / "voice_actors.json")
    script = build_dramatized_script(book, actors)
    cfg = load_render_config(ROOT / "config" / "render.json")
    timings = {
        f"page-{i:02d}": {
            "duration": 3.0,
            "lines": [{"speaker": "storyteller", "text": "Hello.", "start": 0.0, "end": 2.5}],
        }
        for i in range(1, 6)
    }
    sections = build_sections(script, timings, cfg, cover_open_frames=90, credits_frames=0)
    times = section_times(sections, cfg)
    lib = load_library(DEFAULT_ROOT)

    # No music in script -> closing scene automatically gets credits_theme
    added = re_ep._dramatized_closing_music_cues(book, script, sections, times, lib, [])
    assert len(added) == 1
    assert added[0].sound.name == "credits_theme"
    assert added[0].start == times[-1][0]
    assert added[0].end == times[-1][1]

    # Explicit metadata.closing_music override is honored
    book_override = {**book, "metadata": {**book["metadata"], "closing_music": "piano_calm"}}
    added_override = re_ep._dramatized_closing_music_cues(
        book_override, script, sections, times, lib, []
    )
    assert len(added_override) == 1
    assert added_override[0].sound.name == "piano_calm"

    # Existing music already covering closing scene -> no duplicate music track stacked
    already = re_ep._dramatized_closing_music_cues(book, script, sections, times, lib, added)
    assert already == []

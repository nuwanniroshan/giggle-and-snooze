"""Spec 034: tests for the reusable sound library, local generation, voice-aware music ducking,
and automatic per-book sound direction."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from video_pipeline.episode_tools import write_atomic
from video_pipeline.file_hash import script_sha256
from video_pipeline.frames import apply_ducking, compute_voice_envelope, mix_master
from video_pipeline.library import BookFolder, sound_library_dir_for
from video_pipeline.sound_direction import (
    SoundDirectionConfig,
    SoundDirectionTools,
    SoundPlan,
    direct_book,
    resolve_sound_plan,
    sound_plan_errors,
)
from video_pipeline.sound_gen import (
    GenerationRequest,
    ProceduralSoundGenerator,
    generate_and_register,
    seed_starter_library,
)
from video_pipeline.sound_library import (
    DEFAULT_ROOT,
    build_cues,
    check_library,
    load_combined_library,
    match_sounds,
    register_sound,
    render_beds,
)
from video_pipeline.timeline import (
    AudioSettings,
    BackdropSettings,
    CaptionStyle,
    MotionSettings,
    RenderConfig,
    Section,
    VideoSettings,
    section_times,
    total_frames,
)


def _sample_book_and_script(root: Path, slug: str = "tiny-owl") -> BookFolder:
    books_dir = root / "books"
    folder = BookFolder(slug, root=root, books_dir=books_dir)
    folder.episode_dir.mkdir(parents=True, exist_ok=True)
    book = {
        "metadata": {"title": "The Tiny Owl", "author": "Test"},
        "style_bible": {"style_prompt_prefix": "warm watercolor"},
        "pages": [
            {
                "page_number": 1,
                "title": "Morning Woods",
                "text": "Pip tiptoed through the forest leaves in the bright morning.",
                "prompt": "A little owl walking among sunny forest trees and rustling leaves.",
            },
            {
                "page_number": 2,
                "title": "The Pond",
                "text": "Splash went the water drop in the shiny stream.",
                "prompt": "A clear forest stream with ripples and water splash.",
            },
            {
                "page_number": 3,
                "title": "Magic Star",
                "text": "A magic star began to sparkle in the dark sky.",
                "prompt": "Starlight twinkling over a quiet meadow at night.",
            },
            {
                "page_number": 4,
                "title": "Dusk Meadow",
                "text": "A soft breeze rustled the tall grass as evening came.",
                "prompt": "Warm sunset meadow with swaying grass and soft wind.",
            },
            {
                "page_number": 5,
                "title": "Goodnight",
                "text": "Pip snuggled under a warm blanket under the moon. Goodnight.",
                "prompt": "Cozy nest under moonlight with sleepy owl.",
            },
        ],
    }
    script = {
        "book_title": "The Tiny Owl",
        "intro": {
            "lines": [
                {"speaker": "storyteller", "role": "narrator", "text": "Welcome to storytime."},
                {"speaker": "kid_older", "role": "kid", "text": "Yay, let's read!"},
            ]
        },
        "pages": [
            {
                "page_number": p["page_number"],
                "lines": [{"speaker": "storyteller", "role": "narrator", "text": p["text"]}],
            }
            for p in book["pages"]
        ],
        "outro": {
            "lines": [
                {"speaker": "storyteller", "role": "narrator", "text": "Sweet dreams everyone."},
                {"speaker": "kid_younger", "role": "kid", "text": "Goodnight!"},
                {"speaker": "kid_older", "role": "kid", "text": "See you tomorrow!"},
            ]
        },
    }
    write_atomic(folder.book_json, book)
    write_atomic(folder.script_path, script)
    # Minimal config folder for disallowed terms
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "disallowed_terms.txt").write_text("scary\nmonster\n", encoding="utf-8")
    return folder


def _render_cfg() -> RenderConfig:
    return RenderConfig(
        width=1920,
        height=1080,
        fps=30,
        upscale=2,
        lead_in=0.5,
        hold=0.5,
        transition=0.5,
        transition_style="slideleft",
        back_cover_seconds=1.0,
        motion=MotionSettings(1.08, 1.1, 0.03, 1.0, 1.2, 1.15, 1.0),
        backdrop=BackdropSettings(30.0, 0.5),
        captions=CaptionStyle(48, 44, 2, 0.6, 48, 24, "Georgia", "Times"),
        audio=AudioSettings(
            peak_dbfs=-1.0,
            sfx_gain_db=-6.0,
            ambience_gain_db=-20.0,
            music_gain_db=-16.0,
            music_duck_db=-12.0,
            music_fade=1.0,
            duck_attack_s=0.1,
            duck_release_s=0.2,
            ambience_duck_db=-4.0,
        ),
        video=VideoSettings(18, "medium", "192k", 8000),
    )


# --- 1. Reusable external library & semantic matching ---------------------------------------


def test_register_overlay_and_check_library(tmp_path):
    user_root = tmp_path / "sound_library"
    tone = np.sin(2 * np.pi * 440.0 * np.arange(8000) / 8000).astype(np.float32) * 0.5
    sound = register_sound(
        user_root,
        name="custom_lullaby",
        kind="music",
        audio=tone,
        sample_rate=8000,
        title="Custom Bedtime Lullaby",
        moods=["sleepy", "bedtime"],
        tags=["lullaby", "celesta"],
        energy="sleepy",
        source_prompt="warm sleepy bedtime lullaby",
    )
    assert sound.file.is_file()
    assert check_library(user_root) == []

    combined = load_combined_library(DEFAULT_ROOT, user_root)
    assert "custom_lullaby" in combined.sounds
    assert combined.get("custom_lullaby").source_layer == "library"
    assert combined.get("rain_soft").source_layer == "builtin"


def test_match_sounds_uses_synonyms_for_reuse(tmp_path):
    user_root = tmp_path / "sound_library"
    seed_starter_library(user_root, backend="procedural", sample_rate=8000)
    combined = load_combined_library(DEFAULT_ROOT, user_root)

    matches = match_sounds(combined, "music", "peaceful snooze bedtime slumber")
    assert matches
    assert matches[0][0].name == "lullaby_warm"
    assert matches[0][1] >= 0.45

    sfx_matches = match_sounds(combined, "sfx", "tiptoe walking softly")
    assert sfx_matches
    assert sfx_matches[0][0].name == "footsteps_tiptoe"


def test_sound_library_dir_lives_next_to_books(tmp_path):
    books_dir = tmp_path / "my-library" / "books"
    assert sound_library_dir_for(books_dir) == tmp_path / "my-library" / "sound_library"


# --- 2. Local procedural audio generator & seeding ------------------------------------------


@pytest.mark.parametrize("kind,prompt,seconds", [
    ("music", "gentle warm bedtime lullaby celesta", 4.0),
    ("music", "playful whimsical pizzicato bounce", 4.0),
    ("sfx", "magical sparkle twinkle chime", 1.2),
    ("sfx", "soft tiptoe footsteps", 1.2),
    ("sfx", "gentle water splash puddle", 1.0),
    ("ambience", "soft night wind breeze", 3.0),
])
def test_procedural_generator_outputs_valid_audio(kind, prompt, seconds):
    gen = ProceduralSoundGenerator()
    res = gen.generate(
        GenerationRequest(
            name="test_clip",
            kind=kind,
            prompt=prompt,
            seconds=seconds,
            sample_rate=8000,
        )
    )
    assert res.generator == "procedural"
    assert res.audio.dtype == np.float32
    assert res.audio.ndim == 1
    assert abs(len(res.audio) - round(seconds * 8000)) <= 2
    assert float(np.max(np.abs(res.audio))) > 0.1
    assert float(np.max(np.abs(res.audio))) <= 1.0


def test_seed_starter_library_is_idempotent(tmp_path):
    user_root = tmp_path / "sound_library"
    first = seed_starter_library(user_root, backend="procedural", sample_rate=8000)
    assert len(first) >= 10
    assert check_library(user_root) == []
    second = seed_starter_library(user_root, backend="procedural", sample_rate=8000)
    assert second == []


# --- 3. Music cues, voice-aware ducking, and script_sha256 stability ------------------------


def test_music_cues_merge_across_consecutive_sections_and_back_cover(tmp_path):
    user_root = tmp_path / "sound_library"
    generate_and_register(
        user_root,
        name="lullaby_warm",
        kind="music",
        prompt="warm bedtime lullaby",
        seconds=2.0,
        sample_rate=8000,
        backend="procedural",
    )
    lib = load_combined_library(DEFAULT_ROOT, user_root)
    script = {
        "intro": {"lines": [], "music": "lullaby_warm"},
        "pages": [
            {"page_number": 1, "lines": [], "music": "lullaby_warm"},
            {"page_number": 2, "lines": [], "music": "lullaby_warm"},
        ],
        "outro": {"lines": [], "music": "lullaby_warm"},
    }
    sections = [
        Section("intro", "intro", "cover", 90, track="intro"),
        Section("page-01", "page", "p1", 90, track="page-01"),
        Section("page-02", "page", "p2", 90, track="page-02"),
        Section("back-cover", "beat", "back", 30, track=None),
        Section("outro", "outro", "outro", 90, track="outro"),
    ]
    times = [(0.0, 3.0), (3.0, 6.0), (6.0, 9.0), (9.0, 10.0), (10.0, 13.0)]
    cues = build_cues(script, sections, times, lib)
    assert len(cues) == 1
    assert cues[0].sound.name == "lullaby_warm"
    assert cues[0].start == 0.0
    assert cues[0].end == 13.0


def test_voice_ducking_attenuates_music_during_speech_and_blooms_in_pauses():
    sr = 8000
    n = sr * 6  # 6 seconds: 0-2s silence, 2-4s speech, 4-6s silence
    t = np.arange(n) / sr
    voice = np.zeros(n, dtype=np.float64)
    voice[sr * 2 : sr * 4] = 0.25 * np.sin(2 * np.pi * 300.0 * t[sr * 2 : sr * 4])
    music = 0.1 * np.sin(2 * np.pi * 220.0 * t)

    env = compute_voice_envelope(voice, sr, attack_s=0.1, release_s=0.2)
    ducked = apply_ducking(music, env, duck_db=-12.0)

    rms_before = float(np.sqrt(np.mean(ducked[:sr] ** 2)))
    rms_during = float(np.sqrt(np.mean(ducked[int(sr * 2.5) : int(sr * 3.5)] ** 2)))
    rms_after = float(np.sqrt(np.mean(ducked[int(sr * 5.0) :] ** 2)))

    # Music should drop significantly during speech (~12 dB = 4x lower amplitude)
    assert rms_during < rms_before * 0.4
    # And bloom back up during the trailing pause
    assert rms_after > rms_during * 2.0


def test_mix_master_with_rendered_beds_stays_within_peak_limit(tmp_path):
    cfg = _render_cfg()
    sr = 8000
    user_root = tmp_path / "sound_library"
    sound = generate_and_register(
        user_root,
        name="lullaby_warm",
        kind="music",
        prompt="warm bedtime lullaby",
        seconds=2.0,
        sample_rate=sr,
        backend="procedural",
    )
    lib = load_combined_library(DEFAULT_ROOT, user_root)
    script = {
        "intro": {"lines": [], "music": "lullaby_warm"},
        "pages": [{"page_number": 1, "lines": [], "music": "lullaby_warm"}],
        "outro": {"lines": [], "music": "lullaby_warm"},
    }
    sections = [
        Section("intro", "intro", "cover", 60, track="intro"),
        Section("page-01", "page", "p1", 60, track="page-01"),
        Section("outro", "outro", "outro", 60, track="outro"),
    ]
    times = section_times(sections, cfg)
    cues = build_cues(script, sections, times, lib)
    length = round(total_frames(sections, cfg) / cfg.fps * sr)
    decoded = {sound.name: ProceduralSoundGenerator().generate(
        GenerationRequest("lullaby_warm", "music", "warm lullaby", 2.0, sr)
    ).audio}
    beds = render_beds(cues, decoded, length, sr, cfg.audio)
    voice_clip = (0.15 * np.sin(2 * np.pi * 250.0 * np.arange(sr) / sr)).astype(np.float32)
    tracks = {"intro": voice_clip, "page-01": voice_clip, "outro": voice_clip}
    page_turn = np.zeros(sr // 4, dtype=np.float32)

    mixed = mix_master(sections, tracks, page_turn, cfg, sr, beds=beds)
    assert len(mixed) == length
    assert float(np.max(np.abs(mixed))) <= 10 ** (cfg.audio.peak_dbfs / 20.0) + 1e-4


def test_script_sha256_ignores_music_and_sfx_cues(tmp_path):
    script_path = tmp_path / "episode_script.json"
    base = {
        "intro": {"lines": [{"speaker": "storyteller", "role": "narrator", "text": "Hi"}]},
        "pages": [
            {"page_number": 1, "lines": [{"speaker": "storyteller", "role": "narrator", "text": "Once."}]}
        ],
        "outro": {"lines": [{"speaker": "storyteller", "role": "narrator", "text": "Bye"}]},
    }
    write_atomic(script_path, base)
    before = script_sha256(script_path)

    with_sound = json.loads(json.dumps(base))
    with_sound["intro"]["music"] = "lullaby_warm"
    with_sound["pages"][0]["music"] = "lullaby_warm"
    with_sound["pages"][0]["ambience"] = ["rain_soft"]
    with_sound["pages"][0]["sfx_cues"] = [{"sound": "sparkle_wand", "line": 0}]
    with_sound["outro"]["music"] = "lullaby_warm"
    write_atomic(script_path, with_sound)
    after = script_sha256(script_path)
    assert before == after


# --- 4. Sound direction validation, MCP tools, hybrid reuse-or-generate ---------------------


def test_sound_plan_validation_and_mcp_tools(tmp_path):
    folder = _sample_book_and_script(tmp_path)
    script = json.loads(folder.script_path.read_text(encoding="utf-8"))
    lib = load_combined_library(DEFAULT_ROOT, None)
    cfg = SoundDirectionConfig()

    bad_plan = {
        "version": 1,
        "rationale": "test",
        "intro": {"music": "not_a_sound", "ambience": ["piano_calm"]},
        "pages": {
            "1": {"sfx_cues": [{"sound": "rain_soft", "line": 99}]},
        },
        "outro": {},
    }
    errors = sound_plan_errors(bad_plan, script, lib, cfg, ["scary"])
    assert any("not_a_sound" in e for e in errors)
    assert any("is music" in e for e in errors)
    assert any("expected 'sfx'" in e for e in errors)
    assert any("out of range" in e for e in errors)

    out_path = tmp_path / "saved.json"
    tools = SoundDirectionTools(script, lib, out_path, cfg, ["scary"])
    res_bad = tools.save_sound_direction(bad_plan)
    assert res_bad["saved"] is False
    assert res_bad["errors"]

    good_plan = {
        "version": 1,
        "rationale": "Calm piano and rain",
        "intro": {"music": "piano_calm", "ambience": ["birds_morning"]},
        "pages": {
            "1": {"music": "piano_calm", "ambience": ["birds_morning"], "sfx_cues": [{"sound": "bell_chime", "line": 0}]},
        },
        "outro": {"music": "music_box", "ambience": ["crickets_night"]},
    }
    res_ok = tools.save_sound_direction(good_plan)
    assert res_ok == {"saved": True, "errors": []}
    assert out_path.is_file()


def test_hybrid_reuse_generates_once_then_reuses_for_next_book(tmp_path):
    folder1 = _sample_book_and_script(tmp_path, slug="book-one")
    folder2 = _sample_book_and_script(tmp_path, slug="book-two")
    before_sha1 = script_sha256(folder1.script_path)

    # First book: generates missing music & SFX into shared `<root>/sound_library/`
    out1 = direct_book(
        folder1,
        root=tmp_path,
        use_heuristic=True,
        backend="procedural",
    )
    assert out1.status == "written"
    assert out1.mode == "heuristic"
    assert len(out1.generated) > 0
    assert (folder1.sound_library_dir / "index.json").is_file()
    assert check_library(folder1.sound_library_dir) == []
    # Voice approval hash must NOT change!
    assert script_sha256(folder1.script_path) == before_sha1

    # Re-running book 1 is cached
    out1_again = direct_book(folder1, root=tmp_path, use_heuristic=True, backend="procedural")
    assert out1_again.status == "kept"

    # Second book: reuses the exact sounds generated by book 1 without regenerating!
    out2 = direct_book(
        folder2,
        root=tmp_path,
        use_heuristic=True,
        backend="procedural",
    )
    assert out2.status == "written"
    assert out2.generated == ()
    assert len(out2.reused) > 0

    # Verify the updated script actually carries music, ambience, and line-synced sfx_cues
    updated = json.loads(folder2.script_path.read_text(encoding="utf-8"))
    assert updated["intro"].get("music")
    assert updated["outro"].get("music")
    assert any(p.get("sfx_cues") for p in updated["pages"])


def test_resolve_remaps_duplicate_generation_request_to_existing_library_sound(tmp_path):
    user_root = tmp_path / "sound_library"
    seed_starter_library(user_root, backend="procedural", sample_rate=8000)
    lib = load_combined_library(DEFAULT_ROOT, user_root)
    cfg = SoundDirectionConfig(reuse_threshold=0.45, sample_rate=8000)

    plan = SoundPlan.model_validate(
        {
            "version": 1,
            "rationale": "Try requesting a duplicate lullaby",
            "intro": {"music": "sleepy_night_lullaby"},
            "pages": {"1": {"music": "sleepy_night_lullaby"}},
            "outro": {"music": "sleepy_night_lullaby"},
            "generate_sounds": [
                {
                    "name": "sleepy_night_lullaby",
                    "kind": "music",
                    "title": "Sleepy Night Lullaby",
                    "prompt": "gentle warm bedtime lullaby celesta and harp for peaceful slumber",
                    "moods": ["sleepy", "bedtime"],
                    "tags": ["lullaby", "celesta"],
                }
            ],
        }
    )
    report = resolve_sound_plan(plan, lib, user_root, cfg, allow_generate=True, backend="procedural")
    assert report.generated == ()
    assert report.remapped == {"sleepy_night_lullaby": "lullaby_warm"}
    assert report.plan.intro.music == "lullaby_warm"
    assert report.plan.outro.music == "lullaby_warm"


def test_direct_book_codex_path_builds_valid_command(tmp_path):
    """Regression: _run_codex_direction passes the exact positional args build_codex_command expects."""
    folder = _sample_book_and_script(tmp_path, slug="codex-sound-book")
    seed_starter_library(folder.sound_library_dir, backend="procedural", sample_rate=8000)

    seen_commands: list[list[str]] = []

    def fake_provider(command, log, timeout_s=180):
        seen_commands.append(list(command))
        # Find the --out path embedded in the MCP server args inside command
        out_path = None
        for item in command:
            if "sound_plan.json" in item:
                # Extract the path from TOML config string like mcp_servers.kiddo.args=[...]
                import re

                m = re.search(r'"([^"]*sound_plan\.json)"', item)
                if m:
                    out_path = Path(m.group(1).replace("\\\\", "\\"))
                    break
        assert out_path is not None, f"could not locate sound_plan.json in {command}"
        plan = {
            "version": 1,
            "rationale": "Cozy mystery bedtime flow.",
            "intro": {"music": "lullaby_warm"},
            "pages": {
                str(i): {"music": "lullaby_warm"} for i in range(1, 6)
            },
            "outro": {"music": "lullaby_warm"},
            "generate_sounds": [],
        }
        out_path.write_text(json.dumps(plan), encoding="utf-8")
        from video_pipeline.agents import AgentResult

        return AgentResult(ok=True, events=[], log_path=log)

    outcome = direct_book(
        folder,
        root=tmp_path,
        use_heuristic=False,
        backend="procedural",
        provider=fake_provider,
    )
    assert outcome.status == "written"
    assert outcome.mode == "codex"
    assert len(seen_commands) == 1
    assert "video_pipeline.sound_mcp" in " ".join(seen_commands[0])

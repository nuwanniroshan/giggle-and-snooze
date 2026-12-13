"""Tests for NeonVerse MCP cover title video clip stage and renderer compositing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image

from video_pipeline import render_episode as re_ep
from video_pipeline import video_clips as vc
from video_pipeline.library import PROJECT_ROOT, BookFolder
from video_pipeline.timeline import CENTRE, Camera, Section, load_render_config


def _make_book_folder(tmp_path: Path, book_data: dict, *, with_cover: bool = True) -> BookFolder:
    books_dir = tmp_path / "books"
    slug = "demo-book"
    book_dir = books_dir / slug
    (book_dir / "illustrations").mkdir(parents=True)
    (book_dir / "book.json").write_text(json.dumps(book_data), encoding="utf-8")
    if with_cover:
        Image.new("RGB", (64, 36), (30, 50, 110)).save(book_dir / "illustrations" / "cover_front.png")
    for page in book_data.get("pages", []):
        pnum = int(page["page_number"])
        Image.new("RGB", (64, 36), (40, 60, 120)).save(
            book_dir / "illustrations" / f"page_{pnum:02d}.png"
        )
    return BookFolder(slug=slug, root=tmp_path, books_dir=books_dir)


def _dramatized_book(
    *,
    meta_extra: dict | None = None,
    characters: list[dict] | None = None,
    cover_prompt: str = "Williams and Dev looking up at the glowing night sky.",
) -> dict:
    pages = [
        {
            "page_number": i,
            "text": f"Page {i} text.",
            "prompt": f"Page {i} scene",
            "illustration_file": f"page_{i:02d}.png",
        }
        for i in range(1, 6)
    ]
    style_bible: dict = {"style_prompt_prefix": "Graphic novel ink style."}
    if characters is not None:
        style_bible["characters"] = characters
    meta: dict = {"title": "Demo Episode", "book_style": "dramatized"}
    if meta_extra:
        meta.update(meta_extra)
    return {
        "metadata": meta,
        "style_bible": style_bible,
        "covers": {"front": cover_prompt},
        "pages": pages,
    }


def test_cover_clip_enabled_rules():
    assert vc.cover_clip_enabled({"metadata": {"book_style": "read_aloud"}}) is False
    assert vc.cover_clip_enabled({"metadata": {"book_style": "dramatized"}}) is True
    assert (
        vc.cover_clip_enabled({"metadata": {"book_style": "dramatized", "cover_video_clip": False}})
        is False
    )
    assert (
        vc.cover_clip_enabled({"metadata": {"book_style": "dramatized", "intro_seconds": 0}})
        is False
    )
    assert (
        vc.cover_clip_enabled(
            {"metadata": {"book_style": "dramatized", "cover_video_clip": {"duration_seconds": 5}}}
        )
        is True
    )


def test_cover_clip_duration_clamps_and_honors_overrides():
    assert vc.cover_clip_duration_seconds({"metadata": {"book_style": "dramatized"}}) == 6
    assert (
        vc.cover_clip_duration_seconds({"metadata": {"book_style": "dramatized", "intro_seconds": 8}})
        == 8
    )
    assert (
        vc.cover_clip_duration_seconds(
            {"metadata": {"book_style": "dramatized", "cover_video_clip": {"duration_seconds": 2}}}
        )
        == 3
    )
    assert (
        vc.cover_clip_duration_seconds(
            {"metadata": {"book_style": "dramatized", "cover_video_clip": {"duration_seconds": 25}}}
        )
        == 15
    )


def test_build_cover_clip_prompt_locks_art_style_and_preserves_title():
    book = _dramatized_book(
        meta_extra={
            "cover_video_clip": {
                "prompt": "Sweeping crane reveal with living characters and kinetic title pop",
                "music_prompt": "Upbeat indie guitar and heroic synth-strings opening theme",
            }
        },
    )
    blueprint = {
        "art": {"lighting": "Golden-hour porch glow"},
        "sound": {"music_direction": "Warm acoustic groove"},
    }
    prompt = vc.build_cover_clip_prompt(book, blueprint=blueprint)
    assert "STRICTLY preserving its exact illustrated art style" in prompt
    assert "Dynamic camera choreography" in prompt
    assert "Living, expressive characters" in prompt
    assert "Kinetic title animation" in prompt
    assert "painted title lettering" in prompt
    assert "Synchronized instrumental title soundtrack" in prompt
    assert "No text" not in prompt
    assert "Graphic novel ink style." in prompt
    assert "Golden-hour porch glow" in prompt
    assert "Sweeping crane reveal with living characters and kinetic title pop" in prompt
    assert "Upbeat indie guitar and heroic synth-strings opening theme" in prompt

    # Without explicit music_prompt, falls back to blueprint music_direction
    book_bp_music = _dramatized_book()
    prompt_bp = vc.build_cover_clip_prompt(book_bp_music, blueprint=blueprint)
    assert "Warm acoustic groove" in prompt_bp


def test_generate_cover_clip_caches_and_reuses(tmp_path: Path):
    book_data = _dramatized_book(
        meta_extra={"cover_video_clip": {"prompt": "Slow push-in", "duration_seconds": 5}}
    )
    folder = _make_book_folder(tmp_path, book_data)
    assert vc.needs_video_clips(folder, book_data) is True

    calls: list[dict] = []

    def fake_caller(**kwargs):
        calls.append(kwargs)
        staged = kwargs["output_dir"] / "fake.mp4"
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(b"ftypmp42-fake-cover-bytes")
        return {"path": str(staged), "bytes": staged.stat().st_size, "mimeType": "video/mp4"}

    out = vc.generate_clips_for_book(folder, caller=fake_caller)
    assert len(calls) == 1
    assert calls[0]["duration_seconds"] == 5
    assert len(calls[0]["reference_images"]) == 1
    assert out == [vc.cover_clip_path(folder)]
    assert vc.needs_video_clips(folder, book_data) is False

    # Second run without --force reuses cached clip without calling MCP again.
    out2 = vc.generate_clips_for_book(folder, caller=fake_caller)
    assert len(calls) == 1
    assert out2 == [vc.cover_clip_path(folder)]


def test_cover_open_filtergraph_and_command_with_fades(tmp_path: Path):
    cfg = load_render_config(PROJECT_ROOT / "config" / "render.json")
    section = Section(
        name="cover-open",
        kind="cover_open",
        picture="cover_front",
        track=None,
        frames=120,
        camera=Camera("static", 120, CENTRE, CENTRE),
        captions=(),
    )
    graph = re_ep.video_clip_section_filtergraph(
        section, 0, cfg, clip_frames=90, has_tail_still=True
    )
    assert f"scale={cfg.width}:{cfg.height}:flags=lanczos:force_original_aspect_ratio=increase" in graph
    assert f"crop={cfg.width}:{cfg.height}" in graph
    assert "zoompan=" in graph
    assert "concat=n=2:v=1:a=0[base]" in graph
    assert "fade=t=in:st=0:d=" in graph
    assert "fade=t=out:st=" in graph
    assert "[vout]" in graph

    clip = tmp_path / "cover_front.mp4"
    tail = tmp_path / "clip_last.png"
    script_path = tmp_path / "graph.txt"
    out_path = tmp_path / "section.mp4"
    cmd = re_ep.video_clip_section_command(
        section, clip, [], script_path, out_path, cfg, tail_still=tail
    )
    assert "-stream_loop" not in cmd
    assert str(clip) in cmd
    assert str(tail) in cmd
    assert str(section.frames) in cmd


def test_cover_video_clip_lookup_only_matches_cover_open_not_pages(tmp_path: Path):
    book_data = _dramatized_book()
    folder = _make_book_folder(tmp_path, book_data)
    clips = folder.folder / "clips"
    clips.mkdir(parents=True)
    cover_mp4 = clips / "cover_front.mp4"
    cover_mp4.write_bytes(b"ftypmp42-cover")
    (clips / "page_02.mp4").write_bytes(b"ftypmp42-legacy-page")

    cover_sec = Section("cover-open", "cover_open", "cover_front", 120, None, (), Camera("static", 120, CENTRE, CENTRE))
    page_sec = Section("page-02", "page", "page_02", 180, "page_02", (), Camera("page", 180, CENTRE, CENTRE))

    assert re_ep._cover_video_clip(folder, cover_sec) == cover_mp4
    assert re_ep._cover_video_clip(folder, page_sec) is None


def test_sanitize_cover_clip_prompt_replaces_character_names():
    book = _dramatized_book(
        characters=[{"name": "Williams"}, {"name": "Dev"}],
    )
    raw = "Smooth motion while Williams and Dev watch Williams's sky."
    out = vc.sanitize_cover_clip_prompt(raw, book)
    assert "Williams" not in out
    assert "Dev" not in out
    assert "the illustrated characters" in out
    assert "not real people" in out


def test_input_blocked_retries_once_with_sanitized_prompt_and_succeeds(tmp_path: Path):
    book_data = _dramatized_book(
        characters=[
            {"name": "Williams", "look": "Boy in glasses and mustard hoodie."},
            {"name": "Dev", "look": "Boy in navy bomber jacket."},
        ],
        cover_prompt="Williams and Dev looking at the glowing lantern.",
    )
    folder = _make_book_folder(tmp_path, book_data)
    prompts_seen: list[str] = []

    def fake_caller(**kwargs):
        prompts_seen.append(kwargs["prompt"])
        if len(prompts_seen) == 1:
            raise vc.VideoClipError(
                "NeonVerse generate_video_clip failed: Gemini Omni Flash (400): "
                "Input blocked: Sorry, we can't create videos with real people's names or likenesses."
            )
        staged = kwargs["output_dir"] / "ok.mp4"
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(b"ftypmp42-sanitized-ok")
        return {"path": str(staged), "bytes": staged.stat().st_size, "mimeType": "video/mp4"}

    out = vc.generate_clips_for_book(folder, caller=fake_caller)
    assert len(prompts_seen) == 2
    assert "Williams" in prompts_seen[0]
    assert "Williams" not in prompts_seen[1]
    assert "Dev" not in prompts_seen[1]
    assert out == [vc.cover_clip_path(folder)]
    assert vc.needs_video_clips(folder, book_data) is False


def test_input_blocked_twice_skips_cover_clip_and_unblocks_autopilot(tmp_path: Path):
    book_data = _dramatized_book(
        characters=[
            {"name": "Williams", "look": "Boy in glasses and mustard hoodie."},
            {"name": "Dev", "look": "Boy in navy bomber jacket."},
        ],
        cover_prompt="Williams and Dev on Maple Street.",
    )
    folder = _make_book_folder(tmp_path, book_data)
    calls = 0

    def always_blocked(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise vc.VideoClipError(
                "NeonVerse generate_video_clip failed: Gemini Omni Flash (400): "
                "Input blocked: Sorry, we can't create videos with real people's names or likenesses."
            )
        raise vc.VideoClipError(
            "NeonVerse generate_video_clip failed: Gemini Omni Flash (400): "
            "Request blocked due to prohibited content guidelines. Please modify your input and retry."
        )

    out = vc.generate_clips_for_book(folder, caller=always_blocked)
    assert calls == 2  # initial + 1 sanitized retry
    assert out == []
    assert vc.needs_video_clips(folder, book_data) is False
    meta = json.loads(vc.cover_clip_meta_path(folder).read_text(encoding="utf-8"))
    assert meta["status"] == "skipped_blocked"
    assert meta["target"] == "cover_front"

    # Subsequent run without --force does not call MCP again.
    out2 = vc.generate_clips_for_book(folder, caller=always_blocked)
    assert calls == 2
    assert out2 == []

    # Repainting cover_front.png changes its sha256 so needs_video_clips becomes True again.
    Image.new("RGB", (64, 36), (200, 100, 50)).save(folder.illustrations / "cover_front.png")
    assert vc.needs_video_clips(folder, book_data) is True


def test_non_safety_error_is_not_retried_or_skipped(tmp_path: Path):
    book_data = _dramatized_book(cover_prompt="Starry skyline over Maple Street.")
    folder = _make_book_folder(tmp_path, book_data)
    calls = 0

    def timeout_caller(**kwargs):
        nonlocal calls
        calls += 1
        raise vc.VideoClipError("NeonVerse generate_video_clip timed out after 660s")

    with pytest.raises(vc.VideoClipError, match="timed out"):
        vc.generate_clips_for_book(folder, caller=timeout_caller)
    assert calls == 1
    assert vc.needs_video_clips(folder, book_data) is True


def test_mix_master_embeds_cover_clip_audio_with_fades():
    import numpy as np

    from video_pipeline.frames import mix_master
    from video_pipeline.sound_library import Cue, Sound

    cfg = load_render_config(PROJECT_ROOT / "config" / "render.json")
    sr = 8000
    sections = [
        Section("cover-open", "cover_open", "cover_front", 60, None, (), Camera("static", 60, CENTRE, CENTRE)),
        Section("page-01", "page", "page_01", 60, "page_01", (), Camera("page", 60, CENTRE, CENTRE)),
    ]
    tracks = {"page_01": np.zeros(sr // 2, dtype=np.float32)}
    page_turn = np.zeros(100, dtype=np.float32)
    t = np.arange(sr * 2, dtype=np.float64) / sr
    tone = (0.3 * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)

    mixed = mix_master(
        sections,
        tracks,
        page_turn,
        cfg,
        sr,
        cover_clip_audio=(0.0, 2.0, tone),
    )
    # Cover-open window (0..2s) has audible music, while page-01 (after 2s) stays silent
    assert float(np.sqrt(np.mean(mixed[: sr * 2] ** 2))) > 0.05
    assert float(np.max(np.abs(mixed[sr * 2 :]))) < 1e-5

    # Cue trimming removes overlap during cover-open while keeping page-01 onward
    dummy_sound = Sound("theme", Path("theme.wav"), "music", 10.0, "Studio", "CC0")
    trimmed = re_ep._trim_cues_past_window([Cue(dummy_sound, 0.0, 10.0)], 0.0, 2.0)
    assert len(trimmed) == 1
    assert trimmed[0].start == 2.0
    assert trimmed[0].end == 10.0

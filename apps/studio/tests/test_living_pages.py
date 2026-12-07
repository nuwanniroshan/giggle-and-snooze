"""Unit tests for the living-pages engine (2.5D depth parallax, dust motes, sunbeams,
light flicker, storybook micro-overlays, pre-layered RGBA art, multi-beat camera, and
timed spot SFX)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image

from video_pipeline.animate import (
    load_page_animation,
    page_eligibility,
    prelayered_dir,
    render_frame,
)
from video_pipeline.depth_parallax import DepthParallaxRenderer, depth_png_path
from video_pipeline.library import BookFolder
from video_pipeline.motion_plan import (
    DepthParallax,
    Effect,
    Layer,
    MicroOverlay,
    Motion,
    MotionPlan,
    load_limits,
    picture_identity,
    plan_path,
    save_plan,
)
from video_pipeline.sound_library import (
    Library,
    Sound,
    ambience_problems,
    build_cues,
    render_bed,
)
from video_pipeline.timeline import (
    AnimationSettings,
    AudioSettings,
    Section,
    camera_at,
    load_render_config,
    page_section,
)

ROOT = Path(__file__).resolve().parents[1]


def _make_sample_picture(path: Path, size: tuple[int, int] = (256, 192)) -> Path:
    w, h = size
    yy, xx = np.mgrid[0:h, 0:w]
    img = np.zeros((h, w, 3), dtype=np.uint8)
    img[..., 0] = np.clip((xx / max(w - 1, 1)) * 220 + 20, 0, 255)
    img[..., 1] = np.clip((yy / max(h - 1, 1)) * 180 + 40, 0, 255)
    img[..., 2] = 90
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(img, mode="RGB").save(path)
    return path


def _make_depth_map(size: tuple[int, int] = (256, 192)) -> np.ndarray:
    w, h = size
    yy, xx = np.mgrid[0:h, 0:w]
    cx, cy = w * 0.5, h * 0.55
    dist = np.sqrt(((xx - cx) / (w * 0.35)) ** 2 + ((yy - cy) / (h * 0.4)) ** 2)
    return np.clip((1.0 - dist) * 255.0, 0, 255).astype(np.uint8)


def test_depth_parallax_renderer_warps_foreground_smoothly() -> None:
    rgb = np.zeros((128, 160, 3), dtype=np.float32)
    rgb[40:90, 60:100] = (0.9, 0.4, 0.2)
    depth = _make_depth_map((160, 128))
    renderer = DepthParallaxRenderer(depth, strength=1.2, motion="orbit", period_s=6.0, dof=0.3)
    f0 = renderer.warp(rgb, t=0.0, e=0.0, scale=1.0)
    assert np.array_equal(f0, rgb)
    f1 = renderer.warp(rgb, t=1.5, e=1.0, scale=1.0)
    assert f1.shape == rgb.shape
    assert not np.allclose(f1, rgb)


def test_uncut_page_animates_with_depth_atmospherics_and_micro_overlays(tmp_path: Path) -> None:
    folder = BookFolder(tmp_path / "sample-book")
    pic = _make_sample_picture(folder.illustrations / "page_01.png")
    depth = _make_depth_map((256, 192))
    d_path = depth_png_path(folder, 1)
    d_path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(depth, mode="L").save(d_path)

    plan = MotionPlan(
        page_number=1,
        picture=picture_identity(pic),
        layers=[],  # No SAM/LaMa layers!
        depth=DepthParallax(enabled=True, strength=1.1, motion="orbit", period_s=8.0, dof=0.2),
        effects=[
            Effect(type="dust_motes", intensity=0.7),
            Effect(type="sunbeams", intensity=0.6),
            Effect(type="light_flicker", intensity=0.6, region={"box": [160, 20, 240, 100]}),
        ],
        micro_overlays=[
            MicroOverlay(type="sparkles", box=(40, 20, 140, 100), start_s=0.0),
            MicroOverlay(type="zzz", box=(140, 30, 230, 120), start_s=0.5, end_s=3.0),
            MicroOverlay(type="music_notes", box=(20, 60, 120, 150), start_s=0.0),
            MicroOverlay(type="hearts", box=(80, 40, 180, 130), start_s=0.0),
            MicroOverlay(type="motion_lines", box=(50, 50, 150, 140), start_s=0.0),
        ],
    )
    save_plan(plan_path(folder, 1), plan)

    settings = AnimationSettings()
    el = page_eligibility(
        folder,
        {"page_number": 1, "illustration_file": "page_01.png"},
        {"page_number": 1},
        settings,
        ROOT,
        limits=load_limits(ROOT / "config"),
    )
    assert el.animated is True
    assert el.depth_sha != ""
    assert el.layers_dir is None

    anim = load_page_animation(
        plan,
        el.layers_dir,
        pic,
        settings,
        el.scale,
        "sample-book",
        1,
        fps=10,
        frames=30,
        depth_map=depth,
    )
    f0 = render_frame(anim, 0)
    f15 = render_frame(anim, 15)
    assert np.array_equal(f0, anim.original8)
    assert not np.array_equal(f15, anim.original8)


def test_prelayered_hero_page_loads_without_sam(tmp_path: Path) -> None:
    folder = BookFolder(tmp_path / "hero-book")
    pic = _make_sample_picture(folder.illustrations / "page_02.png")
    pre = prelayered_dir(folder, 2)
    pre.mkdir(parents=True, exist_ok=True)
    _make_sample_picture(pre / "background.png")
    # Paint a clean pre-layered transparent RGBA lantern (no SAM/LaMa).
    rgba = np.zeros((192, 256, 4), dtype=np.uint8)
    rgba[40:120, 90:160] = (255, 220, 120, 255)
    Image.fromarray(rgba, mode="RGBA").save(pre / "lantern.png")

    plan = MotionPlan(
        page_number=2,
        picture=picture_identity(pic),
        layers=[
            Layer(
                name="lantern",
                box=(90, 40, 160, 120),
                z=1,
                depth=0.4,
                pivot=(125, 40),
                motions=[Motion(type="sway", amplitude=3.0, period_s=4.0)],
            )
        ],
    )
    save_plan(plan_path(folder, 2), plan)

    settings = AnimationSettings()
    el = page_eligibility(
        folder,
        {"page_number": 2, "illustration_file": "page_02.png"},
        {"page_number": 2},
        settings,
        ROOT,
        limits=load_limits(ROOT / "config"),
    )
    assert el.animated is True
    assert el.layers_dir == pre

    anim = load_page_animation(plan, el.layers_dir, pic, settings, 1.0, "hero-book", 2, 10, 20)
    assert len(anim.layers) == 1
    f10 = render_frame(anim, 10)
    assert not np.array_equal(f10, anim.original8)


def test_multibeat_camera_choreography() -> None:
    cfg = load_render_config(ROOT / "config" / "render.json")
    page = {
        "page_number": 1,
        "ffmpeg_camera": {"narration_motion": "slow_push_in"},
        "camera_beats": [
            {"line": 0, "zoom": 1.25, "x": 0.42, "y": 0.48, "ease_s": 1.0},
            {"line": 1, "zoom": 1.32, "x": 0.60, "y": 0.45, "ease_s": 1.0},
        ],
    }
    timing = {
        "duration": 6.0,
        "lines": [
            {"role": "narration", "text": "Line one.", "start": 0.0, "end": 3.0},
            {"role": "narration", "text": "Line two.", "start": 3.0, "end": 6.0},
        ],
    }
    sec = page_section(page, timing, cfg, "page_01")
    assert len(sec.camera.narration_cues) == 2
    z0, cx0, _ = camera_at(sec.camera, 0)
    z1, cx1, _ = camera_at(sec.camera, round(2.5 * cfg.fps))
    z2, cx2, _ = camera_at(sec.camera, round(5.5 * cfg.fps))
    assert z0 == 1.0
    assert cx1 < 0.45
    assert cx2 > 0.58 and z2 > z1


def test_timed_spot_sfx_cues_sync_to_lines(tmp_path: Path) -> None:
    wav = tmp_path / "pop.mp3"
    wav.write_bytes(b"fake")
    sound = Sound("pop", wav, "sfx", 0.5, "author", "CC0")
    lib = Library(tmp_path, {"pop": sound})
    script = {
        "intro": {"lines": []},
        "pages": [
            {
                "page_number": 1,
                "sfx_cues": [{"sound": "pop", "line": 1, "offset_s": 0.25, "gain_db": -2.0}],
            }
        ],
        "outro": {"lines": []},
    }
    assert ambience_problems(script, lib) == []
    sections = [Section("page-01", "page", "page_01", 300, "page-01")]
    timings = {
        "page-01": {
            "duration": 8.0,
            "lines": [
                {"start": 0.0, "end": 3.0},
                {"start": 3.5, "end": 7.0},
            ],
        }
    }
    cues = build_cues(script, sections, [(2.0, 12.0)], lib, timings=timings, lead_in=0.6)
    assert len(cues) == 1
    assert abs(cues[0].start - (2.0 + 0.6 + 3.5 + 0.25)) < 1e-6
    assert cues[0].gain_db == -2.0

    # Verify bed places the impulse at the exact cue sample.
    sr = 1000
    decoded = {"pop": np.ones(200, dtype=np.float32) * 0.5}
    bed = render_bed(cues, decoded, 12000, sr, AudioSettings(-1.0, -6.0))
    assert np.allclose(bed[:6300], 0.0)
    assert np.max(np.abs(bed[6350:6550])) > 0.01

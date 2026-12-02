"""Deformation regression checks: stable supports, locality, attachment and no frame drift."""

import numpy as np
import pytest

from tests.test_animate import _layer, make_page
from tests.test_motion_plan import LIMITS, make_plan
from video_pipeline.animate import PageRenderer, load_page_animation
from video_pipeline.detail_motion import DetailWarp
from video_pipeline.motion_plan import DetailMotion, MotionPlan, cut_fields_hash, plan_problems
from video_pipeline.timeline import AnimationSettings


@pytest.mark.parametrize("kind", ["breathe", "sway", "blink", "flow"])
def test_bounded_details_preserve_border_and_repeat(kind):
    rng = np.random.default_rng(2)
    original = rng.random((48, 64, 3), dtype=np.float32)
    spec = DetailMotion(
        type=kind, box=(10, 8, 54, 40), amplitude=0.9 if kind == "blink" else 0.04, period_s=4
    )
    warp = DetailWarp(spec)
    t = 2 if kind == "blink" else 1
    first = original.copy()
    warp.apply(first, t, 1)
    assert not np.array_equal(first[12:36, 14:50], original[12:36, 14:50])
    outside = np.ones((48, 64), bool)
    outside[9:39, 11:53] = False
    np.testing.assert_array_equal(first[outside], original[outside])
    again = original.copy()
    warp.apply(again, t + 4, 1)
    np.testing.assert_array_equal(first, again)


def test_grounded_motion_pins_whole_support_band(tmp_path):
    plan, folder, picture = make_page(
        tmp_path,
        [
            _layer(
                "person",
                (12, 4, 52, 44),
                None,
                1,
                support="grounded",
                pivot=[32, 43],
                motions=[dict(type="sway", amplitude=4, period_s=4)],
            )
        ],
    )
    anim = load_page_animation(
        plan, folder, picture, AnimationSettings(ease_in_s=0), 1, "a", 1, 10, 40
    )
    renderer = PageRenderer(anim)
    frame = renderer.frame(10).copy()
    np.testing.assert_array_equal(frame[39:44], anim.original8[39:44])
    assert not np.array_equal(frame[4:25], anim.original8[4:25])
    renderer.frame(23)
    np.testing.assert_array_equal(renderer.frame(10), frame)


def test_details_on_cutout_follow_layer_and_do_not_accumulate(tmp_path):
    plan, folder, picture = make_page(tmp_path, [_layer("person", (8, 5, 56, 45), None, 1)])
    plan.details = [
        DetailMotion(
            type="breathe", box=(12, 8, 52, 35), layer="person", amplitude=0.04, period_s=4
        )
    ]
    anim = load_page_animation(
        plan, folder, picture, AnimationSettings(ease_in_s=0), 1, "book", 1, 10, 40
    )
    assert anim.layers[0].moving
    renderer = PageRenderer(anim)
    frame = renderer.frame(10).copy()
    assert not np.array_equal(frame[8:35, 12:52], anim.original8[8:35, 12:52])
    np.testing.assert_array_equal(frame[35:], anim.original8[35:])
    renderer.frame(20)
    np.testing.assert_array_equal(renderer.frame(10), frame)


def test_background_details_recompute_every_frame(tmp_path):
    plan, folder, picture = make_page(tmp_path, [_layer("still", (2, 2, 9, 9), (10, 20, 30), 1)])
    plan.details = [DetailMotion(type="flow", box=(12, 12, 60, 44), amplitude=0.04, period_s=4)]
    anim = load_page_animation(
        plan, folder, picture, AnimationSettings(ease_in_s=0), 1, "book", 1, 10, 40
    )
    renderer = PageRenderer(anim)
    first = renderer.frame(10).copy()
    renderer.frame(20)
    np.testing.assert_array_equal(first, renderer.frame(10))
    np.testing.assert_array_equal(first[:12], anim.original8[:12])


def test_rotated_blink_preserves_narrow_region_boundary():
    original = np.random.default_rng(3).random((40, 80, 3), dtype=np.float32)
    image = original.copy()
    DetailWarp(
        DetailMotion(type="blink", box=(5, 10, 75, 30), amplitude=1, period_s=4, angle_deg=90)
    ).apply(image, 2, 1)
    np.testing.assert_array_equal(image[10], original[10])
    np.testing.assert_array_equal(image[29], original[29])
    np.testing.assert_array_equal(image[:, 5], original[:, 5])
    np.testing.assert_array_equal(image[:, 74], original[:, 74])


def test_new_fields_do_not_invalidate_cutouts_and_legacy_defaults():
    plan = MotionPlan.model_validate(make_plan())
    before = cut_fields_hash(plan)
    assert plan.layers[0].support == "free" and plan.details == []
    plan.layers[0].support = "grounded"
    plan.layers[0].depth = 0
    plan.details = [
        DetailMotion(type="blink", box=(250, 180, 290, 210), layer="tree", amplitude=1, period_s=6)
    ]
    assert cut_fields_hash(plan) == before
    assert plan_problems(plan.model_dump(), LIMITS) == []


def test_reject_sliding_grounded_subject_and_invalid_details():
    data = make_plan()
    data["layers"][0].update(
        support="grounded", motions=[dict(type="bob", amplitude=0.01, period_s=4)]
    )
    data["details"] = [
        dict(type="flow", box=[0, 0, 1100, 20], amplitude=0.2, period_s=4, direction=[0, 0])
    ]
    errors = "\n".join(plan_problems(data, LIMITS))
    assert "grounded subjects need depth 0" in errors
    assert "cannot bob or shift" in errors
    assert "outside the picture" in errors
    assert "at most 0.05" in errors
    assert "nonzero vector" in errors


@pytest.mark.parametrize("attached", [False, True])
def test_detail_only_plan_is_eligible_for_production_render(tmp_path, attached):
    from tests.test_animate import _eligibility, _eligible_world
    from video_pipeline.motion_plan import plan_path, save_plan

    folder, ah = _eligible_world(tmp_path)
    plan = ah.write_plan(folder, layers=[ah.layer(motions=[], depth=0)])
    plan.details = [
        DetailMotion(
            type="breathe",
            box=(21, 13, 35, 27),
            layer="square" if attached else None,
            amplitude=0.04,
            period_s=4,
        )
    ]
    save_plan(plan_path(folder, 1), plan)
    result = _eligibility(folder)
    assert result.animated, result.reason

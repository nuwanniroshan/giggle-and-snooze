"""Motion plan for one story page picture (spec 009): schema, limits, validation, stale check."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from video_pipeline.agents import (
    AgentResult,
    AgentUnavailable,
    build_codex_command,
    codex_status,
    run_codex,
)
from video_pipeline.characters import page_characters_text
from video_pipeline.episode_tools import write_atomic
from video_pipeline.file_hash import sha256_file
from video_pipeline.library import PROJECT_ROOT, BookFolder, LibraryError, book_folder

MOTIONS = ("sway", "bob", "rotate", "breathe", "shift")
EFFECTS = ("rain", "snow", "fireflies", "falling_leaves", "water_ripple", "smoke", "mist", "glow")
PLAN_DIR = "animation"
LIMITS_FILE = "animation.json"
RESERVED_LAYER_NAMES = frozenset({"background"})  # cut_layers writes background.png
MAX_SAVES = 3
MIN_SUBJECT_AREA = 0.05  # new plans need a substantial animated subject, not a tiny detail
SERVER_FIELDS = ("page_number", "picture", "provider", "written_at")


class PlanError(ValueError):
    """A plan file is missing, unreadable or breaks a rule; the message names file and field."""


@dataclass(frozen=True)
class Limits:
    """Hard caps from config/animation.json. `max_shift` and `max_breathe` are fractions."""

    max_layers: int
    max_effects: int
    max_rotate_deg: float
    max_shift: float
    min_period_s: float
    max_period_s: float
    max_breathe: float


def load_limits(config_dir: Path) -> Limits:
    data = json.loads((Path(config_dir) / LIMITS_FILE).read_text(encoding="utf-8"))
    return Limits(**data["limits"])


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Motion(_Strict):
    type: Literal["sway", "bob", "rotate", "breathe", "shift"]
    amplitude: float = Field(ge=0)
    period_s: float = Field(gt=0)
    phase: float = Field(default=0.0, ge=0, le=1)
    # shift only: [dx, dy], each in -1..1 and not both 0 (checked in rule_problems); the
    # renderer (spec 010) normalises it to a unit vector and scales it by `amplitude`.
    direction: tuple[float, float] | None = None


class Layer(_Strict):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    description: str = ""
    box: tuple[int, int, int, int]
    include_points: list[tuple[int, int]] = []
    exclude_points: list[tuple[int, int]] = []
    z: int
    depth: float = Field(ge=0, le=1)
    pivot: tuple[int, int]
    motions: list[Motion] = []
    support: Literal["free", "grounded"] = "free"


class DetailMotion(_Strict):
    """Bounded deformation, in original picture pixels; optionally attached to a cutout.

    Amplitude is a fraction of the region's shorter side (blink: closure 0..1).
    The region boundary is stationary, so no hidden anatomy or new cut is required.
    """

    type: Literal["breathe", "sway", "blink", "flow"]
    description: str = ""
    box: tuple[int, int, int, int]
    layer: str | None = None
    amplitude: float = Field(ge=0, le=1, allow_inf_nan=False)
    period_s: float = Field(ge=2, le=12, allow_inf_nan=False)
    phase: float = Field(default=0, ge=0, le=1, allow_inf_nan=False)
    direction: tuple[float, float] = (0, 1)
    angle_deg: float = Field(default=0, ge=-90, le=90, allow_inf_nan=False)



class Region(_Strict):
    box: tuple[int, int, int, int] | None = None
    layer: str | None = None


class Effect(_Strict):
    type: Literal[
        "rain", "snow", "fireflies", "falling_leaves", "water_ripple", "smoke", "mist", "glow"
    ]
    region: Region | None = None
    intensity: float = Field(ge=0, le=1)
    colour: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")


class PictureId(_Strict):
    file: str
    sha256: str
    width: int
    height: int


class MotionPlan(_Strict):
    page_number: int = Field(ge=1)
    picture: PictureId
    provider: str = ""
    written_at: str = ""
    layers: list[Layer] = Field(min_length=1)
    effects: list[Effect] = []
    details: list[DetailMotion] = Field(default_factory=list, max_length=12)


def _loc(err: dict) -> str:
    out = ""
    for part in err["loc"]:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += f".{part}" if out else str(part)
    return out


def _inside(xy: tuple[int, int], width: int, height: int) -> bool:
    """A pixel (point or pivot) on the picture: x in 0..width-1, y in 0..height-1."""
    return 0 <= xy[0] < width and 0 <= xy[1] < height


def _box_inside(box: tuple[int, int, int, int], width: int, height: int) -> bool:
    """A box with positive area on the picture; x1/y1 are exclusive, so they may equal the size."""
    x0, y0, x1, y1 = box
    return 0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height


def rule_problems(
    plan: MotionPlan, limits: Limits, size: tuple[int, int] | None = None
) -> list[str]:
    """Rules beyond the schema: picture bounds, limits, unique names, effect regions.

    Bounds are checked against `size` (width, height) when given, else the plan's own picture.
    """
    w, h = size if size is not None else (plan.picture.width, plan.picture.height)
    caps = {
        "rotate": limits.max_rotate_deg,
        "sway": limits.max_rotate_deg,
        "bob": limits.max_shift,
        "shift": limits.max_shift,
        "breathe": limits.max_breathe,
    }
    out: list[str] = []
    if len(plan.layers) > limits.max_layers:
        out.append(f"layers: {len(plan.layers)} layers, max {limits.max_layers}")
    if len(plan.effects) > limits.max_effects:
        out.append(f"effects: {len(plan.effects)} effects, max {limits.max_effects}")
    names = [layer.name for layer in plan.layers]
    for name in sorted({n for n in names if names.count(n) > 1}):
        out.append(f"layers: duplicate layer name {name!r}")
    for i, layer in enumerate(plan.layers):
        if layer.support == "grounded":
            if layer.depth != 0:
                out.append(f"layers[{i}].depth: grounded subjects need depth 0")
            if any(m.type in ("bob", "shift") and m.amplitude > 0 for m in layer.motions):
                out.append(f"layers[{i}].motions: grounded subjects cannot bob or shift")
        if layer.name in RESERVED_LAYER_NAMES:
            out.append(f"layers[{i}].name: {layer.name!r} is reserved for the filled background")
        if not _box_inside(layer.box, w, h):
            out.append(
                f"layers[{i}].box: {list(layer.box)} is outside the picture {w}x{h} or has no area"
            )
        for key in ("include_points", "exclude_points"):
            for j, point in enumerate(getattr(layer, key)):
                if not _inside(point, w, h):
                    out.append(
                        f"layers[{i}].{key}[{j}]: {list(point)} is outside the picture {w}x{h}"
                    )
        if not _inside(layer.pivot, w, h):
            out.append(f"layers[{i}].pivot: {list(layer.pivot)} is outside the picture {w}x{h}")
        for j, motion in enumerate(layer.motions):
            where = f"layers[{i}].motions[{j}]"
            if not limits.min_period_s <= motion.period_s <= limits.max_period_s:
                out.append(
                    f"{where}.period_s: {motion.period_s} not in "
                    f"{limits.min_period_s}-{limits.max_period_s} s"
                )
            cap = caps[motion.type]
            if motion.amplitude > cap:
                out.append(f"{where}.amplitude: {motion.amplitude} over the limit (max {cap})")
            if motion.type == "shift" and motion.direction is None:
                out.append(f"{where}.direction: shift needs a direction")
            if motion.direction is not None:
                dx, dy = motion.direction
                if not (-1 <= dx <= 1 and -1 <= dy <= 1) or (dx == 0 and dy == 0):
                    out.append(
                        f"{where}.direction: {list(motion.direction)} must be [dx, dy] with each "
                        "in -1..1 and not both 0"
                    )
    for k, effect in enumerate(plan.effects):
        region = effect.region
        if region is None:
            continue
        if region.layer and region.layer not in names:
            out.append(f"effects[{k}].region.layer: no layer named {region.layer!r}")
        if region.box and not _box_inside(region.box, w, h):
            out.append(
                f"effects[{k}].region.box: {list(region.box)} is outside the picture {w}x{h} "
                "or has no area"
            )
    for i, detail in enumerate(plan.details):
        where = f"details[{i}]"
        if not _box_inside(detail.box, w, h):
            out.append(f"{where}.box: outside the picture or has no area")
        if detail.type != "blink" and detail.amplitude > 0.05:
            out.append(f"{where}.amplitude: deformation must be at most 0.05 of its region")
        dx, dy = detail.direction
        if not (-1 <= dx <= 1 and -1 <= dy <= 1) or (dx == 0 and dy == 0):
            out.append(f"{where}.direction: use a nonzero vector with components in -1..1")
        if detail.layer and detail.layer not in names:
            out.append(f"{where}.layer: no layer named {detail.layer!r}")
        if detail.layer in names:
            layer = next(candidate for candidate in plan.layers if candidate.name == detail.layer)
            a, b, c, d = detail.box
            x, y, r, s = layer.box
            if not (x <= a < c <= r and y <= b < d <= s):
                out.append(f"{where}.box: must be inside its layer box")
    return out


def plan_problems(data: object, limits: Limits, size: tuple[int, int] | None = None) -> list[str]:
    """Every problem in a plan dict (schema first, then the rules); an empty list means valid."""
    try:
        plan = MotionPlan.model_validate(data)
    except ValidationError as exc:
        return [f"{_loc(e)}: {e['msg']} (got {e.get('input')!r})" for e in exc.errors()]
    return rule_problems(plan, limits, size)


def load_plan(path: Path, limits: Limits) -> MotionPlan:
    """Read and fully validate a plan file. Values are never changed, only accepted or refused."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PlanError(f"{path}: {exc}") from None
    problems = plan_problems(data, limits)
    if problems:
        raise PlanError(f"{path}: " + "; ".join(problems))
    return MotionPlan.model_validate(data)


def subject_selection_problems(plan: MotionPlan) -> list[str]:
    """Planning-time visibility gate; legacy plans remain readable and renderable.

    Tight bounding-box area is only a proxy for prominence, not a segmentation guarantee.
    Small accents are fine alongside a substantial moving subject or scene-wide effect.
    An explicitly still plan remains a valid fallback when nothing can move safely.
    """
    area = plan.picture.width * plan.picture.height
    if area <= 0:
        return []  # malformed picture dimensions are not a subject-selection decision

    def share(box):
        x0, y0, x1, y1 = box
        return (x1 - x0) * (y1 - y0) / area

    moving = [
        layer for layer in plan.layers
        if any(m.amplitude > 0 for m in layer.motions) or layer.depth > 0
        or any(d.layer == layer.name and d.amplitude > 0 for d in plan.details)
    ]
    active_effects = [effect for effect in plan.effects if effect.intensity > 0]
    active_details = [d for d in plan.details if d.amplitude > 0]
    if not moving and not active_effects and not active_details:
        return []
    if any(share(d.box) >= MIN_SUBJECT_AREA for d in active_details):
        return []
    if any(share(layer.box) >= MIN_SUBJECT_AREA for layer in moving):
        return []
    layers = {layer.name: layer for layer in plan.layers}
    for effect in active_effects:
        region = effect.region
        if effect.intensity < 0.25:
            continue
        if region is None or (region.box is None and not region.layer):
            return []
        box = region.box if region.box else layers[region.layer].box
        if share(box) >= MIN_SUBJECT_AREA:
            return []
    largest = max((share(layer.box) for layer in moving), default=0)
    return [
        f"Only small details move (largest moving subject: {largest:.1%} of the frame). "
        "Assess the main characters first, then substantial scenery. Include a safe moving "
        "subject with a tight box covering at least 5% of the frame, or a scene-appropriate "
        "effect over a substantial region. Do not enlarge a box around a tiny object to pass. "
        "If neither is safe, use motions [], depth 0 and no effects, and explain why in the "
        "stationary layer's description."
    ]


def save_plan(path: Path, plan: MotionPlan) -> None:
    write_atomic(Path(path), plan.model_dump(mode="json"))


def plan_path(folder: BookFolder, page_number: int) -> Path:
    return folder.folder / PLAN_DIR / f"page_{page_number:02d}.json"


def picture_identity(path: Path) -> PictureId:
    with Image.open(path) as im:
        width, height = im.size
    return PictureId(file=Path(path).name, sha256=sha256_file(path), width=width, height=height)


@dataclass(frozen=True)
class PlanState:
    state: Literal["none", "ok", "stale", "invalid", "no_picture"]
    detail: str = ""
    plan: MotionPlan | None = None


def plan_state(folder: BookFolder, page: dict, limits: Limits) -> PlanState:
    """Where a page's plan stands: none, ok, stale (picture changed), invalid or no_picture."""
    number = int(page["page_number"])
    path = plan_path(folder, number)
    picture = folder.illustrations / (page.get("illustration_file") or f"page_{number:02d}.png")
    if not path.exists():
        return PlanState("none")
    try:
        plan = load_plan(path, limits)
    except PlanError as exc:
        return PlanState("invalid", str(exc))
    if not picture.is_file():
        return PlanState("no_picture", f"{picture.name} is missing", plan)
    if sha256_file(picture) != plan.picture.sha256:
        return PlanState("stale", f"{picture.name} changed since the plan was written", plan)
    return PlanState("ok", "", plan)


def boxes_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    """Whether two boxes share a pixel (x1/y1 are exclusive, so touching edges do not)."""
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def overlap_order(plan: MotionPlan) -> list[list[str]]:
    """Front/back order of every pair of layers whose boxes overlap, as the cut's occlusion
    (cut_layers.occlude) uses it: [front, ">", back] when z differs, [a, "=", b] (names sorted)
    when z is equal and neither layer loses pixels to the other. Sorted, so layer order and the
    z values themselves don't matter, only the order they give."""
    pairs = []
    layers = plan.layers
    for i, a in enumerate(layers):
        for b in layers[i + 1 :]:
            if not boxes_overlap(a.box, b.box):
                continue
            if a.z == b.z:
                first, second = sorted((a.name, b.name))
                pairs.append([first, "=", second])
            else:
                front, back = (a, b) if a.z > b.z else (b, a)
                pairs.append([front.name, ">", back.name])
    return sorted(pairs)


def cut_fields_hash(plan: MotionPlan) -> str:
    """Hash of what the cut depends on: layer names, boxes, points (sorted by name), and the
    front/back order of overlapping layers (each overlapping pixel goes to the front-most)."""
    fields = sorted(
        (
            layer.name,
            list(layer.box),
            sorted(map(list, layer.include_points)),
            sorted(map(list, layer.exclude_points)),
        )
        for layer in plan.layers
    )
    key = {"layers": fields, "overlap_order": overlap_order(plan)}
    return hashlib.sha256(
        json.dumps(key, separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()


# -- planning with a tool-using provider (Phase 2: FR-4, FR-5, FR-6) -----------------------------


@dataclass
class PlanTools:
    """The one planning tool. Page, picture identity and provider come from the server's own
    command line; the model only sends layers and effects."""

    limits: Limits
    picture: PictureId
    page_number: int
    out: Path
    provider: str = "codex"
    saves: int = 0

    def save_motion_plan(self, plan: object) -> dict:
        self.saves += 1
        if self.saves > MAX_SAVES:
            return {"saved": False, "errors": [f"save limit reached ({MAX_SAVES} saves); stop"]}
        if not isinstance(plan, dict):
            return {"saved": False, "errors": ["plan: must be an object {layers, effects}"]}
        data = {
            **{k: v for k, v in plan.items() if k not in SERVER_FIELDS},
            "page_number": self.page_number,
            "picture": self.picture.model_dump(),
            "provider": self.provider,
            "written_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        errors = plan_problems(data, self.limits)
        if not errors:
            errors = subject_selection_problems(MotionPlan.model_validate(data))
        if errors:
            return {"saved": False, "errors": errors}
        save_plan(self.out, MotionPlan.model_validate(data))
        return {"saved": True, "errors": []}


PLAN_PROMPT = """You plan gentle loop animation for one children's picture-book illustration.
The picture is attached. It is {width}x{height} pixels; all coordinates are in these pixels.
Page text: {text}
What the picture shows: {prompt}
Characters: {characters}
Choose 1-{max_layers} layers by STORY IMPORTANCE and SCREEN PRESENCE, not ease of cutting. \
First assess every named character shown on this page. Prefer a complete main character with \
a small purposeful movement. A seated or grounded character \
needs support "grounded", depth 0, no bob/shift, and restrained sway around its support. \
Prefer a local chest breathe detail to scaling the whole body. Next consider \
substantial scenery such as a large bush, tree crown, curtain or water region. Only then add \
small clouds, grass tufts or props as secondary accents. At least one moving subject's tight \
box must cover 5% of the frame, or use a scene-appropriate effect over a substantial region. \
Never pad boxes to meet this requirement. Tiny details alone will be refused by the save tool. \
This is cutout animation with bounded local deformation, not skeletal rigging. \
Do not detach heads, limbs, facial features, shells or overlapping body parts: there is no \
reconstructed joint or hidden anatomy behind them. Do not translate a shape clipped by the frame. A bounded detail wholly inside it can move safely while its perimeter stays fixed. \
Prefer one clean movement over several risky ones. Aim for at least one clearly visible local \
movement during normal playback, not just camera zoom. A plant can sway about its soil-line \
pivot while its pot stays fixed; grounded does not mean motionless. Choose a sufficiently large \
safe subject and amplitude to read at video size: a tiny shape rotating a fraction of a degree \
is effectively still. Use the allowed limits below without exceeding them. If nothing can move \
cleanly, consider a scene-appropriate effect over a meaningful area; do not add unrelated weather \
or decorative effects just to pass this check. Only when neither movement nor an effect is safe, \
use one layer with motions [] and depth 0; explain why the main characters and substantial \
scenery cannot move safely in that layer's description and your final line. \
Include points on every intended \
component (in heavy-ink-outline art, cover every dark/light hair mass, torso, both arms/cuffs, \
and held props so the segmenter does not slice off sleeves, hair, or props); exclude nearby \
characters. Place include_points well inside solid parts of the subject (avoid thin hair wisps, \
narrow shafts, or edges) and place exclude_points clearly outside the subject's outline (at least \
10 px away from edges; never on a held prop or inside the subject's silhouette). Use depth 0 for grounded subjects to avoid sliding. \
For each: name (snake_case), description, a tight box \
[x0,y0,x1,y1], optional include_points/exclude_points, z (higher = in front), depth \
(0 far .. 1 near), pivot [x,y] where it would hinge, and motions from {motions} \
(amplitude: degrees for sway/rotate max {rot}; fraction of the shorter side for bob/shift \
max {shift}; scale fraction for breathe max {breathe}; period_s {pmin}-{pmax}; phase 0-1; \
shift needs direction [dx,dy] with each in -1..1, not both 0). Add 0-{max_effects} effects from {effects} that fit the scene, \
each with intensity 0-1, optional region {{"box": [...]}} or {{"layer": name}}, optional \
colour #rrggbb.
Keep movement gentle but perceptible, with a visible change within 2-4 seconds. Check that the \
chosen amplitudes and effect area/intensity will be visible at normal viewing size, rather than \
only when zoomed in. For free-floating subjects with enough clearance, use periods of 3-6 seconds. \
For grounded characters start at 0.5-1 degree sway; do not amplify every motion to its limit. \
For scene-appropriate effects, start around intensity 0.4-0.7 rather than near-zero values. \
These are visual targets, not minimums: avoid clipping, sliding feet or distracting motion. \
Use optional details (at most 12) for localized life: each has type breathe/sway/blink/flow, \
box [x0,y0,x1,y1], description, amplitude, period_s (2-12), phase (0-1), optional layer name, \
direction [dx,dy] (default [0,1]), and angle_deg for a slanted eye. Coordinates always refer \
to the original picture. Set layer when the detail belongs to a moving cutout; its box must \
fit inside that layer box. Without layer it deforms static scenery before cutouts are drawn. \
Do not place a background detail over a moving character. Boundaries are pinned with an \
elliptical falloff; keep regions tight and avoid neighboring objects. Breathe expands only \
the selected chest region; sway shifts only a cloak tip, hand or leaf region; flow is a \
travelling refractive wave along direction (waterfalls [0,1], streams along visible flow). \
For these use amplitude 0.01-0.04 of the region's shorter side (max 0.05). Blink is brief \
0-1 eye compression, not a painted eyelid: use only a clearly visible eye, a tight box with \
surrounding skin, amplitude 0.7-1, period 4-8 s, and angle_deg matching its tilt. Skip if \
the eye is too small or obscured. Leave feet, rocks, banks and bridges outside deforming regions. \
Assess every main character for a safe local detail, including frame-clipped characters. \
Effects must have a visible scene source: mist at water, smoke at chimneys, glow at a light or \
magic object. Do not add fireflies to a daytime scene without story justification. Localize \
effects, avoid conflicting weather, and prefer 1-2 purposeful effects to decoration. \
Call save_motion_plan with {{"layers": [...], "effects": [...], "details": [...]}}; \
fix every error it returns and save again (at most {saves} saves). Finish with one short line."""


@dataclass(frozen=True)
class PlanOutcome:
    page_number: int
    status: Literal["written", "kept", "failed"]
    reason: str = ""


Provider = Callable[..., AgentResult]


def page_picture(folder: BookFolder, page: dict) -> Path:
    number = int(page["page_number"])
    return folder.illustrations / (page.get("illustration_file") or f"page_{number:02d}.png")


def read_planning(root: Path) -> tuple[int, float]:
    """(attempts, time limit in seconds) from config/animation.json."""
    data = json.loads((Path(root) / "config" / LIMITS_FILE).read_text(encoding="utf-8"))
    settings = data["planning"]
    return int(settings["attempts"]), float(settings["time_limit_s"])


def plan_prompt(page: dict, book: dict, picture: PictureId, limits: Limits) -> str:
    style = book.get("style_bible") or {}
    characters = page_characters_text(book, page) or " ".join(
        str(v) for k, v in style.items() if k.endswith("_description") and v
    )
    return PLAN_PROMPT.format(
        width=picture.width,
        height=picture.height,
        text=page.get("text", ""),
        prompt=page.get("prompt", ""),
        characters=characters or "(none described)",
        max_layers=limits.max_layers,
        motions=", ".join(MOTIONS),
        rot=limits.max_rotate_deg,
        shift=limits.max_shift,
        breathe=limits.max_breathe,
        pmin=limits.min_period_s,
        pmax=limits.max_period_s,
        max_effects=limits.max_effects,
        effects=", ".join(EFFECTS),
        saves=MAX_SAVES,
    )


def _refusals(result: AgentResult) -> list[str]:
    return [
        str(event.data["errors"][0])
        for event in result.events
        if event.kind == "tool-result" and isinstance(event.data, dict) and event.data.get("errors")
    ] or [result.reason or "the agent saved nothing"]


def plan_page(
    folder: BookFolder,
    page: dict,
    limits: Limits,
    *,
    binary: Path,
    book: dict,
    root: Path,
    force: bool = False,
    provider: Provider | None = None,
    feedback: str | None = None,
) -> PlanOutcome:
    """Plan one page: keep a valid, current plan with substantial subjects (unless forced), else run the agent
    until it saves a valid plan or the attempts run out, feeding back the refusals. A stale
    (picture changed) or invalid plan is replanned without force; the old file stays as .bak."""
    number = int(page["page_number"])
    target, picture = plan_path(folder, number), page_picture(folder, page)
    replanned = ""
    if target.exists() and not force:
        current = plan_state(folder, page, limits)
        state = current.state
        weak_subjects = state == "ok" and current.plan and subject_selection_problems(current.plan)
        if state not in ("stale", "invalid") and not weak_subjects:
            return PlanOutcome(number, "kept")
        replanned = "replanned: only small details moved" if weak_subjects else f"replanned: {state} plan"
    if not picture.is_file():
        return PlanOutcome(number, "failed", f"{picture.name} is missing")
    attempts, time_limit = read_planning(root)
    base = plan_prompt(page, book, picture_identity(picture), limits)
    if feedback:
        base += (
            "\nThe previous motion plan failed layer cutting. "
            f"Revise the box or guide points to fix this and save again:\n- {feedback}"
        )
    refusals: list[str] = ["no attempts configured"]
    with tempfile.TemporaryDirectory(prefix="kiddo-plan-") as tmp:
        out = Path(tmp) / "plan.json"
        for attempt in range(1, attempts + 1):
            text = base
            if attempt > 1:
                text += "\nThe last attempt was refused. Fix these problems and save again:\n"
                text += "\n".join(f"- {problem}" for problem in refusals[:20])
            command = build_codex_command(
                binary,
                sys.executable,
                [
                    "-m",
                    "video_pipeline.plan_mcp",
                    "--picture",
                    str(picture),
                    "--page",
                    str(number),
                    "--out",
                    str(out),
                    "--root",
                    str(root),
                ],
                {"PYTHONPATH": str(PROJECT_ROOT)},
                prompt=text,
                images=[picture],
            )
            stamp = time.strftime("%Y%m%d-%H%M%S")
            log = folder.build_dir / "agent" / f"{stamp}-plan-p{number:02d}-{attempt}.jsonl"
            result = (provider or run_codex)(command, log, timeout_s=time_limit)
            if not out.exists():
                refusals = _refusals(result)
                continue
            try:
                plan = load_plan(out, limits)  # the tool validated it; check again on the way in
                selection_errors = subject_selection_problems(plan)
                if selection_errors:
                    raise PlanError("; ".join(selection_errors))
            except PlanError as exc:
                refusals = [str(exc)]
                out.unlink(missing_ok=True)
                continue
            if target.exists():
                shutil.copyfile(target, target.with_name(target.name + ".bak"))
            save_plan(target, plan)
            return PlanOutcome(number, "written", replanned)
    return PlanOutcome(number, "failed", refusals[0])


def plan_book(
    folder: BookFolder,
    limits: Limits,
    *,
    root: Path,
    pages: list[int] | None = None,
    force: bool = False,
    provider: Provider | None = None,
    binary: Path | None = None,
    log: Callable[[str], None] = print,
    feedback: str | None = None,
) -> list[PlanOutcome]:
    """Plan every story page (or only `pages`). Covers and maps are not pages and get no plan.
    A failing page never stops the others; AgentUnavailable is raised before any page."""
    book = json.loads(folder.book_json.read_text(encoding="utf-8"))
    binary = binary or codex_status()
    outcomes: list[PlanOutcome] = []
    for page in sorted(book["pages"], key=lambda p: int(p["page_number"])):
        if pages and int(page["page_number"]) not in pages:
            continue
        outcome = plan_page(
            folder,
            page,
            limits,
            binary=binary,
            book=book,
            root=root,
            force=force,
            provider=provider,
            feedback=feedback,
        )
        reason = f" - {outcome.reason}" if outcome.reason else ""
        log(f"  page {outcome.page_number:02d}: {outcome.status}{reason}")
        outcomes.append(outcome)
    return outcomes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m video_pipeline.motion_plan",
        description="Write motion plans for a book's page pictures (spec 009).",
    )
    parser.add_argument("--book", required=True)
    parser.add_argument("--page", type=int, action="append", help="plan only this page (repeat)")
    parser.add_argument("--force", action="store_true", help="replace existing plans (.bak kept)")
    parser.add_argument(
        "--feedback",
        default=None,
        help="extra guidance (e.g. a layer-cutting failure) included when replanning",
    )
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--books-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        folder = book_folder(args.book, args.root, args.books_dir)
        outcomes = plan_book(
            folder,
            load_limits(Path(args.root) / "config"),
            root=Path(args.root),
            pages=args.page,
            force=args.force,
            feedback=args.feedback,
        )
    except (LibraryError, AgentUnavailable, PlanError, OSError, KeyError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    written = sum(o.status == "written" for o in outcomes)
    kept = sum(o.status == "kept" for o in outcomes)
    failed = [o for o in outcomes if o.status == "failed"]
    print(f"{written} written, {kept} kept, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

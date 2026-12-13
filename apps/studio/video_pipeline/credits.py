"""Spec 034: 3D opening book-cover card and dynamic 2D graphic-novel animated movie end credits
+ clean uncovered Giggle & Snooze logo card for dramatized multi-character story videos."""

from __future__ import annotations

import math
import random
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from video_pipeline.dramatize import OFFICIAL_BOOKS_URL
from video_pipeline.library import PROJECT_ROOT

if TYPE_CHECKING:
    from video_pipeline.timeline import RenderConfig

COVER_OPEN_SECONDS = 4.0
LOGO_OPEN_SECONDS = COVER_OPEN_SECONDS  # backwards-compatible alias
TITLE_CARD_SECONDS = 3.8
CAST_BEAT_SECONDS = 3.2
CREW_BEAT_SECONDS = 3.0
DEDICATION_BEAT_SECONDS = 3.2
CAST_CARD_SECONDS = CAST_BEAT_SECONDS  # compatibility constant
CREW_CARD_SECONDS = CREW_BEAT_SECONDS  # compatibility constant
LOGO_HOLD_SECONDS = 4.2
CREDITS_SCROLL_PX_PER_S = 115.0  # kept for legacy roll helper compatibility
MIN_ROLL_SECONDS = 8.0
CREDITS_STYLE_VERSION = 7

# Default graphic-novel cosmic twilight palette (auto-adapted per book from cover_front.png)
_BG_CENTER = (22, 20, 68)
_BG_EDGE = (8, 9, 32)
_STREAK_PRIMARY = (214, 38, 128)
_STREAK_SECONDARY = (32, 206, 134)
_HEADING_TOP = (255, 234, 78)
_HEADING_BOTTOM = (255, 158, 26)
_ROLE_AQUA = (156, 244, 224)
_STAR_GOLD = (255, 222, 78)
_WHITE = (255, 255, 255)
_CREAM = (248, 244, 232)
_INK = (12, 14, 38)

# Legacy constants retained for any callers importing them
_SKY_TOP = _BG_CENTER
_SKY_BOTTOM = _BG_EDGE
_GOLD = _HEADING_TOP
_CYAN = _ROLE_AQUA
_MUTED = _CREAM

_DISPLAY_FONT_CANDIDATES = (
    "LilitaOne-Regular.ttf",
    "Sniglet-ExtraBold.ttf",
    "Andika-Bold.ttf",
)
_NAME_FONT_CANDIDATES = (
    "Sniglet-ExtraBold.ttf",
    "LilitaOne-Regular.ttf",
    "Andika-Bold.ttf",
)
_HANDWRITTEN_FONT_CANDIDATES = (
    "PatrickHand-Regular.ttf",
    "Andika-Regular.ttf",
)


@dataclass(frozen=True)
class CreditBlock:
    heading: str
    rows: tuple[tuple[str | None, str], ...]  # (left_role_or_none, right_or_centered_name)


@dataclass(frozen=True)
class CreditBeat:
    """One animated credits beat (opening title, 1–2 names card, dedication, or final logo)."""

    kind: str  # "title" | "cast" | "crew" | "dedication" | "logo"
    heading: str
    rows: tuple[tuple[str | None, str], ...]
    duration_s: float
    morph_style: str  # "bloom" | "rise" | "sway" | "settle"
    seed: int = 0


@dataclass(frozen=True)
class CreditsPalette:
    bg_center: tuple[int, int, int] = _BG_CENTER
    bg_edge: tuple[int, int, int] = _BG_EDGE
    streak_primary: tuple[int, int, int] = _STREAK_PRIMARY
    streak_secondary: tuple[int, int, int] = _STREAK_SECONDARY
    heading_top: tuple[int, int, int] = _HEADING_TOP
    heading_bottom: tuple[int, int, int] = _HEADING_BOTTOM
    role_color: tuple[int, int, int] = _ROLE_AQUA
    star_gold: tuple[int, int, int] = _STAR_GOLD
    white: tuple[int, int, int] = _WHITE
    cream: tuple[int, int, int] = _CREAM
    ink: tuple[int, int, int] = _INK

    # Legacy attribute aliases for backwards compatibility
    @property
    def sky_top(self) -> tuple[int, int, int]:
        return self.bg_center

    @property
    def sky_bottom(self) -> tuple[int, int, int]:
        return self.bg_edge

    @property
    def primary(self) -> tuple[int, int, int]:
        return self.heading_top

    @property
    def accent(self) -> tuple[int, int, int]:
        return self.streak_secondary


def resolve_logo_path(root: Path = PROJECT_ROOT, configured: str = "") -> Path | None:
    """Find the best available Giggle & Snooze logo image on disk."""
    root = Path(root)
    candidates: list[Path] = []
    if configured:
        p = Path(configured)
        candidates.append(p if p.is_absolute() else root / p)
    for rel in (
        "assets/brand/giggle_and_snooze_logo_3d.png",
        "assets/brand/giggle_and_snooze_logo.png",
        "assets/brand/giggle_and_snooze_logo.jpeg",
    ):
        candidates.append(root / rel)
        if root != PROJECT_ROOT:
            candidates.append(PROJECT_ROOT / rel)
    for path in candidates:
        if path.is_file():
            return path
    return None


def discover_credit_stickers(illustrations_dir: Path | None) -> list[Path]:
    """Return sorted custom character sticker paths in `<illustrations>/credits/` if present."""
    if illustrations_dir is None:
        return []
    cdir = Path(illustrations_dir) / "credits"
    if not cdir.is_dir():
        return []
    exts = {".png", ".jpg", ".jpeg", ".webp"}
    return sorted(p for p in cdir.iterdir() if p.is_file() and p.suffix.lower() in exts)


def _load_font(root: Path, filename: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for base in (Path(root), PROJECT_ROOT):
        path = base / "assets" / "fonts" / filename
        if path.is_file():
            try:
                return ImageFont.truetype(str(path), size)
            except OSError:
                pass
    return ImageFont.load_default()


def _load_first_font(
    root: Path,
    candidates: Sequence[str],
    size: int,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for name in candidates:
        for base in (Path(root), PROJECT_ROOT):
            path = base / "assets" / "fonts" / name
            if path.is_file():
                try:
                    return ImageFont.truetype(str(path), size)
                except OSError:
                    continue
    return _load_font(root, "Andika-Bold.ttf", size)


def _load_cover_font(root: Path, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load bold comic/storybook display font (`LilitaOne` -> `Sniglet` -> `Andika-Bold`)."""
    return _load_first_font(root, _DISPLAY_FONT_CANDIDATES, size)


def _load_name_font(root: Path, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load chunky bubbly Giggle & Snooze style name font (`Sniglet` -> `LilitaOne` -> `Andika`)."""
    return _load_first_font(root, _NAME_FONT_CANDIDATES, size)


def _load_handwritten_font(root: Path, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load kids-friendly handwritten role font (`PatrickHand` -> `Andika`)."""
    return _load_first_font(root, _HANDWRITTEN_FONT_CANDIDATES, size)


# --- Dynamic per-book graphic-novel palette extraction ---------------------------------------


def _hsv_to_rgb(h: float, s: float, v: float) -> tuple[int, int, int]:
    """Convert OpenCV-style HSV (h in [0,180), s,v in [0,255]) to RGB uint8 tuple."""
    px = np.uint8([[[int(round(h)) % 180, int(np.clip(s, 0, 255)), int(np.clip(v, 0, 255))]]])
    rgb = cv2.cvtColor(px, cv2.COLOR_HSV2RGB)[0, 0]
    return int(rgb[0]), int(rgb[1]), int(rgb[2])


def extract_book_credits_palette(
    cover_path: Path | None,
    story_art_paths: Sequence[Path] = (),
) -> CreditsPalette:
    """Derive a book-matched 2D graphic-novel credits palette directly from the book's artwork.

    Guarantees deep, cinema-legible dark-ink sky tones while pulling the book's two most
    distinctive vibrant accent hues for the animated corner streaks, heading bevels, and role tints.
    """
    sample_path = cover_path if (cover_path is not None and Path(cover_path).is_file()) else None
    if sample_path is None:
        for p in story_art_paths:
            if Path(p).is_file():
                sample_path = Path(p)
                break
    if sample_path is None:
        return CreditsPalette()

    try:
        with Image.open(sample_path) as im:
            small = im.convert("RGB").resize((160, 90), Image.Resampling.BILINEAR)
            rgb = np.asarray(small, dtype=np.uint8)
    except OSError:
        return CreditsPalette()

    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    H = hsv[:, :, 0].astype(np.float32)
    S = hsv[:, :, 1].astype(np.float32)
    V = hsv[:, :, 2].astype(np.float32)

    # 1. Deep atmospheric base hue from the darkest saturated pixels (sky/shadows)
    dark_mask = (V < 95) & (S > 45)
    if np.count_nonzero(dark_mask) > 80:
        dark_h = float(np.median(H[dark_mask]))
        bg_center = _hsv_to_rgb(dark_h, 178, 66)
        bg_edge = _hsv_to_rgb(dark_h, 200, 30)
    else:
        bg_center = _BG_CENTER
        bg_edge = _BG_EDGE

    # 2. Two contrasting vibrant accent hues (excluding orange/yellow-gold reserved for headings)
    vib_mask = (S > 115) & (V > 90) & ((H < 8) | (H > 34))
    streak_primary = _STREAK_PRIMARY
    streak_secondary = _STREAK_SECONDARY
    if np.count_nonzero(vib_mask) > 60:
        vib_h = H[vib_mask]
        hist, _ = np.histogram(vib_h, bins=36, range=(0.0, 180.0))
        order = np.argsort(hist)[::-1]
        picked_bins: list[int] = []
        for b in order:
            if hist[b] < 12:
                break
            hue_deg = (b + 0.5) * 5.0
            if any(min(abs(hue_deg - pb), 180.0 - abs(hue_deg - pb)) < 32.0 for pb in picked_bins):
                continue
            picked_bins.append(int(round(hue_deg)))
            if len(picked_bins) == 2:
                break
        if len(picked_bins) >= 1:
            streak_primary = _hsv_to_rgb(picked_bins[0], 210, 215)
        if len(picked_bins) >= 2:
            streak_secondary = _hsv_to_rgb(picked_bins[1], 205, 208)
        elif len(picked_bins) == 1:
            streak_secondary = _hsv_to_rgb((picked_bins[0] + 65) % 180, 195, 210)

    # Prefer warmer/magenta-ish hue as primary streak and cooler/emerald-aqua hue as secondary bevel/role
    p_hsv = cv2.cvtColor(np.uint8([[list(streak_primary)]]), cv2.COLOR_RGB2HSV)[0, 0]
    s_hsv = cv2.cvtColor(np.uint8([[list(streak_secondary)]]), cv2.COLOR_RGB2HSV)[0, 0]
    if 55 <= int(p_hsv[0]) <= 115 and not (55 <= int(s_hsv[0]) <= 115):
        streak_primary, streak_secondary = streak_secondary, streak_primary
        s_hsv = p_hsv

    role_color = _hsv_to_rgb(float(s_hsv[0]), 95, 246)
    return CreditsPalette(
        bg_center=bg_center,
        bg_edge=bg_edge,
        streak_primary=streak_primary,
        streak_secondary=streak_secondary,
        heading_top=_HEADING_TOP,
        heading_bottom=_HEADING_BOTTOM,
        role_color=role_color,
        star_gold=_STAR_GOLD,
        white=_WHITE,
        cream=_CREAM,
        ink=_INK,
    )


# --- Backdrop, halftone, comic streaks & live background animator ----------------------------


def _make_backdrop(
    size: tuple[int, int],
    center_rgb: tuple[int, int, int] = _BG_CENTER,
    edge_rgb: tuple[int, int, int] = _BG_EDGE,
) -> np.ndarray:
    """Deep graphic-novel radial-gradient backdrop with subtle screenprint paper grain."""
    w, h = size
    y = np.linspace(-1.0, 1.0, h, dtype=np.float32)[:, None]
    x = np.linspace(-1.0, 1.0, w, dtype=np.float32)[None, :]
    r = np.clip(np.sqrt(x * x * 0.68 + y * y * 0.92), 0.0, 1.0)
    bg = np.empty((h, w, 3), dtype=np.float32)
    for c in range(3):
        bg[:, :, c] = center_rgb[c] * (1.0 - r) + edge_rgb[c] * r
    rng = np.random.default_rng(42)
    grain = rng.normal(0.0, 2.2, size=(h, w, 1)).astype(np.float32)
    return np.clip(bg + grain, 0, 255).astype(np.uint8)


def _make_sky_backdrop(
    size: tuple[int, int],
    top_rgb: tuple[int, int, int] = _BG_CENTER,
    bottom_rgb: tuple[int, int, int] = _BG_EDGE,
) -> np.ndarray:
    """Compatibility alias returning the deep graphic-novel radial backdrop."""
    return _make_backdrop(size, center_rgb=top_rgb, edge_rgb=bottom_rgb)


def _make_halftone_corner_mask(size: tuple[int, int], pitch: int = 12) -> np.ndarray:
    """Crisp Ben-Day comic halftone dot mask concentrated in the 4 outer corners (H, W) float32."""
    w, h = size
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    nx = (xx / max(w - 1, 1)) * 2.0 - 1.0
    ny = (yy / max(h - 1, 1)) * 2.0 - 1.0
    # Corner intensity (0 in open center, strong in corners)
    corner = np.clip((np.sqrt(nx * nx * 0.85 + ny * ny * 1.15) - 0.62) / 0.72, 0.0, 1.0)
    corner = corner * corner

    # Diagonal rotated Ben-Day dot grid
    ang = math.radians(28.0)
    u = xx * math.cos(ang) - yy * math.sin(ang)
    v = xx * math.sin(ang) + yy * math.cos(ang)
    du = (u % pitch) - (pitch * 0.5)
    dv = (v % pitch) - (pitch * 0.5)
    dist = np.sqrt(du * du + dv * dv) / (pitch * 0.52)
    radius = 0.22 + 0.68 * corner
    dots = np.clip((radius - dist) * 4.5, 0.0, 1.0)
    return (dots * corner).astype(np.float32)


def _draw_jagged_streaks_layer(
    size: tuple[int, int],
    palette: CreditsPalette,
) -> Image.Image:
    """Pre-render crisp bold-inked angular comic nebula streaks framing the 4 corners (RGBA)."""
    w, h = size
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)

    def _pt(fx: float, fy: float) -> tuple[int, int]:
        return round(fx * w), round(fy * h)

    p_col = (*palette.streak_primary, 215)
    p_hi = (
        min(255, palette.streak_primary[0] + 38),
        min(255, palette.streak_primary[1] + 24),
        min(255, palette.streak_primary[2] + 32),
        225,
    )
    s_col = (*palette.streak_secondary, 185)
    ink = (*palette.ink, 235)

    # Top-left jagged primary + secondary cosmic ribbon
    tl_main = [_pt(-0.03, 0.28), _pt(0.08, 0.17), _pt(0.16, 0.14), _pt(0.28, 0.04), _pt(0.39, -0.02),
               _pt(0.25, -0.02), _pt(0.14, 0.08), _pt(0.05, 0.11), _pt(-0.03, 0.19)]
    tl_accent = [_pt(-0.02, 0.41), _pt(0.06, 0.30), _pt(0.12, 0.25), _pt(0.07, 0.25), _pt(-0.02, 0.34)]
    tl_shard = [_pt(0.11, 0.07), _pt(0.22, -0.01), _pt(0.17, -0.01), _pt(0.09, 0.06)]
    tl_hi = [_pt(0.02, 0.22), _pt(0.11, 0.14), _pt(0.21, 0.07), _pt(0.16, 0.09), _pt(0.07, 0.15)]

    # Bottom-right jagged primary + secondary cosmic ribbon
    br_main = [_pt(1.03, 0.66), _pt(0.93, 0.78), _pt(0.84, 0.84), _pt(0.71, 0.94), _pt(0.58, 1.03),
               _pt(0.76, 1.03), _pt(0.88, 0.91), _pt(0.97, 0.84), _pt(1.03, 0.76)]
    br_accent = [_pt(1.02, 0.54), _pt(0.94, 0.65), _pt(0.88, 0.72), _pt(0.94, 0.70), _pt(1.02, 0.60)]
    br_shard = [_pt(0.82, 0.96), _pt(0.91, 0.89), _pt(0.96, 0.89), _pt(0.87, 0.97)]
    br_hi = [_pt(0.98, 0.73), _pt(0.89, 0.83), _pt(0.78, 0.92), _pt(0.84, 0.90), _pt(0.94, 0.81)]

    # Subtle top-right & bottom-left counter-slashes
    tr_slash = [_pt(0.82, -0.02), _pt(0.94, 0.06), _pt(1.03, 0.13), _pt(1.03, 0.06), _pt(0.91, -0.02)]
    bl_slash = [_pt(-0.03, 0.84), _pt(0.08, 0.92), _pt(0.20, 1.03), _pt(0.11, 1.03), _pt(-0.03, 0.92)]

    for poly, fill in (
        (tl_main, p_col),
        (tl_hi, p_hi),
        (tl_accent, s_col),
        (tl_shard, s_col),
        (br_main, p_col),
        (br_hi, p_hi),
        (br_accent, s_col),
        (br_shard, s_col),
        (tr_slash, (*palette.streak_primary, 130)),
        (bl_slash, (*palette.streak_primary, 135)),
    ):
        draw.polygon(poly, fill=fill, outline=ink)

    return layer


def _draw_four_point_star(
    frame: np.ndarray,
    cx: float,
    cy: float,
    radius: float,
    color_rgb: tuple[int, int, int],
    ink_rgb: tuple[int, int, int],
    alpha: float,
    angle_rad: float = 0.0,
) -> None:
    """Draw a crisp 2D graphic-novel 4-point star with dark ink contour and warm soft glow."""
    if radius < 2.0 or alpha <= 0.02:
        return
    fh, fw = frame.shape[:2]
    pad = int(radius * 2.2) + 4
    x0, x1 = max(0, int(cx) - pad), min(fw, int(cx) + pad + 1)
    y0, y1 = max(0, int(cy) - pad), min(fh, int(cy) + pad + 1)
    if x1 <= x0 or y1 <= y0:
        return

    # Subtle soft starlight halo behind the crisp star
    yy, xx = np.mgrid[y0:y1, x0:x1].astype(np.float32)
    dist = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
    halo = np.clip(1.0 - dist / (radius * 1.9), 0.0, 1.0) ** 2.2 * (0.30 * alpha)
    col_arr = np.array(color_rgb, dtype=np.float32)
    frame[y0:y1, x0:x1] = frame[y0:y1, x0:x1] * (1.0 - halo[..., None]) + col_arr * halo[..., None]

    # Sharp 8-vertex 4-point star polygon
    inner = radius * 0.24
    pts = []
    for k in range(8):
        a = angle_rad + k * (math.pi / 4.0)
        r = radius if (k % 2 == 0) else inner
        pts.append([round(cx + math.cos(a) * r - x0), round(cy + math.sin(a) * r - y0)])
    poly = np.array([pts], dtype=np.int32)
    patch_h, patch_w = y1 - y0, x1 - x0
    mask = np.zeros((patch_h, patch_w), dtype=np.uint8)
    outline = np.zeros((patch_h, patch_w), dtype=np.uint8)
    cv2.fillPoly(mask, poly, 255, lineType=cv2.LINE_AA)
    cv2.polylines(outline, poly, True, 255, thickness=max(1, round(radius * 0.08)), lineType=cv2.LINE_AA)

    ink_a = (outline.astype(np.float32) / 255.0) * (alpha * 0.85)
    fill_a = (mask.astype(np.float32) / 255.0) * alpha
    ink_arr = np.array(ink_rgb, dtype=np.float32)
    region = frame[y0:y1, x0:x1]
    region = region * (1.0 - ink_a[..., None]) + ink_arr * ink_a[..., None]
    region = region * (1.0 - fill_a[..., None]) + col_arr * fill_a[..., None]
    frame[y0:y1, x0:x1] = region


class _GraphicNovelSkyAnimator:
    """Renders a live, breathing 2D graphic-novel halftone sky for every frame of the credits."""

    def __init__(self, size: tuple[int, int], palette: CreditsPalette, seed: int = 101) -> None:
        self.w, self.h = size
        self.palette = palette
        self.base_bg = _make_backdrop(size, palette.bg_center, palette.bg_edge).astype(np.float32)
        self.halftone = _make_halftone_corner_mask(size, pitch=max(8, round(self.h * 0.011)))
        self.streaks_rgba = np.asarray(_draw_jagged_streaks_layer(size, palette), dtype=np.float32)

        # Precompute corner glow maps (top-left primary, bottom-right secondary)
        yy, xx = np.mgrid[0:self.h, 0:self.w].astype(np.float32)
        nx, ny = xx / max(self.w - 1, 1), yy / max(self.h - 1, 1)
        self.glow_tl = np.exp(-((nx / 0.34) ** 2 + (ny / 0.38) ** 2)).astype(np.float32)
        self.glow_br = np.exp(-(((1.0 - nx) / 0.38) ** 2 + ((1.0 - ny) / 0.42) ** 2)).astype(np.float32)

        # Deterministic twinkling 4-point comic stars around the outer perimeter (center stays open)
        rng = random.Random(seed)
        anchors = [
            (0.07, 0.10, 26),
            (0.14, 0.28, 16),
            (0.05, 0.48, 18),
            (0.12, 0.85, 32),
            (0.22, 0.90, 14),
            (0.86, 0.14, 34),
            (0.93, 0.21, 18),
            (0.89, 0.46, 15),
            (0.93, 0.87, 24),
            (0.79, 0.93, 14),
            (0.26, 0.09, 13),
            (0.75, 0.08, 15),
        ]
        scale = self.h / 1080.0
        self.stars = [
            (
                fx * self.w,
                fy * self.h,
                rad * scale,
                rng.uniform(0.0, math.tau),
                rng.uniform(1.6, 3.0),
                rng.uniform(-0.08, 0.08),
            )
            for fx, fy, rad in anchors
        ]

        # 26 drifting golden stardust specks
        self.dust = [
            (
                rng.uniform(0.02, 0.98),
                rng.uniform(0.02, 0.98),
                max(2, round(rng.uniform(2.0, 4.8) * scale)),
                rng.uniform(0.012, 0.032),
                rng.uniform(-0.008, 0.008),
                rng.uniform(0.0, math.tau),
            )
            for _ in range(26)
        ]

    def render(self, t: float) -> np.ndarray:
        """Render frame at time `t` seconds as float32 RGB (H, W, 3)."""
        w, h = self.w, self.h
        pal = self.palette
        frame = self.base_bg.copy()

        # 1. Breathing atmospheric corner glows (primary top-left, secondary bottom-right)
        g1 = 0.14 + 0.06 * math.sin(t * 1.15)
        g2 = 0.22 + 0.08 * math.sin(t * 0.95 + 1.4)
        p_col = np.array(pal.streak_primary, dtype=np.float32)
        s_col = np.array(pal.streak_secondary, dtype=np.float32)
        frame += (self.glow_tl * g1)[..., None] * p_col + (self.glow_br * g2)[..., None] * s_col

        # 2. Animated Ben-Day halftone corner shimmer
        ht_pulse = 0.15 + 0.05 * math.sin(t * 1.5)
        ht_col = np.array(
            [
                min(255, pal.bg_center[0] + 52),
                min(255, pal.bg_center[1] + 44),
                min(255, pal.bg_center[2] + 92),
            ],
            dtype=np.float32,
        )
        ht_a = self.halftone * ht_pulse
        frame = frame * (1.0 - ht_a[..., None]) + ht_col * ht_a[..., None]

        # 3. Gently drifting / breathing jagged inked corner streaks
        dx = math.sin(t * 0.85) * (w * 0.008)
        dy = math.cos(t * 0.72) * (h * 0.009)
        mat = np.array([[1.0, 0.0, dx], [0.0, 1.0, dy]], dtype=np.float32)
        shifted = cv2.warpAffine(
            self.streaks_rgba,
            mat,
            (w, h),
            flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=(0.0, 0.0, 0.0, 0.0),
        )
        sa = shifted[:, :, 3:4] / 255.0
        frame = frame * (1.0 - sa) + shifted[:, :, :3] * sa

        # 4. Gently drifting cosmic stardust specks
        gold_arr = np.array(pal.star_gold, dtype=np.float32)
        for fx0, fy0, rad, vy, vx, phase in self.dust:
            px = int(((fx0 + t * vx) % 1.0) * w)
            py = int(((fy0 - t * vy) % 1.0) * h)
            # Keep specks subtle when passing behind center text
            in_center = (0.24 * w < px < 0.76 * w) and (0.22 * h < py < 0.78 * h)
            twinkle = 0.45 + 0.55 * math.sin(t * 2.4 + phase)
            a = (0.22 if in_center else 0.78) * twinkle
            y0, y1 = max(0, py - rad), min(h, py + rad + 1)
            x0, x1 = max(0, px - rad), min(w, px + rad + 1)
            if y1 <= y0 or x1 <= x0:
                continue
            yy, xx = np.mgrid[y0:y1, x0:x1]
            d = np.sqrt(((xx - px) / max(rad, 1)) ** 2 + ((yy - py) / max(rad, 1)) ** 2)
            m = np.clip(1.0 - d, 0.0, 1.0) * a
            frame[y0:y1, x0:x1] = frame[y0:y1, x0:x1] * (1.0 - m[..., None]) + gold_arr * m[..., None]

        # 5. Twinkling 4-point comic stars around perimeter
        for sx, sy, srad, phase, speed, drift in self.stars:
            pulse = 0.78 + 0.26 * math.sin(t * speed + phase)
            alpha = 0.72 + 0.28 * math.sin(t * speed * 0.9 + phase + 0.6)
            bob_y = math.sin(t * 0.9 + phase) * (h * 0.004)
            _draw_four_point_star(
                frame,
                sx,
                sy + bob_y,
                srad * pulse,
                pal.star_gold,
                pal.ink,
                alpha,
                angle_rad=math.sin(t * 0.7 + phase) * drift,
            )

        # 6. Occasional crisp comic shooting star across an outer corner (never behind center text)
        cycle = 4.2
        local = t % cycle
        if 0.4 <= local <= 1.25:
            p = (local - 0.4) / 0.85
            idx = int(t // cycle) % 2
            if idx == 0:
                x_s, y_s = w * (0.72 + 0.24 * p), h * (0.04 + 0.14 * p)
                x_e, y_e = x_s - w * 0.065, y_s - h * 0.038
            else:
                x_s, y_s = w * (0.04 + 0.22 * p), h * (0.78 + 0.16 * p)
                x_e, y_e = x_s - w * 0.055, y_s - h * 0.040
            fade = math.sin(p * math.pi)
            overlay = np.zeros((h, w), dtype=np.uint8)
            cv2.line(
                overlay,
                (round(x_e), round(y_e)),
                (round(x_s), round(y_s)),
                255,
                thickness=max(2, round(h * 0.003)),
                lineType=cv2.LINE_AA,
            )
            ma = (overlay.astype(np.float32) / 255.0) * (0.75 * fade)
            frame = frame * (1.0 - ma[..., None]) + gold_arr * ma[..., None]
            _draw_four_point_star(frame, x_s, y_s, max(7.0, h * 0.012) * fade, pal.white, pal.ink, 0.9 * fade)

        return np.clip(frame, 0, 255)


# --- Typography helpers (graphic-novel gradient comic display + kids handwritten) ------------


def _draw_cover_text(
    draw: ImageDraw.ImageDraw,
    pos: tuple[int, int],
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int],
    outline: tuple[int, int, int] = _INK,
    *,
    stroke_w: int = 5,
    extrude: tuple[int, int] = (4, 6),
    extrude_color: tuple[int, int, int] | None = None,
) -> None:
    """Draw bold comic-book lettering: crisp colored/ink offset bevel + heavy dark ink outline + fill."""
    x, y = pos
    dx, dy = extrude
    ext_col = extrude_color if extrude_color is not None else outline
    if dx or dy:
        draw.text(
            (x + dx, y + dy),
            text,
            font=font,
            fill=ext_col,
            stroke_width=stroke_w,
            stroke_fill=outline,
        )
    draw.text(
        (x, y),
        text,
        font=font,
        fill=fill,
        stroke_width=stroke_w,
        stroke_fill=outline,
    )


def _draw_gradient_comic_heading(
    canvas: Image.Image,
    pos: tuple[int, int],
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    top_rgb: tuple[int, int, int],
    bottom_rgb: tuple[int, int, int],
    bevel_rgb: tuple[int, int, int],
    ink_rgb: tuple[int, int, int],
    *,
    stroke_w: int = 6,
    extrude: tuple[int, int] = (4, 7),
) -> None:
    """Draw chunky sunny-gold-to-orange comic display heading with emerald/accent 3D bevel + ink outline."""
    x, y = pos
    draw = ImageDraw.Draw(canvas)
    dx, dy = extrude
    # 1. Accent 3D offset bevel outlined in dark ink
    if dx or dy:
        draw.text(
            (x + dx, y + dy),
            text,
            font=font,
            fill=(*bevel_rgb, 255),
            stroke_width=stroke_w,
            stroke_fill=(*ink_rgb, 255),
        )
    # 2. Heavy dark ink outline
    draw.text(
        (x, y),
        text,
        font=font,
        fill=(*ink_rgb, 255),
        stroke_width=stroke_w,
        stroke_fill=(*ink_rgb, 255),
    )
    # 3. Vertical yellow-to-orange gradient face masked to the glyphs
    bbox = draw.textbbox((x, y), text, font=font)
    bx0, by0, bx1, by1 = max(0, bbox[0] - 4), max(0, bbox[1] - 4), min(canvas.width, bbox[2] + 4), min(canvas.height, bbox[3] + 4)
    gw, gh = max(1, bx1 - bx0), max(1, by1 - by0)
    glyph_mask = Image.new("L", (gw, gh), 0)
    ImageDraw.Draw(glyph_mask).text((x - bx0, y - by0), text, font=font, fill=255)
    t = np.linspace(0.0, 1.0, gh, dtype=np.float32)[:, None]
    grad = np.empty((gh, gw, 4), dtype=np.uint8)
    for c in range(3):
        grad[:, :, c] = np.clip(top_rgb[c] * (1.0 - t) + bottom_rgb[c] * t, 0, 255).astype(np.uint8)
    grad[:, :, 3] = np.asarray(glyph_mask, dtype=np.uint8)
    canvas.alpha_composite(Image.fromarray(grad, mode="RGBA"), (bx0, by0))


def _draw_clean_credit_text(
    draw: ImageDraw.ImageDraw,
    pos: tuple[int, int],
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int] = _WHITE,
    *,
    shadow_alpha: int = 160,
) -> None:
    """Crisp readable credit text with clean dark-ink drop shadow."""
    x, y = pos
    draw.text((x + 2, y + 3), text, font=font, fill=(10, 12, 32, shadow_alpha))
    draw.text((x, y), text, font=font, fill=(*fill, 255))


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    max_lines: int = 3,
) -> list[str]:
    """Wrap `text` into balanced lines fitting within `max_width`."""
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        trial = f"{current} {word}"
        box = draw.textbbox((0, 0), trial, font=font)
        if (box[2] - box[0]) <= max_width or len(lines) >= max_lines - 1:
            current = trial
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


# --- Image cutout helpers (cover title & optional stickers) ----------------------------------


def cutout_white_background(im: Image.Image) -> Image.Image:
    """Remove a solid white exterior background cleanly using FIXED_RANGE flood-fill."""
    rgb = np.asarray(im.convert("RGB"), dtype=np.uint8)
    h, w = rgb.shape[:2]
    mask = np.zeros((h + 2, w + 2), np.uint8)
    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    flags = 4 | (255 << 8) | cv2.FLOODFILL_MASK_ONLY | cv2.FLOODFILL_FIXED_RANGE
    for seed in [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]:
        cv2.floodFill(bgr.copy(), mask, seed, (0, 0, 0), (16, 16, 16), (16, 16, 16), flags=flags)
    bg = mask[1:-1, 1:-1] == 255
    pure_white = (rgb[:, :, 0] > 246) & (rgb[:, :, 1] > 246) & (rgb[:, :, 2] > 246) & (~bg)
    num_lbl, lbls, stats, _ = cv2.connectedComponentsWithStats(pure_white.astype(np.uint8), connectivity=4)
    for lid in range(1, num_lbl):
        if stats[lid, cv2.CC_STAT_AREA] > (h * w * 0.004):
            bg |= lbls == lid
    fg = (~bg).astype(np.uint8) * 255
    fg = cv2.erode(fg, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)), iterations=1)
    fg = cv2.GaussianBlur(fg, (3, 3), 0.6)
    arr = np.dstack([rgb, fg])
    ys, xs = np.where(fg > 16)
    if ys.size > 0:
        y0, y1 = max(0, int(ys.min()) - 6), min(h, int(ys.max()) + 7)
        x0, x1 = max(0, int(xs.min()) - 6), min(w, int(xs.max()) + 7)
        arr = arr[y0:y1, x0:x1]
    return Image.fromarray(arr, mode="RGBA")


def extract_cover_title_cutout(
    cover_path: Path | None,
    *,
    max_w: int = 1120,
    max_h: int = 560,
) -> Image.Image | None:
    """Cut out the full painted hand-inked book title directly from `cover_front.png` (RGBA).

    Uses a generous central ROI (so tall multi-line titles never clip at the bottom) and keeps
    both the bright letter faces and their adjacent colored 3D bevel + dark ink outline.
    Returns None if no clean title block is found.
    """
    if cover_path is None or not Path(cover_path).is_file():
        return None
    try:
        with Image.open(cover_path) as im:
            rgb = np.asarray(im.convert("RGB"), dtype=np.uint8)
    except OSError:
        return None

    h, w = rgb.shape[:2]
    if w < 200 or h < 120:
        return None

    x0, x1 = round(w * 0.31), round(w * 0.76)
    y0, y1 = round(h * 0.14), round(h * 0.72)
    roi = rgb[y0:y1, x0:x1]
    rh, rw = roi.shape[:2]
    hsv = cv2.cvtColor(roi, cv2.COLOR_RGB2HSV)
    H, S, V = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]

    # Sample the dark background around the ROI border
    border = np.concatenate([hsv[0, :], hsv[-1, :], hsv[:, 0], hsv[:, -1]], axis=0)
    bg_h = float(np.median(border[:, 0]))
    bg_v = float(np.median(border[:, 2]))
    hue_dist = np.minimum(np.abs(H.astype(np.float32) - bg_h), 180.0 - np.abs(H.astype(np.float32) - bg_h))

    # Bright letter faces (high value, distinct from dark cover sky)
    bright_letters = (V > max(155.0, bg_v + 85.0)) & ((S > 80) | (V > 220)) & (hue_dist > 14.0)
    num, lbls, stats, _ = cv2.connectedComponentsWithStats(bright_letters.astype(np.uint8), connectivity=8)
    clean_core = np.zeros((rh, rw), dtype=np.uint8)
    kept_area = 0
    for i in range(1, num):
        bx, by, bw, bh, area = stats[i]
        if area < max(40, round(rh * rw * 0.00012)):
            continue
        # Reject huge background objects touching the outer ROI edge (planets/rockets)
        if bx <= 1 or by <= 1 or (bx + bw) >= rw - 1 or (by + bh) >= rh - 1:
            continue
        # Reject tiny isolated stars far from the center mass
        if area < max(110, round(rh * rw * 0.00035)) and (bx < rw * 0.08 or bx + bw > rw * 0.92):
            continue
        clean_core[lbls == i] = 255
        kept_area += int(area)

    if kept_area < (rh * rw * 0.025):
        return None

    # Include adjacent 3D bevel colors (e.g. emerald bevel right next to yellow letters) & tight ink edge
    near_letters = cv2.dilate(clean_core, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (23, 23)), iterations=1)
    bevel_px = ((V > max(90.0, bg_v + 45.0)) & (S > 90) & (hue_dist > 12.0)).astype(np.uint8) * 255
    bevel_near = cv2.bitwise_and(bevel_px, near_letters)

    dark_ink = (V < max(58.0, bg_v + 12.0)).astype(np.uint8) * 255
    tight_ring = cv2.dilate(
        cv2.bitwise_or(clean_core, bevel_near),
        cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11)),
        iterations=1,
    )
    ink_near = cv2.bitwise_and(dark_ink, tight_ring)

    combined = cv2.bitwise_or(cv2.bitwise_or(clean_core, bevel_near), ink_near)
    combined = cv2.morphologyEx(combined, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))

    num2, lbls2, _, _ = cv2.connectedComponentsWithStats(combined, connectivity=8)
    final_mask = np.zeros((rh, rw), dtype=np.uint8)
    for i in range(1, num2):
        if np.any(clean_core[lbls2 == i] > 0):
            final_mask[lbls2 == i] = 255

    alpha = cv2.GaussianBlur(final_mask, (3, 3), 0.7)
    ys, xs = np.where(alpha > 16)
    if ys.size == 0:
        return None
    ty0, ty1 = max(0, int(ys.min()) - 6), min(rh, int(ys.max()) + 7)
    tx0, tx1 = max(0, int(xs.min()) - 6), min(rw, int(xs.max()) + 7)
    cut = Image.fromarray(np.dstack([roi[ty0:ty1, tx0:tx1], alpha[ty0:ty1, tx0:tx1]]), mode="RGBA")

    scale = min(max_w / max(cut.width, 1), max_h / max(cut.height, 1))
    new_size = (max(1, round(cut.width * scale)), max(1, round(cut.height * scale)))
    return cut.resize(new_size, Image.Resampling.LANCZOS)


def load_character_sticker(
    path: Path | None,
    max_w: int,
    max_h: int,
    *,
    is_scene_fallback: bool = False,
) -> Image.Image | None:
    """Load a transparent character vignette sticker (retained for backwards compatibility)."""
    if path is None or not Path(path).is_file():
        return None
    try:
        im = Image.open(path)
    except OSError:
        return None
    if is_scene_fallback:
        rgb = im.convert("RGB")
        side = min(rgb.width, rgb.height)
        x0, y0 = (rgb.width - side) // 2, (rgb.height - side) // 2
        sq = rgb.crop((x0, y0, x0 + side, y0 + side))
        target = max(1, min(max_w, max_h) - 24)
        sq = sq.resize((target, target), Image.Resampling.LANCZOS)
        pad = 12
        out = Image.new("RGBA", (sq.width + pad * 2, sq.height + pad * 2), (0, 0, 0, 0))
        mask = Image.new("L", (sq.width, sq.height), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, sq.width - 1, sq.height - 1), radius=round(sq.width * 0.12), fill=255
        )
        ImageDraw.Draw(out).rounded_rectangle(
            (0, 0, out.width - 1, out.height - 1), radius=round(out.width * 0.13), fill=(255, 255, 255, 245)
        )
        out.paste(sq.convert("RGBA"), (pad, pad), mask)
        return out
    rgba = im if (im.mode == "RGBA" and int(np.asarray(im)[:, :, 3].min()) < 245) else cutout_white_background(im)
    scale = min(max_w / max(rgba.width, 1), max_h / max(rgba.height, 1))
    return rgba.resize((max(1, round(rgba.width * scale)), max(1, round(rgba.height * scale))), Image.Resampling.LANCZOS)


# --- Credit blocks, 1–2 name beats, and timings ----------------------------------------------


def build_credit_blocks(book: dict, script: dict) -> list[CreditBlock]:
    """Build movie-style end-credit blocks from book metadata, credits, and voice cast."""
    meta = book.get("metadata", {})
    credits_meta = script.get("credits", {}) if isinstance(script.get("credits"), dict) else {}

    story_by = str(credits_meta.get("story_by") or meta.get("author") or "Giggle & Snooze").strip()
    planning_by = str(credits_meta.get("planning_by") or "Giggle & Snooze Studio").strip()
    illustration_by = str(
        credits_meta.get("illustration_by") or meta.get("illustrator") or "Giggle & Snooze Studio"
    ).strip()
    sound_by = str(
        credits_meta.get("music_and_sound_by") or "Giggle & Snooze Sound Studio"
    ).strip()

    voice_rows: list[tuple[str | None, str]] = []
    cast = script.get("cast", {}) if isinstance(script.get("cast"), dict) else {}
    # Put character voices first, then Narrator (like animated feature film cast billing)
    for role, member in cast.items():
        if role == "storyteller" or not isinstance(member, dict):
            continue
        char_label = str(member.get("name") or role).strip()
        actor_label = str(member.get("actor") or char_label).strip()
        voice_rows.append((char_label, actor_label))
    if "storyteller" in cast:
        st = cast["storyteller"]
        voice_rows.append(("Narrator", str(st.get("actor") or st.get("name") or "Storyteller")))

    blocks = [
        CreditBlock("STORY & WRITING", ((None, story_by),)),
        CreditBlock("CREATIVE DIRECTION", ((None, planning_by),)),
        CreditBlock("ILLUSTRATION & ANIMATION", ((None, illustration_by),)),
    ]
    if voice_rows:
        blocks.append(CreditBlock("VOICE CAST", tuple(voice_rows)))
    blocks.append(CreditBlock("MUSIC & SOUND DESIGN", ((None, sound_by),)))
    blocks.append(CreditBlock("PRODUCED BY", ((None, "Giggle & Snooze"),)))
    return blocks


def build_credit_beats(book: dict, script: dict) -> list[CreditBeat]:
    """Split movie credits into airy beats showing 1–2 names at a time with varied morph styles."""
    blocks = build_credit_blocks(book, script)
    title = str(book.get("metadata", {}).get("title") or script.get("title") or "Story").strip()
    rng = random.Random(f"gns-credits-v7:{title}")
    morph_pool = ["bloom", "rise", "sway", "settle"]
    rng.shuffle(morph_pool)

    def _next_morph(idx: int) -> str:
        return morph_pool[idx % len(morph_pool)]

    beats: list[CreditBeat] = [
        CreditBeat(
            kind="title",
            heading=title,
            rows=(),
            duration_s=TITLE_CARD_SECONDS,
            morph_style="bloom",
            seed=rng.randint(1, 99999),
        )
    ]

    beat_idx = 1
    cast_block = next((b for b in blocks if b.heading == "VOICE CAST"), None)
    if cast_block and cast_block.rows:
        formatted_cast: list[tuple[str | None, str]] = []
        for role, actor in cast_block.rows:
            if not role or role.lower() == "narrator":
                formatted_cast.append(("Narrator", actor))
            else:
                formatted_cast.append((f"Voice of {role}", actor))
        for i in range(0, len(formatted_cast), 2):
            chunk = tuple(formatted_cast[i : i + 2])
            beats.append(
                CreditBeat(
                    kind="cast",
                    heading="VOICE CAST",
                    rows=chunk,
                    duration_s=CAST_BEAT_SECONDS,
                    morph_style=_next_morph(beat_idx),
                    seed=rng.randint(1, 99999),
                )
            )
            beat_idx += 1

    crew_pairs = [
        (b.heading.title().replace("&", "&"), ", ".join(n for _, n in b.rows))
        for b in blocks
        if b.heading not in ("VOICE CAST", "PRODUCED BY")
    ]
    for i in range(0, len(crew_pairs), 2):
        chunk = tuple(crew_pairs[i : i + 2])
        beats.append(
            CreditBeat(
                kind="crew",
                heading="CREATIVE TEAM",
                rows=chunk,
                duration_s=CREW_BEAT_SECONDS,
                morph_style=_next_morph(beat_idx),
                seed=rng.randint(1, 99999),
            )
        )
        beat_idx += 1

    dedication = str(book.get("metadata", {}).get("dedication") or "").strip()
    if dedication:
        beats.append(
            CreditBeat(
                kind="dedication",
                heading="DEDICATION",
                rows=((None, dedication),),
                duration_s=DEDICATION_BEAT_SECONDS,
                morph_style="bloom",
                seed=rng.randint(1, 99999),
            )
        )

    beats.append(
        CreditBeat(
            kind="logo",
            heading="Giggle & Snooze",
            rows=(),
            duration_s=LOGO_HOLD_SECONDS,
            morph_style="settle",
            seed=rng.randint(1, 99999),
        )
    )
    return beats


def credits_card_timings(
    book: dict,
    script: dict,
    width: int = 1920,
    height: int = 1080,
    root: Path = PROJECT_ROOT,
) -> list[tuple[str, float, float]]:
    """Return high-level `[(card_kind, start_s, duration_s), ...]` (`title`, `cast`, `crew`, `logo`).

    Groups consecutive 1–2 name sub-beats (and optional dedication into `crew`) so existing
    timeline SFX hooks and callers see clean `["title", "cast", "crew", "logo"]` phase boundaries
    matching the exact total credits duration.
    """
    _ = (width, height, root)
    beats = build_credit_beats(book, script)
    grouped: list[tuple[str, float, float]] = []
    cursor = 0.0
    for beat in beats:
        phase = "crew" if beat.kind == "dedication" else beat.kind
        if grouped and grouped[-1][0] == phase:
            k, st, dur = grouped[-1]
            grouped[-1] = (k, st, round(dur + beat.duration_s, 3))
        else:
            grouped.append((phase, round(cursor, 3), round(beat.duration_s, 3)))
        cursor += beat.duration_s
    return grouped


def credits_duration_seconds(
    book: dict,
    script: dict,
    width: int = 1920,
    height: int = 1080,
    root: Path = PROJECT_ROOT,
) -> float:
    """Total seconds of the animated graphic-novel movie credits + clean studio logo card."""
    beats = build_credit_beats(book, script)
    if not beats:
        return round(LOGO_HOLD_SECONDS, 2)
    return round(sum(b.duration_s for b in beats), 2)


# --- Card & overlay renderers ----------------------------------------------------------------


def render_logo_overlay(
    logo_path: Path | None,
    size: tuple[int, int] = (1920, 1080),
    *,
    website_url: str | None = None,
    root: Path = PROJECT_ROOT,
    palette: CreditsPalette | None = None,
) -> Image.Image:
    """Render the clean, uncovered Giggle & Snooze logo + official website overlay (RGBA)."""
    w, h = size
    pal = palette or CreditsPalette()
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    logo_bottom = h // 2
    if logo_path is not None and Path(logo_path).is_file():
        logo = Image.open(logo_path).convert("RGBA")
        max_h = round(h * (0.40 if website_url else 0.48))
        max_w = round(w * 0.54)
        scale = min(max_w / max(logo.width, 1), max_h / max(logo.height, 1))
        new_size = (max(1, round(logo.width * scale)), max(1, round(logo.height * scale)))
        logo = logo.resize(new_size, Image.Resampling.LANCZOS)
        x = (w - logo.width) // 2
        y = (h - logo.height) // 2 - (round(h * 0.05) if website_url else 0)
        overlay.alpha_composite(logo, (x, y))
        logo_bottom = y + logo.height
    else:
        title_font = _load_cover_font(root, round(h * 0.085))
        text = "Giggle & Snooze"
        bbox = draw.textbbox((0, 0), text, font=title_font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        y = (h - th) // 2 - (round(h * 0.05) if website_url else 0)
        _draw_gradient_comic_heading(
            overlay,
            ((w - tw) // 2, y),
            text,
            title_font,
            pal.heading_top,
            pal.heading_bottom,
            pal.streak_secondary,
            pal.ink,
            stroke_w=max(4, round(h * 0.006)),
            extrude=(4, 6),
        )
        logo_bottom = y + th

    if website_url:
        display_url = website_url.removeprefix("https://").removeprefix("http://")
        line_y = logo_bottom + round(h * 0.042)
        bar_w = round(w * 0.14)
        draw.line(
            [(w // 2 - bar_w // 2, line_y), (w // 2 + bar_w // 2, line_y)],
            fill=(*pal.star_gold, 220),
            width=max(2, round(h * 0.0035)),
        )
        url_font = _load_handwritten_font(root, round(h * 0.042))
        ubox = draw.textbbox((0, 0), display_url, font=url_font)
        uw = ubox[2] - ubox[0]
        _draw_clean_credit_text(draw, ((w - uw) // 2, line_y + round(h * 0.024)), display_url, url_font, pal.cream)

    return overlay


def render_logo_card(
    logo_path: Path | None,
    size: tuple[int, int] = (1920, 1080),
    *,
    website_url: str | None = None,
    root: Path = PROJECT_ROOT,
    palette: CreditsPalette | None = None,
    bright_sky: bool = False,
) -> Image.Image:
    """Render a static RGB Giggle & Snooze logo + official website card (completely uncovered)."""
    _ = bright_sky
    pal = palette or CreditsPalette()
    sky = _GraphicNovelSkyAnimator(size, pal).render(0.0).astype(np.uint8)
    canvas = Image.fromarray(sky, mode="RGB").convert("RGBA")
    overlay = render_logo_overlay(logo_path, size, website_url=website_url, root=root, palette=pal)
    canvas.alpha_composite(overlay)
    return canvas.convert("RGB")


def render_title_credit_card(
    book: dict,
    script: dict,
    size: tuple[int, int] = (1920, 1080),
    *,
    cover_path: Path | None = None,
    palette: CreditsPalette | None = None,
    root: Path = PROJECT_ROOT,
) -> tuple[Image.Image, Image.Image]:
    """Render the Opening Book Cover Title Card (eyebrow + full uncropped cover title + subtitle)."""
    w, h = size
    pal = palette or extract_book_credits_palette(cover_path)
    bg = Image.fromarray(_GraphicNovelSkyAnimator(size, pal).render(0.0).astype(np.uint8), mode="RGB")

    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    eyebrow = "Thanks for reading"
    eye_font = _load_handwritten_font(root, round(h * 0.046))
    ebox = draw.textbbox((0, 0), eyebrow, font=eye_font)
    ew, eh = ebox[2] - ebox[0], ebox[3] - ebox[1]

    subtitle = str(book.get("metadata", {}).get("subtitle") or "").strip()
    sub_font = _load_handwritten_font(root, round(h * 0.042))
    sub_lines = _wrap_text(draw, subtitle, sub_font, round(w * 0.72), max_lines=2) if subtitle else []

    cutout = extract_cover_title_cutout(cover_path, max_w=round(w * 0.58), max_h=round(h * 0.56))
    if cutout is not None:
        title_h = cutout.height
        gap_top = round(h * 0.032)
        gap_bot = round(h * 0.036)
        sub_h = len(sub_lines) * round(h * 0.052)
        total_h = eh + gap_top + title_h + (gap_bot + sub_h if sub_lines else 0)
        y = max(round(h * 0.06), (h - total_h) // 2)
        _draw_clean_credit_text(draw, ((w - ew) // 2, y), eyebrow, eye_font, pal.cream)
        y += eh + gap_top
        overlay.alpha_composite(cutout, ((w - cutout.width) // 2, y))
        y += title_h + gap_bot
    else:
        title = str(book.get("metadata", {}).get("title") or script.get("title") or "Story").strip()
        title_size = round(h * 0.105)
        title_font = _load_cover_font(root, title_size)
        max_w = round(w * 0.68)
        lines = _wrap_text(draw, title, title_font, max_w, max_lines=3)
        while len(lines) > 3 and title_size > round(h * 0.055):
            title_size = round(title_size * 0.88)
            title_font = _load_cover_font(root, title_size)
            lines = _wrap_text(draw, title, title_font, max_w, max_lines=3)
        line_step = round(title_size * 1.15)
        title_h = len(lines) * line_step
        gap_top = round(h * 0.038)
        gap_bot = round(h * 0.036)
        sub_h = len(sub_lines) * round(h * 0.052)
        total_h = eh + gap_top + title_h + (gap_bot + sub_h if sub_lines else 0)
        y = max(round(h * 0.07), (h - total_h) // 2)
        _draw_clean_credit_text(draw, ((w - ew) // 2, y), eyebrow, eye_font, pal.cream)
        y += eh + gap_top
        stroke_w = max(4, round(h * 0.0075))
        ext = (max(3, round(h * 0.0045)), max(5, round(h * 0.0075)))
        for line in lines:
            lbox = draw.textbbox((0, 0), line, font=title_font)
            lw = lbox[2] - lbox[0]
            _draw_gradient_comic_heading(
                overlay,
                ((w - lw) // 2, y),
                line,
                title_font,
                pal.heading_top,
                pal.heading_bottom,
                pal.streak_secondary,
                pal.ink,
                stroke_w=stroke_w,
                extrude=ext,
            )
            y += line_step
        y += gap_bot

    for sline in sub_lines:
        sbox = draw.textbbox((0, 0), sline, font=sub_font)
        sw = sbox[2] - sbox[0]
        _draw_clean_credit_text(draw, ((w - sw) // 2, y), sline, sub_font, pal.cream)
        y += round(h * 0.052)

    return bg, overlay


def render_credit_beat_overlay(
    beat: CreditBeat,
    size: tuple[int, int] = (1920, 1080),
    *,
    palette: CreditsPalette | None = None,
    root: Path = PROJECT_ROOT,
) -> Image.Image:
    """Render one spacious centered 1–2 name (or dedication) overlay in graphic-novel comic style."""
    w, h = size
    pal = palette or CreditsPalette()
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    if beat.kind == "dedication" and beat.rows:
        quote = f"“{beat.rows[0][1]}”"
        q_font = _load_handwritten_font(root, round(h * 0.056))
        lines = _wrap_text(draw, quote, q_font, round(w * 0.68), max_lines=3)
        step = round(h * 0.078)
        block_h = len(lines) * step + round(h * 0.09)
        y = (h - block_h) // 2
        bar_w = round(w * 0.14)
        draw.line([(w // 2 - bar_w // 2, y), (w // 2 + bar_w // 2, y)], fill=(*pal.star_gold, 215), width=3)
        y += round(h * 0.045)
        for line in lines:
            lbox = draw.textbbox((0, 0), line, font=q_font)
            lw = lbox[2] - lbox[0]
            _draw_clean_credit_text(draw, ((w - lw) // 2, y), line, q_font, pal.cream)
            y += step
        y += round(h * 0.025)
        draw.line([(w // 2 - bar_w // 2, y), (w // 2 + bar_w // 2, y)], fill=(*pal.star_gold, 215), width=3)
        return overlay

    head_size = round(h * 0.095)
    role_size = round(h * 0.052)
    name_size = round(h * 0.088)
    head_font = _load_cover_font(root, head_size)
    role_font = _load_handwritten_font(root, role_size)
    name_font = _load_name_font(root, name_size)

    # Shrink name font gently if a name is long so it stays centered with wide margins
    max_text_w = round(w * 0.72)
    for _role, name in beat.rows:
        while name_size > round(h * 0.046):
            nb = draw.textbbox((0, 0), name, font=name_font)
            if (nb[2] - nb[0]) <= max_text_w:
                break
            name_size = round(name_size * 0.88)
            name_font = _load_name_font(root, name_size)

    head_gap = round(h * 0.145)
    pair_gap = round(h * 0.068)
    item_gap = round(h * 0.175)
    n_rows = max(1, len(beat.rows))
    total_h = head_gap + n_rows * (pair_gap + round(name_size * 1.1)) + max(0, n_rows - 1) * (item_gap - pair_gap)
    y = max(round(h * 0.10), (h - total_h) // 2)

    # Chunky gradient comic heading (matches VOICE CAST mockup)
    heading_txt = beat.heading.upper()
    hbox = draw.textbbox((0, 0), heading_txt, font=head_font)
    hw = hbox[2] - hbox[0]
    _draw_gradient_comic_heading(
        overlay,
        ((w - hw) // 2, y),
        heading_txt,
        head_font,
        pal.heading_top,
        pal.heading_bottom,
        pal.streak_secondary,
        pal.ink,
        stroke_w=max(4, round(h * 0.0068)),
        extrude=(max(2, round(h * 0.0038)), max(4, round(h * 0.0065))),
    )
    y += head_gap

    stroke_name = max(3, round(h * 0.005))
    ext_name = (max(2, round(h * 0.0028)), max(4, round(h * 0.0046)))
    for role, name in beat.rows:
        if role:
            rbox = draw.textbbox((0, 0), role, font=role_font)
            rw = rbox[2] - rbox[0]
            _draw_clean_credit_text(draw, ((w - rw) // 2, y), role, role_font, pal.role_color)
            y += pair_gap
        nbox = draw.textbbox((0, 0), name, font=name_font)
        nw = nbox[2] - nbox[0]
        _draw_cover_text(
            draw,
            ((w - nw) // 2, y),
            name,
            name_font,
            pal.white,
            pal.ink,
            stroke_w=stroke_name,
            extrude=ext_name,
            extrude_color=pal.ink,
        )
        y += item_gap

    return overlay


def render_credit_block_card(
    block: CreditBlock,
    art_path: Path | None,
    size: tuple[int, int] = (1920, 1080),
    *,
    art_on_left: bool = True,
    palette: CreditsPalette | None = None,
    root: Path = PROJECT_ROOT,
) -> tuple[Image.Image, Image.Image, Image.Image | None]:
    """Compatibility helper rendering one credit block in the graphic-novel animated style."""
    _ = art_on_left
    pal = palette or CreditsPalette()
    bg = Image.fromarray(_GraphicNovelSkyAnimator(size, pal).render(0.0).astype(np.uint8), mode="RGB")
    beat = CreditBeat(
        kind="cast" if block.heading == "VOICE CAST" else "crew",
        heading=block.heading,
        rows=block.rows[:2],
        duration_s=CAST_BEAT_SECONDS,
        morph_style="bloom",
    )
    overlay = render_credit_beat_overlay(beat, size, palette=pal, root=root)
    art = load_character_sticker(art_path, round(size[0] * 0.28), round(size[1] * 0.56)) if art_path else None
    return bg, overlay, art


def render_credits_roll_image(
    book: dict,
    script: dict,
    width: int = 1920,
    root: Path = PROJECT_ROOT,
) -> Image.Image:
    """Render a vertical credits image (retained for backwards compatibility with callers/tests)."""
    blocks = build_credit_blocks(book, script)
    title = str(book.get("metadata", {}).get("title") or script.get("title") or "Story").strip()
    title_font = _load_cover_font(root, round(width * 0.036))
    head_font = _load_cover_font(root, round(width * 0.020))
    name_font = _load_name_font(root, round(width * 0.024))

    row_step = round(width * 0.034)
    block_gap = round(width * 0.05)
    total_h = max(round(width * 0.6), round(width * 0.2) + sum(len(b.rows) * row_step + block_gap for b in blocks))
    img = Image.new("RGBA", (width, total_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    y = round(width * 0.06)
    tbox = draw.textbbox((0, 0), title, font=title_font)
    _draw_cover_text(draw, ((width - (tbox[2] - tbox[0])) // 2, y), title, title_font, _HEADING_TOP, _INK)
    y += round(width * 0.08)
    for block in blocks:
        hbox = draw.textbbox((0, 0), block.heading, font=head_font)
        draw.text(((width - (hbox[2] - hbox[0])) // 2, y), block.heading, font=head_font, fill=_HEADING_TOP)
        y += round(width * 0.032)
        for _role, name in block.rows:
            nbox = draw.textbbox((0, 0), name, font=name_font)
            draw.text(((width - (nbox[2] - nbox[0])) // 2, y), name, font=name_font, fill=_WHITE)
            y += row_step
        y += block_gap
    return img


# --- Encoding & organic morph animation helpers ----------------------------------------------


def _encode_rgb_frames(
    out_path: Path,
    width: int,
    height: int,
    fps: int,
    cfg: RenderConfig,
    frame_iter,
) -> None:
    """Pipe raw rgb24 frames into FFmpeg to encode a cached H.264 clip."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(f".{out_path.name}.tmp.mp4")
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "-r",
        str(fps),
        "-i",
        "pipe:0",
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        cfg.video.preset,
        "-crf",
        str(cfg.video.crf),
        "-pix_fmt",
        "yuv420p",
        str(tmp),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        for frame in frame_iter:
            proc.stdin.write(frame.tobytes())
        proc.stdin.close()
        stderr = proc.stderr.read() if proc.stderr else b""
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg credits encode failed: {stderr.decode('utf-8', 'replace')[-400:]}")
        tmp.replace(out_path)
    finally:
        tmp.unlink(missing_ok=True)


def _zoom_pan_frame(img: np.ndarray, scale: float, dx: float = 0.0, dy: float = 0.0) -> np.ndarray:
    """Apply smooth centered zoom (`scale >= 1.0`) and translation `(dx, dy)` in pixels."""
    h, w = img.shape[:2]
    cx, cy = w * 0.5, h * 0.5
    mat = np.array(
        [
            [scale, 0.0, (1.0 - scale) * cx + dx],
            [0.0, scale, (1.0 - scale) * cy + dy],
        ],
        dtype=np.float32,
    )
    return cv2.warpAffine(
        img,
        mat,
        (w, h),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REFLECT_101,
    )


def _smoothstep(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return x * x * (3.0 - 2.0 * x)


def _ease_out_cubic(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return 1.0 - (1.0 - x) ** 3


def _composite_morphed_overlay(
    base_rgb: np.ndarray,
    overlay_rgba: np.ndarray,
    *,
    alpha_scale: float = 1.0,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    dx: float = 0.0,
    dy: float = 0.0,
    angle_deg: float = 0.0,
    blur_sigma: float = 0.0,
) -> np.ndarray:
    """Composite an RGBA overlay with smooth morph transform (scale, drift, micro-tilt, soft blur-dissolve)."""
    if alpha_scale <= 1e-4:
        return base_rgb
    h, w = overlay_rgba.shape[:2]
    ov = overlay_rgba
    if (
        abs(scale_x - 1.0) > 0.001
        or abs(scale_y - 1.0) > 0.001
        or abs(dx) > 0.25
        or abs(dy) > 0.25
        or abs(angle_deg) > 0.03
    ):
        cx, cy = w * 0.5, h * 0.5
        rad = math.radians(angle_deg)
        cos_a, sin_a = math.cos(rad), math.sin(rad)
        a00 = cos_a * scale_x
        a01 = -sin_a * scale_y
        a10 = sin_a * scale_x
        a11 = cos_a * scale_y
        tx = cx - (a00 * cx + a01 * cy) + dx
        ty = cy - (a10 * cx + a11 * cy) + dy
        mat = np.array([[a00, a01, tx], [a10, a11, ty]], dtype=np.float32)
        ov = cv2.warpAffine(
            ov,
            mat,
            (w, h),
            flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=(0, 0, 0, 0),
        )
    if blur_sigma > 0.35:
        k = max(3, int(round(blur_sigma * 3.0)) | 1)
        ov = cv2.GaussianBlur(ov, (k, k), blur_sigma)
    ov_f = ov.astype(np.float32)
    a = (ov_f[:, :, 3:4] / 255.0) * alpha_scale
    return base_rgb * (1.0 - a) + ov_f[:, :, :3] * a


def _morph_params(
    style: str,
    seed: int,
    i: int,
    n_frames: int,
    fps: int,
    width: int,
    height: int,
    *,
    is_final_logo: bool = False,
) -> dict[str, float]:
    """Compute organic fade + morph parameters (in -> alive hold -> out) for frame `i`."""
    in_f = max(1, round(0.60 * fps))
    out_f = max(1, round(0.55 * fps))
    t_local = i / max(fps, 1)
    dir_sign = 1.0 if (seed % 2 == 0) else -1.0

    # Subtle alive float during hold
    breathe = 1.0 + 0.008 * math.sin(t_local * 1.8)
    float_y = math.sin(t_local * 1.4 + seed) * (height * 0.003)

    if i < in_f:
        p = _ease_out_cubic(i / in_f)
        inv = 1.0 - p
        alpha = _smoothstep(i / in_f)
        if style == "bloom":
            return {
                "alpha_scale": alpha,
                "scale_x": 0.90 + 0.10 * p,
                "scale_y": 0.92 + 0.08 * p,
                "dx": 0.0,
                "dy": inv * height * 0.012,
                "angle_deg": 0.0,
                "blur_sigma": inv * 7.5,
            }
        if style == "rise":
            return {
                "alpha_scale": alpha,
                "scale_x": 0.96 + 0.04 * p,
                "scale_y": 0.90 + 0.10 * p,
                "dx": 0.0,
                "dy": inv * height * 0.042,
                "angle_deg": inv * dir_sign * 0.8,
                "blur_sigma": inv * 4.5,
            }
        if style == "sway":
            return {
                "alpha_scale": alpha,
                "scale_x": 0.94 + 0.06 * p,
                "scale_y": 0.96 + 0.04 * p,
                "dx": inv * dir_sign * width * 0.032,
                "dy": float_y,
                "angle_deg": inv * dir_sign * 1.5,
                "blur_sigma": inv * 5.5,
            }
        # "settle"
        return {
            "alpha_scale": alpha,
            "scale_x": 1.09 - 0.09 * p,
            "scale_y": 1.09 - 0.09 * p,
            "dx": 0.0,
            "dy": -inv * height * 0.015,
            "angle_deg": 0.0,
            "blur_sigma": inv * 6.0,
        }

    if not is_final_logo and i >= n_frames - out_f:
        rem = (n_frames - 1 - i) / out_f
        p = _smoothstep(rem)
        inv = 1.0 - p
        if style == "bloom":
            return {
                "alpha_scale": p,
                "scale_x": 1.0 + 0.06 * inv,
                "scale_y": 1.0 + 0.04 * inv,
                "dx": 0.0,
                "dy": -inv * height * 0.010,
                "angle_deg": 0.0,
                "blur_sigma": inv * 7.0,
            }
        if style == "rise":
            return {
                "alpha_scale": p,
                "scale_x": 1.0 - 0.03 * inv,
                "scale_y": 1.0 + 0.05 * inv,
                "dx": 0.0,
                "dy": -inv * height * 0.036,
                "angle_deg": -inv * dir_sign * 0.7,
                "blur_sigma": inv * 4.5,
            }
        if style == "sway":
            return {
                "alpha_scale": p,
                "scale_x": 1.0 - 0.04 * inv,
                "scale_y": 1.0,
                "dx": -inv * dir_sign * width * 0.028,
                "dy": float_y,
                "angle_deg": -inv * dir_sign * 1.2,
                "blur_sigma": inv * 5.5,
            }
        return {
            "alpha_scale": p,
            "scale_x": 1.0 - 0.06 * inv,
            "scale_y": 1.0 - 0.06 * inv,
            "dx": 0.0,
            "dy": inv * height * 0.014,
            "angle_deg": 0.0,
            "blur_sigma": inv * 6.0,
        }

    return {
        "alpha_scale": 1.0,
        "scale_x": breathe,
        "scale_y": breathe,
        "dx": 0.0,
        "dy": float_y,
        "angle_deg": 0.0,
        "blur_sigma": 0.0,
    }


# --- Opening cover clip & main animated movie-credits clip -----------------------------------


def render_cover_card(
    cover_path: Path | None,
    cfg: RenderConfig,
    *,
    fallback_title: str = "",
    root: Path = PROJECT_ROOT,
) -> Image.Image:
    """Render the opening 16:9 book-cover card (with blurred backdrop if non-16:9)."""
    from video_pipeline.frames import canvas_parts

    w, h = cfg.width, cfg.height
    if cover_path is not None and Path(cover_path).is_file():
        with Image.open(cover_path) as im:
            picture = im.convert("RGB")
        backdrop, size, offset = canvas_parts(picture, cfg)
        backdrop.paste(picture.resize(size, Image.Resampling.LANCZOS), offset)
        return backdrop

    pal = CreditsPalette()
    canvas = Image.fromarray(_GraphicNovelSkyAnimator((w, h), pal).render(0.0).astype(np.uint8), mode="RGB")
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    title_font = _load_cover_font(root, round(h * 0.088))
    text = fallback_title.strip() or "Story Time"
    lines = _wrap_text(draw, text, title_font, round(w * 0.74), max_lines=3)
    step = round(h * 0.105)
    y = (h - len(lines) * step) // 2
    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=title_font)
        tw = bbox[2] - bbox[0]
        _draw_gradient_comic_heading(
            overlay,
            ((w - tw) // 2, y),
            line,
            title_font,
            pal.heading_top,
            pal.heading_bottom,
            pal.streak_secondary,
            pal.ink,
        )
        y += step
    out = canvas.convert("RGBA")
    out.alpha_composite(overlay)
    return out.convert("RGB")


def render_cover_open_clip(
    cover_path: Path | None,
    out_path: Path,
    cfg: RenderConfig,
    root: Path = PROJECT_ROOT,
    duration_s: float = COVER_OPEN_SECONDS,
    *,
    fallback_title: str = "",
    depth_map: np.ndarray | None = None,
) -> Path:
    """Render the opening book-cover card with 3D depth-parallax camera movement and smooth fades."""
    w, h, fps = cfg.width, cfg.height, cfg.fps
    card = np.asarray(
        render_cover_card(cover_path, cfg, fallback_title=fallback_title, root=root),
        dtype=np.uint8,
    )
    total = max(1, round(duration_s * fps))
    fade_in = max(1, round(0.75 * fps))
    fade_out = max(1, round(0.75 * fps))

    parallax = None
    if depth_map is not None:
        from video_pipeline.depth_parallax import DepthParallaxRenderer

        d_arr = depth_map
        if d_arr.shape != (h, w):
            d_arr = cv2.resize(d_arr, (w, h), interpolation=cv2.INTER_CUBIC)
        parallax = DepthParallaxRenderer(
            d_arr,
            strength=1.25,
            motion="orbit",
            period_s=max(5.5, duration_s * 1.15),
            focus_depth=0.55,
            dof=0.18,
        )

    def _frames():
        for i in range(total):
            t = i / max(fps, 1)
            progress = i / max(1, total - 1)
            ease = _smoothstep(min(1.0, t / 1.1))

            if parallax is not None:
                warped = parallax.warp(card, t, ease, scale=1.0)
                zoom = 1.0 + 0.055 * _smoothstep(progress)
                frame = _zoom_pan_frame(warped, zoom)
            else:
                zoom = 1.0 + 0.075 * _smoothstep(progress)
                drift_x = math.sin(progress * math.pi) * (w * 0.010)
                frame = _zoom_pan_frame(card, zoom, dx=drift_x)

            alpha = 1.0
            if i < fade_in:
                alpha = i / fade_in
            elif i >= total - fade_out:
                alpha = (total - 1 - i) / fade_out
            if alpha < 0.999:
                yield np.clip(frame.astype(np.float32) * alpha, 0, 255).astype(np.uint8)
            else:
                yield frame

    _encode_rgb_frames(out_path, w, h, fps, cfg, _frames())
    return out_path


def render_logo_open_clip(
    logo_path: Path | None,
    out_path: Path,
    cfg: RenderConfig,
    root: Path = PROJECT_ROOT,
    duration_s: float = LOGO_OPEN_SECONDS,
) -> Path:
    """Render the opening Giggle & Snooze logo card (retained for backwards compatibility)."""
    w, h, fps = cfg.width, cfg.height, cfg.fps
    card = np.asarray(
        render_logo_card(logo_path, (w, h), website_url=None, root=root),
        dtype=np.float32,
    )
    total = max(1, round(duration_s * fps))
    fade_in = max(1, round(0.7 * fps))
    fade_out = max(1, round(0.7 * fps))

    def _frames():
        for i in range(total):
            alpha = 1.0
            if i < fade_in:
                alpha = i / fade_in
            elif i >= total - fade_out:
                alpha = (total - 1 - i) / fade_out
            yield np.clip(card * alpha, 0, 255).astype(np.uint8)

    _encode_rgb_frames(out_path, w, h, fps, cfg, _frames())
    return out_path


def render_credits_clip(
    book: dict,
    script: dict,
    logo_path: Path | None,
    out_path: Path,
    cfg: RenderConfig,
    root: Path = PROJECT_ROOT,
    *,
    total_frames_override: int | None = None,
    cover_path: Path | None = None,
    story_art_paths: Sequence[Path] = (),
    sticker_paths: Sequence[Path] = (),
) -> Path:
    """Render live animated 2D graphic-novel movie end credits matched to each book's art palette:
      1. Opening Book Cover Title — full uncropped cover title + 'Thanks for reading' + subtitle
      2. 1–2 Names at a Time — airy Voice Cast, Creative Team, and Dedication beats with varied
         organic fade & morph animations (bloom, rise, sway, settle) over a live animated halftone sky
      3. Clean Final Logo Frame — uncovered 3D Giggle & Snooze logo + official website URL
    """
    _ = sticker_paths  # Clean logo frame & graphic-novel sky; no stickers covering artwork
    w, h, fps = cfg.width, cfg.height, cfg.fps
    credits_meta = script.get("credits", {}) if isinstance(script.get("credits"), dict) else {}
    website_url = str(credits_meta.get("website_url") or OFFICIAL_BOOKS_URL).strip()
    palette = extract_book_credits_palette(cover_path, story_art_paths)

    beats = build_credit_beats(book, script)
    beat_frames = [max(1, round(b.duration_s * fps)) for b in beats]
    if total_frames_override is not None and beat_frames:
        current_total = sum(beat_frames)
        if current_total > 0 and total_frames_override > 0:
            scale = total_frames_override / current_total
            beat_frames = [max(1, round(f * scale)) for f in beat_frames]
            diff = total_frames_override - sum(beat_frames)
            beat_frames[-1] = max(1, beat_frames[-1] + diff)

    sky = _GraphicNovelSkyAnimator((w, h), palette, seed=101)

    # Pre-render crisp RGBA overlays for each beat
    overlays: list[np.ndarray] = []
    for beat in beats:
        if beat.kind == "title":
            _, ov_im = render_title_credit_card(
                book, script, (w, h), cover_path=cover_path, palette=palette, root=root
            )
        elif beat.kind == "logo":
            ov_im = render_logo_overlay(
                logo_path, (w, h), website_url=website_url, root=root, palette=palette
            )
        else:
            ov_im = render_credit_beat_overlay(beat, (w, h), palette=palette, root=root)
        overlays.append(np.asarray(ov_im, dtype=np.uint8))

    fade_in_start = max(1, round(0.45 * fps))
    fade_out_end = max(1, round(0.95 * fps))

    def _frames():
        global_t = 0.0
        for b_idx, (beat, overlay, n_frames) in enumerate(zip(beats, overlays, beat_frames, strict=True)):
            is_first = b_idx == 0
            is_last = beat.kind == "logo"
            for i in range(n_frames):
                frame = sky.render(global_t)
                mp = _morph_params(
                    beat.morph_style,
                    beat.seed,
                    i,
                    n_frames,
                    fps,
                    w,
                    h,
                    is_final_logo=is_last,
                )
                frame = _composite_morphed_overlay(frame, overlay, **mp)

                if is_first and i < fade_in_start:
                    frame *= _smoothstep(i / fade_in_start)
                if is_last and i >= n_frames - fade_out_end:
                    frame *= _smoothstep((n_frames - 1 - i) / fade_out_end)

                yield np.clip(frame, 0, 255).astype(np.uint8)
                global_t += 1.0 / max(fps, 1)

    _encode_rgb_frames(out_path, w, h, fps, cfg, _frames())
    return out_path


# --- Dynamic per-book art prompt builders (for optional custom credit motifs/art) ------------


def build_credits_backdrop_prompt(book: dict, blueprint: dict | None = None) -> str:
    """Build a dynamic, book-matched 2D end-credits backdrop prompt for any book in the library."""
    meta = book.get("metadata", {})
    title = str(meta.get("title") or "the story").strip()
    subtitle = str(meta.get("subtitle") or "").strip()
    style_prefix = str((book.get("style_bible") or {}).get("style_prompt_prefix") or "").strip()
    bp_art = (blueprint or {}).get("art", {}) if isinstance(blueprint, dict) else {}
    palette_desc = ", ".join(bp_art.get("palette", [])) if isinstance(bp_art.get("palette"), list) else ""
    medium = str(bp_art.get("medium") or "2D bold-inked graphic-novel screenprint illustration").strip()

    style_line = style_prefix or (
        f"{medium} matching the exact linework, color palette, and texture of the attached book cover"
    )
    palette_line = f" Color palette: {palette_desc}." if palette_desc else ""
    sub_line = f" ({subtitle})" if subtitle else ""
    return (
        f"Create a 16:9 widescreen animated-movie end-credits backdrop for the children's book "
        f"'{title}'{sub_line}. Art style: {style_line}.{palette_line} "
        "Keep the entire central 65% of the frame deep, clean, uncluttered, and dark enough for "
        "crisp movie-credits typography, with stylized graphic corner motifs, subtle Ben-Day halftone "
        "texture, and small storybook accents framing only the outer corners. "
        "ZERO text, ZERO letters, ZERO characters blocking the center, ZERO 3D Pixar-style fluffy clouds."
    )


def _sticker_prompts(book: dict, blueprint: dict | None = None) -> list[tuple[str, str]]:
    """Build dynamic, book-matched character vignette prompts adapted to each book's own style_bible."""
    title = str(book.get("metadata", {}).get("title") or "the story").strip()
    style_prefix = str((book.get("style_bible") or {}).get("style_prompt_prefix") or "").strip()
    bp_art = (blueprint or {}).get("art", {}) if isinstance(blueprint, dict) else {}
    style_desc = style_prefix or str(bp_art.get("style_prompt_prefix") or "").strip() or (
        "bold 2D storybook illustration matching the exact linework, shading, and colors of the attached cover"
    )

    raw_chars = book.get("characters") or (book.get("style_bible") or {}).get("characters") or []
    chars = [c for c in raw_chars if isinstance(c, dict) and c.get("name")]

    def _desc(c: dict) -> str:
        name = str(c.get("name", "")).strip()
        look = str(c.get("look") or c.get("description") or "").strip()
        return f"{name} ({look})" if look else name

    c1 = _desc(chars[0]) if len(chars) >= 1 else f"the main hero character from {title}"
    c2 = _desc(chars[1]) if len(chars) >= 2 else c1
    common = (
        f"Draw a full-body 2D character vignette in the EXACT SAME art style as the attached book "
        f"cover reference ({style_desc}). Keep the character's face, hair, eyes, proportions, and "
        "outfit 100% identical to the attached book cover. "
        "CRITICAL: pure solid flat white background (#FFFFFF) with ZERO background scenery, ZERO "
        "text, ZERO letters, ZERO border, and generous white margin all around the character."
    )
    return [
        (
            "sticker_01.png",
            f"{common}\n\nSubject: {c1} standing proudly and smiling warmly for '{title}'.",
        ),
        (
            "sticker_02.png",
            f"{common}\n\nSubject: {c2} in a joyful, lively celebratory pose for '{title}'.",
        ),
        (
            "sticker_03.png",
            f"{common}\n\nSubject: {c1} and {c2} waving goodbye happily side-by-side for '{title}'.",
        ),
    ]


def generate_credit_stickers(
    folder,
    root: Path = PROJECT_ROOT,
    *,
    force: bool = False,
    log=print,
) -> list[Path]:
    """Generate style-matched transparent character credit vignettes via Codex (`illustrate` pipeline)."""
    import json
    import tempfile

    from video_pipeline.agents import codex_status
    from video_pipeline.illustrate import (
        BRAND_STYLE_REFERENCE,
        IMAGE_TIMEOUT_S,
        IllustrateError,
        _check_provider_limit,
        _processing_copy,
        _returned_image,
        _temp_root_for_target,
        build_image_command,
    )

    book = json.loads(folder.book_json.read_text(encoding="utf-8"))
    bp_path = folder.book_json.parent / "blueprint.json"
    blueprint = json.loads(bp_path.read_text(encoding="utf-8")) if bp_path.is_file() else None
    out_dir = folder.illustrations / "credits"
    out_dir.mkdir(parents=True, exist_ok=True)
    prompts = _sticker_prompts(book, blueprint=blueprint)

    existing = [out_dir / name for name, _ in prompts]
    if not force and all(p.is_file() for p in existing):
        return existing

    binary = codex_status()
    style_ref = Path(root) / BRAND_STYLE_REFERENCE
    style_reference = style_ref if style_ref.is_file() else None
    char_ref = folder.illustrations / "cover_front.png"
    if not char_ref.is_file():
        char_ref = folder.illustrations / "page_01.png"
    reference = char_ref if char_ref.is_file() else None

    written: list[Path] = []
    for filename, prompt in prompts:
        target = out_dir / filename
        if not force and target.is_file():
            log(f"  {filename}: kept")
            written.append(target)
            continue
        log(f"  {filename}: generating via Codex...")
        work_parent = _temp_root_for_target(target)
        with tempfile.TemporaryDirectory(
            prefix="kiddo-credit-sticker-", dir=work_parent, ignore_cleanup_errors=True
        ) as tmp:
            work = Path(tmp)
            cmd = build_image_command(binary, prompt, reference, style_reference=style_reference)
            result = subprocess.run(
                cmd,
                cwd=work,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=IMAGE_TIMEOUT_S,
                check=False,
                stdin=subprocess.DEVNULL,
            )
            out = work / "out.png"
            if not out.is_file():
                out = _returned_image(result.stdout, work) or out
            if not out.is_file():
                _check_provider_limit(result)
                tail = (result.stderr or result.stdout or "").strip()[-300:]
                raise IllustrateError(f"{filename}: no image was produced. {tail}")
            raw_copy = _processing_copy(out)
            with Image.open(raw_copy) as im:
                sticker_rgba = cutout_white_background(im)
            tmp_png = target.with_suffix(".tmp.png")
            try:
                sticker_rgba.save(tmp_png, format="PNG")
                tmp_png.replace(target)
            finally:
                tmp_png.unlink(missing_ok=True)
            log(f"  {filename}: saved ({sticker_rgba.width}x{sticker_rgba.height})")
            written.append(target)
    return written


def main(argv: list[str] | None = None) -> int:
    import argparse

    from video_pipeline.library import book_folder

    parser = argparse.ArgumentParser(
        prog="python -m video_pipeline.credits",
        description="Generate style-matched character credit vignettes for a book.",
    )
    parser.add_argument("--book", required=True, help="book slug")
    parser.add_argument("--generate-stickers", action="store_true", help="generate credit stickers via Codex")
    parser.add_argument("--force", action="store_true", help="regenerate existing stickers")
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT, help="project root")
    parser.add_argument("--books-dir", type=Path, default=None, help="books library folder")
    args = parser.parse_args(argv)
    if args.generate_stickers:
        folder = book_folder(args.book, args.root, args.books_dir)
        generate_credit_stickers(folder, args.root, force=args.force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

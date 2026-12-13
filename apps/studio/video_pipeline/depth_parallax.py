"""2.5D depth parallax engine using Depth Anything V2 Small (ONNX, Apache-2.0).

Replaces SAM + LaMa cutout segmentation with whole-image 2.5D relief-mapped parallax:
- Zero cutting, zero inpainting holes, zero edge halos.
- Works automatically on every illustration (indoor or outdoor).
- Caches per-page greyscale depth maps under `<book>/build/depth/page_NN.png` keyed by picture
  sha256, so repeated renders are instant.

CLI:
  uv run python -m video_pipeline.depth_parallax download
  uv run python -m video_pipeline.depth_parallax --book <slug> [--page N] [--force]
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import cv2
import numpy as np
from PIL import Image, UnidentifiedImageError

from video_pipeline.episode_tools import write_atomic
from video_pipeline.file_hash import sha256_file
from video_pipeline.library import PROJECT_ROOT, BookFolder, LibraryError, book_folder

DEPTH_MODEL_REPO = "onnx-community/depth-anything-v2-small"
DEPTH_MODEL_FILE = "onnx/model.onnx"
DEPTH_MODEL_LOCAL_DIR = "depth-anything-v2-small"
DEPTH_MODEL_LOCAL_NAME = "model.onnx"
DEPTH_INPUT_SIZE = 518
DEPTH_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
DEPTH_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)
DOWNLOAD_HINT = "python -m video_pipeline.depth_parallax download"

DepthMotion = Literal["orbit", "drift", "push", "pan"]
DEPTH_MOTIONS: tuple[DepthMotion, ...] = ("orbit", "drift", "push", "pan")


class DepthError(RuntimeError):
    """Depth estimation or loading failed."""


class DepthModelMissing(DepthError):
    """The local Depth Anything V2 Small ONNX weights are not downloaded yet."""


def models_root() -> Path:
    env = os.environ.get("KIDDO_MODELS_DIR")
    if env:
        return Path(env)
    return Path.home() / ".cache" / "kiddo" / "models"


def depth_model_path(root: Path | None = None) -> Path:
    base = Path(root) if root is not None else models_root()
    return base / DEPTH_MODEL_LOCAL_DIR / DEPTH_MODEL_LOCAL_NAME


def depth_dir(folder: BookFolder) -> Path:
    return folder.build_dir / "depth"


def depth_png_path(folder: BookFolder, page_number: int) -> Path:
    return depth_dir(folder) / f"page_{page_number:02d}.png"


def depth_meta_path(folder: BookFolder, page_number: int) -> Path:
    return depth_dir(folder) / f"page_{page_number:02d}.json"


def download_depth_model(
    target_root: Path | None = None,
    *,
    log: Callable[[str], None] = print,
) -> Path:
    """Fetch Depth Anything V2 Small ONNX into the local models directory as a real file."""
    from huggingface_hub import hf_hub_download

    dest = depth_model_path(target_root)
    if dest.is_file() and dest.stat().st_size > 1_000_000:
        log(f"depth model already present: {dest}")
        return dest
    log(f"downloading {DEPTH_MODEL_REPO} ({DEPTH_MODEL_FILE})...")
    cached = Path(hf_hub_download(repo_id=DEPTH_MODEL_REPO, filename=DEPTH_MODEL_FILE))
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    try:
        shutil.copyfile(cached, tmp)
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
    log(f"saved depth model to {dest}")
    return dest


class DepthEstimator:
    """Runs Depth Anything V2 Small ONNX to produce a smooth normalized 8-bit depth map
    (255 = near foreground, 0 = far background)."""

    def __init__(self, model_path: Path | None = None) -> None:
        path = Path(model_path) if model_path is not None else depth_model_path()
        if not path.is_file():
            raise DepthModelMissing(
                f"Depth model not found at {path} – run `{DOWNLOAD_HINT}` first."
            )
        import onnxruntime as ort

        self.model_path = path
        self.session = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
        self.input_name = self.session.get_inputs()[0].name
        self.output_name = self.session.get_outputs()[0].name

    def estimate(self, rgb: np.ndarray) -> np.ndarray:
        """Estimate a smooth uint8 depth map (H×W, 255 = near, 0 = far) for an RGB uint8 image."""
        if rgb.ndim != 3 or rgb.shape[2] != 3:
            raise DepthError(f"expected H×W×3 RGB image, got shape {rgb.shape}")
        h, w = rgb.shape[:2]
        resized = cv2.resize(
            rgb, (DEPTH_INPUT_SIZE, DEPTH_INPUT_SIZE), interpolation=cv2.INTER_CUBIC
        )
        tensor = resized.astype(np.float32) / 255.0
        tensor = (tensor - DEPTH_MEAN) / DEPTH_STD
        tensor = np.transpose(tensor, (2, 0, 1))[None, ...]  # [1, 3, 518, 518]

        raw = self.session.run([self.output_name], {self.input_name: tensor})[0]
        depth = np.squeeze(raw).astype(np.float32)
        if depth.ndim != 2:
            raise DepthError(f"unexpected depth output shape {raw.shape}")

        # Robust percentile normalization prevents tiny specular/border outliers from flattening
        # the mid-ground parallax range.
        lo = float(np.percentile(depth, 1.0))
        hi = float(np.percentile(depth, 99.0))
        span = max(hi - lo, 1e-6)
        norm = np.clip((depth - lo) / span, 0.0, 1.0)

        # Gentle smoothing removes jagged silhouette micro-steps that cause shimmer during warp.
        norm = cv2.GaussianBlur(norm, (0, 0), sigmaX=2.0)
        full = cv2.resize(norm, (w, h), interpolation=cv2.INTER_CUBIC)
        full = np.clip(full, 0.0, 1.0)
        return np.round(full * 255.0).astype(np.uint8)


def _page_picture(folder: BookFolder, page: dict) -> Path:
    number = int(page["page_number"])
    return folder.illustrations / (page.get("illustration_file") or f"page_{number:02d}.png")


def depth_state(folder: BookFolder, page: dict) -> tuple[str, str]:
    """Return ('ok'|'missing'|'stale'|'no_picture', detail) for a story page's depth map."""
    number = int(page["page_number"])
    picture = _page_picture(folder, page)
    if not picture.is_file():
        return "no_picture", f"{picture.name} is missing"
    png = depth_png_path(folder, number)
    meta = depth_meta_path(folder, number)
    if not png.is_file() or not meta.is_file():
        return "missing", f"no depth map – run python -m video_pipeline.depth_parallax --book {folder.slug} --page {number}"
    try:
        info = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "stale", "unreadable depth metadata"
    if info.get("picture_sha256") != sha256_file(picture):
        return "stale", f"{picture.name} changed since depth map was generated"
    if info.get("model") != DEPTH_MODEL_REPO:
        return "stale", "depth model changed"
    return "ok", ""


def load_depth_map(folder: BookFolder, page_number: int, expected_size: tuple[int, int]) -> np.ndarray | None:
    """Load a cached uint8 depth map (H×W) if present and readable; resize if dimensions differ."""
    png = depth_png_path(folder, page_number)
    if not png.is_file():
        return None
    try:
        with Image.open(png) as im:
            arr = np.asarray(im.convert("L"), dtype=np.uint8)
    except (OSError, UnidentifiedImageError):
        return None
    w, h = expected_size
    if arr.shape != (h, w):
        arr = cv2.resize(arr, (w, h), interpolation=cv2.INTER_CUBIC)
    return arr


def ensure_cover_depth(
    folder: BookFolder,
    cover_path: Path,
    expected_size: tuple[int, int],
    *,
    model_root: Path | None = None,
) -> np.ndarray | None:
    """Load or estimate & cache a uint8 depth map (H×W) for `cover_path` under `build/depth/`.

    Returns None gracefully if the Depth Anything V2 model is not installed locally or fails.
    """
    cover_path = Path(cover_path)
    if not cover_path.is_file():
        return None
    d_dir = depth_dir(folder)
    png = d_dir / "cover_front.png"
    meta = d_dir / "cover_front.json"
    sha = sha256_file(cover_path)
    w, h = expected_size

    if png.is_file() and meta.is_file():
        try:
            info = json.loads(meta.read_text(encoding="utf-8"))
            if info.get("picture_sha256") == sha and info.get("model") == DEPTH_MODEL_REPO:
                with Image.open(png) as im:
                    arr = np.asarray(im.convert("L"), dtype=np.uint8)
                if arr.shape != (h, w):
                    arr = cv2.resize(arr, (w, h), interpolation=cv2.INTER_CUBIC)
                return arr
        except (OSError, json.JSONDecodeError, UnidentifiedImageError):
            pass

    model = depth_model_path(model_root)
    if not model.is_file():
        return None
    try:
        with Image.open(cover_path) as im:
            rgb = np.asarray(im.convert("RGB"), dtype=np.uint8)
        depth8 = DepthEstimator(model).estimate(rgb)
        d_dir.mkdir(parents=True, exist_ok=True)
        tmp = png.with_suffix(".tmp.png")
        try:
            Image.fromarray(depth8, mode="L").save(tmp, format="PNG")
            tmp.replace(png)
        finally:
            tmp.unlink(missing_ok=True)
        write_atomic(
            meta,
            {
                "picture": cover_path.name,
                "picture_sha256": sha,
                "model": DEPTH_MODEL_REPO,
                "width": int(rgb.shape[1]),
                "height": int(rgb.shape[0]),
            },
        )
        if depth8.shape != (h, w):
            depth8 = cv2.resize(depth8, (w, h), interpolation=cv2.INTER_CUBIC)
        return depth8
    except (DepthError, OSError, UnidentifiedImageError, RuntimeError):
        return None


@dataclass(frozen=True)
class DepthOutcome:
    page_number: int
    status: Literal["written", "kept", "failed"]
    reason: str = ""


def estimate_page_depth(
    folder: BookFolder,
    page: dict,
    estimator: DepthEstimator,
    *,
    force: bool = False,
) -> DepthOutcome:
    number = int(page["page_number"])
    picture = _page_picture(folder, page)
    if not picture.is_file():
        return DepthOutcome(number, "failed", f"{picture.name} is missing")
    if not force:
        state, _ = depth_state(folder, page)
        if state == "ok":
            return DepthOutcome(number, "kept")
    try:
        with Image.open(picture) as im:
            rgb = np.asarray(im.convert("RGB"), dtype=np.uint8)
    except (OSError, UnidentifiedImageError) as exc:
        return DepthOutcome(number, "failed", f"cannot read {picture.name}: {exc}")
    depth8 = estimator.estimate(rgb)
    out_png = depth_png_path(folder, number)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_png.with_suffix(".tmp.png")
    try:
        Image.fromarray(depth8, mode="L").save(tmp, format="PNG")
        tmp.replace(out_png)
    finally:
        tmp.unlink(missing_ok=True)
    write_atomic(
        depth_meta_path(folder, number),
        {
            "page_number": number,
            "picture": picture.name,
            "picture_sha256": sha256_file(picture),
            "model": DEPTH_MODEL_REPO,
            "width": int(rgb.shape[1]),
            "height": int(rgb.shape[0]),
        },
    )
    return DepthOutcome(number, "written")


def estimate_book_depth(
    folder: BookFolder,
    *,
    pages: list[int] | None = None,
    force: bool = False,
    model_root: Path | None = None,
    estimator: DepthEstimator | None = None,
    log: Callable[[str], None] = print,
) -> list[DepthOutcome]:
    book = json.loads(folder.book_json.read_text(encoding="utf-8"))
    target_pages = [
        p
        for p in sorted(book["pages"], key=lambda p: int(p["page_number"]))
        if not pages or int(p["page_number"]) in pages
    ]
    outcomes: list[DepthOutcome] = []
    active_estimator = estimator
    for page in target_pages:
        number = int(page["page_number"])
        if not force:
            state, _ = depth_state(folder, page)
            if state == "ok":
                outcomes.append(DepthOutcome(number, "kept"))
                log(f"  page {number:02d}: kept")
                continue
        if active_estimator is None:
            path = depth_model_path(model_root)
            if not path.is_file():
                download_depth_model(model_root, log=log)
            active_estimator = DepthEstimator(path)
        outcome = estimate_page_depth(folder, page, active_estimator, force=force)
        reason = f" - {outcome.reason}" if outcome.reason else ""
        log(f"  page {outcome.page_number:02d}: {outcome.status}{reason}")
        outcomes.append(outcome)
    return outcomes


# --- 2.5D iterative relief-map parallax renderer -------------------------------------------


class DepthParallaxRenderer:
    """Vectorized 4-step relief-mapped 2.5D parallax warp with optional subtle depth-of-field.

    Uses iterative ray-marching on the smoothed depth map so near objects naturally occlude
    farther regions without stretching seams, and applies an automatic edge-safe overscan so
    borders never wrap or reflect.
    """

    ITERATIONS = 4
    BASE_MAX_SHIFT = 0.026  # fraction of shorter side at strength=1.0

    def __init__(
        self,
        depth8: np.ndarray,
        *,
        strength: float = 1.0,
        motion: DepthMotion = "orbit",
        period_s: float = 8.0,
        focus_depth: float = 0.55,
        dof: float = 0.0,
    ) -> None:
        h, w = depth8.shape[:2]
        self.width = w
        self.height = h
        self.short = min(w, h)
        self.strength = max(0.0, float(strength))
        self.motion: DepthMotion = motion
        self.period_s = max(2.0, float(period_s))
        self.focus_depth = float(np.clip(focus_depth, 0.1, 0.9))
        self.dof = float(np.clip(dof, 0.0, 1.0))

        # Smooth depth gently to avoid jagged foreground edges during parallax shift.
        d = depth8.astype(np.float32) / 255.0
        sigma = max(1.5, self.short * 0.003)
        self.depth = np.ascontiguousarray(cv2.GaussianBlur(d, (0, 0), sigmaX=sigma))

        # Precompute slight overscan coordinates so parallax never exposes image borders.
        max_px = self.BASE_MAX_SHIFT * min(self.strength, 2.0) * self.short
        overscan = 1.0 + min(0.08, (2.2 * max_px) / max(self.short, 1))
        cx, cy = (w - 1) * 0.5, (h - 1) * 0.5
        gx = (np.arange(w, dtype=np.float32) - cx) / overscan + cx
        gy = (np.arange(h, dtype=np.float32) - cy) / overscan + cy
        self.base_x, self.base_y = np.meshgrid(gx, gy)
        self.overscan = overscan

        # Normalized centered coordinates for radial dolly push.
        self.nx = (self.base_x - cx) / max(w * 0.5, 1.0)
        self.ny = (self.base_y - cy) / max(h * 0.5, 1.0)

        # Precompute static DOF blur weight map when DOF is active.
        if self.dof > 0:
            self._dof_weight = np.clip(
                np.abs(self.depth - self.focus_depth) * self.dof * 1.4, 0.0, 0.5
            )[..., None].astype(np.float32)
        else:
            self._dof_weight = None

    def _offset(self, t: float, amount: float) -> tuple[float, float, float]:
        """Return (ox_px, oy_px, dolly_px) at time `t`."""
        max_px = self.BASE_MAX_SHIFT * amount * self.short
        w = 2.0 * math.pi * (t / self.period_s)
        if self.motion == "orbit":
            ox = max_px * math.sin(w)
            oy = max_px * 0.42 * math.sin(2.0 * w + 0.5)
            dolly = max_px * 0.18 * (1.0 - math.cos(w))
        elif self.motion == "drift":
            ox = max_px * math.sin(w)
            oy = max_px * 0.16 * math.cos(w)
            dolly = 0.0
        elif self.motion == "push":
            ox = max_px * 0.25 * math.sin(w)
            oy = max_px * 0.12 * math.sin(w + 1.0)
            dolly = max_px * 0.65 * (0.5 - 0.5 * math.cos(w))
        else:  # pan
            ox = max_px * 1.15 * math.sin(w * 0.5)
            oy = 0.0
            dolly = max_px * 0.1 * (0.5 - 0.5 * math.cos(w))
        return ox, oy, dolly

    def warp(self, image: np.ndarray, t: float, e: float, scale: float = 1.0) -> np.ndarray:
        """Apply 2.5D relief-mapped parallax to `image` (H×W×3 float32 or uint8)."""
        amount = self.strength * scale * e
        if amount <= 1e-4:
            return image.copy()
        ox, oy, dolly = self._offset(t, amount)
        u = self.base_x.copy()
        v = self.base_y.copy()
        for _ in range(self.ITERATIONS):
            d = cv2.remap(self.depth, u, v, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            delta = d - self.focus_depth
            u = self.base_x - (ox + dolly * self.nx) * delta
            v = self.base_y - (oy + dolly * self.ny) * delta

        warped = cv2.remap(
            image, u, v, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101
        )
        if self._dof_weight is not None:
            blur_sigma = max(1.5, self.short * 0.004 * self.dof)
            blurred = cv2.GaussianBlur(warped, (0, 0), sigmaX=blur_sigma)
            w = self._dof_weight * e
            if warped.dtype == np.uint8:
                warped = np.clip(
                    warped.astype(np.float32) * (1.0 - w) + blurred.astype(np.float32) * w + 0.5,
                    0,
                    255,
                ).astype(np.uint8)
            else:
                warped = warped * (1.0 - w) + blurred * w
        return warped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m video_pipeline.depth_parallax",
        description="Download Depth Anything V2 Small ONNX and estimate per-page depth maps.",
    )
    sub = parser.add_subparsers(dest="cmd")
    dl = sub.add_parser("download", help="Download the Depth Anything V2 Small ONNX model")
    dl.add_argument("--models-dir", type=Path, default=None)

    parser.add_argument("--book", help="Book slug to estimate depth maps for")
    parser.add_argument("--page", type=int, action="append", help="Estimate only this page (repeat)")
    parser.add_argument("--force", action="store_true", help="Recompute cached depth maps")
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--books-dir", type=Path, default=None)
    parser.add_argument("--models-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    try:
        if args.cmd == "download":
            download_depth_model(args.models_dir)
            return 0
        if not args.book:
            parser.error("provide `download` or `--book SLUG`")
        folder = book_folder(args.book, args.root, args.books_dir)
        outcomes = estimate_book_depth(
            folder,
            pages=args.page,
            force=args.force,
            model_root=args.models_dir,
        )
    except (LibraryError, DepthError, OSError, KeyError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    written = sum(o.status == "written" for o in outcomes)
    kept = sum(o.status == "kept" for o in outcomes)
    failed = [o for o in outcomes if o.status == "failed"]
    print(f"{written} written, {kept} kept, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

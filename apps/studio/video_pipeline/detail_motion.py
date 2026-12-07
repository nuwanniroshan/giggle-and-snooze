"""Small deterministic deformations with pinned boundaries, shared by every book.

No semantic guesses are made here: the planner identifies the region and its purpose.
Layer regions move with their cutout; picture regions act on the static background.
"""

from __future__ import annotations

import math

import cv2
import numpy as np

from video_pipeline.motion_plan import DetailMotion


class DetailWarp:
    def __init__(self, spec: DetailMotion, offset=(0, 0), size=None):
        self.spec = spec
        x0, y0, x1, y1 = spec.box
        ox, oy = offset
        # A segmentation crop can be tighter than the planning box.
        self.box = (
            max(0, x0 - ox),
            max(0, y0 - oy),
            min(size[0], x1 - ox) if size else x1 - ox,
            min(size[1], y1 - oy) if size else y1 - oy,
        )
        a, b, c, d = self.box
        self.empty = c <= a or d <= b
        if self.empty:
            return
        yy, xx = np.mgrid[b:d, a:c].astype(np.float32)
        # Coordinates stay relative to the requested box even when its cutout is cropped.
        cx, cy = (x0 + x1 - 1) / 2 - ox, (y0 + y1 - 1) / 2 - oy
        self.xx, self.yy = xx - a, yy - b
        self.rx, self.ry = xx - cx, yy - cy
        nx = self.rx / max(1, (x1 - x0 - 1) / 2)
        ny = self.ry / max(1, (y1 - y0 - 1) / 2)
        self.weight = np.maximum(0, 1 - nx * nx - ny * ny) ** 1.35
        self.short = min(x1 - x0, y1 - y0)

    def apply(self, image: np.ndarray, t: float, strength: float) -> None:
        if self.empty or strength <= 0 or self.spec.amplitude <= 0:
            return
        s = self.spec
        phase = (t / s.period_s + s.phase) % 1
        wave = math.sin(2 * math.pi * phase)
        amount = s.amplitude * min(strength, 2.0)
        if s.type == "breathe":
            # Radial expansion within the patch, pinned at its perimeter.
            scale = amount * 1.6 * wave * self.weight
            dx = -self.rx * scale
            dy = -self.ry * scale
        elif s.type == "blink":
            # One brief closure per cycle; rotate the compression axis for a slanted eye.
            # Stylised eye compression, not synthesized eyelid artwork.
            distance = abs(phase - 0.5) * s.period_s
            close = max(0.0, 1 - distance / 0.16)
            close = close * close * (3 - 2 * close)
            closure = min(1, amount) * close
            if closure <= 0:
                return
            angle = math.radians(s.angle_deg)
            ca, sa = math.cos(angle), math.sin(angle)
            along = self.rx * ca + self.ry * sa
            across = -self.rx * sa + self.ry * ca
            radius_x = (s.box[2] - s.box[0]) * 0.43
            radius_y = (s.box[3] - s.box[1]) * 0.27
            ellipse = (along / radius_x) ** 2 + (across / radius_y) ** 2
            blend = np.clip((1 - ellipse) / 0.25, 0, 1)
            blend *= np.clip(self.weight * 12, 0, 1)
            # A monotonic compressed opening avoids the folded ring produced by a
            # high-amplitude radial warp. Exposed lid areas sample the nearby rim.
            edge = radius_y * np.sqrt(np.maximum(0, 1 - (along / radius_x) ** 2))
            opening = max(0.04, 1 - closure)
            mapped = np.where(
                np.abs(across) < edge * opening,
                across / opening,
                np.sign(across) * (edge + 2),
            )
            displacement = mapped - across
            x0, y0, x1, y1 = self.box
            patch = image[y0:y1, x0:x1]
            moved = cv2.remap(
                patch,
                (self.xx - sa * displacement).astype(np.float32),
                (self.yy + ca * displacement).astype(np.float32),
                cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_REPLICATE,
            )
            # Smooth stretched rim samples into the lid, retaining the source palette.
            lid = cv2.GaussianBlur(moved, (0, 0), max(0.6, radius_y * 0.14))
            moved = moved * (1 - closure) + lid * closure
            eye_pixels = patch[ellipse < 0.6]
            if eye_pixels.size:
                luminance = eye_pixels[..., :3].mean(axis=-1)
                ink = np.median(eye_pixels[luminance <= np.quantile(luminance, 0.1)], axis=0)
                seam = (
                    np.exp(-((across / 0.65) ** 2))
                    * np.maximum(0, 1 - (along / radius_x) ** 2)
                    * closure
                )[..., None]
                moved = moved * (1 - seam) + ink * seam
            # The temporal blend also keeps the rim continuous during partial closure.
            alpha = (blend * closure)[..., None]
            patch[...] = patch * (1 - alpha) + moved * alpha
            return
        else:
            vx, vy = s.direction
            norm = math.hypot(vx, vy)
            vx, vy = vx / norm, vy / norm
            if s.type == "flow":
                # A travelling refractive wave, not back-and-forth translation of the water.
                along = self.rx * vx + self.ry * vy
                wave = np.sin(2 * np.pi * (along / max(8, self.short * 0.45) - phase))
            else:
                # Organic wind-gust sway (still strictly periodic with period_s).
                wave = 0.78 * math.sin(2 * math.pi * phase) + 0.22 * math.sin(
                    4 * math.pi * phase + 0.7
                )
            displacement = -amount * 2.2 * self.short * wave * self.weight
            dx, dy = displacement * vx, displacement * vy
        x0, y0, x1, y1 = self.box
        patch = image[y0:y1, x0:x1]
        moved = cv2.remap(
            patch,
            (self.xx + dx).astype(np.float32),
            (self.yy + dy).astype(np.float32),
            cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_REPLICATE,
        )
        # cv2 interpolation preserves samples outside the ellipse, including its boundary.
        patch[...] = moved


def grounded_warp(rgba, matrix, offset, support_box, width, height):
    """Blend affine motion into a fixed lower support band instead of pivoting the feet.

    The bottom 15% of the planned layer box is exactly stationary. Motion ramps smoothly
    over the next 45%. Transparent pixels use premultiplied RGBA throughout.
    """
    h, w = rgba.shape[:2]
    ox, oy = offset
    corners = np.array([[0, 0, 1], [w, 0, 1], [0, h, 1], [w, h, 1]]) @ matrix.T
    x0 = max(0, min(ox, math.floor(corners[:, 0].min()) - 1))
    y0 = max(0, min(oy, math.floor(corners[:, 1].min()) - 1))
    x1 = min(width, max(ox + w, math.ceil(corners[:, 0].max()) + 1))
    y1 = min(height, max(oy + h, math.ceil(corners[:, 1].max()) + 1))
    if x1 <= x0 or y1 <= y0:
        return None
    yy, xx = np.mgrid[y0:y1, x0:x1].astype(np.float32)
    inverse = cv2.invertAffineTransform(matrix)
    mx = inverse[0, 0] * xx + inverse[0, 1] * yy + inverse[0, 2]
    my = inverse[1, 0] * xx + inverse[1, 1] * yy + inverse[1, 2]
    height_box = max(1, support_box[3] - support_box[1])
    weight = np.clip((support_box[3] - height_box * 0.15 - yy) / (height_box * 0.45), 0, 1)
    weight = weight * weight * (3 - 2 * weight)
    src_x = (xx - ox) * (1 - weight) + mx * weight
    src_y = (yy - oy) * (1 - weight) + my * weight
    warped = cv2.remap(
        rgba,
        src_x.astype(np.float32),
        src_y.astype(np.float32),
        cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
    )
    return (x0, y0, x1, y1), warped

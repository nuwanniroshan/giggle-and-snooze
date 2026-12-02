"""Run real cut/fill QA in an isolated folder, leaving library outputs untouched."""

import argparse
import json
import time
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from video_pipeline import cut_layers as cuts
from video_pipeline.library import PROJECT_ROOT, BookFolder
from video_pipeline.motion_plan import MotionPlan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--book", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pages", type=int, nargs="+", default=[1, 3])
    parser.add_argument(
        "--inspect-only",
        action="store_true",
        help="Rebuild previews/metrics from existing cut outputs",
    )
    args = parser.parse_args()
    cfg = cuts.read_config(PROJECT_ROOT)
    if not args.inspect_only:
        print("Loading local segmentation and fill models...", flush=True)
        seg, fill = cuts.load_real_models(PROJECT_ROOT, cfg["models"])
    folder = BookFolder("sample", books_dir=args.output.resolve())
    report = []
    for n in args.pages:
        plan = MotionPlan.model_validate_json(
            (args.book / "animation" / f"page_{n:02d}.json").read_text()
        )
        picture = args.book / "illustrations" / plan.picture.file
        started = time.perf_counter()
        result = (
            cuts.CutResult(n, "inspected")
            if args.inspect_only
            else cuts.cut_page(
                folder,
                n,
                picture,
                plan,
                seg,
                fill,
                cfg["cut"]["feather_px"],
                cuts.model_ids(cfg["models"]),
            )
        )
        out = cuts.layers_dir(folder, n)
        manifest = json.loads((out / cuts.MANIFEST).read_text())
        original = Image.open(picture).convert("RGB")
        background = Image.open(out / "background.png").convert("RGB")
        reconstructed = background.convert("RGBA")
        yy, xx = np.indices((original.height, original.width))
        checker = np.where(((xx // 16 + yy // 16) % 2)[..., None], 195, 240).astype(np.uint8)
        checker = Image.fromarray(np.repeat(checker, 3, axis=2)).convert("RGBA")
        metrics = []
        union = np.zeros((original.height, original.width), bool)
        for target, entry in zip(plan.layers, manifest["layers"], strict=True):
            if entry["file"]:
                layer = Image.open(out / entry["file"]).convert("RGBA")
                checker.alpha_composite(layer, tuple(entry["offset"]))
                reconstructed.alpha_composite(layer, tuple(entry["offset"]))
                alpha = np.zeros(union.shape, np.uint8)
                x, y = entry["offset"]
                alpha[y : y + layer.height, x : x + layer.width] = np.asarray(layer)[:, :, 3]
                mask = alpha == 255
                union |= mask
                metrics.append(
                    {
                        "name": target.name,
                        "opaque_pixels": int(mask.sum()),
                        "include_hits": sum(bool(mask[y, x]) for x, y in target.include_points),
                        "include_total": len(target.include_points),
                        "exclude_hits": sum(not bool(mask[y, x]) for x, y in target.exclude_points),
                        "exclude_total": len(target.exclude_points),
                        "guide_violations": cuts.prompt_violations(mask, target),
                    }
                )
        panels = [original, checker.convert("RGB"), background, reconstructed.convert("RGB")]
        sheet = Image.new("RGB", (original.width * 2, (original.height + 35) * 2), "white")
        draw = ImageDraw.Draw(sheet)
        for i, (panel, label) in enumerate(
            zip(
                panels,
                ["Original", "Extracted layer", "Subject removed", "Recomposed"],
                strict=True,
            )
        ):
            x, y = (i % 2) * original.width, (i // 2) * (original.height + 35)
            draw.text((x + 10, y + 10), label, fill="black")
            sheet.paste(panel, (x, y + 35))
        sheet.save(out / "comparison.jpg")
        checker.save(out / "cutout-checker.png")
        boxes = [layer.box for layer in plan.layers]
        focus = (
            max(0, min(b[0] for b in boxes) - 25),
            max(0, min(b[1] for b in boxes) - 25),
            min(original.width, max(b[2] for b in boxes) + 25),
            min(original.height, max(b[3] for b in boxes) + 25),
        )
        crops = [panel.crop(focus) for panel in panels]
        cw, ch = crops[0].size
        detail = Image.new("RGB", (cw * 4, ch + 35), "white")
        draw = ImageDraw.Draw(detail)
        for i, (crop, label) in enumerate(
            zip(crops, ["Original", "Cutout", "Background", "Recomposed"], strict=True)
        ):
            draw.text((cw * i + 5, 10), label, fill="black")
            detail.paste(crop, (cw * i, 35))
        detail.save(out / "detail.png")
        hole = cuts.dilate(union, manifest["feather_px"] + round(min(union.shape) / 128))
        delta = np.any(np.asarray(original) != np.asarray(background), axis=2)
        (out / "metrics.json").write_text(
            json.dumps(
                {
                    "layers": metrics,
                    "changed_pixels_outside_removal_mask": int((delta & ~hole).sum()),
                },
                indent=2,
            )
        )
        row = {
            "page": n,
            "status": result.status,
            "seconds": round(time.perf_counter() - started, 2),
            "empty": result.empty,
            "output": str(out),
        }
        report.append(row)
        print(json.dumps(row), flush=True)
    (args.output / ("inspection.json" if args.inspect_only else "report.json")).write_text(
        json.dumps(report, indent=2)
    )


if __name__ == "__main__":
    main()

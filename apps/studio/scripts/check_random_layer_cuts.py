"""Reproducible cross-book cut QA, with a browsable gallery and full-size outputs."""

import argparse
import hashlib
import html
import json
import random
import time
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from video_pipeline import cut_layers as cuts
from video_pipeline.library import PROJECT_ROOT, BookFolder
from video_pipeline.motion_plan import MotionPlan


def select_samples(root, count, seed):
    rng = random.Random(seed)
    books = sorted(
        b
        for b in root.iterdir()
        if list((b / "animation").glob("page_*.json")) and b.name != "the-dragon-of-the-lost-city"
    )
    selected = []
    for book in rng.sample(books, min(count, len(books))):
        plans = sorted((book / "animation").glob("page_*.json"))
        rng.shuffle(plans)
        for path in plans:
            plan = MotionPlan.model_validate_json(path.read_text(encoding="utf-8"))
            picture = book / "illustrations" / plan.picture.file
            if (
                picture.exists()
                and hashlib.sha256(picture.read_bytes()).hexdigest() == plan.picture.sha256
            ):
                layer = rng.choice(plan.layers)
                selected.append(
                    (book, picture, plan.model_copy(update={"layers": [layer], "effects": []}))
                )
                break
        else:
            raise ValueError(f"No current image/plan pair for randomly selected book {book.name}")
    return selected


def font(size):
    try:
        return ImageFont.truetype("C:/Windows/Fonts/arial.ttf", size)
    except OSError:
        return ImageFont.load_default()


def panel_sheet(panels, labels, width=420):
    height = round(width * panels[0].height / panels[0].width)
    sheet = Image.new("RGB", (width * len(panels), height + 38), "#f6f7fa")
    draw = ImageDraw.Draw(sheet)
    for i, (panel, label) in enumerate(zip(panels, labels, strict=True)):
        draw.text((i * width + 10, 9), label, fill="#182030", font=font(17))
        sheet.paste(panel.resize((width, height), Image.Resampling.LANCZOS), (i * width, 38))
    return sheet


def previews(picture, plan, out):
    original = Image.open(picture).convert("RGB")
    original.save(out / "original.png")
    background = Image.open(out / "background.png").convert("RGB")
    merged = background.convert("RGBA")
    yy, xx = np.indices((original.height, original.width))
    checker = np.repeat(
        np.where(((xx // 16 + yy // 16) % 2)[..., None], 195, 240).astype(np.uint8), 3, axis=2
    )
    layered = Image.fromarray(checker).convert("RGBA")
    manifest = json.loads((out / cuts.MANIFEST).read_text())
    union = np.zeros((original.height, original.width), bool)
    metrics = []
    for target, entry in zip(plan.layers, manifest["layers"], strict=True):
        if entry["empty"]:
            raise ValueError(f"Empty layer: {target.name}")
        with Image.open(out / entry["file"]) as im:
            rgba = im.convert("RGBA")
        offset = tuple(entry["offset"])
        layered.alpha_composite(rgba, offset)
        merged.alpha_composite(rgba, offset)
        alpha = np.zeros(union.shape, np.uint8)
        x, y = offset
        alpha[y : y + rgba.height, x : x + rgba.width] = np.asarray(rgba)[:, :, 3]
        mask = alpha == 255
        union |= mask
        metrics.append(
            {
                "subject": target.name,
                "include_hits": sum(bool(mask[y, x]) for x, y in target.include_points),
                "include_total": len(target.include_points),
                "exclude_hits": sum(not bool(mask[y, x]) for x, y in target.exclude_points),
                "exclude_total": len(target.exclude_points),
                "guide_violations": cuts.prompt_violations(mask, target),
            }
        )
    layered.save(out / "layered.png")
    merged.convert("RGB").save(out / "merged.png")
    panels = [original, layered.convert("RGB"), background, merged.convert("RGB")]
    labels = ["Original", "Extracted layer", "Background", "Merged"]
    panel_sheet(panels, labels).save(out / "comparison.jpg", quality=94)
    x0, y0, x1, y1 = plan.layers[0].box
    crop = (
        max(0, x0 - 25),
        max(0, y0 - 25),
        min(original.width, x1 + 25),
        min(original.height, y1 + 25),
    )
    detail = [panel.crop(crop) for panel in panels]
    panel_sheet(detail, labels, width=min(420, detail[0].width)).save(out / "detail.png")
    hole = cuts.dilate(union, manifest["feather_px"] + round(min(union.shape) / 128))
    changed = np.any(np.asarray(original) != np.asarray(background), axis=2)
    metrics = {
        "subjects": metrics,
        "changed_pixels_outside_removal_mask": int((changed & ~hole).sum()),
    }
    (out / "metrics.json").write_text(json.dumps(metrics, indent=2))
    return metrics


def gallery(output, report):
    sections, thumbs = [], []
    for row in report:
        title = f"{row['book']} / page {row['page']:02d} / {row['subject']}"
        review = row.get("visual_review", {"verdict": "Awaiting visual review", "notes": ""})
        dest = Path(row["output"])
        relative = dest.relative_to(output).as_posix()
        if row["status"] == "cut":
            links = " · ".join(
                f'<a href="{relative}/{name}.png">{label}</a>'
                for name, label in [
                    ("original", "Original"),
                    (row["subject"], "Transparent PNG"),
                    ("layered", "Layer preview"),
                    ("background", "Background"),
                    ("merged", "Merged"),
                    ("detail", "Close-up"),
                ]
            )
            body = f'<p>{links}</p><a href="{relative}/detail.png"><img src="{relative}/comparison.jpg"></a>'
            thumb = Image.open(dest / "comparison.jpg").convert("RGB")
        else:
            body = f'<p class="failure">Rejected: {html.escape(row["error"])}</p>'
            thumb = Image.new("RGB", (1680, 150), "#fff1ef")
            ImageDraw.Draw(thumb).text((15, 30), row["error"][:150], fill="black", font=font(16))
        banner = Image.new("RGB", (1680, thumb.height + 58), "#eef1f6")
        ImageDraw.Draw(banner).text((14, 18), title, fill="#162030", font=font(21))
        banner.paste(thumb, (0, 58))
        thumbs.append(banner)
        sections.append(
            f"<section><h2>{html.escape(title)}</h2><p><strong>{html.escape(review['verdict'])}</strong> · pipeline: {row['status']} · {row['seconds']} seconds</p><p>{html.escape(review['notes'])}</p>{body}</section>"
        )
    sheet = Image.new("RGB", (1680, sum(i.height for i in thumbs)), "white")
    y = 0
    for thumb in thumbs:
        sheet.paste(thumb, (0, y))
        y += thumb.height
    sheet.save(output / "overview.jpg", quality=94)
    document = (
        '<!doctype html><meta charset="utf-8"><title>Random book layer tests</title><style>body{font:16px system-ui;background:#eef1f6;color:#182030;max-width:1700px;margin:35px auto;padding:0 20px}section{background:white;padding:20px;margin:25px 0;border-radius:12px}img{width:100%;height:auto}a{color:#1556ad}h2{font-size:20px}.failure{color:#a22}</style><h1>Random book layer tests</h1><p>Original · extracted layer · repaired background · merged result. Click each comparison for a close-up, or use the links for full-resolution PNGs. Guide compliance is not proof of a perfect boundary.</p>'
        + "".join(sections)
    )
    (output / "index.html").write_text(document, encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--books", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--count", type=int, default=6)
    parser.add_argument("--seed", type=int, default=20261202)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    samples = select_samples(args.books, args.count, args.seed)
    for book, _, plan in samples:
        print(f"Selected: {book.name} / {plan.page_number} / {plan.layers[0].name}", flush=True)
    cfg = cuts.read_config(PROJECT_ROOT)
    (output / "config.json").write_text(json.dumps(cfg, indent=2))
    print("Loading local models once for all samples...", flush=True)
    seg, fill = cuts.load_real_models(PROJECT_ROOT, cfg["models"])
    report = []
    for book, picture, plan in samples:
        folder = BookFolder(book.name, books_dir=output / "samples")
        out = cuts.layers_dir(folder, plan.page_number)
        row = {
            "book": book.name,
            "page": plan.page_number,
            "subject": plan.layers[0].name,
            "output": str(out),
            "seed": args.seed,
        }
        started = time.perf_counter()
        out.mkdir(parents=True, exist_ok=True)
        (out / "test-plan.json").write_text(plan.model_dump_json(indent=2))
        try:
            result = cuts.cut_page(
                folder,
                plan.page_number,
                picture,
                plan,
                seg,
                fill,
                cfg["cut"]["feather_px"],
                cuts.model_ids(cfg["models"]),
            )
            row["status"] = result.status
            row["metrics"] = previews(picture, plan, out)
        except Exception as exc:
            row.update(status="rejected", error=f"{type(exc).__name__}: {exc}")
        row["seconds"] = round(time.perf_counter() - started, 2)
        report.append(row)
        (output / "report.json").write_text(json.dumps(report, indent=2))
        print(json.dumps(row), flush=True)
        gallery(output, report)
    print(f"Gallery: {output / 'index.html'}", flush=True)


if __name__ == "__main__":
    main()

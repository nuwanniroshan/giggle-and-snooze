"""CLI: paint a book's missing illustrations with ChatGPT image generation via Codex.

    python -m video_pipeline.illustrate --book <slug> [--force] [--root PATH]
    python -m video_pipeline.illustrate --book <slug> --page N [--cut]
    python -m video_pipeline.illustrate --book <slug> --cover front|print|back

Paints `page_NN.png` for every page, then `cover_front.png` and `cover_back.png`, into
`books/<slug>/illustrations/`. A book marked with titled covers (spec 022) instead gets a lettered
4:3 video cover `cover_front.png` and a square print cover `cover_front_print.png`, without channel
branding; every titled cover is read back by Codex (title, subtitle, absence of branding) and painted
again until it passes, up to `tries` in `config/covers.json` (a failed cover is never saved). Existing files are kept unless `--force`. Page 1 is painted first
and goes to every later image as a reference so the characters look the same on every page.
Uses the ChatGPT login of the Codex CLI (the same one the script and story stages use).
Each freshly painted story page then gets a fresh motion plan (spec 009); covers get none.

`--page N` or `--cover front|print|back` repaints exactly one picture (spec 019), keeping the old one as
`<name>.png.bak` and restoring it if painting fails. A repainted page is planned again, and with
`--cut` its layers are cut too; a cover gets neither. `--cover print` exists only for books with
titled covers; an older book's `--cover front` is repainted the old way, without lettering.
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from PIL import Image

from video_pipeline import cleanup, cut_layers
from video_pipeline.agents import AgentUnavailable, codex_status
from video_pipeline.art_styles import STYLES
from video_pipeline.blueprint import (
    BlueprintError,
    blueprint_sha256,
    load_blueprint,
    load_context,
    record_use,
    style_text,
)
from video_pipeline.characters import cover_characters_text, page_characters_text
from video_pipeline.cleanup import CleanupError
from video_pipeline.covers import (
    CHECK_SCHEMA,
    TITLED_STEMS,
    CoverError,
    CoverSettings,
    build_check_command,
    build_cover_command,
    check_problem,
    cover_request,
    image_codex_flags,
    load_cover_settings,
    parse_reading,
    titled_covers,
    trim_to_ratio,
)
from video_pipeline.cut_layers import ModelLoadError, ModelsMissing
from video_pipeline.library import (
    BOOK_FILE,
    PROJECT_ROOT,
    LibraryError,
    book_folder,
    resolve_books_dir,
    temp_dir_for,
)
from video_pipeline.motion_plan import PlanError, PlanOutcome, load_limits, plan_page

IMAGE_TIMEOUT_S = 600
MIN_SIDE = 512
LANDSCAPE_RATIO = (16, 9)
READ_RETRY_DELAYS = (0.15, 0.3, 0.5, 0.8, 1.2)
BRAND_STYLE_REFERENCE = Path("assets/brand/style.jpg")
STYLE_REFERENCE_LINE = (
    "Use {which} strictly as the visual art-style reference: match its geometric angular "
    "linework, heavy varying-weight dark ink outlines, high-contrast flat cel shading, vibrant "
    "neon-acid palette, caricatured kinetic proportions and urban graphic-novel energy. Do not "
    "copy the characters, outfits or scene from the style reference."
)
STYLE_LINE = (
    "Wide landscape picture-book illustration, generated at landscape size 1536x1024 (never "
    "square, never portrait). Compose it for a 16:9 film frame: keep every important character "
    "and object inside the central 80% of the height, and fill the full width with scenery. "
    "Keep the exact art style, colours and character designs of the reference image when one is "
    "attached. No text, letters or logos anywhere."
)


class IllustrateError(Exception):
    """A picture could not be painted; the message names the file and the reason."""


def cover_prompts(book: dict) -> dict[str, str]:
    meta = book["metadata"]
    title, blurb = meta.get("title", ""), meta.get("blurb", "")
    return {
        "cover_front": (
            f'Front cover art for the children\'s picture book "{title}". Story: {blurb} '
            "Show the main character from the reference image in a joyful, inviting pose in the "
            "story's setting, with calm, uncluttered sky or scenery across the top 35% of the picture "
            "(the title is added there later). Leave the cover without any lettering."
        ),
        "cover_back": (
            f'Back cover art for the picture book "{title}": a quiet, cozy scene from the story '
            "world without people, painted in the same style, with open space in the middle. "
            "Leave the cover without any lettering."
        ),
    }


def plan_images(
    book: dict,
    style: str | None = None,
    *,
    art: dict | None = None,
    settings: CoverSettings | None = None,
) -> list[tuple[str, str]]:
    """(file stem, prompt) in painting order: pages by number, then the covers.

    `style` (the blueprint's art text) is put in front of every prompt, covers included. A book
    with a character sheet (spec 018) adds the looks of each page's characters, and of the whole
    sheet on the covers; a book without one gets exactly the old prompts. A book with titled
    covers (spec 022), given `settings`, gets the video and print front covers from
    `cover_request` (with `art`, not prefixed by `style`) before the unchanged back cover."""

    def with_characters(prompt: str, block: str) -> str:
        return f"{prompt}\n\n{block}" if block else prompt

    if not style:
        bible = book.get("style_bible") or {}
        if bible.get("medium_key") in STYLES:
            style = "\n".join(
                str(bible[key]) for key in ("style_prompt_prefix", "line", "lighting", "composition")
                if bible.get(key)
            )
    pages = sorted(book["pages"], key=lambda p: p["page_number"])
    items = [
        (Path(_page_file(p)).stem, with_characters(p["prompt"], page_characters_text(book, p)))
        for p in pages
    ]
    covers = cover_prompts(book)
    cast = cover_characters_text(book)
    titled = settings is not None and titled_covers(book)
    if not titled:
        items.append(("cover_front", with_characters(covers["cover_front"], cast)))
    items.append(("cover_back", with_characters(covers["cover_back"], cast)))
    if style:
        items = [(stem, f"{style}\n\n{prompt}") for stem, prompt in items]
    if titled:
        front = [(stem, cover_request(book, art, stem, settings)) for stem in TITLED_STEMS]
        items[-1:-1] = front
    return items


def _page_file(page: dict) -> str:
    return page.get("illustration_file") or f"page_{int(page['page_number']):02d}.png"


def brand_style_reference(root: Path) -> Path | None:
    """The shared brand art-style reference image (`assets/brand/style.jpg`), if present."""
    path = Path(root) / BRAND_STYLE_REFERENCE
    return path if path.is_file() else None


def build_image_command(
    binary: Path,
    prompt: str,
    reference: Path | None,
    *,
    style_reference: Path | None = None,
    scene_reference: Path | None = None,
) -> list[str]:
    command = [str(binary), *image_codex_flags()]
    ref_notes: list[str] = []
    if style_reference is not None:
        command += ["-i", str(style_reference)]
        if reference is not None:
            ref_notes.append(STYLE_REFERENCE_LINE.format(which="the first attached image"))
            ref_notes.append(
                "Use the second attached image as this book's character and world continuity "
                "reference: keep the characters' looks and designs consistent with it."
            )
        else:
            ref_notes.append(STYLE_REFERENCE_LINE.format(which="the attached image"))
    if reference is not None:
        command += ["-i", str(reference)]
    if scene_reference is not None:
        command += ["-i", str(scene_reference)]
        ref_notes.append(
            "CRITICAL — SCENE REDRAW REFERENCE (the final attached image): This is a keyframe "
            "from a movie trailer. FAITHFULLY redraw this exact shot's camera angle, background "
            "environment, hero/subject pose, action, and lighting in our hand-drawn illustration "
            "style (bold ink outlines and cel/coloured-pencil shading, NO photorealistic textures "
            "or watermarks). Seamlessly place our book's characters (matching the character "
            "continuity reference) into the foreground or side of THIS exact redrawn scene as "
            "described below so the trailer moment is unmistakably recognizable in our own art style."
        )
    notes = ("\n\n" + "\n".join(ref_notes)) if ref_notes else ""
    task = (
        "Use the image generation tool to create this picture. Reply with only the absolute "
        "local path of the generated image. Do not use the shell to copy it to ./out.png; "
        f"the calling pipeline will copy the image itself.\n\n{STYLE_LINE}{notes}\n\n"
        f"{prompt}"
    )
    return [*command, "--", task]


def crop_to_landscape(path: Path) -> None:
    """Centre-crop a landscape picture to exactly 16:9, in place. A square or portrait result is
    refused (IllustrateError), since cropping it would cut away most of the picture."""
    with Image.open(path) as im:
        im.load()
        width, height = im.size
        if width / height < 1.3:
            raise IllustrateError(f"{path.name}: came back {width}x{height}, not landscape")
        want = LANDSCAPE_RATIO[0] / LANDSCAPE_RATIO[1]
        if abs(width / height - want) < 0.005:
            return
        if width / height > want:
            new_w, new_h = round(height * want), height
        else:
            new_w, new_h = width, round(width / want)
        left, top = (width - new_w) // 2, (height - new_h) // 2
        cropped = im.convert("RGB").crop((left, top, left + new_w, top + new_h))
    cropped.save(path, format="PNG")


def check_image(path: Path) -> None:
    try:
        with Image.open(path) as im:
            im.load()
            width, height = im.size
    except Exception as exc:  # noqa: BLE001 - any unreadable file is the same failure
        raise IllustrateError(f"{path.name}: not a readable image ({exc})") from None
    if min(width, height) < MIN_SIDE:
        raise IllustrateError(f"{path.name}: image too small ({width}x{height})")


def _temp_root_for_target(
    target: Path,
    *,
    temp_root: Path | None = None,
    root: Path | None = None,
) -> Path:
    """Resolve the temp parent inside the books library (never OS temp)."""
    if temp_root is not None:
        temp_root.mkdir(parents=True, exist_ok=True)
        return temp_root
    if target.parent.name == "illustrations" and (target.parent.parent / BOOK_FILE).is_file():
        return temp_dir_for(target.parent.parent.parent)
    if root is not None:
        return temp_dir_for(resolve_books_dir(root))
    fallback = target.parent / ".tmp"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _repair_windows_permissions(path: Path) -> None:
    """Best-effort repair when a Windows Codex sandbox writes a file with restrictive ACLs."""
    if sys.platform != "win32":
        return
    try:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    except OSError:
        pass
    commands: list[list[str]] = [["icacls", str(path), "/reset"]]
    user = os.environ.get("USERNAME", "").strip()
    if user:
        commands.append(["icacls", str(path), "/grant", f"{user}:R"])
    for args in commands:
        try:
            subprocess.run(
                args,
                capture_output=True,
                timeout=5,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            pass


def _read_bytes_resilient(
    path: Path,
    *,
    delays: Sequence[float] = READ_RETRY_DELAYS,
) -> bytes:
    """Read a Codex-produced file, tolerating transient Windows locks and sandbox ACLs."""
    repaired = False
    last_exc: OSError | None = None
    for attempt in range(len(delays) + 1):
        try:
            return path.read_bytes()
        except PermissionError as exc:
            last_exc = exc
            if not repaired:
                _repair_windows_permissions(path)
                repaired = True
                try:
                    return path.read_bytes()
                except PermissionError as retry_exc:
                    last_exc = retry_exc
            if attempt < len(delays):
                time.sleep(delays[attempt])
        except OSError as exc:
            raise IllustrateError(f"{path.name}: could not read generated file ({exc})") from None
    raise IllustrateError(
        f"{path.name}: permission denied reading generated file ({last_exc})"
    ) from None


def paint_one(
    binary: Path,
    prompt: str,
    reference: Path | None,
    target: Path,
    *,
    style_reference: Path | None = None,
    scene_reference: Path | None = None,
    temp_root: Path | None = None,
) -> None:
    """Paint one picture; a non-landscape or unreadable result is painted again (up to 3 tries)."""
    for attempt in range(3):
        try:
            return _paint_once(
                binary,
                prompt,
                reference,
                target,
                style_reference=style_reference,
                scene_reference=scene_reference,
                temp_root=temp_root,
            )
        except IllustrateError as exc:
            msg = str(exc)
            retryable = "not landscape" in msg or "permission denied" in msg
            if not retryable or attempt == 2:
                raise


def _paint_once(
    binary: Path,
    prompt: str,
    reference: Path | None,
    target: Path,
    *,
    style_reference: Path | None = None,
    scene_reference: Path | None = None,
    temp_root: Path | None = None,
) -> None:
    work_parent = _temp_root_for_target(target, temp_root=temp_root)
    # Windows sandbox helpers can retain handles briefly after Codex exits.
    with tempfile.TemporaryDirectory(
        prefix="kiddo-image-", dir=work_parent, ignore_cleanup_errors=True
    ) as tmp:
        work = Path(tmp)
        try:
            result = subprocess.run(
                build_image_command(
                    binary,
                    prompt,
                    reference,
                    style_reference=style_reference,
                    scene_reference=scene_reference,
                ),
                cwd=work,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=IMAGE_TIMEOUT_S,
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            raise IllustrateError(f"{target.name}: timed out after {IMAGE_TIMEOUT_S} s") from None
        out = work / "out.png"
        if not out.is_file():
            out = _returned_image(result.stdout, work) or out
        if not out.is_file():
            _check_provider_limit(result)
            tail = (result.stderr or result.stdout or "").strip()[-300:]
            raise IllustrateError(f"{target.name}: no image was produced. {tail}")
        out = _processing_copy(out)
        crop_to_landscape(out)
        check_image(out)
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".tmp")
        partial.write_bytes(out.read_bytes())
        partial.replace(target)


def _processing_copy(source: Path) -> Path:
    """Edit a pipeline-owned file, not the sandbox's potentially read-only output."""
    copied = source.with_name("processed.png")
    copied.write_bytes(_read_bytes_resilient(source))
    return copied


def _check_provider_limit(result: subprocess.CompletedProcess) -> None:
    for line in ((result.stderr or "") + "\n" + (result.stdout or "")).splitlines():
        if "usage limit" in line.lower() or "usage_limit_reached" in line.lower():
            raise AgentUnavailable(
                "Codex usage limit reached; resume autopilot when usage is available. "
                "Completed pictures are saved. " + line.strip()
            )


def _returned_image(stdout: str | None, work: Path) -> Path | None:
    """Copy the provider's returned local image into our writable workspace."""
    for line in reversed((stdout or "").splitlines()):
        candidate = Path(line.strip().strip('`"'))
        if (
            candidate.is_absolute()
            and candidate.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
            and candidate.is_file()
        ):
            target = work / "out.png"
            target.write_bytes(_read_bytes_resilient(candidate))
            return target
    return None


def _paint_cover_once(
    binary: Path,
    prompt: str,
    logo: Path,
    reference: Path | None,
    work: Path,
    run,
    *,
    style_reference: Path | None = None,
) -> Path:
    """One titled-cover painting into `work/out.png` (returned)."""
    try:
        result = run(
            build_cover_command(binary, prompt, logo, reference, style_reference=style_reference),
            cwd=work,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=IMAGE_TIMEOUT_S,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        raise IllustrateError(f"painting timed out after {IMAGE_TIMEOUT_S} s") from None
    out = work / "out.png"
    if not out.is_file():
        out = _returned_image(result.stdout, work) or out
    if not out.is_file():
        _check_provider_limit(result)
        tail = (result.stderr or result.stdout or "").strip()[-300:]
        raise IllustrateError(f"no image was produced. {tail}")
    return out


def _read_cover(binary: Path, cover: Path, settings: CoverSettings, work: Path, run):
    """Codex reads the trimmed cover back (title, subtitle, absence of branding)."""
    schema = work / "check_schema.json"
    schema.write_text(json.dumps(CHECK_SCHEMA), encoding="utf-8")
    reply = work / "reply.json"
    try:
        result = run(
            build_check_command(binary, cover, schema, reply, settings.logo_name),
            cwd=work,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=IMAGE_TIMEOUT_S,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        raise IllustrateError(f"cover check timed out after {IMAGE_TIMEOUT_S} s") from None
    if not reply.is_file():
        _check_provider_limit(result)
        raise IllustrateError("cover check gave no answer")
    return parse_reading(_read_bytes_resilient(reply).decode("utf-8"))


def paint_titled_cover(
    binary: Path,
    prompt: str,
    reference: Path | None,
    target: Path,
    *,
    words: tuple[str, str],
    settings: CoverSettings,
    root: Path,
    style_reference: Path | None = None,
    temp_root: Path | None = None,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    log: Callable[[str], None] = print,
) -> None:
    """Paint one titled cover (spec 022): paint with `reference` (and optional `style_reference`)
    attached, trim to the cover's shape, read it back and compare with `words` (title, subtitle).
    A failed try is painted again, up to `settings.tries`; only a passing cover is written to
    `target`."""
    logo = root / settings.logo
    shape = settings.shapes[target.stem]
    if target.stem == "cover_front":
        words = (words[0], "")
    work_parent = _temp_root_for_target(target, temp_root=temp_root, root=root)
    reason = ""
    for attempt in range(1, settings.tries + 1):
        with tempfile.TemporaryDirectory(
            prefix="kiddo-cover-", dir=work_parent, ignore_cleanup_errors=True
        ) as tmp:
            work = Path(tmp)
            try:
                out = _paint_cover_once(
                    binary, prompt, logo, reference, work, run, style_reference=style_reference
                )
                out = _processing_copy(out)
                trim_to_ratio(out, shape)
                check_image(out)
                reading = _read_cover(binary, out, settings, work, run)
                reason = check_problem(reading, *words) or ""
            except (IllustrateError, CoverError) as exc:
                reason = str(exc)
            if not reason:
                target.parent.mkdir(parents=True, exist_ok=True)
                partial = target.with_name(target.name + ".tmp")
                partial.write_bytes(out.read_bytes())
                partial.replace(target)
                log(
                    f"  {target.stem}: accepted after {attempt} painting(s); read title "
                    f"{reading.title!r}, subtitle {reading.subtitle!r}"
                )
                return
            log(f"  {target.stem}: try {attempt} failed: {reason}")
    raise IllustrateError(
        f"{target.name}: failed the cover check {settings.tries} times; last: {reason}"
    )


def illustrate(
    book: dict,
    folder: Path,
    binary: Path,
    force: bool = False,
    paint: Callable[[Path, str, Path | None, Path], None] = paint_one,
    log: Callable[[str], None] = print,
    plan: Callable[[dict], PlanOutcome] | None = None,
    style: str | None = None,
    *,
    art: dict | None = None,
    settings: CoverSettings | None = None,
    paint_cover: Callable[[Path, str, Path | None, Path], None] | None = None,
) -> list[str]:
    """Paint what is missing (or everything with force). Returns the stems painted.

    `plan` is called with the page right after each painted story page (never a kept picture or
    a cover); a failed plan is logged and painting goes on. Titled covers (spec 022) are painted
    with `paint_cover` when given; its IllustrateError stops the run (pictures already painted
    stay saved)."""
    pages = {Path(_page_file(p)).stem: p for p in book["pages"]}
    painted: list[str] = []
    reference: Path | None = None
    for stem, prompt in plan_images(book, style, art=art, settings=settings):
        target = folder / f"{stem}.png"
        if target.exists() and not force:
            log(f"  {stem}: kept")
        else:
            log(f"  {stem}: painting...")
            scene_ref: Path | None = None
            if stem in pages and pages[stem].get("scene_reference"):
                rel = str(pages[stem]["scene_reference"]).replace("\\", "/")
                if not rel.startswith("references/trailer/"):
                    candidate = folder.parent / rel
                    if candidate.is_file():
                        scene_ref = candidate
            painter = paint_cover if stem in TITLED_STEMS and paint_cover else paint
            if scene_ref is not None and painter is not paint_cover:
                try:
                    painter(binary, prompt, reference, target, scene_reference=scene_ref)
                except TypeError:
                    painter(binary, prompt, reference, target)
            else:
                painter(binary, prompt, reference, target)
            painted.append(stem)
            if plan is not None and stem in pages:
                outcome = plan(pages[stem])
                reason = f" – {outcome.reason}" if outcome.reason else ""
                log(f"  {stem}: plan {outcome.status}{reason}")
        if reference is None:
            reference = target
    return painted


def select_images(
    book: dict,
    style: str | None,
    stem: str,
    *,
    art: dict | None = None,
    settings: CoverSettings | None = None,
) -> tuple[str, str]:
    """The one `(stem, prompt)` of `plan_images` for `stem` (so a single repaint gets exactly the
    request a full painting would, character looks included)."""
    for item in plan_images(book, style, art=art, settings=settings):
        if item[0] == stem:
            return item
    raise IllustrateError(f"{stem} is not a picture of this book")


def page_stem(book: dict, number: int) -> str:
    """The file stem of story page `number` (by `page_number`, not list position)."""
    for page in book["pages"]:
        if int(page["page_number"]) == number:
            return Path(_page_file(page)).stem
    raise IllustrateError(f"page {number} is not in the book")


def repaint_reference(book: dict, folder: Path, stem: str) -> Path | None:
    """The picture a single repaint attaches: the first story page (by number) that exists and is
    not the target itself; None when no other page picture exists."""
    for page in sorted(book["pages"], key=lambda p: p["page_number"]):
        candidate = folder / _page_file(page)
        if candidate.stem != stem and candidate.is_file():
            return candidate
    return None


def repaint_one(
    book: dict,
    folder: Path,
    binary: Path,
    stem: str,
    paint: Callable[[Path, str, Path | None, Path], None] = paint_one,
    style: str | None = None,
    log: Callable[[str], None] = print,
    art: dict | None = None,
    settings: CoverSettings | None = None,
) -> Path:
    """Repaint one picture (spec 019 FR-1). The old file is kept as `<name>.png.bak`, and put back
    when painting fails (the error is raised again). Returns the picture's path."""
    stem, prompt = select_images(book, style, stem, art=art, settings=settings)
    target = folder / f"{stem}.png"
    backup = target.with_name(target.name + ".bak")
    if target.is_file():
        shutil.copyfile(target, backup)
    pages = {Path(_page_file(p)).stem: p for p in book["pages"]}
    scene_ref: Path | None = None
    if stem in pages and pages[stem].get("scene_reference"):
        rel = str(pages[stem]["scene_reference"]).replace("\\", "/")
        if not rel.startswith("references/trailer/"):
            candidate = folder.parent / rel
            if candidate.is_file():
                scene_ref = candidate
    log(f"  {stem}: repainting...")
    try:
        if scene_ref is not None:
            try:
                paint(
                    binary,
                    prompt,
                    repaint_reference(book, folder, stem),
                    target,
                    scene_reference=scene_ref,
                )
            except TypeError:
                paint(binary, prompt, repaint_reference(book, folder, stem), target)
        else:
            paint(binary, prompt, repaint_reference(book, folder, stem), target)
    except IllustrateError:
        if backup.is_file():
            shutil.copyfile(backup, target)
            log(f"  {stem}: repaint failed; the old picture was put back")
        raise
    return target


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="illustrate", description=__doc__.splitlines()[0])
    parser.add_argument("--book", required=True, help="book slug")
    one = parser.add_mutually_exclusive_group()
    one.add_argument("--force", action="store_true", help="repaint existing images")
    one.add_argument("--page", type=int, help="repaint only this story page (keeps a .bak)")
    one.add_argument(
        "--cover",
        choices=("front", "print", "back"),
        help="repaint only this cover (print: the titled square print cover; keeps a .bak)",
    )
    parser.add_argument(
        "--cut", action="store_true", help="with --page: cut the page's layers after its plan"
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="with --page: remove AI artifacts with Codex, SAM and LaMa (keeps a .bak)",
    )
    parser.add_argument("--yes", action="store_true", help="with --cleanup: overwrite an old .bak")
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--books-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.cut and args.page is None:
        parser.error("--cut needs --page")
    if args.cleanup and args.cover:
        parser.error("--cleanup applies to story pages only")
    if args.cleanup and args.page is None:
        parser.error("--cleanup needs --page")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        folder = book_folder(args.book, args.root, args.books_dir)
        book = json.loads(folder.book_json.read_text(encoding="utf-8"))
        binary = codex_status()
        limits = load_limits(args.root / "config")
        settings = load_cover_settings(args.root / "config")
        style, art = None, None
        if folder.blueprint_path.is_file():
            bp = load_blueprint(folder.blueprint_path, load_context(args.root))
            style = style_text(bp)
            art = bp.art.model_dump() if hasattr(bp, "art") else None
        style_ref = brand_style_reference(args.root)
        paint_page = (
            functools.partial(paint_one, style_reference=style_ref)
            if style_ref is not None
            else paint_one
        )
        paint_cover = None
        if titled_covers(book):
            meta = book["metadata"]
            cover_kwargs = {"style_reference": style_ref} if style_ref is not None else {}
            paint_cover = functools.partial(
                paint_titled_cover,
                words=(meta.get("title", ""), meta.get("subtitle", "")),
                settings=settings,
                root=args.root,
                **cover_kwargs,
            )
        covers = {"art": art, "settings": settings}
        unplanned: list[str] = []

        def planner(page: dict) -> PlanOutcome:
            # Only a just-painted page gets here, so any old plan is stale: force (it keeps .bak).
            # A planning error fails only this page's plan; painting goes on (FR-13).
            try:
                outcome = plan_page(
                    folder, page, limits, binary=binary, book=book, root=args.root, force=True
                )
            except (AgentUnavailable, PlanError, OSError, KeyError, ValueError) as exc:
                outcome = PlanOutcome(int(page["page_number"]), "failed", str(exc))
            if outcome.status == "failed":
                unplanned.append(Path(_page_file(page)).stem)
            return outcome

        if args.cleanup:
            return _cleanup_main(args, book, folder, binary)
        if args.page is not None or args.cover:
            return _repaint_main(
                args, book, folder, binary, style, planner, covers, paint_cover, paint_page
            )
        art_sha = blueprint_sha256(folder.blueprint_path) if style else None
        # A new book can take several runs to finish. Record its direction before
        # the first image so interrupted runs retain provenance when resumed.
        # Existing artwork keeps its old mark until a full repaint succeeds.
        if art_sha and not any(folder.illustrations.glob("*.png")):
            record_use(folder, "art", art_sha)
        print(f"painting illustrations into {folder.illustrations}")
        painted = illustrate(
            book,
            folder.illustrations,
            binary,
            force=args.force,
            paint=paint_page,
            plan=planner,
            style=style,
            paint_cover=paint_cover,
            **covers,
        )
        if style and len(painted) == len(plan_images(book, style, **covers)):
            record_use(folder, "art", art_sha)
    except (
        LibraryError,
        AgentUnavailable,
        BlueprintError,
        CleanupError,
        CoverError,
        IllustrateError,
        ModelLoadError,
        ModelsMissing,
        OSError,
        KeyError,
        ValueError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"painted {len(painted)} image(s); run again to retry anything that failed")
    if unplanned:
        print(
            f"error: no motion plan for {', '.join(unplanned)} (pictures kept); "
            f"run `python -m video_pipeline.motion_plan --book {args.book}` to retry",
            file=sys.stderr,
        )
        return 1
    return 0


COVER_STEMS = {"front": "cover_front", "print": "cover_front_print", "back": "cover_back"}


def _cleanup_main(args, book, folder, binary) -> int:
    """Clean one story page's artifacts; errors propagate to `main` (exit 1)."""
    stem = page_stem(book, args.page)
    outcome = cleanup.cleanup_page(
        folder, book, args.page, root=args.root, binary=binary, yes=args.yes
    )
    if outcome.status == "cleaned":
        print(
            f"cleaned page {args.page}: {len(outcome.applied)} region(s) filled, "
            f"{len(outcome.skipped)} skipped (old picture kept as {stem}.png.bak)"
        )
        return 0
    if outcome.status == "nothing":
        print(f"nothing to clean on page {args.page}")
        return 0
    print(f"error: cleanup of page {args.page} failed: {outcome.reason}", file=sys.stderr)
    return 1


def _repaint_main(
    args, book, folder, binary, style, planner, covers, paint_cover, paint_page=paint_one
) -> int:
    """Repaint one picture; a page is then planned and (with --cut) cut. Errors propagate to
    `main`, which reports them and exits 1."""
    if args.cover:
        stem = COVER_STEMS[args.cover]
        if stem == "cover_front_print" and paint_cover is None:
            raise IllustrateError("this book has no print cover (it was made before titled covers)")
        paint = paint_cover if stem in TITLED_STEMS and paint_cover else paint_page
        repaint_one(book, folder.illustrations, binary, stem, paint=paint, style=style, **covers)
        print(f"repainted {stem} (old picture kept as {stem}.png.bak)")
        return 0
    stem = page_stem(book, args.page)
    page = next(p for p in book["pages"] if int(p["page_number"]) == args.page)
    repaint_one(book, folder.illustrations, binary, stem, paint=paint_page, style=style)
    print(f"repainted {stem} (old picture kept as {stem}.png.bak)")
    outcome = planner(page)
    reason = f" – {outcome.reason}" if outcome.reason else ""
    print(f"  {stem}: plan {outcome.status}{reason}")
    if outcome.status == "failed":
        print(
            f"error: no motion plan for {stem} (picture kept); run `python -m "
            f"video_pipeline.motion_plan --book {args.book} --page {args.page}` to retry",
            file=sys.stderr,
        )
        return 1
    if not args.cut:
        return 0
    from video_pipeline import depth_parallax

    print(f"estimating 2.5D depth map for page {args.page}")
    return depth_parallax.main(
        ["--book", args.book, "--page", str(args.page), "--root", str(args.root)]
    )


if __name__ == "__main__":
    raise SystemExit(main())

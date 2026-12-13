"""One folder per book: <books_dir>/<slug>/ (spec 005, configurable external library).

Pure path and configuration logic. Precedence when resolving the books directory:
1. Explicit `books_dir` argument / `--books-dir` CLI flag
2. Explicit `root` when `root != PROJECT_ROOT` (isolated test roots: `<root>/books`)
3. `KIDDO_BOOKS_DIR` environment variable (or `.env.local` / `.env`)
4. `~/.config/kiddo/settings.json` (`books_dir`, overridable via `KIDDO_CONFIG_DIR`)
5. Default sibling folder outside the repo: `<monorepo>-library/books`
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MONOREPO_ROOT = PROJECT_ROOT.parent.parent
BOOK_FILE = "book.json"
BOOKS_ENV_VAR = "KIDDO_BOOKS_DIR"
CONFIG_DIR_ENV_VAR = "KIDDO_CONFIG_DIR"
SETTINGS_FILE = "settings.json"
SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class LibraryError(ValueError):
    """A slug or book folder the library cannot use. The message names the problem."""


@dataclass(frozen=True)
class BooksResolution:
    """Resolved books folder plus the configuration layer that supplied it."""

    books_dir: Path
    source: str  # "cli" | "root" | "env" | "dotenv" | "settings" | "default"
    detail: str


def validate_slug(slug: str) -> str:
    if not SLUG_PATTERN.fullmatch(slug):
        raise LibraryError(
            f"invalid book slug {slug!r}: use lowercase letters, digits and single hyphens"
        )
    return slug


def settings_dir() -> Path:
    env = os.environ.get(CONFIG_DIR_ENV_VAR, "").strip()
    return Path(env).expanduser() if env else Path.home() / ".config" / "kiddo"


def settings_file() -> Path:
    return settings_dir() / SETTINGS_FILE


def read_settings(path: Path | None = None) -> dict:
    target = Path(path) if path is not None else settings_file()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_settings(updates: dict[str, object], path: Path | None = None) -> Path:
    """Merge `updates` into `settings.json` atomically (`None` or `""` removes a key)."""
    target = Path(path) if path is not None else settings_file()
    current = read_settings(target)
    for key, value in updates.items():
        if value is None or (isinstance(value, str) and not value.strip()):
            current.pop(key, None)
        else:
            current[key] = value
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = target.with_name(target.name + ".tmp")
    try:
        tmp.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    return target


def _dotenv_value(key: str, files: tuple[Path, ...]) -> tuple[str, Path] | None:
    for path in files:
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            name, sep, value = line.partition("=")
            if sep and name.strip() == key:
                cleaned = value.strip()
                if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
                    cleaned = cleaned[1:-1].strip()
                if cleaned:
                    return cleaned, path
    return None


def normalize_books_dir(path: str | Path) -> Path:
    """Expand `~` and accept either `<library>/books` or `<library>` when `<library>/books` exists."""
    candidate = Path(path).expanduser()
    nested = candidate / "books"
    if nested.is_dir() and not (nested / BOOK_FILE).is_file():
        return nested
    return candidate


def workspace_dir_for(books_dir: Path) -> Path:
    """Shared mutable workspace parent for `drafts/`, `build/` and `tmp/` alongside `books_dir`."""
    resolved = Path(books_dir)
    if resolved.name == "books" and resolved.parent != Path(resolved.anchor):
        return resolved.parent
    return resolved / ".studio"


def temp_dir_for(books_dir: Path) -> Path:
    """Workspace temp directory inside the books library (`<library>/tmp`), created on demand."""
    path = workspace_dir_for(books_dir) / "tmp"
    path.mkdir(parents=True, exist_ok=True)
    return path


def sound_library_dir_for(books_dir: Path) -> Path:
    """Shared reusable sound & music library alongside `books/` (`<library>/sound_library`)."""
    return workspace_dir_for(books_dir) / "sound_library"


def default_books_dir() -> Path:
    return MONOREPO_ROOT.parent / f"{MONOREPO_ROOT.name}-library" / "books"


def resolve_books_location(
    root: Path = PROJECT_ROOT,
    books_dir: Path | str | None = None,
    *,
    settings_path: Path | None = None,
) -> BooksResolution:
    if books_dir is not None and str(books_dir).strip():
        return BooksResolution(normalize_books_dir(books_dir), "cli", "--books-dir")
    root_path = Path(root)
    if root_path != PROJECT_ROOT:
        return BooksResolution(root_path / "books", "root", f"--root ({root_path})")
    env_val = os.environ.get(BOOKS_ENV_VAR, "").strip()
    if env_val:
        return BooksResolution(normalize_books_dir(env_val), "env", BOOKS_ENV_VAR)
    dotenv_candidates = (
        PROJECT_ROOT / ".env.local",
        PROJECT_ROOT / ".env",
        MONOREPO_ROOT / ".env.local",
        MONOREPO_ROOT / ".env",
    )
    found = _dotenv_value(BOOKS_ENV_VAR, dotenv_candidates)
    if found is not None:
        val, env_path = found
        return BooksResolution(normalize_books_dir(val), "dotenv", str(env_path))
    cfg_path = Path(settings_path) if settings_path is not None else settings_file()
    saved = str(read_settings(cfg_path).get("books_dir") or "").strip()
    if saved:
        return BooksResolution(normalize_books_dir(saved), "settings", str(cfg_path))
    return BooksResolution(default_books_dir(), "default", "default sibling folder")


def resolve_books_dir(
    root: Path = PROJECT_ROOT,
    books_dir: Path | str | None = None,
    *,
    settings_path: Path | None = None,
) -> Path:
    return resolve_books_location(root=root, books_dir=books_dir, settings_path=settings_path).books_dir


@dataclass(frozen=True)
class BookFolder:
    """Every path a book uses, derived from its slug and the configured books directory."""

    slug: str
    root: Path = PROJECT_ROOT
    books_dir: Path | None = None

    @property
    def resolved_books_dir(self) -> Path:
        return resolve_books_dir(self.root, self.books_dir)

    @property
    def folder(self) -> Path:
        return self.resolved_books_dir / self.slug

    @property
    def book_json(self) -> Path:
        return self.folder / BOOK_FILE

    @property
    def illustrations(self) -> Path:
        return self.folder / "illustrations"

    @property
    def references(self) -> Path:
        return self.folder / "references"

    @property
    def nooks(self) -> Path:
        return self.folder / "nooks"

    @property
    def episode_dir(self) -> Path:
        return self.folder / "episode"

    @property
    def script_path(self) -> Path:
        return self.episode_dir / "episode_script.json"

    @property
    def reviewed_path(self) -> Path:
        return self.episode_dir / "reviewed.json"

    @property
    def sound_plan_path(self) -> Path:
        return self.episode_dir / "sound_plan.json"

    @property
    def blueprint_path(self) -> Path:
        return self.folder / "blueprint.json"

    @property
    def used_path(self) -> Path:
        return self.folder / "blueprint_used.json"

    @property
    def build_dir(self) -> Path:
        return self.folder / "build"

    @property
    def temp_dir(self) -> Path:
        return temp_dir_for(self.resolved_books_dir)

    @property
    def sound_library_dir(self) -> Path:
        return sound_library_dir_for(self.resolved_books_dir)


def book_folder(
    slug: str, root: Path = PROJECT_ROOT, books_dir: Path | None = None
) -> BookFolder:
    validate_slug(slug)
    explicit = Path(books_dir) if books_dir is not None else None
    folder = BookFolder(slug, Path(root), explicit)
    if not folder.book_json.is_file():
        raise LibraryError(f"book {slug!r} has no {BOOK_FILE} at {folder.book_json}")
    return folder


def list_book_slugs(
    root: Path = PROJECT_ROOT, books_dir: Path | None = None
) -> tuple[list[str], list[tuple[str, str]]]:
    """Return (usable slugs, problems). A problem is (folder name, reason)."""
    target_dir = resolve_books_dir(root, books_dir)
    slugs: list[str] = []
    problems: list[tuple[str, str]] = []
    if not target_dir.is_dir():
        return slugs, problems
    for entry in sorted(target_dir.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        try:
            validate_slug(entry.name)
        except LibraryError as exc:
            problems.append((entry.name, str(exc)))
            continue
        if not (entry / BOOK_FILE).is_file():
            problems.append((entry.name, f"book {entry.name!r} has no {BOOK_FILE}"))
            continue
        slugs.append(entry.name)
    return slugs, problems


def file_stem(title: str) -> str:
    """`The Snail Mail Express` → `The_Snail_Mail_Express`, for output filenames."""
    return re.sub(r"[^A-Za-z0-9]+", "_", title).strip("_")

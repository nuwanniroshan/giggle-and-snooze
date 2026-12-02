"""Tests for configurable external books library resolution and Studio Settings UI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from tests.helpers import MINI_BOOK
from video_pipeline.drafts import DraftStore
from video_pipeline.library import (
    BOOKS_ENV_VAR,
    CONFIG_DIR_ENV_VAR,
    PROJECT_ROOT,
    BookFolder,
    default_books_dir,
    list_book_slugs,
    read_settings,
    resolve_books_location,
    save_settings,
)
from video_pipeline.studio import app as sa
from video_pipeline.studio import books as sb
from video_pipeline.studio import jobs as sj


def _seed_book(books_dir: Path, slug: str, title: str) -> Path:
    folder = books_dir / slug
    folder.mkdir(parents=True, exist_ok=True)
    data = json.loads(MINI_BOOK.read_text(encoding="utf-8"))
    data["metadata"]["title"] = title
    (folder / "book.json").write_text(json.dumps(data), encoding="utf-8")
    return folder


def test_books_dir_precedence_layers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_dir = tmp_path / "kiddo_cfg"
    monkeypatch.setenv(CONFIG_DIR_ENV_VAR, str(cfg_dir))
    monkeypatch.delenv(BOOKS_ENV_VAR, raising=False)

    # 1. Default sibling folder when nothing is configured
    res_default = resolve_books_location(PROJECT_ROOT)
    assert res_default.source == "default"
    assert res_default.books_dir == default_books_dir()
    assert PROJECT_ROOT not in res_default.books_dir.parents

    # 2. Saved settings.json overrides default
    saved_dir = tmp_path / "saved-lib" / "books"
    save_settings({"books_dir": str(saved_dir)})
    res_saved = resolve_books_location(PROJECT_ROOT)
    assert res_saved.source == "settings"
    assert res_saved.books_dir == saved_dir

    # 3. KIDDO_BOOKS_DIR env overrides settings.json
    env_dir = tmp_path / "env-lib" / "books"
    monkeypatch.setenv(BOOKS_ENV_VAR, str(env_dir))
    res_env = resolve_books_location(PROJECT_ROOT)
    assert res_env.source == "env"
    assert res_env.books_dir == env_dir

    # 4. Explicit CLI --books-dir overrides KIDDO_BOOKS_DIR and settings.json
    cli_dir = tmp_path / "cli-lib" / "books"
    res_cli = resolve_books_location(PROJECT_ROOT, cli_dir)
    assert res_cli.source == "cli"
    assert res_cli.books_dir == cli_dir


def test_library_parent_folder_with_books_subdir_normalizes_cleanly(tmp_path: Path) -> None:
    library_root = tmp_path / "my-library"
    (library_root / "books").mkdir(parents=True)
    _seed_book(library_root / "books", "moon-story", "Moon Story")

    res = resolve_books_location(PROJECT_ROOT, library_root)
    assert res.books_dir == library_root / "books"

    slugs, problems = list_book_slugs(PROJECT_ROOT, library_root)
    assert slugs == ["moon-story"]
    assert problems == []


def test_external_library_places_drafts_and_studio_build_alongside_books(tmp_path: Path) -> None:
    ext_lib = tmp_path / "ext-library"
    ext_books = ext_lib / "books"
    _seed_book(ext_books, "star-train", "Star Train")

    paths = sb.StudioPaths(PROJECT_ROOT, ext_books)
    store = DraftStore(PROJECT_ROOT, ext_books)

    assert paths.books_dir == ext_books
    assert paths.build_dir == ext_lib / "build"
    assert paths.studio_dir == ext_lib / "build" / "studio"
    assert paths.config_dir == PROJECT_ROOT / "config"
    assert store.drafts_dir == ext_lib / "drafts"

    book = sb.get_book(paths, "star-train")
    assert book is not None and book.title == "Star Train"
    assert BookFolder("star-train", PROJECT_ROOT, ext_books).book_json == ext_books / "star-train" / "book.json"

    cmd = sj.stage_command("script", book, paths)
    assert "--books-dir" in cmd
    idx = cmd.index("--books-dir")
    assert Path(cmd[idx + 1]) == ext_books


def test_studio_settings_ui_saves_and_switches_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    lib_one = tmp_path / "lib-one" / "books"
    lib_two = tmp_path / "lib-two" / "books"
    _seed_book(lib_one, "book-one", "Book One")
    _seed_book(lib_two, "book-two", "Book Two")

    monkeypatch.setenv(CONFIG_DIR_ENV_VAR, str(cfg_dir))
    monkeypatch.delenv(BOOKS_ENV_VAR, raising=False)
    save_settings({"books_dir": str(lib_one)})

    app = sa.create_app(sb.StudioPaths(PROJECT_ROOT))
    client = TestClient(app, base_url="http://127.0.0.1:8765", follow_redirects=False)
    headers = {"Origin": "http://127.0.0.1:8765"}
    try:
        home1 = client.get("/")
        assert home1.status_code == 200
        assert "Book One" in home1.text

        settings_page = client.get("/settings")
        assert settings_page.status_code == 200
        assert str(lib_one) in settings_page.text

        # Relative path is rejected
        bad = client.post(
            "/settings/books-dir", data={"books_dir": "relative/path"}, headers=headers
        )
        assert bad.status_code == 422
        assert "absolute" in bad.text.lower()

        # Valid new path saves to settings.json and reloads Studio live
        resp = client.post(
            "/settings/books-dir",
            data={"books_dir": str(lib_two)},
            headers=headers,
        )
        assert resp.status_code == 303
        assert read_settings()["books_dir"] == str(lib_two)

        home2 = client.get("/")
        assert "Book Two" in home2.text
        assert "Book One" not in home2.text
    finally:
        app.state.studio.runner.close()

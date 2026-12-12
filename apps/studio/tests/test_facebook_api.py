"""Spec 031: Meta OAuth, Page picker, Graph API publisher, and Facebook CLI."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from PIL import Image

from tests.helpers import load_json, make_root
from video_pipeline import facebook, youtube
from video_pipeline import facebook_api as api
from video_pipeline.facebook import FacebookPaths, load_settings
from video_pipeline.youtube import YouTubePaths

APP_JSON = {"app_id": "1234567890", "app_secret": "SUPER-SECRET-APP-KEY"}
SECRET_PAGE_TOKEN = "SECRET-PAGE-ACCESS-TOKEN-999"
PAGE_ONE = api.PageChoice(id="PG1", name="Giggle & Snooze Stories", access_token=SECRET_PAGE_TOKEN)
PAGE_TWO = api.PageChoice(id="PG2", name="Snooze Nursery Rhymes", access_token="SECRET-PAGE-2")
DEFAULT_PAGE = api.FacebookPage("PG1", "Giggle & Snooze Stories", "")


class FakeOAuth:
    def __init__(self, choices: list[api.PageChoice] | Exception):
        self.choices = choices

    def exchange_code(self, app, redirect_uri: str, code: str, graph_version: str):
        if isinstance(self.choices, Exception):
            raise self.choices
        return list(self.choices)


class FakeFacebookClient:
    def __init__(
        self,
        *,
        page: api.FacebookPage | None = DEFAULT_PAGE,
        fail_uploads: int = 0,
        error: Exception | None = None,
        exists: bool = True,
    ):
        self._page = page
        self.fail_uploads = fail_uploads
        self.error = error
        self.exists = exists
        self.uploaded_files: list[str] = []
        self.posts: list[tuple[str, list[str]]] = []

    def page(self):
        if self.error:
            raise self.error
        return self._page

    def upload_photo(self, path: Path) -> str:
        if self.error:
            raise self.error
        if self.fail_uploads > 0:
            self.fail_uploads -= 1
            raise ConnectionError("network blip")
        self.uploaded_files.append(path.name)
        return f"PHOTO_{len(self.uploaded_files)}"

    def create_feed_post(self, message: str, photo_ids: list[str]) -> str:
        if self.error:
            raise self.error
        self.posts.append((message, list(photo_ids)))
        return "PG1_POST777"

    def post_exists(self, post_id: str) -> bool:
        return self.exists


@pytest.fixture
def fb_dir(tmp_path, monkeypatch):
    folder = tmp_path / "fb_secrets"
    monkeypatch.setenv("KIDDO_FACEBOOK_DIR", str(folder))
    return folder


@pytest.fixture
def settings(tmp_path):
    folder = make_root(tmp_path)
    return load_settings(folder.root / "config")


def write_client(fb_dir: Path, payload: dict = APP_JSON) -> None:
    fb_dir.mkdir(parents=True, exist_ok=True)
    (fb_dir / api.CLIENT_FILE).write_text(json.dumps(payload), encoding="utf-8")


# --- OAuth & Page picker --------------------------------------------------------------------


def test_client_status_validates_app_id_and_secret(fb_dir):
    ok, why = api.client_status(fb_dir)
    assert not ok and str(fb_dir / api.CLIENT_FILE) in why

    write_client(fb_dir, {"app_id": "123"})
    ok, why = api.client_status(fb_dir)
    assert not ok and "app_secret" in why

    write_client(fb_dir)
    assert api.client_status(fb_dir) == (True, "")


def test_consent_url_and_refusals_store_nothing(fb_dir, settings):
    write_client(fb_dir)
    pending = api.begin_consent(
        fb_dir, "http://127.0.0.1:8765/facebook/callback", settings.scopes, settings, now=100.0
    )
    parsed = urlparse(pending.auth_url)
    qs = parse_qs(parsed.query)
    assert parsed.netloc == "www.facebook.com"
    assert qs["client_id"] == ["1234567890"]
    assert qs["state"] == [pending.state]
    assert "pages_manage_posts" in qs["scope"][0]

    # Wrong state
    with pytest.raises(api.ConnectError, match="did not match"):
        api.finish_consent(
            fb_dir, pending, {"state": "wrong", "code": "c"}, 110.0, settings, FakeOAuth([PAGE_ONE])
        )
    # Denied
    with pytest.raises(api.ConnectError, match="access_denied"):
        api.finish_consent(
            fb_dir, pending, {"error": "access_denied"}, 110.0, settings, FakeOAuth([PAGE_ONE])
        )
    # Timed out
    with pytest.raises(api.ConnectError, match="5 minutes"):
        api.finish_consent(
            fb_dir,
            pending,
            {"state": pending.state, "code": "c"},
            500.0,
            settings,
            FakeOAuth([PAGE_ONE]),
        )
    # Account with 0 Pages
    with pytest.raises(api.ConnectError, match="manages no Pages"):
        api.finish_consent(
            fb_dir, pending, {"state": pending.state, "code": "c"}, 110.0, settings, FakeOAuth([])
        )

    assert not (fb_dir / api.TOKEN_FILE).exists()
    assert not (fb_dir / api.PAGE_FILE).exists()


def test_single_page_connects_immediately_and_multi_page_uses_picker(fb_dir, settings):
    write_client(fb_dir)
    pending = api.begin_consent(
        fb_dir, "http://127.0.0.1:8765/facebook/callback", settings.scopes, settings, now=100.0
    )
    # Multi-page returns PendingPages without writing files yet
    outcome = api.finish_consent(
        fb_dir,
        pending,
        {"state": pending.state, "code": "CODE1"},
        110.0,
        settings,
        FakeOAuth([PAGE_ONE, PAGE_TWO]),
    )
    assert isinstance(outcome, api.PendingPages)
    assert SECRET_PAGE_TOKEN not in repr(outcome)
    assert not (fb_dir / api.TOKEN_FILE).exists()

    with pytest.raises(api.ConnectError, match="listed Facebook Pages"):
        api.choose_pending_page(fb_dir, outcome, "UNKNOWN", 120.0, settings)

    saved = api.choose_pending_page(fb_dir, outcome, "PG2", 120.0, settings)
    assert saved.id == "PG2"
    assert api.connected_page(fb_dir).name == "Snooze Nursery Rhymes"

    # Single-page saves directly
    pending2 = api.begin_consent(
        fb_dir, "http://127.0.0.1:8765/facebook/callback", settings.scopes, settings, now=200.0
    )
    direct = api.finish_consent(
        fb_dir,
        pending2,
        {"state": pending2.state, "code": "CODE2"},
        205.0,
        settings,
        FakeOAuth([PAGE_ONE]),
    )
    assert isinstance(direct, api.FacebookPage)
    assert direct.id == "PG1"
    assert api.load_credentials(fb_dir).access_token == SECRET_PAGE_TOKEN


def test_disconnect_revokes_and_removes_tokens_keeping_client(fb_dir, settings):
    write_client(fb_dir)
    api._save_page_connection(fb_dir, PAGE_ONE, 100.0)
    revoked: list[str] = []
    api.disconnect(fb_dir, revoke=revoked.append)
    assert revoked == [SECRET_PAGE_TOKEN]
    assert not (fb_dir / api.TOKEN_FILE).exists()
    assert not (fb_dir / api.PAGE_FILE).exists()
    assert (fb_dir / api.CLIENT_FILE).exists()


def test_verify_connection_flags_oauth_190_as_reconnect_needed(fb_dir, settings):
    write_client(fb_dir)
    api._save_page_connection(fb_dir, PAGE_ONE, 100.0)
    err = api.GraphAPIError(status=400, message="Invalid OAuth access token.", code=190)
    with pytest.raises(api.ReconnectNeeded):
        api.verify_connection(
            fb_dir, settings, client_factory=lambda creds, cfg: FakeFacebookClient(error=err)
        )


# --- multi-photo publishing & CLI -----------------------------------------------------------


def test_publish_photos_post_retries_and_reports_progress(tmp_path, settings):
    pics = []
    for name in ("00_cover.jpg", "page_01.jpg"):
        p = tmp_path / name
        p.write_bytes(b"jpeg-bytes")
        pics.append(p)

    client = FakeFacebookClient(fail_uploads=2)
    progress: list[int] = []
    sleeps: list[float] = []
    post_id, photo_ids = api.publish_photos_post(
        client, pics, "Hello world!", settings, on_progress=progress.append, sleep=sleeps.append
    )
    assert post_id == "PG1_POST777"
    assert photo_ids == ["PHOTO_1", "PHOTO_2"]
    assert sleeps == [1, 2]
    assert progress[0] == 0 and progress[-1] == 100
    assert client.posts == [("Hello world!", ["PHOTO_1", "PHOTO_2"])]


def test_rate_limit_translated_cleanly(tmp_path, settings):
    p = tmp_path / "00_cover.jpg"
    p.write_bytes(b"jpeg")
    err = api.GraphAPIError(status=400, message="Application request limit reached", code=4)
    client = FakeFacebookClient(error=err)
    with pytest.raises(api.RateLimitExceeded):
        api.publish_photos_post(client, [p], "msg", settings, on_progress=lambda _: None)


def _prepare_publishable_book(folder):
    book = load_json(folder.book_json)
    folder.illustrations.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (600, 600), (30, 60, 120)).save(folder.illustrations / "cover_front.png")
    for page in book["pages"]:
        num = page["page_number"]
        name = page.get("illustration_file") or f"page_{num:02d}.png"
        Image.new("RGB", (800, 600), (50, 90, 140)).save(folder.illustrations / name)
    title = book["metadata"]["title"]
    facebook.write_text(
        FacebookPaths(folder),
        {
            "message": f"Enjoy {title} before bedtime!",
            "hashtags": ["bedtimestories", "readaloud"],
            "pages": [1, 2],
            "written_by": "producer",
        },
        keep_backup=False,
    )


def test_cli_publish_gates_confirmation_and_check(tmp_path, fb_dir, monkeypatch, capsys):
    folder = make_root(tmp_path)
    _prepare_publishable_book(folder)
    base_argv = ["publish", "--book", folder.slug, "--root", str(folder.root), "--yes"]

    # 1. Refused without Facebook Page connection
    assert facebook.main(base_argv) == 1
    assert "Connect a Facebook Page first" in capsys.readouterr().err

    write_client(fb_dir)
    api._save_page_connection(fb_dir, PAGE_ONE, 100.0)

    # 2. Refused without YouTube upload
    assert facebook.main(base_argv) == 1
    assert "Upload the episode to YouTube first" in capsys.readouterr().err

    youtube.append_upload(
        YouTubePaths(folder),
        {
            "video_id": "YT_VID_42",
            "url": "https://www.youtube.com/watch?v=YT_VID_42",
            "state": "uploaded",
        },
    )

    # 3. Publishes and records entry with YouTube redirect
    fake_client = FakeFacebookClient()
    monkeypatch.setattr(facebook, "_client_factory", lambda creds, cfg: fake_client)
    assert facebook.main(base_argv) == 0
    out = capsys.readouterr().out
    assert "uploaded 100%" in out
    assert "https://www.facebook.com/PG1/posts/POST777" in out
    assert "https://www.youtube.com/watch?v=YT_VID_42" in fake_client.posts[0][0]

    entry = facebook.last_post(FacebookPaths(folder))
    assert entry["youtube_video_id"] == "YT_VID_42"
    assert entry["pages"] == [1, 2]
    assert entry["photo_ids"] == ["PHOTO_1", "PHOTO_2", "PHOTO_3"]

    # 4. Second publish mentions the first post
    assert facebook.main(base_argv) == 0
    assert (
        "This creates a second post; the first is https://www.facebook.com/PG1/posts/POST777"
        in capsys.readouterr().out
    )

    # 5. Check marks not_found when deleted on Facebook
    fake_client.exists = False
    assert facebook.main(["check", "--book", folder.slug, "--root", str(folder.root)]) == 0
    assert "not found on Facebook" in capsys.readouterr().out
    assert facebook.last_post(FacebookPaths(folder))["state"] == "not_found"


def test_graph_facebook_uploads_unpublished_photos_and_creates_feed_post(tmp_path, monkeypatch):
    calls: list[tuple[str, str, dict[str, str] | None, bytes | None]] = []

    def fake_graph_request(method, url, *, headers=None, body=None, timeout=60):
        calls.append((method, url, headers, body))
        if url.endswith("/photos"):
            return {"id": f"PHOTO_{len(calls)}"}
        if url.endswith("/feed"):
            return {"id": "PG1_FEED99"}
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(api, "_graph_request", fake_graph_request)
    pic1 = tmp_path / "00_cover.jpg"
    pic2 = tmp_path / "page_01.jpg"
    pic1.write_bytes(b"jpg-1")
    pic2.write_bytes(b"jpg-2")

    client = api.GraphFacebook(api.PageCredentials(page_id="PG1", access_token="TOK"), "v21.0")
    pid1 = client.upload_photo(pic1)
    pid2 = client.upload_photo(pic2)
    post_id = client.create_feed_post("Story time!", [pid1, pid2])

    assert (pid1, pid2, post_id) == ("PHOTO_1", "PHOTO_2", "PG1_FEED99")
    assert len(calls) == 3
    # Photos are uploaded unpublished so they don't appear as standalone photo uploads
    for method, url, _headers, body in calls[:2]:
        assert method == "POST"
        assert url == "https://graph.facebook.com/v21.0/PG1/photos"
        assert b'name="published"\r\n\r\nfalse\r\n' in body
    # Feed post attaches the uploaded photos and publishes to the Page feed
    method, url, _headers, body = calls[2]
    assert method == "POST"
    assert url == "https://graph.facebook.com/v21.0/PG1/feed"
    payload = json.loads(body.decode("utf-8"))
    assert payload == {
        "message": "Story time!",
        "attached_media": [{"media_fbid": "PHOTO_1"}, {"media_fbid": "PHOTO_2"}],
        "published": True,
    }


def test_graph_api_app_block_error_message_and_str(fb_dir, settings):
    err = api.GraphAPIError(
        status=400,
        message="Cannot call API for app 123 on behalf of user 456",
        code=200,
    )
    assert str(err) == "Cannot call API for app 123 on behalf of user 456"

    translated = api._translate_graph_error(err)
    assert isinstance(translated, api.PublishError)
    assert "Meta for Developers" in str(translated)

    write_client(fb_dir)
    api._save_page_connection(fb_dir, PAGE_ONE, 100.0)
    with pytest.raises(facebook.FacebookError, match="Cannot call API for app 123"):
        api.verify_connection(
            fb_dir, settings, client_factory=lambda creds, cfg: FakeFacebookClient(error=err)
        )

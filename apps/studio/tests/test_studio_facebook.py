"""Spec 031: Studio Facebook settings page, Page picker, square card media, and book panel."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from PIL import Image

from tests.helpers import load_json, make_root
from tests.test_studio_app import PILOT_SLUG, Studio
from video_pipeline import facebook, youtube
from video_pipeline import facebook_api as fapi
from video_pipeline.facebook import FacebookPaths
from video_pipeline.library import BookFolder
from video_pipeline.studio import books as sb
from video_pipeline.studio import jobs as sj
from video_pipeline.youtube import YouTubePaths

APP_JSON = {"app_id": "987654321", "app_secret": "APP-SECRET-DO-NOT-SHOW"}
PAGE_TOKEN_1 = "PAGE-SECRET-TOKEN-ALPHA"
PAGE_TOKEN_2 = "PAGE-SECRET-TOKEN-BETA"
CHOICE_1 = fapi.PageChoice(id="FB100", name="Giggle & Snooze Official", access_token=PAGE_TOKEN_1)
CHOICE_2 = fapi.PageChoice(id="FB200", name="Snooze Bedtime Club", access_token=PAGE_TOKEN_2)


class FakeOAuth:
    def __init__(self, choices):
        self.choices = choices

    def exchange_code(self, app, redirect_uri, code, graph_version):
        if isinstance(self.choices, Exception):
            raise self.choices
        return list(self.choices)


class FakeFBClient:
    def __init__(self, exists: bool = True):
        self.exists = exists
        self.checked: list[str] = []

    def page(self):
        return fapi.FacebookPage("FB100", "Giggle & Snooze Official", "")

    def post_exists(self, post_id: str) -> bool:
        self.checked.append(post_id)
        return self.exists


@pytest.fixture
def fb_secrets(tmp_path, monkeypatch):
    folder = tmp_path / "fb"
    monkeypatch.setenv("KIDDO_FACEBOOK_DIR", str(folder))
    return folder


@pytest.fixture
def s(tmp_path, fb_secrets):
    make_root(tmp_path)
    studio = Studio(tmp_path)
    studio.studio = studio.app.state.studio
    studio.studio.facebook_revoke = lambda token: None
    studio.studio.facebook_verify_connection = lambda folder, settings, factory=None: None
    yield studio
    if studio.runner.current():
        studio.runner.stop()


def folder_of(s) -> BookFolder:
    return BookFolder(PILOT_SLUG, s.paths.root)


def with_client(fb_secrets: Path) -> None:
    fb_secrets.mkdir(parents=True, exist_ok=True)
    (fb_secrets / fapi.CLIENT_FILE).write_text(json.dumps(APP_JSON), encoding="utf-8")


def connect_page(fb_secrets: Path) -> None:
    with_client(fb_secrets)
    fapi._save_page_connection(fb_secrets, CHOICE_1, 1000.0)


def paint_pictures(s) -> None:
    folder = folder_of(s)
    book = load_json(folder.book_json)
    folder.illustrations.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (600, 600), (40, 90, 150)).save(folder.illustrations / "cover_front.png")
    for page in book["pages"]:
        num = page["page_number"]
        name = page.get("illustration_file") or f"page_{num:02d}.png"
        Image.new("RGB", (800, 600), (60, 100, 160)).save(folder.illustrations / name)


def with_youtube_upload(s, video_id: str = "YT_EPISODE_1") -> None:
    youtube.append_upload(
        YouTubePaths(folder_of(s)),
        {
            "video_id": video_id,
            "url": youtube.video_url(video_id),
            "channel_id": "UC1",
            "channel_title": "Giggle Channel",
            "uploaded_at": "2026-11-28T06:00:00+00:00",
            "final_key": "k1",
            "state": "uploaded",
        },
    )


def with_facebook_text(s) -> Path:
    folder = folder_of(s)
    title = load_json(folder.book_json)["metadata"]["title"]
    paths = FacebookPaths(folder)
    facebook.write_text(
        paths,
        {
            "message": f"Take a peek inside {title} and watch the full read-aloud with your kids!",
            "hashtags": ["bedtimestories", "kidsbooks"],
            "pages": [1, 2],
            "written_by": "codex",
            "written_at": "2026-11-28T06:05:00+00:00",
        },
        keep_backup=False,
    )
    return paths.text


# --- /facebook settings & Page picker -------------------------------------------------------


def test_settings_without_client_has_no_connect_and_nav_has_facebook(s):
    html = s.client.get("/facebook").text
    assert "Not set up" in html
    assert 'action="/facebook/connect"' not in html
    assert s.client.post("/facebook/connect").status_code == 409

    book_html = s.client.get(f"/books/{PILOT_SLUG}/facebook").text
    assert 'href="/facebook"' in book_html


def test_oauth_single_page_and_multi_page_picker_never_leak_tokens(s, fb_secrets):
    with_client(fb_secrets)
    assert 'action="/facebook/connect"' in s.client.get("/facebook").text

    # Start OAuth
    resp = s.client.post("/facebook/connect")
    assert resp.status_code == 303
    state = parse_qs(urlparse(resp.headers["location"]).query)["state"][0]

    # Wrong state refused
    bad = s.client.get("/facebook/callback", params={"state": "wrong", "code": "abc"})
    assert bad.status_code == 400
    assert not (fb_secrets / fapi.TOKEN_FILE).exists()

    # Multi-page flow -> redirects to /facebook?msg=choose_page with picker
    resp = s.client.post("/facebook/connect")
    state = parse_qs(urlparse(resp.headers["location"]).query)["state"][0]
    s.studio.facebook_oauth = FakeOAuth([CHOICE_1, CHOICE_2])
    cb = s.client.get("/facebook/callback", params={"state": state, "code": "AUTH_CODE"})
    assert cb.status_code == 303
    assert cb.headers["location"] == "/facebook?msg=choose_page"

    picker_html = s.client.get("/facebook?msg=choose_page").text
    assert 'id="facebook-picker"' in picker_html
    assert "Giggle &amp; Snooze Official" in picker_html
    assert "Snooze Bedtime Club" in picker_html
    assert PAGE_TOKEN_1 not in picker_html
    assert PAGE_TOKEN_2 not in picker_html
    assert APP_JSON["app_secret"] not in picker_html

    # Select second Page
    sel = s.client.post("/facebook/select", data={"page_id": "FB200"})
    assert sel.status_code == 303
    assert sel.headers["location"] == "/facebook?msg=connected"
    connected_html = s.client.get("/facebook").text
    assert "Snooze Bedtime Club" in connected_html
    assert "FB200" in connected_html
    assert PAGE_TOKEN_2 not in connected_html


def test_disconnect_needs_confirm_and_reconnect_needed_shown(s, fb_secrets):
    connect_page(fb_secrets)
    assert s.client.post("/facebook/disconnect", data={}).status_code == 409

    def expired(folder, settings, factory=None):
        raise fapi.ReconnectNeeded("Reconnect needed: Facebook no longer accepts this connection")

    s.studio.facebook_verify_connection = expired
    html = s.client.get("/facebook").text
    assert "Reconnect needed" in html
    assert 'action="/facebook/connect"' in html

    revoked: list[str] = []
    s.studio.facebook_revoke = revoked.append
    ok = s.client.post("/facebook/disconnect", data={"confirm": "1"})
    assert ok.status_code == 303
    assert revoked == [PAGE_TOKEN_1]
    assert "Not connected" in s.client.get("/facebook").text


# --- book page Facebook panel, edits, card previews, and publish ----------------------------


def test_stage_command_builds_facebook_subcommands(s):
    book = s.book()
    assert sj.stage_command(sb.FACEBOOK_TEXT_STAGE, book, s.paths, force=True)[-5:] == [
        "text",
        "--book",
        book.slug,
        "--root",
        str(s.paths.root),
    ] or "--force" in sj.stage_command(sb.FACEBOOK_TEXT_STAGE, book, s.paths, force=True)
    pub_cmd = sj.stage_command(sb.FACEBOOK_PUBLISH_STAGE, book, s.paths)
    assert "video_pipeline.facebook" in pub_cmd
    assert "publish" in pub_cmd
    assert "--yes" in pub_cmd


def test_write_rewrite_save_edits_and_card_preview_media(s, fb_secrets):
    paint_pictures(s)

    # Start facebook_text job
    resp = s.client.post(f"/books/{PILOT_SLUG}/run/facebook_text")
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/books/{PILOT_SLUG}/facebook"
    s.wait()
    assert s.commands.calls[-1] == (sb.FACEBOOK_TEXT_STAGE, PILOT_SLUG, False)

    # Once text exists, rewrite needs confirm=1
    with_facebook_text(s)
    assert s.client.post(f"/books/{PILOT_SLUG}/run/facebook_text").status_code == 409
    resp = s.client.post(f"/books/{PILOT_SLUG}/run/facebook_text", data={"confirm": "1"})
    assert resp.status_code == 303
    s.wait()
    assert s.commands.calls[-1] == (sb.FACEBOOK_TEXT_STAGE, PILOT_SLUG, True)

    # Invalid edit refused with 409 naming problem
    bad = s.client.post(
        f"/books/{PILOT_SLUG}/facebook/text",
        data={
            "message": "Missing book title and https://spam.com",
            "hashtags": "kids",
            "pages": ["1"],
        },
    )
    assert bad.status_code == 409
    assert "message:" in bad.text

    # Valid edit saves checkboxes and hashtags
    title = load_json(folder_of(s).book_json)["metadata"]["title"]
    good = s.client.post(
        f"/books/{PILOT_SLUG}/facebook/text",
        data={
            "message": f"Cozy bedtime pages from {title} for your little ones.",
            "hashtags": "#bedtime, kidsbooks",
            "pages": ["1", "3"],
        },
    )
    assert good.status_code == 303
    saved = facebook.read_text(FacebookPaths(folder_of(s)).text)
    assert saved["pages"] == [1, 3]
    assert saved["hashtags"] == ["bedtime", "kidsbooks"]
    assert saved["written_by"] == "producer"

    # Card preview media serves square JPEGs
    cover_resp = s.client.get(f"/media/{PILOT_SLUG}/facebook_card/cover.jpg")
    assert cover_resp.status_code == 200
    assert cover_resp.headers["content-type"] == "image/jpeg"
    page_resp = s.client.get(f"/media/{PILOT_SLUG}/facebook_card/page_01.jpg")
    assert page_resp.status_code == 200
    assert s.client.get(f"/media/{PILOT_SLUG}/facebook_card/page_99.jpg").status_code == 404


def test_publish_gates_confirm_status_older_cut_check_and_csrf(s, fb_secrets):
    # Gate 1: not connected
    panel = sb.facebook_panel(s.paths, s.book())
    assert panel["publish_disabled"] == "Connect a Page on the Facebook page first"

    # Gate 2: no YouTube upload
    connect_page(fb_secrets)
    panel = sb.facebook_panel(s.paths, s.book())
    assert panel["publish_disabled"] == "Upload the episode to YouTube first"

    # Gate 3: no Facebook text
    with_youtube_upload(s, "YT_V1")
    panel = sb.facebook_panel(s.paths, s.book())
    assert panel["publish_disabled"] == "Write Facebook text first"

    # Gate 4: missing pictures
    with_facebook_text(s)
    panel = sb.facebook_panel(s.paths, s.book())
    assert "paint the missing pictures first" in panel["publish_disabled"]

    # Ready!
    paint_pictures(s)
    panel = sb.facebook_panel(s.paths, s.book())
    assert panel["publish_disabled"] is None
    assert any("https://www.youtube.com/watch?v=YT_V1" in line for line in panel["summary"])

    # Cross-site POST refused
    csrf = s.client.post(
        f"/books/{PILOT_SLUG}/run/facebook_publish",
        data={"confirm": "1"},
        headers={"Origin": "https://evil.example"},
    )
    assert csrf.status_code == 403

    # Requires confirm=1
    assert s.client.post(f"/books/{PILOT_SLUG}/run/facebook_publish").status_code == 409
    ok = s.client.post(f"/books/{PILOT_SLUG}/run/facebook_publish", data={"confirm": "1"})
    assert ok.status_code == 303
    s.wait()
    assert s.commands.calls[-1] == (sb.FACEBOOK_PUBLISH_STAGE, PILOT_SLUG, False)

    # Record a post -> book page shows On Facebook + older cut when YouTube updates
    folder = folder_of(s)
    book_data = load_json(folder.book_json)
    facebook.append_post(
        FacebookPaths(folder),
        {
            "post_id": "FB100_555",
            "photo_ids": ["P1", "P2", "P3"],
            "url": "https://www.facebook.com/FB100/posts/555",
            "page_id": "FB100",
            "page_name": "Giggle & Snooze Official",
            "published_at": "2026-11-28T07:00:00+00:00",
            "youtube_video_id": "YT_V1",
            "youtube_url": "https://www.youtube.com/watch?v=YT_V1",
            "pages": [1, 2],
            "pictures_sha256": facebook.pictures_sha256(folder, book_data, [1, 2]),
            "text_sha256": "abc",
            "published": True,
            "warnings": [],
            "state": "published",
            "checked_at": None,
        },
    )
    html = s.client.get(f"/books/{PILOT_SLUG}/facebook").text
    assert "On Facebook" in html
    assert "https://www.facebook.com/FB100/posts/555" in html
    assert PAGE_TOKEN_1 not in html

    # Newer YouTube upload -> older cut warning on Facebook panel
    with_youtube_upload(s, "YT_V2")
    assert "Facebook has an older cut or YouTube link" in s.client.get(f"/books/{PILOT_SLUG}/facebook").text

    # Check on Facebook marks not_found when deleted
    fake_client = FakeFBClient(exists=False)
    s.studio.facebook_client_factory = lambda creds, cfg: fake_client
    chk = s.client.post(f"/books/{PILOT_SLUG}/facebook/check")
    assert chk.status_code == 303
    assert fake_client.checked == ["FB100_555"]
    assert "not found on Facebook" in s.client.get(f"/books/{PILOT_SLUG}/facebook").text


def test_studio_https_scheme_and_local_tls_cert(tmp_path, fb_secrets):
    from starlette.testclient import TestClient

    from video_pipeline.studio import app as studio_app

    cert_path, key_path = studio_app.ensure_local_tls_cert(tmp_path / "tls")
    assert cert_path.is_file()
    assert key_path.is_file()
    # Calling again reuses the existing pair without regenerating
    cert_bytes = cert_path.read_bytes()
    assert studio_app.ensure_local_tls_cert(tmp_path / "tls") == (cert_path, key_path)
    assert cert_path.read_bytes() == cert_bytes

    make_root(tmp_path)
    with_client(fb_secrets)
    paths = sb.StudioPaths(root=tmp_path)
    runner = sj.JobRunner(paths.studio_dir, cwd=tmp_path)
    try:
        app = studio_app.create_app(paths, runner=runner, port=7001, scheme="https")
        assert "https://127.0.0.1:7001" in app.state.studio.allowed_origins
        assert "https://localhost:7001" in app.state.studio.allowed_origins
        client = TestClient(app, base_url="https://127.0.0.1:7001")
        resp = client.post("/facebook/connect", follow_redirects=False)
        assert resp.status_code == 303
        qs = parse_qs(urlparse(resp.headers["location"]).query)
        assert qs["redirect_uri"] == ["https://127.0.0.1:7001/facebook/callback"]
    finally:
        runner.close()

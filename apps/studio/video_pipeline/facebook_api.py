"""The Facebook Page connection and Meta Graph API client (spec 031).

Secrets (`client_secret.json`, `token.json` and `page.json`) live outside the repository in
`secrets_dir()`, a 0700 folder whose token and page files are 0600. No exception raised here
carries an access token, app secret or authorization code.

OAuth flow:
1. `begin_consent` builds the Facebook Login dialog URL with a random `state`.
2. `finish_consent` validates `state` and timeout, exchanges the `code` for a user token,
   exchanges that for a long-lived user token, and reads `/me/accounts`.
3. When the account manages a single Page, `finish_consent` saves and returns that `FacebookPage`
   directly; when multiple Pages are returned, it returns `PendingPages` (held in memory only)
   so Studio or the CLI can let the producer pick which Page to connect via `choose_pending_page`.
"""

from __future__ import annotations

import json
import os
import secrets as py_secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Protocol

from video_pipeline.facebook import FacebookError, FacebookSettings

CLIENT_FILE = "client_secret.json"
TOKEN_FILE = "token.json"
PAGE_FILE = "page.json"
OAUTH_DIALOG_BASE = "https://www.facebook.com"
GRAPH_BASE = "https://graph.facebook.com"
RATE_LIMIT_MESSAGE = "Facebook rate limit reached; try again later"
_RATE_LIMIT_CODES = frozenset({4, 17, 32, 613, 368})
_AUTH_CODES = frozenset({102, 190})
_NOT_FOUND_CODES = frozenset({100, 803})
_NOT_FOUND_SUBCODES = frozenset({33})
_RETRY_STATUSES = frozenset({500, 502, 503, 504})
_TRANSPORT_ERRORS = (ConnectionError, TimeoutError, urllib.error.URLError, OSError)


class ConnectError(FacebookError):
    """Connecting the Facebook Page failed; nothing was stored."""


class ReconnectNeeded(FacebookError):
    """No usable stored Facebook Page connection."""


class RateLimitExceeded(FacebookError):
    def __init__(self) -> None:
        super().__init__(RATE_LIMIT_MESSAGE)


class PublishError(FacebookError):
    pass


@dataclass(frozen=True)
class AppClient:
    app_id: str
    app_secret: str = field(repr=False)


@dataclass(frozen=True)
class PageCredentials:
    page_id: str
    access_token: str = field(repr=False)


@dataclass(frozen=True)
class FacebookPage:
    id: str
    name: str
    connected_at: str


@dataclass(frozen=True)
class PageChoice:
    id: str
    name: str
    access_token: str = field(repr=False)


@dataclass(frozen=True)
class Pending:
    auth_url: str
    state: str
    redirect_uri: str
    started: float


@dataclass(frozen=True)
class PendingPages:
    choices: tuple[PageChoice, ...]
    started: float


class FacebookOAuth(Protocol):
    def exchange_code(
        self, app: AppClient, redirect_uri: str, code: str, graph_version: str
    ) -> list[PageChoice]: ...


class FacebookClient(Protocol):
    def page(self) -> FacebookPage | None: ...

    def upload_photo(self, path: Path) -> str: ...

    def create_feed_post(self, message: str, photo_ids: list[str]) -> str: ...

    def post_exists(self, post_id: str) -> bool: ...


@dataclass(frozen=True)
class GraphAPIError(Exception):
    status: int
    message: str
    code: int | None = None
    subcode: int | None = None

    def __str__(self) -> str:
        return self.message


# --- secrets folder -------------------------------------------------------------------------


def secrets_dir() -> Path:
    env = os.environ.get("KIDDO_FACEBOOK_DIR")
    return Path(env) if env else Path.home() / ".config" / "kiddo" / "facebook"


def _read_app_client(folder: Path) -> tuple[AppClient | None, str]:
    path = Path(folder) / CLIENT_FILE
    if not path.is_file():
        return None, f"no Meta App client: put your app_id and app_secret JSON at {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None, f"{path}: not readable as JSON"
    if not isinstance(data, dict):
        return None, f"{path}: must be a JSON object with app_id and app_secret"
    app_id = data.get("app_id")
    app_secret = data.get("app_secret")
    if not isinstance(app_id, str) or not app_id.strip():
        return None, f'{path}: missing non-empty string "app_id"'
    if not isinstance(app_secret, str) or not app_secret.strip():
        return None, f'{path}: missing non-empty string "app_secret"'
    return AppClient(app_id=app_id.strip(), app_secret=app_secret.strip()), ""


def client_status(folder: Path) -> tuple[bool, str]:
    client, reason = _read_app_client(folder)
    return client is not None, reason


def _private_dir(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder.chmod(0o700)


def _write_private(path: Path, text: str) -> None:
    """Write `text` atomically with mode 0600 from the first byte."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        tmp.chmod(0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _iso(now: float) -> str:
    return datetime.fromtimestamp(now, UTC).isoformat(timespec="seconds")


def _save_page_connection(folder: Path, choice: PageChoice, now: float) -> FacebookPage:
    connected_at = _iso(now)
    saved = FacebookPage(id=choice.id, name=choice.name, connected_at=connected_at)
    _private_dir(folder)
    token_payload = {"page_id": choice.id, "access_token": choice.access_token}
    _write_private(folder / TOKEN_FILE, json.dumps(token_payload, indent=2) + "\n")
    page_payload = {"id": saved.id, "name": saved.name, "connected_at": saved.connected_at}
    _write_private(
        folder / PAGE_FILE, json.dumps(page_payload, indent=2, ensure_ascii=False) + "\n"
    )
    return saved


# --- HTTP helpers for Meta Graph API --------------------------------------------------------


def _parse_graph_error(status: int, raw: bytes) -> GraphAPIError:
    message = f"HTTP {status}"
    code: int | None = None
    subcode: int | None = None
    try:
        payload = json.loads(raw.decode("utf-8"))
        err = payload.get("error") or {}
        if isinstance(err, dict):
            if isinstance(err.get("message"), str) and err["message"].strip():
                message = err["message"].strip()
            if isinstance(err.get("code"), int):
                code = err["code"]
            if isinstance(err.get("error_subcode"), int):
                subcode = err["error_subcode"]
    except (ValueError, UnicodeDecodeError, AttributeError):
        pass
    return GraphAPIError(status=status, message=message, code=code, subcode=subcode)


def _graph_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: int = 60,
) -> dict[str, Any]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read() if hasattr(exc, "read") else b""
        raise _parse_graph_error(exc.code, raw) from None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise GraphAPIError(status=200, message="invalid JSON from Facebook") from None
    if not isinstance(data, dict):
        raise GraphAPIError(status=200, message="unexpected reply from Facebook")
    return data


def _multipart_photo(jpeg_bytes: bytes, filename: str, fields: dict[str, str]) -> tuple[bytes, str]:
    boundary = f"kiddo-{py_secrets.token_hex(16)}"
    chunks: list[bytes] = []
    for name, val in fields.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(f"{val}\r\n".encode())
    chunks.append(f"--{boundary}\r\n".encode())
    chunks.append(
        f'Content-Disposition: form-data; name="source"; filename="{filename}"\r\n'.encode()
    )
    chunks.append(b"Content-Type: image/jpeg\r\n\r\n")
    chunks.append(jpeg_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class GraphOAuth:
    """Real Meta OAuth code exchange + Page list fetch."""

    def exchange_code(
        self, app: AppClient, redirect_uri: str, code: str, graph_version: str
    ) -> list[PageChoice]:
        # 1. Exchange code for user access token
        token_qs = urllib.parse.urlencode(
            {
                "client_id": app.app_id,
                "client_secret": app.app_secret,
                "redirect_uri": redirect_uri,
                "code": code,
            }
        )
        short_reply = _graph_request(
            "GET", f"{GRAPH_BASE}/{graph_version}/oauth/access_token?{token_qs}"
        )
        user_token = short_reply.get("access_token")
        if not isinstance(user_token, str) or not user_token:
            raise ConnectError("Not connected: Facebook returned no user access token")

        # 2. Exchange for long-lived user token (yields non-expiring Page tokens)
        long_qs = urllib.parse.urlencode(
            {
                "grant_type": "fb_exchange_token",
                "client_id": app.app_id,
                "client_secret": app.app_secret,
                "fb_exchange_token": user_token,
            }
        )
        try:
            long_reply = _graph_request(
                "GET", f"{GRAPH_BASE}/{graph_version}/oauth/access_token?{long_qs}"
            )
            if isinstance(long_reply.get("access_token"), str) and long_reply["access_token"]:
                user_token = long_reply["access_token"]
        except GraphAPIError:
            pass  # keep short-lived token if exchange is not enabled for this app type

        # 3. Fetch managed Pages (handle pagination up to 100 pages)
        accounts_qs = urllib.parse.urlencode({"fields": "id,name,access_token", "limit": "100"})
        reply = _graph_request(
            "GET",
            f"{GRAPH_BASE}/{graph_version}/me/accounts?{accounts_qs}",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        choices: list[PageChoice] = []
        for item in reply.get("data") or []:
            if (
                isinstance(item, dict)
                and isinstance(item.get("id"), str)
                and isinstance(item.get("name"), str)
                and isinstance(item.get("access_token"), str)
                and item["access_token"]
            ):
                choices.append(
                    PageChoice(
                        id=item["id"],
                        name=item["name"],
                        access_token=item["access_token"],
                    )
                )
        return choices


def _default_oauth() -> FacebookOAuth:
    return GraphOAuth()


# --- consent & page picker ------------------------------------------------------------------


def begin_consent(
    folder: Path,
    redirect_uri: str,
    scopes: tuple[str, ...] | list[str],
    settings: FacebookSettings,
    now: float,
) -> Pending:
    app, why = _read_app_client(folder)
    if app is None:
        raise ConnectError(why)
    state = py_secrets.token_urlsafe(24)
    params = urllib.parse.urlencode(
        {
            "client_id": app.app_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "response_type": "code",
            "scope": ",".join(scopes),
        }
    )
    auth_url = f"{OAUTH_DIALOG_BASE}/{settings.graph_version}/dialog/oauth?{params}"
    return Pending(auth_url=auth_url, state=state, redirect_uri=redirect_uri, started=now)


def finish_consent(
    folder: Path,
    pending: Pending,
    query: dict[str, str],
    now: float,
    settings: FacebookSettings,
    oauth: FacebookOAuth | None = None,
) -> FacebookPage | PendingPages:
    folder = Path(folder)
    app, why = _read_app_client(folder)
    if app is None:
        raise ConnectError(why)
    if query.get("error"):
        err = query["error"]
        safe = err if err.replace("_", "").isalnum() else "access_denied"
        raise ConnectError(f"Not connected: Facebook said {safe}")
    if not query.get("state") or query["state"] != pending.state:
        raise ConnectError("Not connected: the reply did not match this request")
    if now - pending.started > settings.consent_timeout_s:
        minutes = f"{settings.consent_timeout_s / 60:g}"
        raise ConnectError(f"Not connected: the consent took longer than {minutes} minutes")
    code = query.get("code")
    if not code:
        raise ConnectError("Not connected: Facebook sent no authorization code")
    try:
        choices = (oauth or _default_oauth()).exchange_code(
            app, pending.redirect_uri, code, settings.graph_version
        )
    except ConnectError:
        raise
    except GraphAPIError as exc:
        raise ConnectError(
            f"Not connected: Facebook did not accept the sign-in (HTTP {exc.status})"
        ) from None
    except _TRANSPORT_ERRORS:
        raise ConnectError("Not connected: could not reach Facebook") from None
    if not choices:
        raise ConnectError("This Facebook account manages no Pages")
    if len(choices) == 1:
        return _save_page_connection(folder, choices[0], now)
    return PendingPages(choices=tuple(choices), started=now)


def choose_pending_page(
    folder: Path,
    pending_pages: PendingPages,
    page_id: str,
    now: float,
    settings: FacebookSettings,
) -> FacebookPage:
    if now - pending_pages.started > settings.consent_timeout_s:
        minutes = f"{settings.consent_timeout_s / 60:g}"
        raise ConnectError(f"Not connected: the page selection expired after {minutes} minutes")
    hit = next((c for c in pending_pages.choices if c.id == page_id), None)
    if hit is None:
        raise ConnectError("Not connected: choose one of the listed Facebook Pages")
    return _save_page_connection(Path(folder), hit, now)


def connect_cli(
    folder: Path,
    settings: FacebookSettings,
    *,
    page_id: str | None = None,
    choose: Callable[[tuple[PageChoice, ...]], str] | None = None,
    oauth: FacebookOAuth | None = None,
    open_browser: Callable[[str], Any] = webbrowser.open,
) -> FacebookPage:
    folder = Path(folder)
    ok, why = client_status(folder)
    if not ok:
        raise ConnectError(why)

    captured: dict[str, str] = {}

    class _CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            for k in ("state", "code", "error"):
                if k in qs and qs[k]:
                    captured[k] = qs[k][0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Facebook response received. You may close this tab.\n")

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    server.timeout = settings.consent_timeout_s
    try:
        port = server.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}/facebook/callback"
        pending = begin_consent(folder, redirect_uri, settings.scopes, settings, time.time())
        open_browser(pending.auth_url)
        server.handle_request()
    finally:
        server.server_close()

    if not captured:
        raise ConnectError("Not connected: the consent did not complete in time")
    outcome = finish_consent(folder, pending, captured, time.time(), settings, oauth=oauth)
    if isinstance(outcome, FacebookPage):
        return outcome

    chosen_id = page_id
    if not chosen_id:
        if choose is not None:
            chosen_id = choose(outcome.choices)
        else:
            print("Available Facebook Pages:")
            for idx, item in enumerate(outcome.choices, start=1):
                print(f"  {idx}. {item.name} ({item.id})")
            raw = input(f"Select Page [1-{len(outcome.choices)}]: ").strip()
            try:
                chosen_id = outcome.choices[int(raw) - 1].id
            except (ValueError, IndexError):
                raise ConnectError("Not connected: invalid Page selection") from None
    return choose_pending_page(folder, outcome, chosen_id, time.time(), settings)


# --- stored connection ----------------------------------------------------------------------


def load_credentials(folder: Path) -> PageCredentials:
    path = Path(folder) / TOKEN_FILE
    if not path.is_file():
        raise ReconnectNeeded("Connect a Facebook Page first")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        page_id = data["page_id"]
        token = data["access_token"]
        if not (isinstance(page_id, str) and page_id and isinstance(token, str) and token):
            raise ValueError("empty fields")
    except (OSError, ValueError, KeyError, TypeError):
        raise ReconnectNeeded("Reconnect needed: the stored connection is unreadable") from None
    return PageCredentials(page_id=page_id, access_token=token)


def verify_connection(
    folder: Path,
    settings: FacebookSettings,
    client_factory: Callable[[PageCredentials, FacebookSettings], FacebookClient] | None = None,
) -> FacebookPage:
    creds = load_credentials(folder)
    client = (client_factory or (lambda c, s: GraphFacebook(c, s.graph_version)))(creds, settings)
    try:
        page = client.page()
    except GraphAPIError as exc:
        if exc.status in (400, 401, 403) and (exc.code in _AUTH_CODES or exc.status == 401):
            raise ReconnectNeeded(
                "Reconnect needed: Facebook no longer accepts this connection"
            ) from None
        raise FacebookError(
            f"Could not verify the Facebook Page (HTTP {exc.status}: {exc.message})"
        ) from None
    except _TRANSPORT_ERRORS:
        raise FacebookError("Could not reach Facebook to check the connection") from None
    if page is None:
        raise ReconnectNeeded("Reconnect needed: Facebook Page is no longer accessible")
    return page


def connected_page(folder: Path) -> FacebookPage | None:
    folder = Path(folder)
    if not (folder / TOKEN_FILE).is_file():
        return None
    try:
        data = json.loads((folder / PAGE_FILE).read_text(encoding="utf-8"))
        return FacebookPage(id=data["id"], name=data["name"], connected_at=data["connected_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _default_revoke(token: str, graph_version: str) -> None:
    _graph_request(
        "DELETE",
        f"{GRAPH_BASE}/{graph_version}/me/permissions",
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )


def disconnect(
    folder: Path,
    revoke: Callable[[str], None] | None = None,
    *,
    graph_version: str = "v21.0",
) -> None:
    """Revoke the stored token with Meta (best effort), then delete `token.json` and `page.json`."""
    folder = Path(folder)
    token_path = folder / TOKEN_FILE
    try:
        data = json.loads(token_path.read_text(encoding="utf-8"))
        token = data.get("access_token")
        if isinstance(token, str) and token:
            if revoke is not None:
                revoke(token)
            else:
                _default_revoke(token, graph_version)
    except Exception:  # noqa: S110 - best effort; local files are deleted regardless
        pass
    token_path.unlink(missing_ok=True)
    (folder / PAGE_FILE).unlink(missing_ok=True)


# --- Meta Graph API client & multi-photo publisher ------------------------------------------


class GraphFacebook:
    """Real Meta Graph API Page client behind `FacebookClient`."""

    def __init__(self, credentials: PageCredentials, graph_version: str = "v21.0") -> None:
        self._creds = credentials
        self._version = graph_version

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        base = {"Authorization": f"Bearer {self._creds.access_token}"}
        return {**base, **extra} if extra else base

    def page(self) -> FacebookPage | None:
        qs = urllib.parse.urlencode({"fields": "id,name"})
        reply = _graph_request(
            "GET",
            f"{GRAPH_BASE}/{self._version}/{self._creds.page_id}?{qs}",
            headers=self._auth_headers(),
        )
        page_id, name = reply.get("id"), reply.get("name")
        if not isinstance(page_id, str) or not isinstance(name, str):
            return None
        return FacebookPage(id=page_id, name=name, connected_at="")

    def upload_photo(self, path: Path) -> str:
        body, content_type = _multipart_photo(
            Path(path).read_bytes(),
            Path(path).name,
            {"published": "false"},
        )
        reply = _graph_request(
            "POST",
            f"{GRAPH_BASE}/{self._version}/{self._creds.page_id}/photos",
            headers=self._auth_headers({"Content-Type": content_type}),
            body=body,
            timeout=120,
        )
        photo_id = reply.get("id")
        if not isinstance(photo_id, str) or not photo_id:
            raise GraphAPIError(status=200, message="Facebook returned no photo id")
        return photo_id

    def create_feed_post(self, message: str, photo_ids: list[str]) -> str:
        payload = {
            "message": message,
            "attached_media": [{"media_fbid": pid} for pid in photo_ids],
            "published": True,
        }
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        reply = _graph_request(
            "POST",
            f"{GRAPH_BASE}/{self._version}/{self._creds.page_id}/feed",
            headers=self._auth_headers({"Content-Type": "application/json; charset=utf-8"}),
            body=raw,
            timeout=60,
        )
        post_id = reply.get("id")
        if not isinstance(post_id, str) or not post_id:
            raise GraphAPIError(status=200, message="Facebook returned no post id")
        return post_id

    def post_exists(self, post_id: str) -> bool:
        qs = urllib.parse.urlencode({"fields": "id"})
        try:
            reply = _graph_request(
                "GET",
                f"{GRAPH_BASE}/{self._version}/{post_id}?{qs}",
                headers=self._auth_headers(),
            )
        except GraphAPIError as exc:
            if (
                exc.status == 404
                or exc.code in _NOT_FOUND_CODES
                or exc.subcode in _NOT_FOUND_SUBCODES
            ):
                return False
            if exc.code in _AUTH_CODES or exc.status == 401:
                raise ReconnectNeeded(
                    "Reconnect needed: Facebook no longer accepts this connection"
                ) from None
            raise PublishError(f"Facebook check failed: {exc.message}") from None
        return bool(reply.get("id"))


def _translate_graph_error(exc: GraphAPIError) -> FacebookError:
    if exc.code in _AUTH_CODES or exc.status == 401:
        return ReconnectNeeded("Reconnect needed: Facebook no longer accepts this connection")
    if exc.code in _RATE_LIMIT_CODES or exc.status == 429:
        return RateLimitExceeded()
    msg_lower = exc.message.lower()
    if exc.code == 200 and (
        exc.subcode == 5258005
        or "cannot call api for app" in msg_lower
        or "api access blocked" in msg_lower
    ):
        return PublishError(
            f"Facebook refused the post: {exc.message} "
            "(Meta has restricted API access for this App or developer account — check "
            "Meta for Developers for account verification checkpoints, App Mode/Roles, "
            "or alerts, then reconnect if needed)"
        )
    return PublishError(f"Facebook refused the post: {exc.message}")


def _call_with_retries(
    fn: Callable[[], str],
    max_retries: int,
    sleep: Callable[[float], None],
) -> str:
    retries = 0
    while True:
        try:
            return fn()
        except GraphAPIError as exc:
            if exc.status not in _RETRY_STATUSES:
                raise _translate_graph_error(exc) from None
            last = f"HTTP {exc.status} {exc.message}"
        except _TRANSPORT_ERRORS as exc:
            last = str(exc) or type(exc).__name__
        if retries >= max_retries:
            raise PublishError(f"publish failed after {retries} retries: {last}")
        sleep(2**retries)
        retries += 1


def publish_photos_post(
    client: FacebookClient,
    pictures: list[Path],
    message: str,
    settings: FacebookSettings,
    on_progress: Callable[[int], None],
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str, list[str]]:
    """Upload each picture unpublished, then create the multi-photo feed post; returns
    `(post_id, photo_ids)`."""
    if not pictures:
        raise PublishError("no pictures to upload")
    total_steps = len(pictures) + 1
    photo_ids: list[str] = []
    on_progress(0)
    for idx, pic in enumerate(pictures, start=1):
        photo_id = _call_with_retries(
            lambda p=pic: client.upload_photo(p), settings.max_retries, sleep
        )
        photo_ids.append(photo_id)
        on_progress(int(idx * 100 / total_steps))
    post_id = _call_with_retries(
        lambda: client.create_feed_post(message, photo_ids), settings.max_retries, sleep
    )
    on_progress(100)
    return post_id, photo_ids

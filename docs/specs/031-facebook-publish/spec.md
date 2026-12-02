# Spec 031: Connect a Facebook Page and publish teaser posts

**Status:** Approved
**Created:** 2026-11-28
**Depends on:** specs 004/014 (studio), 005 (book folders), 011 (blueprint), 021 (autopilot), 022 (titled covers), 023 (publication design), 024 (YouTube upload)

---

## Problem Statement

Once an episode is uploaded to YouTube, promoting it on Facebook requires exporting book pages manually, writing a post caption, uploading multiple pictures to the Facebook Page, pasting the YouTube link, and keeping track of which books have been shared. Doing this manually outside Studio is repetitive and leaves no record beside the book of what was posted or which YouTube video it points to.

## Goals

- The producer connects one Facebook Page to the project from Studio (via Meta OAuth + Page picker) or CLI, and sees which Page is connected.
- From a book's page (and CLI), Codex drafts a warm, parent-facing teaser message, hashtags, and a selection of teaser story pages for that specific book.
- Studio renders the square front cover and the selected story pages (with story text on their day-to-night scrim, using Spec 023 publication layout) and previews them on the book page; the producer can edit the message, hashtags, and selected pages.
- Publishing uploads those pictures as an unpublished photo batch and creates one live multi-photo post on the connected Facebook Page whose caption redirects viewers to the book's recorded YouTube video URL (plus the site link).
- Each book records what was published (`books/<slug>/facebook/posts.json`) and warns when the book's YouTube upload or selected pictures have changed since the post.

## Non-Goals

- Connecting more than one Facebook Page at a time (disconnect, then connect another to switch).
- Publishing from autopilot (spec 021 stays "no publishing"); publishing is always a deliberate action with confirmation.
- Uploading full video files to Facebook; Facebook posts share a few rendered book pages and redirect to YouTube for the full read-aloud.
- Editing or deleting existing Facebook posts from Studio; `Check on Facebook` only checks whether the recorded post still exists.

## Functional Requirements

### FR-1: One project-wide Facebook Page connection
- Store Meta App credentials (`client_secret.json` with `app_id` and `app_secret`), Page token (`token.json`), and Page metadata (`page.json`) in `$KIDDO_FACEBOOK_DIR` or `~/.config/kiddo/facebook/` (directory mode `0700`, files `0600`), never inside the repo or served folders.
- OAuth uses a random `state` verified on callback (`/facebook/callback` on loopback `127.0.0.1`), exchanges the authorization code for a long-lived user token, fetches `/me/accounts`, connects immediately when the account manages a single Page, and presents an in-Studio Page picker when multiple Pages are returned (keeping Page tokens in server memory only, never in HTML).
- Never expose tokens, app secrets, or authorization codes in logs, HTML pages, job logs, or exception messages.

### FR-2: Codex drafts the Facebook post text and page selection
- Run Codex headlessly with a single validating MCP save tool (`save_facebook_text`), up to 3 attempts, feeding all validation errors back on retry.
- Save atomically to `books/<slug>/facebook/text.json` (`message`, `hashtags`, `pages`, `written_by`, `written_at`), keeping `text.json.bak` when rewriting.
- Compose the published post text deterministically: Codex's book-specific `message` body + `Watch the full read-aloud on YouTube: <youtube_url>` + `More stories: http://giggleandsnooze.com/` + formatted `#hashtags`.

### FR-3: Facebook text and picture selection checks
- `message`: non-empty, contains the book's title, composed post at most `message_max_chars` (2000 characters).
- `hashtags`: 1 to `hashtags_max` (10) non-empty alphanumeric/underscore tags (stored without `#`).
- `pages`: distinct story page numbers from the book so total pictures (`1` front cover + `len(pages)` story pages) is between `min_pictures` (2) and `max_pictures` (6).
- No `<` or `>`, no disallowed terms (`config/disallowed_terms.txt`), no email addresses, no links in `message` or `hashtags` (links are added by the pipeline), and no commercial/spam calls to action (`cta_terms` in `config/facebook.json`).

### FR-4: Square card rendering and multi-photo publishing
- Render the square front cover (titled print cover when `cover_style == "titled"`, else Spec 023 `layout_front_cover`) and each selected story page (`layout_story` with words on scrim) as JPEGs under `books/<slug>/build/facebook/`.
- Refuse publishing unless: (1) a Facebook Page is connected and valid, (2) the book has a valid recorded YouTube upload (`uploads.json` last upload not `not_found`), (3) required source illustrations exist, and (4) `facebook/text.json` passes FR-3.
- Upload each picture with `published=false` to `/{page_id}/photos` (retrying transient 5xx/network errors with backoff), report `uploaded N%` progress, then publish one multi-photo feed post to `/{page_id}/feed` (`published=true`) with `attached_media` in cover-then-page order.
- Append the post record atomically to `books/<slug>/facebook/posts.json`.

### FR-5: Studio surfaces
- Top navigation link to `/facebook` settings page (app status, connected Page, Connect, Page picker, Disconnect, Reconnect needed).
- Book page `#facebook` panel (after YouTube): connected Page, linked YouTube video, visual preview of the rendered square cover and selected story pages, Write/Rewrite Facebook text, editable message/hashtags/page checkboxes, full post preview, confirmation summary, Publish to Facebook, post link, older-cut warning, and Check on Facebook.

# Quickstart 031: Facebook Page publishing

A producer's guide: connect the project's Facebook Page once, then for each book that is already uploaded to YouTube, draft the Facebook post, review the rendered teaser pictures, and publish live to your Facebook Page with a redirect link to the full YouTube read-aloud. Nothing here runs from autopilot.

## 1. Meta App setup (once)

1. Open [Meta for Developers](https://developers.facebook.com/apps/) and create an app (**Business** or **Other → Business**).
2. Add the **Facebook Login for Business** (or **Facebook Login**) product.
3. Under **Facebook Login → Settings → Valid OAuth Redirect URIs**, add:
   - `http://127.0.0.1:8765/facebook/callback` (for Studio)
   - `http://127.0.0.1/` (or localhost loopback if connecting from CLI)
4. Ensure your account has admin/content access on your Facebook Page and the app has **pages_show_list**, **pages_read_engagement**, and **pages_manage_posts** permissions.
5. Copy your **App ID** and **App Secret** from **App Settings → Basic** and save `~/.config/kiddo/facebook/client_secret.json` (or `$KIDDO_FACEBOOK_DIR/client_secret.json`):

```json
{
  "app_id": "YOUR_META_APP_ID",
  "app_secret": "YOUR_META_APP_SECRET"
}
```

Check it: `uv --directory apps/studio run python -m video_pipeline.facebook status` (or Studio's **Facebook** page) shows the Meta App client as ready.

## 2. Connect the Facebook Page (once)

- **Studio:** **Facebook → Connect page**, approve in Facebook, and choose your Page if your account manages more than one.
- **CLI:** `uv --directory apps/studio run python -m video_pipeline.facebook connect` opens Facebook's consent screen in your browser, exchanges for a long-lived Page token, and lets you pick the Page.

The Page token stays in `~/.config/kiddo/facebook/` (`token.json`, `page.json`, mode 0600); no page or log ever displays it.

## 3. Write the Facebook post

```bash
uv --directory apps/studio run python -m video_pipeline.facebook text --book <slug> [--force]
```

Codex writes a parent-facing teaser message, hashtags, and selects 3 story pages into `books/<slug>/facebook/text.json`. In Studio's book page (**Facebook** panel), you can edit the message, hashtags, and tick/untick which story pages to include, while previewing the rendered square cover and story pages (with words on scrim).

## 4. Publish to Facebook

- **Prerequisite:** Upload the book's episode to YouTube first (`books/<slug>/youtube/uploads.json`), so the post automatically carries the YouTube watch link.
- **Studio:** book page → **Facebook** panel → tick confirmation → **Publish to Facebook**.
- **CLI:** `uv --directory apps/studio run python -m video_pipeline.facebook publish --book <slug> [--yes]`.

Studio renders the square cover and selected story pages into `books/<slug>/build/facebook/`, uploads them to the Page, publishes one multi-photo post redirecting viewers to YouTube, and appends the record to `books/<slug>/facebook/posts.json`.

Later, `uv --directory apps/studio run python -m video_pipeline.facebook check --book <slug>` (or **Check on Facebook** in Studio) verifies the post is still live on Facebook.

## 5. Disconnect

- **Studio:** **Facebook → Disconnect** (tick the confirmation).
- **CLI:** `uv --directory apps/studio run python -m video_pipeline.facebook disconnect [--yes]`.

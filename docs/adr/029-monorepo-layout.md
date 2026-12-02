# ADR-029-monorepo-layout: Monorepo layout & external books library

**Status:** Accepted (Updated 2026-11-27)
**Date:** 2026-11-27
**Feature:** 029-storefront-monorepo

## Context

The repository combines three applications and a database stack:
- The Python Studio and book/video production pipeline (`video_pipeline/`, `scripts/`, `config/`, `assets/`, `tests/`)
- The Next.js public storefront (`apps/web/`)
- The Readest eReader fork (`apps/reader/`)
- Shared packages (`packages/`) and Supabase migrations (`supabase/`)

Additionally, book source assets, illustrations, drafts, and video/audio builds grow to many gigabytes and represent user content rather than application source code.

## Decision

1. **Symmetric `apps/*` monorepo structure:**
   - `apps/studio/`: Self-contained Python application (`pyproject.toml`, `uv.lock`, `video_pipeline/`, `scripts/`, `config/`, `assets/`, `tests/`).
   - `apps/web/`: Next.js storefront (`@gns/web`).
   - `apps/reader/`: Readest submodule eReader (`apps/reader-patches/` alongside it).
   - `packages/*`: Shared JS/TS packages (e.g., `@gns/db`).
   - `supabase/`: Database schema, migrations, seed, and RLS tests.

2. **External, configurable books library (outside Git):**
   - `books/`, `drafts/`, and studio runtime state (`build/studio/`) live outside the repository in an external library workspace (e.g., `../giggle-and-snooze-library/`).
   - Location precedence:
     1. `--books-dir <path>` CLI flag
     2. `KIDDO_BOOKS_DIR` environment variable or `.env` / `.env.local`
     3. `~/.config/kiddo/settings.json` (`books_dir`), editable directly in the Studio UI at `/settings`
     4. Default sibling directory (`<repo>-library/books`)

## Consequences

- Every application lives cleanly under `apps/*` with isolated dependencies (`apps/studio/.venv` managed by `uv`, JS workspace managed by `pnpm`).
- The Git repository stays lightweight and purely code/configuration, with zero multi-gigabyte book media tracked in Git.
- Unit tests inside `apps/studio/tests/` run completely standalone using `tests/fixtures/pilot_book.json` and temporary directories.

# Spec 014: Studio redesign (dark production workspace)

**Status:** Approved
**Version:** 1.1.0
**Created:** 2026-11-12
**Last Updated:** 2026-12-03
**Depends on:** spec 004 (studio), 006 (add a book), 009/010 (animation view), 011 (blueprint panel)

---

## Problem Statement

The studio works but its book screens feel like separate settings pages. Producers need one
continuous workspace that keeps the book pipeline, current work, inspector and job activity visible
while giving the existing stage-specific pages room to do their jobs.

## Goals

- Give book screens a desktop-app frame: compact menu and toolbar, icon rail, one pipeline and
  library panel, stage workspace, inspector, activity dock and status bar.
- Keep the book's own artwork prominent and use one restrained warm accent for attention states.
- Keep the pipeline and library in tabs in the left panel; highlight selection with a quiet surface
  treatment, not a colored edge stripe.
- Let the left, right and bottom panels resize and collapse; keep the dark theme and avoid duplicate
  navigation for the same stage.
- Keep each stage laid out for its existing job: script lines beside pictures, foldable audio
  tracks, a cinema-framed video, and an animation page grid.
- Same routes, forms, field names, actions and wording the tests and CLI rely on. No behaviour change.

## Non-Goals

- New pipeline features, new routes that change data, or client-side frameworks.
- A light theme toggle (the studio is dark only; `color-scheme: dark`).
- External fonts or CDNs (the studio runs offline on 127.0.0.1).

## Functional Requirements

- **FR-1** Media gains a `thumb` kind: `/media/{slug}/thumb/{name}` serves a JPEG no wider than
  640 px of any file the `illustration` kind allows (same whitelist), cached in memory by path and
  modification time. Unknown names return 404.
- **FR-2** Home lists every book as a card with its front-cover thumbnail (a titled placeholder when
  the cover is missing), title, a four-step progress row (Script, Voices, Animation, Video) and the
  next action as the card's one button.
- **FR-3** Every book screen (overview, script, audio, animation, animation page, video) shares the
  desktop workspace shell. The pipeline panel keeps the current route marked with
  `aria-current="page"`; the Books tab links to the library.
- **FR-4** The activity dock exposes the current/recent job and its real log; running state and Stop
  remain available in the toolbar and status bar without repeating a second job banner in the canvas.
- **FR-5** All existing text the tests assert, form actions, field names and media URLs stay.
- **FR-6** Layout works at 375 px wide without horizontal page scroll; the pipeline remains available
  from a toolbar-controlled drawer while the inspector is hidden.
- **FR-7** The left pipeline panel is the single progress/navigation source. Its routes use the
  existing book pages; no duplicate center step map or new pipeline execution path is introduced.
- **FR-8** The Books tab lists books from the configured library; Run step, Autopilot and Stop use
  existing routes and retain their existing server-side validation.
- **FR-9** The activity dock exposes Logs, Jobs, Problems and Output files without inventing queue
  entries or progress values. Job status and log content come from the existing job runner.
- **FR-10** Resizing and collapsing panels does not hide the book workspace or status bar; collapsed
  panels can be restored from toolbar controls.
- **FR-11** Inner book pages use the same readable canvas styling and a single workspace heading.
  Pictures show a thumbnail grid linking to each page's existing edit view; animation navigation
  expands to page links; the inspector shows properties without repeating the cover or page artwork.
- **FR-12** Job output appears in the main activity Logs tab only, not repeated inside stage cards.

## Acceptance Criteria

- **AC-1** `GET /media/<slug>/thumb/cover_front.png` returns `image/jpeg`, width ≤ 640.
- **AC-2** `GET /media/<slug>/thumb/not_listed.png` returns 404.
- **AC-3** Home HTML contains each book's thumb cover URL when the cover file exists.
- **AC-4** Book overview HTML contains one pipeline panel with `aria-current="page"` on the current
  route and no duplicate center step map.
- **AC-5** All existing studio tests pass.
- **AC-6** Screens checked at 1440 px and 375 px without horizontal page scroll or console errors;
  the mobile pipeline drawer opens and closes from its toolbar and panel controls.
- **AC-7** Book screens render the toolbar, one pipeline panel, inspector and activity tabs while
  retaining existing book-specific controls and forms.
- **AC-8** Panel resize/collapse controls are keyboard-focusable and work without external assets.
- **AC-9** The picture grid, expanded animation page list and page-property inspector render from
  real book/page data and keep their existing routes and form actions; inner pages contain no
  repeated cover image or stage log.

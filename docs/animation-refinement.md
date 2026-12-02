# Reusable animation refinement

The renderer supports grounded cutouts and bounded local detail motion for any book.
The planner describes the subject and region; the renderer has no book names, character
names, or illustration coordinates built into it. Existing plans remain valid with
`support: "free"` and `details: []`. Replanning is required to select new detail regions
for existing illustrations; the renderer does not guess anatomy from an old plan.

## Grounded subjects

Set `support: "grounded"`, `depth: 0`, and use restrained sway or rotation. Bob and
shift are rejected. The lower 15% of the layer's planning box stays fixed; motion
ramps smoothly through the next 45%. This is suitable for planted feet, seated
characters, and rooted scenery whose support is at the bottom of the box. Use
local details instead when a subject has a different support geometry.

## Local details

Add a `details` list to the motion plan. Each item has `type`, `box`, `amplitude`,
`period_s`, and optional `description`, `phase`, `layer`, `direction`, `angle_deg`.
All boxes are in original illustration pixels. A detail with `layer` is applied
to that cutout before its movement; it must fit inside the layer's box. A detail
without `layer` acts on the static background before moving cutouts are composited.
Keep it away from moving subjects and unrelated scenery.

- `breathe`: smooth radial chest movement with a pinned elliptical perimeter.
- `sway`: bounded movement along `direction`, useful for a cloak tip or leaves.
- `flow`: a travelling refractive wave along `direction`, useful for water.
- `blink`: a short stylized eye closure, using compressed eye pixels and softened
  neighboring rim colours. It is not a separately drawn anatomical eyelid. Use a
  tight box containing one eye and surrounding skin; `angle_deg` follows the eye's
  long axis. Inspect it visually for every character and omit it if the artwork
  does not support a convincing closure.

For breathe/sway/flow, amplitude is a fraction of the region's shorter side
(maximum 0.05). Breathe uses the fraction as radial scale. Blink uses closure
0–1. Periods are 2–12 seconds. Up to 12 details are allowed independently of the
three atmospheric-effect limit. Boundaries remain still; no new background holes
or detached anatomical parts are introduced. For cropped cutouts, detail coordinates
retain their original position rather than stretching to fit the cropped image.

The planner now favours grounded movement, local character detail, source-localized
atmosphere, and daylight-appropriate effects. The default narration camera has an
8% push, 10% pan zoom and 3.5% pan travel. Existing explicit camera targets still apply.

## Compare changes

From `apps/studio`:

```powershell
python -m video_pipeline.animation_compare --book C:/path/to/books/book-slug --page 1 --before-plan C:/reviews/before.json --after-plan C:/reviews/after.json --out C:/reviews/comparison-v1
```

Both plans must reference the same current illustration and cut geometry. The tool
renders `before.mp4`, `after.mp4`, synchronized `comparison.mp4`, and `review.html`.
It locks camera, timing, seed and intensity across both versions and places labels
outside the artwork. The review supports full-size switching at the same timestamp
and adjustable playback speed. It saves the exact plans and render settings alongside
the video and verifies that all three videos decode. Output folders must be empty,
so previous reviews are not overwritten.

Review playback has no fade to black or obscuring captions. For a repeating preview,
choose detail periods that divide its duration. Ambient particle systems are not
guaranteed seamless loops. Normal story renders retain their existing entrance ease
and transitions.

Renderer version 4 invalidates old animation caches. Motion/detail changes do not
invalidate segmentation caches, because the cut geometry is unchanged.

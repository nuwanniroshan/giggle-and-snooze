"""Spec 034: automatic per-book sound direction (music arc, scene-matched ambience, line-synced SFX)
with reuse-first matching against the shared sound library and on-demand local generation."""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from video_pipeline.agents import (
    AgentResult,
    AgentUnavailable,
    build_codex_command,
    codex_status,
    run_codex,
)
from video_pipeline.contract import ConfigError, find_disallowed, load_disallowed_terms
from video_pipeline.episode import BookError, load_book
from video_pipeline.episode_tools import write_atomic
from video_pipeline.file_hash import script_sha256
from video_pipeline.library import PROJECT_ROOT, BookFolder, LibraryError, book_folder
from video_pipeline.motion_plan import _refusals
from video_pipeline.sound_gen import (
    DEFAULT_SAMPLE_RATE,
    DEFAULT_SECONDS,
    SoundGenerator,
    generate_and_register,
)
from video_pipeline.sound_library import (
    DEFAULT_ROOT,
    Library,
    Sound,
    load_combined_library,
    match_sounds,
    normalize_sound_name,
)

MAX_SAVES = 3
TIME_LIMIT_S = 180


class SoundDirectionError(Exception):
    """Sound direction configuration, validation, or execution failed."""


@dataclass(frozen=True)
class SoundDirectionConfig:
    reuse_threshold: float = 0.45
    max_sfx_per_page: int = 2
    max_sfx_per_episode: int = 12
    max_music_tracks: int = 3
    max_ambience_per_section: int = 2
    max_generated_per_book: int = 6
    sfx_gain_min_db: float = -12.0
    sfx_gain_max_db: float = 4.0
    backend: Literal["auto", "procedural", "musicgen"] = "auto"
    sample_rate: int = DEFAULT_SAMPLE_RATE
    music_seconds: float = 32.0
    ambience_seconds: float = 24.0
    sfx_seconds: float = 2.0
    musicgen_model: str = "facebook/musicgen-small"


def load_sound_direction_config(config_dir: Path) -> SoundDirectionConfig:
    path = Path(config_dir) / "sound_direction.json"
    if not path.is_file():
        return SoundDirectionConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        gen = raw.get("generator", {})
        return SoundDirectionConfig(
            reuse_threshold=float(raw.get("reuse_threshold", 0.45)),
            max_sfx_per_page=int(raw.get("max_sfx_per_page", 2)),
            max_sfx_per_episode=int(raw.get("max_sfx_per_episode", 12)),
            max_music_tracks=int(raw.get("max_music_tracks", 3)),
            max_ambience_per_section=int(raw.get("max_ambience_per_section", 2)),
            max_generated_per_book=int(raw.get("max_generated_per_book", 6)),
            sfx_gain_min_db=float(raw.get("sfx_gain_min_db", -12.0)),
            sfx_gain_max_db=float(raw.get("sfx_gain_max_db", 4.0)),
            backend=gen.get("backend", "auto"),
            sample_rate=int(gen.get("sample_rate", DEFAULT_SAMPLE_RATE)),
            music_seconds=float(gen.get("music_seconds", 32.0)),
            ambience_seconds=float(gen.get("ambience_seconds", 24.0)),
            sfx_seconds=float(gen.get("sfx_seconds", 2.0)),
            musicgen_model=str(gen.get("musicgen_model", "facebook/musicgen-small")),
        )
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ConfigError(f"{path}: invalid sound direction config ({exc})") from None


# --- Pydantic sound plan schema -------------------------------------------------------------


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SfxCueSpec(_StrictModel):
    sound: str = Field(min_length=1, max_length=64)
    line: int | None = Field(default=None, ge=0)
    at_fraction: float | None = Field(default=None, ge=0.0, le=1.0)
    offset_s: float = Field(default=0.0, ge=-2.0, le=4.0)
    gain_db: float = Field(default=0.0)


class SectionSoundSpec(_StrictModel):
    music: str | None = None
    ambience: list[str] = Field(default_factory=list)
    sfx_cues: list[SfxCueSpec] = Field(default_factory=list)


class GeneratedSoundSpec(_StrictModel):
    name: str = Field(min_length=2, max_length=48)
    kind: Literal["music", "ambience", "sfx"]
    title: str = Field(min_length=2, max_length=100)
    prompt: str = Field(min_length=6, max_length=260)
    moods: list[str] = Field(default_factory=list, max_length=6)
    tags: list[str] = Field(default_factory=list, max_length=8)
    energy: str | None = None
    seconds: float | None = Field(default=None, gt=0.2, le=60.0)


class SoundPlan(_StrictModel):
    version: Literal[1] = 1
    rationale: str = Field(min_length=1, max_length=500)
    intro: SectionSoundSpec = Field(default_factory=SectionSoundSpec)
    pages: dict[str, SectionSoundSpec] = Field(default_factory=dict)
    outro: SectionSoundSpec = Field(default_factory=SectionSoundSpec)
    generate_sounds: list[GeneratedSoundSpec] = Field(default_factory=list)


def sound_plan_errors(
    data: object,
    script: dict,
    library: Library,
    cfg: SoundDirectionConfig,
    terms: list[str] = (),
) -> list[str]:
    """Validate a candidate sound plan against the script, sound library, and config limits."""
    try:
        plan = SoundPlan.model_validate(data)
    except ValidationError as exc:
        return [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()]

    errors: list[str] = []
    if len(plan.generate_sounds) > cfg.max_generated_per_book:
        errors.append(
            f"generate_sounds: {len(plan.generate_sounds)} requested (max {cfg.max_generated_per_book})"
        )

    pending_gen: dict[str, str] = {}
    for g in plan.generate_sounds:
        try:
            cname = normalize_sound_name(g.name)
        except Exception as exc:
            errors.append(f"generate_sounds.{g.name}: {exc}")
            continue
        if cname in pending_gen:
            errors.append(f"generate_sounds: duplicate name {cname!r}")
        pending_gen[cname] = g.kind
        for term in find_disallowed(f"{g.title} {g.prompt}", terms):
            errors.append(f"generate_sounds.{cname}: disallowed term {term!r}")

    def _sound_kind(name: str) -> str | None:
        key = name.strip().lower()
        if key in library.sounds:
            return library.sounds[key].kind
        return pending_gen.get(key)

    page_map = {str(p["page_number"]): p for p in script.get("pages", [])}
    unknown_pages = sorted(set(plan.pages) - set(page_map))
    for k in unknown_pages:
        errors.append(f"pages.{k}: unknown page number")

    sections: list[tuple[str, SectionSoundSpec, dict]] = [
        ("intro", plan.intro, script["intro"]),
        *[(f"page {k}", plan.pages[k], page_map[k]) for k in sorted(plan.pages, key=lambda x: int(x) if x.isdigit() else 9999) if k in page_map],
        ("outro", plan.outro, script["outro"]),
    ]

    music_used: set[str] = set()
    total_sfx = 0

    for where, spec, block in sections:
        if spec.music:
            mkind = _sound_kind(spec.music)
            if mkind is None:
                errors.append(
                    f"{where}.music: {spec.music!r} is not in the library or generate_sounds"
                )
            elif mkind != "music":
                errors.append(f"{where}.music: {spec.music!r} is kind {mkind!r}, expected 'music'")
            else:
                music_used.add(spec.music.strip().lower())

        if len(spec.ambience) > cfg.max_ambience_per_section:
            errors.append(
                f"{where}.ambience: {len(spec.ambience)} sounds (max {cfg.max_ambience_per_section})"
            )
        for amb in spec.ambience:
            akind = _sound_kind(amb)
            if akind is None:
                errors.append(f"{where}.ambience: {amb!r} is not in the library or generate_sounds")
            elif akind == "music":
                errors.append(f"{where}.ambience: {amb!r} is music; put it in 'music' instead")

        if len(spec.sfx_cues) > cfg.max_sfx_per_page:
            errors.append(
                f"{where}.sfx_cues: {len(spec.sfx_cues)} cues (max {cfg.max_sfx_per_page})"
            )
        n_lines = len(block.get("lines", []))
        for i, cue in enumerate(spec.sfx_cues):
            total_sfx += 1
            skind = _sound_kind(cue.sound)
            if skind is None:
                errors.append(
                    f"{where}.sfx_cues[{i}]: {cue.sound!r} is not in the library or generate_sounds"
                )
            elif skind != "sfx":
                errors.append(
                    f"{where}.sfx_cues[{i}]: {cue.sound!r} is kind {skind!r}, expected 'sfx'"
                )
            if cue.line is not None and cue.line >= n_lines:
                errors.append(
                    f"{where}.sfx_cues[{i}]: line {cue.line} out of range (section has {n_lines} lines)"
                )
            if not (cfg.sfx_gain_min_db <= cue.gain_db <= cfg.sfx_gain_max_db):
                errors.append(
                    f"{where}.sfx_cues[{i}]: gain_db {cue.gain_db} outside [{cfg.sfx_gain_min_db}, {cfg.sfx_gain_max_db}]"
                )

    if len(music_used) > cfg.max_music_tracks:
        errors.append(
            f"music: {len(music_used)} distinct tracks used (max {cfg.max_music_tracks})"
        )
    if total_sfx > cfg.max_sfx_per_episode:
        errors.append(
            f"sfx_cues: {total_sfx} total spot cues (max {cfg.max_sfx_per_episode})"
        )
    return errors


# --- MCP tools backing class ----------------------------------------------------------------


class SoundDirectionTools:
    """Validating tool backend for `sound_mcp.py` (up to MAX_SAVES attempts)."""

    def __init__(
        self,
        script: dict,
        library: Library,
        out_path: Path,
        cfg: SoundDirectionConfig,
        terms: list[str] = (),
    ) -> None:
        self.script = script
        self.library = library
        self.out_path = Path(out_path)
        self.cfg = cfg
        self.terms = list(terms)
        self.attempts = 0

    def save_sound_direction(self, plan: dict) -> dict:
        if self.attempts >= MAX_SAVES:
            return {"saved": False, "errors": [f"save limit ({MAX_SAVES}) reached"]}
        self.attempts += 1
        errors = sound_plan_errors(plan, self.script, self.library, self.cfg, self.terms)
        if errors:
            return {"saved": False, "errors": errors}
        model = SoundPlan.model_validate(plan)
        write_atomic(self.out_path, model.model_dump(mode="json"))
        return {"saved": True, "errors": []}


# --- prompt builder -------------------------------------------------------------------------


def build_sound_prompt(
    book: dict,
    script: dict,
    blueprint: dict | None,
    library: Library,
    cfg: SoundDirectionConfig,
) -> str:
    """Build the Codex creative-director prompt for a book's music, ambience, and spot SFX."""
    title = book.get("metadata", {}).get("title", "Story")
    lines = [
        f"You are the Sound Director for the children's storybook read-aloud '{title}'.",
        "Design a natural, gentle, cohesive sound plan using save_sound_direction.",
        "",
        "Guidelines:",
        "- REUSE existing sounds from the library below whenever they fit the mood or action.",
        "- Add an entry to `generate_sounds` whenever the story calls for a distinct musical mood or SFX that isn't in the library yet.",
        f"- Dynamic music arc (DO NOT play the same background music throughout the entire video!): "
        f"use 3 to {cfg.max_music_tracks} distinct music tracks that shift naturally with each story beat "
        "(e.g. cozy opening -> sneaky mystery / investigation -> playful suspense or chase -> joyful discovery/reveal -> warm closing). "
        "For `outro` (the animated end credits), prefer `credits_theme` from the library whenever available. "
        "Only repeat the same `music` track across two consecutive pages when they share the exact same scene and mood.",
        f"- Ambience: up to {cfg.max_ambience_per_section} gentle ambience sounds per section, "
        "changing when the setting/location changes (indoors, kitchen, garden, starry night).",
        f"- Spot SFX (`sfx_cues`): vivid, story-enhancing action accents synced to a 0-based `line` index "
        f"(up to {cfg.max_sfx_per_page} per section, max {cfg.max_sfx_per_episode} total) — e.g. knocks, robot beeps, tiptoe steps, rustling bushes, sparkles, whooshes, chimes.",
        "- Call `save_sound_direction(plan)` with `{version: 1, rationale, intro, pages, outro, generate_sounds}`.",
        "",
    ]
    if blueprint:
        bp_sound = blueprint.get("sound", {})
        bp_mood = blueprint.get("mood", {})
        lines.append("Blueprint creative direction:")
        if bp_mood.get("key"):
            lines.append(f"  Mood: {bp_mood.get('key')} ({bp_mood.get('tone', '')})")
        if bp_sound.get("music_direction"):
            lines.append(f"  Music direction: {bp_sound['music_direction']}")
        if bp_sound.get("ambience"):
            lines.append(f"  Preferred ambience: {', '.join(bp_sound['ambience'])}")
        if bp_sound.get("sfx"):
            lines.append(f"  Preferred sfx: {', '.join(bp_sound['sfx'])}")
        lines.append("")

    lines.append("Available reusable sound library:")
    for kind in ("music", "ambience", "sfx"):
        items = library.by_kind(kind)
        lines.append(f"  [{kind}]")
        for s in items:
            meta = ", ".join(list(s.moods) + list(s.tags))
            desc = f" — {s.title}" if s.title else ""
            meta_str = f" ({meta})" if meta else ""
            lines.append(f"    - {s.name}{desc}{meta_str}")
    lines.append("")

    def _fmt_lines(block: dict) -> list[str]:
        out = []
        for idx, line in enumerate(block.get("lines", [])):
            spk = line.get("speaker", "narrator")
            txt = str(line.get("text", "")).strip()
            out.append(f"    [{idx}] {spk}: {txt}")
        return out

    lines.append("Episode script sections:")
    lines.append("  intro:")
    lines.extend(_fmt_lines(script["intro"]))
    book_pages = {p["page_number"]: p for p in book.get("pages", [])}
    for page in script.get("pages", []):
        num = page["page_number"]
        prompt_hint = str(book_pages.get(num, {}).get("prompt", ""))[:160]
        lines.append(f"  page {num} (scene: {prompt_hint}):")
        lines.extend(_fmt_lines(page))
    lines.append("  outro:")
    lines.extend(_fmt_lines(script["outro"]))
    return "\n".join(lines)


# --- deterministic heuristic sound director (offline / fast fallback) -----------------------


_AMBIENCE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("rain_indoor", ("window", "inside", "cozy", "rain")),
    ("rain_soft", ("rain", "drizzle", "puddle", "umbrella", "wet")),
    ("thunder_distant", ("thunder", "storm", "rumble")),
    ("fire_crackle", ("fireplace", "hearth", "hearthside", "chimney", "ember", "warm fire")),
    ("campfire", ("campfire", "bonfire", "tent", "marshmallow")),
    ("ocean_waves", ("ocean", "sea", "beach", "wave", "shore", "sand")),
    ("stream", ("stream", "river", "brook", "creek", "pond", "waterfall")),
    ("crickets_night", ("night", "moon", "star", "bedtime", "sleep", "pillow", "blanket", "goodnight", "dream", "dark")),
    ("owl_hoot", ("owl", "midnight", "moonlight")),
    ("birds_morning", ("morning", "sunrise", "meadow", "garden", "bird", "forest", "woods", "tree", "sunny")),
    ("wind_winter", ("snow", "winter", "frost", "icy", "blizzard")),
    ("wind_loop", ("wind", "breeze", "hill", "cloud", "kite", "blow")),
)

_SFX_LINE_RULES: tuple[tuple[str, dict, tuple[str, ...]], ...] = (
    (
        "sparkle_wand",
        {
            "title": "Gentle Magic Sparkle",
            "prompt": "soft magical sparkle chime twinkle for a storybook surprise",
            "moods": ["wonder", "magical"],
            "tags": ["sparkle", "magic", "twinkle", "chime", "star"],
        },
        ("sparkle", "shimmer", "twinkle", "magic", "glow", "starlight", "wish"),
    ),
    (
        "door_knock",
        {
            "title": "Soft Wooden Knock",
            "prompt": "gentle wooden door knock tap tap",
            "moods": ["cozy", "curious"],
            "tags": ["knock", "tap", "wood", "door"],
        },
        ("knock", "tapped on the door", "rap-tap"),
    ),
    (
        "door_creak",
        {
            "title": "Gentle Door Creak",
            "prompt": "soft wooden door opening creak",
            "moods": ["curious"],
            "tags": ["door", "creak", "open"],
        },
        ("opened the door", "creaked", "pushed open"),
    ),
    (
        "water_splash_soft",
        {
            "title": "Soft Pond Splash",
            "prompt": "gentle water droplet plop and soft pond splash",
            "moods": ["playful", "gentle"],
            "tags": ["splash", "water", "drop", "pond", "plop"],
        },
        ("splash", "plop", "puddle", "splish"),
    ),
    (
        "footsteps_tiptoe",
        {
            "title": "Soft Tiptoe Footsteps",
            "prompt": "quiet playful tiptoe footsteps walking softly",
            "moods": ["curious", "playful"],
            "tags": ["footsteps", "tiptoe", "walk", "patter"],
        },
        ("tiptoe", "crept", "footstep", "patter"),
    ),
    (
        "rustle_leaves",
        {
            "title": "Soft Rustling Leaves",
            "prompt": "gentle rustling leaves in a forest bush",
            "moods": ["curious", "gentle"],
            "tags": ["rustle", "leaves", "forest", "grass"],
        },
        ("rustle", "leaves", "bush", "branches"),
    ),
    (
        "soft_whoosh",
        {
            "title": "Soft Breeze Whoosh",
            "prompt": "gentle airy breeze whoosh swooping across a page",
            "moods": ["gentle", "playful"],
            "tags": ["whoosh", "wind", "breeze", "fly", "swoosh"],
        },
        ("whoosh", "swoosh", "flutter", "soared", "gust"),
    ),
    (
        "bell_chime",
        {
            "title": "Gentle Bell Chime",
            "prompt": "warm gentle storybook bell chime",
            "moods": ["wonder", "cozy"],
            "tags": ["bell", "chime", "ding"],
        },
        ("bell", "chime", "ding", "ring"),
    ),
    (
        "pop",
        {
            "title": "Playful Storybook Pop",
            "prompt": "soft playful bubble pop",
            "moods": ["playful"],
            "tags": ["pop", "bubble"],
        },
        ("pop!", "popped", "bubble"),
    ),
)

_MUSIC_FALLBACK_SPECS: dict[str, dict] = {
    "lullaby_warm": {
        "title": "Warm Bedtime Lullaby",
        "prompt": "gentle warm bedtime lullaby with soft celesta and harp, slow peaceful slumber",
        "moods": ["sleepy", "bedtime", "calm", "gentle"],
        "tags": ["lullaby", "celesta", "harp", "night", "snooze"],
        "energy": "sleepy",
    },
    "cozy_hearth_piano": {
        "title": "Cozy Hearth Felted Piano",
        "prompt": "warm cozy felted upright piano and gentle harp for snug indoor storytime",
        "moods": ["cozy", "warm", "gentle", "tender"],
        "tags": ["piano", "harp", "indoor", "home", "hearth"],
        "energy": "calm",
    },
    "whimsical_pizzicato": {
        "title": "Whimsical Storybook Pizzicato",
        "prompt": "playful lighthearted pizzicato strings and soft glockenspiel for silly curiosity",
        "moods": ["playful", "whimsical", "cheerful", "curious"],
        "tags": ["pizzicato", "bouncy", "giggle", "fun", "bright"],
        "energy": "playful",
    },
    "starlight_celesta": {
        "title": "Starlight Wonder Celesta",
        "prompt": "magical dreamy celesta and harp shimmer under starry night sky, gentle wonder",
        "moods": ["wonder", "magical", "dreamy", "gentle"],
        "tags": ["celesta", "stars", "twinkle", "fairy", "night"],
        "energy": "wonder",
    },
    "meadow_adventure_harp": {
        "title": "Gentle Meadow Adventure",
        "prompt": "curious hopeful acoustic harp and soft piano for morning woodland exploration",
        "moods": ["adventure", "curious", "hopeful", "warm"],
        "tags": ["harp", "piano", "morning", "meadow", "forest"],
        "energy": "gentle",
    },
}


def heuristic_sound_plan(
    book: dict,
    script: dict,
    blueprint: dict | None,
    library: Library,
    cfg: SoundDirectionConfig,
) -> SoundPlan:
    """Deterministic offline sound direction: music arc, scene ambience, and line-synced SFX."""
    gen_specs: dict[str, GeneratedSoundSpec] = {}

    def _pick_or_request_music(query: str, fallback_key: str) -> str:
        matches = match_sounds(library, "music", query, top_k=1)
        if matches and matches[0][1] >= cfg.reuse_threshold:
            return matches[0][0].name
        if fallback_key in library.sounds and library.sounds[fallback_key].kind == "music":
            return fallback_key
        spec = _MUSIC_FALLBACK_SPECS[fallback_key]
        gen_specs[fallback_key] = GeneratedSoundSpec(
            name=fallback_key,
            kind="music",
            title=spec["title"],
            prompt=spec["prompt"],
            moods=spec["moods"],
            tags=spec["tags"],
            energy=spec["energy"],
            seconds=cfg.music_seconds,
        )
        return fallback_key

    bp_music_dir = ""
    bp_mood = ""
    bp_ambience: list[str] = []
    if blueprint:
        bp_music_dir = str(blueprint.get("sound", {}).get("music_direction", ""))
        bp_mood = str(blueprint.get("mood", {}).get("key", ""))
        bp_ambience = [
            a.lower()
            for a in blueprint.get("sound", {}).get("ambience", [])
            if a.lower() in library.sounds and library.sounds[a.lower()].kind == "ambience"
        ]

    story_text = " ".join(
        str(p.get("text", "")) + " " + str(p.get("prompt", "")) for p in book.get("pages", [])
    ).lower()
    mood_query = f"{bp_music_dir} {bp_mood}".strip() or story_text[:300]

    if any(k in mood_query.lower() for k in ("playful", "whimsical", "silly", "bouncy", "giggle")):
        opening_fallback = "whimsical_pizzicato"
    elif any(k in mood_query.lower() for k in ("magic", "wonder", "star", "fairy", "dream")):
        opening_fallback = "starlight_celesta"
    elif any(k in mood_query.lower() for k in ("forest", "meadow", "adventure", "journey", "morning")):
        opening_fallback = "meadow_adventure_harp"
    else:
        opening_fallback = "cozy_hearth_piano"

    opening_music = _pick_or_request_music(mood_query, opening_fallback)
    bedtime_music = _pick_or_request_music("warm gentle bedtime lullaby sleepy night", "lullaby_warm")

    pages_list = script.get("pages", [])
    n_pages = len(pages_list)
    wind_down_start = max(1, n_pages - max(2, n_pages // 4)) if n_pages >= 4 else n_pages + 1
    book_pages = {p["page_number"]: p for p in book.get("pages", [])}

    # Pick scene-matched ambience per page
    raw_amb: list[list[str]] = []
    default_amb = bp_ambience[0] if bp_ambience else (
        "birds_morning" if "birds_morning" in library.sounds else ""
    )
    night_amb = "crickets_night" if "crickets_night" in library.sounds else default_amb

    for idx, page in enumerate(pages_list, start=1):
        num = page["page_number"]
        bp = book_pages.get(num, {})
        text = (
            str(bp.get("text", ""))
            + " "
            + str(bp.get("prompt", ""))
            + " "
            + " ".join(str(line.get("text", "")) for line in page.get("lines", []))
        ).lower()
        picked: list[str] = []
        for sound_name, keywords in _AMBIENCE_RULES:
            if sound_name not in library.sounds or library.sounds[sound_name].kind != "ambience":
                continue
            if any(re.search(rf"\b{re.escape(kw)}", text) for kw in keywords):
                picked.append(sound_name)
                if len(picked) >= cfg.max_ambience_per_section:
                    break
        if not picked:
            if idx >= wind_down_start and night_amb:
                picked = [night_amb]
            elif default_amb:
                picked = [default_amb]
        raw_amb.append(picked)

    # Pick sparse, line-synced SFX cues
    pages_out: dict[str, SectionSoundSpec] = {}
    total_sfx = 0
    for idx, page in enumerate(pages_list, start=1):
        num = page["page_number"]
        page_music = bedtime_music if idx >= wind_down_start else opening_music
        cues: list[SfxCueSpec] = []
        used_sounds_on_page: set[str] = set()
        for line_idx, line in enumerate(page.get("lines", [])):
            if len(cues) >= cfg.max_sfx_per_page or total_sfx >= cfg.max_sfx_per_episode:
                break
            ltext = str(line.get("text", "")).lower()
            for candidate_name, fallback_meta, keywords in _SFX_LINE_RULES:
                if not any(kw in ltext for kw in keywords):
                    continue
                chosen_sfx: str | None = None
                if candidate_name in library.sounds and library.sounds[candidate_name].kind == "sfx":
                    chosen_sfx = candidate_name
                else:
                    matches = match_sounds(
                        library,
                        "sfx",
                        fallback_meta["prompt"],
                        moods=fallback_meta["moods"],
                        tags=fallback_meta["tags"],
                        top_k=1,
                    )
                    if matches and matches[0][1] >= cfg.reuse_threshold:
                        chosen_sfx = matches[0][0].name
                    elif len(gen_specs) < cfg.max_generated_per_book:
                        gen_specs[candidate_name] = GeneratedSoundSpec(
                            name=candidate_name,
                            kind="sfx",
                            title=fallback_meta["title"],
                            prompt=fallback_meta["prompt"],
                            moods=fallback_meta["moods"],
                            tags=fallback_meta["tags"],
                            seconds=cfg.sfx_seconds,
                        )
                        chosen_sfx = candidate_name
                if chosen_sfx and chosen_sfx not in used_sounds_on_page:
                    used_sounds_on_page.add(chosen_sfx)
                    cues.append(SfxCueSpec(sound=chosen_sfx, line=line_idx, gain_db=-2.0))
                    total_sfx += 1
                    break
        pages_out[str(num)] = SectionSoundSpec(
            music=page_music,
            ambience=raw_amb[idx - 1],
            sfx_cues=cues,
        )

    intro_amb = raw_amb[0] if raw_amb else ([default_amb] if default_amb else [])
    outro_amb = [night_amb] if night_amb else (raw_amb[-1] if raw_amb else [])
    outro_music = "credits_theme" if "credits_theme" in library.sounds else bedtime_music
    return SoundPlan(
        version=1,
        rationale=(
            f"Cohesive storybook arc: {opening_music} opening into {outro_music} end credits, "
            f"with scene-matched ambience and {total_sfx} line-synced spot SFX."
        ),
        intro=SectionSoundSpec(music=opening_music, ambience=intro_amb),
        pages=pages_out,
        outro=SectionSoundSpec(music=outro_music, ambience=outro_amb),
        generate_sounds=list(gen_specs.values()),
    )


# --- hybrid reuse-or-generate resolver ------------------------------------------------------


@dataclass(frozen=True)
class ResolutionReport:
    plan: SoundPlan
    reused: tuple[str, ...] = ()
    generated: tuple[str, ...] = ()
    remapped: dict[str, str] = field(default_factory=dict)


def _remap_section(spec: SectionSoundSpec, remapped: dict[str, str]) -> SectionSoundSpec:
    if not remapped:
        return spec
    music = remapped.get(spec.music.lower(), spec.music) if spec.music else None
    ambience = [remapped.get(a.lower(), a) for a in spec.ambience]
    sfx_cues = [
        SfxCueSpec(
            sound=remapped.get(c.sound.lower(), c.sound),
            line=c.line,
            at_fraction=c.at_fraction,
            offset_s=c.offset_s,
            gain_db=c.gain_db,
        )
        for c in spec.sfx_cues
    ]
    return SectionSoundSpec(music=music, ambience=ambience, sfx_cues=sfx_cues)


def resolve_sound_plan(
    plan: SoundPlan,
    library: Library,
    user_root: Path,
    cfg: SoundDirectionConfig,
    *,
    allow_generate: bool = True,
    backend: Literal["auto", "procedural", "musicgen"] | None = None,
    generator: SoundGenerator | None = None,
) -> ResolutionReport:
    """Resolve every requested sound: reuse existing library matches first, and generate missing
    sounds locally into `user_root` so future books reuse them."""
    remapped: dict[str, str] = {}
    generated: list[str] = []
    reused: set[str] = set()
    active_sounds: dict[str, Sound] = dict(library.sounds)
    working_lib = Library(library.root, active_sounds, user_root=user_root)
    chosen_backend = backend or cfg.backend

    for req in plan.generate_sounds:
        cname = normalize_sound_name(req.name)
        if cname in active_sounds and active_sounds[cname].kind == req.kind:
            reused.add(cname)
            continue
        matches = match_sounds(
            working_lib,
            req.kind,
            req.prompt,
            moods=req.moods,
            tags=req.tags,
            top_k=1,
        )
        if matches and matches[0][1] >= cfg.reuse_threshold:
            matched_name = matches[0][0].name
            remapped[cname] = matched_name
            reused.add(matched_name)
            continue
        if not allow_generate:
            raise SoundDirectionError(
                f"sound {cname!r} ({req.kind}) not in library and --no-generate was set"
            )
        default_dur = (
            cfg.music_seconds
            if req.kind == "music"
            else cfg.ambience_seconds
            if req.kind == "ambience"
            else cfg.sfx_seconds
        )
        sound = generate_and_register(
            user_root,
            name=cname,
            kind=req.kind,
            prompt=req.prompt,
            title=req.title,
            moods=req.moods,
            tags=req.tags,
            energy=req.energy,
            seconds=req.seconds or default_dur or DEFAULT_SECONDS[req.kind],
            sample_rate=cfg.sample_rate,
            backend=chosen_backend,
            musicgen_model=cfg.musicgen_model,
            generator=generator,
        )
        active_sounds[sound.name] = sound
        generated.append(sound.name)

    resolved = SoundPlan(
        version=plan.version,
        rationale=plan.rationale,
        intro=_remap_section(plan.intro, remapped),
        pages={k: _remap_section(v, remapped) for k, v in plan.pages.items()},
        outro=_remap_section(plan.outro, remapped),
        generate_sounds=[],
    )

    # Collect all reused sounds referenced in the resolved plan
    all_specs = [resolved.intro, resolved.outro, *resolved.pages.values()]
    gen_set = set(generated)
    for spec in all_specs:
        if spec.music and spec.music.lower() not in gen_set:
            reused.add(spec.music.lower())
        for a in spec.ambience:
            if a.lower() not in gen_set:
                reused.add(a.lower())
        for c in spec.sfx_cues:
            if c.sound.lower() not in gen_set:
                reused.add(c.sound.lower())

    return ResolutionReport(
        plan=resolved,
        reused=tuple(sorted(reused)),
        generated=tuple(generated),
        remapped=remapped,
    )


def apply_sound_plan_to_script(script: dict, plan: SoundPlan) -> dict:
    """Return a copy of `script` with `music`, `ambience`, and `sfx_cues` updated from `plan`.

    Never modifies spoken lines, speakers, or camera fields, so `script_sha256` and voice
    approvals remain unchanged.
    """
    updated = json.loads(json.dumps(script))

    def _apply(block: dict, spec: SectionSoundSpec) -> None:
        if spec.music:
            block["music"] = spec.music.strip().lower()
        else:
            block.pop("music", None)
        if spec.ambience:
            block["ambience"] = [a.strip().lower() for a in spec.ambience]
        else:
            block.pop("ambience", None)
        if spec.sfx_cues:
            block["sfx_cues"] = [
                {
                    "sound": c.sound.strip().lower(),
                    **({"line": c.line} if c.line is not None else {}),
                    **({"at_fraction": c.at_fraction} if c.at_fraction is not None else {}),
                    **({"offset_s": c.offset_s} if c.offset_s else {}),
                    **({"gain_db": c.gain_db} if c.gain_db else {}),
                }
                for c in spec.sfx_cues
            ]
        else:
            block.pop("sfx_cues", None)

    _apply(updated["intro"], plan.intro)
    _apply(updated["outro"], plan.outro)
    for page in updated.get("pages", []):
        key = str(page["page_number"])
        if key in plan.pages:
            _apply(page, plan.pages[key])
    return updated


# --- full stage runner ----------------------------------------------------------------------


@dataclass(frozen=True)
class DirectionOutcome:
    status: Literal["written", "kept"]
    mode: str  # "codex" | "heuristic" | "cached"
    reused: tuple[str, ...] = ()
    generated: tuple[str, ...] = ()
    remapped: dict[str, str] = field(default_factory=dict)


def _run_codex_direction(
    folder: BookFolder,
    book: dict,
    script: dict,
    blueprint: dict | None,
    library: Library,
    cfg: SoundDirectionConfig,
    root: Path,
    terms: list[str],
    provider=None,
) -> SoundPlan:
    binary = Path("codex") if provider is not None else codex_status()
    base_prompt = build_sound_prompt(book, script, blueprint, library, cfg)
    feedback: list[str] = []
    folder.temp_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="kiddo-sound-", dir=folder.temp_dir, ignore_cleanup_errors=True
    ) as tmp:
        out_path = Path(tmp) / "sound_plan.json"
        for attempt in range(1, MAX_SAVES + 1):
            out_path.unlink(missing_ok=True)
            prompt = base_prompt
            if feedback:
                prompt += "\n\nFix these problems from your previous attempt:\n" + "\n".join(
                    f"- {err}" for err in feedback[:20]
                )
            mcp_args = [
                "-m",
                "video_pipeline.sound_mcp",
                "--script",
                str(folder.script_path),
                "--builtin-library",
                str(root / "assets" / "sound_library"),
                "--out",
                str(out_path),
                "--config-dir",
                str(root / "config"),
            ]
            if folder.sound_library_dir.is_dir():
                mcp_args += ["--user-library", str(folder.sound_library_dir)]
            command = build_codex_command(
                binary,
                sys.executable,
                mcp_args,
                {"PYTHONPATH": str(PROJECT_ROOT)},
                prompt=prompt,
            )
            stamp = time.strftime("%Y%m%d-%H%M%S")
            log = folder.build_dir / "agent" / f"{stamp}-sound-{attempt}.jsonl"
            result: AgentResult = (provider or run_codex)(command, log, timeout_s=TIME_LIMIT_S)
            if not out_path.exists():
                feedback = _refusals(result) or ["save_sound_direction was not called"]
                continue
            try:
                raw = json.loads(out_path.read_text(encoding="utf-8"))
            except ValueError as exc:
                feedback = [f"saved sound plan is not valid JSON ({exc})"]
                continue
            if bad := sound_plan_errors(raw, script, library, cfg, terms):
                feedback = bad
                continue
            return SoundPlan.model_validate(raw)
    raise SoundDirectionError(
        "Codex did not save a valid sound direction: " + "; ".join(feedback[:5])
    )


def direct_book(
    folder: BookFolder,
    *,
    root: Path = PROJECT_ROOT,
    force: bool = False,
    allow_generate: bool = True,
    use_heuristic: bool = False,
    backend: Literal["auto", "procedural", "musicgen"] | None = None,
    provider=None,
    generator: SoundGenerator | None = None,
) -> DirectionOutcome:
    """Direct music, ambience, and line-synced SFX for a book and update its script."""
    root = Path(root)
    if not folder.script_path.is_file():
        raise SoundDirectionError(f"episode script not found: {folder.script_path}")
    current_sha = script_sha256(folder.script_path)
    if not force and folder.sound_plan_path.is_file():
        try:
            existing = json.loads(folder.sound_plan_path.read_text(encoding="utf-8"))
            if existing.get("script_sha256") == current_sha:
                return DirectionOutcome(
                    status="kept",
                    mode="cached",
                    reused=tuple(existing.get("reused", ())),
                    generated=tuple(existing.get("generated", ())),
                    remapped=dict(existing.get("remapped", {})),
                )
        except (OSError, json.JSONDecodeError):
            pass

    book = load_book(folder.book_json)
    script = json.loads(folder.script_path.read_text(encoding="utf-8"))
    blueprint = None
    if folder.blueprint_path.is_file():
        try:
            blueprint = json.loads(folder.blueprint_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            blueprint = None

    cfg = load_sound_direction_config(root / "config")
    terms = load_disallowed_terms(root / "config" / "disallowed_terms.txt")
    builtin_lib = root / "assets" / "sound_library"
    if not (builtin_lib / "index.json").is_file():
        builtin_lib = DEFAULT_ROOT
    library = load_combined_library(builtin_lib, folder.sound_library_dir)

    mode = "heuristic"
    if use_heuristic:
        raw_plan = heuristic_sound_plan(book, script, blueprint, library, cfg)
    else:
        try:
            raw_plan = _run_codex_direction(
                folder, book, script, blueprint, library, cfg, root, terms, provider=provider
            )
            mode = "codex"
        except AgentUnavailable:
            raw_plan = heuristic_sound_plan(book, script, blueprint, library, cfg)
            mode = "heuristic"

    report = resolve_sound_plan(
        raw_plan,
        library,
        folder.sound_library_dir,
        cfg,
        allow_generate=allow_generate,
        backend=backend,
        generator=generator,
    )
    updated_script = apply_sound_plan_to_script(script, report.plan)
    write_atomic(folder.script_path, updated_script)
    record = {
        "script_sha256": current_sha,
        "mode": mode,
        "reused": list(report.reused),
        "generated": list(report.generated),
        "remapped": report.remapped,
        "plan": report.plan.model_dump(mode="json"),
    }
    write_atomic(folder.sound_plan_path, record)
    return DirectionOutcome(
        status="written",
        mode=mode,
        reused=report.reused,
        generated=report.generated,
        remapped=report.remapped,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m video_pipeline.sound_direction",
        description="Direct background music, scene ambience, and line-synced SFX for a book.",
    )
    parser.add_argument("--book", required=True)
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--books-dir", type=Path, default=None)
    parser.add_argument("--force", action="store_true", help="re-direct even if current")
    parser.add_argument(
        "--heuristic",
        action="store_true",
        help="use fast offline rule-based direction instead of Codex",
    )
    parser.add_argument(
        "--no-generate",
        action="store_true",
        help="fail instead of generating missing sounds into the reusable library",
    )
    parser.add_argument(
        "--backend",
        choices=["auto", "procedural", "musicgen"],
        default=None,
        help="audio generation backend for new sounds",
    )
    args = parser.parse_args(argv)
    try:
        folder = book_folder(args.book, args.root, args.books_dir)
        outcome = direct_book(
            folder,
            root=Path(args.root),
            force=args.force,
            allow_generate=not args.no_generate,
            use_heuristic=args.heuristic,
            backend=args.backend,
        )
    except (LibraryError, BookError, ConfigError, SoundDirectionError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(
        f"{outcome.status} ({outcome.mode}): "
        f"{len(outcome.reused)} reused, {len(outcome.generated)} generated"
    )
    if outcome.generated:
        print("  generated & saved to library: " + ", ".join(outcome.generated))
    if outcome.remapped:
        pairs = ", ".join(f"{k} -> {v}" for k, v in outcome.remapped.items())
        print("  reused instead of duplicating: " + pairs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

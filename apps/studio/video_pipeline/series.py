"""Reusable Series Bible helpers: locked core cast, pinned voice actors, and series defaults.

Series definitions live in `config/series/<series-id>.json`. A book opts in by setting
`metadata.series = "<series-id>"`. Guest characters may still be added freely to any episode;
locked characters simply keep their canonical visual look and voice actor across episodes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from video_pipeline.library import PROJECT_ROOT

SERIES_DIR = "series"


def series_path(series_id: str, root: Path = PROJECT_ROOT) -> Path:
    return Path(root) / "config" / SERIES_DIR / f"{series_id}.json"


def load_series(series_id: str, root: Path = PROJECT_ROOT) -> dict[str, Any] | None:
    """Return the parsed series config dict, or None when `series_id` is empty or missing."""
    clean = str(series_id or "").strip()
    if not clean:
        return None
    path = series_path(clean, root)
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else None


def series_voice_overrides(book: dict[str, Any], root: Path = PROJECT_ROOT) -> dict[str, dict[str, Any]]:
    """Return `{character_name: {actor_key, voice, pitch_semitones, speed, ...}}` from the series.

    Per-book `metadata.character_voices` entries always take precedence over series defaults.
    """
    meta = book.get("metadata") if isinstance(book, dict) else None
    series_id = meta.get("series") if isinstance(meta, dict) else None
    series = load_series(str(series_id or ""), root)
    if not series:
        return {}
    overrides: dict[str, dict[str, Any]] = {}
    narrator_voice = series.get("narrator_voice")
    if isinstance(narrator_voice, dict) and narrator_voice:
        overrides["storyteller"] = dict(narrator_voice)
    for entry in series.get("characters", []):
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        actor_key = str(entry.get("actor_key") or "").strip()
        profile = entry.get("voice_profile") if isinstance(entry.get("voice_profile"), dict) else {}
        if name and (actor_key or profile or entry.get("age") is not None or entry.get("behavior")):
            merged: dict[str, Any] = {}
            if actor_key:
                merged["actor_key"] = actor_key
            if entry.get("age") is not None:
                merged["age"] = entry["age"]
            if isinstance(entry.get("behavior"), str) and entry["behavior"].strip():
                merged["behavior"] = entry["behavior"].strip()
            merged.update(profile)
            overrides[name] = merged
    return overrides


def apply_series_defaults(book: dict[str, Any], series_id: str, root: Path = PROJECT_ROOT) -> dict[str, Any]:
    """Return a copy of `book` enriched with locked series characters and defaults.

    Existing episode guest characters are preserved alongside the locked core cast.
    """
    series = load_series(series_id, root)
    if not series:
        return book
    out = json.loads(json.dumps(book))
    meta = out.setdefault("metadata", {})
    meta["series"] = series["series_id"]
    for key in ("age_range", "book_style", "made_for_kids", "include_credits", "intro_seconds"):
        if key in series and key not in meta:
            meta[key] = series[key]

    style_bible = out.setdefault("style_bible", {})
    if not style_bible.get("style_prompt_prefix") and series.get("style_prompt_prefix"):
        style_bible["style_prompt_prefix"] = series["style_prompt_prefix"]

    existing = style_bible.get("characters")
    existing_list = list(existing) if isinstance(existing, list) else []
    merged: list[dict[str, str]] = []
    seen: set[str] = set()
    for locked in series.get("characters", []):
        if not isinstance(locked, dict) or not locked.get("name"):
            continue
        name = str(locked["name"]).strip()
        low = name.lower()
        seen.add(low)
        merged.append({"name": name, "look": str(locked.get("look", "")).strip()})
    for guest in existing_list:
        if not isinstance(guest, dict) or not guest.get("name"):
            continue
        low = str(guest["name"]).strip().lower()
        if low not in seen:
            seen.add(low)
            merged.append(guest)
    style_bible["characters"] = merged
    return out


def series_prompt_block(series_id: str, root: Path = PROJECT_ROOT) -> str:
    """Format a series's locked cast, story rules, and continuing life log for story prompts."""
    series = load_series(series_id, root)
    if not series:
        return ""
    lines = [f"SERIES BIBLE: {series.get('title', series_id)} ({series.get('age_range', 'Ages 7-15')})"]
    rules = series.get("story_rules") or []
    if rules:
        lines.append("Core rules:")
        lines.extend(f"- {r}" for r in rules)
    chars = series.get("characters") or []
    if chars:
        lines.append("Locked core cast (use their exact names and looks; you may also add 1-2 guest characters like friends or teachers):")
        lines.extend(f"- {c['name']}: {c['look']}" for c in chars if isinstance(c, dict) and c.get("name"))
    log = series.get("life_log") or []
    if log:
        lines.append("Williams's continuing life so far (stay consistent and connect naturally):")
        for entry in log[-6:]:
            if isinstance(entry, dict) and entry.get("summary"):
                lines.append(f"- Ep {entry.get('episode', '?')}: {entry['summary']}")
    return "\n".join(lines)

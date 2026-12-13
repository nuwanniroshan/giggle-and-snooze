"""Spec 034: dramatized multi-character script assembly using predefined voice actors.

Transforms a picture book into a lively multi-voice audio-drama script:
- The Narrator (`storyteller`) opens the story and sets each scene warmly.
- Characters on each page speak their dialogue freely using distinct predefined voice actors
  from `config/voice_actors.json` (never sharing voices, no robotic speech-tag fragments).
- Every line carries an expressive `emotion` (`curious`, `excited`, `happy`, `surprised`,
  `whisper`, `calm`, `sleepy`, `neutral`) and natural dramatic `pause_after` timing.
- Uses Codex via `dramatize_mcp` when available for rich natural acting and dialogue flow,
  with a strong deterministic fallback (`build_dramatized_script`) when offline or in tests.
"""

from __future__ import annotations

import contextlib
import json
import re
import sys
import tempfile
import time
from pathlib import Path

from video_pipeline.agents import (
    AgentResult,
    AgentUnavailable,
    build_codex_command,
    codex_status,
    run_codex,
)
from video_pipeline.contract import DRAMATIZED_STYLE, slugify, validate_script
from video_pipeline.episode_tools import write_atomic
from video_pipeline.library import PROJECT_ROOT, BookFolder
from video_pipeline.motion_plan import _refusals

OFFICIAL_BOOKS_URL = "http://www.giggleandsnooze.com/books"
_QUOTE_RE = re.compile(r'([“"][^”"]+[”"])')
MAX_SAVES = 3
TIME_LIMIT_S = 180

_SPEECH_VERBS = (
    "said",
    "asked",
    "whispered",
    "giggled",
    "replied",
    "shouted",
    "cried",
    "cheered",
    "laughed",
    "called",
    "answered",
    "beeped",
    "chirped",
    "murmured",
    "exclaimed",
    "yawned",
    "smiled",
    "grinned",
    "gasped",
)
_SPEECH_VERB_PAT = "(?:" + "|".join(_SPEECH_VERBS) + ")"

_ACTOR_ARCHETYPE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("char_elder", ("grandpa", "grandfather", "elder", "owl", "wise", "old ", "king", "wizard", "tortoise")),
    ("char_gruff", ("bear", "badger", "giant", "gruff", "walrus", "lion", "grumpy")),
    ("char_gentle_adult", ("mom", "mama", "mother", "aunt", "grandma", "grandmother", "queen", "caretaker")),
    ("char_magical", ("fairy", "star", "moon", "magic", "sparkle", "spirit", "firefly", "unicorn", "cloud")),
    ("char_playful", ("robot", "sidekick", "companion", "rivet", "squirrel", "fox", "frog", "monkey", "duck", "otter", "cricket", "snail", "hedgehog", "playful")),
    ("char_little", ("baby", "tiny", "little", "mouse", "bunny", "chick", "kitten", "puppy", "pip", "mia")),
    ("char_hero_girl", ("girl", "she ", "her ", "sister", "cousin", "linda", "clara", "lily", "sophie", "emma", "bella", "luna")),
    ("char_hero_boy", ("boy", "he ", "him ", "brother", "detective", "william", "leo", "oliver", "sam", "max", "milo", "toby")),
)

_FALLBACK_ACTOR_ORDER = (
    "char_hero_boy",
    "char_hero_girl",
    "char_playful",
    "char_gentle_adult",
    "char_little",
    "char_elder",
    "char_magical",
    "char_gruff",
)


def _extract_book_characters(book: dict) -> list[tuple[str, str]]:
    """Return `(character_name, description)` pairs from `book.json`."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(name: str, desc: str = "") -> None:
        clean = name.strip()
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            out.append((clean, desc.strip()))

    chars = book.get("characters")
    if isinstance(chars, list):
        for item in chars:
            if isinstance(item, dict) and item.get("name"):
                desc = " ".join(
                    str(item.get(k, "") or "") for k in ("description", "look", "role")
                )
                _add(str(item["name"]), desc)
    elif isinstance(chars, dict):
        for name, desc in chars.items():
            _add(str(name), str(desc if isinstance(desc, str) else ""))

    style_chars = book.get("style_bible", {}).get("characters")
    if isinstance(style_chars, list):
        for item in style_chars:
            if isinstance(item, dict) and item.get("name"):
                desc = " ".join(
                    str(item.get(k, "") or "") for k in ("description", "look", "role")
                )
                _add(str(item["name"]), desc)
    elif isinstance(style_chars, dict):
        for name, desc in style_chars.items():
            _add(str(name), str(desc if isinstance(desc, str) else ""))

    full_text = " ".join(str(p.get("text", "")) for p in book.get("pages", []))
    for m in re.finditer(rf"\b{_SPEECH_VERB_PAT}\s+([A-Z][a-z]+)\b", full_text):
        _add(m.group(1), "")
    for m in re.finditer(rf"\b([A-Z][a-z]+)\s+{_SPEECH_VERB_PAT}\b", full_text):
        word = m.group(1)
        if word.lower() not in {"the", "and", "but", "then", "she", "he", "they", "it", "you", "we"}:
            _add(word, "")
    return out


def _pick_actor_for_character(
    name: str,
    desc: str,
    voice_actors: dict,
    used_actors: set[str],
) -> str:
    haystack = f"{name} {desc}".lower()
    for actor_key, keywords in _ACTOR_ARCHETYPE_RULES:
        if (
            actor_key in voice_actors
            and actor_key not in used_actors
            and any(kw in haystack for kw in keywords)
        ):
            return actor_key
    for actor_key in _FALLBACK_ACTOR_ORDER:
        if actor_key in voice_actors and actor_key not in used_actors:
            return actor_key
    for actor_key in _FALLBACK_ACTOR_ORDER:
        if actor_key in voice_actors:
            return actor_key
    return "storyteller"


def _match_speaker_near_quote(
    before: str,
    after: str,
    char_to_speaker: dict[str, str],
    last_speaker: str | None,
    default_speaker: str,
) -> str:
    """Identify which character spoke a quoted line from neighboring attribution text."""
    after_head = after[:80].lower()
    best_after: tuple[int, str] | None = None
    for char_name, speaker_key in char_to_speaker.items():
        first_word = char_name.split()[0].lower()
        m = re.search(rf"\b{re.escape(first_word)}\b", after_head)
        if m and (best_after is None or m.start() < best_after[0]):
            best_after = (m.start(), speaker_key)
    if best_after is not None:
        return best_after[1]

    before_tail = before[-80:].lower()
    best_before: tuple[int, str] | None = None
    for char_name, speaker_key in char_to_speaker.items():
        first_word = char_name.split()[0].lower()
        matches = list(re.finditer(rf"\b{re.escape(first_word)}\b", before_tail))
        if matches:
            pos = matches[-1].end()
            if best_before is None or pos > best_before[0]:
                best_before = (pos, speaker_key)
    if best_before is not None:
        return best_before[1]
    if last_speaker and last_speaker in char_to_speaker.values():
        return last_speaker
    return default_speaker


def _infer_emotion(text: str, context: str, *, is_dialogue: bool, is_last_page: bool) -> str:
    """Infer an expressive feeling from dialogue/narration cues and punctuation."""
    low = f"{text} {context}".lower()
    if any(w in low for w in ("whisper", "tiptoe", "quietly", "hush", "shh", "softly")):
        return "whisper" if is_dialogue else "calm"
    if is_last_page and any(w in low for w in ("moon", "star", "yawn", "goodnight", "sleep", "crickets")):
        return "sleepy"
    if any(w in low for w in ("vanished", "suddenly", "gasp", "whoa", "wait—", "wait!", "surprise")):
        return "surprised"
    if any(w in low for w in ("cheered", "giggled", "hurray", "case solved", "on the case", "look!")):
        return "excited"
    if "?" in text or any(w in low for w in ("asked", "wonder", "clue", "trail", "mystery", "footprints")):
        return "curious"
    if any(w in low for w in ("smiled", "grinned", "warm", "sweet", "thank", "picnic", "best", "happy", "laughed")):
        return "happy" if is_dialogue else "calm"
    if "!" in text:
        return "excited" if is_dialogue else "happy"
    return "calm" if not is_dialogue else "neutral"


def _strip_leading_speech_tag(chunk: str, char_names: list[str]) -> str:
    """Drop redundant post-quote tags like 'called Mom.' or 'giggled Linda.' while keeping action."""
    if not char_names:
        return chunk
    names_pat = "|".join(re.escape(n.split()[0]) for n in char_names)
    # Match e.g. "called Mom." or "whispered Linda," at the start of a post-quote narration chunk
    tag_re = re.compile(
        rf"^(?:{_SPEECH_VERB_PAT}\s+(?:{names_pat})|(?:{names_pat})\s+{_SPEECH_VERB_PAT})\b[\s,.!—-]*",
        re.IGNORECASE,
    )
    stripped = tag_re.sub("", chunk).strip()
    if not stripped:
        return ""
    # If the remainder starts with a lowercase participle like "pulling back...", keep original
    if stripped[0].islower():
        return chunk
    return stripped


def _split_page_into_lines(
    text: str,
    char_to_speaker: dict[str, str],
    default_speaker: str,
    *,
    is_last_page: bool = False,
) -> list[dict]:
    """Split a page's text into expressive narrator and character dialogue lines."""
    parts = _QUOTE_RE.split(text.strip())
    char_names = list(char_to_speaker.keys())
    lines: list[dict] = []
    last_speaker: str | None = None
    prev_was_quote = False

    for idx, part in enumerate(parts):
        chunk = part.strip()
        if not chunk:
            continue
        is_quote = (chunk[0] in '“"' and chunk[-1] in '”"') and len(chunk) > 2
        if is_quote and char_to_speaker:
            inner = chunk[1:-1].strip()
            if not inner:
                continue
            before = parts[idx - 1] if idx > 0 else ""
            after = parts[idx + 1] if idx + 1 < len(parts) else ""
            speaker = _match_speaker_near_quote(
                before, after, char_to_speaker, last_speaker, default_speaker
            )
            last_speaker = speaker
            emotion = _infer_emotion(inner, after[:60], is_dialogue=True, is_last_page=is_last_page)
            pause = 0.65 if emotion in ("surprised", "whisper", "sleepy") else 0.5
            lines.append(
                {
                    "speaker": speaker,
                    "role": "dialogue",
                    "text": inner,
                    "emotion": emotion,
                    "pause_after": pause,
                }
            )
            prev_was_quote = True
        else:
            cleaned = re.sub(r"^[,;:\s]+", "", chunk).strip()
            if prev_was_quote:
                cleaned = _strip_leading_speech_tag(cleaned, char_names)
            prev_was_quote = False
            if cleaned:
                emotion = _infer_emotion(cleaned, "", is_dialogue=False, is_last_page=is_last_page)
                pause = 0.75 if emotion == "sleepy" else 0.55
                lines.append(
                    {
                        "speaker": "storyteller",
                        "role": "narration",
                        "text": cleaned,
                        "emotion": emotion,
                        "pause_after": pause,
                    }
                )
    if not lines:
        lines.append(
            {
                "speaker": "storyteller",
                "role": "narration",
                "text": text.strip(),
                "emotion": "sleepy" if is_last_page else "calm",
                "pause_after": 0.6,
            }
        )
    return lines


_WORD_AGES: dict[str, int] = {
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
}
_NUM_AGE_RE = re.compile(r"\b(\d{1,2})\s*[-\s]?\s*year[-\s]?old\b|\bage\s+(\d{1,2})\b", re.IGNORECASE)
_WORD_AGE_RE = re.compile(
    r"\b(" + "|".join(_WORD_AGES) + r")\s*[-\s]?\s*year[-\s]?old\b",
    re.IGNORECASE,
)


def infer_character_age(*texts: str) -> int | None:
    """Extract an integer character age from descriptions like '12-year-old' or 'eight-year-old'."""
    for text in texts:
        if not text:
            continue
        m = _NUM_AGE_RE.search(text)
        if m:
            raw = m.group(1) or m.group(2)
            if raw:
                return int(raw)
        mw = _WORD_AGE_RE.search(text)
        if mw:
            return _WORD_AGES.get(mw.group(1).lower())
    return None


def _apply_voice_override(base: dict, override: dict, voice_actors: dict) -> dict:
    """Merge producer-tuned voice settings from `book.json` (`metadata.character_voices`)."""
    merged = dict(base)
    actor_key = str(override.get("actor_key") or "").strip()
    if actor_key and actor_key in voice_actors:
        preset = voice_actors[actor_key]
        merged.update(preset)
        merged["name"] = base.get("name", preset.get("name", ""))
        merged["actor_key"] = actor_key
    for str_key in ("voice", "actor", "openai_voice", "gemini_voice", "description", "behavior"):
        val = override.get(str_key)
        if isinstance(val, str) and val.strip():
            merged[str_key] = val.strip()
    raw_age = override.get("age")
    if isinstance(raw_age, int | float) and not isinstance(raw_age, bool) and raw_age > 0:
        merged["age"] = int(round(raw_age))
    elif isinstance(raw_age, str) and raw_age.strip():
        merged["age"] = raw_age.strip()
    for num_key in ("speed", "pitch_semitones", "sentence_pause", "clause_pause"):
        val = override.get(num_key)
        if isinstance(val, int | float) and not isinstance(val, bool):
            merged[num_key] = round(float(val), 3)
    raw_fx = override.get("effects")
    if isinstance(raw_fx, list):
        from video_pipeline.voice_fx import normalize_effects

        with contextlib.suppress(ValueError):
            merged["effects"] = list(normalize_effects(raw_fx))
    return merged


def cast_book_characters(book: dict, voice_actors: dict) -> tuple[dict[str, dict], dict[str, str]]:
    """Assign each book character a distinct predefined voice actor, honoring series defaults and `metadata.character_voices`."""
    from video_pipeline.series import series_voice_overrides

    overrides: dict[str, dict] = {
        k.strip().lower(): v for k, v in series_voice_overrides(book).items() if isinstance(v, dict)
    }
    raw_overrides = book.get("metadata", {}).get("character_voices")
    if isinstance(raw_overrides, dict):
        for k, v in raw_overrides.items():
            if isinstance(v, dict):
                overrides[str(k).strip().lower()] = v

    characters = _extract_book_characters(book)
    used_actors: set[str] = set()
    char_to_speaker: dict[str, str] = {}
    storyteller_base = dict(voice_actors["storyteller"])
    storyteller_override = overrides.get("narrator") or overrides.get("storyteller")
    if storyteller_override:
        storyteller_base = _apply_voice_override(storyteller_base, storyteller_override, voice_actors)
        storyteller_base["name"] = "Narrator"
    cast: dict[str, dict] = {
        "storyteller": storyteller_base,
    }

    for char_name, char_desc in characters:
        ov = overrides.get(char_name.lower())
        preferred_key = str(ov.get("actor_key") or "").strip() if ov else ""
        if preferred_key and preferred_key in voice_actors and preferred_key != "storyteller":
            actor_key = preferred_key
        else:
            actor_key = _pick_actor_for_character(char_name, char_desc, voice_actors, used_actors)
        if actor_key == "storyteller":
            continue
        speaker_key = actor_key
        if speaker_key in cast:
            # Ensure every character keeps a distinct speaker key even if two share a preset base
            speaker_key = f"char_{slugify(char_name).replace('-', '_')}"
        used_actors.add(actor_key)
        char_to_speaker[char_name] = speaker_key
        base = dict(voice_actors[actor_key])
        base["name"] = char_name
        base["actor_key"] = actor_key
        if ov:
            base = _apply_voice_override(base, ov, voice_actors)
            base["name"] = char_name
        if "age" not in base:
            inferred = infer_character_age(char_desc, str(base.get("behavior") or ""))
            if inferred is not None:
                base["age"] = inferred
        if char_desc and not base.get("behavior"):
            base["behavior"] = char_desc
        cast[speaker_key] = base

    if not char_to_speaker and any(_QUOTE_RE.search(str(p.get("text", ""))) for p in book["pages"]):
        actor_key = next((k for k in _FALLBACK_ACTOR_ORDER if k in voice_actors), "storyteller")
        if actor_key != "storyteller":
            cast[actor_key] = dict(voice_actors[actor_key])
            char_to_speaker["Story Character"] = actor_key
    return cast, char_to_speaker


def build_dramatized_script(
    book: dict,
    voice_actors: dict,
    *,
    website_url: str = OFFICIAL_BOOKS_URL,
) -> dict:
    """Build a multi-character dramatized `episode_script.json` using predefined voice actors."""
    metadata = book["metadata"]
    title = metadata["title"]
    author = str(metadata.get("author") or "Giggle & Snooze").strip()
    illustrator = str(metadata.get("illustrator") or "Giggle & Snooze Studio").strip()

    cast, char_to_speaker = cast_book_characters(book, voice_actors)
    default_speaker = next(iter(char_to_speaker.values()), "storyteller")

    total_pages = len(book["pages"])
    pages_out: list[dict] = []
    for i, page in enumerate(book["pages"]):
        number = page["page_number"]
        lines = _split_page_into_lines(
            str(page["text"]),
            char_to_speaker,
            default_speaker,
            is_last_page=(i == total_pages - 1),
        )
        pages_out.append(
            {
                "page_number": number,
                "title": page.get("title", f"Page {number}"),
                "has_qa": False,
                "ffmpeg_camera": {
                    "motion": "gentle_push" if i % 2 == 0 else "slow_pan",
                    "qa_zoom_target": None,
                },
                "lines": lines,
            }
        )

    spoken_speakers = {
        line["speaker"] for p in pages_out for line in p["lines"]
    } | {"storyteller"}
    cast = {k: v for k, v in cast.items() if k in spoken_speakers}

    return {
        "book_slug": slugify(title),
        "title": title,
        "style": DRAMATIZED_STYLE,
        "aspect_ratio": "16:9",
        "resolution": [1920, 1080],
        "cast": cast,
        "credits": {
            "story_by": author,
            "planning_by": "Giggle & Snooze Studio",
            "illustration_by": illustrator,
            "music_and_sound_by": "Giggle & Snooze Sound Studio",
            "website_url": website_url,
        },
        "intro": {"lines": []},
        "pages": pages_out,
        "outro": {"lines": []},
    }


# --- Codex-directed audio drama (rich multi-character acting, feelings & pauses) ------------


def build_dramatize_prompt(
    book: dict,
    cast: dict[str, dict],
    feelings: tuple[str, ...],
) -> str:
    """Build the Codex prompt to adapt a picture book into a lively multi-voice audio drama."""
    meta = book["metadata"]
    cast_lines = [
        f"- `{role}` -> {info.get('name', role)} (actor: {info.get('actor', role)}, voice: {info.get('voice')}; {info.get('description', '')})"
        for role, info in cast.items()
    ]
    page_blocks = []
    for p in book["pages"]:
        page_blocks.append(
            f"Page {p['page_number']} ({p.get('title', '')}):\n"
            f"  Text: {p['text']}\n"
            f"  Scene: {p.get('scene_description', '')}"
        )
    allowed_feelings = ", ".join(feelings)
    age_label = meta.get("age_range") or meta.get("target_age") or "Ages 7-15"
    return (
        "You are an award-winning audio-drama director adapting an illustrated episode into a "
        "lively, natural, cinematic multi-character voice script.\n\n"
        f"Episode: {meta['title']}\n"
        f"Target audience: {age_label}\n\n"
        "Predefined voice cast (use ONLY these speaker keys):\n"
        + "\n".join(cast_lines)
        + "\n\nStory pages:\n"
        + "\n".join(page_blocks)
        + "\n\nDirection rules:\n"
        "1. ALWAYS start Page 1 with a short, warm, engaging 1-sentence Narrator (`storyteller`) "
        "line that sets the scene before the first character speaks. After that, let the characters "
        "talk like real kids, teens, and family members in snappy, natural exchanges (2–5 lines per "
        "page), using `storyteller` for brief, expressive scene bridges.\n"
        "2. Characters must talk directly to each other in their own voices—NEVER leave stiff "
        "storybook narration tags like 'called Mom.' or 'giggled Linda.' after a character spoke.\n"
        "3. Stay 100% faithful to each page's events and any real-world facts (movies, history, "
        "science): NO spoilers from later pages, NO invented fake lore or fake facts.\n"
        "4. Give EVERY line a lively, expressive `emotion` from: " + allowed_feelings + ". "
        "Avoid flat `'neutral'` on both Narrator and character lines—use `'curious'`, `'happy'`, "
        "`'excited'`, `'surprised'`, `'calm'`, or `'whisper'` so every voice sounds full of feeling.\n"
        "5. Give EVERY line a natural `pause_after` in seconds (0.45 to 1.25): natural conversational "
        "beats (0.45–0.65) for back-and-forth banter, longer beats (0.75–1.15) after questions, "
        "surprises, big reveals, or when handing off between Narrator and characters.\n"
        "6. Write natural spoken rhythm with punctuation (commas, em-dashes `—`, ellipses `...`, `!`, `?`) "
        "so the voice actors sound alive, witty, and human—never robotic or babyish.\n"
        "7. Every character who appears on a page and speaks must use their own assigned speaker key.\n\n"
        "Call `save_dramatized_script` with `{pages: [{page_number, lines: [{speaker, role, text, emotion, pause_after}]}]}` "
        "where `role` is `'narration'` for `storyteller` and `'dialogue'` for character speakers."
    )


class DramatizeTools:
    """Validating MCP tool backend for `dramatize_mcp.py`."""

    def __init__(
        self,
        book: dict,
        voice_actors: dict,
        out_path: Path,
        terms: list[str],
        feelings: tuple[str, ...],
        website_url: str = OFFICIAL_BOOKS_URL,
    ) -> None:
        self.book = book
        self.voice_actors = voice_actors
        self.out_path = Path(out_path)
        self.terms = terms
        self.feelings = feelings
        self.website_url = website_url
        self.cast, _ = cast_book_characters(book, voice_actors)
        self._saves = 0

    def save_dramatized_script(self, draft: dict) -> dict:
        self._saves += 1
        if self._saves > MAX_SAVES:
            return {"saved": False, "errors": ["maximum save attempts reached"]}

        errors: list[str] = []
        raw_pages = draft.get("pages") if isinstance(draft, dict) else None
        if not isinstance(raw_pages, list) or len(raw_pages) != len(self.book["pages"]):
            return {
                "saved": False,
                "errors": [f"pages must be a list of {len(self.book['pages'])} page objects"],
            }

        by_num = {int(p["page_number"]): p for p in self.book["pages"]}
        pages_out: list[dict] = []
        dialogue_speakers: set[str] = set()

        for i, item in enumerate(raw_pages):
            if not isinstance(item, dict):
                errors.append(f"pages[{i}]: must be an object")
                continue
            num = item.get("page_number")
            if num not in by_num:
                errors.append(f"pages[{i}]: unknown page_number {num!r}")
                continue
            lines_in = item.get("lines")
            if not isinstance(lines_in, list) or not lines_in:
                errors.append(f"page {num}: lines must be a non-empty list")
                continue
            lines_out: list[dict] = []
            for j, ln in enumerate(lines_in):
                if not isinstance(ln, dict):
                    errors.append(f"page {num} line {j}: must be an object")
                    continue
                speaker = str(ln.get("speaker", "")).strip()
                if speaker not in self.cast:
                    errors.append(
                        f"page {num} line {j}: unknown speaker {speaker!r} (allowed: {', '.join(self.cast)})"
                    )
                    continue
                role = "narration" if speaker == "storyteller" else "dialogue"
                text = str(ln.get("text", "")).strip()
                if not text:
                    errors.append(f"page {num} line {j}: text cannot be empty")
                    continue
                emotion = str(ln.get("emotion") or "neutral").strip()
                if emotion not in self.feelings:
                    errors.append(
                        f"page {num} line {j}: emotion {emotion!r} not in {self.feelings}"
                    )
                    continue
                pause = ln.get("pause_after", 0.5)
                if not isinstance(pause, int | float) or isinstance(pause, bool) or not (0.15 <= float(pause) <= 2.0):
                    errors.append(f"page {num} line {j}: pause_after must be between 0.15 and 2.0")
                    continue
                if speaker != "storyteller":
                    dialogue_speakers.add(speaker)
                lines_out.append(
                    {
                        "speaker": speaker,
                        "role": role,
                        "text": text,
                        "emotion": emotion,
                        "pause_after": round(float(pause), 2),
                    }
                )
            book_page = by_num[num]
            pages_out.append(
                {
                    "page_number": num,
                    "title": book_page.get("title", f"Page {num}"),
                    "has_qa": False,
                    "ffmpeg_camera": {
                        "motion": "gentle_push" if i % 2 == 0 else "slow_pan",
                        "qa_zoom_target": None,
                    },
                    "lines": lines_out,
                }
            )

        if len(self.cast) > 2 and len(dialogue_speakers) < 2:
            errors.append(
                "at least 2 distinct character voices must speak dialogue across the book"
            )
        if pages_out and pages_out[0]["lines"] and pages_out[0]["lines"][0]["speaker"] != "storyteller":
            errors.append(
                "page 1 must start with a brief Narrator ('storyteller') line to open the story"
            )
        if errors:
            return {"saved": False, "errors": errors[:20]}

        meta = self.book["metadata"]
        spoken = {ln["speaker"] for p in pages_out for ln in p["lines"]} | {"storyteller"}
        cast_used = {k: v for k, v in self.cast.items() if k in spoken}
        script = {
            "book_slug": slugify(meta["title"]),
            "title": meta["title"],
            "style": DRAMATIZED_STYLE,
            "aspect_ratio": "16:9",
            "resolution": [1920, 1080],
            "cast": cast_used,
            "credits": {
                "story_by": str(meta.get("author") or "Giggle & Snooze").strip(),
                "planning_by": "Giggle & Snooze Studio",
                "illustration_by": str(meta.get("illustrator") or "Giggle & Snooze Studio").strip(),
                "music_and_sound_by": "Giggle & Snooze Sound Studio",
                "website_url": self.website_url,
            },
            "intro": {"lines": []},
            "pages": pages_out,
            "outro": {"lines": []},
        }
        val_errors = validate_script(script, self.book, self.terms, None, self.feelings)
        if val_errors:
            return {"saved": False, "errors": val_errors[:20]}

        write_atomic(self.out_path, script)
        return {"saved": True, "errors": []}


def direct_dramatized_script(
    folder: BookFolder,
    book: dict,
    voice_actors: dict,
    *,
    root: Path = PROJECT_ROOT,
    terms: list[str] = (),
    feelings: tuple[str, ...] = ("neutral", "excited", "happy", "curious", "surprised", "calm", "sleepy", "whisper"),
    provider=None,
) -> dict:
    """Use Codex to direct a rich multi-character script, falling back to heuristic if unavailable."""
    try:
        binary = Path("codex") if provider is not None else codex_status()
    except AgentUnavailable:
        return build_dramatized_script(book, voice_actors)

    cast, _ = cast_book_characters(book, voice_actors)
    base_prompt = build_dramatize_prompt(book, cast, feelings)
    feedback: list[str] = []
    folder.temp_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="kiddo-dramatize-", dir=folder.temp_dir, ignore_cleanup_errors=True
    ) as tmp:
        out_path = Path(tmp) / "dramatized_script.json"
        for attempt in range(1, MAX_SAVES + 1):
            out_path.unlink(missing_ok=True)
            prompt = base_prompt
            if feedback:
                prompt += "\n\nFix these problems from your previous attempt:\n" + "\n".join(
                    f"- {err}" for err in feedback[:20]
                )
            mcp_args = [
                "-m",
                "video_pipeline.dramatize_mcp",
                "--book-json",
                str(folder.book_json),
                "--config-dir",
                str(Path(root) / "config"),
                "--out",
                str(out_path),
            ]
            command = build_codex_command(
                binary,
                sys.executable,
                mcp_args,
                {"PYTHONPATH": str(PROJECT_ROOT)},
                prompt=prompt,
            )
            stamp = time.strftime("%Y%m%d-%H%M%S")
            log = folder.build_dir / "agent" / f"{stamp}-dramatize-{attempt}.jsonl"
            result: AgentResult = (provider or run_codex)(command, log, timeout_s=TIME_LIMIT_S)
            if not out_path.exists():
                feedback = _refusals(result) or ["save_dramatized_script was not called"]
                continue
            try:
                script = json.loads(out_path.read_text(encoding="utf-8"))
            except ValueError as exc:
                feedback = [f"saved script is not valid JSON ({exc})"]
                continue
            val_errors = validate_script(script, book, list(terms), None, feelings)
            if val_errors:
                feedback = val_errors
                continue
            return script

    return build_dramatized_script(book, voice_actors)

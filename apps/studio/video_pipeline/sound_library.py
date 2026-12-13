"""Spec 007 + 034: the reusable sound & music library (`assets/sound_library/` + external
`<library>/sound_library/`), semantic matching for reuse, registration, cues, and bed rendering."""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import numpy as np
from pydantic import BaseModel, ValidationError

if TYPE_CHECKING:
    from video_pipeline.timeline import AudioSettings, Section

AUDIO_SUFFIXES = {".mp3", ".wav", ".ogg", ".flac"}
INDEX = "index.json"
GENERATED_LICENSE = "Generated (Original)"
# Licences the library accepts: CC0, Pixabay free commercial-use, and locally generated originals.
ALLOWED_LICENSES = ("CC0", "Pixabay Content License", GENERATED_LICENSE)
DEFAULT_ROOT = Path(__file__).resolve().parents[1] / "assets" / "sound_library"
SOUND_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_]{1,47}$")
_TOKEN_RE = re.compile(r"[a-z0-9]+")

# Synonym groups for semantic reuse matching across storybook moods, instruments, and actions.
_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("sleepy", "bedtime", "lullaby", "night", "slumber", "snooze", "dreamy", "dream", "calm", "quiet", "peaceful", "soothing", "soft", "gentle"),
    ("cozy", "warm", "hearth", "fireplace", "snug", "home", "indoor", "comfort", "tender"),
    ("playful", "whimsical", "bouncy", "cheerful", "happy", "bright", "silly", "fun", "lighthearted", "giggle", "pizzicato"),
    ("wonder", "magical", "magic", "sparkle", "twinkle", "starlight", "stars", "celesta", "fairy", "enchanted", "shimmer", "chime", "glimmer"),
    ("adventure", "curious", "journey", "explore", "quest", "hopeful", "outdoor", "morning", "sunny", "meadow"),
    ("forest", "woods", "woodland", "trees", "leaves", "nature", "park"),
    ("rain", "drizzle", "shower", "storm", "wet", "pitter"),
    ("water", "stream", "river", "brook", "ocean", "waves", "splash", "ripples", "pond", "sea"),
    ("wind", "breeze", "gust", "whoosh", "air", "swish", "winter"),
    ("fire", "campfire", "crackle", "flames", "embers"),
    ("piano", "keys", "felted", "upright", "keyboard"),
    ("harp", "plucked", "strings", "guitar", "acoustic", "ukulele", "lute"),
    ("music_box", "musicbox", "glockenspiel", "bells", "chimes", "marimba", "kalimba"),
    ("woodwind", "flute", "clarinet", "ocarina", "whistle"),
    ("footsteps", "steps", "walk", "walking", "tiptoe", "stomp", "trot", "patter"),
    ("door", "creak", "knock", "hinge", "wood", "tap"),
    ("bird", "birds", "chirp", "flutter", "wings", "owl", "hoot"),
    ("night_bugs", "crickets", "frogs", "cicadas"),
    ("cartoon", "pop", "boing", "bounce", "plop", "hop"),
)
_SYNONYM_MAP: dict[str, frozenset[str]] = {}
for _group in _SYNONYM_GROUPS:
    _gset = frozenset(_group)
    for _word in _group:
        _SYNONYM_MAP[_word] = _SYNONYM_MAP.get(_word, frozenset()) | _gset


class LibraryError(Exception):
    """The sound library index is missing or invalid, or a sound is unknown."""


class _Entry(BaseModel):
    file: str
    title: str
    author: str
    url: str
    kind: Literal["ambience", "music", "sfx"]
    seconds: float
    license: str | None = None
    moods: list[str] = []
    tags: list[str] = []
    energy: str | None = None
    source_prompt: str | None = None
    generator: str | None = None
    created_at: str | None = None


class _Index(BaseModel):
    license: str
    source: str | None = None
    downloaded: str | None = None
    sounds: dict[str, _Entry]


@dataclass(frozen=True)
class Sound:
    name: str
    file: Path
    kind: str
    seconds: float
    author: str
    license: str
    title: str = ""
    moods: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    energy: str | None = None
    source_prompt: str | None = None
    generator: str | None = None
    source_layer: str = "builtin"


@dataclass(frozen=True)
class Library:
    root: Path
    sounds: dict[str, Sound]
    user_root: Path | None = None

    def get(self, name: str) -> Sound:
        try:
            return self.sounds[name.lower()]
        except KeyError:
            raise LibraryError(f"unknown sound {name!r}") from None

    def by_kind(self, kind: str) -> list[Sound]:
        return sorted(
            (s for s in self.sounds.values() if s.kind == kind),
            key=lambda s: s.name,
        )


def _load_entries(root: Path, source_layer: str) -> dict[str, Sound]:
    root = Path(root)
    path = root / INDEX
    try:
        index = _Index.model_validate_json(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise LibraryError(f"sound library index not found: {path}") from None
    except (ValidationError, json.JSONDecodeError) as exc:
        raise LibraryError(f"{path}: {exc}") from None
    return {
        name.lower(): Sound(
            name=name.lower(),
            file=root / entry.file,
            kind=entry.kind,
            seconds=entry.seconds,
            author=entry.author,
            license=entry.license or index.license,
            title=entry.title,
            moods=tuple(m.lower() for m in entry.moods),
            tags=tuple(t.lower() for t in entry.tags),
            energy=entry.energy.lower() if entry.energy else None,
            source_prompt=entry.source_prompt,
            generator=entry.generator,
            source_layer=source_layer,
        )
        for name, entry in index.sounds.items()
    }


def load_library(root: Path) -> Library:
    """Read and validate `<root>/index.json`; fail fast naming the file and field."""
    root = Path(root)
    return Library(root, _load_entries(root, "builtin"))


def load_combined_library(
    builtin_root: Path = DEFAULT_ROOT,
    user_root: Path | None = None,
) -> Library:
    """Load the built-in sound library and overlay the shared external library if present."""
    builtin_root = Path(builtin_root)
    sounds = _load_entries(builtin_root, "builtin")
    resolved_user = Path(user_root) if user_root is not None else None
    if resolved_user is not None and (resolved_user / INDEX).is_file():
        sounds.update(_load_entries(resolved_user, "library"))
    return Library(builtin_root, sounds, user_root=resolved_user)


def check_library(root: Path) -> list[str]:
    """Return the library's problems: bad index, missing files, orphans, disallowed licences."""
    root = Path(root)
    try:
        lib = load_library(root)
    except LibraryError as exc:
        return [str(exc)]
    problems = [
        f"{s.name}: file {s.file.name} is missing"
        for s in lib.sounds.values()
        if not s.file.is_file()
    ]
    problems += [
        f"{s.name}: license is not CC0, Pixabay Content License, or Generated ({s.license})"
        for s in lib.sounds.values()
        if not any(ok in s.license for ok in ALLOWED_LICENSES)
    ]
    listed_resolved: set[Path] = set()
    listed_names: set[str] = set()
    for s in lib.sounds.values():
        listed_names.add(s.file.name)
        with contextlib.suppress(OSError):
            listed_resolved.add(s.file.resolve())
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in AUDIO_SUFFIXES:
            continue
        rel = p.relative_to(root).as_posix()
        try:
            resolved = p.resolve()
        except OSError:
            resolved = p
        if resolved not in listed_resolved and p.name not in listed_names:
            problems.append(f"{rel}: audio file has no index entry")
    return problems


# --- reusable library registration & semantic matching (spec 034) ---------------------------


def normalize_sound_name(raw: str) -> str:
    """Turn an arbitrary label into a valid lowercase snake_case sound name."""
    cleaned = re.sub(r"[^a-z0-9]+", "_", raw.strip().lower()).strip("_")
    cleaned = cleaned[:48].rstrip("_")
    if not SOUND_NAME_RE.fullmatch(cleaned):
        raise LibraryError(
            f"invalid sound name {raw!r}: use 2-48 lowercase letters, digits, and underscores"
        )
    return cleaned


def register_sound(
    user_root: Path,
    *,
    name: str,
    kind: Literal["ambience", "music", "sfx"],
    audio: np.ndarray,
    sample_rate: int,
    title: str,
    moods: Iterable[str] = (),
    tags: Iterable[str] = (),
    energy: str | None = None,
    source_prompt: str | None = None,
    generator: str = "procedural",
    author: str = "Giggle & Snooze Studio",
    license_text: str = GENERATED_LICENSE,
    url: str = "local://generated",
) -> Sound:
    """Atomically write an audio clip and register it in `<user_root>/index.json` for reuse."""
    import soundfile as sf

    from video_pipeline.episode_tools import write_atomic

    clean_name = normalize_sound_name(name)
    user_root = Path(user_root)
    rel_path = Path(kind) / f"{clean_name}.wav"
    audio_path = user_root / rel_path
    arr = np.asarray(audio, dtype=np.float32)
    if arr.ndim != 1 or arr.size == 0:
        raise LibraryError(f"sound {clean_name!r}: audio must be a non-empty 1D array")
    audio_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = audio_path.with_name(f".{audio_path.name}.tmp")
    try:
        sf.write(tmp_wav, arr, sample_rate, subtype="PCM_16", format="WAV")
        tmp_wav.replace(audio_path)
    finally:
        tmp_wav.unlink(missing_ok=True)

    index_path = user_root / INDEX
    if index_path.is_file():
        try:
            raw_index = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise LibraryError(f"{index_path}: {exc}") from None
    else:
        raw_index = {
            "license": GENERATED_LICENSE,
            "source": "Giggle & Snooze reusable sound library",
            "sounds": {},
        }

    seconds = round(float(arr.size) / float(sample_rate), 2)
    mood_list = sorted({m.strip().lower() for m in moods if str(m).strip()})
    tag_list = sorted({t.strip().lower() for t in tags if str(t).strip()})
    entry: dict[str, object] = {
        "file": rel_path.as_posix(),
        "title": title.strip() or clean_name.replace("_", " ").title(),
        "author": author,
        "url": url,
        "kind": kind,
        "seconds": seconds,
        "license": license_text,
        "moods": mood_list,
        "tags": tag_list,
        "generator": generator,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    if energy:
        entry["energy"] = energy.strip().lower()
    if source_prompt:
        entry["source_prompt"] = source_prompt.strip()

    raw_index.setdefault("sounds", {})[clean_name] = entry
    write_atomic(index_path, raw_index)

    return Sound(
        name=clean_name,
        file=audio_path,
        kind=kind,
        seconds=seconds,
        author=author,
        license=license_text,
        title=str(entry["title"]),
        moods=tuple(mood_list),
        tags=tuple(tag_list),
        energy=energy.strip().lower() if energy else None,
        source_prompt=source_prompt.strip() if source_prompt else None,
        generator=generator,
        source_layer="library",
    )


def _tokenize(*parts: str | Iterable[str] | None) -> set[str]:
    tokens: set[str] = set()
    for part in parts:
        if part is None:
            continue
        if isinstance(part, str):
            for tok in _TOKEN_RE.findall(part.lower()):
                if len(tok) >= 2:
                    tokens.add(tok)
        else:
            for item in part:
                if item:
                    for tok in _TOKEN_RE.findall(str(item).lower()):
                        if len(tok) >= 2:
                            tokens.add(tok)
    return tokens


def _expand_synonyms(tokens: set[str]) -> set[str]:
    expanded = set(tokens)
    for tok in tokens:
        expanded |= _SYNONYM_MAP.get(tok, frozenset())
    return expanded


def match_sounds(
    library: Library,
    kind: str,
    query: str = "",
    *,
    moods: Iterable[str] = (),
    tags: Iterable[str] = (),
    top_k: int = 5,
) -> list[tuple[Sound, float]]:
    """Score existing sounds of `kind` against `query`/`moods`/`tags` for reuse-first matching."""
    q_tokens = _tokenize(query, moods, tags)
    if not q_tokens:
        return [(s, 0.0) for s in library.by_kind(kind)[:top_k]]
    q_expanded = _expand_synonyms(q_tokens)
    scored: list[tuple[Sound, float]] = []
    for sound in library.by_kind(kind):
        s_tokens = _tokenize(
            sound.name.replace("_", " "),
            sound.title,
            sound.moods,
            sound.tags,
            sound.energy,
            sound.source_prompt,
        )
        if not s_tokens:
            continue
        s_expanded = _expand_synonyms(s_tokens)
        direct_hits = len(q_tokens & s_tokens)
        synonym_hits = len(q_expanded & s_expanded)
        direct_ratio = direct_hits / max(1, len(q_tokens))
        syn_ratio = synonym_hits / max(1, len(q_expanded | s_expanded))
        # Direct matches count heavily; synonym overlap catches close reusable variants.
        score = min(1.0, 0.72 * direct_ratio + 0.55 * syn_ratio)
        if score > 0.0:
            scored.append((sound, round(score, 4)))
    scored.sort(key=lambda item: (-item[1], item[0].name))
    return scored[:top_k]


# --- cues and bed mixing (spec 007 FR-3 + spec 034 music & ducking) -------------------------


@dataclass(frozen=True)
class Cue:
    """One sound playing from `start` to `end` seconds of the final video."""

    sound: Sound
    start: float
    end: float
    gain_db: float = 0.0


@dataclass(frozen=True)
class RenderedBeds:
    """Separated mono float64 beds so music & ambience can duck under voices while SFX stays crisp."""

    music: np.ndarray
    ambience: np.ndarray
    sfx: np.ndarray


def _block(script: dict, section: str) -> dict:
    if section in ("intro", "cover-open", "logo-open"):
        return script["intro"]
    if section in ("outro", "credits"):
        return script["outro"]
    number = int(section.removeprefix("page-"))
    return next(p for p in script["pages"] if p["page_number"] == number)


def _names(script: dict, section: str, previous: list[str]) -> list[str]:
    if section == "back-cover":
        return previous  # the back cover keeps what the last page had
    return [n.lower() for n in _block(script, section).get("ambience", [])]


def _music_name(script: dict, section: str, previous: str | None) -> str | None:
    if section == "back-cover":
        return previous
    raw = _block(script, section).get("music")
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower()
    return None


def ambience_problems(script: dict, library: Library) -> list[str]:
    """One line per `ambience`, `music`, or `sfx_cues` sound name that is not in the library."""
    blocks = [
        ("intro", script["intro"]),
        *[(f"page {p['page_number']}", p) for p in script["pages"]],
        ("outro", script["outro"]),
    ]
    out = [
        f"{where}: unknown sound {name!r}"
        for where, block in blocks
        for name in block.get("ambience", [])
        if name.lower() not in library.sounds
    ]
    for where, block in blocks:
        music = block.get("music")
        if isinstance(music, str) and music.strip() and music.strip().lower() not in library.sounds:
            out.append(f"{where}: unknown music sound {music!r}")
        for cue in block.get("sfx_cues", []):
            if not isinstance(cue, dict):
                continue
            name = str(cue.get("sound", "")).strip()
            if name and name.lower() not in library.sounds:
                out.append(f"{where}: unknown sfx_cue sound {name!r}")
    return out


def _sfx_cue_start(
    cue: dict,
    section_start: float,
    section_end: float,
    timing: dict | None,
    lead_in: float,
) -> float:
    """Resolve a timed spot SFX cue's start time in seconds on the episode timeline."""
    offset = float(cue.get("offset_s", 0.0))
    if "line" in cue and isinstance(cue["line"], int) and timing and timing.get("lines"):
        idx = cue["line"]
        lines = timing["lines"]
        if 0 <= idx < len(lines):
            return max(section_start, section_start + lead_in + float(lines[idx]["start"]) + offset)
    if "at_s" in cue:
        return max(section_start, section_start + lead_in + float(cue["at_s"]) + offset)
    if "at_fraction" in cue:
        frac = min(max(float(cue["at_fraction"]), 0.0), 1.0)
        return section_start + (section_end - section_start) * frac + offset
    return max(section_start, section_start + lead_in + offset)


def build_cues(
    script: dict,
    sections: list[Section],
    times: list[tuple[float, float]],
    library: Library,
    *,
    timings: dict[str, dict] | None = None,
    lead_in: float = 0.0,
) -> list[Cue]:
    """Cues for the episode: a loopable sound (`ambience` or `music`) on consecutive sections
    merges into one continuous cue (AC-2.4); an `sfx` in `ambience` plays once at each page's
    start (AC-2.6); entries in `sfx_cues` play at exact line-synced or timed moments."""
    cues: list[Cue] = []
    open_runs: dict[str, int] = {}  # loopable name -> index in cues
    open_music: tuple[str, int] | None = None
    previous: list[str] = []
    previous_music: str | None = None
    for section, (start, end) in zip(sections, times, strict=True):
        names = _names(script, section.name, previous)
        previous = names
        for name in list(open_runs):
            if name not in names:
                del open_runs[name]
        for name in dict.fromkeys(names):
            sound = library.get(name)
            if sound.kind == "sfx":
                cues.append(Cue(sound, start, end))
            elif name in open_runs:
                old = cues[open_runs[name]]
                cues[open_runs[name]] = Cue(old.sound, old.start, end)
            else:
                open_runs[name] = len(cues)
                cues.append(Cue(sound, start, end))

        music_name = _music_name(script, section.name, previous_music)
        previous_music = music_name
        if music_name is None:
            open_music = None
        else:
            sound = library.get(music_name)
            if open_music is not None and open_music[0] == music_name:
                idx = open_music[1]
                old = cues[idx]
                cues[idx] = Cue(old.sound, old.start, end)
            else:
                open_music = (music_name, len(cues))
                cues.append(Cue(sound, start, end))

        if section.name != "back-cover":
            block = _block(script, section.name)
            sec_timing = (timings or {}).get(section.track or section.name)
            for spot in block.get("sfx_cues", []):
                if not isinstance(spot, dict) or not spot.get("sound"):
                    continue
                sound = library.get(str(spot["sound"]))
                cue_start = _sfx_cue_start(spot, start, end, sec_timing, lead_in)
                if cue_start < end:
                    cues.append(Cue(sound, cue_start, end, gain_db=float(spot.get("gain_db", 0.0))))
    return cues


def decode_sound(sound: Sound, sample_rate: int) -> np.ndarray:
    """The sound file as mono float32 at `sample_rate`; failures name the sound."""
    from video_pipeline import frames  # lazy: frames pulls in the TTS-side modules

    try:
        return frames._decode_with_ffmpeg(sound.file, sample_rate)
    except frames.SoundError as exc:
        raise LibraryError(f"sound {sound.name!r}: {exc}") from None


def loop_fill(sound: np.ndarray, n: int, xf: int) -> np.ndarray:
    """`sound` repeated to exactly n samples, crossfading xf samples at each join."""
    if len(sound) >= n:
        return sound[:n].astype(np.float64)
    if len(sound) == 0:
        return np.zeros(n)
    xf = max(0, min(xf, len(sound) // 2))
    ramp = np.linspace(0.0, 1.0, xf)
    out = np.empty(n)
    out[: len(sound)] = sound
    pos = len(sound)
    while pos < n:
        out[pos - xf : pos] = out[pos - xf : pos] * (1 - ramp) + sound[:xf] * ramp
        take = min(len(sound) - xf, n - pos)
        out[pos : pos + take] = sound[xf : xf + take]
        pos += take
    return out


REFERENCE_VOICE_DBFS = -20.0  # nominal speech RMS; cue levels are "dB below the voices"
LOOP_PEAK_CEILING_DBFS = -14.0
MUSIC_PEAK_CEILING_DBFS = -12.0
SFX_PEAK_CEILING_DBFS = -8.0


def normalize_sound(
    data: np.ndarray, target_rms_db: float, peak_ceiling_db: float, max_boost_db: float = 36.0
) -> np.ndarray:
    """`data` scaled to `target_rms_db` RMS, boosted by at most `max_boost_db`. The ceiling gain
    uses the 99.9th percentile of |x|, so a rare spike or sparse transient does not decide the
    level; the output is then hard-limited to twice the ceiling (about +6 dB), so every sample
    stays at or below `peak_ceiling_db` + 6 dB. Silence is returned unchanged."""
    x = np.asarray(data, dtype=np.float64)
    peak = float(np.percentile(np.abs(x), 99.9)) if len(x) else 0.0
    # The RMS ignores spikes beyond twice that peak, which the output limiter removes anyway.
    rms = float(np.sqrt(np.mean(np.square(np.clip(x, -2 * peak, 2 * peak))))) if len(x) else 0.0
    if rms < 1e-9 or peak < 1e-9:
        return x
    ceiling = 10 ** (peak_ceiling_db / 20)
    gain = min(10 ** (target_rms_db / 20) / rms, 10 ** (max_boost_db / 20), ceiling / peak)
    return np.clip(x * gain, -2 * ceiling, 2 * ceiling)


def _normalized(kind: str, data: np.ndarray, audio: AudioSettings) -> np.ndarray:
    """The decoded sound at its cue level (`sfx`, `music`, or `ambience`)."""
    if kind == "sfx":
        target, ceiling = REFERENCE_VOICE_DBFS + audio.sfx_gain_db, SFX_PEAK_CEILING_DBFS
    elif kind == "music":
        music_gain = getattr(audio, "music_gain_db", audio.ambience_gain_db)
        target, ceiling = REFERENCE_VOICE_DBFS + music_gain, MUSIC_PEAK_CEILING_DBFS
    else:
        target, ceiling = REFERENCE_VOICE_DBFS + audio.ambience_gain_db, LOOP_PEAK_CEILING_DBFS
    return normalize_sound(data, target, ceiling)


def render_beds(
    cues: list[Cue],
    decoded: dict[str, np.ndarray],
    length: int,
    sample_rate: int,
    audio: AudioSettings,
) -> RenderedBeds:
    """Render separate mono float64 beds for music, ambience, and spot SFX.

    Loopable cues fade in and out centred on their boundaries (so neighbours crossfade);
    `music` uses `music_fade` (with a gentle fade-in/out at episode edges), `ambience` uses
    `ambience_fade`, and `sfx` plays once from its start (cut with a 0.1 s fade if its section
    ends first).
    """
    music_bed = np.zeros(length)
    ambience_bed = np.zeros(length)
    sfx_bed = np.zeros(length)
    amb_fade = max(1, round(audio.ambience_fade * sample_rate))
    music_fade = max(1, round(getattr(audio, "music_fade", audio.ambience_fade) * sample_rate))
    xf = round(audio.loop_crossfade * sample_rate)

    for cue in cues:
        data = _normalized(cue.sound.kind, decoded[cue.sound.name], audio)
        if cue.gain_db:
            data = data * (10 ** (cue.gain_db / 20.0))
        start = round(cue.start * sample_rate)
        end = min(length, round(cue.end * sample_rate))
        if end <= start:
            continue
        if cue.sound.kind == "sfx":
            tail = min(len(data), end - start)
            piece = data[:tail].copy()
            ramp = min(tail, round(0.1 * sample_rate))
            if tail < len(data) and ramp:  # cut short by the section, so fade the cut
                piece[-ramp:] *= np.linspace(1.0, 0.0, ramp)
            sfx_bed[start : start + tail] += piece
            continue
        fade = music_fade if cue.sound.kind == "music" else amb_fade
        half = fade // 2
        rise_from = start - half if start > 0 else start
        fall_to = end + half if end < length else end
        lo, hi = max(0, rise_from), min(length, fall_to)
        t = np.arange(lo, hi)
        env = np.clip((t - rise_from) / fade, 0, 1) * np.clip((fall_to - t) / fade, 0, 1)
        if cue.sound.kind == "music":
            # Gentle fade-in at episode start and fade-out at episode end so music never pops.
            if start == 0 and hi > lo:
                edge_in = min(hi - lo, max(1, music_fade // 2))
                env[:edge_in] *= np.linspace(0.0, 1.0, edge_in)
            if end == length and hi > lo:
                edge_out = min(hi - lo, music_fade)
                env[-edge_out:] *= np.linspace(1.0, 0.0, edge_out)
            music_bed[lo:hi] += loop_fill(data, hi - lo, xf) * env
        else:
            ambience_bed[lo:hi] += loop_fill(data, hi - lo, xf) * env
    return RenderedBeds(music=music_bed, ambience=ambience_bed, sfx=sfx_bed)


def render_bed(
    cues: list[Cue],
    decoded: dict[str, np.ndarray],
    length: int,
    sample_rate: int,
    audio: AudioSettings,
) -> np.ndarray:
    """Combined mono float64 bed of `length` samples (music + ambience + sfx)."""
    beds = render_beds(cues, decoded, length, sample_rate, audio)
    return beds.music + beds.ambience + beds.sfx


def _resolve_user_root(args: argparse.Namespace) -> Path | None:
    if getattr(args, "user_root", None) is not None:
        return Path(args.user_root)
    if getattr(args, "books_dir", None) is not None:
        from video_pipeline.library import normalize_books_dir, sound_library_dir_for

        return sound_library_dir_for(normalize_books_dir(args.books_dir))
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sound_library")
    parser.add_argument("command", choices=["list", "check", "search", "generate", "seed"])
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--user-root", type=Path, default=None)
    parser.add_argument("--books-dir", type=Path, default=None)
    parser.add_argument("--query", default="")
    parser.add_argument("--kind", choices=["ambience", "music", "sfx"], default=None)
    parser.add_argument("--name", default=None)
    parser.add_argument("--prompt", default="")
    parser.add_argument("--title", default="")
    parser.add_argument("--moods", default="")
    parser.add_argument("--tags", default="")
    parser.add_argument("--seconds", type=float, default=None)
    parser.add_argument("--backend", choices=["auto", "procedural", "musicgen"], default="auto")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    user_root = _resolve_user_root(args)

    if args.command == "check":
        problems = check_library(args.root)
        if user_root is not None and (user_root / INDEX).is_file():
            problems += [f"[library] {p}" for p in check_library(user_root)]
        for line in problems:
            print(line)
        print("ok" if not problems else f"{len(problems)} problem(s)")
        return 1 if problems else 0

    if args.command == "generate":
        from video_pipeline.sound_gen import generate_and_register

        if not args.name or not args.kind or not args.prompt:
            print("generate requires --name, --kind, and --prompt", file=sys.stderr)
            return 2
        target_root = user_root or _default_user_library_root()
        moods = [m.strip() for m in args.moods.split(",") if m.strip()]
        tags = [t.strip() for t in args.tags.split(",") if t.strip()]
        sound = generate_and_register(
            target_root,
            name=args.name,
            kind=args.kind,
            prompt=args.prompt,
            title=args.title or args.name.replace("_", " ").title(),
            moods=moods,
            tags=tags,
            seconds=args.seconds,
            backend=args.backend,
        )
        print(f"generated {sound.name} ({sound.kind}, {sound.seconds:.1f}s) -> {sound.file}")
        return 0

    if args.command == "seed":
        from video_pipeline.sound_gen import seed_starter_library

        target_root = user_root or _default_user_library_root()
        created = seed_starter_library(target_root, backend=args.backend, force=args.force)
        print(f"seeded {len(created)} sound(s) in {target_root}")
        for s in created:
            print(f"  + {s.name:24} {s.kind:9} {s.seconds:5.1f}s")
        return 0

    try:
        lib = load_combined_library(args.root, user_root)
    except LibraryError as exc:
        print(exc, file=sys.stderr)
        return 1

    if args.command == "search":
        kind = args.kind or "music"
        matches = match_sounds(lib, kind, args.query)
        for sound, score in matches:
            print(f"{score:0.2f}  {sound.name:24} {sound.kind:9} {sound.seconds:6.1f}s  [{sound.source_layer}]")
        return 0

    for s in sorted(lib.sounds.values(), key=lambda s: (s.kind, s.name)):
        if args.kind and s.kind != args.kind:
            continue
        tags_str = ",".join(s.moods or s.tags)
        extra = f"  ({tags_str})" if tags_str else ""
        print(f"{s.name:24} {s.kind:9} {s.seconds:7.1f}s  {s.author}{extra}")
    return 0


def _default_user_library_root() -> Path:
    from video_pipeline.library import resolve_books_dir, sound_library_dir_for

    return sound_library_dir_for(resolve_books_dir())


if __name__ == "__main__":
    raise SystemExit(main())

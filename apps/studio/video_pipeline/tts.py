"""Voice synthesis engines (Kokoro local ONNX, OpenAI gpt-4o-mini-tts, Gemini TTS) and FFmpeg
delivery adjustments.

All engines standardize on American English (`en-US`) 24 kHz mono float32 audio so every cast
member speaks in a consistent accent without mixing regional phonemizers.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import numpy as np

DOWNLOAD_HINT = "run: uv run python -m video_pipeline.synthesize_voices download"

VALID_TTS_ENGINES = ("kokoro", "openai", "gemini", "auto")
OPENAI_TTS_URL = "https://api.openai.com/v1/audio/speech"
OPENAI_TTS_MODEL = "gpt-4o-mini-tts"
GEMINI_TTS_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_TTS_MODEL = "gemini-2.5-flash-preview-tts"
CLOUD_TTS_TIMEOUT_S = 120

# Default en-US voice mappings from Kokoro voice / actor_key to expressive cloud voices
OPENAI_VOICE_MAP: dict[str, str] = {
    "storyteller": "sage",
    "am_adam": "sage",
    "af_heart": "sage",
    "bm_george": "sage",
    "char_hero_boy": "verse",
    "kid_williams": "verse",
    "am_puck": "verse",
    "am_michael": "verse",
    "am_liam": "verse",
    "char_hero_girl": "coral",
    "kid_linda": "coral",
    "af_bella": "coral",
    "af_jessica": "coral",
    "char_playful": "shimmer",
    "kid_leo": "shimmer",
    "af_sky": "shimmer",
    "char_little": "ballad",
    "kid_mia": "ballad",
    "char_gentle_adult": "nova",
    "af_kore": "nova",
    "af_nicole": "nova",
    "af_nova": "nova",
    "af_sarah": "nova",
    "char_elder": "ash",
    "dad_blend": "ash",
    "am_eric": "ash",
    "am_onyx": "ash",
    "char_gruff": "onyx",
    "am_fenrir": "onyx",
    "char_magical": "alloy",
}

GEMINI_VOICE_MAP: dict[str, str] = {
    "storyteller": "Sulafat",
    "am_adam": "Sulafat",
    "af_heart": "Sulafat",
    "bm_george": "Sulafat",
    "char_hero_boy": "Puck",
    "kid_williams": "Puck",
    "am_puck": "Puck",
    "am_michael": "Puck",
    "am_liam": "Puck",
    "char_hero_girl": "Aoede",
    "kid_linda": "Aoede",
    "af_bella": "Aoede",
    "af_jessica": "Aoede",
    "char_playful": "Zephyr",
    "kid_leo": "Zephyr",
    "af_sky": "Zephyr",
    "char_little": "Leda",
    "kid_mia": "Leda",
    "char_gentle_adult": "Kore",
    "af_kore": "Kore",
    "af_nicole": "Kore",
    "af_nova": "Kore",
    "af_sarah": "Kore",
    "char_elder": "Charon",
    "dad_blend": "Charon",
    "am_eric": "Charon",
    "am_onyx": "Charon",
    "char_gruff": "Fenrir",
    "am_fenrir": "Fenrir",
    "char_magical": "Vindemiatrix",
}

_EMOTION_DIRECTIONS: dict[str, str] = {
    "neutral": "warm, relaxed, natural conversational tone",
    "excited": "genuinely excited, animated, bright rising energy and lively rhythm",
    "happy": "smiling, warm, cheerful and upbeat",
    "curious": "inquisitive, engaged, slight upward inflection and thoughtful pauses",
    "surprised": "genuine startled surprise with a natural quick intake of breath",
    "calm": "calm, unhurried, reassuring and grounded with gentle pauses",
    "sleepy": "soft, cozy, drowsy and slow bedtime cadence",
    "whisper": "hushed, secretive stage whisper—intimate, quiet, breathy and close to the mic",
}

_BEAT_SPLIT_RE = re.compile(r"(\.\.\.|…|—|\s--\s)")


@dataclass(frozen=True)
class ModelSettings:
    repo: str
    revision: str


class VoiceUnavailable(Exception):
    """The voice engine or model/API key is not installed, downloaded, or configured."""


class PitchShiftError(Exception):
    """FFmpeg could not apply the pitch lift."""


def pitch_ratio(semitones: float) -> float:
    return 2 ** (semitones / 12)


def pitch_filter(semitones: float, sample_rate: int) -> str:
    """Raise pitch by `semitones` and restore the original duration (AC-2.2)."""
    ratio = pitch_ratio(semitones)
    return f"asetrate={round(sample_rate * ratio)},aresample={sample_rate},atempo={1 / ratio:.6f}"


def voice_filter(
    semitones: float, sample_rate: int, speed: float = 1.0, gain_db: float = 0.0
) -> str:
    """The role's pitch lift plus a feeling's speed and loudness in one chain (spec 017 FR-3).

    With speed 1 and no gain it is exactly `pitch_filter`, so neutral lines are unchanged."""
    if speed == 1 and gain_db == 0:
        return pitch_filter(semitones, sample_rate)
    ratio = pitch_ratio(semitones)
    chain = (
        f"asetrate={round(sample_rate * ratio)},aresample={sample_rate},atempo={speed / ratio:.6f}"
    )
    return chain + (f",volume={gain_db:g}dB" if gain_db else "")


def formant_preserving_filter(
    semitones: float, sample_rate: int, speed: float = 1.0, gain_db: float = 0.0
) -> str:
    """Formant-preserving pitch + tempo shift using FFmpeg `rubberband` (avoids chipmunk timbre)."""
    _ = sample_rate
    ratio = pitch_ratio(semitones)
    chain = f"rubberband=pitch={ratio:.6f}:tempo={speed:.6f}:formant=preserved"
    return chain + (f",volume={gain_db:g}dB" if gain_db else "")


@functools.lru_cache(maxsize=1)
def has_rubberband() -> bool:
    """True when the local FFmpeg build includes the `rubberband` audio filter."""
    try:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return "rubberband" in (res.stdout or "")


def pitch_shift(
    audio: np.ndarray,
    sample_rate: int,
    semitones: float,
    speed: float = 1.0,
    gain_db: float = 0.0,
    *,
    preserve_formants: bool = False,
) -> np.ndarray:
    if semitones == 0 and speed == 1 and gain_db == 0:
        return audio
    if semitones == 0 and speed == 1:
        gain = float(10.0 ** (gain_db / 20.0))
        return np.clip(audio.astype(np.float32) * gain, -1.0, 1.0)
    af = (
        formant_preserving_filter(semitones, sample_rate, speed, gain_db)
        if preserve_formants and semitones != 0 and has_rubberband()
        else voice_filter(semitones, sample_rate, speed, gain_db)
    )
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "f32le",
        "-ar",
        str(sample_rate),
        "-ac",
        "1",
        "-i",
        "pipe:0",
        "-af",
        af,
        "-f",
        "f32le",
        "-ar",
        str(sample_rate),
        "-ac",
        "1",
        "pipe:1",
    ]
    try:
        result = subprocess.run(
            command, input=audio.astype("<f4").tobytes(), capture_output=True, check=True
        )
    except FileNotFoundError:
        raise PitchShiftError("ffmpeg not found; install FFmpeg and add it to PATH") from None
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or b"").decode(errors="replace").strip()
        raise PitchShiftError(f"ffmpeg pitch shift failed: {detail}") from None
    return np.frombuffer(result.stdout, dtype="<f4").astype(np.float32)


MODEL_FILES = {
    "kokoro-v1.0.onnx": "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5",
    "voices-v1.0.bin": "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
}


def model_folder(settings: ModelSettings) -> Path:
    base = Path(os.environ.get("KIDDO_MODELS_DIR", Path.home() / ".cache/kiddo/models"))
    return base / settings.revision


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def download_model(settings: ModelSettings) -> None:
    folder = model_folder(settings)
    folder.mkdir(parents=True, exist_ok=True)
    for name, digest in MODEL_FILES.items():
        target = folder / name
        if target.is_file() and checksum(target) == digest:
            continue
        url = f"https://github.com/{settings.repo}/releases/download/{settings.revision}/{name}"
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
            partial = Path(tmp.name)
        try:
            with urllib.request.urlopen(url, timeout=120) as response, partial.open("wb") as out:
                shutil.copyfileobj(response, out)
            if checksum(partial) != digest:
                raise VoiceUnavailable(f"incorrect checksum for {name}; {DOWNLOAD_HINT}")
            partial.replace(target)
        finally:
            partial.unlink(missing_ok=True)


def _resolve_voice(model, voice: str, blends: dict[str, dict[str, float]]):
    recipe = blends.get(voice)
    if not recipe:
        return voice
    mix = None
    for name, weight in recipe.items():
        style = model.get_voice_style(name)
        mix = style * float(weight) if mix is None else mix + style * float(weight)
    if mix is None:
        raise VoiceUnavailable(f"voice blend {voice!r} has no components")
    return mix.astype(np.float32)


def split_beat_segments(text: str) -> list[tuple[str, float]]:
    """Split text on explicit dramatic pauses (`...`, `…`, `—`, ` -- `) into `(segment, pause_s)`
    pairs so Kokoro pauses naturally on dramatic beats instead of rushing straight through them."""
    parts = _BEAT_SPLIT_RE.split(text)
    if len(parts) == 1:
        return [(text, 0.0)]
    out: list[tuple[str, float]] = []
    i = 0
    while i < len(parts):
        seg = parts[i].strip()
        pause = 0.0
        if i + 1 < len(parts):
            marker = parts[i + 1]
            pause = 0.36 if ("..." in marker or "…" in marker) else 0.22
        if seg:
            out.append((seg, pause))
        i += 2
    if out:
        last_seg, _ = out[-1]
        out[-1] = (last_seg, 0.0)
    return out or [(text, 0.0)]


def _soft_edge(audio: np.ndarray, sample_rate: int, fade_ms: float = 8.0) -> np.ndarray:
    n = min(len(audio) // 2, max(1, int(sample_rate * fade_ms / 1000.0)))
    if n <= 1:
        return audio
    out = audio.astype(np.float32, copy=True)
    ramp = 0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, n, dtype=np.float32))
    out[:n] *= ramp
    out[-n:] *= ramp[::-1]
    return out


def age_voice_direction(age: int | str | None) -> str:
    """Translate a character's age into concrete vocal-age acting direction for expressive TTS."""
    if age is None or age == "":
        return ""
    if isinstance(age, str):
        stripped = age.strip()
        if not stripped:
            return ""
        if stripped.isdigit():
            age_num: int | None = int(stripped)
        else:
            return f"Match the vocal age and maturity of a {stripped} character."
    elif isinstance(age, int | float) and not isinstance(age, bool):
        age_num = int(round(age))
    else:
        return ""
    if age_num <= 0:
        return ""
    if age_num <= 6:
        return (
            f"Voice age: sound like a young {age_num}-year-old child with a bright, innocent, "
            "higher-pitched little-kid voice and playful cadence—never adult-sounding."
        )
    if age_num <= 10:
        return (
            f"Voice age: sound like an {age_num}-year-old elementary-school kid with a clear, "
            "youthful, energetic child voice—never adult-sounding."
        )
    if age_num <= 14:
        return (
            f"Voice age: sound like a {age_num}-year-old middle-schooler (preteen/young teen) "
            "with a lively, natural, relatable youthful voice—neither babyish nor adult."
        )
    if age_num <= 19:
        return (
            f"Voice age: sound like a {age_num}-year-old teenager with a fresh, casual teen voice."
        )
    if age_num <= 59:
        return (
            f"Voice age: sound like a {age_num}-year-old adult with a mature, grounded, natural "
            "grown-up voice."
        )
    return (
        f"Voice age: sound like a warm {age_num}-year-old older adult/elder with a seasoned, "
        "unhurried storytelling voice."
    )


def build_acting_instructions(
    emotion: str = "neutral",
    *,
    role_description: str = "",
    speaker_name: str = "",
    age: int | str | None = None,
    behavior: str = "",
) -> str:
    """Build natural American English (en-US) voice-acting instructions for cloud expressive TTS."""
    feeling = _EMOTION_DIRECTIONS.get(str(emotion or "neutral").lower(), _EMOTION_DIRECTIONS["neutral"])
    parts = [
        "Speak in natural, conversational American English (en-US) like a real voice actor in an audio drama—never flat, rushed, or robotic.",
        "Use natural human phrasing, gentle breaths, expressive intonation, and brief authentic pauses at commas, dashes, and ellipses.",
    ]
    age_cue = age_voice_direction(age)
    if age_cue:
        parts.append(age_cue)
    profile = behavior.strip() or role_description.strip()
    if speaker_name or profile:
        who = f"{speaker_name}: {profile}".strip(": ").strip()
        parts.append(f"Character voice: {who}.")
    parts.append(f"Delivery for this line: {feeling}.")
    return " ".join(parts)


def resolve_openai_voice(voice: str, *, actor_key: str = "", explicit: str = "") -> str:
    if explicit and explicit.strip():
        return explicit.strip().lower()
    for key in (voice, actor_key):
        clean = str(key or "").strip().lower()
        if clean in OPENAI_VOICE_MAP:
            return OPENAI_VOICE_MAP[clean]
    return "sage"


def resolve_gemini_voice(voice: str, *, actor_key: str = "", explicit: str = "") -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    for key in (voice, actor_key):
        clean = str(key or "").strip().lower()
        if clean in GEMINI_VOICE_MAP:
            return GEMINI_VOICE_MAP[clean]
    return "Sulafat"


def _env_or_dotenv(key: str) -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    from video_pipeline.library import MONOREPO_ROOT, PROJECT_ROOT, _dotenv_value

    found = _dotenv_value(
        key,
        (
            PROJECT_ROOT / ".env.local",
            PROJECT_ROOT / ".env",
            MONOREPO_ROOT / ".env.local",
            MONOREPO_ROOT / ".env",
        ),
    )
    return found[0] if found else ""


def resolve_tts_engine(requested: str | None = None, *, config_default: str = "kokoro") -> str:
    """Resolve active TTS engine: CLI/explicit > `TTS_ENGINE` env > config default (`kokoro`).

    `"auto"` picks `"openai"` if `OPENAI_API_KEY` is set, else `"gemini"` if `GEMINI_API_KEY` is
    set, else `"kokoro"`.
    """
    raw = (requested or _env_or_dotenv("TTS_ENGINE") or config_default or "kokoro").strip().lower()
    if raw not in VALID_TTS_ENGINES:
        raise VoiceUnavailable(
            f"unknown TTS engine {raw!r} (allowed: {', '.join(VALID_TTS_ENGINES)})"
        )
    if raw == "auto":
        if _env_or_dotenv("OPENAI_API_KEY"):
            return "openai"
        if _env_or_dotenv("GEMINI_API_KEY"):
            return "gemini"
        return "kokoro"
    return raw


class KokoroVoice:
    sample_rate = 24000
    is_expressive_cloud = False

    def __init__(
        self, settings: ModelSettings, voice_blends: dict[str, dict[str, float]] | None = None
    ) -> None:
        try:
            import onnxruntime as ort
            from kokoro_onnx import Kokoro
        except ImportError as exc:
            raise VoiceUnavailable(f"Kokoro runtime unavailable ({exc}); run uv sync") from exc
        folder = model_folder(settings)
        try:
            options = ort.SessionOptions()
            options.intra_op_num_threads = min(4, os.cpu_count() or 1)
            session = ort.InferenceSession(
                str(folder / "kokoro-v1.0.onnx"), options, providers=["CPUExecutionProvider"]
            )
            self._model = Kokoro.from_session(session, str(folder / "voices-v1.0.bin"))
        except Exception as exc:
            raise VoiceUnavailable(
                f"cannot load Kokoro from {folder}: {exc}; {DOWNLOAD_HINT}"
            ) from exc
        self._voice_blends = voice_blends or {}

    def synthesize(
        self,
        text: str,
        voice: str,
        seed: int,
        speed: float = 1.0,
        sentence_pause: float = 0.25,
        clause_pause: float = 0.1,
        **_extra,
    ) -> np.ndarray:
        _ = seed
        resolved = _resolve_voice(self._model, voice, self._voice_blends)
        segments = split_beat_segments(text)
        if len(segments) == 1:
            audio, _ = self._model.create(
                segments[0][0],
                voice=resolved,
                lang="en-us",
                speed=speed,
                trim=False,
                sentence_pause=sentence_pause,
                clause_pause=clause_pause,
            )
            return audio
        pieces: list[np.ndarray] = []
        for seg_text, pause_s in segments:
            chunk, _ = self._model.create(
                seg_text,
                voice=resolved,
                lang="en-us",
                speed=speed,
                trim=False,
                sentence_pause=sentence_pause,
                clause_pause=clause_pause,
            )
            if len(chunk):
                pieces.append(_soft_edge(chunk, self.sample_rate))
            if pause_s > 0:
                pieces.append(np.zeros(int(round(pause_s * self.sample_rate)), dtype=np.float32))
        return np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)


class OpenAIVoice:
    """Expressive American English TTS via OpenAI `gpt-4o-mini-tts` (24 kHz mono PCM)."""

    sample_rate = 24000
    is_expressive_cloud = True

    def __init__(
        self,
        api_key: str | None = None,
        *,
        model: str = OPENAI_TTS_MODEL,
        timeout_s: int = CLOUD_TTS_TIMEOUT_S,
    ) -> None:
        key = (api_key or _env_or_dotenv("OPENAI_API_KEY")).strip()
        if not key:
            raise VoiceUnavailable(
                "OPENAI_API_KEY is not set; set OPENAI_API_KEY in environment or .env to use OpenAI TTS."
            )
        self._api_key = key
        self._model = model
        self._timeout_s = timeout_s

    def synthesize(
        self,
        text: str,
        voice: str,
        seed: int = 0,
        speed: float = 1.0,
        sentence_pause: float = 0.25,
        clause_pause: float = 0.1,
        *,
        emotion: str = "neutral",
        instructions: str = "",
        actor_key: str = "",
        voice_override: str = "",
        speaker_name: str = "",
        role_description: str = "",
        age: int | str | None = None,
        behavior: str = "",
    ) -> np.ndarray:
        _ = (seed, sentence_pause, clause_pause)
        oa_voice = resolve_openai_voice(voice, actor_key=actor_key, explicit=voice_override)
        prompt_inst = instructions or build_acting_instructions(
            emotion,
            role_description=role_description,
            speaker_name=speaker_name,
            age=age,
            behavior=behavior,
        )
        payload = {
            "model": self._model,
            "voice": oa_voice,
            "input": text,
            "instructions": prompt_inst,
            "response_format": "pcm",
            "speed": max(0.75, min(1.25, float(speed))),
        }
        req = urllib.request.Request(
            OPENAI_TTS_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_s) as resp:
                pcm_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"OpenAI TTS HTTP {exc.code}: {body[:300]}") from None
        except urllib.error.URLError as exc:
            raise RuntimeError(f"OpenAI TTS connection error: {exc.reason}") from None
        if not pcm_bytes:
            raise RuntimeError("OpenAI TTS returned empty audio")
        pcm = np.frombuffer(pcm_bytes, dtype="<i2")
        return (pcm.astype(np.float32) / 32768.0).copy()


def _parse_retry_delay_seconds(body: str, *, default: float = 15.0) -> float:
    """Extract Google API `retryDelay` (e.g. '42s' or '12.5s') from a 429 error body."""
    match = re.search(r'"retryDelay"\s*:\s*"([0-9]+(?:\.[0-9]+)?)s"', body)
    if match:
        return max(1.0, float(match.group(1)) + 1.5)
    match_text = re.search(r"retry in\s+([0-9]+(?:\.[0-9]+)?)s", body, re.IGNORECASE)
    if match_text:
        return max(1.0, float(match_text.group(1)) + 1.5)
    return default


class GeminiVoice:
    """Expressive American English TTS via Gemini `gemini-2.5-flash-preview-tts` (24 kHz mono PCM)."""

    sample_rate = 24000
    is_expressive_cloud = True

    def __init__(
        self,
        api_key: str | None = None,
        *,
        model: str | None = None,
        timeout_s: int = CLOUD_TTS_TIMEOUT_S,
    ) -> None:
        key = (api_key or _env_or_dotenv("GEMINI_API_KEY")).strip()
        if not key:
            raise VoiceUnavailable(
                "GEMINI_API_KEY is not set; set GEMINI_API_KEY in environment or .env to use Gemini TTS."
            )
        self._api_key = key
        self._model = (model or _env_or_dotenv("GEMINI_TTS_MODEL") or GEMINI_TTS_MODEL).strip()
        self._timeout_s = timeout_s

    def synthesize(
        self,
        text: str,
        voice: str,
        seed: int = 0,
        speed: float = 1.0,
        sentence_pause: float = 0.25,
        clause_pause: float = 0.1,
        *,
        emotion: str = "neutral",
        instructions: str = "",
        actor_key: str = "",
        voice_override: str = "",
        speaker_name: str = "",
        role_description: str = "",
        age: int | str | None = None,
        behavior: str = "",
    ) -> np.ndarray:
        _ = (seed, speed, sentence_pause, clause_pause)
        gem_voice = resolve_gemini_voice(voice, actor_key=actor_key, explicit=voice_override)
        direction = instructions or build_acting_instructions(
            emotion,
            role_description=role_description,
            speaker_name=speaker_name,
            age=age,
            behavior=behavior,
        )
        prompt = f"{direction}\n\nSay the following line naturally:\n{text}"
        url = GEMINI_TTS_URL.format(model=self._model) + f"?key={self._api_key}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {
                            "voiceName": gem_voice,
                        }
                    }
                },
            },
        }
        data: dict | None = None
        max_retries = 4
        for attempt in range(max_retries + 1):
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self._timeout_s) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace").strip()
                is_daily = "PerDay" in body or "per_day" in body.lower()
                if exc.code in (429, 503) and not is_daily and attempt < max_retries:
                    delay_s = _parse_retry_delay_seconds(body, default=12.0 * (attempt + 1))
                    time.sleep(min(delay_s, 65.0))
                    continue
                raise RuntimeError(f"Gemini TTS HTTP {exc.code}: {body[:800]}") from None
            except urllib.error.URLError as exc:
                raise RuntimeError(f"Gemini TTS connection error: {exc.reason}") from None
        if data is None:
            raise RuntimeError("Gemini TTS failed after retries")

        b64_audio = ""
        for cand in data.get("candidates") or []:
            parts = (cand.get("content") or {}).get("parts") or []
            for part in parts:
                inline = part.get("inlineData") or {}
                if inline.get("data"):
                    b64_audio = inline["data"]
                    break
            if b64_audio:
                break
        if not b64_audio:
            raise RuntimeError(f"Gemini TTS returned no audio payload: {str(data)[:240]}")
        pcm_bytes = base64.b64decode(b64_audio)
        pcm = np.frombuffer(pcm_bytes, dtype="<i2")
        return (pcm.astype(np.float32) / 32768.0).copy()

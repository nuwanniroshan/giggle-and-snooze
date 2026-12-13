"""Spec 034: local music, ambience, and SFX generation backends for the reusable sound library.

Supports:
1. `ProceduralSoundGenerator`: zero-dependency NumPy synthesizer producing warm, seamlessly
   loopable storybook music beds (lullaby, cozy harp/piano, whimsical pizzicato, starlight celesta,
   gentle adventure) and natural storybook spot SFX. Always available offline.
2. `MusicGenGenerator`: optional local neural backend (`facebook/musicgen-small` via `transformers`
   + `torch`, using MPS/CUDA/CPU). Auto-selected when installed if `backend="auto"`, with clean
   fallback to `ProceduralSoundGenerator`.
"""

from __future__ import annotations

import hashlib
import importlib.util
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

import numpy as np

from video_pipeline.sound_library import Sound, load_library, register_sound

DEFAULT_SAMPLE_RATE = 48000
DEFAULT_SECONDS = {"music": 32.0, "ambience": 24.0, "sfx": 2.0}


class GenerationError(RuntimeError):
    """A requested audio generation backend is unavailable or failed."""


@dataclass(frozen=True)
class GenerationRequest:
    name: str
    kind: Literal["ambience", "music", "sfx"]
    prompt: str
    seconds: float
    sample_rate: int = DEFAULT_SAMPLE_RATE
    moods: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    energy: str | None = None
    seed: int | None = None


@dataclass(frozen=True)
class GenerationResult:
    audio: np.ndarray
    sample_rate: int
    generator: str


class SoundGenerator(Protocol):
    def generate(self, req: GenerationRequest) -> GenerationResult: ...


def _stable_seed(req: GenerationRequest) -> int:
    if req.seed is not None:
        return int(req.seed)
    digest = hashlib.sha256(f"{req.kind}:{req.name}:{req.prompt}".encode()).digest()
    return int.from_bytes(digest[:4], "little")


def _lowpass_fft(signal: np.ndarray, sample_rate: int, cutoff_hz: float) -> np.ndarray:
    """Smooth low-pass filter using a raised-cosine rolloff in the frequency domain."""
    n = len(signal)
    if n == 0:
        return signal
    spec = np.fft.rfft(signal)
    freqs = np.fft.rfftfreq(n, 1.0 / sample_rate)
    trans = max(200.0, cutoff_hz * 0.35)
    t = np.clip((freqs - cutoff_hz) / trans, 0.0, 1.0)
    mask = 0.5 * (1.0 + np.cos(np.pi * t))
    return np.fft.irfft(spec * mask, n)


def _bandpass_fft(signal: np.ndarray, sample_rate: int, lo_hz: float, hi_hz: float) -> np.ndarray:
    n = len(signal)
    if n == 0:
        return signal
    spec = np.fft.rfft(signal)
    freqs = np.fft.rfftfreq(n, 1.0 / sample_rate)
    mask = ((freqs >= lo_hz) & (freqs <= hi_hz)).astype(np.float64)
    return np.fft.irfft(spec * mask, n)


def _make_seamless_loop(signal: np.ndarray, sample_rate: int, crossfade_s: float = 1.5) -> np.ndarray:
    """Fold the tail into the head with an equal-power crossfade so loops join without clicks."""
    xf = min(round(crossfade_s * sample_rate), len(signal) // 4)
    if xf <= 1:
        return signal
    body = signal[:-xf].copy()
    tail = signal[-xf:]
    t = np.linspace(0.0, np.pi / 2.0, xf)
    body[:xf] = body[:xf] * np.sin(t) + tail * np.cos(t)
    return body


def _normalize_peak(signal: np.ndarray, peak: float = 0.72) -> np.ndarray:
    mx = float(np.max(np.abs(signal))) if len(signal) else 0.0
    if mx < 1e-9:
        return signal.astype(np.float32)
    return (signal * (peak / mx)).astype(np.float32)


def _midi_to_hz(midi: float) -> float:
    return 440.0 * (2.0 ** ((midi - 69.0) / 12.0))


def _render_note(
    freq: float,
    dur_s: float,
    sample_rate: int,
    timbre: str,
    velocity: float = 1.0,
) -> np.ndarray:
    """Warm acoustic-inspired note synthesis (celesta, harp, felt piano, pizzicato, pad)."""
    n = max(1, round(dur_s * sample_rate))
    t = np.arange(n, dtype=np.float64) / sample_rate
    if timbre == "celesta":
        attack = 0.008
        decay = max(0.35, dur_s * 0.75)
        wave = (
            1.0 * np.sin(2 * np.pi * freq * t)
            + 0.28 * np.sin(2 * np.pi * freq * 2.0 * t) * np.exp(-t / 0.25)
            + 0.12 * np.sin(2 * np.pi * freq * 3.0 * t) * np.exp(-t / 0.12)
        )
        env = np.minimum(t / attack, 1.0) * np.exp(-t / decay)
    elif timbre == "harp":
        attack = 0.012
        decay = max(0.45, dur_s * 0.8)
        wave = (
            1.0 * np.sin(2 * np.pi * freq * t)
            + 0.42 * np.sin(2 * np.pi * freq * 2.0 * t) * np.exp(-t / 0.35)
            + 0.18 * np.sin(2 * np.pi * freq * 3.0 * t) * np.exp(-t / 0.18)
            + 0.07 * np.sin(2 * np.pi * freq * 4.0 * t) * np.exp(-t / 0.09)
        )
        env = np.minimum(t / attack, 1.0) * np.exp(-t / decay)
    elif timbre == "pizzicato":
        attack = 0.006
        decay = min(0.28, dur_s * 0.55)
        wave = (
            1.0 * np.sin(2 * np.pi * freq * t)
            + 0.45 * np.sin(2 * np.pi * freq * 2.0 * t) * np.exp(-t / 0.12)
            + 0.15 * np.sin(2 * np.pi * freq * 3.0 * t) * np.exp(-t / 0.06)
        )
        env = np.minimum(t / attack, 1.0) * np.exp(-t / decay)
    elif timbre == "pad":
        attack = min(0.8, dur_s * 0.3)
        release = min(0.9, dur_s * 0.35)
        detune = 1.0025
        wave = (
            0.6 * np.sin(2 * np.pi * freq * t)
            + 0.4 * np.sin(2 * np.pi * freq * detune * t)
            + 0.18 * np.sin(2 * np.pi * freq * 2.0 * t)
        )
        env = np.minimum(t / max(attack, 0.01), 1.0) * np.minimum(
            (dur_s - t) / max(release, 0.01), 1.0
        )
        env = np.clip(env, 0.0, 1.0)
    else:  # "piano" (warm felted upright)
        attack = 0.015
        decay = max(0.55, dur_s * 0.85)
        wave = (
            1.0 * np.sin(2 * np.pi * freq * t)
            + 0.32 * np.sin(2 * np.pi * freq * 2.0 * t) * np.exp(-t / 0.4)
            + 0.10 * np.sin(2 * np.pi * freq * 3.0 * t) * np.exp(-t / 0.2)
        )
        env = np.minimum(t / attack, 1.0) * np.exp(-t / decay)
    fade_out = min(n, round(0.04 * sample_rate))
    if fade_out > 1:
        env[-fade_out:] *= np.linspace(1.0, 0.0, fade_out)
    return wave * env * velocity


def _music_profile(req: GenerationRequest) -> dict:
    """Pick musical scale, tempo, chords, and timbre from the request's prompt/moods/tags."""
    text = " ".join([req.name, req.prompt, *req.moods, *req.tags, req.energy or ""]).lower()
    if any(k in text for k in ("mystery", "sneak", "detective", "clue", "tiptoe", "suspense", "curious_sneak")):
        return {
            "bpm": 92.0,
            "root": 57,  # A3 (A minor sneaky detective feel)
            "scale": (0, 2, 3, 5, 7, 8, 11, 12),  # harmonic minor
            "chords": ((0, 3, 7), (5, 8, 12), (7, 11, 14), (0, 3, 7)),
            "lead": "pizzicato",
            "arp": "piano",
            "cutoff": 3400.0,
            "density": 0.62,
        }
    if any(k in text for k in ("joyful", "celebration", "reveal", "picnic", "credits", "uplifting", "triumph", "happy")):
        return {
            "bpm": 96.0,
            "root": 64,  # E4 bright uplifting major
            "scale": (0, 2, 4, 7, 9, 11, 12, 14),
            "chords": ((0, 4, 7), (5, 9, 12), (7, 11, 14), (0, 4, 7)),
            "lead": "celesta",
            "arp": "piano",
            "cutoff": 4400.0,
            "density": 0.72,
        }
    if any(k in text for k in ("lullaby", "sleep", "bedtime", "snooze", "slumber", "night")):
        return {
            "bpm": 66.0,
            "root": 60,  # C4
            "scale": (0, 2, 4, 7, 9, 12, 14, 16),  # warm major pentatonic
            "chords": ((0, 4, 7), (5, 9, 12), (7, 11, 14), (0, 4, 7)),
            "lead": "celesta",
            "arp": "harp",
            "cutoff": 2800.0,
            "density": 0.45,
        }
    if any(k in text for k in ("playful", "whimsical", "bouncy", "silly", "giggle", "pizzicato")):
        return {
            "bpm": 100.0,
            "root": 62,  # D4
            "scale": (0, 2, 4, 7, 9, 12, 14, 16),
            "chords": ((0, 4, 7), (7, 11, 14), (9, 12, 16), (5, 9, 12)),
            "lead": "pizzicato",
            "arp": "celesta",
            "cutoff": 4200.0,
            "density": 0.72,
        }
    if any(k in text for k in ("wonder", "magic", "star", "celesta", "fairy", "dream")):
        return {
            "bpm": 76.0,
            "root": 65,  # F4
            "scale": (0, 2, 4, 6, 7, 9, 11, 12),  # Lydian wonder
            "chords": ((0, 4, 7), (2, 6, 9), (7, 11, 14), (0, 4, 7)),
            "lead": "celesta",
            "arp": "harp",
            "cutoff": 3600.0,
            "density": 0.55,
        }
    if any(k in text for k in ("adventure", "curious", "morning", "meadow", "forest", "guitar")):
        return {
            "bpm": 88.0,
            "root": 55,  # G3
            "scale": (0, 2, 4, 7, 9, 12, 14, 16),
            "chords": ((0, 4, 7), (5, 9, 12), (9, 12, 16), (7, 11, 14)),
            "lead": "harp",
            "arp": "piano",
            "cutoff": 3800.0,
            "density": 0.65,
        }
    # Default: warm cozy hearth piano + harp
    return {
        "bpm": 74.0,
        "root": 60,  # C4
        "scale": (0, 2, 4, 7, 9, 12, 14, 16),
        "chords": ((0, 4, 7), (9, 12, 16), (5, 9, 12), (7, 11, 14)),
        "lead": "piano",
        "arp": "harp",
        "cutoff": 3200.0,
        "density": 0.55,
    }


def _synth_music(req: GenerationRequest) -> np.ndarray:
    sr = req.sample_rate
    rng = np.random.default_rng(_stable_seed(req))
    prof = _music_profile(req)
    beat_s = 60.0 / prof["bpm"]
    bar_s = beat_s * 4.0
    # Render an extra crossfade tail so _make_seamless_loop produces the exact target duration.
    xf_s = min(1.5, req.seconds * 0.15)
    total_s = req.seconds + xf_s
    n_total = round(total_s * sr)
    mix = np.zeros(n_total, dtype=np.float64)

    chords = prof["chords"]
    scale = prof["scale"]
    root = prof["root"]
    bars = max(1, int(np.ceil(total_s / bar_s)))

    for bar in range(bars):
        bar_start = bar * bar_s
        chord = chords[bar % len(chords)]

        # 1. Warm sustained pad chord (octave below root)
        for interval in chord:
            pad_note = _render_note(
                _midi_to_hz(root - 12 + interval),
                min(bar_s * 1.15, total_s - bar_start),
                sr,
                "pad",
                velocity=0.14,
            )
            at = round(bar_start * sr)
            end = min(n_total, at + len(pad_note))
            if end > at:
                mix[at:end] += pad_note[: end - at]

        # 2. Gentle arpeggio across the bar's 8 eighth-notes
        for step in range(8):
            step_t = bar_start + step * (beat_s * 0.5)
            if step_t >= total_s:
                break
            if step % 2 == 1 and rng.random() > prof["density"]:
                continue
            interval = chord[step % len(chord)]
            octave_shift = 12 if step >= 4 and rng.random() < 0.35 else 0
            note = _render_note(
                _midi_to_hz(root + interval + octave_shift),
                beat_s * 1.6,
                sr,
                prof["arp"],
                velocity=0.22 if step % 2 == 0 else 0.15,
            )
            at = round(step_t * sr)
            end = min(n_total, at + len(note))
            if end > at:
                mix[at:end] += note[: end - at]

        # 3. Sparse gentle melody phrase (2-3 notes per bar)
        melody_beats = (0.0, 2.0, 3.0) if prof["density"] > 0.6 else (0.0, 2.5)
        for b_off in melody_beats:
            note_t = bar_start + b_off * beat_s
            if note_t >= total_s or rng.random() > 0.82:
                continue
            deg = int(rng.integers(0, len(scale)))
            midi = root + 12 + scale[deg]
            note = _render_note(
                _midi_to_hz(midi),
                beat_s * 2.0,
                sr,
                prof["lead"],
                velocity=0.26,
            )
            at = round(note_t * sr)
            end = min(n_total, at + len(note))
            if end > at:
                mix[at:end] += note[: end - at]

    warmed = _lowpass_fft(mix, sr, prof["cutoff"])
    looped = _make_seamless_loop(warmed, sr, crossfade_s=xf_s)
    target_n = round(req.seconds * sr)
    if len(looped) < target_n:
        looped = np.pad(looped, (0, target_n - len(looped)))
    else:
        looped = looped[:target_n]
    return _normalize_peak(looped, peak=0.68)


def _synth_sfx(req: GenerationRequest) -> np.ndarray:
    sr = req.sample_rate
    rng = np.random.default_rng(_stable_seed(req))
    dur = max(0.35, min(req.seconds, 8.0))
    n = round(dur * sr)
    t = np.arange(n, dtype=np.float64) / sr
    text = " ".join([req.name, req.prompt, *req.moods, *req.tags]).lower()
    out = np.zeros(n, dtype=np.float64)

    if any(k in text for k in ("sparkle", "magic", "twinkle", "wand", "star", "chime", "glimmer", "giggle")):
        notes = (72, 76, 79, 84, 88, 91)
        step = min(0.11, dur / (len(notes) + 2))
        for i, midi in enumerate(notes):
            at = round(i * step * sr)
            piece = _render_note(_midi_to_hz(midi), max(0.45, dur - i * step), sr, "celesta", 0.35)
            end = min(n, at + len(piece))
            if end > at:
                out[at:end] += piece[: end - at]
        shimmer = _bandpass_fft(rng.standard_normal(n), sr, 3500.0, 9000.0)
        out += shimmer * np.exp(-t / (dur * 0.35)) * 0.08
    elif any(k in text for k in ("whoosh", "wind", "breeze", "swoosh", "fly", "flutter", "wings")):
        noise = rng.standard_normal(n)
        lo = _bandpass_fft(noise, sr, 250.0, 1400.0)
        hi = _bandpass_fft(noise, sr, 1400.0, 4800.0)
        env = np.sin(np.pi * np.clip(t / dur, 0.0, 1.0)) ** 1.6
        sweep = np.sin(np.pi * np.clip(t / dur, 0.0, 1.0))
        out = (lo * (1.0 - 0.5 * sweep) + hi * 0.65 * sweep) * env
    elif any(k in text for k in ("footstep", "tiptoe", "step", "walk", "patter", "hop")):
        count = max(3, min(6, int(dur / 0.32)))
        spacing = dur / (count + 0.5)
        for i in range(count):
            t0 = i * spacing + 0.05
            local = t - t0
            active = local >= 0
            thump = np.where(
                active,
                np.sin(2 * np.pi * (120.0 - 50.0 * np.clip(local, 0, 0.08)) * np.clip(local, 0, None))
                * np.exp(-np.clip(local, 0, None) / 0.045),
                0.0,
            )
            brush = _bandpass_fft(rng.standard_normal(n), sr, 900.0, 3200.0) * np.where(
                active, np.exp(-np.clip(local, 0, None) / 0.03), 0.0
            )
            out += (thump * 0.7 + brush * 0.4) * (0.8 + 0.2 * (i % 2))
    elif any(k in text for k in ("knock", "tap", "wood", "door")):
        taps = (0.05, 0.28, 0.52) if dur >= 0.8 else (0.05, 0.24)
        for t0 in taps:
            if t0 >= dur:
                break
            local = np.clip(t - t0, 0.0, None)
            mask = (t >= t0).astype(np.float64)
            wood = (
                np.sin(2 * np.pi * 240.0 * local) * np.exp(-local / 0.035)
                + 0.5 * np.sin(2 * np.pi * 520.0 * local) * np.exp(-local / 0.018)
            ) * mask
            out += wood
    elif any(k in text for k in ("splash", "water", "drop", "plop", "bubble", "pond")):
        # Rising water droplet blip + gentle filtered splash
        drop_t = np.clip(t - 0.04, 0.0, None)
        f_inst = 320.0 + 900.0 * np.clip(drop_t / 0.14, 0.0, 1.0)
        phase = 2 * np.pi * np.cumsum(f_inst) / sr
        blip = np.sin(phase) * np.exp(-drop_t / 0.07) * (t >= 0.04)
        spray = _bandpass_fft(rng.standard_normal(n), sr, 800.0, 4500.0) * np.exp(
            -np.clip(t - 0.08, 0.0, None) / 0.18
        ) * (t >= 0.08)
        out = blip * 0.8 + spray * 0.45
    elif any(k in text for k in ("rustle", "leaves", "grass", "bush", "paper")):
        noise = _bandpass_fft(rng.standard_normal(n), sr, 1200.0, 6200.0)
        mod = 0.55 + 0.45 * np.sin(2 * np.pi * 5.5 * t)
        env = np.sin(np.pi * np.clip(t / dur, 0.0, 1.0)) ** 1.2
        out = noise * mod * env
    elif any(k in text for k in ("robot", "beep", "boop", "chirp", "antenna", "gizmo")):
        # Cute friendly melodic robot chirp (3 rapid pitch-gliding sine blips)
        notes = ((0.03, 0.14, 780.0, 1180.0), (0.20, 0.12, 1020.0, 720.0), (0.36, 0.18, 920.0, 1420.0))
        for t0, seg_d, f0, f1 in notes:
            if t0 >= dur:
                break
            local = np.clip(t - t0, 0.0, seg_d)
            mask = ((t >= t0) & (t < t0 + seg_d)).astype(np.float64)
            f_inst = f0 + (f1 - f0) * (local / max(seg_d, 1e-4))
            phase = 2 * np.pi * np.cumsum(f_inst) / sr
            env = np.sin(np.pi * np.clip(local / max(seg_d, 1e-4), 0.0, 1.0)) ** 0.7
            out += (np.sin(phase) + 0.25 * np.sin(2.0 * phase)) * env * mask
    elif any(k in text for k in ("pop", "boing", "bounce")):
        f_inst = 180.0 + 380.0 * np.exp(-t / 0.08) * np.sin(2 * np.pi * 9.0 * t)
        phase = 2 * np.pi * np.cumsum(np.maximum(f_inst, 80.0)) / sr
        out = np.sin(phase) * np.exp(-t / min(0.35, dur * 0.4))
    else:
        # Gentle warm storybook bell/chime fallback
        out = _render_note(_midi_to_hz(76), dur, sr, "celesta", 0.7)
        out += _render_note(_midi_to_hz(83), dur, sr, "celesta", 0.35)

    # Smooth fade-in and fade-out to avoid clicks
    fi = min(n // 8, round(0.015 * sr))
    fo = min(n // 4, round(0.06 * sr))
    if fi > 1:
        out[:fi] *= np.linspace(0.0, 1.0, fi)
    if fo > 1:
        out[-fo:] *= np.linspace(1.0, 0.0, fo)
    return _normalize_peak(out, peak=0.75)


def _synth_ambience(req: GenerationRequest) -> np.ndarray:
    sr = req.sample_rate
    rng = np.random.default_rng(_stable_seed(req))
    xf_s = min(1.5, req.seconds * 0.15)
    total_s = req.seconds + xf_s
    n = round(total_s * sr)
    t = np.arange(n, dtype=np.float64) / sr
    text = " ".join([req.name, req.prompt, *req.moods, *req.tags]).lower()
    noise = rng.standard_normal(n)

    if any(k in text for k in ("rain", "drizzle", "shower")):
        bed = _bandpass_fft(noise, sr, 400.0, 4800.0) * (0.9 + 0.1 * np.sin(2 * np.pi * 0.18 * t))
    elif any(k in text for k in ("water", "stream", "river", "ocean", "waves")):
        bed = _bandpass_fft(noise, sr, 250.0, 2600.0) * (0.7 + 0.3 * np.sin(2 * np.pi * 0.14 * t))
    elif any(k in text for k in ("night", "cricket", "sleep", "stars")):
        bed = _bandpass_fft(noise, sr, 180.0, 900.0) * 0.45
        pulse = np.maximum(0.0, np.sin(2 * np.pi * 2.2 * t)) ** 4
        bed += np.sin(2 * np.pi * 3950.0 * t) * pulse * 0.08
    else:
        # Soft gentle breeze / warm room tone
        bed = _bandpass_fft(noise, sr, 160.0, 1100.0) * (0.75 + 0.25 * np.sin(2 * np.pi * 0.12 * t))

    looped = _make_seamless_loop(bed, sr, crossfade_s=xf_s)
    target_n = round(req.seconds * sr)
    looped = looped[:target_n] if len(looped) >= target_n else np.pad(looped, (0, target_n - len(looped)))
    return _normalize_peak(looped, peak=0.55)


class ProceduralSoundGenerator:
    """Fast, offline, deterministic storybook music/SFX/ambience synthesizer."""

    name = "procedural"

    def generate(self, req: GenerationRequest) -> GenerationResult:
        if req.kind == "music":
            audio = _synth_music(req)
        elif req.kind == "sfx":
            audio = _synth_sfx(req)
        else:
            audio = _synth_ambience(req)
        return GenerationResult(audio=audio, sample_rate=req.sample_rate, generator=self.name)


def is_musicgen_available() -> bool:
    return (
        importlib.util.find_spec("torch") is not None
        and importlib.util.find_spec("transformers") is not None
    )


class MusicGenGenerator:
    """Optional local neural music generator using Hugging Face `facebook/musicgen-small`."""

    name = "musicgen"

    def __init__(self, model_id: str = "facebook/musicgen-small") -> None:
        self.model_id = model_id
        self._processor = None
        self._model = None

    def _load(self):
        if not is_musicgen_available():
            raise GenerationError(
                "MusicGen backend requires `torch` and `transformers` installed in the Studio venv."
            )
        if self._model is None:
            import torch
            from transformers import AutoProcessor, MusicgenForConditionalGeneration

            self._processor = AutoProcessor.from_pretrained(self.model_id)
            self._model = MusicgenForConditionalGeneration.from_pretrained(self.model_id)
            device = (
                "mps"
                if torch.backends.mps.is_available()
                else "cuda"
                if torch.cuda.is_available()
                else "cpu"
            )
            self._model = self._model.to(device)
        return self._processor, self._model

    def generate(self, req: GenerationRequest) -> GenerationResult:
        if req.kind != "music":
            # MusicGen is specialized for music; use procedural for spot SFX/ambience.
            return ProceduralSoundGenerator().generate(req)
        import torch

        processor, model = self._load()
        inputs = processor(text=[req.prompt], padding=True, return_tensors="pt")
        inputs = {k: v.to(model.device) for k, v in inputs.items()}
        # MusicGen generates ~50 tokens per second at 32 kHz
        max_new_tokens = max(128, min(1500, int(req.seconds * 50)))
        with torch.no_grad():
            audio_values = model.generate(**inputs, max_new_tokens=max_new_tokens)
        raw = audio_values[0, 0].cpu().numpy().astype(np.float64)
        src_sr = int(model.config.audio_encoder.sampling_rate)
        if src_sr != req.sample_rate:
            x_old = np.linspace(0.0, 1.0, len(raw))
            x_new = np.linspace(0.0, 1.0, round(len(raw) * req.sample_rate / src_sr))
            raw = np.interp(x_new, x_old, raw)
        looped = _make_seamless_loop(raw, req.sample_rate, crossfade_s=1.5)
        return GenerationResult(
            audio=_normalize_peak(looped, peak=0.72),
            sample_rate=req.sample_rate,
            generator=self.name,
        )


def pick_generator(
    backend: Literal["auto", "procedural", "musicgen"] = "auto",
    *,
    musicgen_model: str = "facebook/musicgen-small",
) -> SoundGenerator:
    if backend == "procedural":
        return ProceduralSoundGenerator()
    if backend == "musicgen":
        if not is_musicgen_available():
            raise GenerationError(
                "MusicGen backend requested but `torch`/`transformers` are not installed. "
                "Install them or use --backend procedural."
            )
        return MusicGenGenerator(musicgen_model)
    # "auto": prefer MusicGen if installed, else ProceduralSoundGenerator
    if is_musicgen_available():
        return MusicGenGenerator(musicgen_model)
    return ProceduralSoundGenerator()


def generate_and_register(
    user_root: Path,
    *,
    name: str,
    kind: Literal["ambience", "music", "sfx"],
    prompt: str,
    title: str = "",
    moods: Iterable[str] = (),
    tags: Iterable[str] = (),
    energy: str | None = None,
    seconds: float | None = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    backend: Literal["auto", "procedural", "musicgen"] = "auto",
    musicgen_model: str = "facebook/musicgen-small",
    generator: SoundGenerator | None = None,
) -> Sound:
    """Generate an audio clip locally and register it into the shared reusable library."""
    dur = float(seconds) if seconds is not None else DEFAULT_SECONDS[kind]
    req = GenerationRequest(
        name=name,
        kind=kind,
        prompt=prompt,
        seconds=dur,
        sample_rate=sample_rate,
        moods=tuple(moods),
        tags=tuple(tags),
        energy=energy,
    )
    gen = generator or pick_generator(backend, musicgen_model=musicgen_model)
    try:
        result = gen.generate(req)
    except Exception:
        if backend == "auto" and not isinstance(gen, ProceduralSoundGenerator):
            result = ProceduralSoundGenerator().generate(req)
        else:
            raise
    return register_sound(
        user_root,
        name=name,
        kind=kind,
        audio=result.audio,
        sample_rate=result.sample_rate,
        title=title or name.replace("_", " ").title(),
        moods=moods,
        tags=tags,
        energy=energy,
        source_prompt=prompt,
        generator=result.generator,
    )


# Curated starter pack of reusable original storybook music beds & spot SFX.
STARTER_SOUNDS: tuple[dict, ...] = (
    # Music beds
    {
        "name": "lullaby_warm",
        "kind": "music",
        "title": "Warm Bedtime Lullaby",
        "prompt": "gentle warm bedtime lullaby with soft celesta and harp, slow peaceful slumber",
        "moods": ["sleepy", "bedtime", "calm", "gentle"],
        "tags": ["lullaby", "celesta", "harp", "night", "snooze"],
        "energy": "sleepy",
        "seconds": 32.0,
    },
    {
        "name": "cozy_hearth_piano",
        "kind": "music",
        "title": "Cozy Hearth Felted Piano",
        "prompt": "warm cozy felted upright piano and gentle harp for snug indoor storytime",
        "moods": ["cozy", "warm", "gentle", "tender"],
        "tags": ["piano", "harp", "indoor", "home", "hearth"],
        "energy": "calm",
        "seconds": 32.0,
    },
    {
        "name": "whimsical_pizzicato",
        "kind": "music",
        "title": "Whimsical Storybook Pizzicato",
        "prompt": "playful lighthearted pizzicato strings and soft glockenspiel for silly curiosity",
        "moods": ["playful", "whimsical", "cheerful", "curious"],
        "tags": ["pizzicato", "bouncy", "giggle", "fun", "bright"],
        "energy": "playful",
        "seconds": 32.0,
    },
    {
        "name": "starlight_celesta",
        "kind": "music",
        "title": "Starlight Wonder Celesta",
        "prompt": "magical dreamy celesta and harp shimmer under starry night sky, gentle wonder",
        "moods": ["wonder", "magical", "dreamy", "gentle"],
        "tags": ["celesta", "stars", "twinkle", "fairy", "night"],
        "energy": "wonder",
        "seconds": 32.0,
    },
    {
        "name": "mystery_sneak",
        "kind": "music",
        "title": "Sneaky Detective Pizzicato",
        "prompt": "playful sneaky minor-key pizzicato mystery underscore for following clues and tiptoeing",
        "moods": ["mystery", "sneaky", "curious", "suspense"],
        "tags": ["detective", "clue", "tiptoe", "pizzicato", "investigation"],
        "energy": "playful",
        "seconds": 32.0,
    },
    {
        "name": "joyful_reveal",
        "kind": "music",
        "title": "Joyful Storybook Reveal",
        "prompt": "bright warm celebratory piano and celesta theme for a happy surprise and picnic reveal",
        "moods": ["joyful", "happy", "warm", "celebration"],
        "tags": ["reveal", "surprise", "picnic", "celebration", "credits", "uplifting"],
        "energy": "playful",
        "seconds": 32.0,
    },
    {
        "name": "meadow_adventure_harp",
        "kind": "music",
        "title": "Gentle Meadow Adventure",
        "prompt": "curious hopeful acoustic harp and soft piano for morning woodland exploration",
        "moods": ["adventure", "curious", "hopeful", "warm"],
        "tags": ["harp", "piano", "morning", "meadow", "forest"],
        "energy": "gentle",
        "seconds": 32.0,
    },
    # Spot SFX
    {
        "name": "sparkle_wand",
        "kind": "sfx",
        "title": "Gentle Magic Sparkle",
        "prompt": "soft magical sparkle chime twinkle for a storybook surprise",
        "moods": ["wonder", "magical"],
        "tags": ["sparkle", "magic", "twinkle", "chime", "star"],
        "seconds": 2.0,
    },
    {
        "name": "soft_whoosh",
        "kind": "sfx",
        "title": "Soft Breeze Whoosh",
        "prompt": "gentle airy breeze whoosh swooping across a page",
        "moods": ["gentle", "playful"],
        "tags": ["whoosh", "wind", "breeze", "fly", "swoosh"],
        "seconds": 1.6,
    },
    {
        "name": "footsteps_tiptoe",
        "kind": "sfx",
        "title": "Soft Tiptoe Footsteps",
        "prompt": "quiet playful tiptoe footsteps walking softly",
        "moods": ["curious", "playful"],
        "tags": ["footsteps", "tiptoe", "walk", "patter"],
        "seconds": 1.8,
    },
    {
        "name": "wood_tap",
        "kind": "sfx",
        "title": "Soft Wooden Knock",
        "prompt": "gentle wooden door knock tap tap",
        "moods": ["cozy", "curious"],
        "tags": ["knock", "tap", "wood", "door"],
        "seconds": 1.2,
    },
    {
        "name": "water_splash_soft",
        "kind": "sfx",
        "title": "Soft Pond Splash",
        "prompt": "gentle water droplet plop and soft pond splash",
        "moods": ["playful", "gentle"],
        "tags": ["splash", "water", "drop", "pond", "plop"],
        "seconds": 1.4,
    },
    {
        "name": "rustle_leaves",
        "kind": "sfx",
        "title": "Soft Rustling Leaves",
        "prompt": "gentle rustling leaves in a forest bush",
        "moods": ["curious", "gentle"],
        "tags": ["rustle", "leaves", "forest", "grass"],
        "seconds": 1.6,
    },
    {
        "name": "robot_beep",
        "kind": "sfx",
        "title": "Friendly Robot Chirp",
        "prompt": "cute playful melodic robot beep boop chirp for a tiny robot companion",
        "moods": ["playful", "curious"],
        "tags": ["robot", "beep", "chirp", "antenna", "gizmo"],
        "seconds": 0.9,
    },
    {
        "name": "giggle_chime",
        "kind": "sfx",
        "title": "Playful Storybook Chime",
        "prompt": "bright gentle twinkling chime for a happy discovery",
        "moods": ["playful", "cheerful"],
        "tags": ["chime", "giggle", "happy", "bell"],
        "seconds": 1.5,
    },
)


def seed_starter_library(
    user_root: Path,
    *,
    backend: Literal["auto", "procedural", "musicgen"] = "auto",
    force: bool = False,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    generator: SoundGenerator | None = None,
) -> list[Sound]:
    """Populate `<user_root>` with the starter pack of reusable music beds & spot SFX."""
    user_root = Path(user_root)
    existing: set[str] = set()
    if not force and (user_root / "index.json").is_file():
        existing = set(load_library(user_root).sounds)
    created: list[Sound] = []
    for spec in STARTER_SOUNDS:
        if spec["name"] in existing:
            continue
        sound = generate_and_register(
            user_root,
            name=spec["name"],
            kind=spec["kind"],
            prompt=spec["prompt"],
            title=spec["title"],
            moods=spec["moods"],
            tags=spec["tags"],
            energy=spec.get("energy"),
            seconds=spec["seconds"],
            sample_rate=sample_rate,
            backend=backend,
            generator=generator,
        )
        created.append(sound)
    return created

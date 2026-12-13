"""Composable audio effects chain for character voices (spec 034).

Each synthesized character line (both live Studio audition clips and full episode synthesis)
can pass through zero or more named effects in order — e.g. `["robotic", "echo"]` for a tiny
robot calling down a hallway, or `["warm", "reverb"]` for a cozy storybook narrator.

All effects run in pure NumPy (zero extra dependencies, deterministic, millisecond-fast) and
keep output peak-safe within [-0.98, 0.98].
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class VoiceEffectSpec:
    id: str
    label: str
    description: str


EFFECT_SPECS: tuple[VoiceEffectSpec, ...] = (
    VoiceEffectSpec(
        "echo",
        "Echo",
        "Multi-tap hallway / cavern echo with gentle decay",
    ),
    VoiceEffectSpec(
        "reverb",
        "Room Reverb",
        "Warm cozy room reflections for natural space",
    ),
    VoiceEffectSpec(
        "robotic",
        "Robotic",
        "Playful metallic droid resonance for robots & gadgets",
    ),
    VoiceEffectSpec(
        "radio",
        "Walkie-Talkie",
        "Crisp intercom / radio bandpass with gentle warmth",
    ),
    VoiceEffectSpec(
        "warm",
        "Warm Storyteller",
        "Gentle low-mid warmth and soft analog polish",
    ),
    VoiceEffectSpec(
        "whisper_air",
        "Airy Whisper",
        "Soft hushed tone for secrets and quiet moments",
    ),
    VoiceEffectSpec(
        "fairy_shimmer",
        "Magical Shimmer",
        "Dreamy chorus glint and airy tail for fairies & magic",
    ),
    VoiceEffectSpec(
        "giant",
        "Deep Giant",
        "Cozy low-end resonance for friendly bears & giants",
    ),
    VoiceEffectSpec(
        "muffled",
        "Behind a Door",
        "Softly muffled voice calling from another room or bushes",
    ),
)

EFFECT_BY_ID: dict[str, VoiceEffectSpec] = {spec.id: spec for spec in EFFECT_SPECS}
VALID_EFFECT_IDS: tuple[str, ...] = tuple(spec.id for spec in EFFECT_SPECS)


def normalize_effects(effects: Iterable[str] | None) -> tuple[str, ...]:
    """Validate and deduplicate effect IDs while preserving chain order."""
    if not effects:
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for raw in effects:
        eid = str(raw).strip().lower()
        if not eid:
            continue
        if eid not in EFFECT_BY_ID:
            raise ValueError(
                f"unknown voice effect {eid!r} (allowed: {', '.join(VALID_EFFECT_IDS)})"
            )
        if eid not in seen:
            seen.add(eid)
            out.append(eid)
    return tuple(out)


def _fft_filter(audio: np.ndarray, sr: int, *, low_hz: float = 0.0, high_hz: float = 0.0) -> np.ndarray:
    """Zero-phase FFT bandpass / lowpass / highpass with smooth cosine roll-off."""
    n = len(audio)
    if n < 8:
        return audio.copy()
    freqs = np.fft.rfftfreq(n, d=1.0 / sr)
    spec = np.fft.rfft(audio.astype(np.float64))
    mask = np.ones_like(freqs)
    if low_hz > 0.0:
        trans = max(40.0, low_hz * 0.25)
        lo_ramp = np.clip((freqs - (low_hz - trans)) / (2.0 * trans), 0.0, 1.0)
        mask *= 0.5 - 0.5 * np.cos(np.pi * lo_ramp)
    if high_hz > 0.0:
        trans = max(80.0, high_hz * 0.20)
        hi_ramp = np.clip(((high_hz + trans) - freqs) / (2.0 * trans), 0.0, 1.0)
        mask *= 0.5 - 0.5 * np.cos(np.pi * hi_ramp)
    return np.fft.irfft(spec * mask, n=n)


def _fx_echo(x: np.ndarray, sr: int) -> np.ndarray:
    """Multi-tap decaying echo with soft high-frequency damping on repeats."""
    taps = ((0.22, 0.42), (0.44, 0.24), (0.66, 0.12))
    tail = round(0.75 * sr)
    out = np.zeros(len(x) + tail, dtype=np.float64)
    out[: len(x)] = x
    damped = _fft_filter(x, sr, low_hz=140.0, high_hz=3200.0)
    for delay_s, gain in taps:
        d = round(delay_s * sr)
        end = min(len(out), d + len(damped))
        if end > d:
            out[d:end] += damped[: end - d] * gain
    return out


def _fx_reverb(x: np.ndarray, sr: int) -> np.ndarray:
    """Warm multi-tap room reverb (early reflections + soft diffuse tail)."""
    reflections = (
        (0.019, 0.24),
        (0.037, 0.20),
        (0.059, 0.16),
        (0.089, 0.13),
        (0.127, 0.10),
        (0.173, 0.08),
        (0.229, 0.05),
        (0.293, 0.03),
    )
    tail = round(0.38 * sr)
    wet = np.zeros(len(x) + tail, dtype=np.float64)
    soft = _fft_filter(x, sr, low_hz=120.0, high_hz=4200.0)
    for delay_s, gain in reflections:
        d = round(delay_s * sr)
        end = min(len(wet), d + len(soft))
        if end > d:
            wet[d:end] += soft[: end - d] * gain
    out = np.zeros_like(wet)
    out[: len(x)] = x * 0.88
    out += wet * 0.65
    return out


def _fx_robotic(x: np.ndarray, sr: int) -> np.ndarray:
    """Playful intelligible droid voice: metallic comb resonance + gentle ring modulation."""
    t = np.arange(len(x), dtype=np.float64) / sr
    # Subtle metallic comb resonance (~115 Hz / ~8.7ms delay)
    delay = max(1, round(0.0087 * sr))
    comb = x.copy()
    if delay < len(x):
        comb[delay:] += 0.55 * x[:-delay]
    delay2 = max(1, round(0.0155 * sr))
    if delay2 < len(x):
        comb[delay2:] -= 0.30 * x[:-delay2]
    # Gentle ring modulation blended with comb so speech stays super clear for kids
    carrier = np.sin(2.0 * np.pi * 68.0 * t)
    ring = comb * (0.68 + 0.32 * carrier)
    focused = _fft_filter(ring, sr, low_hz=180.0, high_hz=5200.0)
    return 0.40 * x + 0.75 * focused


def _fx_radio(x: np.ndarray, sr: int) -> np.ndarray:
    """Walkie-talkie / vintage intercom bandpass with gentle saturation."""
    band = _fft_filter(x, sr, low_hz=360.0, high_hz=3100.0)
    driven = np.tanh(band * 2.4) / np.tanh(2.4)
    return driven * 0.95


def _fx_warm(x: np.ndarray, sr: int) -> np.ndarray:
    """Warm storyteller polish: gentle low-mid body + soft tape rounding."""
    body = _fft_filter(x, sr, low_hz=110.0, high_hz=480.0)
    air = _fft_filter(x, sr, low_hz=2600.0, high_hz=6800.0)
    blended = x + 0.22 * body + 0.08 * air
    return np.tanh(blended * 1.25) / np.tanh(1.25)


def _fx_whisper_air(x: np.ndarray, sr: int) -> np.ndarray:
    """Soft airy whisper tone: trim heavy lows, add gentle upper breath sheen."""
    trimmed = _fft_filter(x, sr, low_hz=260.0, high_hz=7200.0)
    sheen = _fft_filter(x, sr, low_hz=2400.0, high_hz=7800.0)
    return (trimmed * 0.68 + sheen * 0.25) * 0.78


def _fx_fairy_shimmer(x: np.ndarray, sr: int) -> np.ndarray:
    """Dreamy magical chorus glint + airy shimmer reflections."""
    n = len(x)
    t = np.arange(n, dtype=np.float64) / sr
    # Gentle LFO chorus (2-6ms modulated delay)
    lfo = (0.004 + 0.002 * np.sin(2.0 * np.pi * 2.3 * t)) * sr
    idx = np.clip(np.arange(n, dtype=np.float64) - lfo, 0.0, max(0, n - 1))
    chorus = np.interp(idx, np.arange(n, dtype=np.float64), x)
    bright = _fft_filter(chorus, sr, low_hz=1200.0, high_hz=8500.0)
    tail = round(0.32 * sr)
    out = np.zeros(n + tail, dtype=np.float64)
    out[:n] = x * 0.85 + bright * 0.35
    for delay_s, gain in ((0.08, 0.18), (0.17, 0.11), (0.25, 0.06)):
        d = round(delay_s * sr)
        end = min(len(out), d + n)
        if end > d:
            out[d:end] += bright[: end - d] * gain
    return out


def _fx_giant(x: np.ndarray, sr: int) -> np.ndarray:
    """Cozy deep resonance for friendly bears & gentle giants."""
    lows = _fft_filter(x, sr, low_hz=70.0, high_hz=320.0)
    mids = _fft_filter(x, sr, low_hz=80.0, high_hz=2600.0)
    out = mids * 0.85 + lows * 0.55
    # Subtle warm chest reflection
    d = round(0.028 * sr)
    if d < len(out):
        out[d:] += lows[:-d] * 0.25
    return out


def _fx_muffled(x: np.ndarray, sr: int) -> np.ndarray:
    """Softly muffled voice as if calling from behind a closed door or bushes."""
    return _fft_filter(x, sr, low_hz=80.0, high_hz=1050.0) * 0.92


_HANDLERS = {
    "echo": _fx_echo,
    "reverb": _fx_reverb,
    "robotic": _fx_robotic,
    "radio": _fx_radio,
    "warm": _fx_warm,
    "whisper_air": _fx_whisper_air,
    "fairy_shimmer": _fx_fairy_shimmer,
    "giant": _fx_giant,
    "muffled": _fx_muffled,
}


def apply_voice_effects(
    audio: np.ndarray, sample_rate: int, effects: Sequence[str] | None
) -> np.ndarray:
    """Apply an ordered chain of voice effects to mono float32 audio."""
    chain = normalize_effects(effects)
    if not chain or len(audio) == 0:
        return audio.astype(np.float32, copy=False)
    x = audio.astype(np.float64, copy=True)
    orig_peak = float(np.max(np.abs(x)))
    for eid in chain:
        x = _HANDLERS[eid](x, sample_rate)
    # Match loudness safely so stacking effects never clips or blows out voice levels
    new_peak = float(np.max(np.abs(x)))
    if new_peak > 1e-6:
        target_peak = min(0.95, max(orig_peak, 0.15))
        if new_peak > target_peak:
            x *= target_peak / new_peak
    # Smooth tiny tail fade-out to avoid end clicks
    fo = min(len(x) // 8, round(0.025 * sample_rate))
    if fo > 1:
        x[-fo:] *= np.linspace(1.0, 0.0, fo)
    return np.clip(x, -1.0, 1.0).astype(np.float32)

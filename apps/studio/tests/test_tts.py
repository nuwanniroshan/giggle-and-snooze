import subprocess

import numpy as np
import pytest

from video_pipeline import tts
from video_pipeline.tts import (
    ModelSettings,
    PitchShiftError,
    VoiceUnavailable,
    download_model,
    pitch_filter,
    pitch_ratio,
    pitch_shift,
    voice_filter,
)

SETTINGS = ModelSettings("org/model", "abc12345def")


def test_pitch_ratio():
    assert pitch_ratio(12) == pytest.approx(2.0)
    assert pitch_ratio(0) == 1.0


def test_pitch_filter_raises_pitch_and_keeps_tempo():
    assert pitch_filter(12, 24000) == "asetrate=48000,aresample=24000,atempo=0.500000"


def test_pitch_shift_zero_is_a_no_op():
    audio = np.ones(10, dtype=np.float32)
    assert pitch_shift(audio, 24000, 0) is audio


def test_pitch_shift_without_ffmpeg(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("ffmpeg")

    monkeypatch.setattr(tts.subprocess, "run", missing)
    with pytest.raises(PitchShiftError, match="ffmpeg not found"):
        pitch_shift(np.ones(10, dtype=np.float32), 24000, 2)


def test_pitch_shift_reports_ffmpeg_errors(monkeypatch):
    def failing(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd, stderr=b"bad filter")

    monkeypatch.setattr(tts.subprocess, "run", failing)
    with pytest.raises(PitchShiftError, match="bad filter"):
        pitch_shift(np.ones(10, dtype=np.float32), 24000, 2)


def test_pitch_shift_builds_an_argument_list(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout=np.ones(4, dtype="<f4").tobytes())

    monkeypatch.setattr(tts.subprocess, "run", fake_run)
    out = pitch_shift(np.ones(4, dtype=np.float32), 24000, 2)
    assert isinstance(seen["cmd"], list) and seen["cmd"][0] == "ffmpeg"
    assert pitch_filter(2, 24000) in seen["cmd"]
    assert out.dtype == np.float32 and len(out) == 4


def test_download_checks_digest_before_replacing_cached_file(tmp_path, monkeypatch):
    import io

    monkeypatch.setattr(tts, "model_folder", lambda settings: tmp_path)
    monkeypatch.setattr(tts, "MODEL_FILES", {"voice.bin": "invalid"})
    monkeypatch.setattr(tts.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(b"bad"))
    cached = tmp_path / "voice.bin"
    cached.write_bytes(b"previous")
    with pytest.raises(VoiceUnavailable, match="checksum"):
        download_model(SETTINGS)
    assert cached.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [cached]


def test_voice_filter_equals_pitch_filter_for_neutral_delivery():  # AC-3.2
    assert voice_filter(2, 24000) == pitch_filter(2, 24000)
    assert voice_filter(3, 24000, 1.0, 0.0) == pitch_filter(3, 24000)


def test_voice_filter_adds_speed_and_loudness_in_one_chain():  # AC-3.1
    assert voice_filter(12, 24000, 1.25, -3) == (
        "asetrate=48000,aresample=24000,atempo=0.625000,volume=-3dB"
    )
    assert voice_filter(0, 24000, 0.8, 0) == "asetrate=24000,aresample=24000,atempo=0.800000"
    assert voice_filter(0, 24000, 1.0, 1.5).endswith(",volume=1.5dB")


def test_pitch_shift_neutral_delivery_is_a_no_op():  # AC-3.2: no extra processing
    audio = np.ones(10, dtype=np.float32)
    assert pitch_shift(audio, 24000, 0, 1.0, 0.0) is audio


def test_pitch_shift_runs_ffmpeg_for_a_feeling_alone(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout=np.ones(4, dtype="<f4").tobytes())

    monkeypatch.setattr(tts.subprocess, "run", fake_run)
    pitch_shift(np.ones(4, dtype=np.float32), 24000, 0, 0.9, -3)
    assert voice_filter(0, 24000, 0.9, -3) in seen["cmd"]


def test_formant_preserving_filter_and_pitch_shift_rubberband(monkeypatch):
    af = tts.formant_preserving_filter(2.0, 24000, 1.0, -1.5)
    assert "rubberband=pitch=" in af
    assert "formant=preserved" in af
    assert af.endswith(",volume=-1.5dB")

    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout=np.ones(4, dtype="<f4").tobytes())

    monkeypatch.setattr(tts, "has_rubberband", lambda: True)
    monkeypatch.setattr(tts.subprocess, "run", fake_run)
    pitch_shift(np.ones(4, dtype=np.float32), 24000, 2.0, preserve_formants=True)
    assert any("rubberband=" in arg and "formant=preserved" in arg for arg in seen["cmd"])


def test_split_beat_segments_detects_ellipses_and_em_dashes():
    plain = tts.split_beat_segments("Hello there friend.")
    assert plain == [("Hello there friend.", 0.0)]

    beats = tts.split_beat_segments("Wait... did you hear that—right outside?")
    assert len(beats) == 3
    assert beats[0] == ("Wait", 0.36)
    assert beats[1] == ("did you hear that", 0.22)
    assert beats[2] == ("right outside?", 0.0)


def test_cloud_voice_resolution_and_en_us_acting_instructions():
    assert tts.resolve_openai_voice("kid_williams") == "verse"
    assert tts.resolve_openai_voice("am_adam") == "sage"
    assert tts.resolve_openai_voice("am_adam", explicit="Coral") == "coral"

    assert tts.resolve_gemini_voice("kid_williams") == "Puck"
    assert tts.resolve_gemini_voice("am_adam") == "Sulafat"
    assert tts.resolve_gemini_voice("am_adam", explicit="Aoede") == "Aoede"

    inst = tts.build_acting_instructions(
        "excited", role_description="12-year-old boy", speaker_name="Williams"
    )
    assert "American English (en-US)" in inst
    assert "Williams: 12-year-old boy" in inst
    assert "excited" in inst


def test_openai_voice_synthesizes_pcm_with_acting_instructions(monkeypatch):
    import io
    import json

    captured = {}
    pcm = (np.array([0, 16384, -16384, 32767], dtype="<i2")).tobytes()

    def fake_urlopen(req, timeout=0):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return io.BytesIO(pcm)

    monkeypatch.setattr(tts.urllib.request, "urlopen", fake_urlopen)
    engine = tts.OpenAIVoice(api_key="test-oa-key")
    audio = engine.synthesize(
        "Wait... look at that!",
        "kid_williams",
        emotion="surprised",
        speaker_name="Williams",
        role_description="curious 12-year-old",
    )
    assert captured["url"] == tts.OPENAI_TTS_URL
    assert captured["body"]["model"] == tts.OPENAI_TTS_MODEL
    assert captured["body"]["voice"] == "verse"
    assert captured["body"]["response_format"] == "pcm"
    assert "American English (en-US)" in captured["body"]["instructions"]
    assert audio.dtype == np.float32 and len(audio) == 4
    assert audio[1] == pytest.approx(0.5, abs=1e-3)


def test_gemini_voice_synthesizes_base64_pcm_with_prebuilt_voice(monkeypatch):
    import base64
    import io
    import json

    captured = {}
    pcm = (np.array([0, 8192, -8192, 16384], dtype="<i2")).tobytes()
    response_json = json.dumps({
        "candidates": [
            {"content": {"parts": [{"inlineData": {"mimeType": "audio/L16;rate=24000", "data": base64.b64encode(pcm).decode("ascii")}}]}}
        ]
    }).encode("utf-8")

    def fake_urlopen(req, timeout=0):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return io.BytesIO(response_json)

    monkeypatch.setattr(tts.urllib.request, "urlopen", fake_urlopen)
    engine = tts.GeminiVoice(api_key="test-gem-key")
    audio = engine.synthesize(
        "That's awesome!",
        "kid_linda",
        emotion="excited",
        speaker_name="Linda",
    )
    assert "gemini-2.5-flash-preview-tts:generateContent" in captured["url"]
    assert captured["body"]["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Aoede"
    assert audio.dtype == np.float32 and len(audio) == 4
    assert audio[1] == pytest.approx(0.25, abs=1e-3)


def test_resolve_tts_engine_auto_precedence(monkeypatch):
    monkeypatch.setattr(tts, "_env_or_dotenv", lambda k: {"OPENAI_API_KEY": "sk-1"}.get(k, ""))
    assert tts.resolve_tts_engine("auto") == "openai"

    monkeypatch.setattr(tts, "_env_or_dotenv", lambda k: {"GEMINI_API_KEY": "gm-1"}.get(k, ""))
    assert tts.resolve_tts_engine("auto") == "gemini"

    monkeypatch.setattr(tts, "_env_or_dotenv", lambda k: "")
    assert tts.resolve_tts_engine("auto") == "kokoro"
    assert tts.resolve_tts_engine(None) == "kokoro"


def test_age_voice_direction_and_series_age_propagation():
    from video_pipeline import dramatize as dr
    from video_pipeline import series

    assert "little-kid" in tts.age_voice_direction(5)
    assert "8-year-old" in tts.age_voice_direction(8)
    assert "12-year-old" in tts.age_voice_direction(12)
    assert "16-year-old" in tts.age_voice_direction(16)
    assert "40-year-old adult" in tts.age_voice_direction(40)
    assert "elder" in tts.age_voice_direction(70)

    inst = tts.build_acting_instructions(
        "excited", speaker_name="Jack", age=8, behavior="Cheeky little brother"
    )
    assert "8-year-old" in inst
    assert "Jack: Cheeky little brother" in inst

    assert dr.infer_character_age("A sharp-witted 12-year-old cousin") == 12
    assert dr.infer_character_age("Williams's cheeky eight-year-old brother") == 8
    assert dr.infer_character_age("Friendly school teacher") is None

    overrides = series.series_voice_overrides({"metadata": {"series": "williams-life"}})
    assert overrides["Williams"]["age"] == 12
    assert overrides["Jack"]["age"] == 8
    assert overrides["Mom"]["age"] == 40
    assert "Cheeky" in overrides["Jack"]["behavior"]

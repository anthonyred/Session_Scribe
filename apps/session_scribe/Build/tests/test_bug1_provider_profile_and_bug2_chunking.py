"""
tests/test_bug1_provider_profile_and_bug2_chunking.py

Permanent regression suite for:
  - Bug 1: Walks EVERY active model in model_registry through BOTH the Tk
    re-transcribe path (run_comparison.execute_clip_retranscription) AND the
    Qt Stage3Controller job-config path (network stubbed).
  - Bug 2: Long-clip cloud chunking & resume (11-min clip, exact limit,
    limit+1s, silence-free hard cut + overlap dedupe, failed middle chunk
    then resume, monotonic timestamps, word-to-speaker mapping across joins,
    local/unlimited passthrough, existing transcript preservation on failure).
"""

from __future__ import annotations

import json
import os
import struct
import sys
import wave

import numpy as np
import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from gui_qt.controllers.stage3_controller import Stage3Controller, resolve_model_job_spec
from scribe_core import cloud_engine, model_registry, run_comparison
from scribe_core.event_paths import derive_event_paths
from scribe_core.multi_speaker import assign_diarization_to_words
from scribe_core.voice_vault import VoiceVault


def _write_wav(path: str, duration_sec: float, sr: int = 8000, tone: bool = False) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    n = int(round(duration_sec * sr))
    if tone:
        t = np.arange(n, dtype=np.float32) / float(sr)
        samples = (12000.0 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.int16)
    else:
        # Speech-like alternating bursts and 1.0s pauses
        t = np.arange(n, dtype=np.float32) / float(sr)
        env = ((t % 10.0) < 8.5).astype(np.float32)
        samples = (8000.0 * env * np.sin(2.0 * np.pi * 220.0 * t)).astype(np.int16)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(samples.tobytes())


def _fake_words_for_bytes(audio_bytes: bytes, **_kw):
    # Return deterministic synthetic words spanning the chunk length
    return [
        cloud_engine.WordInfo(word="alpha", start_time=0.2, end_time=0.6),
        cloud_engine.WordInfo(word="beta", start_time=0.8, end_time=1.3),
        cloud_engine.WordInfo(word="gamma", start_time=2.0, end_time=2.5),
    ]


# ---------------------------------------------------------------------------
# Bug 1: Permanent walk of EVERY active model through Tk AND Qt paths
# ---------------------------------------------------------------------------

def test_bug1_all_active_models_resolve_through_tk_and_qt_paths(tmp_path, monkeypatch):
    ev = os.path.join(str(tmp_path), "AllModelsEvt")
    paths = derive_event_paths(ev)
    for k in ("videos", "scribe", "state", "transcripts", "test"):
        os.makedirs(paths[k], exist_ok=True)
    wav_p = os.path.join(paths["videos"], "clip.wav")
    _write_wav(wav_p, 4.0, sr=16000)
    manifest = {
        "version": "1.0",
        "event": {"name": "AllModelsEvt", "date": "2026-12-31"},
        "sessions": [{"session_id": 1, "speaker": "S01", "clips": [{"name": "clip.wav", "path": wav_p, "duration": 4.0}]}],
    }
    json.dump(manifest, open(paths["manifest"], "w", encoding="utf-8"))

    # Stub network & local whisper model load
    monkeypatch.setattr(cloud_engine, "transcribe_audio_chunk_riva", _fake_words_for_bytes)
    monkeypatch.setattr(cloud_engine, "get_nvidia_api_key", lambda *_a, **_k: "nvapi-SYNTHETICKEY123456")

    class _FakeWhisper:
        def transcribe(self, _path, language="en"):
            return {"segments": [{"start": 0.0, "end": 2.0, "text": "Synthetic local line."}]}

    fake_whisper_mod = type("FW", (), {"load_model": staticmethod(lambda _name: _FakeWhisper())})()
    monkeypatch.setitem(sys.modules, "whisper", fake_whisper_mod)

    vault = VoiceVault(keys_dir=os.path.join(str(tmp_path), "v"), time_cost=1, memory_cost=1024, parallelism=2)
    try:
        active_models = [m for m in model_registry.get_all_models() if m.is_active and not m.is_disabled_template]
        assert active_models

        for m in active_models:
            # 1) Qt path: resolve_model_job_spec must never crash & must match provider
            spec = resolve_model_job_spec(m.id)
            if m.provider == "nvidia":
                assert spec["engine"] == "cloud"
                assert spec["cloud_profile"] is not None
                assert spec["cloud_profile"]["function_id"] == m.function_id
                prof = cloud_engine.resolve_profile_for_model(m.id)
                assert prof is not None and prof.function_id == m.function_id
            else:
                assert spec["engine"] == "local"
                assert spec["local_model"] in ("tiny", "base", "small", "medium", "large-v3-turbo")

            # 2) Tk Re-transcribe path (run_comparison.execute_clip_retranscription)
            res = run_comparison.execute_clip_retranscription(
                event_root=ev,
                clip_dict={"name": "clip.wav", "path": wav_p, "speaker": "S01", "duration": 4.0},
                model_id=m.id,
                mode="compare",
                vault=None,
                api_key="nvapi-SYNTHETICKEY123456" if m.provider == "nvidia" else None,
            )
            assert res.get("run_rec") is not None, f"Model {m.id} failed Tk path"
    finally:
        vault.close()


# ---------------------------------------------------------------------------
# Bug 2: Long-clip chunking, overlap dedupe, resume & diarization mapping
# ---------------------------------------------------------------------------

def test_bug2_chunk_boundary_cases(tmp_path):
    # Exact limit (120s) -> 1 chunk
    w120 = os.path.join(str(tmp_path), "exact120.wav")
    _write_wav(w120, 120.0, sr=8000)
    c120 = cloud_engine.plan_cloud_chunks(w120, max_request_seconds=120.0)
    assert len(c120) == 1

    # Limit + 1s (121s) -> 2 chunks, each <= 120s
    w121 = os.path.join(str(tmp_path), "limit121.wav")
    _write_wav(w121, 121.0, sr=8000)
    c121 = cloud_engine.plan_cloud_chunks(w121, max_request_seconds=120.0)
    assert len(c121) >= 2
    assert all((e - s) <= 120.001 for s, e in c121)

    # Unlimited / local model -> 1 single slice unchanged
    c_unlim = cloud_engine.plan_cloud_chunks(w121, max_request_seconds=None)
    assert len(c_unlim) == 1

    # 11-minute clip (660s) -> all chunks <= 120s covering full span
    w660 = os.path.join(str(tmp_path), "clip660.wav")
    _write_wav(w660, 660.0, sr=8000)
    c660 = cloud_engine.plan_cloud_chunks(w660, max_request_seconds=120.0)
    assert len(c660) >= 6
    assert all((e - s) <= 120.001 for s, e in c660)
    assert c660[0][0] == 0.0
    assert c660[-1][1] >= 659.5


def test_bug2_silence_free_hard_cut_and_overlap_dedupe(tmp_path):
    # Continuous tone (zero silences) -> forces hard-cut 1.0s overlap
    wt = os.path.join(str(tmp_path), "nosilence.wav")
    _write_wav(wt, 250.0, sr=8000, tone=True)
    chunks = cloud_engine.plan_cloud_chunks(wt, max_request_seconds=120.0)
    assert len(chunks) >= 2
    # At least one boundary overlaps
    assert any(chunks[i][0] < chunks[i - 1][1] for i in range(1, len(chunks)))

    # Dedupe removes duplicate overlap word & enforces monotonic timestamps
    prev = [
        cloud_engine.WordInfo("hello", 108.0, 108.5),
        cloud_engine.WordInfo("world", 109.1, 109.6),
    ]
    nxt = [
        cloud_engine.WordInfo("world", 109.15, 109.65),  # duplicate inside 1s overlap
        cloud_engine.WordInfo("next", 110.0, 110.4),
    ]
    deduped = cloud_engine.dedupe_overlap_words(prev, nxt, overlap_start_sec=109.0, overlap_end_sec=110.0)
    assert [w.word for w in deduped] == ["next"]


def test_bug2_failed_middle_chunk_resume_and_monotonic_diarization(tmp_path):
    wav_p = os.path.join(str(tmp_path), "long300.wav")
    _write_wav(wav_p, 300.0, sr=8000)
    work_dir = os.path.join(str(tmp_path), "work")
    os.makedirs(work_dir, exist_ok=True)
    resume_p = os.path.join(work_dir, "resume.json")
    prof = cloud_engine.resolve_profile_for_model("openai/whisper-large-v3")
    assert prof is not None

    calls = {"n": 0}

    def _flaky_chunk(**_kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise cloud_engine.CloudRetryableError("Simulated transient 503")
        return [
            cloud_engine.WordInfo("wordA", 0.5, 1.0),
            cloud_engine.WordInfo("wordB", 2.0, 2.5),
        ]

    # First attempt fails on chunk 2 and reports WHICH chunk failed
    with pytest.raises(RuntimeError) as exc_info:
        cloud_engine.transcribe_cloud_clip_chunked(
            wav_path=wav_p,
            profile=prof,
            api_key="nvapi-SYNTH",
            work_dir=work_dir,
            ffmpeg_bin="ffmpeg",
            max_request_seconds=120.0,
            max_request_bytes=10_000_000,
            resume_state_path=resume_p,
            chunk_caller=_flaky_chunk,
        )
    assert "Chunk 2/" in str(exc_info.value)
    assert os.path.isfile(resume_p)  # Chunk 1 preserved!

    # Second attempt resumes chunk 1 and finishes cleanly
    res = cloud_engine.transcribe_cloud_clip_chunked(
        wav_path=wav_p,
        profile=prof,
        api_key="nvapi-SYNTH",
        work_dir=work_dir,
        ffmpeg_bin="ffmpeg",
        max_request_seconds=120.0,
        max_request_bytes=10_000_000,
        resume_state_path=resume_p,
        chunk_caller=_fake_words_for_bytes,
    )
    assert res["resumed_chunks"] == 1
    assert not os.path.exists(resume_p)  # Cleared on full success

    words = res["words"]
    assert len(words) >= 6
    # Strictly monotonic non-decreasing timestamps across chunk joins
    for i in range(1, len(words)):
        assert words[i].start_time >= words[i - 1].start_time

    # Word-to-speaker mapping across merged chunks still works
    diar_turns = [
        {"start": 0.0, "end": 150.0, "speaker": "SPEAKER_00"},
        {"start": 150.0, "end": 300.0, "speaker": "SPEAKER_01"},
    ]
    w_dicts = [{"word": w.word, "start": w.start_time, "end": w.end_time} for w in words]
    mapped = assign_diarization_to_words(
        w_dicts,
        diar_turns,
        roster=[{"alias": "S01", "role": "Speaker"}, {"alias": "S02", "role": "Speaker"}],
        similarity_map={"SPEAKER_00": "S01", "SPEAKER_01": "S02"},
    )
    speakers = {m.get("speaker") for m in mapped}
    assert "S01" in speakers and "S02" in speakers


def test_bug2_failed_retranscribe_keeps_existing_transcript(tmp_path, monkeypatch):
    ev = os.path.join(str(tmp_path), "KeepOldEvt")
    paths = derive_event_paths(ev)
    for k in ("videos", "scribe", "state", "transcripts", "test"):
        os.makedirs(paths[k], exist_ok=True)
    wav_p = os.path.join(paths["videos"], "clip.wav")
    _write_wav(wav_p, 4.0, sr=16000)
    txt_p = os.path.join(paths["transcripts"], "clip.txt")
    orig = "=== TRANSCRIPT ===\nTranscription Completed: Yes\n[S01] Keep me intact.\n"
    open(txt_p, "w", encoding="utf-8").write(orig)

    def _boom(**_kw):
        raise RuntimeError("Simulated mid-clip cloud failure")

    monkeypatch.setattr(cloud_engine, "transcribe_audio_chunk_riva", _boom)
    with pytest.raises(RuntimeError):
        run_comparison.execute_clip_retranscription(
            event_root=ev,
            clip_dict={"name": "clip.wav", "path": wav_p, "speaker": "S01", "duration": 4.0},
            model_id="openai/whisper-large-v3",
            mode="replace",
            api_key="nvapi-SYNTH",
        )
    assert open(txt_p, encoding="utf-8").read() == orig


@pytest.mark.skipif(os.environ.get("RUN_SLOW_TESTS") != "1", reason="Real-cloud probe requires RUN_SLOW_TESTS=1")
def test_bug2_real_cloud_whisper_large_v3_probe():
    k = cloud_engine.get_nvidia_api_key()
    prof = cloud_engine.resolve_profile_for_model("openai/whisper-large-v3")
    ok, msg = cloud_engine.test_riva_connection(k, prof)
    assert ok, msg

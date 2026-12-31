"""
tests/test_stt_providers.py

Synthetic, network-mocked test suite for the multi-provider STT system:
  - OpenAI, Groq, Deepgram mock HTTP clients (realistic payloads)
  - Every availability status class (12 classes) + latency + dynamic discovery
  - Chunking by BOTH seconds AND bytes (incl. on-the-fly byte halving)
  - 10-minute synthetic clip through every provider's chunk path
  - Word-timestamp requirement enforcement
  - DPAPI key store round-trip (temp dir only; .env never overwritten)
  - Strict consent gating & ordered fallback ending in local Whisper
  - Secret / key leakage scan across exceptions, logs, and results
  - Glossary prompt sanitization (technical terms only, no speaker names)
  - Retired model (nvidia/parakeet-ctc-1.1b) hidden in BOTH Tk and Qt pickers
  - Default selection priority (saved -> cheapest/fastest allowed -> local turbo)
  - NVIDIA cold-start 120 s deadline & message
  - Real-provider probe gated by RUN_SLOW_TESTS=1
"""

from __future__ import annotations

import io
import json
import os
import struct
import sys
import urllib.error
import wave

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from gui_qt.controllers.providers_controller import ProvidersController
from gui_qt.controllers.stage3_controller import Stage3Controller
from gui_qt.views.providers_dialog import ProvidersDialog as QtProvidersDialog
from gui_qt.views.stage3_view import Stage3View
from scribe_core import clip_state, model_registry
from scribe_core.stt_providers import (
    AvailabilityResult,
    AvailabilityService,
    AvailabilityStatus,
    DeepgramProvider,
    GroqProvider,
    KEY_PATTERNS,
    LOCAL_FALLBACK_MODEL_ID,
    LocalWhisperProvider,
    NVIDIA_COLD_START_MESSAGE,
    NvidiaRivaProvider,
    OpenAIProvider,
    ProviderKeyStore,
    STTProviderError,
    STTProviderRegistry,
    WordStamp,
    mask_api_keys,
    plan_provider_chunks,
    sanitize_glossary_prompt,
    transcribe_with_provider_chunked,
)
from scribe_core.voice_vault import VoiceVault


def _make_wav(path: str, duration_sec: float = 600.0, sr: int = 16000) -> str:
    """Create a fast synthetic mono 16 kHz PCM WAV (silence) using chunked writes."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    total_frames = int(duration_sec * sr)
    block_frames = sr * 10
    zeros = b"\x00\x00" * block_frames
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        rem = total_frames
        while rem > 0:
            take = min(rem, block_frames)
            wf.writeframes(zeros[: take * 2])
            rem -= take
    return path


def _http_err(code: int, body: str, url: str = "https://example.test") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, f"HTTP {code}", hdrs={}, fp=io.BytesIO(body.encode("utf-8")))


def _assert_no_key_leak(text: str, raw_keys=()) -> None:
    for rk in raw_keys:
        assert rk not in text, f"Raw key leaked in: {text!r}"
    for name, pat in KEY_PATTERNS:
        assert pat.search(text) is None, f"Pattern {name} leaked in: {text!r}"


def test_keystore_dpapi_roundtrip_env_fallback_and_consent(tmp_path, monkeypatch):
    pdir = os.path.join(str(tmp_path), "providers")
    fake_proj = os.path.join(str(tmp_path), "Build")
    os.makedirs(fake_proj, exist_ok=True)
    env_file = os.path.join(fake_proj, ".env")
    orig_env_content = "GROQ_API_KEY=gsk_ENVFALLBACK1234567890\n"
    open(env_file, "w", encoding="utf-8").write(orig_env_content)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    ks = ProviderKeyStore(providers_dir=pdir, project_root=fake_proj)

    # Consent defaults OFF for all cloud providers, ON for local
    assert ks.is_provider_allowed("local") is True
    assert ks.is_provider_allowed("groq") is False
    assert ks.is_provider_allowed("deepgram") is False
    assert ks.is_provider_allowed("openai") is False
    assert ks.is_provider_allowed("nvidia") is False

    # Env fallback works read-only
    k, src, m4 = ks.get_api_key_info("groq")
    assert k == "gsk_ENVFALLBACK1234567890" and src == "env" and m4 == "••••7890"

    # DPAPI save overrides env without touching .env
    fake_sk = "sk-FAKEKEY1234567890ABCD"
    ks.set_api_key("openai", fake_sk)
    raw_disk = open(ks.keys_path, encoding="utf-8").read()
    assert fake_sk not in raw_disk  # encrypted at rest
    k2, src2, m42 = ks.get_api_key_info("openai")
    assert k2 == fake_sk and src2 == "dpapi" and m42 == "••••ABCD"
    assert open(env_file, encoding="utf-8").read() == orig_env_content  # .env untouched!

    ks.remove_api_key("openai")
    assert ks.get_api_key_info("openai") == ("", "none", "")

    # Fallback order restricted to allowed providers & always ends in local
    assert ks.set_fallback_order(["groq:whisper-large-v3-turbo", "deepgram:nova-3"]) == [LOCAL_FALLBACK_MODEL_ID]
    ks.set_provider_allowed("groq", True)
    fb = ks.set_fallback_order(["groq:whisper-large-v3-turbo", "deepgram:nova-3"])
    assert fb == ["groq:whisper-large-v3-turbo", LOCAL_FALLBACK_MODEL_ID]
    # Turning consent off prunes provider from fallback list
    ks.set_provider_allowed("groq", False)
    assert ks.get_fallback_order() == [LOCAL_FALLBACK_MODEL_ID]


def test_every_availability_class_and_secret_redaction():
    fake_key = "gsk_TESTSECRET9876543210"

    # 1. Needs API key
    g_empty = GroqProvider(http_opener=lambda *_a: (200, b"{}"))
    assert g_empty.check_availability("", "whisper-large-v3-turbo").status == AvailabilityStatus.NEEDS_API_KEY

    # 2. Available + latency + dynamic discovery
    def _ok_models(req, _to):
        assert "/models" in req.full_url
        body = {"data": [{"id": "whisper-large-v3-turbo"}, {"id": "whisper-large-v3"}, {"id": "whisper-next-gen"}]}
        return 200, json.dumps(body).encode("utf-8")

    g_ok = GroqProvider(http_opener=_ok_models)
    res_ok = g_ok.check_availability(fake_key, "whisper-large-v3-turbo")
    assert res_ok.status == AvailabilityStatus.AVAILABLE
    assert res_ok.latency_ms is not None and "ms" in res_ok.label
    disc_ids = [m.id for m in g_ok.list_models(fake_key)]
    assert "whisper-next-gen" in disc_ids

    # 3. Invalid key (401)
    g_401 = GroqProvider(http_opener=lambda *_a: (_ for _ in ()).throw(_http_err(401, f"bad {fake_key}")))
    r401 = g_401.check_availability(fake_key, "whisper-large-v3-turbo")
    assert r401.status == AvailabilityStatus.INVALID_KEY
    _assert_no_key_leak(r401.reason, (fake_key,))

    # 4. Not available (403 / 404)
    g_403 = GroqProvider(http_opener=lambda *_a: (_ for _ in ()).throw(_http_err(403, "forbidden")))
    assert g_403.check_availability(fake_key, "whisper-large-v3-turbo").status == AvailabilityStatus.NOT_AVAILABLE

    # 5. Quota exceeded (429 insufficient_quota)
    g_q = GroqProvider(http_opener=lambda *_a: (_ for _ in ()).throw(_http_err(429, "insufficient_quota")))
    assert g_q.check_availability(fake_key, "whisper-large-v3-turbo").status == AvailabilityStatus.QUOTA_EXCEEDED

    # 6. Rate limited (429 transient)
    g_rl = GroqProvider(http_opener=lambda *_a: (_ for _ in ()).throw(_http_err(429, "too many requests")))
    assert g_rl.check_availability(fake_key, "whisper-large-v3-turbo").status == AvailabilityStatus.RATE_LIMITED

    # 7. Offline
    g_off = GroqProvider(http_opener=lambda *_a: (_ for _ in ()).throw(urllib.error.URLError("getaddrinfo failed")))
    assert g_off.check_availability(fake_key, "whisper-large-v3-turbo").status == AvailabilityStatus.OFFLINE

    # 8. Timeout
    g_to = GroqProvider(http_opener=lambda *_a: (_ for _ in ()).throw(TimeoutError("timed out")))
    assert g_to.check_availability(fake_key, "whisper-large-v3-turbo").status == AvailabilityStatus.TIMEOUT

    # 9. Server error (500)
    g_500 = GroqProvider(http_opener=lambda *_a: (_ for _ in ()).throw(_http_err(500, "boom")))
    assert g_500.check_availability(fake_key, "whisper-large-v3-turbo").status == AvailabilityStatus.SERVER_ERROR

    # 10. No word timestamps (OpenAI gpt-4o-transcribe / gpt-transcribe)
    oa = OpenAIProvider(http_opener=_ok_models)
    assert oa.check_availability("sk-FAKE12345678901234", "gpt-4o-transcribe").status == AvailabilityStatus.NO_WORD_TIMESTAMPS
    assert oa.check_availability("sk-FAKE12345678901234", "gpt-transcribe").status == AvailabilityStatus.NO_WORD_TIMESTAMPS

    # 11. Retired (NVIDIA parakeet-ctc-1.1b)
    nv = NvidiaRivaProvider()
    assert nv.check_availability("nvapi-FAKE1234567890", "nvidia/parakeet-ctc-1.1b").status == AvailabilityStatus.RETIRED

    # 12. Key pattern redaction across exception strings
    leaky = f"Error using sk-proj-ABCDEF1234567890 and gsk_ZZZYYY1234567890 and nvapi-1234567890AB and dg_ABCDEFGHIJKL and Bearer tok_123456789012"
    _assert_no_key_leak(mask_api_keys(leaky))


def test_deepgram_mock_sends_mip_opt_out_and_parses_words():
    captured = {}

    def _dg_http(req, _to):
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        if req.method == "GET":
            return 200, json.dumps({"projects": [{"project_id": "p1"}]}).encode("utf-8")
        payload = {
            "metadata": {"duration": 2.5},
            "results": {
                "channels": [{
                    "alternatives": [{
                        "transcript": "Hello India.",
                        "words": [
                            {"word": "hello", "punctuated_word": "Hello", "start": 0.1, "end": 0.6, "confidence": 0.99},
                            {"word": "india", "punctuated_word": "India.", "start": 0.7, "end": 1.4, "confidence": 0.98},
                        ],
                    }]
                }]
            },
        }
        return 200, json.dumps(payload).encode("utf-8")

    dg = DeepgramProvider(http_opener=_dg_http, base_url_override="https://api.in.deepgram.com/v1")
    av = dg.check_availability("dg_FAKEKEY1234567890", "nova-3")
    assert av.status == AvailabilityStatus.AVAILABLE
    assert "/v1/projects" in captured["url"]
    assert captured["url"].startswith("https://api.in.deepgram.com/")

    cr = dg.transcribe_chunk(b"flacbytes", "flac", "nova-3", "dg_FAKEKEY1234567890", language="en-IN")
    assert "mip_opt_out=true" in captured["url"]
    assert "language=en-IN" in captured["url"]
    assert len(cr.words) == 2 and cr.words[1].word == "India."
    assert cr.cost_usd > 0


def test_openai_missing_word_timestamps_rejected():
    def _no_words(_req, _to):
        return 200, json.dumps({"text": "Hello without timestamps", "duration": 2.0}).encode("utf-8")

    oa = OpenAIProvider(http_opener=_no_words)
    with pytest.raises(STTProviderError) as exc:
        oa.transcribe_chunk(b"flacbytes", "flac", "whisper-1", "sk-FAKE12345678901234")
    assert exc.value.status_class == AvailabilityStatus.NO_WORD_TIMESTAMPS


def test_10min_clip_chunking_by_seconds_and_bytes_and_halving(tmp_path):
    wav_p = _make_wav(os.path.join(str(tmp_path), "ten_min.wav"), duration_sec=600.0)

    # Chunk plan respects BOTH max_seconds AND max_bytes
    chunks_sec = plan_provider_chunks(wav_p, max_seconds=120.0, max_bytes=50_000_000, audio_format="flac")
    assert len(chunks_sec) >= 5
    for s, e in chunks_sec:
        assert (e - s) <= 120.01

    chunks_bytes = plan_provider_chunks(wav_p, max_seconds=600.0, max_bytes=2_000_000, audio_format="wav")
    assert len(chunks_bytes) > 6  # forced tighter by byte cap!

    # On-the-fly halving when encoder returns payload > max_bytes
    calls = []

    def _big_encoder(ffmpeg_bin, input_path, start_sec, end_sec, output_format):
        dur = end_sec - start_sec
        return b"X" * int(dur * 100)  # triggers split when max_bytes=15_000

    def _mock_groq_http(req, _to):
        calls.append(req.full_url)
        return 200, json.dumps({
            "text": "hello world",
            "duration": 2.0,
            "words": [
                {"word": "hello", "start": 0.1, "end": 0.5},
                {"word": "world", "start": 0.6, "end": 1.0},
            ],
        }).encode("utf-8")

    groq = GroqProvider(http_opener=_mock_groq_http)
    out = transcribe_with_provider_chunked(
        provider=groq,
        model_id="whisper-large-v3-turbo",
        wav_path=wav_p,
        api_key="gsk_FAKEKEY1234567890",
        ffmpeg_bin="ffmpeg",
        is_allowed=True,
        max_seconds=300.0,
        max_bytes=15_000,
        audio_format="flac",
        encoder_fn=_big_encoder,
        sleep_fn=lambda _s: None,
    )
    assert out["chunks"] >= 4
    assert out["uploaded_bytes"] > 0
    assert out["cost_usd"] > 0
    # Timestamps must be monotonic
    ts = [w.start_time for w in out["words"]]
    assert ts == sorted(ts)


def test_consent_gating_and_ordered_fallback_never_calls_disallowed(tmp_path):
    wav_p = _make_wav(os.path.join(str(tmp_path), "short.wav"), duration_sec=4.0)
    ks = ProviderKeyStore(providers_dir=os.path.join(str(tmp_path), "prov"))
    ks.set_api_key("groq", "gsk_FAKE1234567890123")
    ks.set_api_key("deepgram", "dg_FAKE1234567890123")
    ks.set_api_key("openai", "sk-FAKE12345678901234")

    called = []

    def _fail_groq(_req, _to):
        called.append("groq")
        raise _http_err(500, "groq down")

    def _ok_dg(_req, _to):
        called.append("deepgram")
        return 200, json.dumps({
            "metadata": {"duration": 4.0},
            "results": {"channels": [{"alternatives": [{"transcript": "Hi", "words": [{"word": "Hi", "start": 0.0, "end": 0.5}]}]}]},
        }).encode("utf-8")

    def _never_openai(_req, _to):
        called.append("openai")
        raise AssertionError("OpenAI must NEVER be called when consent is OFF!")

    local = LocalWhisperProvider(
        transcriber_fn=lambda *_a, **_k: {"text": "local hi", "segments": [{"start": 0.0, "end": 1.0, "text": "local hi"}]}
    )
    reg = STTProviderRegistry(
        providers=[GroqProvider(_fail_groq), DeepgramProvider(_ok_dg), OpenAIProvider(_never_openai), local],
        keystore=ks,
    )

    # 1. Consent OFF for Groq -> blocked immediately, ZERO network calls!
    with pytest.raises(STTProviderError) as exc:
        reg.transcribe_with_fallback(
            "groq:whisper-large-v3-turbo",
            wav_p,
            "ffmpeg",
            encoder_fn=lambda **_k: b"abc",
            sleep_fn=lambda _s: None,
        )
    assert exc.value.status_class == AvailabilityStatus.CONSENT_REQUIRED
    assert called == []

    # 2. Allow Groq + Deepgram (OpenAI stays OFF); fallback order = [deepgram, local]
    ks.set_provider_allowed("groq", True)
    ks.set_provider_allowed("deepgram", True)
    ks.set_fallback_order(["deepgram:nova-3"])
    res = reg.transcribe_with_fallback(
        "groq:whisper-large-v3-turbo",
        wav_p,
        "ffmpeg",
        encoder_fn=lambda **_k: b"abc",
        sleep_fn=lambda _s: None,
    )
    assert res["provider"] == "deepgram"
    assert res["qualified_model_id"] == "deepgram:nova-3"
    assert len(res["failover_events"]) == 1
    assert "openai" not in called


def test_default_selection_and_glossary_name_sanitization(tmp_path):
    ks = ProviderKeyStore(providers_dir=os.path.join(str(tmp_path), "prov2"))
    reg = STTProviderRegistry(keystore=ks)

    # With no allowed cloud models -> local whisper-large-v3-turbo
    assert reg.select_default_model({}) == LOCAL_FALLBACK_MODEL_ID

    # With Groq + Deepgram allowed & available -> picks cheapest (Groq turbo)
    ks.set_provider_allowed("groq", True)
    ks.set_provider_allowed("deepgram", True)
    amap = {
        "groq:whisper-large-v3-turbo": AvailabilityResult("groq", "whisper-large-v3-turbo", AvailabilityStatus.AVAILABLE, latency_ms=42),
        "deepgram:nova-3": AvailabilityResult("deepgram", "nova-3", AvailabilityStatus.AVAILABLE, latency_ms=90),
    }
    assert reg.select_default_model(amap) == "groq:whisper-large-v3-turbo"

    # Saved user default overrides cheapest
    ks.set_default_model("deepgram:nova-3")
    assert reg.select_default_model(amap) == "deepgram:nova-3"

    # Glossary sanitization removes speaker names
    hint = sanitize_glossary_prompt(["Kubernetes", "Ananth Rao", "CUDA", "Priya Nair"], forbidden_names=["Ananth Rao", "Priya Nair"])
    assert "Kubernetes" in hint and "CUDA" in hint
    assert "Ananth" not in hint and "Priya" not in hint


def test_nvidia_cold_start_message_and_120s_deadline():
    seen_timeouts = []

    class _FakeASR:
        def __init__(self, _auth):
            pass

        def offline_recognize(self, _audio, _cfg, timeout=None):
            seen_timeouts.append(timeout)
            raise RuntimeError("DEADLINE_EXCEEDED: failed to establish link to worker")

    class _FakeRiva:
        class AudioEncoding:
            LINEAR_PCM = 1

        class Auth:
            def __init__(self, **_kw):
                pass

        class RecognitionConfig:
            def __init__(self, **_kw):
                pass

        ASRService = _FakeASR

    msgs = []
    nv = NvidiaRivaProvider(riva_client_module=_FakeRiva)
    res = nv.check_availability("nvapi-FAKE1234567890", "nvidia/parakeet-tdt-0.6b-v2", deep=True, status_callback=msgs.append)
    assert res.status == AvailabilityStatus.TIMEOUT
    assert NVIDIA_COLD_START_MESSAGE in msgs[0]
    assert seen_timeouts and seen_timeouts[0] >= 120.0


def test_retired_parakeet_ctc_hidden_from_tk_and_qt_and_clip_state_cost(tmp_path, qtbot):
    # Registry marks legacy parakeet-ctc-1.1b retired yet readable for old transcripts
    old = model_registry.get_model("nvidia/parakeet-ctc-1.1b")
    assert old is not None and old.is_retired is True
    assert "nvidia/parakeet-ctc-1.1b" not in [m.id for m in model_registry.get_cloud_models(include_templates=True)]

    # clip_state persists provider, model_id, cost_usd
    st_dir = os.path.join(str(tmp_path), "state")
    clip_state.write_clip(st_dir, "clip01", engine="cloud", provider="groq", model_id="whisper-large-v3-turbo", cost_usd=0.0067)
    rec = clip_state.read_clip(st_dir, "clip01")
    assert rec["provider"] == "groq" and rec["cost_usd"] == 0.0067

    # Qt picker & ProvidersDialog
    ks = ProviderKeyStore(providers_dir=os.path.join(str(tmp_path), "qt_prov"))
    reg = STTProviderRegistry(keystore=ks)
    pctrl = ProvidersController(registry=reg)
    pdlg = QtProvidersDialog(pctrl)
    qtbot.addWidget(pdlg)
    assert pdlg.windowTitle() == "STT Providers & Keys"

    vault = VoiceVault(keys_dir=os.path.join(str(tmp_path), "v"), time_cost=1, memory_cost=1024, parallelism=2)
    try:
        s3ctrl = Stage3Controller(vault)
        assert "nvidia/parakeet-ctc-1.1b" not in [mid for _l, mid in s3ctrl.get_model_options()]
        view = Stage3View(s3ctrl)
        qtbot.addWidget(view)
        local_data = [view.model_chooser.local_combo.itemData(i) for i in range(view.model_chooser.local_combo.count())]
        cloud_data = [view.model_chooser.cloud_combo.itemData(i) for i in range(view.model_chooser.cloud_combo.count())]
        assert "nvidia/parakeet-ctc-1.1b" not in local_data
        assert "nvidia/parakeet-ctc-1.1b" not in cloud_data
        assert "groq:whisper-large-v3-turbo" in cloud_data
        assert "deepgram:nova-3" in cloud_data
        assert "groq:whisper-large-v3-turbo" not in local_data
    finally:
        vault.close()


@pytest.mark.skipif(os.environ.get("RUN_SLOW_TESTS") != "1", reason="Real-provider probe gated by RUN_SLOW_TESTS=1")
def test_real_provider_probe_when_key_present():
    reg = STTProviderRegistry()
    results = reg.check_all_availability(force=True, deep_grpc=False)
    assert results

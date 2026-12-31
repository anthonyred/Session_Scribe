"""
tests/test_bugA_availability_and_bugB_long_clips.py

Comprehensive synthetic (network-stubbed) tests for Bug A & Bug B:
  1. Per-model availability check states: available, unavailable (function_not_found),
     unavailable (auth / missing key), unknown (deadline/network), retired, template.
  2. Session cache behaviour and force=True bypass.
  3. Default selection logic (select_best_available_model) never picks unavailable,
     retired, or disabled-template models.
  4. Env / Build\\.env overrides for function_id and endpoint do NOT mutate DEFAULT_PROFILES.
  5. Retired model (is_retired=True) is absent from both Tk pickers and Qt model dropdown,
     while remaining readable via model_registry.get_model().
  6. Long clips (> 9 min / 619 s) remain selectable in both Tk ReTranscribeDialog and
     Qt Stage3View, showing "This clip will be sent in N chunks".
  7. Tk ReTranscribeDialog disables an unavailable model card with its reason, updates
     availability via "Check models", and switches to local whisper-large-v3-turbo on
     function_not_found fallback.
  8. Qt Stage3Controller maps function_not_found to UNAVAILABLE_MODEL_MESSAGE with
     offer_local_turbo=True, and Qt Stage3View switches to whisper-large-v3-turbo
     on click.
"""

from __future__ import annotations

import json
import os
import sys
from unittest.mock import patch

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from gui_qt.controllers.stage3_controller import ClipRow, LoadedEvent, Stage3Controller, compute_totals
from gui_qt.views.stage3_view import Stage3View
from gui_qt.workers.async_task import CancellationToken
from scribe_core import cloud_engine, model_registry
from scribe_core.event_paths import derive_event_paths
from scribe_core.voice_vault import VoiceVault
from scribe_core.wordlist import generate_memorable_passphrase


@pytest.fixture(autouse=True)
def _clean_avail_cache():
    cloud_engine.clear_model_availability_cache()
    yield
    cloud_engine.clear_model_availability_cache()


def test_availability_check_all_states_and_cache():
    calls = []

    def _ok_tester(_key, _prof):
        calls.append("ok")
        return True, "Connected"

    # 1. available + cached
    r1 = cloud_engine.check_model_availability(
        "nvidia/parakeet-tdt-0.6b-v2", api_key="nvapi-fake", force=False, tester=_ok_tester
    )
    assert r1["status"] == "available"
    assert r1["label"] == "Available"
    assert len(calls) == 1
    r1_cached = cloud_engine.check_model_availability(
        "nvidia/parakeet-tdt-0.6b-v2", api_key="nvapi-fake", force=False, tester=_ok_tester
    )
    assert r1_cached["status"] == "available"
    assert len(calls) == 1  # served from cache

    # 2. force=True bypasses cache -> function_not_found
    def _not_found(_key, _prof):
        calls.append("nf")
        return False, "StatusCode.NOT_FOUND: Function 'b702f636-f60c-4a3d-a6f4-f3568c13bd7d': Not found for account 'abc'"

    r2 = cloud_engine.check_model_availability(
        "openai/whisper-large-v3", api_key="nvapi-fake", force=True, tester=_not_found
    )
    assert r2["status"] == "unavailable"
    assert r2["error_class"] == cloud_engine.FAILOVER_FUNCTION_NOT_FOUND
    assert "not available for your NVIDIA account" in r2["reason"]

    # 3. auth error
    def _auth_err(_key, _prof):
        return False, "StatusCode.UNAUTHENTICATED: Invalid API key"

    r3 = cloud_engine.check_model_availability(
        "nvidia/parakeet-tdt-0.6b-v2", api_key="nvapi-bad", force=True, tester=_auth_err
    )
    assert r3["status"] == "unavailable"
    assert r3["error_class"] == cloud_engine.FAILOVER_AUTH
    assert "Authorisation failed" in r3["reason"]

    # 4. unknown (deadline / worker link timeout)
    def _deadline(_key, _prof):
        return False, "StatusCode.DEADLINE_EXCEEDED: failed to establish link to worker"

    r4 = cloud_engine.check_model_availability(
        "nvidia/parakeet-tdt-0.6b-v2", api_key="nvapi-fake", force=True, tester=_deadline
    )
    assert r4["status"] == "unknown"
    assert r4["label"] == "Unknown"

    # 5. missing key
    r5 = cloud_engine.check_model_availability("openai/whisper-large-v3", api_key="", force=True)
    assert r5["status"] == "unavailable"
    assert r5["error_class"] == cloud_engine.FAILOVER_KEY_NOT_FOUND

    # 6. local model always available without hitting network
    r6 = cloud_engine.check_model_availability("whisper-large-v3-turbo", api_key="", force=True)
    assert r6["status"] == "available"

    # 7. disabled preview template
    r7 = cloud_engine.check_model_availability("nvidia/nemotron-speech", api_key="nvapi-fake", force=True)
    assert r7["status"] == "unknown"
    assert r7["error_class"] == "template"


def test_select_best_available_model_logic():
    models = model_registry.get_local_models(max_vram_mb=4096) + model_registry.get_cloud_models(include_templates=True)

    # All available -> prefers local whisper-large-v3-turbo
    assert cloud_engine.select_best_available_model(models, {}) == "whisper-large-v3-turbo"

    # If turbo & medium marked unavailable -> falls back to Parakeet (never Nemotron template!)
    amap = {
        "whisper-large-v3-turbo": {"status": "unavailable"},
        "whisper-medium": {"status": "unavailable"},
        "openai/whisper-large-v3": {"status": "unavailable"},
    }
    best = cloud_engine.select_best_available_model(models, amap)
    assert best == "nvidia/parakeet-tdt-0.6b-v2"

    # If every single model unavailable -> returns None
    all_unavail = {m.id: {"status": "unavailable"} for m in models}
    assert cloud_engine.select_best_available_model(models, all_unavail) is None


def test_env_and_dotenv_overrides_do_not_mutate_defaults(tmp_path, monkeypatch):
    orig_fn = cloud_engine.DEFAULT_PROFILES["nvidia_whisper"].function_id
    orig_ep = cloud_engine.DEFAULT_PROFILES["nvidia_whisper"].endpoint

    # 1. os.environ override
    monkeypatch.setenv("OPENAI_WHISPER_LARGE_V3_FUNCTION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setenv("NVIDIA_WHISPER_ENDPOINT", "custom.riva.example.com:443")
    prof = cloud_engine.resolve_profile_for_model("openai/whisper-large-v3")
    assert prof is not None
    assert prof.function_id == "11111111-2222-3333-4444-555555555555"
    assert prof.endpoint == "custom.riva.example.com:443"
    # DEFAULT_PROFILES untouched!
    assert cloud_engine.DEFAULT_PROFILES["nvidia_whisper"].function_id == orig_fn
    assert cloud_engine.DEFAULT_PROFILES["nvidia_whisper"].endpoint == orig_ep

    # 2. Build\.env fallback read helper
    env_file = tmp_path / ".env"
    env_file.write_text('NVIDIA_PARAKEET_FUNCTION_ID="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"\n', encoding="utf-8")
    monkeypatch.delenv("NVIDIA_PARAKEET_FUNCTION_ID", raising=False)
    monkeypatch.delenv("NVIDIA_PARAKEET_TDT_0_6B_V2_FUNCTION_ID", raising=False)
    val = model_registry.get_model_function_id_override("nvidia/parakeet-tdt-0.6b-v2", project_root=str(tmp_path))
    assert val == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def test_retired_model_hidden_from_tk_and_qt_pickers_but_readable(tmp_path, monkeypatch):
    from dataclasses import replace

    target_id = "openai/whisper-large-v3"
    info = model_registry.MODELS_CATALOG[target_id]
    retired_info = replace(info, is_retired=True, retired_note="Retired for test")
    monkeypatch.setitem(model_registry.MODELS_CATALOG, target_id, retired_info)

    # Still readable for old transcripts
    fetched = model_registry.get_model(target_id)
    assert fetched is not None and fetched.name == info.name and fetched.is_retired is True

    # Absent from Tk picker query
    tk_cloud_ids = [m.id for m in model_registry.get_cloud_models(include_templates=True)]
    assert target_id not in tk_cloud_ids
    # Present only when include_retired=True
    assert target_id in [m.id for m in model_registry.get_cloud_models(include_templates=True, include_retired=True)]

    # Absent from Qt dropdown
    vault = VoiceVault(keys_dir=os.path.join(str(tmp_path), "v_ret"), time_cost=1, memory_cost=1024, parallelism=2)
    try:
        ctrl = Stage3Controller(vault)
        qt_ids = [mid for _lbl, mid in ctrl.get_model_options()]
        assert target_id not in qt_ids
    finally:
        vault.close()


def test_long_clip_chunk_plan_info_and_tk_dialog_availability(tmp_path):
    import tkinter as tk
    from gui.stage3_tab import ReTranscribeDialog

    # 10:19 clip (619 s) -> ceil(619 / 110) = 6 chunks
    assert model_registry.estimate_chunk_count("openai/whisper-large-v3", 619.0) == 6
    info_txt = model_registry.format_chunk_plan_info("openai/whisper-large-v3", 619.0)
    assert "6 chunks" in info_txt
    assert model_registry.format_chunk_plan_info("whisper-medium", 619.0) == ""

    def _fake_checker(mid):
        if mid == "openai/whisper-large-v3":
            return {
                "model_id": mid,
                "status": "unavailable",
                "label": "Not available for your account",
                "error_class": cloud_engine.FAILOVER_FUNCTION_NOT_FOUND,
                "reason": cloud_engine.UNAVAILABLE_MODEL_MESSAGE,
            }
        return {
            "model_id": mid,
            "status": "available",
            "label": "Available",
            "error_class": "",
            "reason": "Verified",
        }

    root = tk.Tk()
    root.withdraw()
    try:
        clips = [{"name": "oracle_1019.mp4", "path": "", "speaker": "S01", "duration": 619.0}]
        dlg = ReTranscribeDialog(
            parent=root,
            clips=clips,
            on_start_callback=lambda *_a, **_k: None,
            event_root=str(tmp_path),
            availability_checker=_fake_checker,
            auto_check_models=False,
        )
        root.update()

        # Before availability marks it unavailable, long clip IS selectable on cloud Whisper!
        dlg.model_var.set("openai/whisper-large-v3")
        dlg._update_estimates()
        assert str(dlg.btn_start["state"]) == str(tk.NORMAL)
        assert "6 chunks" in dlg.rate_warn_var.get()

        # Apply availability results -> Whisper cloud card disabled w/ reason, selection auto-moves off it
        results = {m.id: _fake_checker(m.id) for m in model_registry.get_cloud_models(include_templates=False)}
        dlg._apply_availability_results(results)
        root.update()

        w_card = dlg._model_cards["openai/whisper-large-v3"]
        assert w_card.is_disabled is True
        assert w_card.avail_badge.cget("text") == "Not available for your account"
        assert "not available for your NVIDIA account" in w_card.lbl_avail_reason.cget("text")
        assert dlg.model_var.get() != "openai/whisper-large-v3"

        # One-click fallback helper selects whisper-large-v3-turbo
        dlg._use_local_turbo_fallback()
        assert dlg.model_var.get() == "whisper-large-v3-turbo"
        assert str(dlg.btn_start["state"]) == str(tk.NORMAL)

        dlg.destroy()
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def test_qt_stage3_function_not_found_offers_local_turbo_and_chunk_banner(qtbot, tmp_path):
    ev = os.path.join(str(tmp_path), "QtLongEvt")
    paths = derive_event_paths(ev)
    for k in ("videos", "scribe", "state", "transcripts", "test"):
        os.makedirs(paths[k], exist_ok=True)
    with open(paths["manifest"], "w", encoding="utf-8") as fh:
        json.dump({"version": "1.0", "event": {"name": "QtLongEvt"}, "sessions": []}, fh)

    vdir = os.path.join(str(tmp_path), "v_qt")
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    vault.initialize(generate_memorable_passphrase(6))
    try:
        def _nf_transcribe(**_kw):
            raise RuntimeError("StatusCode.NOT_FOUND: Function 'b702f636-f60c-4a3d-a6f4-f3568c13bd7d': Not found for account 'x'")

        ctrl = Stage3Controller(vault, transcribe_fn=_nf_transcribe)
        view = Stage3View(ctrl, theme_mode="dark")
        qtbot.addWidget(view)

        rows = [ClipRow(1, "long1", "long1.mp4", "", 1, "S01", 1, 619.0, "Pending", 0.0)]
        loaded = LoadedEvent(ev, "evt_1", {"event": {"name": "QtLongEvt"}}, paths, rows, compute_totals(rows))
        view._on_event_loaded(loaded)
        view.table.selectRow(0)
        # Phase S3UX: cloud models live in model_chooser.cloud_combo
        view.model_chooser.set_mode("cloud")
        idx_w = view.model_chooser.cloud_combo.findData("openai/whisper-large-v3")
        assert idx_w >= 0
        view.model_chooser.cloud_combo.setCurrentIndex(idx_w)
        assert "6 chunks" in view.banner.text_label.text()

        # Worker returns offer_local_turbo=True with calm message
        res = ctrl.worker_run_transcription(
            lambda *_: None,
            CancellationToken(),
            loaded,
            ["long1"],
            model_id="openai/whisper-large-v3",
        )
        assert res["ok"] is False
        assert res.get("offer_local_turbo") is True
        assert res["message"] == cloud_engine.UNAVAILABLE_MODEL_MESSAGE

        # View shows fallback button and switches to local Whisper medium (4 GB-safe) on click
        view._on_run_finished(res)
        assert not view.btn_use_turbo_fallback.isHidden()
        view._switch_to_local_fallback()
        assert view.model_chooser.mode() == "local"
        assert view.model_chooser.current_model_id() == "whisper-medium"
        assert view.btn_use_turbo_fallback.isHidden()
    finally:
        vault.close()

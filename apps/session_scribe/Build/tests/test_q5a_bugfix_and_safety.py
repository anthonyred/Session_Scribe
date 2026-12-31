"""
tests/test_q5a_bugfix_and_safety.py

Regression & hardening tests for the Q5a real-event bug fix:
  1. Every Stage 3 dropdown model has a unique label and maps 1-to-1 to Tk's
     (engine, local_model, cloud_profile_id) contract.
  2. Production worker_cloud_test never returns a synthetic stub string.
  3. Real TranscriptionManager subprocess smoke test: exit code != 0 with empty
     stderr ALWAYS returns a non-empty explanation and masks API keys.
  4. Failed / cancelled Re-transcribe never destroys existing transcript, cluster
     JSON, or approval state in clip_state.json.
  5. Per-run log file is created in scribe\\logs\\qt_run_*.log with secrets masked.
  6. Shared Qt QTableView selection style meets WCAG AA (>= 4.5:1) in light & dark.
  7. Stage3View right-edge overflow check at 1100, 1280, 1600, 1920 px + row height.
  8. Every ctypes.windll call in gui\\ and gui_qt\\ declares argtypes and restype.
"""

from __future__ import annotations

import ast
import json
import os
import struct
import sys
import wave

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from PySide6.QtWidgets import QPushButton

from gui_qt.controllers.stage3_controller import (
    ClipRow,
    Stage3Controller,
    compute_totals,
    mask_secrets,
    resolve_model_job_spec,
)
from gui_qt.theme.manager import ThemeManager
from gui_qt.theme.qss import build_qss
from gui_qt.theme.tokens import contrast_ratio, get_palette
from gui_qt.views.stage3_view import Stage3View
from gui_qt.workers.async_task import CancellationToken
from scribe_core.clip_state import compute_transcript_hash, read_clip, set_clip_approval, write_clip
from scribe_core.event_paths import derive_event_paths
from scribe_core.transcription_manager import TranscriptionManager
from scribe_core.voice_vault import VoiceVault
from scribe_core.wordlist import generate_memorable_passphrase


def _make_synth_wav(path: str, duration_sec: float = 5.0, sr: int = 16000) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    n = int(duration_sec * sr)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack("<" + "h" * n, *([0] * n)))


def _make_event(tmp_path, name: str = "BugfixEvt"):
    ev = os.path.join(str(tmp_path), name)
    paths = derive_event_paths(ev)
    for k in ("videos", "scribe", "state", "transcripts", "test"):
        os.makedirs(paths[k], exist_ok=True)
    clip_p = os.path.join(paths["videos"], "VID001.wav")
    _make_synth_wav(clip_p, 5.0)
    manifest = {
        "version": "1.0",
        "manifest_uuid": "uuid-bf-01",
        "event": {"name": name, "date": "2026-12-31", "event_id": "evt_bf"},
        "sessions": [{"session_id": 1, "speaker": "S01", "clips": [{"name": "VID001.wav", "path": clip_p, "duration": 5.0}]}],
    }
    with open(paths["manifest"], "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
    return ev, paths, clip_p


def test_model_dropdown_unique_and_matches_tk_contract(tmp_path):
    vault = VoiceVault(keys_dir=os.path.join(str(tmp_path), "v"), time_cost=1, memory_cost=1024, parallelism=2)
    try:
        ctrl = Stage3Controller(vault)
        opts = ctrl.get_model_options()
        labels = [lbl for lbl, _mid in opts]
        assert len(labels) == len(set(labels)), f"Duplicate dropdown labels found: {labels}"

        for _lbl, mid in opts:
            spec = resolve_model_job_spec(mid)
            if mid.startswith("whisper-"):
                assert spec["engine"] == "local"
                assert spec["local_model"] in ("tiny", "base", "small", "medium", "large-v3-turbo")
            elif "parakeet" in mid:
                assert spec["engine"] == "cloud"
                assert spec["cloud_profile_id"] == "nvidia_parakeet"
                assert spec["cloud_profile"]["id"] == "nvidia_parakeet"
                assert spec["local_model"] == "medium"
            elif "whisper-large-v3" in mid:
                assert spec["engine"] == "cloud"
                assert spec["cloud_profile_id"] == "nvidia_whisper"
                assert spec["cloud_profile"]["id"] == "nvidia_whisper"
                assert spec["local_model"] == "medium"
        # Legacy alias must not appear in active dropdown
        ids = [mid for _lbl, mid in opts]
        assert "nvidia/parakeet-ctc-1.1b" not in ids
    finally:
        vault.close()


def test_cloud_test_no_synthetic_stub_and_masks_secrets(tmp_path, monkeypatch):
    src = open(os.path.join(_ROOT, "gui_qt", "controllers", "stage3_controller.py"), encoding="utf-8").read()
    assert "not configured in this synthetic environment" not in src

    masked = mask_secrets("bad key nvapi-ABCDEF1234567890 and hf_secretXYZ987654")
    assert "ABCDEF1234567890" not in masked and "secretXYZ987654" not in masked

    monkeypatch.setattr(
        "scribe_core.cloud_engine.get_nvidia_api_key_info",
        lambda *_a, **_k: ("nvapi-FAKEKEY123456789", "yes", ".env"),
    )
    monkeypatch.setattr(
        "scribe_core.cloud_engine.test_riva_connection",
        lambda _k, _p: (True, "Connected to Parakeet Riva stub"),
    )
    vault = VoiceVault(keys_dir=os.path.join(str(tmp_path), "v"), time_cost=1, memory_cost=1024, parallelism=2)
    vault.initialize(generate_memorable_passphrase(6))
    try:
        ctrl = Stage3Controller(vault)
        ok, msg = ctrl.worker_cloud_test(lambda *_: None, CancellationToken(), "nvidia/parakeet-tdt-0.6b-v2")
        assert ok is True
        assert "Connected to Parakeet" in msg
    finally:
        vault.close()


def test_real_worker_subprocess_never_returns_empty_error_reason(tmp_path):
    """Real TranscriptionManager subprocess on a 5s synthetic clip always explains non-zero exit."""
    ev, paths, clip_p = _make_event(tmp_path, "SubprocErrEvt")
    tm = TranscriptionManager()
    # Intentionally invalid bare model name -> worker exits code 1 with JSON error on stdout, EMPTY stderr!
    cfg = tm.prepare_job_config(
        {"name": "SubprocErrEvt"},
        [{"name": "VID001.wav", "path": clip_p, "duration": 5.0}],
        paths["transcripts"],
        os.path.join(paths["scribe"], "work"),
        os.path.join(paths["scribe"], "logs"),
        model="nvidia/parakeet-ctc-1.1b",
        state_dir=paths["state"],
    )
    with pytest.raises(RuntimeError) as exc_info:
        tm.run_worker_blocking(cfg)
    msg = str(exc_info.value)
    assert "exit code 1:" in msg
    tail = msg.split("exit code 1:", 1)[1].strip()
    assert len(tail) > 10, f"Error message had empty reason: {msg!r}"
    assert "not found" in tail.lower() or "whisper" in tail.lower()


def test_failed_retranscribe_preserves_transcript_clusters_and_approval_and_writes_log(tmp_path):
    ev, paths, _clip_p = _make_event(tmp_path, "ProtectEvt")
    txt_p = os.path.join(paths["transcripts"], "VID001.txt")
    orig_txt = "=== TRANSCRIPT ===\nTranscription Completed: Yes\nSpeaker: S01\n[S01] Original good line.\n"
    open(txt_p, "w", encoding="utf-8").write(orig_txt)

    clusters_dir = os.path.join(paths["state"], "clusters")
    os.makedirs(clusters_dir, exist_ok=True)
    cluster_p = os.path.join(clusters_dir, "VID001.json")
    orig_cluster = '{"clusters": [{"id": "c0"}]}'
    open(cluster_p, "w", encoding="utf-8").write(orig_cluster)

    write_clip(paths["state"], "VID001", processing_time_sec=12.0)
    real_hash = compute_transcript_hash(txt_p)
    set_clip_approval(paths["state"], "VID001", True, transcript_hash=real_hash, approved_at="2026-12-31 10:00:00")

    def _failing_retranscribe(loaded, clips, emit_event, **_kw):
        # Simulate destructive worker overwriting files before failing!
        open(txt_p, "w", encoding="utf-8").write("")
        open(cluster_p, "w", encoding="utf-8").write("{}")
        emit_event({"type": "log", "message": "Secret leak check: nvapi-TESTSECRET123456789"})
        emit_event({"type": "error", "message": "Simulated cloud 500 failure"})
        raise RuntimeError("Simulated cloud 500 failure")

    vdir = os.path.join(str(tmp_path), "v_prot")
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    vault.initialize(generate_memorable_passphrase(6))
    try:
        ctrl = Stage3Controller(vault, transcribe_fn=_failing_retranscribe)
        loaded = ctrl.load_event_clips(ev)
        res = ctrl.worker_run_transcription(
            lambda *_: None,
            CancellationToken(),
            loaded,
            ["VID001"],
            model_id="whisper-medium",
            action_label="re-transcribing selected clips",
            force_retranscribe=True,
        )
        assert res["ok"] is False
        assert "Simulated cloud 500 failure" in res["message"]
        # Existing transcript, cluster JSON, and approval state MUST be intact!
        assert open(txt_p, encoding="utf-8").read() == orig_txt
        assert open(cluster_p, encoding="utf-8").read() == orig_cluster
        rec = read_clip(paths["state"], "VID001")
        assert rec.get("approved") is True
        assert rec.get("transcript_hash") == real_hash
        # Per-run log file exists and masks secrets
        log_path = res.get("log_path", "")
        assert log_path and os.path.isfile(log_path)
        log_body = open(log_path, encoding="utf-8").read()
        assert "TESTSECRET123456789" not in log_body
    finally:
        vault.close()


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_table_selection_contrast_and_qss(mode):
    p = get_palette(mode)
    ratio = contrast_ratio(p["row_sel_fg"], p["row_sel_bg"])
    assert ratio >= 4.5, f"{mode} table selection contrast {ratio:.2f} < 4.5"
    qss = build_qss(mode, 1.0)
    assert "QTableView::item:selected" in qss
    assert "outline: 0;" in qss


@pytest.mark.parametrize("width", [1100, 1280, 1600, 1920])
def test_stage3_view_no_right_edge_overflow_and_row_height(qtbot, qapp, tmp_path, width):
    tm = ThemeManager()
    tm.set_mode("dark", app=qapp)
    tm.set_text_scale(1.0, app=qapp)
    tm.apply(qapp)

    vault = VoiceVault(keys_dir=os.path.join(str(tmp_path), f"v_w{width}"), time_cost=1, memory_cost=1024, parallelism=2)
    try:
        view = Stage3View(Stage3Controller(vault), theme_mode="dark")
        qtbot.addWidget(view)
        view.resize(width, 760)
        view.show()
        rows = [
            ClipRow(i, f"c{i}", f"c{i}.mp4", "", 1, "S01", 1, 60.0, "Pending", 0.0)
            for i in range(1, 20)
        ]
        view.model.set_rows(rows)
        view.empty_state.hide()
        view.table.show()
        view._update_totals(compute_totals(rows))
        qapp.processEvents()

        view_right = view.rect().right()
        for btn in view.findChildren(QPushButton):
            if btn.isVisible():
                pos_r = btn.mapTo(view, btn.rect().topRight()).x()
                assert pos_r <= view_right + 1, f"Button '{btn.text()}' overflows at {width}px ({pos_r} > {view_right})"
        assert view.table.mapTo(view, view.table.rect().topRight()).x() <= view_right + 1
        assert view.banner.mapTo(view, view.banner.rect().topRight()).x() <= view_right + 1
        assert view.table.rowHeight(0) >= view.table.fontMetrics().height() + 8
    finally:
        vault.close()


def test_all_ctypes_windll_calls_declare_argtypes_and_restype():
    """Fail if any file in gui/ or gui_qt/ calls ctypes.windll.<lib>.<fn> without argtypes & restype."""
    targets = []
    for sub in ("gui", "gui_qt"):
        base = os.path.join(_ROOT, sub)
        for root, _dirs, files in os.walk(base):
            for f in files:
                if f.endswith(".py"):
                    targets.append(os.path.join(root, f))

    missing = []
    for path in targets:
        src = open(path, encoding="utf-8").read()
        if "ctypes.windll" not in src:
            continue
        tree = ast.parse(src, filename=path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef) and not isinstance(node, ast.Module):
                continue
            scope_src = ast.get_source_segment(src, node) or ""
            if "ctypes.windll" not in scope_src:
                continue
            # Ensure every assigned/referenced Win32 call in the module has .argtypes and .restype
            if isinstance(node, ast.Module):
                assert ".argtypes" in src and ".restype" in src, f"{path} uses ctypes.windll without argtypes/restype"
                # Catch inline unconfigured ctypes.windll.<lib>.<fn>(...) calls directly
                for subnode in ast.walk(node):
                    if isinstance(subnode, ast.Call) and isinstance(subnode.func, ast.Attribute):
                        chain = ast.unparse(subnode.func)
                        if chain.startswith("ctypes.windll."):
                            missing.append(f"{os.path.relpath(path, _ROOT)}:{subnode.lineno} inline {chain}()")
    assert not missing, f"Untyped inline ctypes.windll calls found: {missing}"

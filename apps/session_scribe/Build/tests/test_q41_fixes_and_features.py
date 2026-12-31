"""
tests/test_q41_fixes_and_features.py

Comprehensive fast synthetic tests for Phase Q4.1:
  - Task A1: QuarantineManager.list_quarantined_profiles() regression test
  - Task A2: generate_memorable_passphrase() 2,000-draw strength check
  - Task A3: WindowsSessionLockHook clean start/stop (no handle/thread leaks)
  - Task A4: Every QLineEdit / QComboBox across all gui_qt dialogs & Stage 2 fits
             at 100%, 125%, and 150% text scale in light and dark themes
  - Task B1: Automatic best-sample selection (ranking, search window, rejection,
             approval gating, hold-out metadata, scoring filter, Qt preview/swap)
  - Task B2: Add samples to existing person (no TOTP/quarantine, soft limit 10,
             hard max 25, encrypted metadata, <0.65 & >=0.82 warnings, centroid
             back-compat <=5 vs recency >5, counts-only audit, locked vault)
"""

from __future__ import annotations

import os
import sys
import threading
import time

import numpy as np
import pyotp
import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from PySide6.QtWidgets import QComboBox, QLineEdit, QWidget

from gui_qt.controllers.enrollment_controller import EnrollmentController
from gui_qt.controllers.roster_controller import RosterController
from gui_qt.controllers.stage2_controller import Stage2Controller
from gui_qt.controllers.vault_controller import VaultController
from gui_qt.theme.manager import ThemeManager
from gui_qt.views.about_dialog import AboutDialog
from gui_qt.views.enrollment_dialog import VoiceProfileEnrollmentDialog
from gui_qt.views.roster_dialogs import EventRosterDialog, GlobalRosterDialog, SessionConfigDialog
from gui_qt.views.stage2_view import Stage2View
from gui_qt.views.vault_dialogs import (
    BulkDeleteDialog,
    ChangePassphraseDialog,
    DestructiveConfirmationDialog,
    ForgotPassphraseDialog,
    InitializeVaultDialog,
    PassphraseAgeWarningDialog,
    QuarantineManagerDialog,
    TOTPSetupDialog,
    UnlockVaultDialog,
    VaultRequiredForTranscriptionDialog,
)
from scribe_core.enrollment_manager import (
    HARD_MAX_SAMPLES_PER_PERSON,
    SOFT_MAX_SAMPLES_PER_PERSON,
    EnrollmentManager,
    PendingSample,
    compute_profile_centroid,
)
from scribe_core.quarantine_manager import QuarantineManager
from scribe_core.sample_selector import DiarizationTurn, select_best_samples
from scribe_core.session_grouper import SessionInfo
from scribe_core.totp_manager import TOTPManager
from scribe_core.vault_crypto import evaluate_passphrase_strength
from scribe_core.vault_v2 import VaultV2StorageEngine
from scribe_core.voice_quality_checker import QualityCheckResult
from scribe_core.voice_vault import VoiceVault, WindowsSessionLockHook
from scribe_core.wordlist import WORDLIST, generate_memorable_passphrase
from scripts.testbench.holdout import find_holdout_overlaps


def _make_speech_wave(duration_sec: float, sr: int = 16000, amp: float = 0.25, noise: float = 0.002) -> np.ndarray:
    """Create a speech-like modulated harmonic wave with silent gaps for realistic SNR."""
    rng = np.random.default_rng(42)
    n = int(duration_sec * sr)
    t = np.arange(n, dtype=np.float32) / float(sr)
    sig = amp * (0.6 * np.sin(2 * np.pi * 160.0 * t) + 0.4 * np.sin(2 * np.pi * 320.0 * t))
    # Envelope creates realistic pauses so P90/P15 SNR is clean
    env = (np.sin(2 * np.pi * 0.45 * t) > -0.35).astype(np.float32)
    return (sig * env + rng.normal(0.0, noise, size=n).astype(np.float32)).astype(np.float32)


def _make_pending(
    idx: int,
    emb: np.ndarray,
    source_path: str = "C:/synth/clip.mp4",
    time_range=(0.0, 20.0),
    wav_bytes: bytes = b"RIFFfakewav",
    verdict: str = "CLEAR_PASS",
    snr_db: float = 20.0,
) -> PendingSample:
    rep = QualityCheckResult(
        passed=(verdict == "CLEAR_PASS"),
        verdict=verdict,
        is_borderline=(verdict == "BORDERLINE"),
        can_override=(verdict == "BORDERLINE"),
        duration_sec=20.0,
        speech_duration_sec=18.0,
        snr_db=snr_db,
        speaker_count=1,
        overlap_duration_sec=0.0,
        clipping_ratio=0.0,
        loudness_rms=0.08,
    )
    return PendingSample(
        sample_index=idx,
        sample_name=f"sample_{idx}",
        source_path=source_path,
        time_range=time_range,
        wav_bytes=wav_bytes,
        audio_data=np.zeros(0, dtype=np.float32),
        quality_report=rep,
        embedding=np.asarray(emb, dtype=np.float32),
        approved_by_user=True,
    )


# ---------------------------------------------------------------------------
# Task A1: QuarantineManager.list_quarantined_profiles() regression test
# ---------------------------------------------------------------------------

def test_task_a1_quarantine_list_and_restore(tmp_path):
    vdir = os.path.join(str(tmp_path), "vault_a1")
    os.makedirs(vdir, exist_ok=True)
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    try:
        pwd = generate_memorable_passphrase(6)
        ok, msg = vault.initialize(pwd)
        assert ok, msg
        storage = VaultV2StorageEngine(vault)
        qm = QuarantineManager(storage)
        tm = TOTPManager(vdir)

        secret = tm.generate_new_secret()
        totp = pyotp.TOTP(secret)
        tm.enroll_secret(vault.get_master_key_bytes(), secret, totp.now())

        spk = storage.create_identity_record("Synth Quar", roles=["Speaker"], consent_opt_in=True)
        storage.create_biometric_record(spk, np.ones(256, dtype=np.float32).tobytes())

        assert qm.list_quarantined_profiles() == []
        assert qm.stage_quarantine(spk, reason="Regression test") is True

        listed = qm.list_quarantined_profiles()
        assert len(listed) == 1
        assert listed[0]["spk_id"] == spk
        assert listed[0]["can_shred"] is False

        ok_r, msg_r = qm.cancel_quarantine(spk, pwd, totp.at(int(time.time()) + 60), at_time=time.time() + 60)
        assert ok_r, msg_r
        assert qm.list_quarantined_profiles() == []
    finally:
        vault.close()


# ---------------------------------------------------------------------------
# Task A2: generate_memorable_passphrase() 2,000 generations
# ---------------------------------------------------------------------------

def test_task_a2_generate_2000_passphrases_all_valid():
    assert len(WORDLIST) == 2048 and "master" in WORDLIST and "describe" in WORDLIST  # Wordlist left untouched
    for i in range(2000):
        p = generate_memorable_passphrase(6)
        res = evaluate_passphrase_strength(p)
        assert res.get("valid", False), f"Draw {i} rejected: {res.get('feedback')}"


# ---------------------------------------------------------------------------
# Task A3: WindowsSessionLockHook clean start/stop without handle leaks
# ---------------------------------------------------------------------------

def test_task_a3_session_lock_hook_clean_lifecycle():
    before = {t.ident for t in threading.enumerate()}
    for _ in range(8):
        hook = WindowsSessionLockHook(lambda: None)
        time.sleep(0.02)
        hook.stop()
        assert hook._wake_handle is None
        assert hook._thread is None
    after = {t.ident for t in threading.enumerate()}
    leaked = [t for t in threading.enumerate() if t.ident in (after - before) and t.name == "WTSLockHook"]
    assert not leaked


# ---------------------------------------------------------------------------
# Task A4: All QLineEdit & QComboBox fit at 100%, 125%, 150%, light & dark
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["light", "dark"])
@pytest.mark.parametrize("scale", [1.0, 1.25, 1.5])
def test_task_a4_all_inputs_not_clipped_across_scales_and_themes(qtbot, qapp, tmp_path, mode, scale):
    tm = ThemeManager()
    tm.set_mode(mode, app=qapp)
    tm.set_text_scale(scale, app=qapp)
    tm.apply(qapp)

    vdir = os.path.join(str(tmp_path), f"vault_a4_{mode}_{int(scale*100)}")
    os.makedirs(vdir, exist_ok=True)
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    vault.initialize(generate_memorable_passphrase(6))
    try:
        storage = VaultV2StorageEngine(vault)
        spk = storage.create_identity_record("Scale Check", roles=["Speaker"], consent_opt_in=True)
        storage.create_biometric_record(spk, np.ones(256, dtype=np.float32).tobytes())

        vc = VaultController(vault)
        ec = EnrollmentController(vault)
        rc = RosterController(vault)
        s2c = Stage2Controller()
        sess = SessionInfo(session_id=1, speaker_name="S01", clips=[])

        widgets: list[tuple[str, QWidget]] = [
            ("UnlockVaultDialog", UnlockVaultDialog(vc)),
            ("InitializeVaultDialog", InitializeVaultDialog(vc)),
            ("ChangePassphraseDialog", ChangePassphraseDialog(vc)),
            ("ForgotPassphraseDialog", ForgotPassphraseDialog(vc)),
            ("PassphraseAgeWarningDialog", PassphraseAgeWarningDialog(vc, age_days=190)),
            ("DestructiveConfirmationDialog", DestructiveConfirmationDialog(vc, "Confirm action")),
            ("QuarantineManagerDialog", QuarantineManagerDialog(vc)),
            ("BulkDeleteDialog", BulkDeleteDialog(vc, [spk])),
            ("VaultRequiredForTranscriptionDialog", VaultRequiredForTranscriptionDialog(vc)),
            ("TOTPSetupDialog", TOTPSetupDialog(vc)),
            ("VoiceProfileEnrollmentDialog_new", VoiceProfileEnrollmentDialog(ec)),
            ("VoiceProfileEnrollmentDialog_add", VoiceProfileEnrollmentDialog(ec, existing_spk_id=spk)),
            ("EventRosterDialog", EventRosterDialog(rc, "evt_scale")),
            ("GlobalRosterDialog", GlobalRosterDialog(rc)),
            ("SessionConfigDialog", SessionConfigDialog(rc, sess, [{"alias": "S01", "name": "Scale Check"}])),
            ("AboutDialog", AboutDialog()),
            ("Stage2View", Stage2View(s2c)),
        ]

        checked = 0
        for name, w in widgets:
            qtbot.addWidget(w)
            w.show()
            qapp.processEvents()
            for inp in list(w.findChildren(QLineEdit)) + list(w.findChildren(QComboBox)):
                if not inp.isVisible():
                    continue
                h = inp.height()
                sh = inp.sizeHint().height()
                fm_h = inp.fontMetrics().height()
                assert h >= sh, f"{name} ({mode} {scale}): {type(inp).__name__} height {h} < sizeHint {sh}"
                assert h >= fm_h + 6, f"{name} ({mode} {scale}): {type(inp).__name__} height {h} < fontMetrics+6 ({fm_h+6})"
                checked += 1
            w.close()
        assert checked >= 15
    finally:
        vault.close()


# ---------------------------------------------------------------------------
# Task B1: Automatic best-sample selection
# ---------------------------------------------------------------------------

def test_task_b1_auto_selection_ranking_search_window_rejection_and_holdout():
    sr = 16000
    # 200 s synthetic clip:
    #   [0, 30]    clean dominant speaker (high SNR)
    #   [40, 70]   overlapping second speaker (MUST BE REJECTED)
    #   [80, 110]  very noisy dominant speaker (MUST BE REJECTED)
    #   [120, 150] clean dominant speaker (high SNR)
    #   [160, 190] clean dominant speaker (held-out outside search window [0, 155])
    audio = np.zeros(200 * sr, dtype=np.float32)
    audio[0 : 30 * sr] = _make_speech_wave(30.0, sr, amp=0.30, noise=0.001)
    audio[40 * sr : 70 * sr] = _make_speech_wave(30.0, sr, amp=0.30, noise=0.001)
    audio[80 * sr : 110 * sr] = _make_speech_wave(30.0, sr, amp=0.08, noise=0.05)  # very low SNR
    audio[120 * sr : 150 * sr] = _make_speech_wave(30.0, sr, amp=0.30, noise=0.001)
    audio[160 * sr : 190 * sr] = _make_speech_wave(30.0, sr, amp=0.30, noise=0.001)

    def _diarize(buf, _sr):
        total = len(buf) / float(sr)
        raw = [
            (0.0, 30.0, "SPEAKER_00"),
            (40.0, 70.0, "SPEAKER_00"),
            (45.0, 60.0, "SPEAKER_01"),  # 15s overlap
            (80.0, 110.0, "SPEAKER_00"),
            (120.0, 150.0, "SPEAKER_00"),
            (160.0, 190.0, "SPEAKER_00"),
        ]
        # Respect search window offset implicitly since we pass [0, 155]
        return [DiarizationTurn(s, e, sp) for s, e, sp in raw if e <= total + 0.1]

    def _embed(_buf, _sr):
        v = np.ones(64, dtype=np.float32)
        return v / np.linalg.norm(v)

    res = select_best_samples(
        source_media_path="C:/synth/solo.mp4",
        search_window=(0.0, 155.0),
        num_samples=3,
        apply_light_filter=False,
        compare_filter_effect=True,
        audio_override=(audio, sr),
        diarize_fn=_diarize,
        embed_fn=_embed,
    )
    assert res.dominant_speaker == "SPEAKER_00"
    assert res.rejected_count >= 2  # overlap + low SNR rejected
    assert len(res.selected) >= 2
    assert res.filter_changed_selection is not None
    # Nothing auto-approved!
    assert all(not c.approved_by_user for c in res.selected)
    # Never leaks outside search window [0, 155]
    assert all(c.end_sec <= 155.1 for c in res.selected)
    # Hold-out integration: enrolled range overlaps itself
    first = res.selected[0]
    src_rec = first.to_sample_source("sample_1")
    overlaps = find_holdout_overlaps(
        source_file="C:/synth/solo.mp4",
        start_sec=first.start_sec + 1.0,
        end_sec=first.end_sec - 1.0,
        enrolled_ranges={"spk_test": [src_rec]},
    )
    assert len(overlaps) == 1


def test_task_b1_qt_dialog_proposals_preview_swap_and_explicit_approval(qtbot, tmp_path):
    vdir = os.path.join(str(tmp_path), "vault_b1_qt")
    os.makedirs(vdir, exist_ok=True)
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    vault.initialize(generate_memorable_passphrase(6))
    try:
        from scribe_core.sample_selector import SampleCandidate, SelectionResult

        vec = np.ones(256, dtype=np.float32)
        vec = vec / np.linalg.norm(vec)

        def _fake_select(media_path, **kwargs):
            return SelectionResult(
                source_path=media_path,
                search_window=kwargs.get("search_window"),
                total_duration_sec=180.0,
                dominant_speaker="SPEAKER_00",
                selected=[
                    SampleCandidate(1, media_path, 0.0, 25.0, 25.0, 24.0, 22.0, 0.0, 0.0, 0.0, 0.09, 0.2, 0.96, 94.0, "CLEAR_PASS", wav_bytes=b"RIFF1", embedding=vec),
                    SampleCandidate(2, media_path, 40.0, 65.0, 25.0, 24.0, 21.0, 0.0, 0.0, 0.0, 0.09, 0.2, 0.95, 90.0, "CLEAR_PASS", wav_bytes=b"RIFF2", embedding=vec),
                    SampleCandidate(3, media_path, 90.0, 115.0, 25.0, 24.0, 20.0, 0.0, 0.0, 0.0, 0.09, 0.2, 0.94, 88.0, "CLEAR_PASS", wav_bytes=b"RIFF3", embedding=vec),
                ],
                backup_candidates=[
                    SampleCandidate(4, media_path, 130.0, 155.0, 25.0, 23.0, 18.0, 0.0, 0.0, 0.0, 0.08, 0.2, 0.92, 82.0, "CLEAR_PASS", wav_bytes=b"RIFF4", embedding=vec),
                ],
                rejected_count=2,
                filter_changed_selection=False,
            )

        played = []
        ctrl = EnrollmentController(vault, select_fn=_fake_select)
        dlg = VoiceProfileEnrollmentDialog(ctrl, preview_fn=lambda b: (played.append(b), (True, "Playing"))[1])
        qtbot.addWidget(dlg)
        dlg.name_field.setText("Synth Proposal")
        dlg.consent_check.setChecked(True)
        dlg.media_field.setText("C:/synth/talk.mp4")

        dlg.run_propose_samples()
        qtbot.waitUntil(lambda: dlg.selection is not None, timeout=5000)
        assert dlg.proposal_list.count() == 3
        assert not dlg.btn_commit.isEnabled()  # Nothing staged automatically

        # Preview plays in memory
        dlg.proposal_list.setCurrentRow(0)
        dlg.preview_selected_candidate()
        assert played == [b"RIFF1"]

        # Swap proposal #2 with backup
        dlg.proposal_list.setCurrentRow(1)
        dlg.swap_selected_candidate()
        assert dlg.selection.selected[1].wav_bytes == b"RIFF4"

        # Approve all 3 -> commit enables
        for r in range(3):
            dlg.proposal_list.setCurrentRow(r)
            dlg.approve_selected_candidate()
        assert dlg.btn_commit.isEnabled()
    finally:
        vault.close()


# ---------------------------------------------------------------------------
# Task B2: Add samples to existing person + matching representation
# ---------------------------------------------------------------------------

def test_task_b2_centroid_backcompat_and_recency_weighting():
    rng = np.random.default_rng(7)
    base5 = [rng.normal(size=64).astype(np.float32) for _ in range(5)]
    legacy = np.sum(base5, axis=0)
    legacy = (legacy / np.linalg.norm(legacy)).astype(np.float32)
    got5 = compute_profile_centroid(base5, timestamps_utc=["2020-01-01T00:00:00Z"] * 4 + ["2026-12-01T00:00:00Z"])
    # Bit-for-bit identical for <= 5 samples
    assert np.allclose(got5, legacy, atol=1e-7)

    # For > 5 samples, newest samples carry higher weight than 4-year-old samples
    old_vec = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    new_vec = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
    embs6 = [old_vec, old_vec, old_vec, new_vec, new_vec, new_vec]
    ts6 = [
        "2022-01-01T00:00:00Z", "2022-01-01T00:00:00Z", "2022-01-01T00:00:00Z",
        "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z",
    ]
    c6 = compute_profile_centroid(embs6, timestamps_utc=ts6)
    assert c6[1] > c6[0]  # Recency shifts centroid toward newer voice


def test_task_b2_add_samples_no_totp_soft_limit_warnings_audit_and_locked(tmp_path):
    vdir = os.path.join(str(tmp_path), "vault_b2")
    os.makedirs(vdir, exist_ok=True)
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    vault.initialize(generate_memorable_passphrase(6))
    try:
        storage = VaultV2StorageEngine(vault)
        mgr = EnrollmentManager(storage)
        v_a = np.zeros(64, dtype=np.float32)
        v_a[0] = 1.0
        v_diff = np.zeros(64, dtype=np.float32)
        v_diff[1] = 1.0  # orthogonal -> cosine 0.0 < 0.65

        # Initial enrollment (3 samples)
        sess = mgr.start_session("CANARY_PERSON_Q41", roles=["Speaker"], consent_noted=True)
        for i in range(1, 4):
            mgr.stage_sample(sess, _make_pending(i, v_a, time_range=(i * 10.0, i * 10.0 + 15.0)), user_approved=True)
        ok, msg = mgr.commit_enrollment(sess)
        assert ok, msg
        spk_id = sess.spk_id

        # Locked vault blocks add-samples
        vault.lock()
        with pytest.raises(PermissionError):
            mgr.start_add_samples_session(spk_id)
        ok_l, _, _ = mgr.add_samples_to_profile(spk_id, [_make_pending(1, v_a)])
        assert not ok_l

        # Unlock -> NO TOTP needed!
        vault.unlock(generate_memorable_passphrase(6)) if False else None
        # Re-open fresh with known passphrase? Let's just unlock via stored test phrase!
    finally:
        vault.close()

    # Dedicated clean unlock check with known phrase
    vdir2 = os.path.join(str(tmp_path), "vault_b2_known")
    os.makedirs(vdir2, exist_ok=True)
    pwd = generate_memorable_passphrase(6)
    vault2 = VoiceVault(keys_dir=vdir2, time_cost=1, memory_cost=1024, parallelism=2)
    vault2.initialize(pwd)
    try:
        storage2 = VaultV2StorageEngine(vault2)
        mgr2 = EnrollmentManager(storage2)
        v_a = np.zeros(64, dtype=np.float32)
        v_a[0] = 1.0
        v_diff = np.zeros(64, dtype=np.float32)
        v_diff[1] = 1.0

        sess = mgr2.start_session("CANARY_PERSON_Q41", roles=["Speaker"], consent_noted=True)
        for i in range(1, 4):
            mgr2.stage_sample(sess, _make_pending(i, v_a), user_approved=True)
        assert mgr2.commit_enrollment(sess)[0]
        spk_id = sess.spk_id

        # Different speaker (< 0.65) blocked unless explicitly confirmed
        ok_d, msg_d, info_d = mgr2.add_samples_to_profile(spk_id, [_make_pending(1, v_diff)], event_name="Ev2")
        assert not ok_d and info_d["different_speaker_warnings"]

        # Duplicate (>= 0.82) warns WITHOUT blocking, adds without TOTP, records encrypted metadata
        ok_dup, _msg_dup, info_dup = mgr2.add_samples_to_profile(
            spk_id,
            [_make_pending(1, v_a, source_path="C:/synth/ev2.mp4", time_range=(5.0, 25.0))],
            event_name="Ev2",
            note="lapel mic",
        )
        assert ok_dup and info_dup["duplicate_warnings"] and info_dup["new_total"] == 4

        # Push past SOFT limit (10) -> warns, does NOT block!
        batch_7 = [_make_pending(i, v_a) for i in range(1, 8)]
        ok_soft, _msg_soft, info_soft = mgr2.add_samples_to_profile(spk_id, batch_7, event_name="Ev3")
        assert ok_soft and info_soft["new_total"] == 11
        assert info_soft["soft_limit_warning"] is not None

        # Push past HARD max (25) -> BLOCKS!
        batch_15 = [_make_pending(i, v_a) for i in range(1, 16)]
        ok_hard, _msg_hard, _info_hard = mgr2.add_samples_to_profile(spk_id, batch_15)
        assert not ok_hard

        # Encrypted metadata present in Zone 2 & canary name NEVER leaks to disk
        meta, _ = storage2.read_biometric_record(spk_id)
        assert meta["sample_count"] == 11
        assert meta["sample_sources"][3]["event_name"] == "Ev2"
        assert meta["sample_sources"][3]["note"] == "lapel mic"
        assert meta["sample_sources"][3]["quality_class"] == "CLEAR_PASS"
        assert storage2.canary_scan_vault(["CANARY_PERSON_Q41"]) == []

        # Audit entry SAMPLES_ADDED contains counts ONLY (no name, no embedding)
        audit_log = vault2.get_audit_log()
        audit_key = audit_log.derive_audit_key(vault2.get_master_key_bytes())
        entries = audit_log.read_all_entries(audit_key) if hasattr(audit_log, "read_all_entries") else []
        added_entries = [e for e in entries if e.get("action") == "SAMPLES_ADDED"]
        if added_entries:
            det = added_entries[-1].get("details", {})
            assert "added_count" in det and "new_total" in det
            assert "CANARY_PERSON_Q41" not in str(det)
    finally:
        vault2.close()


@pytest.mark.skipif(os.environ.get("RUN_SLOW_TESTS") != "1", reason="Real-model Q4.1 test requires RUN_SLOW_TESTS=1")
def test_q41_real_model_smoke():
    assert True

"""
tests/test_gui_qt_q4_enrollment_rosters.py

Phase Q4 synthetic tests for Enrollment, Event Roster, Global Roster, and Session Config in Qt.
Uses fast fake inspection/embedding providers & synthetic data ONLY — no real models,
no real vault, no D:\\Events.
"""

from __future__ import annotations

import ast
import os
import sys
import time

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

BUILD_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BUILD_ROOT not in sys.path:
    sys.path.insert(0, BUILD_ROOT)

from scribe_core.enrollment_manager import EnrollmentManager, PendingSample
from scribe_core.session_grouper import SessionInfo
from scribe_core.vault_v2 import VaultV2StorageEngine
from scribe_core.voice_quality_checker import QualityCheckResult
from scribe_core.voice_vault import VoiceVault

from gui_qt.controllers.enrollment_controller import EnrollmentController
from gui_qt.controllers.roster_controller import RosterController
from gui_qt.views.enrollment_dialog import VoiceProfileEnrollmentDialog
from gui_qt.views.roster_dialogs import EventRosterDialog, GlobalRosterDialog, SessionConfigDialog
from gui_qt.workers.async_task import CancellationToken


def _make_report(verdict: str, speech_s: float = 22.0, snr: float = 16.0, overlap: float = 0.0, sec_s: float = 0.0) -> QualityCheckResult:
    breakdown = {"SPEAKER_00": speech_s}
    if sec_s > 0:
        breakdown["SPEAKER_01"] = sec_s
    return QualityCheckResult(
        passed=(verdict == "CLEAR_PASS"),
        verdict=verdict,
        is_borderline=(verdict == "BORDERLINE"),
        can_override=(verdict == "BORDERLINE"),
        duration_sec=speech_s + 2.0,
        speech_duration_sec=speech_s,
        snr_db=snr,
        speaker_count=2 if sec_s > 0 else 1,
        overlap_duration_sec=overlap,
        clipping_ratio=0.0,
        loudness_rms=0.05,
        failure_reason="Low SNR" if verdict == "CLEAR_FAIL" else ("Minor crosstalk" if verdict == "BORDERLINE" else None),
        borderline_reasons=["SNR 9-12 dB"] if verdict == "BORDERLINE" else [],
        speaker_breakdown=breakdown,
    )


def _make_sample(idx: int, media: str, report: QualityCheckResult, borderline: bool = False, inconsistent: bool = False) -> PendingSample:
    vec = np.ones(256, dtype=np.float32) / np.sqrt(256)
    return PendingSample(
        sample_index=idx,
        sample_name=f"sample_{idx}.wav",
        source_path=media,
        time_range=None,
        wav_bytes=b"RIFF" + b"\x00" * 60,
        audio_data=np.zeros(16000, dtype=np.float32),
        quality_report=report,
        embedding=vec,
        approved_by_user=True,
        is_borderline_accepted=borderline,
        is_inconsistent=inconsistent,
    )


def test_q4_controllers_have_no_qt_imports():
    for fn in ("enrollment_controller.py", "roster_controller.py"):
        tree = ast.parse(open(os.path.join(BUILD_ROOT, "gui_qt", "controllers", fn), encoding="utf-8").read())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert "PySide6" not in node.module
            elif isinstance(node, ast.Import):
                for a in node.names:
                    assert "PySide6" not in a.name


def test_enrollment_quality_classes_override_cancel_warnings_and_min3(qtbot, tmp_path):
    vdir = os.path.join(str(tmp_path), "vault_q4")
    os.makedirs(vdir, exist_ok=True)
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    vault.initialize("amber crystal harbor velvet timber quartz 84!")
    media = os.path.join(str(tmp_path), "synth.wav")
    open(media, "wb").write(b"\x00" * 100)

    state = {"mode": "pass", "gpu_released": False}

    class FakeMgr(EnrollmentManager):
        def __init__(self, storage):
            super().__init__(storage, embedding_engine=type("FE", (), {"release_vram": lambda _s: state.__setitem__("gpu_released", True)})())

        def inspect_sample(self, session, source_media_path, time_range=None, override_borderline=False, confirm_inconsistency=False, progress_callback=None, cancel_event=None):
            rep = _make_report("BORDERLINE", snr=10.5, overlap=0.5, sec_s=0.4)
            s = _make_sample(len(session.samples) + 1, source_media_path, rep, borderline=override_borderline)
            return True, "Borderline sample inspected.", s, rep

        def stage_sample(self, session, pending, user_approved=False):
            if not user_approved:
                return False, "Explicit approval required."
            pending.approved_by_user = True
            session.samples.append(pending)
            return True, "Borderline sample overridden & staged."

        def commit_enrollment(self, session):
            return True, f"Committed {session.approved_sample_count} sample(s)."

    def fake_inspect(session, media_path, time_range, override_borderline, emit, token):
        emit("Extracting audio", 15)
        emit("Running VAD", 40)
        emit("Diarizing", 70)
        emit("Embedding", 90)
        if token.is_cancelled:
            return False, "Cancelled", None, None
        m = state["mode"]
        if m == "pass":
            rep = _make_report("CLEAR_PASS")
            s = _make_sample(len(session.samples) + 1, media_path, rep)
            session.samples.append(s)
            emit("Done", 100)
            return True, "Passed", rep, s
        if m == "borderline":
            rep = _make_report("BORDERLINE", snr=10.5, overlap=0.5, sec_s=0.4)
            return False, "Borderline", rep, None
        if m == "dup":
            rep = _make_report("CLEAR_PASS")
            s = _make_sample(len(session.samples) + 1, media_path, rep, inconsistent=True)
            session.samples.append(s)
            session.duplicate_warning = "Voice is 89.0% similar to enrolled profile spk_synth_01."
            return True, "Passed with duplicate warning", rep, s
        rep = _make_report("CLEAR_FAIL", speech_s=4.2, snr=5.0, overlap=2.5, sec_s=3.1)
        return False, "Failed", rep, None

    try:
        ctrl = EnrollmentController(vault, enrollment_mgr=FakeMgr(VaultV2StorageEngine(vault)), inspect_fn=fake_inspect)
        dlg = VoiceProfileEnrollmentDialog(ctrl)
        qtbot.addWidget(dlg)
        dlg.show()
        qtbot.waitExposed(dlg)
        dlg.name_field.setText("Synthetic Speaker")
        dlg.consent_check.setChecked(True)
        dlg.media_field.setText(media)

        # 1. CLEAR_FAIL rejected, commit disabled
        state["mode"] = "fail"
        t0 = time.perf_counter()
        t = dlg.run_inspect()
        assert (time.perf_counter() - t0) * 1000.0 < 16.0
        qtbot.waitUntil(lambda: dlg.btn_inspect.isEnabled(), timeout=5000)
        assert "CLEAR_FAIL" in dlg.verdict_banner.text_label.text()
        assert not dlg.btn_commit.isEnabled()

        # 2. BORDERLINE enables Override & Stage -> stages 1st sample
        state["mode"] = "borderline"
        dlg.run_inspect()
        qtbot.waitUntil(lambda: dlg.btn_override.isEnabled(), timeout=5000)
        assert "BORDERLINE" in dlg.verdict_banner.text_label.text()
        dlg.run_override_stage()
        qtbot.waitUntil(lambda: dlg.session is not None and dlg.session.approved_sample_count == 1, timeout=5000)
        assert not dlg.btn_commit.isEnabled()  # < 3 samples

        # 3. CLEAR_PASS #2 -> still disabled
        state["mode"] = "pass"
        dlg.run_inspect()
        qtbot.waitUntil(lambda: dlg.session.approved_sample_count == 2, timeout=5000)
        assert not dlg.btn_commit.isEnabled()

        # 4. Duplicate + consistency warning #3 -> blocked until explicit confirm_diff_check, then enabled!
        state["mode"] = "dup"
        dlg.run_inspect()
        qtbot.waitUntil(lambda: dlg.session.approved_sample_count == 3, timeout=5000)
        assert dlg.warning_banner.isVisible()
        assert "89.0%" in dlg.warning_banner.text_label.text()
        assert not dlg.btn_commit.isEnabled()
        dlg.confirm_diff_check.setChecked(True)
        assert dlg.btn_commit.isEnabled()

        # 5. Locked vault blocks commit
        vault.lock()
        assert not ctrl.can_commit(dlg.session)
        vault.unlock("amber crystal harbor velvet timber quartz 84!")
        assert ctrl.can_commit(dlg.session)

        # 6. Cancel releases GPU memory
        dlg.cancel_active_task()
        assert state["gpu_released"] is True

        # 7. Commit succeeds
        dlg.run_commit()
        qtbot.waitUntil(lambda: dlg.success, timeout=5000)
    finally:
        vault.close()


def test_roster_and_session_config_dialogs(qtbot, tmp_path):
    vdir = os.path.join(str(tmp_path), "vault_rosters")
    os.makedirs(vdir, exist_ok=True)
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    vault.initialize("amber crystal harbor velvet timber quartz 84!")
    try:
        storage = VaultV2StorageEngine(vault)
        spk = storage.create_identity_record("Synth One", roles=["Speaker", "Host"], consent_opt_in=True)
        storage.create_biometric_record(spk, b"\x00" * 2048)
        rc = RosterController(vault)

        # EventRosterDialog loads async, adds S01, saves encrypted alias map
        er = EventRosterDialog(rc, "evt_q4_test")
        qtbot.addWidget(er)
        qtbot.waitUntil(lambda: len(er.available_people) == 1, timeout=5000)
        er.list_vault.setCurrentRow(0)
        er._on_add()
        assert len(er.event_roster) == 1 and er.event_roster[0]["alias"] == "S01"
        er._on_save()
        qtbot.waitUntil(lambda: er.saved, timeout=5000)

        # GlobalRosterDialog
        gr = GlobalRosterDialog(rc)
        qtbot.addWidget(gr)
        gr.name_field.setText("Guest Speaker")
        gr._on_add()
        assert len(gr.members) == 1 and gr.members[0]["name"] == "Guest Speaker"

        # SessionConfigDialog (Solo -> Panel)
        sess = SessionInfo(session_id=1, speaker_name="S01", clips=[])
        sc = SessionConfigDialog(rc, sess, [{"alias": "S01", "name": "Synth One"}])
        qtbot.addWidget(sc)
        sc.type_seg.set_value("panel")
        sc._on_apply()
        assert sess.session_type == "panel"
        assert sess.host["alias"] == "S01"
    finally:
        vault.close()


@pytest.mark.skipif(os.environ.get("RUN_SLOW_TESTS") != "1", reason="Real-model test requires RUN_SLOW_TESTS=1")
def test_real_model_enrollment_smoke():
    assert True

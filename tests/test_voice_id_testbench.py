"""
tests/test_voice_id_testbench.py

Fast synthetic tests for the voice identification test bench:
1. setup_bench: copy (never move), SHA-256 verification, folder structure.
2. Hold-out guard: Zone 2 biometric sample source & time-range metadata, backfill when
   missing, and rejection/exclusion of overlapping audio in build_synthetic_panel & score_run.
3. build_synthetic_panel: varied turn lengths, short interjections, overlaps, SNR noise,
   unknown speaker, and exact truth JSON beside audio.
4. make_label_sheet: ~40 random turns, strictly blank true_speaker column, roster dropdown in .xlsx & .csv.
5. score_run: exact scoring maths by lines and speaking time (summary, per-speaker,
   turn length buckets, overlap stats, confusion table, hold-out exclusion, filled .xlsx).
6. unknown-speaker test & sweep_thresholds: enrolled person omitted from roster -> [Unidentified],
   and threshold grid sweep over persisted cluster JSONs without re-transcribing.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import numpy as np
import soundfile as sf

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from scribe_core.enrollment_manager import EnrollmentManager
from scribe_core.event_roster_manager import EventRosterManager
from scribe_core.identification_engine import IdentificationConfig, save_clip_clusters_to_disk
from scribe_core.vault_v2 import VaultV2StorageEngine
from scribe_core.voice_quality_checker import QualityCheckResult
from scribe_core.voice_vault import VoiceVault

from scripts.testbench.common import (
    format_timestamp,
    parse_transcript_file,
    read_label_sheet,
    sha256_file,
    write_label_xlsx,
)
from scripts.testbench.holdout import (
    add_missing_sample_metadata,
    filter_turns_against_holdout,
    get_enrolled_holdout_info,
)
from scripts.testbench.setup_bench import setup_bench
from scripts.testbench.build_synthetic_panel import build_synthetic_panel
from scripts.testbench.make_label_sheet import make_label_sheet
from scripts.testbench.score_run import (
    format_score_report_markdown,
    load_ground_truth,
    run_unknown_speaker_test,
    score_segments_against_truth,
)
from scripts.testbench.sweep_thresholds import load_cluster_json_bundle, sweep_thresholds


def _make_sine_wav(path: str, duration_s: float, freq_hz: float, sr: int = 16000) -> str:
    t = np.linspace(0.0, duration_s, int(round(duration_s * sr)), endpoint=False, dtype=np.float32)
    # Modulate amplitude cleanly so RMS energy resembles active speech bursts
    env = (0.5 + 0.4 * np.sin(2.0 * np.pi * 2.5 * t)).astype(np.float32)
    pcm = (0.25 * env * np.sin(2.0 * np.pi * freq_hz * t)).astype(np.float32)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    sf.write(path, pcm, sr, subtype="PCM_16")
    return path


def _unit_vec(dim: int, seed_indices: list[int]) -> np.ndarray:
    v = np.zeros(dim, dtype=np.float32)
    for idx in seed_indices:
        v[idx] = 1.0
    n = float(np.linalg.norm(v))
    return (v / n).astype(np.float32) if n > 0 else v


class _DummyEmbeddingEngine:
    model_name = "pyannote/wespeaker-voxceleb-resnet34-LM"
    model_version = "1.0.0"
    model_revision = "rev_test"

    def __init__(self, emb: np.ndarray):
        self._emb = emb

    def compute_embedding(self, audio_data, sample_rate=16000, release_after=False):
        return self._emb.copy()


class TestVoiceIdTestbench(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="ss_tb_test_")
        self.keys_dir = os.path.join(self.temp_dir, "vault_keys")
        self.vault = VoiceVault(keys_dir=self.keys_dir, time_cost=1, memory_cost=1024, parallelism=2)
        ok, msg = self.vault.initialize("timber canyon pebble velvet galaxy hazard")
        self.assertTrue(ok, msg)
        self.storage = VaultV2StorageEngine(self.vault)

    def tearDown(self):
        self.vault.close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_01_setup_bench_copies_never_moves_and_verifies_hash(self):
        src_dir = os.path.join(self.temp_dir, "src_media")
        solo1 = _make_sine_wav(os.path.join(src_dir, "solo_a.wav"), 6.0, 220.0)
        panel1 = _make_sine_wav(os.path.join(src_dir, "panel_a.wav"), 8.0, 330.0)
        bench_root = os.path.join(self.temp_dir, "Dev_Bench")

        idx = setup_bench(bench_root=bench_root, solo_files=[solo1], panel_files=[panel1])

        for sub in ("solo", "panel", "truth", "reports"):
            self.assertTrue(os.path.isdir(os.path.join(bench_root, sub)), f"Missing {sub}/")
        self.assertTrue(os.path.isfile(solo1), "Original solo file must never be moved")
        self.assertTrue(os.path.isfile(panel1), "Original panel file must never be moved")

        copied_solo = os.path.join(bench_root, "solo", "solo_a.wav")
        copied_panel = os.path.join(bench_root, "panel", "panel_a.wav")
        self.assertTrue(os.path.isfile(copied_solo))
        self.assertTrue(os.path.isfile(copied_panel))
        self.assertEqual(idx["solo"][0]["sha256"], sha256_file(solo1))
        self.assertEqual(idx["solo"][0]["sha256"], sha256_file(copied_solo))
        self.assertEqual(idx["panel"][0]["sha256"], sha256_file(panel1))
        self.assertAlmostEqual(idx["solo"][0]["duration_sec"], 6.0, places=2)

    def test_02_holdout_guard_metadata_backfill_and_overlap_rejection(self):
        src_dir = os.path.join(self.temp_dir, "enrol_src")
        solo_wav = _make_sine_wav(os.path.join(src_dir, "spk_solo.wav"), 32.0, 210.0)
        emb = _unit_vec(256, [0, 1, 2])
        mgr = EnrollmentManager(self.storage, embedding_engine=_DummyEmbeddingEngine(emb))
        sess = mgr.start_session("Synthetic Canary Alice", roles=["Speaker"], consent_noted=True)

        good_q = QualityCheckResult(
            passed=True,
            verdict="CLEAR_PASS",
            is_borderline=False,
            can_override=False,
            duration_sec=10.0,
            speech_duration_sec=10.0,
            snr_db=25.0,
            speaker_count=1,
            overlap_duration_sec=0.0,
            clipping_ratio=0.0,
            loudness_rms=0.1,
        )
        with patch("scribe_core.enrollment_manager.evaluate_sample_quality", return_value=good_q):
            for s_idx, (t0, t1) in enumerate([(0.0, 4.0), (4.0, 8.0), (8.0, 12.0)], start=1):
                ok, msg, pending, _ = mgr.inspect_sample(sess, solo_wav, time_range=(t0, t1))
                self.assertTrue(ok, msg)
                st_ok, _ = mgr.stage_sample(sess, pending, user_approved=True)
                self.assertTrue(st_ok)

        c_ok, c_msg = mgr.commit_enrollment(sess)
        self.assertTrue(c_ok, c_msg)

        # Verify Zone 2 holds source_file & time_range and zero personal names
        bio_meta, _ = self.storage.read_biometric_record(sess.spk_id)
        sources = bio_meta.get("sample_sources", [])
        self.assertEqual(len(sources), 3)
        self.assertEqual(sources[0]["time_range"], [0.0, 4.0])
        self.assertEqual(sources[2]["time_range"], [8.0, 12.0])
        self.assertNotIn("Synthetic Canary Alice", json.dumps(bio_meta))

        # Unlock-via-prompt helper keeps names in memory only after re-locking
        from scripts.testbench.common import unlock_vault_through_app
        self.vault.lock()
        v2, st2 = unlock_vault_through_app(
            vault=self.vault,
            passphrase_prompt=lambda _p: "timber canyon pebble velvet galaxy hazard",
        )
        self.assertTrue(v2.is_unlocked())
        self.assertEqual(st2.resolve_speaker_name(sess.spk_id), "Synthetic Canary Alice")

        # Legacy profile missing sample_sources is flagged and backfilled
        legacy_spk = "spk_legacy0001"
        self.storage.create_biometric_record(legacy_spk, emb.tobytes(), sample_names=["sample_1"])
        ranges_by_spk, missing = get_enrolled_holdout_info(self.storage)
        self.assertIn(legacy_spk, missing)
        add_missing_sample_metadata(
            self.storage,
            legacy_spk,
            [{"sample_name": "sample_1", "source_file": solo_wav, "time_range": [12.0, 14.0]}],
        )
        ranges_by_spk2, missing2 = get_enrolled_holdout_info(self.storage)
        self.assertEqual(missing2, [])

        # Hold-out guard excludes overlapping test turns [2.0, 6.0] while keeping [20.0, 26.0]
        turns = [
            {"turn_id": 1, "start": 0.0, "end": 4.0, "source_file": solo_wav, "source_start": 2.0, "source_end": 6.0, "speakers": ["S01"]},
            {"turn_id": 2, "start": 5.0, "end": 11.0, "source_file": solo_wav, "source_start": 20.0, "source_end": 26.0, "speakers": ["S01"]},
        ]
        kept, flagged, _warnings = filter_turns_against_holdout(turns, ranges_by_spk2, mode="exclude")
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0]["turn_id"], 1)
        self.assertEqual([t["turn_id"] for t in kept], [2])

        # Attempting build_synthetic_panel when entire clip is covered by enrolment raises ValueError
        short_wav = _make_sine_wav(os.path.join(src_dir, "all_used.wav"), 10.0, 260.0)
        add_missing_sample_metadata(
            self.storage,
            legacy_spk,
            [{"sample_name": "sample_1", "source_file": short_wav, "time_range": [0.0, 10.0]}],
        )
        with self.assertRaises(ValueError):
            build_synthetic_panel(
                solo_specs=[{"alias": "S01", "path": short_wav}],
                output_audio_path=os.path.join(self.temp_dir, "panel", "should_fail.wav"),
                storage=self.storage,
            )

    def test_03_build_synthetic_panel_varied_lengths_overlaps_noise_and_unknown(self):
        src_dir = os.path.join(self.temp_dir, "solo_src")
        wav_a = _make_sine_wav(os.path.join(src_dir, "clip_a.wav"), 40.0, 200.0)
        wav_b = _make_sine_wav(os.path.join(src_dir, "clip_b.wav"), 40.0, 320.0)
        wav_u = _make_sine_wav(os.path.join(src_dir, "clip_u.wav"), 15.0, 440.0)

        # Register enrolment [0, 15s] on clip_a so synthetic panel MUST pick >= 15s only
        spk_a = "spk_hold_a"
        self.storage.create_biometric_record(spk_a, _unit_vec(256, [0]).tobytes(), sample_names=["s1"])
        add_missing_sample_metadata(
            self.storage,
            spk_a,
            [{"sample_name": "s1", "source_file": wav_a, "time_range": [0.0, 15.0]}],
        )

        out_wav = os.path.join(self.temp_dir, "Dev_Bench", "panel", "synth_01.wav")
        truth_out = os.path.join(self.temp_dir, "Dev_Bench", "truth", "synth_01.truth.json")
        res = build_synthetic_panel(
            solo_specs=[{"alias": "S01", "path": wav_a}, {"alias": "S02", "path": wav_b}],
            output_audio_path=out_wav,
            truth_path=truth_out,
            storage=self.storage,
            unknown_spec={"alias": "[Unknown]", "path": wav_u},
            snr_db=15.0,
            seed=7,
        )
        self.assertTrue(os.path.isfile(out_wav))
        self.assertTrue(os.path.isfile(os.path.splitext(out_wav)[0] + ".truth.json"))
        self.assertTrue(os.path.isfile(truth_out))

        turns = res["turns"]
        self.assertTrue(any(t["is_overlapping"] for t in turns))
        self.assertTrue(any(t["is_unknown"] for t in turns))
        self.assertTrue(any(t["duration"] < 2.5 for t in turns))
        self.assertTrue(any(2.5 <= t["duration"] <= 8.0 for t in turns))
        self.assertTrue(any(t["duration"] > 8.0 for t in turns))
        # Every slice pulled from wav_a must start >= 15.0s (held out cleanly)
        for t in turns:
            if os.path.basename(t["source_file"]) == "clip_a.wav":
                self.assertGreaterEqual(t["source_start"], 15.0)
            for comp in t.get("sources", []):
                if os.path.basename(comp["source_file"]) == "clip_a.wav":
                    self.assertGreaterEqual(comp["source_start"], 15.0)

    def test_04_make_label_sheet_blank_and_unbiased_xlsx_and_csv(self):
        tx_path = os.path.join(self.temp_dir, "panel_real.txt")
        lines = ["Clip: panel_real.mp4", "Speakers: S01 (Host), S02 (Panelist)", "-" * 40]
        for i in range(60):
            s = i * 5.0
            e = s + 4.0
            tag = "S01 (Host)" if i % 2 == 0 else "S02 (Panelist)"
            lines.append(f"[{tag}] [{format_timestamp(s)} - {format_timestamp(e)}] Sample utterance number {i+1}.")
        with open(tx_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

        xlsx_out = os.path.join(self.temp_dir, "truth", "panel_label_sheet.xlsx")
        res = make_label_sheet(
            transcript_path=tx_path,
            output_path=xlsx_out,
            roster_choices=["S01", "S02"],
            count=40,
            seed=123,
            also_csv=True,
        )
        self.assertEqual(res["sampled_count"], 40)
        self.assertEqual(len(res["written_files"]), 2)

        for wf in res["written_files"]:
            rows = read_label_sheet(wf)
            self.assertEqual(len(rows), 40)
            for r in rows:
                self.assertEqual(str(r.get("true_speaker", "")).strip(), "")
                self.assertNotIn("S01", r.get("text_snippet", ""))
                self.assertNotIn("Host", r.get("text_snippet", ""))

        # Verify Excel DataValidation & Choices sheet exist in .xlsx zip
        with zipfile.ZipFile(xlsx_out, "r") as zf:
            ws1 = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            ws2 = zf.read("xl/worksheets/sheet2.xml").decode("utf-8")
            self.assertIn("dataValidation", ws1)
            self.assertIn("Choices!$A$1:$A$", ws1)
            self.assertIn("S01", ws2)
            self.assertIn("S02", ws2)

    def test_05_score_run_maths_known_case_lines_and_time_and_sheet(self):
        src_clip = _make_sine_wav(os.path.join(self.temp_dir, "solo_clip.wav"), 30.0, 220.0)
        # Register [25.0, 30.0] in Zone 2 so turn #6 overlapping it is excluded by hold-out guard!
        spk_s1 = "spk_score_01"
        self.storage.create_biometric_record(spk_s1, _unit_vec(256, [0]).tobytes(), sample_names=["s1"])
        add_missing_sample_metadata(
            self.storage,
            spk_s1,
            [{"sample_name": "s1", "source_file": src_clip, "time_range": [25.0, 30.0]}],
        )

        truth_path = os.path.join(self.temp_dir, "panel.truth.json")
        truth_payload = {
            "panel_audio": os.path.join(self.temp_dir, "panel.wav"),
            "real_speakers": ["S01", "S02"],
            "turns": [
                {"turn_id": 1, "start": 0.0, "end": 10.0, "duration": 10.0, "speakers": ["S01"], "turn_type": "normal", "source_file": src_clip, "source_start": 0.0, "source_end": 10.0},
                {"turn_id": 2, "start": 10.0, "end": 15.0, "duration": 5.0, "speakers": ["S02"], "turn_type": "normal", "source_file": src_clip, "source_start": 10.0, "source_end": 15.0},
                {"turn_id": 3, "start": 15.0, "end": 16.5, "duration": 1.5, "speakers": ["S01"], "turn_type": "interjection", "source_file": src_clip, "source_start": 15.0, "source_end": 16.5},
                {"turn_id": 4, "start": 16.5, "end": 19.5, "duration": 3.0, "speakers": ["S01", "S02"], "turn_type": "overlap", "is_overlapping": True, "source_file": src_clip, "source_start": 16.5, "source_end": 19.5},
                {"turn_id": 5, "start": 19.5, "end": 23.5, "duration": 4.0, "speakers": ["[Unknown]"], "turn_type": "unknown", "is_unknown": True, "source_file": src_clip, "source_start": 19.5, "source_end": 23.5},
                {"turn_id": 6, "start": 23.5, "end": 27.5, "duration": 4.0, "speakers": ["S01"], "turn_type": "normal", "source_file": src_clip, "source_start": 26.0, "source_end": 29.0},
            ],
        }
        with open(truth_path, "w", encoding="utf-8") as fh:
            json.dump(truth_payload, fh)

        tx_path = os.path.join(self.temp_dir, "panel_tx.txt")
        with open(tx_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join([
                "Clip: panel.wav",
                f"[S01 (Host)] [{format_timestamp(0.0)} - {format_timestamp(10.0)}] Long host turn.",
                f"[S01 (Host)] [{format_timestamp(10.0)} - {format_timestamp(15.0)}] Misattributed S02.",
                f"[Audience] [{format_timestamp(15.0)} - {format_timestamp(16.5)}] Short interjection.",
                f"[Overlapping: S01 (Host), S02 (Panelist)] [{format_timestamp(16.5)} - {format_timestamp(19.5)}] Both talking.",
                f"[Unidentified] [{format_timestamp(19.5)} - {format_timestamp(23.5)}] Unknown guest.",
                f"[S01 (Host)] [{format_timestamp(23.5)} - {format_timestamp(27.5)}] Overlaps enrolment holdout.",
            ]) + "\n")

        parsed = parse_transcript_file(tx_path)
        truth = load_ground_truth(truth_path)
        rep = score_segments_against_truth(
            parsed["turns"],
            truth,
            video_name="panel.wav",
            storage=self.storage,
            holdout_mode="exclude",
        )

        # Turn #6 must be excluded by holdout guard -> 5 turns (23.5s) remain
        self.assertEqual(rep["holdout"]["overlapping_turns_count"], 1)
        s = rep["summary"]
        self.assertEqual(s["Real speakers"], 2)
        self.assertEqual(s["Detected"], 1)
        self.assertEqual(s["Lines checked"], 5)
        self.assertEqual(s["Correct"], 3)        # turn 1 (S01), turn 4 (overlap), turn 5 (unknown->Unidentified)
        self.assertEqual(s["Wrong"], 1)          # turn 2 (S02 -> S01)
        self.assertEqual(s["Unidentified"], 0)
        self.assertEqual(s["Audience"], 1)       # turn 3
        self.assertAlmostEqual(s["Time checked (s)"], 23.5, places=2)
        self.assertAlmostEqual(s["Correct (s)"], 17.0, places=2)   # 10.0 + 3.0 + 4.0
        self.assertAlmostEqual(s["Wrong (s)"], 5.0, places=2)
        self.assertAlmostEqual(s["Audience (s)"], 1.5, places=2)

        # Turn length buckets
        self.assertEqual(rep["by_turn_length"]["under_2_5s"]["audience"], 1)
        self.assertEqual(rep["by_turn_length"]["over_8s"]["correct"], 1)
        self.assertEqual(rep["by_turn_length"]["2_5_to_8s"]["lines"], 3)
        self.assertEqual(rep["overlapping_speech"]["detected"], 1)
        self.assertEqual(rep["confusion"]["S02"]["S01"]["lines"], 1)
        self.assertAlmostEqual(rep["confusion"]["S02"]["S01"]["sec"], 5.0, places=2)

        md = format_score_report_markdown(rep)
        self.assertIn("## Summary Table", md)
        self.assertIn("## Confusion Table", md)

        # Filled .xlsx label sheet scoring path
        filled_xlsx = os.path.join(self.temp_dir, "filled.xlsx")
        write_label_xlsx(
            filled_xlsx,
            rows=[
                {"turn_id": 1, "start": "00:00:00.000", "end": "00:00:10.000", "duration_sec": 10.0, "text_snippet": "x", "true_speaker": "S01", "notes": ""},
                {"turn_id": 2, "start": "00:00:10.000", "end": "00:00:15.000", "duration_sec": 5.0, "text_snippet": "y", "true_speaker": "", "notes": ""},
            ],
            dropdown_choices=["S01", "S02"],
        )
        truth_from_xlsx = load_ground_truth(filled_xlsx)
        self.assertEqual(truth_from_xlsx["unlabelled_skipped"], 1)
        rep_xlsx = score_segments_against_truth(parsed["turns"], truth_from_xlsx, video_name="filled")
        self.assertEqual(rep_xlsx["summary"]["Lines checked"], 1)
        self.assertEqual(rep_xlsx["summary"]["Correct"], 1)

    def test_06_unknown_speaker_test_and_sweep_thresholds(self):
        # Three orthogonal 256-D embeddings: Alice, Bob, Charlie
        e_alice = _unit_vec(256, list(range(0, 16)))
        e_bob = _unit_vec(256, list(range(16, 32)))
        e_charlie = _unit_vec(256, list(range(32, 48)))

        spk_a = self.storage.create_identity_record("Alice Synthetic")
        self.storage.create_biometric_record(spk_a, e_alice.tobytes(), sample_names=["s1"])
        spk_b = self.storage.create_identity_record("Bob Synthetic")
        self.storage.create_biometric_record(spk_b, e_bob.tobytes(), sample_names=["s1"])
        spk_c = self.storage.create_identity_record("Charlie Synthetic")
        self.storage.create_biometric_record(spk_c, e_charlie.tobytes(), sample_names=["s1"])

        ev_id = "evt_tb_sweep_01"
        roster_mgr = EventRosterManager(self.storage)
        roster_mgr.save_event_roster(ev_id, [
            {"alias": "S01", "spk_id": spk_a},
            {"alias": "S02", "spk_id": spk_b},
        ])
        roster_items = roster_mgr.load_event_roster(ev_id)

        state_dir = os.path.join(self.temp_dir, "evt", "scribe", "state")
        # Persist Charlie-only cluster JSON -> matched against roster omitting Charlie -> must reject!
        c_vec_charlie = (0.95 * e_charlie + 0.05 * e_alice).astype(np.float32)
        c_vec_charlie /= np.linalg.norm(c_vec_charlie)

        class _ClObj:
            def __init__(self, cid, cent, intervals):
                self.cluster_id = cid
                self.centroid = cent
                self.sample_count = len(intervals)
                self.turn_intervals = intervals
                self.snippet_time_range = intervals[0]

        charlie_json = save_clip_clusters_to_disk(
            state_dir=state_dir,
            clip_name="charlie_clip.mp4",
            segments=[{"start": 0.0, "end": 6.0, "cluster_id": "SPEAKER_C", "is_overlapping": False}],
            clusters={"SPEAKER_C": _ClObj("SPEAKER_C", c_vec_charlie, [(0.0, 6.0)])},
        )
        uk_res = run_unknown_speaker_test(charlie_json, storage=self.storage, excluded_spk_id=spk_c, roster_items=roster_items)
        self.assertTrue(uk_res["passed"], uk_res)
        self.assertEqual(uk_res["clusters_rejected"], 1)
        self.assertEqual(uk_res["lines_rejected"], 1)
        self.assertAlmostEqual(uk_res["sec_rejected"], 6.0, places=2)

        # Sweep thresholds over persisted panel clusters (Alice slightly noisy sim ~0.78, Bob ~0.72)
        sweep_state_dir = os.path.join(self.temp_dir, "sweep_evt", "scribe", "state")
        c_a = (0.78 * e_alice + 0.625 * _unit_vec(256, list(range(64, 80)))).astype(np.float32)
        c_a /= np.linalg.norm(c_a)
        c_b = (0.72 * e_bob + 0.694 * _unit_vec(256, list(range(80, 96)))).astype(np.float32)
        c_b /= np.linalg.norm(c_b)

        save_clip_clusters_to_disk(
            state_dir=sweep_state_dir,
            clip_name="panel_sweep.mp4",
            segments=[
                {"start": 0.0, "end": 5.0, "cluster_id": "SPEAKER_00", "is_overlapping": False},
                {"start": 5.0, "end": 10.0, "cluster_id": "SPEAKER_01", "is_overlapping": False},
            ],
            clusters={
                "SPEAKER_00": _ClObj("SPEAKER_00", c_a, [(0.0, 5.0)]),
                "SPEAKER_01": _ClObj("SPEAKER_01", c_b, [(5.0, 10.0)]),
            },
        )
        bundle = load_cluster_json_bundle(os.path.join(sweep_state_dir, "clusters"))
        truth_sw = {
            "kind": "synthetic_json",
            "panel_audio": "",
            "real_speakers": ["S01", "S02"],
            "turns": [
                {"turn_id": 1, "start": 0.0, "end": 5.0, "duration": 5.0, "speakers": ["S01"], "is_overlapping": False, "is_unknown": False},
                {"turn_id": 2, "start": 5.0, "end": 10.0, "duration": 5.0, "speakers": ["S02"], "is_overlapping": False, "is_unknown": False},
            ],
        }
        rows = sweep_thresholds(
            cluster_jsons=bundle,
            truth_data=truth_sw,
            storage=self.storage,
            roster_items=roster_items,
            link_values=[0.70],
            match_values=[0.65, 0.75, 0.85],
            margin_values=[0.08],
        )
        by_m = {r["match"]: r for r in rows}
        self.assertEqual(by_m[0.65]["correct"], 2)
        self.assertEqual(by_m[0.75]["correct"], 1)        # Bob (~0.72) becomes unidentified at 0.75
        self.assertEqual(by_m[0.75]["unidentified"], 1)
        self.assertEqual(by_m[0.85]["unidentified"], 2)   # Both unidentified at 0.85
        # Verify production IdentificationConfig defaults were never mutated
        self.assertEqual(IdentificationConfig().match_threshold, 0.65)

    def test_07_autodetect_stage2_mp4_and_run_bench_report(self):
        import contextlib
        import io
        from scribe_core.clip_probe import ClipProbe
        from scribe_core.media_separator import MediaSeparator
        from scripts.testbench.build_synthetic_panel import main as build_panel_main
        from scripts.testbench.common import discover_bench_transcripts, write_label_csv
        from scripts.testbench.make_label_sheet import main as make_sheet_main
        from scripts.testbench.run_bench_report import main as batch_main
        from scripts.testbench.score_run import main as score_main

        bench_root = os.path.join(self.temp_dir, "AutoBench")
        src_dir = os.path.join(self.temp_dir, "solo_mp4")
        wav_a = _make_sine_wav(os.path.join(src_dir, "s1.wav"), 32.0, 220.0)
        wav_b = _make_sine_wav(os.path.join(src_dir, "s2.wav"), 32.0, 330.0)

        # 1. Default build_synthetic_panel CLI creates Stage-2-compatible .mp4 + .truth.json
        rc_bp = build_panel_main([
            "--bench-root", bench_root,
            "--solo", f"S01={wav_a}",
            "--solo", f"S02={wav_b}",
            "--seed", "11",
        ])
        self.assertEqual(rc_bp, 0)
        panel_mp4 = os.path.join(bench_root, "panel", "synthetic_panel.mp4")
        truth_json = os.path.join(bench_root, "truth", "synthetic_panel.truth.json")
        self.assertTrue(os.path.isfile(panel_mp4))
        self.assertTrue(os.path.isfile(truth_json))

        # Copy into Stage 2 data/ and confirm MediaSeparator + ClipProbe accept it
        stage2_data = os.path.join(bench_root, "data")
        os.makedirs(stage2_data, exist_ok=True)
        shutil.copy2(panel_mp4, os.path.join(stage2_data, "synthetic_panel.mp4"))
        sep = MediaSeparator()
        prev = sep.dry_run(stage2_data)
        self.assertEqual(prev.video_count, 1)
        self.assertEqual(prev.unknown_count, 0)
        dur = ClipProbe().get_duration(panel_mp4)
        self.assertGreater(dur, 15.0)

        # 2. Single transcript + single manifest auto-detection in make_label_sheet & score_run
        tx_dir = os.path.join(bench_root, "scribe", "transcripts")
        os.makedirs(tx_dir, exist_ok=True)
        manifest_path = os.path.join(bench_root, "scribe", "manifest.json")
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump({"event": {"event_id": "evt_auto_0001", "name": "Auto Bench Event"}}, fh)

        with open(truth_json, "r", encoding="utf-8") as fh:
            t_data = json.load(fh)
        tx1 = os.path.join(tx_dir, "synthetic_panel.txt")
        tx_lines = ["Clip: synthetic_panel.mp4", "-" * 40]
        for turn in t_data["turns"]:
            spk_tag = turn["speakers"][0]
            if turn["is_overlapping"]:
                spk_tag = f"Overlapping: {', '.join(turn['speakers'])}"
            tx_lines.append(
                f"[{spk_tag}] [{format_timestamp(turn['start'])} - {format_timestamp(turn['end'])}] {turn.get('text', 'ok')}"
            )
        with open(tx1, "w", encoding="utf-8") as fh:
            fh.write("\n".join(tx_lines) + "\n")

        self.assertEqual(discover_bench_transcripts(bench_root), [os.path.abspath(tx1)])

        # Omit both --transcript and --event-id cleanly
        rc_ms = make_sheet_main(["--bench-root", bench_root, "--roster", "S01", "--roster", "S02", "--count", "4"])
        self.assertEqual(rc_ms, 0)
        self.assertTrue(os.path.isfile(os.path.join(bench_root, "truth", "synthetic_panel_label_sheet.xlsx")))

        rc_sc = score_main(["--bench-root", bench_root, "--truth", truth_json])
        self.assertEqual(rc_sc, 0)

        # 3. Multiple candidates trigger clear error (exit code 2) when --transcript / --event-id omitted
        tx2 = os.path.join(tx_dir, "real_panel_02.txt")
        with open(tx2, "w", encoding="utf-8") as fh:
            fh.write(
                f"Clip: real_panel_02.mp4\n"
                f"[S01 (Host)] [{format_timestamp(0.0)} - {format_timestamp(6.0)}] Hello.\n"
                f"[S02 (Panelist)] [{format_timestamp(6.0)} - {format_timestamp(10.0)}] Reply.\n"
            )
        sub_manifest_dir = os.path.join(bench_root, "event_two", "scribe")
        os.makedirs(sub_manifest_dir, exist_ok=True)
        with open(os.path.join(sub_manifest_dir, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump({"event": {"event_id": "evt_auto_0002", "name": "Second Event"}}, fh)

        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            rc_ambig = score_main(["--bench-root", bench_root, "--truth", truth_json])
        self.assertEqual(rc_ambig, 2)
        self.assertIn("Multiple transcript candidates", err_buf.getvalue())

        err_buf2 = io.StringIO()
        with contextlib.redirect_stderr(err_buf2):
            rc_ambig_eid = make_sheet_main([
                "--bench-root", bench_root,
                "--transcript", os.path.join(bench_root, "scribe", "transcripts", "synthetic_panel.txt"),
                "--out", os.path.join(bench_root, "truth", "x.csv"),
                "--roster", "S01",
            ])
        # Sibling manifest of tx1 resolves evt_auto_0001 cleanly even with second sub-event present!
        self.assertEqual(rc_ambig_eid, 0)

        # Check ambiguous event_id when transcript is outside any scribe\manifest.json
        outside_tx = os.path.join(self.temp_dir, "outside.txt")
        shutil.copy2(tx2, outside_tx)
        err_buf3 = io.StringIO()
        with contextlib.redirect_stderr(err_buf3):
            rc_ambig_eid2 = score_main([
                "--bench-root", bench_root,
                "--transcript", outside_tx,
                "--truth", truth_json,
                "--resolve-names",
                "--no-gui",
            ])
        self.assertEqual(rc_ambig_eid2, 2)
        self.assertIn("Multiple event_id candidates", err_buf3.getvalue())

        # 4. run_bench_report scores every matched panel (1 json + 1 filled sheet, plus skips 1 unlabelled)
        sheet2_csv = os.path.join(bench_root, "truth", "real_panel_02_label_sheet.csv")
        write_label_csv(sheet2_csv, [
            {"turn_id": 1, "start": format_timestamp(0.0), "end": format_timestamp(6.0), "duration_sec": 6.0, "text_snippet": "Hello.", "true_speaker": "S01", "notes": ""},
            {"turn_id": 2, "start": format_timestamp(6.0), "end": format_timestamp(10.0), "duration_sec": 4.0, "text_snippet": "Reply.", "true_speaker": "S02", "notes": ""},
        ])
        tx_unlabelled = os.path.join(tx_dir, "unlabelled_clip.txt")
        shutil.copy2(tx2, tx_unlabelled)

        summary_md = os.path.join(bench_root, "reports", "batch_summary.md")
        rc_batch = batch_main(["--bench-root", bench_root, "--out", summary_md])
        self.assertEqual(rc_batch, 0)
        self.assertTrue(os.path.isfile(summary_md))
        summary_json = os.path.splitext(summary_md)[0] + ".json"
        self.assertTrue(os.path.isfile(summary_json))
        with open(summary_json, "r", encoding="utf-8") as fh:
            batch_data = json.load(fh)
        self.assertEqual(len(batch_data["panels"]), 2)
        self.assertEqual(len(batch_data["skipped"]), 1)
        self.assertEqual(os.path.basename(batch_data["skipped"][0]["transcript"]), "unlabelled_clip.txt")


if __name__ == "__main__":
    unittest.main()

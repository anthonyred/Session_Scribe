# Build Record: Voice Identification Quality Test Bench (`scripts/testbench/`)

- **Date:** 2026-12-03
- **Type:** `build`

---

## What was asked

Build a local test facility ("test bench") under `scripts/testbench/` (plus a `"Test facility"` section in `README.md`) to measure Session Scribe speaker identification accuracy and sweep thresholds safely using synthetic data in automated tests and allowing the user to run the bench against real recordings once their Voice Vault is unlocked in the app:

1. `setup_bench`: copies user-selected solo and panel videos into `D:\Events\Dev_Bench\` (`solo/`, `panel/`, `truth/`, `reports/`) — always copying, never moving, and verifying SHA-256 checksums.
2. Hold-out guard: enrolment metadata must include the source file and time ranges used (stored in the encrypted biometric zone), backfilling if missing, and scoring / synthetic generation must exclude or flag any audio overlapping an enrolment range.
3. `build_synthetic_panel`: constructs synthetic panel audio (`16 kHz` mono WAV) strictly from held-out solo ranges with varied turn lengths (`> 8 s`, `2.5–8 s`, `< 2.5 s` interjections), deliberate two-speaker overlaps, optional noise at a chosen SNR (`--snr-db`), optional unknown speaker (`--unknown`), and exact `.truth.json` beside the audio.
4. `make_label_sheet`: selects ~40 random turns from a real panel transcript and emits a blank `.xlsx` (with a roster dropdown) and/or `.csv` (`true_speaker` strictly blank so reviewers remain unbiased).
5. `score_run`: scores a transcript against `.truth.json` or a filled `.xlsx`/`.csv` label sheet, reporting both **lines** and **speaking time (s)** for the summary table (`Video`, `Real speakers`, `Detected`, `Lines checked`, `Correct`, `Wrong`, `Unidentified`, `Audience`), per-speaker accuracy, turn-length buckets (`< 2.5 s`, `2.5–8 s`, `> 8 s`), overlapping speech stats, confusion matrix, hold-out exclusions/warnings, and unknown-speaker test (`--unknown-cluster-json` + `--unknown-excluded-spk`). Decrypted names appear only inside local `reports/` files when `--resolve-names` is passed.
6. `sweep_thresholds`: sweeps `(link, match, margin)` threshold combinations across saved `scribe\state\clusters\<clip>.json` files via `IdentificationEngine` without re-transcribing and without modifying production `IdentificationConfig` defaults.

---

## Why

Tuning and auditing closed-set speaker matching, short-turn handling, cross-clip linking, and overlapping speech previously required re-transcribing entire sessions manually or risking accidental overlap between enrolment clips and test material (data leakage). A dedicated, reproducible local bench with Zone 2 hold-out metadata guarantees zero leakage and fast threshold iteration over persisted acoustic clusters.

---

## What was built (user-visible behaviour)

### 1. Biometric Zone 2 Hold-Out Metadata (`scribe_core/vault_v2.py`, `scribe_core/enrollment_manager.py`)
- Added optional `sample_sources` metadata inside encrypted Zone 2 biometric `.bio.enc` records via `VaultV2StorageEngine.create_biometric_record(..., sample_sources=...)`, `get_sample_sources(spk_id)`, and `set_sample_sources(spk_id, sample_sources)`.
- Updated `EnrollmentManager.commit_enrollment()` to store `{sample_name, source_file, source_name, time_range}` per approved sample using `QualityCheckResult.duration_sec` when an explicit clip range wasn't supplied.

### 2. Local Test Bench Package (`scripts/testbench/`)
- `scripts/testbench/common.py`: SHA-256 verification helpers, duration probe, `load_mono_16k_audio`, transcript turn parser, `unlock_vault_through_app` (Tk Vault Unlock dialog or `--no-gui` `getpass` prompt), dependency-free OOXML `.xlsx` writer (hidden `Choices` sheet referenced by Excel `<dataValidation type="list">`) + `.xlsx`/`.csv` readers, and auto-detection helpers (`discover_bench_transcripts`, `discover_bench_manifests`, `resolve_bench_transcript`, `resolve_bench_event_id`, `resolve_bench_clusters_dir`).
- `scripts/testbench/setup_bench.py`: creates `D:\Events\Dev_Bench\{solo,panel,truth,reports}`, copies inputs via `shutil.copy2`, verifies every copy byte-for-byte with SHA-256, and writes `bench_index.json`.
- `scripts/testbench/holdout.py`: reads Zone 2 `sample_sources`, solves held-out complement intervals (`compute_held_out_intervals`), detects/filters overlaps (`find_holdout_overlaps`), and provides `--check` / `--backfill` CLI commands (`add_missing_sample_metadata`) for legacy profiles.
- `scripts/testbench/build_synthetic_panel.py`: extracts strictly held-out solo audio slices into long (`> 8 s`), medium (`2.5–8 s`), and short (`< 2.5 s`) turns plus simultaneous overlaps, optional additive noise at `--snr-db`, and optional unknown speaker (`--unknown`), emitting by default a Stage-2-compatible `.mp4` video (16 kHz AAC audio + plain black `640x360` 1-fps H.264 video track via hidden `ffmpeg`; `.wav` also supported if an explicit `.wav` `--out` path is given) + exact `.truth.json` in both `panel/` and `truth/`. (Verified Stage 2 `MediaSeparator.VIDEO_EXTENSIONS` rejects `.wav`, so `.mp4` is required for Stage 2 ingestion.)
- `scripts/testbench/make_label_sheet.py`: randomly samples up to `--count 40` turns from a transcript (auto-detecting `--transcript` and `--event-id` from `D:\Events\Dev_Bench\` when unambiguous, or exiting cleanly with candidate list on ambiguity), strips model speaker predictions completely (`true_speaker` stays blank), and writes `.xlsx` (with roster dropdown choices + `[Unknown]`, `[Audience]`, `[Overlapping]`) and optional sibling `.csv` (`--also-csv`).
- `scripts/testbench/score_run.py`: auto-detects `--transcript` and `--event-id` when unambiguous, computes line counts & speaking seconds across overall summary, per-speaker breakdown, turn-length buckets (`< 2.5 s`, `2.5–8 s`, `> 8 s`), overlaps, confusion matrix, hold-out exclusions/flags (`--holdout-mode exclude|flag`), and unknown-speaker cluster check (`run_unknown_speaker_test`), saving Markdown + JSON reports under `<bench_root>\reports\`.
- `scripts/testbench/run_bench_report.py`: batch wrapper discovering every panel transcript + matching truth file (`.xlsx`/`.csv` or `.truth.json`) under `D:\Events\Dev_Bench\`, scoring all of them, listing any skipped/unlabelled transcripts, and saving one combined summary table (with totals row) to `<bench_root>\reports\bench_summary_<timestamp>.md` (and `.json`).
- `scripts/testbench/sweep_thresholds.py`: auto-detects `--clusters` and `--event-id` when unambiguous and re-evaluates `IdentificationEngine` over `(link, match, margin)` grids using saved `scribe\state\clusters\<clip>.json` files without modifying `IdentificationConfig` defaults (`cross_clip_link_threshold=0.70`, `match_threshold=0.65`, `second_best_margin=0.08`).

### 3. Privacy & Git Hygiene
- Updated `.gitignore` with narrowed bench-only patterns (`/Dev_Bench/`, `/*_bench/`, `Dev_Bench/truth/`, `Dev_Bench/reports/`, `*_bench/truth/`, `*_bench/reports/`, `*.truth.json`, `label_sheet*.csv`, `label_sheet*.xlsx`, `bench_index.json`), verified via `git check-ignore` not to hide `reports/`, `truth/`, or `scripts/reports/` outside bench folders.
- Updated `README.md` with a **`Test facility`** section, repository tree note, and refreshed `Last verified` date (`2026-12-03`).

---

## How to use it

1. Create bench folder and copy source media with SHA-256 verification:
   ```powershell
   .venv\Scripts\python.exe -m scripts.testbench.setup_bench --solo "D:\Events\MyEvent\data\solo1.mp4" --panel "D:\Events\MyEvent\data\panel1.mp4"
   ```
2. Verify or backfill Zone 2 hold-out metadata on existing profiles:
   ```powershell
   .venv\Scripts\python.exe -m scripts.testbench.holdout --check
   .venv\Scripts\python.exe -m scripts.testbench.holdout --backfill --spk-id spk_... --sample "D:\Events\MyEvent\data\solo1.mp4@10.0:35.0"
   ```
3. Build a synthetic Stage-2-compatible panel `.mp4` + `.truth.json`:
   ```powershell
   .venv\Scripts\python.exe -m scripts.testbench.build_synthetic_panel --solo S01=D:\Events\Dev_Bench\solo\solo1.mp4 --solo S02=D:\Events\Dev_Bench\solo\solo2.mp4 --snr-db 18 --check-vault
   ```
4. Create an unbiased 40-turn human label sheet (auto-detects `--transcript` and `--event-id` when single candidate exists):
   ```powershell
   .venv\Scripts\python.exe -m scripts.testbench.make_label_sheet --resolve-names --also-csv
   ```
5. Score a transcript run against `.truth.json` or the filled `.xlsx`/`.csv`, or score every panel in one summary table:
   ```powershell
   .venv\Scripts\python.exe -m scripts.testbench.score_run --truth D:\Events\Dev_Bench\truth\panel1_label_sheet.xlsx --resolve-names
   .venv\Scripts\python.exe -m scripts.testbench.run_bench_report --resolve-names
   ```
6. Sweep thresholds quickly on saved cluster JSONs (`--clusters` and `--event-id` auto-detected when unambiguous):
   ```powershell
   .venv\Scripts\python.exe -m scripts.testbench.sweep_thresholds --truth D:\Events\Dev_Bench\truth\panel1_label_sheet.xlsx --save-report
   ```

---

## Settings and defaults

- Default bench root: `D:\Events\Dev_Bench`
- `make_label_sheet`: `--count 40`, `--seed 42`, `snippet_max_chars=160`
- `score_run`: `--holdout-mode exclude` (`exclude` or `flag`)
- `sweep_thresholds` default grid: `link=(0.65, 0.70, 0.75)`, `match=(0.55, 0.60, 0.65, 0.70)`, `margin=(0.04, 0.08, 0.12)`
- Production `IdentificationConfig` defaults were **not** altered (`cross_clip_link_threshold=0.70`, `match_threshold=0.65`, `second_best_margin=0.08`, `short_turn_threshold_sec=2.5`).

---

## Files changed

| File | Change |
|------|--------|
| `scribe_core/vault_v2.py` | Added optional `sample_sources` on `create_biometric_record()`, plus `get_sample_sources()` and `set_sample_sources()` |
| `scribe_core/enrollment_manager.py` | Recorded per-sample `sample_sources` into Zone 2 in `commit_enrollment()` (`getattr(s.quality_report, "duration_sec", 0.0)`) |
| `scripts/testbench/__init__.py` | New testbench package initializer |
| `scripts/testbench/common.py` | Hashing, 16 kHz audio loader, transcript parser, vault unlock prompt helper, OOXML `.xlsx` + `.csv` I/O, and bench auto-detection helpers |
| `scripts/testbench/setup_bench.py` | Bench directory builder + `shutil.copy2` + SHA-256 verifier + `bench_index.json` |
| `scripts/testbench/holdout.py` | Zone 2 hold-out interval extraction, overlap detection/exclusion, and legacy profile backfill CLI |
| `scripts/testbench/build_synthetic_panel.py` | Synthetic Stage-2-compatible `.mp4` (audio + plain black video) or `.wav` panel generator (varied lengths, overlaps, `--snr-db`, `--unknown`, `.truth.json`) |
| `scripts/testbench/make_label_sheet.py` | Unbiased 40-turn `.xlsx` (Excel roster dropdown) & `.csv` label sheet generator with `--transcript`/`--event-id` auto-detection |
| `scripts/testbench/score_run.py` | Transcript & cluster scorer with auto-detection, line + duration metrics, turn buckets, overlaps, confusion matrix, unknown test, reports |
| `scripts/testbench/run_bench_report.py` | Batch wrapper scoring all matched bench panels into one combined Markdown summary table + JSON |
| `scripts/testbench/sweep_thresholds.py` | In-memory `(link, match, margin)` sweep over persisted `scribe\state\clusters\*.json` with `--clusters`/`--event-id` auto-detection |
| `tests/test_voice_id_testbench.py` | 7 synthetic unit/integration tests covering all bench tools, Zone 2 hold-out, auto-detection, `.mp4` Stage 2 check, & `run_bench_report` |
| `.gitignore` | Narrowed bench ignore patterns (`/Dev_Bench/`, `/*_bench/`, `Dev_Bench/truth/`, `Dev_Bench/reports/`, `*_bench/truth/`, `*_bench/reports/`, etc.) |
| `README.md` | Added `### Test facility`, updated codebase tree, and refreshed `Last verified` to `2026-12-03` |
| `records/2026-12-03/build_voice-id-testbench.md` | This build record |
| `records/2026-12-03/INDEX.md`, `CHANGELOG.md`, `records/registers/FEATURES.md` | Updated daily index, changelog, and feature register |

---

## Limitations and known issues

- Evaluating non-WAV container video files (`.mp4`/`.mov`) via `scripts.testbench.build_synthetic_panel` uses `extract_audio_in_memory` / `ffprobe`, which assumes FFmpeg is available on PATH (WAV inputs use `soundfile` directly).
- `sweep_thresholds` evaluates clustering/matching over persisted `scribe\state\clusters\*.json` embeddings; changes that alter acoustic embedding extraction or VAD segmentation require re-running Stage 3.
- Real user bench runs on `D:\Events\Dev_Bench\` must be initiated by the user after unlocking the vault locally; automated tests use synthetic `tempfile` data only.

---

## How it was verified

1. Testbench unit & integration tests (all 7 tests including Stage 2 `.mp4` ingest check, auto-detection ambiguity errors, and `run_bench_report`):
   - `.venv\Scripts\python.exe -m pytest tests\test_voice_id_testbench.py -vv`
   - Result: **7 passed in 10.66s**
2. Narrowed `.gitignore` verification (`git check-ignore -v`): confirmed `reports/foo.md`, `truth/bar.json`, `scripts/reports/x.md` are **not** ignored, while `Dev_Bench/truth/`, `Dev_Bench/reports/`, `my_bench/truth/`, and `my_bench/reports/` are ignored.
3. CLI `--help` smoke checks across all 7 `scripts.testbench.*` modules (`setup_bench`, `holdout`, `build_synthetic_panel`, `make_label_sheet`, `score_run`, `run_bench_report`, `sweep_thresholds`): all exited `0`.
4. Full fast test suite (excluding `tests\test_stage2_acceptance.py` legacy `D:\Events\` path fixture):
   - `.venv\Scripts\python.exe -m pytest tests\ --ignore=tests\test_stage2_acceptance.py -v --tb=short -rs`
   - Result: **387 passed, 20 skipped, 9 warnings, 12 subtests passed in 260.92s (0:04:20)** (skips: 8 in `test_qt_prototype.py` because PySide6 is not installed, 1 in `test_stage3_acceptance.py` legacy `D:\Events` check, and 11 in `test_vault_v4_enrollment.py` requiring `RUN_SLOW_TESTS=1`).

---

## How to roll it back

1. Remove `scripts/testbench/`, `tests/test_voice_id_testbench.py`, and this record.
2. Revert `sample_sources`, `get_sample_sources()`, and `set_sample_sources()` additions in `scribe_core/vault_v2.py` and `scribe_core/enrollment_manager.py` (existing `.bio.enc` JSON payloads remain forward/backward compatible because `sample_sources` is optional).
3. Remove the bench ignore lines in `.gitignore` and the `### Test facility` section in `README.md`.

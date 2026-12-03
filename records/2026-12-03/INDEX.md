# Work Records — 2026-12-03

| Record | Type | Summary |
|--------|------|---------|
| [bug_flicker-progress-truncation-metrics.md](bug_flicker-progress-truncation-metrics.md) | `bug` | Hidden Win32 subprocess launcher (`CREATE_NO_WINDOW`), async `queue.Queue` Enrollment Inspect & Stage 3 per-clip/per-chunk progress with Cancel and elapsed time, plain-word Inspect metrics, app-wide 100%–175% dialog truncation fixes, and `Stage2Tab` `load_manifest(manifest_path)` fix |
| [bug_resize-and-passphrase-flicker.md](bug_resize-and-passphrase-flicker.md) | `bug` | Main-window maximize/resize & passphrase flicker fixes: debounced `<Configure>`/table/scrollregion handlers, one-shot `DwmSetWindowAttribute` on `<Map>`, async debounced `zxcvbn` + Argon2id KDF via `queue.Queue` (`Unlocking…`), fixed `foreground` TypeError crash in Setup/Change Passphrase |
| [build_voice-id-testbench.md](build_voice-id-testbench.md) | `build` | Local Voice Identification Quality Test Bench (`scripts/testbench/`): `setup_bench` copy + SHA-256 verification, Zone 2 `sample_sources` hold-out guard & backfill, Stage-2-compatible synthetic `.mp4` generator, `--transcript`/`--event-id` auto-detection, unbiased 40-turn `.xlsx`/`.csv` label sheet maker, single + `run_bench_report` batch scoring, narrowed `.gitignore` rules, and `sweep_thresholds` grid CLI |

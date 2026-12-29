"""
tests/test_manifest_identity_and_relink.py

Synthetic tests for manifest UUID identity, path normalization (incl. \\\\?\\ prefix),
moved-folder re-link, copied/other-event handling, legacy UUID migration, date blur
validation, button gating (Save Manifest stays enabled while Move Files is blocked),
and read-only scripts/diagnose_manifest.py.
"""

import io
import json
import os
import shutil
import sys
import tempfile
import tkinter as tk
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from scribe_core.event_paths import (
    archive_and_clear_manifest,
    derive_event_paths,
    ensure_manifest_uuid,
    get_manifest_uuid,
    inspect_manifest_event_match,
    manifest_belongs_to_event,
    normalize_path,
    parse_event_date,
    relink_manifest_to_folder,
)
from scribe_core.manifest import EventDetails, ManifestManager
from scribe_core.voice_vault import VoiceVault
from gui.event_context import EventContext
from gui.stage2_tab import Stage2Tab
from scripts import diagnose_manifest


class TestManifestIdentityCore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ss_manifest_id_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_event(self, folder_name, name="Utsavam", date="21 Novmeber 2026"):
        root = os.path.join(self.tmp, folder_name)
        paths = derive_event_paths(root)
        os.makedirs(paths["data"], exist_ok=True)
        os.makedirs(paths["scribe"], exist_ok=True)
        ev = EventDetails(event_name=name, date=date, organiser="Org", venue="Hall")
        mp, warns = ManifestManager.save_manifest(paths["scribe"], ev, [], [], {}, event_root=root)
        return root, paths, mp, ev, warns

    def test_h1_renamed_or_moved_folder_detected_as_moved_and_relinked(self):
        old_root, _, _, ev, _ = self._make_event("Old_Event")
        new_root = os.path.join(self.tmp, "21.Oracle event")
        os.rename(old_root, new_root)
        new_mp = derive_event_paths(new_root)["manifest"]
        data = ManifestManager.load_manifest(new_mp)

        info = inspect_manifest_event_match(data, new_mp, new_root)
        self.assertEqual(info["status"], "moved")
        self.assertFalse(manifest_belongs_to_event(data, new_mp, new_root))

        updated, bak = relink_manifest_to_folder(new_mp, new_root)
        self.assertTrue(os.path.isfile(bak))
        self.assertIn("manifest.bak.", os.path.basename(bak))
        self.assertEqual(updated["manifest_uuid"], ev.manifest_uuid)
        self.assertTrue(manifest_belongs_to_event(updated, new_mp, new_root))

    def test_h2_spaces_and_dot_in_folder_name_match(self):
        root, _, mp, ev, _ = self._make_event("21.Oracle event")
        data = ManifestManager.load_manifest(mp)
        self.assertTrue(bool(ev.manifest_uuid))
        self.assertEqual(inspect_manifest_event_match(data, mp, root)["status"], "match")
        self.assertTrue(manifest_belongs_to_event(data, mp, root))

    def test_h3_copied_manifest_from_existing_other_event_detected(self):
        root_a, _, mp_a, _, _ = self._make_event("Event_A", name="Alpha Summit")
        root_b = os.path.join(self.tmp, "21.Oracle event")
        paths_b = derive_event_paths(root_b)
        os.makedirs(paths_b["scribe"], exist_ok=True)
        shutil.copy2(mp_a, paths_b["manifest"])

        data_b = ManifestManager.load_manifest(paths_b["manifest"])
        info = inspect_manifest_event_match(data_b, paths_b["manifest"], root_b)
        self.assertEqual(info["status"], "other_event")
        self.assertEqual(info["event_name"], "Alpha Summit")
        self.assertIn("Event_A", info["stored_event_root"])

        bak = archive_and_clear_manifest(paths_b["manifest"])
        self.assertTrue(os.path.isfile(bak))
        self.assertFalse(os.path.exists(paths_b["manifest"]))
        # Original Event_A untouched
        self.assertTrue(os.path.isfile(mp_a))

    def test_h4_path_normalization_variants_including_extended_prefix(self):
        root, _, mp, _, _ = self._make_event("21.Oracle event")
        variants = [
            root.upper(),
            root.replace("\\", "/"),
            root + "\\",
            root[0].lower() + root[1:],
            "\\\\?\\" + os.path.abspath(root),
        ]
        for v in variants:
            data = {"event_root": v, "manifest_uuid": "uuid-test-123"}
            self.assertTrue(
                manifest_belongs_to_event(data, mp, root),
                f"Expected match for variant: {v!r} (norm={normalize_path(v)!r})",
            )

    def test_h5_unparseable_date_warns_but_does_not_change_identity(self):
        root, _, mp, ev, warns = self._make_event("21.Oracle event", date="21 Novmeber 2026")
        self.assertIsNone(parse_event_date("21 Novmeber 2026"))
        self.assertIsNotNone(parse_event_date("21 November 2026"))
        self.assertTrue(any("could not be parsed" in w for w in warns))

        data = ManifestManager.load_manifest(mp)
        self.assertEqual(get_manifest_uuid(data), ev.manifest_uuid)
        self.assertTrue(manifest_belongs_to_event(data, mp, root))

    def test_h6_event_name_different_from_folder_name_matches(self):
        root, _, mp, _, _ = self._make_event("21.Oracle event", name="Utsavam")
        data = ManifestManager.load_manifest(mp)
        self.assertEqual(data["event"]["name"], "Utsavam")
        self.assertTrue(manifest_belongs_to_event(data, mp, root))

    def test_explicit_uuid_conflict_is_other_event(self):
        root, _, mp, _, _ = self._make_event("21.Oracle event", name="Utsavam")
        data = ManifestManager.load_manifest(mp)
        info = inspect_manifest_event_match(data, mp, root, expected_uuid="different-uuid-999")
        self.assertEqual(info["status"], "other_event")

    def test_legacy_manifest_without_uuid_gets_one_with_backup(self):
        root, _, mp, _, _ = self._make_event("Legacy_Event")
        data = ManifestManager.load_manifest(mp)
        data.pop("manifest_uuid", None)
        with open(mp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

        updated, added, bak = ensure_manifest_uuid(mp, data)
        self.assertTrue(added)
        self.assertIsNotNone(bak)
        self.assertTrue(os.path.isfile(bak))
        self.assertTrue(bool(get_manifest_uuid(updated)))
        reloaded = ManifestManager.load_manifest(mp)
        self.assertEqual(get_manifest_uuid(reloaded), get_manifest_uuid(updated))

    def test_diagnose_manifest_is_read_only_and_hides_speaker_names(self):
        root, paths, mp, _, _ = self._make_event("21.Oracle event", name="Utsavam", date="21 Novmeber 2026")
        raw = ManifestManager.load_manifest(mp)
        raw["sessions"] = [{"session_id": 1, "speaker": "SECRET_SPEAKER_XYZ", "clips": [], "photos": []}]
        with open(mp, "w", encoding="utf-8") as f:
            json.dump(raw, f, indent=2)
        before_bytes = open(mp, "rb").read()
        before_files = sorted(os.listdir(paths["scribe"]))

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = diagnose_manifest.diagnose(root)
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("EQUAL", out)
        self.assertIn("UNPARSEABLE", out)
        self.assertNotIn("SECRET_SPEAKER_XYZ", out)
        self.assertEqual(open(mp, "rb").read(), before_bytes)
        self.assertEqual(sorted(os.listdir(paths["scribe"])), before_files)


class TestStage2ManifestBannerAndDateUI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ss_stage2_manifest_ui_")
        self.vault_dir = os.path.join(self.tmp, "vault")
        os.makedirs(self.vault_dir, exist_ok=True)
        self.vault = VoiceVault(keys_dir=self.vault_dir, time_cost=1, memory_cost=1024, parallelism=2)
        self.root = tk.Tk()
        self.root.withdraw()
        self.ctx = EventContext()
        self.tab = Stage2Tab(self.root, ctx=self.ctx, vault=self.vault)
        self.tab.pack(fill=tk.BOTH, expand=True)
        self.root.update()

    def tearDown(self):
        try:
            self.tab.destroy()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass
        self.vault.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _create_event_with_data(self, folder_name, name="Utsavam", date="21 Novmeber 2026"):
        ev_root = os.path.join(self.tmp, folder_name)
        paths = derive_event_paths(ev_root)
        os.makedirs(paths["data"], exist_ok=True)
        os.makedirs(paths["scribe"], exist_ok=True)
        ev = EventDetails(event_name=name, date=date, organiser="Org", venue="Hall")
        mp, _ = ManifestManager.save_manifest(paths["scribe"], ev, [], [], {}, event_root=ev_root)
        return ev_root, paths, mp

    def test_moved_banner_blocks_move_not_save_and_relinks(self):
        old_root, _, _ = self._create_event_with_data("Old_Oracle")
        new_root = os.path.join(self.tmp, "21.Oracle event")
        os.rename(old_root, new_root)

        self.ctx.event_name_var.set("Utsavam")
        self.ctx.event_date_var.set("21 Novmeber 2026")
        self.tab._apply_event_folder(new_root, ask_parent=False)
        self.root.update()

        self.assertTrue(self.tab._manifest_unresolved)
        self.assertIn("This event was moved", self.tab.sep_status_var.get())
        self.assertEqual(str(self.tab.btn_confirm_move["state"]), "disabled")
        self.assertEqual(str(self.tab.btn_save_manifest["state"]), "normal")

        # Click Re-link
        self.tab._on_relink_manifest()
        self.root.update()
        self.assertFalse(self.tab._manifest_unresolved)
        baks = [f for f in os.listdir(derive_event_paths(new_root)["scribe"]) if f.startswith("manifest.bak.")]
        self.assertEqual(len(baks), 1)

    def test_date_blur_shows_hint_for_typo_and_clears_for_valid(self):
        self.ctx.event_date_var.set("21 Novmeber 2026")
        self.tab._on_date_blur()
        self.assertIn("could not be parsed", self.tab.date_hint_label.cget("text"))

        self.ctx.event_date_var.set("21 November 2026")
        self.tab._on_date_blur()
        self.assertEqual(self.tab.date_hint_label.cget("text"), "")

    def test_legacy_manifest_auto_adds_uuid_on_stage2_load(self):
        ev_root, paths, mp = self._create_event_with_data("Legacy_Stage2")
        data = ManifestManager.load_manifest(mp)
        data.pop("manifest_uuid", None)
        with open(mp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

        self.tab._apply_event_folder(ev_root, ask_parent=False)
        self.root.update()

        reloaded = ManifestManager.load_manifest(mp)
        self.assertTrue(bool(get_manifest_uuid(reloaded)))
        baks = [f for f in os.listdir(paths["scribe"]) if f.startswith("manifest.bak.")]
        self.assertEqual(len(baks), 1)

    def test_other_event_manifest_blocks_move_not_save_and_archives(self):
        root_a, _, mp_a = self._create_event_with_data("Event_A", name="Other Conf")
        root_b = os.path.join(self.tmp, "21.Oracle event")
        paths_b = derive_event_paths(root_b)
        os.makedirs(paths_b["data"], exist_ok=True)
        os.makedirs(paths_b["scribe"], exist_ok=True)
        shutil.copy2(mp_a, paths_b["manifest"])

        self.ctx.event_name_var.set("Utsavam")
        self.ctx.event_date_var.set("21 November 2026")
        self.tab._apply_event_folder(root_b, ask_parent=False)
        self.root.update()

        self.assertTrue(self.tab._manifest_unresolved)
        self.assertIn("Other Conf", self.tab.manifest_notice_label.cget("text"))
        self.assertEqual(str(self.tab.btn_confirm_move["state"]), "disabled")
        self.assertEqual(str(self.tab.btn_save_manifest["state"]), "normal")

        with patch("gui.stage2_tab.messagebox.showwarning"):
            self.tab._confirm_separation()

        self.tab._on_start_new_manifest()
        self.root.update()
        self.assertFalse(self.tab._manifest_unresolved)
        self.assertFalse(os.path.exists(paths_b["manifest"]))
        baks = [f for f in os.listdir(paths_b["scribe"]) if f.startswith("manifest.bak.")]
        self.assertEqual(len(baks), 1)
        self.assertTrue(os.path.isfile(mp_a))


if __name__ == "__main__":
    unittest.main()

"""
scripts/capture_providers_screenshots.py

Captures offscreen Qt screenshots (light & dark) of:
  - Providers & Keys dialog (with FAKE masked keys only — zero real secrets!)
  - Stage 3 grouped provider model picker
Saves to Docs/ui_migration/providers_screenshots/.
"""

from __future__ import annotations

import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

_BUILD = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DOCS = os.path.join(os.path.dirname(_BUILD), "Docs")
if _BUILD not in sys.path:
    sys.path.insert(0, _BUILD)

_TMP = tempfile.mkdtemp(prefix="ss_prov_shots_")
os.environ["SESSION_SCRIBE_DATA_DIR"] = _TMP
os.environ["LOCALAPPDATA"] = _TMP

from PySide6.QtWidgets import QApplication

from gui_qt.controllers.providers_controller import ProvidersController
from gui_qt.controllers.stage3_controller import ClipRow, LoadedEvent, Stage3Controller, compute_totals
from gui_qt.theme.manager import ThemeManager
from gui_qt.views.providers_dialog import ProvidersDialog
from gui_qt.views.stage3_view import Stage3View
from scribe_core.event_paths import derive_event_paths
from scribe_core.stt_providers import AvailabilityResult, AvailabilityStatus, ProviderKeyStore, STTProviderRegistry
from scribe_core.voice_vault import VoiceVault


def main() -> None:
    out_dir = os.path.join(_DOCS, "ui_migration", "providers_screenshots")
    os.makedirs(out_dir, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    tm = ThemeManager()

    ks = ProviderKeyStore(providers_dir=os.path.join(_TMP, "providers"), project_root=_TMP)
    # FAKE keys only — never real credentials or real Build\.env
    ks.set_api_key("groq", "gsk_FAKE000000000000DEMO")
    ks.set_api_key("deepgram", "dg_FAKE0000000000000DEMO")
    ks.set_provider_allowed("groq", True)
    ks.set_provider_allowed("deepgram", True)
    ks.set_fallback_order(["deepgram:nova-3"])

    reg = STTProviderRegistry(keystore=ks)
    reg.availability.put("groq:whisper-large-v3-turbo", AvailabilityResult("groq", "whisper-large-v3-turbo", AvailabilityStatus.AVAILABLE, latency_ms=48))
    reg.availability.put("groq:whisper-large-v3", AvailabilityResult("groq", "whisper-large-v3", AvailabilityStatus.AVAILABLE, latency_ms=61))
    reg.availability.put("deepgram:nova-3", AvailabilityResult("deepgram", "nova-3", AvailabilityStatus.AVAILABLE, latency_ms=94))
    reg.availability.put("openai:whisper-1", AvailabilityResult("openai", "whisper-1", AvailabilityStatus.CONSENT_REQUIRED))
    reg.availability.put("openai:gpt-4o-transcribe", AvailabilityResult("openai", "gpt-4o-transcribe", AvailabilityStatus.NO_WORD_TIMESTAMPS))
    reg.availability.put("openai:gpt-transcribe", AvailabilityResult("openai", "gpt-transcribe", AvailabilityStatus.NO_WORD_TIMESTAMPS))
    reg.availability.put("nvidia:nvidia/parakeet-tdt-0.6b-v2", AvailabilityResult("nvidia", "nvidia/parakeet-tdt-0.6b-v2", AvailabilityStatus.TIMEOUT))
    reg.availability.put("nvidia:openai/whisper-large-v3", AvailabilityResult("nvidia", "openai/whisper-large-v3", AvailabilityStatus.NOT_AVAILABLE))

    pctrl = ProvidersController(registry=reg)
    ev_dir = os.path.join(_TMP, "DemoEvent")
    paths = derive_event_paths(ev_dir)
    for k in ("videos", "scribe", "state", "transcripts", "test"):
        os.makedirs(paths[k], exist_ok=True)
    vault = VoiceVault(keys_dir=os.path.join(_TMP, "vault"), time_cost=1, memory_cost=1024, parallelism=2)
    try:
        for mode in ("light", "dark"):
            tm.set_mode(mode, app=app)
            tm.set_text_scale(1.0, app=app)
            tm.apply(app)

            dlg = ProvidersDialog(pctrl)
            dlg.resize(920, 840)
            dlg.show()
            app.processEvents()
            dlg.grab().save(os.path.join(out_dir, f"providers_dialog_{mode}.png"))
            dlg.close()

            s3 = Stage3View(Stage3Controller(vault), theme_mode=mode)
            s3.providers_ctrl = pctrl
            rows = [ClipRow(1, "oracle_1019", "oracle_1019.mp4", "", 1, "S01", 1, 619.0, "Pending", 0.0)]
            loaded = LoadedEvent(ev_dir, "evt_demo", {"event": {"name": "Demo"}}, paths, rows, compute_totals(rows))
            s3._on_event_loaded(loaded)
            s3._populate_grouped_models(availability_map=reg.availability.get_all_cached())
            idx_g = s3.model_combo.findData("groq:whisper-large-v3-turbo")
            if idx_g >= 0:
                s3.model_combo.setCurrentIndex(idx_g)
            s3.last_checked_label.setText(f"Last checked: {reg.availability.last_checked}")
            s3.table.selectRow(0)
            s3._update_chunk_plan_banner()
            s3.resize(1240, 720)
            s3.show()
            app.processEvents()
            s3.grab().save(os.path.join(out_dir, f"stage3_picker_{mode}.png"))
            s3.close()
    finally:
        vault.close()
    print(f"Saved screenshots to {out_dir}")


if __name__ == "__main__":
    main()

"""
gui_qt/views/model_chooser.py

Reusable two-part Model Chooser widget (Local | Cloud API) shared by
Stage 3 and the Qt Re-transcribe dialog.
"""

from __future__ import annotations

from typing import Callable, Dict, List, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from scribe_core.stt_providers import AvailabilityResult, AvailabilityStatus

from ..controllers.event_context import EventContext
from ..controllers.model_chooser_controller import (
    CloudModelItem,
    LocalModelItem,
    build_cloud_model_items,
    build_local_model_items,
    default_mode_for_event,
    probe_gpu_total_vram_mb,
)
from ..controllers.providers_controller import ProvidersController
from ..theme.tokens import SPACE
from .components import Badge, Banner, FlowLayout, PrimaryButton, SecondaryButton, SectionHeader, SegmentedControl


def _badge_kind(status: str) -> str:
    if status == AvailabilityStatus.AVAILABLE:
        return "success"
    if status in (
        AvailabilityStatus.INVALID_KEY,
        AvailabilityStatus.NOT_AVAILABLE,
        AvailabilityStatus.QUOTA_EXCEEDED,
        AvailabilityStatus.OFFLINE,
        AvailabilityStatus.SERVER_ERROR,
        AvailabilityStatus.RETIRED,
        AvailabilityStatus.NO_WORD_TIMESTAMPS,
    ):
        return "error"
    return "warn"


class ModelChooserWidget(QWidget):
    """Two-part Local Whisper | Cloud API model chooser with VRAM & cost/status readouts."""

    selection_changed = Signal(str)  # emits current model_id (local bare or qualified cloud id)
    mode_changed = Signal(str)       # emits 'local' | 'cloud'
    check_models_requested = Signal()
    manage_apis_requested = Signal()

    def __init__(
        self,
        providers_ctrl: Optional[ProvidersController] = None,
        event_context: Optional[EventContext] = None,
        gpu_total_vram_mb: Optional[int] = None,
        cache_dir: Optional[str] = None,
        show_save_default: bool = True,
        vault_unlocked_fn: Optional[Callable[[], bool]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.providers_ctrl = providers_ctrl or ProvidersController()
        self.event_context = event_context
        self._gpu_total_vram_mb = gpu_total_vram_mb if gpu_total_vram_mb is not None else probe_gpu_total_vram_mb()
        self._cache_dir = cache_dir
        self._vault_unlocked_fn = vault_unlocked_fn
        self._duration_sec = 0.0
        self._event_root = ""
        self._availability_map: Optional[Dict[str, AvailabilityResult]] = None
        self._local_items: List[LocalModelItem] = []
        self._cloud_items: List[CloudModelItem] = []
        self._last_checked_text = "Last checked: —"

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(SPACE["xs"])

        # Top strip: Segmented switch + helpers (wraps cleanly at 150% text scale)
        top_wrap = QWidget()
        top = FlowLayout(top_wrap, h_spacing=SPACE["sm"], v_spacing=SPACE["xs"])
        top.setContentsMargins(0, 0, 0, 0)
        self.mode_switch = SegmentedControl(
            [("Local", "local"), ("Cloud API", "cloud")],
            initial="local",
        )
        self.mode_switch.value_changed.connect(self._on_mode_switched)
        top.addWidget(self.mode_switch)

        self.save_default_cb = QCheckBox("Save as this event's default")
        self.save_default_cb.setVisible(show_save_default)
        top.addWidget(self.save_default_cb)

        self.privacy_badge = Badge("Free, nothing leaves this PC", "success")
        top.addWidget(self.privacy_badge)
        root.addWidget(top_wrap)

        # Local panel
        self.local_panel = QWidget()
        lp_lay = QVBoxLayout(self.local_panel)
        lp_lay.setContentsMargins(0, 0, 0, 0)
        lp_lay.setSpacing(SPACE["xs"])

        l_row = QHBoxLayout()
        l_row.setSpacing(SPACE["sm"])
        lbl_loc = QLabel("Local model:")
        lbl_loc.setProperty("ssRole", "fieldLabel")
        self.local_combo = QComboBox()
        self.local_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.local_combo.setMinimumContentsLength(10)
        self.local_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.local_combo.currentIndexChanged.connect(self._on_local_changed)
        l_row.addWidget(lbl_loc)
        l_row.addWidget(self.local_combo, 1)
        self.local_cache_badge = Badge("Cached", "neutral")
        l_row.addWidget(self.local_cache_badge)
        lp_lay.addLayout(l_row)

        self.local_meta_label = QLabel("")
        self.local_meta_label.setProperty("ssRole", "hint")
        self.local_meta_label.setWordWrap(True)
        self.local_meta_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.local_meta_label.setMinimumWidth(80)
        lp_lay.addWidget(self.local_meta_label)

        self.local_vram_banner = Banner("", "warn")
        self.local_vram_banner.setVisible(False)
        lp_lay.addWidget(self.local_vram_banner)
        root.addWidget(self.local_panel)

        # Cloud panel
        self.cloud_panel = QWidget()
        cp_lay = QVBoxLayout(self.cloud_panel)
        cp_lay.setContentsMargins(0, 0, 0, 0)
        cp_lay.setSpacing(SPACE["xs"])

        c_row_wrap = QWidget()
        c_row = FlowLayout(c_row_wrap, h_spacing=SPACE["sm"], v_spacing=SPACE["xs"])
        c_row.setContentsMargins(0, 0, 0, 0)
        lbl_cld = QLabel("Cloud model:")
        lbl_cld.setProperty("ssRole", "fieldLabel")
        self.cloud_combo = QComboBox()
        self.cloud_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.cloud_combo.setMinimumContentsLength(10)
        self.cloud_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.cloud_combo.currentIndexChanged.connect(self._on_cloud_changed)
        c_row.addWidget(lbl_cld)
        c_row.addWidget(self.cloud_combo)
        self.btn_check_models = SecondaryButton("Check models")
        self.btn_check_models.clicked.connect(self.check_models_requested.emit)
        self.btn_manage_apis = SecondaryButton("Manage APIs")
        self.btn_manage_apis.clicked.connect(self.manage_apis_requested.emit)
        c_row.addWidget(self.btn_check_models)
        c_row.addWidget(self.btn_manage_apis)
        cp_lay.addWidget(c_row_wrap)

        meta_wrap = QWidget()
        meta_row = FlowLayout(meta_wrap, h_spacing=SPACE["sm"], v_spacing=SPACE["xs"])
        meta_row.setContentsMargins(0, 0, 0, 0)
        self.cloud_status_badge = Badge("Unchecked", "neutral")
        self.cloud_key_badge = Badge("Needs key", "warn")
        self.cloud_consent_badge = Badge("Audio OFF", "warn")
        self.cloud_meta_label = QLabel("")
        self.cloud_meta_label.setProperty("ssRole", "hint")
        self.cloud_meta_label.setWordWrap(True)
        self.cloud_meta_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.cloud_meta_label.setMinimumWidth(40)
        self.last_checked_label = QLabel(self._last_checked_text)
        self.last_checked_label.setProperty("ssRole", "hint")
        meta_row.addWidget(self.cloud_status_badge)
        meta_row.addWidget(self.cloud_key_badge)
        meta_row.addWidget(self.cloud_consent_badge)
        meta_row.addWidget(self.last_checked_label)
        cp_lay.addWidget(meta_wrap)
        cp_lay.addWidget(self.cloud_meta_label)

        self.cloud_panel.setVisible(False)
        root.addWidget(self.cloud_panel)

        self.refresh_local_models()
        self.refresh_cloud_models()

    # -- Public API --
    def mode(self) -> str:
        return self.mode_switch.value() or "local"

    def set_mode(self, mode: str, persist: bool = False) -> None:
        mv = "cloud" if (mode or "").lower() == "cloud" else "local"
        self.mode_switch.set_value(mv)
        self._apply_mode_visibility(mv)
        if persist and self.event_context is not None and self._event_root:
            self.event_context.set_model_mode(self._event_root, mv)

    def current_model_id(self) -> str:
        if self.mode() == "local":
            return str(self.local_combo.currentData() or "whisper-medium")
        return str(self.cloud_combo.currentData() or "")

    def select_model(self, model_id: str) -> bool:
        mid = (model_id or "").strip()
        if not mid:
            return False
        is_local = mid.startswith("whisper-") and ":" not in mid
        if is_local:
            idx = self.local_combo.findData(mid)
            if idx >= 0:
                self.set_mode("local", persist=False)
                self.local_combo.setCurrentIndex(idx)
                return True
        else:
            idx = self.cloud_combo.findData(mid)
            if idx < 0 and ":" in mid:
                idx = self.cloud_combo.findData(mid.split(":", 1)[1])
            if idx >= 0:
                self.set_mode("cloud", persist=False)
                self.cloud_combo.setCurrentIndex(idx)
                return True
        return False

    def set_event(self, event_root: str) -> None:
        self._event_root = event_root or ""
        mode, suggested = default_mode_for_event(self._event_root, self.event_context)
        self.set_mode(mode, persist=False)
        if suggested:
            self.select_model(suggested)

    def set_selected_duration(self, duration_sec: float) -> None:
        self._duration_sec = max(0.0, float(duration_sec or 0.0))
        self.refresh_cloud_models(availability_map=self._availability_map)

    def set_last_checked(self, hms: str) -> None:
        self._last_checked_text = f"Last checked: {hms}" if hms else "Last checked: —"
        self.last_checked_label.setText(self._last_checked_text)

    def set_check_busy(self, busy: bool) -> None:
        self.btn_check_models.setEnabled(not busy)
        self.btn_check_models.setText("Checking…" if busy else "Check models")

    def refresh_local_models(self) -> None:
        prev = self.local_combo.currentData()
        self._local_items = build_local_model_items(
            gpu_total_vram_mb=self._gpu_total_vram_mb,
            cache_dir=self._cache_dir,
        )
        self.local_combo.blockSignals(True)
        self.local_combo.clear()
        for it in self._local_items:
            tag = "Cached" if it.cached else "Not downloaded"
            vram_gb = it.vram_mb / 1024.0
            label = f"{it.display_name}  ·  {tag}  ·  ~{vram_gb:.1f} GB VRAM"
            self.local_combo.addItem(label, it.model_id)
        # Keep previous selection or default to whisper-medium (safe on 4 GB GPUs)
        target = prev or "whisper-medium"
        idx = self.local_combo.findData(target)
        if idx < 0:
            idx = self.local_combo.findData("whisper-medium")
        if idx >= 0:
            self.local_combo.setCurrentIndex(idx)
        self.local_combo.blockSignals(False)
        self._update_local_info()

    def refresh_cloud_models(self, availability_map: Optional[Dict[str, AvailabilityResult]] = None) -> None:
        if availability_map is not None:
            self._availability_map = availability_map
        prev = self.cloud_combo.currentData()
        unlocked = True if self._vault_unlocked_fn is None else bool(self._vault_unlocked_fn())
        self._cloud_items = build_cloud_model_items(
            self.providers_ctrl,
            duration_sec=self._duration_sec,
            availability_map=self._availability_map,
            vault_unlocked=unlocked,
        )
        self.cloud_combo.blockSignals(True)
        self.cloud_combo.clear()
        mdl = self.cloud_combo.model()
        last_prov = None
        first_selectable = -1
        for item_obj in self._cloud_items:
            if item_obj.provider_id != last_prov:
                self.cloud_combo.addItem(f"— {item_obj.provider_name} —", None)
                hdr = mdl.item(self.cloud_combo.count() - 1) if hasattr(mdl, "item") else None
                if hdr is not None:
                    hdr.setEnabled(False)
                last_prov = item_obj.provider_id
            price = self.providers_ctrl.format_price_label(item_obj.price_per_min_usd)
            est = f" · est ${item_obj.est_cost_usd:.4f}" if (self._duration_sec > 0 and item_obj.price_per_min_usd > 0) else ""
            data_val = item_obj.model_id if item_obj.provider_id == "nvidia" else item_obj.qualified_id
            label = f"{item_obj.model_name}  [{item_obj.status_label} · {price}{est}]"
            self.cloud_combo.addItem(label, data_val)
            qi = mdl.item(self.cloud_combo.count() - 1) if hasattr(mdl, "item") else None
            if qi is not None:
                tip = f"{item_obj.status_reason}"
                if item_obj.chunk_info:
                    tip += f"\n{item_obj.chunk_info}"
                qi.setToolTip(tip)
                if not item_obj.selectable:
                    qi.setEnabled(False)
                elif first_selectable < 0:
                    first_selectable = self.cloud_combo.count() - 1
        idx = self.cloud_combo.findData(prev) if prev else -1
        if idx < 0 and first_selectable >= 0:
            idx = first_selectable
        if idx >= 0:
            self.cloud_combo.setCurrentIndex(idx)
        self.cloud_combo.blockSignals(False)
        self._update_cloud_info()

    # -- Internals --
    def _apply_mode_visibility(self, mv: str) -> None:
        is_local = mv == "local"
        self.local_panel.setVisible(is_local)
        self.cloud_panel.setVisible(not is_local)
        self.privacy_badge.setText("Free, nothing leaves this PC" if is_local else "Cloud API (audio only)")
        self.privacy_badge.set_kind("success" if is_local else "neutral")

    def _on_mode_switched(self, mv: str) -> None:
        self._apply_mode_visibility(mv)
        if self.event_context is not None and self._event_root:
            self.event_context.set_model_mode(self._event_root, mv)
        self.mode_changed.emit(mv)
        self.selection_changed.emit(self.current_model_id())

    def _on_local_changed(self, _idx: int) -> None:
        self._update_local_info()
        self.selection_changed.emit(self.current_model_id())

    def _on_cloud_changed(self, _idx: int) -> None:
        self._update_cloud_info()
        self.selection_changed.emit(self.current_model_id())

    def _update_local_info(self) -> None:
        mid = str(self.local_combo.currentData() or "")
        it = next((x for x in self._local_items if x.model_id == mid), None)
        if it is None:
            self.local_meta_label.setText("")
            self.local_vram_banner.setVisible(False)
            return
        self.local_cache_badge.setText("Cached" if it.cached else "Not downloaded")
        self.local_cache_badge.set_kind("success" if it.cached else "warn")
        gpu_txt = f"{it.gpu_total_vram_mb / 1024:.1f} GB GPU" if it.gpu_total_vram_mb else "GPU unknown"
        self.local_meta_label.setText(
            f"Est. VRAM: ~{it.vram_mb / 1024:.1f} GB ({gpu_txt})  ·  Speed: {it.speed_note}  ·  {it.privacy_note}"
        )
        if not it.fits_vram and it.vram_warning:
            self.local_vram_banner.set_message(it.vram_warning, "warn")
            self.local_vram_banner.setVisible(True)
        else:
            self.local_vram_banner.setVisible(False)

    def _update_cloud_info(self) -> None:
        cur = str(self.cloud_combo.currentData() or "")
        it = next(
            (x for x in self._cloud_items if x.qualified_id == cur or x.model_id == cur),
            None,
        )
        if it is None:
            self.cloud_status_badge.setText("None available")
            self.cloud_status_badge.set_kind("neutral")
            self.cloud_key_badge.setText("Needs key")
            self.cloud_key_badge.set_kind("warn")
            self.cloud_consent_badge.setText("Audio OFF")
            self.cloud_consent_badge.set_kind("warn")
            self.cloud_meta_label.setText("Configure a key and enable audio sharing in Stage 1 → APIs.")
            return
        self.cloud_status_badge.setText(it.status_label)
        self.cloud_status_badge.set_kind(_badge_kind(it.status))
        self.cloud_key_badge.setText(it.key_state_label)
        self.cloud_key_badge.set_kind("success" if it.key_state_label == "In vault" else "warn")
        self.cloud_consent_badge.setText("Audio ON" if it.allow_audio else "Audio OFF")
        self.cloud_consent_badge.set_kind("success" if it.allow_audio else "warn")
        parts = []
        if it.price_per_min_usd > 0:
            parts.append(f"${it.price_per_min_usd:.4f}/min")
        if self._duration_sec > 0 and it.price_per_min_usd > 0:
            parts.append(f"est ${it.est_cost_usd:.4f}")
        if it.chunk_info:
            parts.append(it.chunk_info)
        if it.status_reason and not it.selectable:
            parts.append(it.status_reason)
        self.cloud_meta_label.setText("  ·  ".join(parts))


class ReTranscribeDialog(QDialog):
    """Qt Re-transcribe dialog reusing the shared two-part ModelChooserWidget."""

    def __init__(
        self,
        clip_count: int,
        duration_sec: float,
        providers_ctrl: Optional[ProvidersController] = None,
        event_context: Optional[EventContext] = None,
        event_root: str = "",
        initial_model_id: str = "",
        gpu_total_vram_mb: Optional[int] = None,
        cache_dir: Optional[str] = None,
        on_manage_apis: Optional[Callable[[], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Re-transcribe Clips")
        self.setMinimumWidth(680)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(SPACE["lg"], SPACE["lg"], SPACE["lg"], SPACE["lg"])
        lay.setSpacing(SPACE["md"])
        lay.addWidget(
            SectionHeader(
                f"Re-transcribe {clip_count} selected clip(s)",
                "Existing transcripts, clusters, and approvals are kept safe if the run fails or is stopped.",
            )
        )

        self.chooser = ModelChooserWidget(
            providers_ctrl=providers_ctrl,
            event_context=event_context,
            gpu_total_vram_mb=gpu_total_vram_mb,
            cache_dir=cache_dir,
            show_save_default=True,
            parent=self,
        )
        if event_root:
            self.chooser.set_event(event_root)
        self.chooser.set_selected_duration(duration_sec)
        if initial_model_id:
            self.chooser.select_model(initial_model_id)
        if on_manage_apis is not None:
            self.chooser.manage_apis_requested.connect(lambda: (self.reject(), on_manage_apis()))
        lay.addWidget(self.chooser)

        btns = QDialogButtonBox()
        self.btn_start = PrimaryButton("Start Re-transcribe")
        self.btn_cancel = SecondaryButton("Cancel")
        btns.addButton(self.btn_start, QDialogButtonBox.ButtonRole.AcceptRole)
        btns.addButton(self.btn_cancel, QDialogButtonBox.ButtonRole.RejectRole)
        self.btn_start.clicked.connect(self.accept)
        self.btn_cancel.clicked.connect(self.reject)
        lay.addWidget(btns)

    def selected_model_id(self) -> str:
        return self.chooser.current_model_id()

    def save_as_default(self) -> bool:
        return self.chooser.save_default_cb.isChecked()

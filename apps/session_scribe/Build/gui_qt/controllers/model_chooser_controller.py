"""
gui_qt/controllers/model_chooser_controller.py

Pure-Python controller (zero Qt imports) for the two-part Stage 3 / Re-transcribe
model chooser: Local Whisper vs Cloud API.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

from scribe_core import model_registry
from scribe_core.event_paths import derive_event_paths
from scribe_core.stt_providers import (
    AvailabilityResult,
    AvailabilityStatus,
    parse_qualified_model_id,
    qualify_model_id,
)

from .event_context import EventContext
from .providers_controller import ProvidersController

# Realistic measured peak VRAM (MB) for openai-whisper `load_model(..., device='cuda')`
# + `transcribe(..., fp16=True, word_timestamps=True)` (weights load in FP32 by default).
# Overridden with exact measurements from this machine (RTX 3050 Laptop 4096 MB).
REALISTIC_LOCAL_VRAM_MB: Dict[str, int] = {
    "whisper-tiny": 600,
    "whisper-base": 900,
    "whisper-small": 1500,
    "whisper-medium": 2900,
    "whisper-large-v3-turbo": 4700,
    "whisper-large-v3": 6800,
}

LOCAL_SPEED_NOTES: Dict[str, str] = {
    "whisper-tiny": "~15x real-time (draft)",
    "whisper-base": "~10x real-time (fast)",
    "whisper-small": "~5x real-time (balanced)",
    "whisper-medium": "~2.5x real-time (accurate)",
    "whisper-large-v3-turbo": "~6x real-time (very accurate)",
    "whisper-large-v3": "~1.5x real-time (heaviest)",
}


@dataclass
class LocalModelItem:
    model_id: str
    short_name: str
    display_name: str
    cached: bool
    vram_mb: int
    gpu_total_vram_mb: Optional[int]
    fits_vram: bool
    vram_warning: str
    speed_note: str
    privacy_note: str = "Free, nothing leaves this PC"


@dataclass
class CloudModelItem:
    qualified_id: str
    provider_id: str
    provider_name: str
    model_id: str
    model_name: str
    status: str
    status_label: str
    status_reason: str
    price_per_min_usd: float
    est_cost_usd: float
    chunk_count: int
    chunk_info: str
    key_state_label: str
    allow_audio: bool
    selectable: bool


def default_whisper_cache_dir() -> str:
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg:
        return os.path.join(xdg, "whisper")
    return os.path.join(os.path.expanduser("~"), ".cache", "whisper")


def is_local_whisper_cached(model_id: str, cache_dir: Optional[str] = None) -> bool:
    short = (model_id or "").replace("whisper-", "", 1).strip()
    if not short:
        return False
    cdir = cache_dir or default_whisper_cache_dir()
    if not os.path.isdir(cdir):
        return False
    candidates = [f"{short}.pt"]
    if short == "large-v3-turbo":
        candidates.append("turbo.pt")
    return any(os.path.isfile(os.path.join(cdir, fn)) for fn in candidates)


def probe_gpu_total_vram_mb() -> Optional[int]:
    """
    Lightweight query for total GPU VRAM in MB without loading any ML model.
    Uses nvidia-smi first (does NOT initialize CUDA context inside Qt process).
    """
    try:
        from scribe_core.subprocess_utils import run_hidden

        res = run_hidden(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode == 0 and res.stdout.strip():
            first = res.stdout.strip().splitlines()[0].strip()
            val = int(float(first))
            if val > 0:
                return val
    except Exception:
        pass
    try:
        torch_mod = sys.modules.get("torch")
        if torch_mod is not None and torch_mod.cuda.is_available() and torch_mod.cuda.is_initialized():
            _free_b, total_b = torch_mod.cuda.mem_get_info()
            return int(round(total_b / (1024.0 * 1024.0)))
    except Exception:
        pass
    return None


def build_local_model_items(
    gpu_total_vram_mb: Optional[int] = None,
    cache_dir: Optional[str] = None,
) -> List[LocalModelItem]:
    """Build local Whisper model list including cache state, VRAM estimate & fit warning."""
    ordered_ids = [
        "whisper-large-v3-turbo",
        "whisper-medium",
        "whisper-small",
        "whisper-base",
        "whisper-tiny",
        "whisper-large-v3",
    ]
    names = {
        "whisper-large-v3-turbo": "Whisper Large v3 Turbo (Local)",
        "whisper-medium": "Whisper Medium (Local, Default)",
        "whisper-small": "Whisper Small (Local)",
        "whisper-base": "Whisper Base (Local)",
        "whisper-tiny": "Whisper Tiny (Local)",
        "whisper-large-v3": "Whisper Large v3 (Local)",
    }
    items: List[LocalModelItem] = []
    for mid in ordered_ids:
        info = model_registry.get_model(mid)
        disp = info.name if info is not None else names.get(mid, mid)
        short = mid.replace("whisper-", "", 1)
        est_vram = REALISTIC_LOCAL_VRAM_MB.get(mid, info.vram_mb if info else 2000)
        cached = is_local_whisper_cached(mid, cache_dir=cache_dir)

        fits = True
        warn = ""
        if gpu_total_vram_mb is not None and gpu_total_vram_mb > 0:
            # Reserve ~512 MB overhead for OS/display driver on Windows laptops
            usable_mb = max(0, int(gpu_total_vram_mb) - 512)
            if est_vram > gpu_total_vram_mb:
                fits = False
                warn = (
                    f"Needs ~{est_vram / 1024:.1f} GB VRAM; GPU has {gpu_total_vram_mb / 1024:.1f} GB total. "
                    f"May run out of memory — try Whisper medium or Cloud API."
                )
            elif est_vram > usable_mb:
                fits = False
                warn = (
                    f"Tight fit: needs ~{est_vram / 1024:.1f} GB VRAM on a {gpu_total_vram_mb / 1024:.1f} GB GPU "
                    f"(OS uses ~0.5 GB). Close other GPU apps or try Whisper small."
                )
        items.append(
            LocalModelItem(
                model_id=mid,
                short_name=short,
                display_name=disp,
                cached=cached,
                vram_mb=est_vram,
                gpu_total_vram_mb=gpu_total_vram_mb,
                fits_vram=fits,
                vram_warning=warn,
                speed_note=LOCAL_SPEED_NOTES.get(mid, "Local CPU/GPU"),
            )
        )
    return items


def build_cloud_model_items(
    providers_ctrl: ProvidersController,
    duration_sec: float = 0.0,
    availability_map: Optional[Dict[str, AvailabilityResult]] = None,
    vault_unlocked: bool = True,
) -> List[CloudModelItem]:
    """
    Build grouped Cloud API model items (NO local Whisper entries).
    Reports live status chip, key state, allow-audio state, estimated cost & chunk count.
    """
    summaries = {s.provider_id: s for s in providers_ctrl.list_provider_summaries()}
    rows = providers_ctrl.build_picker_rows(duration_sec=duration_sec, availability_map=availability_map)
    out: List[CloudModelItem] = []
    for r in rows:
        if r.provider_id == "local":
            continue
        summ = summaries.get(r.provider_id)
        allow_audio = bool(summ.allowed) if summ is not None else False
        if summ is None or not summ.has_key:
            key_state = "Needs key"
        elif summ.key_source == "vault":
            key_state = "In vault"
        elif summ.key_source == "dpapi":
            key_state = "In key file"
        else:
            key_state = "In .env"

        selectable = bool(r.selectable)
        reason = r.status_reason
        status = r.status
        label = r.status_label
        if not vault_unlocked and summ is not None and summ.key_source == "none":
            status = AvailabilityStatus.NEEDS_API_KEY
            label = "Vault locked / Needs key"
            reason = "Unlock the vault in Stage 1 → APIs to check or use cloud keys."

        out.append(
            CloudModelItem(
                qualified_id=qualify_model_id(r.provider_id, r.model_id),
                provider_id=r.provider_id,
                provider_name=r.provider_name,
                model_id=r.model_id,
                model_name=r.model_name,
                status=status,
                status_label=label,
                status_reason=reason,
                price_per_min_usd=r.price_per_min_usd,
                est_cost_usd=r.est_cost_usd,
                chunk_count=r.chunk_count,
                chunk_info=r.chunk_info,
                key_state_label=key_state,
                allow_audio=allow_audio,
                selectable=selectable,
            )
        )
    return out


def read_event_manifest_provider(event_root: str) -> Optional[Tuple[str, str]]:
    """Read (provider_id, model_id) from manifest.json without modifying anything."""
    if not event_root:
        return None
    try:
        mpath = derive_event_paths(event_root)["manifest"]
        if not os.path.isfile(mpath):
            return None
        with open(mpath, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        tp = data.get("transcription_provider") or {}
        if isinstance(tp, dict):
            pid = str(tp.get("provider_id") or "").strip().lower()
            mid = str(tp.get("model_id") or "").strip()
            if pid and mid:
                return pid, mid
            if mid:
                return parse_qualified_model_id(mid)
    except Exception:
        pass
    return None


def default_mode_for_event(event_root: str, event_context: Optional[EventContext] = None) -> Tuple[str, str]:
    """
    Determine initial ('local' | 'cloud', suggested_model_id) for *event_root*.
    Priority: saved per-event mode in EventContext -> manifest transcription_provider -> ('local', 'whisper-medium').
    """
    manifest_choice = read_event_manifest_provider(event_root)
    saved_mode = event_context.get_model_mode(event_root) if event_context is not None else None
    if saved_mode in ("local", "cloud"):
        if manifest_choice is not None:
            pid, mid = manifest_choice
            m_mode = "local" if pid == "local" else "cloud"
            if m_mode == saved_mode:
                return saved_mode, (mid if pid == "local" else qualify_model_id(pid, mid))
        return saved_mode, ("whisper-medium" if saved_mode == "local" else "")
    if manifest_choice is not None:
        pid, mid = manifest_choice
        if pid == "local":
            return "local", mid
        return "cloud", qualify_model_id(pid, mid)
    return "local", "whisper-medium"

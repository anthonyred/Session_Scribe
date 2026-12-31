"""
gui/providers_dialog.py

Classic Tk READ-ONLY Providers & Keys status dialog (Phase AP).
Keys are now managed inside the encrypted Voice Vault via the Qt "APIs" tab.
- Displays provider status and key SOURCE read-only (never adds/edits/removes keys).
- Uses vault key when unlocked, then legacy fallbacks (.env / Windows DPAPI file).
- Provides "Manage APIs in the new app" button launching `python -m gui_qt.app --providers`
  in a hidden subprocess (CREATE_NO_WINDOW via popen_hidden).
"""

from __future__ import annotations

import os
import sys
import tkinter as tk
from tkinter import ttk
from typing import Optional

from gui import theme
from scribe_core.stt_providers import ProvidersVaultZone, STTProviderRegistry, get_provider_registry
from scribe_core.subprocess_utils import popen_hidden


def launch_qt_providers_manager() -> None:
    """Launch `python -m gui_qt.app --providers` detached with CREATE_NO_WINDOW."""
    build_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    popen_hidden([sys.executable, "-m", "gui_qt.app", "--providers"], cwd=build_dir)


class ProvidersDialog(tk.Toplevel):
    """Read-only status view for STT providers in the classic Tk app."""

    def __init__(
        self,
        parent: tk.Misc,
        registry: Optional[STTProviderRegistry] = None,
        vault=None,
        on_changed=None,
    ) -> None:
        super().__init__(parent)
        self.registry = registry or get_provider_registry()
        self.vault = vault
        self.zone = ProvidersVaultZone(vault=vault, fallback_keystore=self.registry.keystore) if vault is not None else None
        self._on_changed = on_changed

        self.title("STT Providers & Keys (Read-Only)")
        self.configure(bg=theme.COLOR_APP_BG)
        self.minsize(640, 420)
        self.geometry("720x480")
        self.transient(parent.winfo_toplevel())
        self.grab_set()
        self.bind("<Escape>", lambda _e: self.destroy())

        self._build_ui()
        theme.center_dialog(self, parent)

    def _key_source_label(self, provider_id: str) -> str:
        if self.zone is not None and self.vault is not None and self.vault.is_unlocked():
            src = self.zone.get_key_source(provider_id)
        else:
            _k, src, _m4 = self.registry.keystore.get_api_key_info(provider_id)
        return {
            "vault": "In vault (protected)",
            "env": "In .env (not protected)",
            "dpapi": "In Windows key file (not protected)",
            "none": "No key",
        }.get(src, "No key")

    def _build_ui(self) -> None:
        footer = tk.Frame(self, bg=theme.COLOR_CARD_BG, padx=14, pady=10, highlightthickness=1, highlightbackground=theme.COLOR_BORDER)
        footer.pack(side=tk.BOTTOM, fill=tk.X)
        ttk.Button(
            footer,
            text="Manage APIs in the new app",
            style="Primary.TButton",
            command=launch_qt_providers_manager,
        ).pack(side=tk.LEFT)
        ttk.Button(footer, text="Close", command=self.destroy).pack(side=tk.RIGHT)

        body = ttk.Frame(self, padding=14)
        body.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            body,
            text="STT Providers & Keys (Read-Only)",
            font="SS_Section",
            bg=theme.COLOR_APP_BG,
            fg=theme.COLOR_TEXT_PRIMARY,
        ).pack(anchor=tk.W)
        tk.Label(
            body,
            text="API keys are now managed inside the encrypted Voice Vault in the new Session Scribe app (APIs tab). Both apps unlock the vault separately — do not edit keys in both at the same time.",
            font=("Segoe UI", 9),
            bg=theme.COLOR_APP_BG,
            fg=theme.COLOR_TEXT_SECONDARY,
            wraplength=670,
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(2, 12))

        for prov in self.registry.list_providers():
            caps = prov.capabilities
            pid = caps.provider_id
            card = tk.Frame(
                body,
                bg=theme.COLOR_CARD_BG,
                highlightbackground=theme.COLOR_BORDER,
                highlightthickness=1,
                padx=12,
                pady=8,
            )
            card.pack(fill=tk.X, pady=(0, 6))
            tk.Label(
                card,
                text=caps.display_name,
                font=("Segoe UI", 10, "bold"),
                bg=theme.COLOR_CARD_BG,
                fg=theme.COLOR_TEXT_PRIMARY,
            ).pack(side=tk.LEFT)
            src_txt = "Offline (no key required)" if caps.is_local else self._key_source_label(pid)
            tk.Label(
                card,
                text=src_txt,
                font=("Segoe UI", 9),
                bg=theme.COLOR_CARD_BG,
                fg=theme.COLOR_TEXT_SECONDARY,
            ).pack(side=tk.LEFT, padx=(12, 0))
            allow_txt = "Local only" if caps.is_local else (
                "Audio sharing ON" if (
                    self.zone.is_provider_allowed(pid) if (self.zone is not None and self.vault is not None and self.vault.is_unlocked())
                    else self.registry.keystore.is_provider_allowed(pid)
                ) else "Audio sharing OFF"
            )
            tk.Label(
                card,
                text=allow_txt,
                font=("Segoe UI", 9, "bold"),
                bg=theme.COLOR_CARD_BG,
                fg=theme.COLOR_TEXT_MUTED,
            ).pack(side=tk.RIGHT)

"""
gui_qt/controllers/vault_controller.py

Pure-Python controller for Voice Vault dialogs and transcription gating (ZERO PySide6 imports).
Calls the exact same scribe_core APIs as gui/vault_dialog.py without modifying crypto,
throttling, audit, or session-lock behaviour.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from scribe_core.quarantine_manager import BULK_CONFIRMATION_TEXT, QuarantineManager
from scribe_core.totp_manager import TOTPManager
from scribe_core.vault_v2 import VaultV2StorageEngine
from scribe_core.voice_vault import (
    MIN_PASSPHRASE_LENGTH,
    VoiceVault,
    evaluate_passphrase_strength,
    require_unlocked_vault,
)
from scribe_core.wordlist import generate_memorable_passphrase


def format_countdown(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    m, s = divmod(secs, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_vault_status(state: str, remaining_seconds: float = 0.0) -> str:
    st = (state or "").lower()
    if st == "unlocked":
        return f"Vault: Unlocked · {format_countdown(remaining_seconds)}"
    if st == "locking_soon":
        return f"Vault: Locking soon · {format_countdown(remaining_seconds)}"
    if st == "locked":
        return "Vault: Locked"
    return "Vault: Not set up"


def matches_erase_phrase(typed: str) -> bool:
    return (typed or "").strip().upper() == "ERASE VAULT"


def matches_bulk_phrase(typed: str) -> bool:
    return (typed or "").strip() == BULK_CONFIRMATION_TEXT


class VaultController:
    """Pure-Python orchestration layer for Qt Vault dialogs & Stage 3 transcription gating."""

    def __init__(self, vault: VoiceVault) -> None:
        self.vault = vault
        self.storage = VaultV2StorageEngine(vault)
        self.quarantine_mgr = QuarantineManager(self.storage)
        self.totp_mgr = TOTPManager(self.vault.vault_dir)

    def generate_passphrase(self, word_count: int = 6) -> str:
        """
        Generate a memorable multi-word passphrase using scribe_core's generator
        (which already rejection-samples against evaluate_passphrase_strength()).
        Never logged.
        """
        return generate_memorable_passphrase(word_count=word_count)

    def status_snapshot(self) -> Dict[str, Any]:
        st = self.vault.state()
        rem = self.vault.get_remaining_idle_seconds() if st in ("unlocked", "locking_soon") else 0.0
        return {
            "state": st,
            "remaining_seconds": rem,
            "initialized": self.vault.is_initialized(),
            "unlocked": self.vault.is_unlocked(),
            "label": format_vault_status(st, rem),
        }

    def check_transcription_gate(self, action: str = "transcription") -> Tuple[bool, str, bool]:
        """
        Enforce that any Stage 3 transcription action requires an unlocked vault.
        Returns (allowed, message, needs_setup).
        """
        try:
            require_unlocked_vault(self.vault, action=action)
            return True, "", False
        except Exception as exc:
            needs_setup = not self.vault.is_initialized()
            return False, str(exc), needs_setup

    # ------------------------------------------------------------------
    # Worker functions (designed for AsyncTask — never log passphrases!)
    # ------------------------------------------------------------------

    def worker_evaluate_strength(
        self,
        _emit: Callable[[int, str], None],
        token: Any,
        passphrase: str,
        request_id: int,
    ) -> Dict[str, Any]:
        if token.is_cancelled:
            return {"request_id": request_id, "cancelled": True}
        info = evaluate_passphrase_strength(passphrase)
        return {"request_id": request_id, "strength": info}

    def worker_unlock(
        self,
        emit: Callable[[int, str], None],
        _token: Any,
        passphrase: str,
        totp_code: str = "",
    ) -> Tuple[bool, str]:
        emit(35, "Verifying passphrase...")
        ok, msg = self.vault.unlock(passphrase, totp_code=totp_code or None)
        emit(100, "Unlocked." if ok else "Unlock failed.")
        return ok, msg

    def worker_initialize(
        self,
        emit: Callable[[int, str], None],
        _token: Any,
        passphrase: str,
        confirm: str,
        totp_secret: Optional[str] = None,
        totp_code: str = "",
    ) -> Tuple[bool, str]:
        if len(passphrase) < MIN_PASSPHRASE_LENGTH:
            return False, f"Passphrase must be at least {MIN_PASSPHRASE_LENGTH} characters."
        if passphrase != confirm:
            return False, "Passphrases do not match."
        emit(35, "Creating encrypted vault...")
        ok, msg = self.vault.initialize(passphrase)
        if ok and totp_secret and totp_code:
            try:
                mk = self.vault.get_master_key_bytes()
                self.totp_mgr.enroll_secret(mk, totp_secret, totp_code)
            except Exception as exc:
                emit(100, "Vault initialized (2FA setup warning).")
                return True, f"Vault created, but 2FA setup failed: {exc}"
        emit(100, "Vault ready." if ok else "Initialization failed.")
        return ok, msg

    def worker_change_passphrase(
        self,
        emit: Callable[[int, str], None],
        _token: Any,
        old_passphrase: str,
        new_passphrase: str,
        confirm: str,
        totp_code: str = "",
    ) -> Tuple[bool, str]:
        if len(new_passphrase) < MIN_PASSPHRASE_LENGTH:
            return False, f"New passphrase must be at least {MIN_PASSPHRASE_LENGTH} characters."
        if new_passphrase != confirm:
            return False, "New passphrases do not match."
        if self.totp_mgr.is_enrolled():
            code_clean = (totp_code or "").strip()
            if len(code_clean) != 6 or not code_clean.isdigit():
                return False, "Please enter the 6-digit numeric TOTP code from your authenticator."
        emit(35, "Re-wrapping vault key...")
        ok, msg = self.vault.change_passphrase(old_passphrase, new_passphrase, totp_code=totp_code or None)
        emit(100, "Passphrase updated." if ok else "Update failed.")
        return ok, msg

    def worker_enroll_totp(
        self,
        emit: Callable[[int, str], None],
        _token: Any,
        secret: str,
        code: str,
    ) -> Tuple[bool, str]:
        if not self.vault.is_unlocked():
            return False, "Unlock the Voice Vault before setting up 2FA."
        clean = (code or "").strip()
        if len(clean) != 6 or not clean.isdigit():
            return False, "Enter a valid 6-digit numeric authenticator code."
        emit(40, "Verifying and wrapping TOTP secret...")
        mk = self.vault.get_master_key_bytes()
        try:
            self.totp_mgr.enroll_secret(mk, secret, clean)
            emit(100, "2FA enabled.")
            return True, "Two-factor authentication (TOTP) enabled."
        except Exception as exc:
            return False, str(exc)

    def worker_erase_vault(
        self,
        emit: Callable[[int, str], None],
        _token: Any,
        typed_phrase: str,
    ) -> Tuple[bool, str]:
        if not matches_erase_phrase(typed_phrase):
            return False, "Must type 'ERASE VAULT' to proceed."
        emit(40, "Erasing vault...")
        ok, msg = self.vault.erase_vault()
        emit(100, "Vault erased." if ok else "Erase failed.")
        return ok, msg

    def worker_snooze_age_warning(self, emit: Callable[[int, str], None], _token: Any, days: int = 7) -> bool:
        emit(50, "Saving reminder snooze...")
        self.vault.snooze_passphrase_warning(days=days)
        emit(100, f"Reminder snoozed for {days} days.")
        return True

    def worker_list_quarantined(self, emit: Callable[[int, str], None], _token: Any) -> List[Dict[str, Any]]:
        emit(40, "Reading quarantined profiles...")
        rows = self.quarantine_mgr.list_quarantined_profiles()
        emit(100, f"{len(rows)} quarantined profile(s).")
        return rows

    def worker_quarantine_restore(
        self,
        emit: Callable[[int, str], None],
        _token: Any,
        spk_id: str,
        passphrase: str,
        totp_code: str = "",
    ) -> Tuple[bool, str]:
        emit(40, "Restoring profile...")
        ok, msg = self.quarantine_mgr.cancel_quarantine(spk_id, passphrase, totp_code)
        emit(100, "Restored." if ok else "Restore failed.")
        return ok, msg

    def worker_quarantine_shred(
        self,
        emit: Callable[[int, str], None],
        _token: Any,
        spk_id: str,
        passphrase: str,
        totp_code: str = "",
    ) -> Tuple[bool, str]:
        emit(40, "Checking 24h quarantine hold...")
        ok, msg = self.quarantine_mgr.crypto_shred(spk_id, passphrase, totp_code)
        emit(100, "Shredded." if ok else "Shred refused.")
        return ok, msg

    def worker_bulk_quarantine(
        self,
        emit: Callable[[int, str], None],
        _token: Any,
        spk_ids: List[str],
        passphrase: str,
        totp_code: str,
        confirmation_phrase: str,
    ) -> Tuple[bool, str]:
        if not matches_bulk_phrase(confirmation_phrase):
            return False, f"Must type exactly '{BULK_CONFIRMATION_TEXT}'."
        emit(40, "Quarantining selected profiles...")
        ok, msg = self.quarantine_mgr.bulk_quarantine(
            spk_ids=spk_ids,
            passphrase=passphrase,
            totp_code=totp_code,
            confirmation_phrase=confirmation_phrase,
        )
        emit(100, "Bulk quarantine complete." if ok else "Bulk quarantine failed.")
        return ok, msg
